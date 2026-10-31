"""断点续跑：根据输出目录中间产物判断可跳过哪些阶段。"""
from __future__ import annotations

import json
from pathlib import Path

from mm_qbank.pipeline import lecture_scan_run as mod


def _write_scan_manifest(out: Path, *, pages: int = 1) -> None:
    man_dir = out / "scan_pages"
    man_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, object]] = []
    for i in range(1, pages + 1):
        (man_dir / f"p{i}.json").write_text(
            json.dumps({"lines": [f"{i}. 题目{i}", "A. 选项甲"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        rows.append({"页码": str(i), "file_order": i, "scan_file": f"scan_pages/p{i}.json", "章节标题": "测试章节"})
    (man_dir / "scan_pages.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )


def test_detect_resume_state_empty_dir(tmp_path: Path) -> None:
    st = mod.detect_resume_state(tmp_path)
    assert st["resumable"] is False
    assert st["has_scan"] is False
    assert st["has_assemble"] is False


def test_detect_resume_state_full_artifacts(tmp_path: Path) -> None:
    out = tmp_path / "run"
    out.mkdir()
    _write_scan_manifest(out, pages=2)
    (out / "assembled_questions.json").write_text(
        json.dumps(
            {"items": [{"题号": "1", "题目类型": "单选", "问题": "测试题干"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (out / "测试章节_讲课稿.docx").write_bytes(b"docx")
    st = mod.detect_resume_state(out)
    assert st["resumable"] is True
    assert st["has_scan"] is True and st["n_pages"] == 2
    assert st["has_assemble"] is True and st["n_items"] == 1
    assert st["has_docx"] is True


def test_detect_resume_state_scan_only(tmp_path: Path) -> None:
    out = tmp_path / "run"
    out.mkdir()
    _write_scan_manifest(out)
    st = mod.detect_resume_state(out)
    assert st["resumable"] is True
    assert st["has_scan"] is True
    assert st["has_assemble"] is False


def test_detect_resume_state_ignores_invalid_assembled(tmp_path: Path) -> None:
    out = tmp_path / "run"
    out.mkdir()
    _write_scan_manifest(out)
    (out / "assembled_questions.json").write_text("不是 JSON", encoding="utf-8")
    st = mod.detect_resume_state(out)
    assert st["has_assemble"] is False
    assert st["n_items"] == 0


def test_core_resume_skips_vlm_and_assemble(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "run"
    out.mkdir()
    _write_scan_manifest(out)
    (out / "assembled_questions.json").write_text(
        json.dumps(
            {"items": [{"题号": "1", "题目类型": "单选", "问题": "测试题干"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def _no_vlm(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("resume 不应再调用 VLM 识别")

    def _no_assemble(**kwargs: object) -> list[dict[str, object]]:
        raise AssertionError("resume 不应再调用 LLM 拆题")

    monkeypatch.setattr(mod, "run_lecture_scan_vlm", _no_vlm)
    monkeypatch.setattr(mod, "run_lecture_scan_assemble", _no_assemble)

    core = mod._run_scan_assemble_core(
        input_dir=tmp_path,
        out=out,
        config_path=None,
        vlm_model=None,
        assemble_model=None,
        cancel_event=None,
        paused=None,
        on_vlm_page_done=None,
        on_assemble_done=None,
        write_assembled_xlsx=False,
        resume=True,
    )
    assert core["items"] == [{"题号": "1", "题目类型": "单选", "问题": "测试题干"}]
    assert core["章节标题"] == "测试章节"
    assert core.get("resumed") is True
    assert (out / "assembled_raw.txt").is_file()