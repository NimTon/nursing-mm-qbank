from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

from mm_qbank.config import ModelRoutes, load_config, model_endpoints, project_root
from mm_qbank.io.xlsx_out import write_refined_rows_to_xlsx
from mm_qbank.llm.client import OpenAICompatClient
from mm_qbank.llm.failover import RouteState, call_with_failover_timeout
from mm_qbank.llm.jsonutil import parse_json_object
from mm_qbank.pipeline.lecture_content_run import (
    LectureStageError, export_paths, pipeline_config, run_lecture_content_on_refined_rows,
)
from mm_qbank.pipeline.refine_run import run_refine_on_rows
from mm_qbank.pipeline.scan_common import cap_workers, content_type, wait_unpaused
from mm_qbank.pipeline.vlm_merge import aggregate_bucket_key
from mm_qbank.pipeline.scan_pages import list_input_images, page_id_for
from mm_qbank.preprocess.image import preprocess_image
from mm_qbank.prompts_loader import lecture_scan_assemble_prompts, lecture_scan_vlm_prompts

_log = logging.getLogger(__name__)

_SCAN_SUBDIR = "scan_pages"
_SCAN_MANIFEST = "scan_pages.jsonl"
_PAGE_MARKER = "=== 页码 {page} ==="
StageCallback = Callable[[str, dict[str, Any]], None]


class _AssemblyCancelled(ValueError):
    """拆题调用的取消信号，由上层转为 cancelled 结果。"""

# 后处理兜底：去掉常见培训机构噪音行
_NOISE_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"启峻", re.I),
    re.compile(r"让梦想起飞", re.I),
    re.compile(r"祝您考试成功", re.I),
    re.compile(r"报名热线|咨询热线", re.I),
    re.compile(r"1[3578]\d{9}"),  # 常见手机号段
)


def _strip_wrapping_artifacts(s: str) -> str:
    t = s.strip()
    if t.startswith("```"):
        lines = t.split("\n")
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines)
    return t.rstrip()


def parse_page_number_for_sort(页码: str, *, file_order: int) -> tuple[int, int]:
    """返回 (主排序键, 次键)。无页码时用极大主键 + 文件顺序。"""
    s = str(页码 or "").strip()
    nums = re.findall(r"\d+", s)
    if nums:
        return (int(nums[-1]), file_order)
    return (10**9, file_order)


def filter_noise_lines(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        t = str(line or "").strip()
        if not t:
            continue
        if any(p.search(t) for p in _NOISE_LINE_PATTERNS):
            continue
        out.append(t)
    return out


def _parse_scan_vlm_response(
    raw: str,
) -> tuple[str, str, list[str], dict[str, Any] | None]:
    try:
        s = _strip_wrapping_artifacts(raw)
        data = parse_json_object(s)
    except Exception:  # noqa: BLE001
        return "", "", [], {"parse_error": "json"}
    if not isinstance(data, dict):
        return "", "", [], {"parse_error": "not_object"}
    page_no = str(data.get("页码", data.get("page_number", "")) or "").strip()
    chapter = str(
        data.get("章节标题", data.get("chapter_title", data.get("章节", ""))) or ""
    ).strip()
    raw_lines = data.get("lines")
    if not isinstance(raw_lines, list):
        raw_lines = data.get("识别内容") or data.get("content")
    if not isinstance(raw_lines, (str, list)):
        return page_no, chapter, [], {"parse_error": "missing_lines"}
    lines: list[str] = []
    if isinstance(raw_lines, list):
        for x in raw_lines:
            if x is None:
                continue
            t = str(x).replace("\r\n", "\n").strip()
            if t:
                lines.append(t)
    elif isinstance(raw_lines, str) and raw_lines.strip():
        lines = [ln.strip() for ln in raw_lines.replace("\r\n", "\n").split("\n") if ln.strip()]
    lines = filter_noise_lines(lines)
    return page_no, chapter, lines, None


def _read_scan_manifest(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"识别清单第 {number} 行损坏，请重新识别。") from exc
        if not isinstance(row, dict):
            raise ValueError(f"识别清单第 {number} 行无效，请重新识别。")
        rows.append(row)
    return rows


def _manifest_out_root(manifest_path: Path) -> Path:
    return manifest_path.parent.parent.resolve()


def sanitize_chapter_title_for_filename(title: str) -> str:
    """章节标题 → 安全文件名（不含扩展名）。"""
    s = str(title or "").strip()
    if not s:
        return ""
    s = re.sub(r'[\\/:*?"<>|]+', "_", s)
    s = re.sub(r"\s+", "_", s)
    s = s.strip("._")
    return s[:80]


def resolve_export_chapter_title(pages: list[dict[str, Any]]) -> str:
    """按阅读顺序取首个非空章节标题（用于讲义 Word 文件名）。"""
    for row in sort_scan_pages(pages):
        t = str(row.get("章节标题") or "").strip()
        if t:
            return t
    return ""


def lecture_scan_handout_docx_path(out_dir: Path, chapter_title: str) -> Path:
    safe = sanitize_chapter_title_for_filename(chapter_title)
    if safe:
        return (out_dir / f"{safe}_讲课稿.docx").resolve()
    return (out_dir / "lecture_scan_讲课稿.docx").resolve()


def detect_resume_state(out_dir: Path) -> dict[str, Any]:
    """检查流水线输出目录中已有的中间产物，判断断点续跑可跳过哪些阶段。

    返回字段：
    - ``resumable``：目录看起来是流水线输出目录（存在任一阶段产物）
    - ``has_scan`` / ``n_pages``：``scan_pages/scan_pages.jsonl`` 是否已有 VLM 识别结果
    - ``has_assemble`` / ``n_items``：``assembled_questions.json`` 是否已有拆题结果
    - ``has_docx`` / ``docx``：讲义 Word（教师讲解分支最终产物）是否已生成
    - ``has_xlsx`` / ``xlsx``：修正 xlsx（题目修正分支最终产物）是否已生成
    - ``items``：已有拆题结果（供续跑直接使用）
    - ``manifest``：识别清单路径（可能为空串）
    """
    out = Path(out_dir)
    man = out / _SCAN_SUBDIR / _SCAN_MANIFEST
    if (out / 'scan_errors.json').exists():
        raise ValueError('上次识别跳过了失败图片，请重新选择原图目录处理。')
    man_rows: list[dict[str, Any]] = _read_scan_manifest(man) if man.is_file() else []
    if man_rows and len(man_rows) != man_rows[0].get("total_pages", len(man_rows)):
        raise ValueError("上次图片识别未完成，请重新选择原图目录。")
    items: list[dict[str, Any]] = []
    assembled = out / "assembled_questions.json"
    if assembled.is_file():
        try:
            data = json.loads(assembled.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = None
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            items = [
                x
                for x in data["items"]
                if isinstance(x, dict) and str(x.get("问题") or x.get("stem") or "").strip()
            ]
    docx = next(iter(sorted(out.glob("*_讲课稿.docx"))), None)
    xlsx = next(iter(sorted(out.glob("*_修正.xlsx"))), None)
    has_scan = bool(man_rows)
    has_assemble = bool(items) and not (out / "assemble_errors.json").exists()
    return {
        "resumable": has_scan or has_assemble or docx is not None or xlsx is not None,
        "has_scan": has_scan,
        "n_pages": len(man_rows),
        "has_assemble": has_assemble,
        "n_items": len(items),
        "has_docx": docx is not None and not (out / "lecture_errors.json").exists(),
        "docx": str(docx) if docx else "",
        "has_xlsx": xlsx is not None,
        "xlsx": str(xlsx) if xlsx else "",
        "items": items,
        "manifest": str(man.resolve()) if man.is_file() else "",
    }


def sort_scan_pages(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按文件顺序（file_order，即输入图片顺序）排序。

    不再按 VLM 识别的页码排序：页码偶发识别错误（如 111→11、漏读）会把
    整批页面排到错误位置，导致拆题结果乱序。输入图片本身顺序可靠。
    """
    return sorted(
        ({**row, "file_order": int(row.get("file_order") or i)} for i, row in enumerate(rows, start=1)),
        key=lambda r: r["file_order"],
    )


def build_concatenated_raw_text(pages: list[dict[str, Any]], *, work: Path) -> str:
    """按已排序页读取 scan json 中的 lines 并拼接。"""
    parts: list[str] = []
    root = work.resolve()
    for row in pages:
        page_no = str(row.get("页码") or "").strip() or "?"
        rel = str(row.get("scan_file") or row.get("structured_file") or "").replace("\\", "/")
        p = (root / rel).resolve()
        if not rel or not p.is_relative_to(root) or not p.is_file():
            raise ValueError(f"第 {page_no} 页的识别文件缺失，请重新识别。")
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ValueError(f"第 {page_no} 页的识别文件无法读取，请重新识别。") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("lines"), list):
            raise ValueError(f"第 {page_no} 页的识别文件格式异常，请重新识别。")
        lines = filter_noise_lines([str(x) for x in doc["lines"] if str(x).strip()])
        marker = _PAGE_MARKER.format(page=page_no)
        parts.append(marker)
        parts.extend(lines)
    return "\n".join(parts)


def _scan_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    return dict(cfg.get("lecture_scan") or {})


# ``=== 页码 xxx ===`` 分隔行
_PAGE_MARKER_RE = re.compile(r"^===\s*页码\s+(\S+)\s*===")


def split_raw_text_by_page(raw_text: str) -> list[tuple[str, str]]:
    """拼接原文 → [(页码, 该页文本)]；页码为空时用 ``页N`` 占位。"""
    pages: list[tuple[str, str]] = []
    cur_no = ""
    cur_lines: list[str] = []
    for line in raw_text.split("\n"):
        m = _PAGE_MARKER_RE.match(line.strip())
        if m:
            if cur_lines:
                pages.append((cur_no or f"页{len(pages) + 1}", "\n".join(cur_lines)))
            cur_no = m.group(1)
            cur_lines = []
        else:
            cur_lines.append(line)
    if cur_lines:
        pages.append((cur_no or f"页{len(pages) + 1}", "\n".join(cur_lines)))
    return pages


def build_window_batches(
    pages: list[tuple[str, str]], *, supplement_pages: int
) -> list[tuple[int, list[tuple[str, str]]]]:
    """滑窗切分：窗口 i = [页 i, 页 i+supplement]，输出归属主页 i。

    每个页都会作为一次「主页」（相邻窗口重叠 supplement 页），跨页截断的题
    由「题目开始的页」所在窗口负责识别，不重不漏。
    """
    n = len(pages)
    if n == 0:
        return []
    if supplement_pages < 1:
        raise ValueError("supplement_pages 必须 ≥ 1")
    windows: list[tuple[int, list[tuple[str, str]]]] = []
    for i in range(n):
        win = pages[i : min(n, i + 1 + supplement_pages)]
        windows.append((i, win))
    return windows


def build_window_raw_text(win: list[tuple[str, str]]) -> str:
    """窗口内各页文本 → 带 ``=== 页码 ===`` 分隔的拼接文本。"""
    parts: list[str] = []
    for no, body in win:
        parts.append(_PAGE_MARKER.format(page=no))
        parts.append(body)
    return "\n".join(parts)


def _resolve_scan_vlm_workers(cfg: dict[str, Any], n_tasks: int) -> int:
    lsc = _scan_cfg(cfg)
    raw = (lsc.get("vlm") or {}).get("max_workers")
    if raw is None:
        raw = (cfg.get("vlm") or {}).get("max_workers")
    return cap_workers(n_tasks, raw)


def _resolve_scan_lecture_workers(cfg: dict[str, Any], n_tasks: int) -> int:
    lsc = _scan_cfg(cfg)
    raw = (lsc.get("lecture") or {}).get("max_workers")
    if raw is None:
        raw = (cfg.get("lecture_content") or {}).get("max_workers")
    return cap_workers(n_tasks, raw)


def run_lecture_scan_vlm(
    *,
    input_dir: Path,
    out_dir: Path | None = None,
    config_path: Path | None = None,
    model: str | None = None,
    cancel_event: threading.Event | None = None,
    paused: Callable[[], bool] | None = None,
    on_page_done: Callable[[int, int], None] | None = None,
    recursive: bool = True,
    routes: ModelRoutes | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """阶段 1：每张图 VLM 输出页码 + 逐行原文。"""
    cfg = load_config(config_path) if options is None else pipeline_config(options)
    primary, *backups = model_endpoints("vlm", cfg, override=model, routes=routes)
    if not primary.api_key:
        raise ValueError("未配置 VLM_API_KEY")
    lsc = _scan_cfg(cfg)
    vlm_cfg = dict(lsc.get("vlm") or {})
    pre_cfg = dict(cfg.get("preprocess") or {})
    m_model = primary.model
    temp = float(vlm_cfg.get("temperature", cfg.get("vlm", {}).get("temperature", 0.1)))
    timeout = float(vlm_cfg.get("timeout_seconds", cfg.get("vlm", {}).get("timeout_seconds", 300.0)))
    use_pre = bool(vlm_cfg.get("use_preprocess", True))
    max_long_edge = int(pre_cfg.get('max_long_edge', 1000)) if options is not None else int(pre_cfg.get('max_long_edge') or 2000)

    root = project_root()
    out = (out_dir or (root / "data" / "out" / "lecture_scan")).resolve()
    out.mkdir(parents=True, exist_ok=True)
    images = list_input_images(input_dir, recursive=recursive)
    if not images:
        raise FileNotFoundError(f"目录中未找到图片: {input_dir}")

    p_sys, p_user = lecture_scan_vlm_prompts()
    fallback_vlms: list[tuple[int, OpenAICompatClient, str]] = []
    for number, endpoint in enumerate(backups, 1):
        client = OpenAICompatClient.for_endpoint(endpoint)
        fallback_vlms.append((number, client, endpoint.model))
        _log.info("lecture-scan 已配置第 %s 套备用 VLM：%s", number, endpoint.model)
    vlm_route = RouteState(policy=primary.policy)
    n_img = len(images)
    max_workers = _resolve_scan_vlm_workers(cfg, n_img)
    _log.info(
        "lecture-scan 阶段1 VLM：%s 张图，并行 max_workers=%s（预处理与 API 可并行，拆题前完成）",
        n_img,
        max_workers,
    )

    man_path = (out / _SCAN_SUBDIR / _SCAN_MANIFEST).resolve()
    man_path.parent.mkdir(parents=True, exist_ok=True)
    man_f = man_path.open("w", encoding="utf-8", newline="")
    manifest_rows: list[dict[str, Any]] = []
    cancelled = False
    _man_lock = threading.Lock()
    _pending: dict[int, dict[str, Any] | None] = {}
    failures: list[str] = []
    errors_path = out / 'scan_errors.json'
    skip_bad = vlm_cfg.get('on_error') == 'skip'
    _next_idx = 1

    def _stream_row(idx: int, row: dict[str, Any] | None) -> None:
        nonlocal _next_idx
        with _man_lock:
            _pending[idx] = row
            while _next_idx in _pending:
                r = _pending.pop(_next_idx)
                if r is None:
                    failures.append(f'图片「{images[_next_idx - 1].name}」')
                else:
                    man_f.write(json.dumps(r, ensure_ascii=False) + "\n")
                    man_f.flush()
                    manifest_rows.append(r)
                _next_idx += 1

    with man_f, tempfile.TemporaryDirectory(prefix="mm_qbank_lscan_") as tmp:
        tdir = Path(tmp)

        def _run_one(i: int, img_path: Path) -> tuple[int, dict[str, Any] | None, bool]:
            try:
                return _recognize(i, img_path)
            except Exception as exc:
                if not skip_bad:
                    raise
                if cancel_event is not None and cancel_event.is_set():
                    return i, None, True
                _log.error('图片「%s」识别失败，已跳过：%s', img_path.name, exc)
                return i, None, False

        def _recognize(i: int, img_path: Path) -> tuple[int, dict[str, Any] | None, bool]:
            if cancel_event is not None and cancel_event.is_set():
                return (i, None, True)
            if wait_unpaused(pause=paused, cancel=cancel_event):
                return (i, None, True)
            page_id = page_id_for(img_path, root=input_dir)
            if use_pre:
                pre_path = tdir / f"{page_id}_{threading.get_ident()}.png"
                preprocess_image(
                    img_path,
                    pre_path,
                    max_long_edge=max_long_edge,
                    deskew=pre_cfg.get("deskew"),
                    tone_mode=str(pre_cfg.get("tone_mode", "raw")),
                    auto_rotate_ocr=pre_cfg.get("auto_rotate_ocr"),
                    perspective=pre_cfg.get("perspective"),
                )
                body = pre_path.read_bytes()
                ctyp = "image/png"
            else:
                body = img_path.read_bytes()
                ctyp = content_type(img_path.suffix)
            if cancel_event is not None and cancel_event.is_set():
                return (i, None, True)
            cl = OpenAICompatClient.for_endpoint(primary)

            def _vlm_once(
                client: OpenAICompatClient, selected_model: str, recognition_tag: str
            ) -> Callable[[float], tuple[str, str, list[str], dict[str, Any] | None, str]]:
                def _do(tout: float) -> tuple[str, str, list[str], dict[str, Any] | None, str]:
                    raw_response = client.chat_vision(
                        model=selected_model,
                        system=p_sys,
                        user_text=p_user,
                        image_bytes=body,
                        content_type=ctyp,
                        temperature=temp,
                        timeout=float(tout),
                        response_format_json=True,
                    )
                    parsed_page, parsed_chapter, parsed_lines, parsed_extra = _parse_scan_vlm_response(raw_response)
                    if parsed_extra is not None:
                        raise ValueError(f"图片「{img_path.name}」识别结果解析失败，请检查模型返回格式。")
                    return parsed_page, parsed_chapter, parsed_lines, parsed_extra, recognition_tag

                return _do

            page_no, chapter, lines, extra, recognition = call_with_failover_timeout(
                _vlm_once(cl, m_model, "lecture_scan_vlm"),
                label=f"VLM 页面 {page_id}",
                base_timeout_s=float(timeout),
                state=vlm_route,
                log=_log,
                primary_name=m_model,
                fallbacks=[
                    (
                        _vlm_once(
                            client,
                            backup_model,
                            "lecture_scan_vlm_fallback" if number == 1 else f"lecture_scan_vlm_fallback_{number}",
                        ),
                        f"备用 VLM {number} ({backup_model})",
                    )
                    for number, client, backup_model in fallback_vlms
                ],
            )
            base = out / _SCAN_SUBDIR
            base.mkdir(parents=True, exist_ok=True)
            doc: dict[str, Any] = {
                "page_id": page_id,
                "页码": page_no,
                "章节标题": chapter,
                "lines": lines,
                "source_image": str(img_path.resolve()),
                "file_order": i,
            }
            if extra:
                doc["extra"] = extra
            json_path = (base / f"{page_id}.json").resolve()
            json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            rel = json_path.relative_to(out.resolve()).as_posix()
            row = {
                "page_id": page_id,
                "source_image": str(img_path.resolve()),
                "scan_file": rel,
                "页码": page_no,
                "章节标题": chapter,
                "file_order": i,
                "line_count": len(lines),
                "total_pages": n_img,
                "recognition": recognition,
            }
            if extra:
                row["extra"] = extra
            return (i, row, False)

        if max_workers <= 1:
            for i, img_path in enumerate(images, start=1):
                idx, row, aborted = _run_one(i, img_path)
                if row is None and aborted:
                    cancelled = True
                    break
                _stream_row(idx, row)
                if on_page_done:
                    on_page_done(i, n_img)
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futs = {ex.submit(_run_one, i, p): i for i, p in enumerate(images, start=1)}
                done_count = 0
                for fut in as_completed(futs):
                    idx, row, aborted = fut.result()
                    if row is None and aborted:
                        cancelled = True
                    else:
                        _stream_row(idx, row)
                    done_count += 1
                    if on_page_done:
                        on_page_done(done_count, n_img)
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break

    if failures:
        errors_path.write_text(json.dumps(failures, ensure_ascii=False), encoding='utf-8')
        if not manifest_rows and not cancelled:
            raise LectureStageError('所有图片均识别失败，未生成讲义。', failed_items=failures, failed_pages=len(failures))
    elif not cancelled:
        errors_path.unlink(missing_ok=True)
    return {
        'failed_items': failures, 'failed_pages': len(failures), 'partial': bool(failures),
        "n_pages": len(manifest_rows),
        "manifest": str(man_path),
        "out_dir": str(out),
        "model": m_model,
        "max_workers": max_workers,
        "cancelled": cancelled,
    }


def _parse_assemble_items(raw: str) -> list[dict[str, Any]]:
    """解析单窗口 LLM 拆题返回 → 规范化 items 列表。"""
    s = _strip_wrapping_artifacts(raw)
    data = parse_json_object(s)
    items_raw = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items_raw, list):
        raise ValueError("assemble LLM 未返回 items 数组")
    items: list[dict[str, Any]] = []
    for x in items_raw:
        if not isinstance(x, dict):
            continue
        th = str(x.get("题号") or "").strip()
        qt = str(x.get("题目类型") or x.get("题型") or "").strip() or "未知"
        q = str(x.get("问题") or x.get("stem") or "").replace("\r\n", "\n").strip()
        if not q:
            continue
        items.append({"题号": th, "题目类型": qt, "问题": q})
    return items


def _window_assemble_user_prompt(
    p_user_tpl: str, win: list[tuple[str, str]]
) -> str:
    """窗口 → 用户提示词：主页 + 补充页说明 + 拼接文本。"""
    main_no = win[0][0]
    supp_nos = [no for no, _ in win[1:]]
    supp_desc = "、".join(supp_nos) if supp_nos else "（本窗口无补充页）"
    header = (
        f"**本次窗口**：主页=第 {main_no} 页；补充页={supp_desc}。"
        "只输出从主页开始的完整题目；补充页仅用于补全主页末尾被截断的题目。\n\n"
    )
    return header + p_user_tpl.replace("__RAW_TEXT__", build_window_raw_text(win)[:120000])


def dedup_assemble_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """跨窗口安全网：按 题号+题目类型 去重，重复时保留 问题 更长（更完整）的一条。"""
    best: dict[tuple[str,str], dict[str, Any]] = {}
    order: list[tuple[str,str]] = []
    for it in items:
        key = (str(it.get('章节标题') or ''), aggregate_bucket_key(str(it.get("题号") or ""), str(it.get("题目类型") or "")))
        if key not in best:
            best[key] = it
            order.append(key)
        elif len(str(it.get("问题") or "")) > len(str(best[key].get("问题") or "")):
            best[key] = it
    return [best[k] for k in order]


def run_lecture_scan_assemble(
    *,
    raw_text: str,
    out_dir: Path,
    config_path: Path | None = None,
    model: str | None = None,
    cancel_event: threading.Event | None = None,
    paused: Callable[[], bool] | None = None,
    on_window_done: Callable[[int, int], None] | None = None,
    page_chapters: list[str] | None = None,
    routes: ModelRoutes | None = None,
    on_stage: StageCallback | None = None,
    options: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """阶段 2：LLM 滑窗拆题——每窗口输入「主页+补充页」，输出主页开始的完整题目。"""
    cfg = load_config(config_path) if options is None else pipeline_config(options)
    primary, *backups = model_endpoints("llm", cfg, override=model, routes=routes)
    if not primary.api_key:
        raise ValueError("未配置 LLM_API_KEY")
    lsc = _scan_cfg(cfg)
    acfg = dict(lsc.get("assemble") or {})
    text_model = primary.model
    fallback_llms: list[tuple[OpenAICompatClient, str, str]] = []
    for number, endpoint in enumerate(backups, 1):
        client = OpenAICompatClient.for_endpoint(endpoint)
        name = f"备用 LLM {number} ({endpoint.model})"
        fallback_llms.append((client, endpoint.model, name))
        _log.info("assemble 已配置 %s", name)
    asm_route = RouteState(policy=primary.policy)
    temp = float(acfg.get("temperature", 0.2))
    timeout = float(acfg.get("timeout_seconds", 300.0))
    supplement_pages = max(1, int(acfg.get("supplement_pages", 1) or 1))
    p_sys, p_user_tpl = lecture_scan_assemble_prompts()
    pages = split_raw_text_by_page(raw_text)
    if not pages:
        raise ValueError("拼接原文为空，无法拆题")
    windows = build_window_batches(pages, supplement_pages=supplement_pages)
    n_win = len(windows)
    if on_stage:
        on_stage("assemble", {"pages": len(pages), "windows": n_win})
    max_workers = cap_workers(n_win, acfg.get("max_workers", 4))
    _log.info(
        "scan 阶段2 LLM 拆题：滑窗模式，共 %s 页 → %s 个窗口（主页+%s 补充页），并行 max_workers=%s",
        len(pages),
        n_win,
        supplement_pages,
        max_workers,
    )
    cl = OpenAICompatClient.for_endpoint(primary)

    results: dict[int, list[dict[str, Any]]] = {}
    errors: dict[int, str] = {}

    def _run_window(idx: int, win: list[tuple[str, str]]) -> None:
        if wait_unpaused(pause=paused, cancel=cancel_event):
            return
        p_user = _window_assemble_user_prompt(p_user_tpl, win)

        def _assemble_once(client: OpenAICompatClient, selected_model: str) -> Callable[[float], list[dict[str, Any]]]:
            def _do(tout: float) -> list[dict[str, Any]]:
                raw = client.chat_text_json(
                    model=selected_model,
                    messages=[
                        {"role": "system", "content": p_sys},
                        {"role": "user", "content": p_user},
                    ],
                    temperature=temp,
                    timeout=float(tout),
                )
                return _parse_assemble_items(raw)

            return _do

        try:
            results[idx] = call_with_failover_timeout(
                _assemble_once(cl, text_model),
                label=f"assemble 窗口 {idx + 1}/{n_win}（主页 {win[0][0]}）",
                base_timeout_s=float(timeout),
                state=asm_route,
                log=_log,
                primary_name=text_model,
                fallbacks=[
                    (_assemble_once(client, backup_model), name)
                    for client, backup_model, name in fallback_llms
                ],
            )
            _log.info(
                "assemble 窗口 %s/%s（主页 %s）：%s 题",
                idx + 1,
                n_win,
                win[0][0],
                len(results[idx]),
            )
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            for endpoint in (primary, *backups):
                if endpoint.api_key:
                    message = message.replace(endpoint.api_key, "[已隐藏]")
            errors[idx] = message
            _log.error("assemble 窗口 %s/%s（主页 %s）失败：%s", idx + 1, n_win, win[0][0], message)

    def _progress(done: int) -> None:
        if cancel_event is not None and cancel_event.is_set():
            return
        if on_window_done:
            on_window_done(done, n_win)
        if on_stage:
            on_stage("assemble_progress", {"done": done, "total": n_win})

    if max_workers <= 1:
        for idx, win in windows:
            _run_window(idx, win)
            _progress(idx + 1)
            if cancel_event is not None and cancel_event.is_set():
                break
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(_run_window, idx, win) for idx, win in windows]
            for done, fut in enumerate(as_completed(futs), 1):
                fut.result()
                _progress(done)

    if cancel_event is not None and cancel_event.is_set():
        raise _AssemblyCancelled("拆题已被用户取消")

    if page_chapters and len(page_chapters) == n_win:
        chapter = ''
        for idx, title in enumerate(page_chapters):
            chapter = title.strip() or chapter
            if chapter:
                for item in results.get(idx, []):
                    item['章节标题'] = chapter
    items = [it for idx in range(n_win) for it in results.get(idx, [])]
    if acfg.get('dedup', True):
        items = dedup_assemble_items(items)
    out_path = (out_dir / "assembled_questions.json").resolve()
    out_path.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    errors_path = out_dir / "assemble_errors.json"
    if errors:
        errors_path.write_text(
            json.dumps(
                {
                    "failed_windows": [
                        {"window": idx + 1, "error": msg}
                        for idx, msg in sorted(errors.items())
                    ],
                    "failed_count": len(errors),
                    "total_windows": n_win,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if not items or not acfg.get('allow_partial', True):
            reason = '未提取到有效题目' if not items else '已按设置停止生成讲义'
            raise LectureStageError(
                f"拆题失败，{len(errors)}/{n_win} 个窗口出错，{reason}。",
                n_pages=len(pages), n_questions=len(items), failed_windows=len(errors),
                failed_items=[f"拆题窗口 {idx + 1}" for idx in sorted(errors)],
                assemble_errors=str(errors_path),
            )
        _log.warning("拆题有 %s/%s 个窗口失败，已保留其余题目。", len(errors), n_win)
    else:
        errors_path.unlink(missing_ok=True)
    _log.info("lecture-scan assemble: %s 道题 -> %s", len(items), out_path)
    return items


def _items_to_refined_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, it in enumerate(items, start=1):
        th = str(it.get("题号") or "").strip() or str(i)
        q = str(it.get("问题") or "").strip()
        qt = str(it.get("题目类型") or "").strip() or "未知"
        rows.append(
            {
                "题号": th,
                "题目类型": qt,
                "修正状态": "否",
                "原问题": q,
                "原解析": "",
                **({'章节标题':it['章节标题']} if it.get('章节标题') else {}),
                "问题": q,
                "解析": "",
            }
        )
    return rows


def _resolve_scan_refine_workers(cfg: dict[str, Any], n_tasks: int) -> int:
    raw = (cfg.get("refine") or {}).get("max_workers")
    return cap_workers(n_tasks, raw)


def _run_scan_assemble_core(
    *,
    input_dir: Path,
    out: Path,
    config_path: Path | None,
    vlm_model: str | None,
    assemble_model: str | None,
    cancel_event: threading.Event | None,
    paused: Callable[[], bool] | None,
    on_vlm_page_done: Callable[[int, int], None] | None,
    on_assemble_done: Callable[[], None] | None,
    write_assembled_xlsx: bool = True,
    resume: bool = False,
    recursive: bool = True,
    routes: ModelRoutes | None = None,
    on_stage: StageCallback | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """VLM 扫描 → 按页码拼接 → LLM 拆题（两分支共用）。

    ``resume=True`` 时检测目录中已有中间产物：有 ``scan_pages/scan_pages.jsonl``
    则跳过 VLM 识别；有 ``assembled_questions.json`` 则跳过 LLM 拆题。
    """
    state = detect_resume_state(out) if resume else {}
    man_path = (out / _SCAN_SUBDIR / _SCAN_MANIFEST).resolve()
    if wait_unpaused(pause=paused, cancel=cancel_event):
        return {"cancelled": True, "stage": "vlm_cancelled", "n_pages": 0, "out_dir": str(out)}
    if resume and state.get("has_scan") and man_path.is_file():
        rows = _read_scan_manifest(man_path)
        if on_stage:
            on_stage("resume", {"text": f"已识别 {len(rows)} 页，跳过图片识别。"})
        _log.info("断点续跑：检测到已有 VLM 识别结果（%s 页），跳过阶段1", len(rows))
        vlm_sum: dict[str, Any] = {
            "n_pages": len(rows),
            "manifest": str(man_path),
            "out_dir": str(out),
            "model": "",
            "max_workers": 0,
            "cancelled": False,
            "resumed": True,
        }
        if on_vlm_page_done:
            on_vlm_page_done(len(rows), max(1, len(rows)))
    else:
        vlm_sum = run_lecture_scan_vlm(
            input_dir=input_dir,
            out_dir=out,
            config_path=config_path,
            model=vlm_model,
            cancel_event=cancel_event,
            paused=paused,
            on_page_done=on_vlm_page_done,
            recursive=recursive,
            routes=routes,
            options=options,
        )
        if vlm_sum.get("cancelled"):
            return {**vlm_sum, "stage": "vlm_cancelled", "items": [], "refined_rows": []}
        man_path = Path(str(vlm_sum["manifest"]))
        rows = _read_scan_manifest(man_path)
    if not rows:
        raise ValueError("scan manifest 为空")
    sorted_pages = sort_scan_pages(rows)
    chapter_title = resolve_export_chapter_title(sorted_pages)
    work = _manifest_out_root(man_path)
    raw_text = build_concatenated_raw_text(sorted_pages, work=work)
    raw_path = (out / "assembled_raw.txt").resolve()
    raw_path.write_text(raw_text, encoding="utf-8")

    if wait_unpaused(pause=paused, cancel=cancel_event):
        return {**vlm_sum, "cancelled": True, "stage": "assemble_cancelled"}
    if resume and state.get("has_assemble"):
        items = list(state.get("items") or [])
        if on_stage:
            on_stage("resume", {"text": f"已提取 {len(items)} 道题，跳过题目拆分。"})
        _log.info("断点续跑：检测到已有拆题结果（%s 题），跳过阶段2", len(items))
    else:
        try:
            items = run_lecture_scan_assemble(
                raw_text=raw_text,
                page_chapters=[str(r.get('章节标题') or '') for r in sorted_pages] if options is not None else None,
                out_dir=out,
                config_path=config_path,
                model=assemble_model,
                cancel_event=cancel_event,
                paused=paused,
                routes=routes,
                on_stage=on_stage,
                options=options,
            )
        except LectureStageError as exc:
            exc.summary['failed_items'] = vlm_sum.get('failed_items', []) + exc.summary['failed_items']
            exc.summary['failed_pages'] = vlm_sum.get('failed_pages', 0)
            raise
        except _AssemblyCancelled:
            return {**vlm_sum, "cancelled": True, "stage": "assemble_cancelled"}
    if on_assemble_done:
        on_assemble_done()

    refined_rows = _items_to_refined_rows(items)
    assembled_xlsx = ""
    if write_assembled_xlsx:
        xlsx_path = (out / "assembled_questions.xlsx").resolve()
        write_refined_rows_to_xlsx(
            xlsx_path,
            refined_rows,
            include_lecture_tips=False,
            include_lecture_content=False,
        )
        assembled_xlsx = str(xlsx_path)
    errors_path = out / "assemble_errors.json"
    failures = []
    if errors_path.is_file():
        failures = json.loads(errors_path.read_text(encoding="utf-8"))["failed_windows"]
    return {
        **vlm_sum,
        "raw_text_file": str(raw_path),
        "n_questions": len(items),
        "assemble_resumed": bool(state.get("has_assemble")),
        "assembled_json": str(out / "assembled_questions.json"),
        "assemble_errors": str(errors_path) if failures else "",
        "failed_windows": len(failures),
        "failed_items": vlm_sum.get('failed_items', []) + [f"拆题窗口 {failure['window']}" for failure in failures],
        "partial": bool(failures or vlm_sum.get('failed_pages')),
        "assembled_xlsx": assembled_xlsx,
        "章节标题": chapter_title,
        "items": items,
        "refined_rows": refined_rows,
    }


def run_correction_scan_pipeline(
    *,
    input_dir: Path,
    out_dir: Path | None = None,
    config_path: Path | None = None,
    vlm_model: str | None = None,
    assemble_model: str | None = None,
    refine_model: str | None = None,
    cancel_event: threading.Event | None = None,
    paused: Callable[[], bool] | None = None,
    on_vlm_page_done: Callable[[int, int], None] | None = None,
    on_assemble_done: Callable[[], None] | None = None,
    on_refine_progress: Callable[[int, int], None] | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    """题目修正分支：与教师讲解相同 scan+assemble，终步为教材向修正（无卷面解析时 LLM 生成）。"""
    root = project_root()
    out = (out_dir or (root / "data" / "out" / "correction_scan")).resolve()
    out.mkdir(parents=True, exist_ok=True)

    core = _run_scan_assemble_core(
        input_dir=input_dir,
        out=out,
        config_path=config_path,
        vlm_model=vlm_model,
        assemble_model=assemble_model,
        cancel_event=cancel_event,
        paused=paused,
        on_vlm_page_done=on_vlm_page_done,
        on_assemble_done=on_assemble_done,
        write_assembled_xlsx=True,
        resume=resume,
    )
    if core.get("cancelled") or core.get("stage") == "vlm_cancelled":
        return core

    refined_rows = core.get("refined_rows") or []
    chapter_title = str(core.get("章节标题") or "")
    xlsx_name = "correction_result.xlsx"
    if chapter_title:
        safe = sanitize_chapter_title_for_filename(chapter_title)
        if safe:
            xlsx_name = f"{safe}_修正.xlsx"
    out_xlsx = (out / xlsx_name).resolve()

    if resume and out_xlsx.is_file() and out_xlsx.stat().st_size > 0:
        _log.info("断点续跑：检测到已有修正结果 %s，跳过阶段3", out_xlsx.name)
        return {
            **core,
            "refine": {"out_xlsx": str(out_xlsx), "n_pending": 0, "resumed": True},
            "out_xlsx": str(out_xlsx),
            "stage": "complete",
        }

    cfg = load_config(config_path)
    rf_workers = _resolve_scan_refine_workers(cfg, len(refined_rows))
    _log.info("correction-scan 阶段3 教材修正：%s 题，并行 max_workers=%s", len(refined_rows), rf_workers)
    rf_sum = run_refine_on_rows(
        refined_rows,
        out_xlsx=out_xlsx,
        config_path=config_path,
        model=refine_model,
        max_workers=rf_workers,
        on_progress=on_refine_progress,
    )
    return {
        **core,
        "refine": rf_sum,
        "out_xlsx": rf_sum.get("out_xlsx", ""),
        "stage": "complete",
    }


def run_lecture_scan_pipeline(
    *,
    input_dir: Path,
    out_dir: Path | None = None,
    config_path: Path | None = None,
    vlm_model: str | None = None,
    assemble_model: str | None = None,
    lecture_model: str | None = None,
    skip_lecture_content: bool = False,
    cancel_event: threading.Event | None = None,
    paused: Callable[[], bool] | None = None,
    on_vlm_page_done: Callable[[int, int], None] | None = None,
    on_assemble_done: Callable[[], None] | None = None,
    on_lecture_progress: Callable[[int, int], None] | None = None,
    resume: bool = False,
    recursive: bool = True,
    routes: ModelRoutes | None = None,
    on_stage: StageCallback | None = None,
    options: dict[str, Any] | None = None,
    lecture_routes: ModelRoutes | None = None,
) -> dict[str, Any]:
    """
    教师讲解独立分支：VLM 逐页扫描 → 按页码拼接 → LLM 拆题 → 单题讲课内容 → Word。
    不走 vlm-refine 教材修正。
    """
    root = project_root()
    out = (out_dir or (root / "data" / "out" / "lecture_scan")).resolve()
    out.mkdir(parents=True, exist_ok=True)

    if options is not None:
        options = deepcopy(options)
    core = _run_scan_assemble_core(
        input_dir=input_dir,
        out=out,
        config_path=config_path,
        vlm_model=vlm_model,
        assemble_model=assemble_model,
        cancel_event=cancel_event,
        paused=paused,
        on_vlm_page_done=on_vlm_page_done,
        on_assemble_done=on_assemble_done,
        write_assembled_xlsx=False,
        resume=resume,
        recursive=recursive,
        routes=routes,
        on_stage=on_stage,
        options=options,
    )
    core = {"n_pages": 0, "n_questions": 0, "failed_windows": 0, "failed_questions": 0,
            "failed_items": [], "partial": False, **core}
    if core.get("cancelled") or core.get("stage") == "vlm_cancelled":
        return core
    if wait_unpaused(pause=paused, cancel=cancel_event):
        return {**core, "cancelled": True, "stage": "lecture_cancelled"}

    items = core.get("items") or []
    refined_rows = core.get("refined_rows") or []
    chapter_title = str(core.get("章节标题") or "")

    lc_summary: dict[str, Any] | None = None
    if options is None:
        docx_path = lecture_scan_handout_docx_path(out, chapter_title)
        expected = [docx_path]
    else:
        from mm_qbank.desktop_export import handout_path

        docx_path = handout_path(out, chapter_title, options)
        expected = [docx_path.with_suffix('.' + fmt) for fmt in ('docx', 'xlsx', 'csv', 'txt')
                    if options.get('storage.' + fmt, fmt == 'docx')]
    lecture_errors = out / "lecture_errors.json"
    if (core.get("assemble_resumed") and expected and all(p.is_file() and p.stat().st_size > 0 for p in expected)
            and not lecture_errors.is_file()):
        if on_stage:
            on_stage("resume", {"text": f"已有讲义「{expected[0].name}」，跳过讲义生成。"})
        _log.info("断点续跑：已有完整讲义 %s，跳过阶段3", expected[0].name)
        lc_summary = {**export_paths([str(p) for p in expected]), "n_pending": 0, "resumed": True}
    elif not skip_lecture_content:
        if items:
            if on_stage:
                on_stage("lecture", {"questions": len(items)})
            cfg = load_config(config_path) if options is None else pipeline_config(options)
            lc_workers = _resolve_scan_lecture_workers(cfg, len(items))
            _log.info(
                "lecture-scan 阶段3 讲课内容：%s 道题，并行 max_workers=%s（拆题完成后启动）",
                len(items),
                lc_workers,
            )
            if chapter_title:
                _log.info("lecture-scan 导出讲义：%s（章节标题=%s）", '、'.join(p.name for p in expected), chapter_title)
            try:
                lc_summary = run_lecture_content_on_refined_rows(
                    refined_rows,
                    out_docx=docx_path,
                    write_stream_csv=False,
                    write_xlsx=False,
                    write_jsonl=False,
                    config_path=config_path,
                    model=lecture_model,
                    max_workers=lc_workers,
                    on_progress=on_lecture_progress,
                    routes=lecture_routes or routes,
                    options=options,
                    cancel_event=cancel_event,
                    paused=paused,
                )
            except LectureStageError as exc:
                exc.summary.update(n_pages=core["n_pages"], failed_windows=core["failed_windows"],
                                   failed_pages=core.get('failed_pages', 0),
                                   failed_items=core["failed_items"] + exc.summary["failed_items"])
                lecture_errors.write_text(json.dumps(exc.summary["failed_items"], ensure_ascii=False), encoding="utf-8")
                raise
            core["failed_questions"] = lc_summary.get("failed_questions", 0)
            core["failed_items"] += lc_summary.get("failed_items", [])
            core["partial"] = bool(core["failed_items"])
            if lc_summary.get("cancelled"):
                return {**core, "cancelled": True, "stage": "lecture_cancelled", "lecture_content": lc_summary}
            if core["failed_questions"]:
                lecture_errors.write_text(json.dumps(lc_summary["failed_items"], ensure_ascii=False), encoding="utf-8")
            else:
                lecture_errors.unlink(missing_ok=True)
        else:
            raise LectureStageError("未提取到有效题目，未导出空讲义。", n_pages=core["n_pages"],
                                    failed_items=core['failed_items'], failed_pages=core.get('failed_pages', 0))

    return {
        **core,
        "lecture_content": lc_summary,
        "out_docx": str(lc_summary.get("out_docx", "")) if lc_summary else "",
        **(export_paths((lc_summary or {}).get('outputs', [])) if options is not None else {}),
        "stage": "partial" if core["partial"] else "complete",
    }
