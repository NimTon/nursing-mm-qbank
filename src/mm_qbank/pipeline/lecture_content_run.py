from __future__ import annotations

import csv
import json
import logging
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from pathlib import Path
from threading import Event, Lock
from typing import Any, cast

from mm_qbank.config import ModelEndpoint, ModelRoutes, load_config, model_endpoints
from mm_qbank.io.docx_out import write_lecture_handout_docx
from mm_qbank.io.result_row_qa import qa_from_export_row
from mm_qbank.io.xlsx_out import write_refined_rows_to_xlsx
from mm_qbank.io.xlsx_lecture import read_result_xlsx, write_lecture_tips_xlsx
from mm_qbank.llm.client import OpenAICompatClient
from mm_qbank.llm.failover import RouteState, call_with_failover_timeout
from mm_qbank.llm.jsonutil import parse_json_object
from mm_qbank.pipeline.scan_common import wait_unpaused
from mm_qbank.pipeline.vlm_merge import row_aggregate_key
from mm_qbank.prompts_loader import (
    lecture_content_repair_prompts,
    lecture_content_system,
    lecture_content_user_payload_by_row,
    lecture_content_user_payload_by_tihao,
)

_log = logging.getLogger(__name__)

_STREAM_BY_TIHAO: tuple[str, ...] = ("题号", "题目类型", "要点", "讲课内容")
_STREAM_BY_ROW: tuple[str, ...] = ("行号", "题号", "要点", "讲课内容")


class LectureStageError(RuntimeError):
    """整阶段失败时保留可供任务汇总的计数。"""

    def __init__(self, message: str, **summary: Any) -> None:
        super().__init__(message)
        self.summary = {"n_pages": 0, "n_questions": 0, "failed_windows": 0, "failed_questions": 0,
                        "failed_items": [], "partial": False, **summary}


def pipeline_config(options: dict[str, Any]) -> dict[str, Any]:
    """把桌面任务的点分键还原为 YAML 结构，不触发磁盘读取或环境变量重载。"""
    cfg: dict[str, Any] = {}
    for key, value in options.items():
        if not key.startswith(('preprocess.', 'lecture_scan.', 'lecture_content.', 'refine.')):
            continue
        *parents, field = key.split('.')
        group = cfg
        for name in parents:
            group = group.setdefault(name, {})
        group[field] = value
    return cfg


def export_paths(paths: list[str]) -> dict[str, Any]:
    result = {f'out_{kind}': '' for kind in ('docx', 'xlsx', 'csv', 'txt')}
    for path in paths:
        result['out_' + Path(path).suffix.lower().lstrip('.')] = str(path)
    return {**result, 'outputs': [str(p) for p in paths]}


def _fallback_clients(web_search: bool, backups: list[ModelEndpoint]) -> list[tuple[OpenAICompatClient, str, str]]:
    fallbacks: list[tuple[OpenAICompatClient, str, str]] = []
    for number, endpoint in enumerate(backups, 1):
        model, base_url = endpoint.model, endpoint.base_url
        headers = None
        if web_search and "dashscope" in (base_url or "").lower():
            headers = {"X-DashScope-Enable-Internet-Search": "enable"}
        client = OpenAICompatClient.for_endpoint(endpoint, default_headers=headers)
        name = f"备用 LLM {number} ({model})"
        fallbacks.append((client, model, name))
        _log.info("lecture-content 已配置 %s", name)
    return fallbacks


def _chat_json(
    client: OpenAICompatClient,
    model: str,
    system: str,
    user: str,
    temperature: float,
    timeout: float,
) -> str:
    return client.chat_text_json(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=temperature,
        timeout=timeout,
    )


def _cap_workers(n_tasks: int, raw: Any) -> int:
    if raw is None or (isinstance(raw, str) and not str(raw).strip()):
        w = min(8, (os.cpu_count() or 4) * 2)
    else:
        w = int(raw)
    w = max(1, w)
    return min(w, max(1, n_tasks))


def _build_lc_by_bucket_from_parsed(
    parsed: list[dict[str, Any]],
    chunk: list[dict[str, Any]],
) -> dict[str, tuple[str, str]]:
    """LLM ``items`` 与输入 chunk 逐条同序对应，用输入行的聚合键写入。"""
    by_out: dict[str, tuple[str, str]] = {}
    for row, it in zip(chunk, parsed):
        bk = _bucket_key(row)
        if not bk:
            continue
        by_out[bk] = (
            str(it.get("要点", "") or "").strip(),
            str(it.get("讲课内容", "") or "").strip(),
        )
    return by_out


def _bucket_key(row: dict[str, Any]) -> str:
    """各章题号都从 1 开始时，题号+题型不足以区分，故带上章节。"""
    bk = row_aggregate_key(row)
    if not bk:
        return ""
    chapter = str(row.get("章节标题") or row.get("章节") or "").strip()
    return f"§{chapter}§{bk}" if chapter else bk


def _lc_of(mapping: dict[str, tuple[str, str]], row: dict[str, Any]) -> tuple[str, str]:
    """先按章节键查找；没有章节或旧版无章节记录时退回题号+题型。"""
    return mapping.get(_bucket_key(row)) or mapping.get(row_aggregate_key(row)) or ("", "")


def _parse_items_json(raw: str) -> list[dict[str, Any]]:
    s = raw.strip()
    if s.startswith("```"):
        lines = s.split("\n")
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines)
    data = parse_json_object(s)
    it = data.get("items")
    if not isinstance(it, list):
        return []
    return [cast(dict[str, Any], x) for x in it if isinstance(x, dict)]


def append_lecture_content_tihao_csv(path: Path, rows: list[dict[str, Any]]) -> int:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = _STREAM_BY_TIHAO
    needs_header = not path.exists() or path.stat().st_size <= 0
    w = 0
    with path.open("a", encoding="utf-8-sig", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(columns), extrasaction="ignore")
        if needs_header:
            wr.writeheader()
        for row in rows:
            o = {k: ("" if row.get(k) is None else str(row.get(k) or "")) for k in columns}
            wr.writerow(o)
            w += 1
        f.flush()
    return w


def load_done_tihao_from_lecture_content_csv(path: Path) -> set[str]:
    """仅当「要点」「讲课内容」均非空时视为该行已成功，可跳过 LLM。"""
    p = path.resolve()
    if not p.exists():
        return set()
    done: set[str] = set()
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            r = csv.DictReader(f)
            for row in r:
                if not row:
                    continue
                bk = row_aggregate_key(row)
                pt = str(row.get("要点", "") or "").strip()
                lc = str(row.get("讲课内容", "") or "").strip()
                if bk and pt and lc:
                    done.add(bk)
    except OSError:
        return set()
    return done


def append_lecture_content_row_csv(path: Path, rows: list[dict[str, Any]]) -> int:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = _STREAM_BY_ROW
    needs_header = not path.exists() or path.stat().st_size <= 0
    w = 0
    with path.open("a", encoding="utf-8-sig", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(columns), extrasaction="ignore")
        if needs_header:
            wr.writeheader()
        for row in rows:
            o = {k: ("" if row.get(k) is None else str(row.get(k) or "")) for k in columns}
            wr.writerow(o)
            w += 1
        f.flush()
    return w


def load_done_rownums_from_lecture_content_csv(path: Path) -> set[int]:
    """仅当「要点」「讲课内容」均非空时视为该行已成功。"""
    p = path.resolve()
    if not p.exists():
        return set()
    done: set[int] = set()
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            r = csv.DictReader(f)
            for row in r:
                if not row:
                    continue
                s = str(row.get("行号", "") or "").strip()
                pt = str(row.get("要点", "") or "").strip()
                lc = str(row.get("讲课内容", "") or "").strip()
                if s.isdigit() and pt and lc:
                    done.add(int(s))
    except OSError:
        return set()
    return done


def _load_lc_map_from_tihao_csv(path: Path) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    if not path.exists():
        return out
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            r = csv.DictReader(f)
            for row in r:
                if not row:
                    continue
                bk = row_aggregate_key(row)
                if not bk:
                    continue
                out[bk] = (
                    str(row.get("要点", "") or ""),
                    str(row.get("讲课内容", "") or ""),
                )
    except OSError:
        pass
    return out


def _load_lc_map_from_row_csv(path: Path) -> dict[int, tuple[str, str, str]]:
    """行号 -> (题号, 要点, 讲课内容)"""
    out: dict[int, tuple[str, str, str]] = {}
    if not path.exists():
        return out
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            r = csv.DictReader(f)
            for row in r:
                if not row:
                    continue
                s = str(row.get("行号", "") or "").strip()
                if not s.isdigit():
                    continue
                rn = int(s)
                out[rn] = (
                    str(row.get("题号", "") or ""),
                    str(row.get("要点", "") or ""),
                    str(row.get("讲课内容", "") or ""),
                )
    except OSError:
        pass
    return out


def _merge_lc_into_refined_rows(
    rows: list[dict[str, Any]], by_bucket: dict[str, tuple[str, str]]
) -> None:
    for row in rows:
        pt, lc = _lc_of(by_bucket, row)
        row["要点"] = pt
        row["讲课内容"] = lc


def _merge_lc_xlsx_rows(
    headers: list[str],
    data: list[tuple[int, dict[str, str]]],
    by_row: dict[int, tuple[str, str, str]],
) -> tuple[list[str], list[dict[str, str]]]:
    h2 = list(headers)
    for col in ("要点", "讲课内容"):
        if col not in h2:
            h2.append(col)
    out_rows: list[dict[str, str]] = []
    for rnum, d in data:
        row = {k: (d.get(k) or "") for k in h2}
        ir = int(rnum)
        if ir in by_row:
            _, pt, lc = by_row[ir]
        else:
            pt = str(d.get("要点") or "")
            lc = str(d.get("讲课内容") or "")
        row["要点"] = pt
        row["讲课内容"] = lc
        out_rows.append({k: row.get(k, "") for k in h2})
    return h2, out_rows


def run_lecture_content_on_refined_rows(
    rows: list[dict[str, Any]],
    *,
    out_docx: Path | None = None,
    out_xlsx: Path | None = None,
    out_csv: Path | None = None,
    out_jsonl: Path | None = None,
    write_stream_csv: bool = True,
    write_xlsx: bool = True,
    write_jsonl: bool = True,
    config_path: Path | None = None,
    model: str | None = None,
    max_workers: int | None = None,
    on_progress: Any | None = None,
    routes: ModelRoutes | None = None,
    cancel_event: Event | None = None,
    paused: Callable[[], bool] | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    对已拆题行列表生成「要点」「讲课内容」，并写入讲义 Word。

    默认另存 xlsx 与流式 CSV（按题号断点续跑）。``write_*=False`` 时仅保留 docx 等所需产物。
    """
    cfg = load_config(config_path) if options is None else pipeline_config(options)
    primary, *backups = model_endpoints("llm", cfg, override=model, routes=routes)
    if not primary.api_key:
        raise ValueError("未配置 LLM_API_KEY：请在 .env 中设置 LLM_BASE_URL 与 LLM_API_KEY")

    lcfg = dict(cfg.get("lecture_content") or {})
    rcfg = dict(cfg.get("refine") or {})
    include_lecture_tips = False
    text_model = primary.model
    web_search = bool(lcfg.get("web_search", False))
    temp = float(lcfg.get("temperature", 0.4))
    timeout = float(
        lcfg.get("timeout_seconds", rcfg.get("timeout_seconds", 300.0) or 300.0) or 300.0
    )

    default_headers: dict[str, str] | None = None
    burl = primary.base_url or ""
    if web_search and "dashscope" in burl.lower():
        default_headers = {"X-DashScope-Enable-Internet-Search": "enable"}

    fallback_llms = _fallback_clients(web_search, backups)
    route_state = RouteState(policy=primary.policy)

    xout = out_xlsx.resolve() if out_xlsx is not None else None
    if out_docx is not None:
        dout = out_docx.resolve()
    elif xout is not None:
        dout = (xout.parent / f"{xout.stem}_讲课稿.docx").resolve()
    else:
        raise ValueError("须指定 out_docx，或同时指定 out_xlsx 以推导 docx 路径")

    use_csv = write_stream_csv
    cout: Path | None = None
    if use_csv:
        if out_csv is not None:
            cout = out_csv.resolve()
        elif xout is not None:
            cout = (xout.parent / f"{xout.stem}_lecture_content_stream.csv").resolve()
        else:
            cout = (dout.parent / f"{dout.stem}_lecture_content_stream.csv").resolve()

    jout: Path | None = None
    if write_jsonl:
        if out_jsonl is not None:
            jout = out_jsonl.resolve()
        elif xout is not None:
            jout = (xout.parent / f"{xout.stem}_lecture_content.jsonl").resolve()
        else:
            jout = (dout.parent / f"{dout.stem}_lecture_content.jsonl").resolve()

    complete_buckets: set[str] = set()
    by_bucket: dict[str, tuple[str, str]] = {}
    if cout is not None:
        complete_buckets = load_done_tihao_from_lecture_content_csv(cout)
        by_bucket = _load_lc_map_from_tihao_csv(cout)

    for row in rows:
        bk = _bucket_key(row)
        if not bk:
            continue
        if bk in by_bucket:
            continue
        p0 = str(row.get("要点") or "").strip()
        l0 = str(row.get("讲课内容") or "").strip()
        if p0 or l0:
            by_bucket[bk] = (p0, l0)

    work: list[dict[str, Any]] = []
    for row in rows:
        bk = _bucket_key(row)
        th = str(row.get("题号") or "").strip()
        _, q, a = qa_from_export_row(row)
        if not bk and not (q or a):
            continue
        if bk and (bk in complete_buckets or row_aggregate_key(row) in complete_buckets):
            continue
        if bk:
            pt0, lc0 = _lc_of(by_bucket, row)
            if pt0.strip() and lc0.strip():
                continue
        if not (q or a):
            continue
        work.append(row)

    lsys = lecture_content_system()
    total = len(work)
    flat_log: list[dict[str, Any]] = []
    failures: dict[int, str] = {}
    n_batches = 0
    max_rw = 0

    if total > 0:
        if max_workers is not None:
            raw_max_workers = max_workers
        else:
            raw_max_workers = lcfg.get("max_workers", rcfg.get("max_workers"))
        chunk_size = 1
        batches: list[tuple[int, int, int]] = []
        for batch_idx, st in enumerate(range(0, total, chunk_size), start=1):
            ed = min(total, st + chunk_size)
            batches.append((batch_idx, st, ed))
        n_batches = len(batches)
        max_rw = _cap_workers(n_batches, raw_max_workers)
        _log.info(
            "lecture-content 待处理题=%s，ThreadPoolExecutor max_workers=%s（%s 题各 1 次 LLM 请求，并行执行）",
            total,
            max_rw,
            n_batches,
        )
        csv_lock = Lock()
        prog_lock = Lock()
        n_done = 0

        def _generate(bix: int, st: int, ed: int) -> None:
            chunk = work[st:ed]
            items: list[dict[str, str]] = []
            for row in chunk:
                th, q, a = qa_from_export_row(row)
                qt = str(row.get("题目类型") or "").strip()
                rec: dict[str, str] = {"题号": th, "问题": q, "解析": a}
                if qt:
                    rec["题目类型"] = qt
                items.append(rec)
            c = OpenAICompatClient.for_endpoint(primary, default_headers=default_headers)
            up = lecture_content_user_payload_by_tihao(
                batch_id=f"{dout.name} #{bix}/{n_batches}",
                items=items,
                web_search=web_search,
            )

            content = call_with_failover_timeout(
                partial(_chat_json, c, text_model, lsys, up, temp),
                label=f"lecture-content batch={bix}/{n_batches}",
                base_timeout_s=float(timeout),
                state=route_state,
                log=_log,
                primary_name=text_model,
                fallbacks=[
                    (partial(_chat_json, client, backup_model, lsys, up, temp), name)
                    for client, backup_model, name in fallback_llms
                ],
            )
            try:
                parsed = _parse_items_json(content)
            except json.JSONDecodeError as e:
                if wait_unpaused(pause=paused, cancel=cancel_event):
                    return
                saved = ''
                if options is None or options.get('storage.keep_invalid', True):
                    invalid_dir = dout.parent / 'lecture_content_invalid_json'
                    invalid_dir.mkdir(parents=True, exist_ok=True)
                    invalid_path = invalid_dir / f'batch_{bix:04d}.txt'
                    safe_content = content
                    for endpoint in (primary, *backups):
                        if endpoint.api_key:
                            safe_content = safe_content.replace(endpoint.api_key, '[已隐藏]')
                    invalid_path.write_text(safe_content, encoding='utf-8')
                    saved = f'，原始回复已保存至 {invalid_path}'
                if not lcfg.get('repair_json', True):
                    raise ValueError(f'JSON 解析失败，自动修复已关闭{saved}') from e
                _log.warning(
                    "lecture-content batch=%s/%s JSON 解析失败%s；尝试调用 LLM 修复: %s",
                    bix,
                    n_batches,
                    saved,
                    e,
                )
                sys_p, usr_p = lecture_content_repair_prompts(raw=content)

                repaired = call_with_failover_timeout(
                    partial(_chat_json, c, text_model, sys_p, usr_p, 0.0),
                    label=f"lecture-content JSON 修复 batch={bix}/{n_batches}",
                    base_timeout_s=float(timeout),
                    state=route_state,
                    primary_tries=1,
                    fallback_tries=1,
                    log=_log,
                    primary_name=text_model,
                    fallbacks=[
                        (partial(_chat_json, client, backup_model, sys_p, usr_p, 0.0), name)
                        for client, backup_model, name in fallback_llms
                    ],
                )
                parsed = _parse_items_json(repaired)
                if parsed and all(item.get("要点") and item.get("讲课内容") for item in parsed):
                    _log.info("lecture-content batch=%s/%s JSON 修复成功", bix, n_batches)

            by_out = _build_lc_by_bucket_from_parsed(parsed, chunk)
            flat_csv = []
            for row in chunk:
                th, _, _ = qa_from_export_row(row)
                pt, lc = _lc_of(by_out, row)
                if not pt or not lc:
                    raise ValueError("模型未返回完整的要点和讲课内容")
                flat_csv.append({"题号": th, "题目类型": row.get("题目类型") or "未知", "要点": pt, "讲课内容": lc})
            if cout is not None:
                try:
                    with csv_lock:
                        append_lecture_content_tihao_csv(cout, flat_csv)
                except Exception as e:  # noqa: BLE001
                    _log.warning("写讲课内容 CSV 失败: %s", e)
            with prog_lock:
                if options is not None and not options.get('lecture_scan.assemble.dedup', True):
                    # 关闭去重时题号和题型可能相同，必须依输入行回填，避免互相覆盖。
                    for row, rec in zip(chunk, flat_csv):
                        row['要点'], row['讲课内容'] = rec['要点'], rec['讲课内容']
                else:
                    by_bucket.update(by_out)
                flat_log.extend(flat_csv)

        def _one_batch(bix: int, st: int, ed: int) -> None:
            nonlocal n_done
            if wait_unpaused(pause=paused, cancel=cancel_event):
                return
            try:
                _generate(bix, st, ed)
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    return
                number = str(work[st].get("题号") or bix)[:32]
                with prog_lock:
                    failures[st] = f"第 {number} 题"
                _log.error("第 %s 题生成讲义失败：%s", number, exc)
            with prog_lock:
                if cancel_event is not None and cancel_event.is_set():
                    return
                n_done += ed - st
                if on_progress is not None:
                    try:
                        on_progress(n_done, total)
                    except Exception:
                        _log.warning("无法更新讲义生成进度。")

        if max_rw <= 1 or n_batches <= 1:
            for bix, st, ed in batches:
                _one_batch(bix, st, ed)
                if cancel_event is not None and cancel_event.is_set():
                    break
        else:
            with ThreadPoolExecutor(max_workers=max_rw) as ex:
                futs = [ex.submit(_one_batch, bix, st, ed) for bix, st, ed in batches]
                for f in as_completed(futs):
                    f.result()

    failed_items = [failures[i] for i in sorted(failures)]
    stats = {"failed_questions": len(failed_items), "failed_items": failed_items}
    if wait_unpaused(pause=paused, cancel=cancel_event):
        return {**stats, "n_pending": total, "out_docx": "", "cancelled": True}
    if rows and len(failures) == len(rows):
        raise LectureStageError("所有题目均未生成讲课内容，未导出空讲义。", n_questions=len(rows), **stats)
    if options is None or options.get('lecture_scan.assemble.dedup', True):
        _merge_lc_into_refined_rows(rows, by_bucket)
    for i in failures:
        work[i]["讲课内容"] = "【本题生成失败，请重新处理】"
    if jout is not None:
        jout.parent.mkdir(parents=True, exist_ok=True)
        j_full: list[dict[str, Any]] = []
        for row in rows:
            th, _, _ = qa_from_export_row(row)
            j_full.append(
                {
                    "题号": th,
                    "要点": str(row.get("要点") or ""),
                    "讲课内容": str(row.get("讲课内容") or ""),
                }
            )
        jout.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in j_full) + ("\n" if j_full else ""),
            encoding="utf-8",
        )
    if write_xlsx and xout is not None:
        write_refined_rows_to_xlsx(
            xout,
            rows,
            include_lecture_tips=include_lecture_tips,
            include_lecture_content=True,
        )
    extra: dict[str, Any] = {}
    if options is None:
        write_lecture_handout_docx(dout, rows)
    else:
        from mm_qbank.desktop_export import export_lecture

        extra = export_paths(export_lecture(dout, rows, options))
    return {
        **stats,
        "partial": bool(failed_items),
        "n_pending": total,
        "n_stream_rows": len(flat_log),
        "n_batches": n_batches,
        "max_workers": max_rw if total > 0 else 0,
        "out_xlsx": str(xout) if xout is not None else "",
        "out_csv": str(cout) if cout is not None else "",
        "out_docx": str(dout),
        "out_jsonl": str(jout) if jout is not None else "",
        "model": text_model,
        "web_search": web_search,
        **extra,
    }


def run_lecture_content_from_xlsx(
    *,
    in_xlsx: Path,
    out_xlsx: Path | None = None,
    out_csv: Path | None = None,
    out_docx: Path | None = None,
    out_jsonl: Path | None = None,
    config_path: Path | None = None,
    model: str | None = None,
    on_progress: Any | None = None,
) -> dict[str, Any]:
    """从结果 xlsx 批注「要点」「讲课内容」，另存 xlsx + 讲义 docx（流式 CSV 按行号续跑）。"""
    cfg = load_config(config_path)
    primary, *backups = model_endpoints("llm", cfg, override=model)
    if not primary.api_key:
        raise ValueError("未配置 LLM_API_KEY：请在 .env 中设置 LLM_BASE_URL 与 LLM_API_KEY")

    lcfg = dict(cfg.get("lecture_content") or {})
    rcfg = dict(cfg.get("refine") or {})
    text_model = primary.model
    web_search = bool(lcfg.get("web_search", False))
    temp = float(lcfg.get("temperature", 0.4))
    timeout = float(
        lcfg.get("timeout_seconds", rcfg.get("timeout_seconds", 300.0) or 300.0) or 300.0
    )

    default_headers: dict[str, str] | None = None
    burl = primary.base_url or ""
    if web_search and "dashscope" in burl.lower():
        default_headers = {"X-DashScope-Enable-Internet-Search": "enable"}

    fallback_llms = _fallback_clients(web_search, backups)
    route_state_x = RouteState(policy=primary.policy)

    src = in_xlsx.resolve()
    if not src.is_file():
        raise FileNotFoundError(f"未找到 xlsx: {src}")

    base = src.stem
    _dir = src.parent
    xout = (out_xlsx or (_dir / f"{base}_lecture_content.xlsx")).resolve()
    cout = (out_csv or (_dir / f"{base}_lecture_content_stream.csv")).resolve()
    dout = (out_docx or (xout.parent / f"{xout.stem}_讲课稿.docx")).resolve()
    jout = (out_jsonl or (_dir / f"{base}_lecture_content.jsonl")).resolve()

    done_rows = load_done_rownums_from_lecture_content_csv(cout)
    by_row = _load_lc_map_from_row_csv(cout)

    headers, data = read_result_xlsx(src)
    if not data:
        raise ValueError("xlsx 中无数据行（或表为空）")

    work: list[tuple[int, dict[str, str]]] = []
    for excel_row, d in data:
        if int(excel_row) in done_rows:
            continue
        t, q, a = qa_from_export_row(d)
        if not (t or q or a):
            continue
        work.append((excel_row, d))

    lsys = lecture_content_system()
    total = len(work)
    flat_log: list[dict[str, Any]] = []
    n_batches = 0

    if total > 0:
        raw_max_workers = lcfg.get("max_workers", rcfg.get("max_workers"))
        chunk_size = 1
        batches: list[tuple[int, int, int]] = []
        for batch_idx, st in enumerate(range(0, total, chunk_size), start=1):
            ed = min(total, st + chunk_size)
            batches.append((batch_idx, st, ed))
        n_batches = len(batches)
        max_rw = _cap_workers(n_batches, raw_max_workers)
        csv_lock = Lock()
        prog_lock = Lock()
        n_done = 0

        def _one_batch(bix: int, st: int, ed: int) -> None:
            nonlocal n_done
            chunk = work[st:ed]
            items: list[dict[str, str | int]] = []
            for excel_row, d in chunk:
                t, q, a = qa_from_export_row(d)
                qt = str(d.get("题目类型") or "").strip()
                rec2: dict[str, str | int] = {
                    "行号": int(excel_row),
                    "题号": t,
                    "问题": q,
                    "解析": a,
                }
                if qt:
                    rec2["题目类型"] = qt
                items.append(rec2)
            c = OpenAICompatClient.for_endpoint(primary, default_headers=default_headers)
            up = lecture_content_user_payload_by_row(
                batch_id=f"{Path(src).name} #{bix}/{n_batches}",
                items=items,
                web_search=web_search,
            )

            content = call_with_failover_timeout(
                partial(_chat_json, c, text_model, lsys, up, temp),
                label=f"lecture-content(xlsx) batch={bix}/{n_batches}",
                base_timeout_s=float(timeout),
                state=route_state_x,
                log=_log,
                primary_name=text_model,
                fallbacks=[
                    (partial(_chat_json, client, backup_model, lsys, up, temp), name)
                    for client, backup_model, name in fallback_llms
                ],
            )
            try:
                parsed = _parse_items_json(content)
            except json.JSONDecodeError as e:
                _log.warning(
                    "lecture-content(xlsx) batch=%s/%s JSON 解析失败，整段回复写入「讲课内容」（要点留空）: %s",
                    bix,
                    n_batches,
                    e,
                )
                parsed = None

            flat_csv: list[dict[str, Any]]
            if parsed is None:
                raw_lc = content.strip()
                flat_csv = []
                for excel_row, d in chunk:
                    t, _, _ = qa_from_export_row(d)
                    flat_csv.append(
                        {
                            "行号": int(excel_row),
                            "题号": t,
                            "要点": "",
                            "讲课内容": raw_lc,
                        }
                    )
            else:
                by_out: dict[int, tuple[str, str]] = {}
                for it in parsed:
                    rk = it.get("行号")
                    try:
                        rnum = int(rk)  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        continue
                    by_out[rnum] = (
                        str(it.get("要点", "") or "").strip(),
                        str(it.get("讲课内容", "") or "").strip(),
                    )

                flat_csv = []
                for excel_row, d in chunk:
                    t, _, _ = qa_from_export_row(d)
                    pt, lc = by_out.get(int(excel_row), ("", ""))
                    flat_csv.append(
                        {
                            "行号": int(excel_row),
                            "题号": t,
                            "要点": pt,
                            "讲课内容": lc,
                        }
                    )
            try:
                with csv_lock:
                    append_lecture_content_row_csv(cout, flat_csv)
            except Exception as e:  # noqa: BLE001
                _log.warning("写讲课内容 CSV 失败: %s", e)
            else:
                for rec in flat_csv:
                    rn = int(rec["行号"])
                    ptk = str(rec.get("要点", "") or "").strip()
                    ltk = str(rec.get("讲课内容", "") or "").strip()
                    by_row[rn] = (
                        str(rec.get("题号", "") or ""),
                        ptk,
                        ltk,
                    )
                    if ptk and ltk:
                        done_rows.add(rn)
                for _ in flat_csv:
                    with prog_lock:
                        n_done += 1
                    if on_progress is not None:
                        try:
                            on_progress(n_done, total)
                        except Exception:  # noqa: BLE001
                            pass
                for r in flat_csv:
                    flat_log.append(cast(dict[str, Any], r))

        if max_rw <= 1 or n_batches <= 1:
            for bix, st, ed in batches:
                _one_batch(bix, st, ed)
        else:
            with ThreadPoolExecutor(max_workers=max_rw) as ex:
                futs = [ex.submit(_one_batch, bix, st, ed) for bix, st, ed in batches]
                for f in as_completed(futs):
                    f.result()

    h_final, x_rows = _merge_lc_xlsx_rows(headers, data, by_row)
    jout.parent.mkdir(parents=True, exist_ok=True)
    j_full: list[dict[str, Any]] = []
    for excel_row, d in data:
        t, _, _ = qa_from_export_row(d)
        _, pt, lc = by_row.get(int(excel_row), ("", "", ""))
        if int(excel_row) not in by_row:
            pt = str(d.get("要点") or "")
            lc = str(d.get("讲课内容") or "")
        j_full.append({"行号": excel_row, "题号": t, "要点": pt, "讲课内容": lc})
    jout.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in j_full) + ("\n" if j_full else ""),
        encoding="utf-8",
    )
    write_lecture_tips_xlsx(xout, h_final, x_rows)
    handout_rows: list[dict[str, Any]] = []
    for excel_row, d in data:
        ir = int(excel_row)
        if ir in by_row:
            _, pt, lc = by_row[ir]
        else:
            pt = str(d.get("要点") or "")
            lc = str(d.get("讲课内容") or "")
        handout_rows.append(
            {
                "题号": qa_from_export_row(d)[0],
                "修正后问题": d.get("修正后问题") or "",
                "原问题": d.get("原问题") or "",
                "修正后解析": d.get("修正后解析") or "",
                "原解析": d.get("原解析") or "",
                "要点": pt,
                "讲课内容": lc,
            }
        )
    write_lecture_handout_docx(dout, handout_rows)

    return {
        "n_pending_rows": total,
        "n_stream_rows": len(flat_log),
        "n_batches": n_batches,
        "out_xlsx": str(xout),
        "out_csv": str(cout),
        "out_docx": str(dout),
        "out_jsonl": str(jout),
        "model": text_model,
        "web_search": web_search,
        "in_xlsx": str(src),
    }
