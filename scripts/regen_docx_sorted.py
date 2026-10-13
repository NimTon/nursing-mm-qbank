"""用文件顺序重跑拆题，并复用旧 docx 的要点/讲课内容，重新生成讲义 Word。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mm_qbank.pipeline.lecture_scan_run import (
    _items_to_refined_rows,
    _manifest_out_root,
    _read_scan_manifest,
    build_concatenated_raw_text,
    run_lecture_scan_assemble,
    sort_scan_pages,
)
from mm_qbank.io.docx_out import write_lecture_handout_docx
from mm_qbank.io.result_row_qa import handout_stem_analysis

OUT = Path(r"data/out/lecture_gui_20261011_211815_3").resolve()
MANIFEST = OUT / "scan_pages" / "scan_pages.jsonl"
OLD_DOCX = OUT / "第二篇_内科护理学_讲课稿.docx"
NEW_DOCX = OUT / "第二篇_内科护理学_讲课稿_顺序修正.docx"


def extract_old_docx(path: Path) -> dict[str, tuple[str, str]]:
    """旧 docx → {(题号, 题目类型): (要点, 讲课内容)}"""
    from docx import Document

    doc = Document(str(path))
    cur_tihao = ""
    cur_type = ""
    section = ""
    buf: dict[str, list[str]] = {}
    out: dict[str, tuple[str, str]] = {}

    def flush():
        nonlocal section, buf
        if cur_tihao and section in ("要点", "讲课内容"):
            text = "\n".join(buf.get(section, [])).strip()
            key = (cur_tihao, cur_type)
            pt, lc = out.get(key, ("", ""))
            if section == "要点":
                pt = text
            else:
                lc = text
            out[key] = (pt, lc)
        buf = {}

    for p in doc.paragraphs:
        t = p.text.strip()
        if t.startswith("第 ") and t.endswith(" 题"):
            flush()
            cur_tihao = t[2:-2].strip()
            cur_type = ""
            section = ""
            continue
        if t.startswith("【题目类型】"):
            cur_type = t[len("【题目类型】"):].strip()
            continue
        if t in ("【题目】", "【解析】", "【要点】", "【讲课内容】"):
            flush()
            section = t.strip("【】")
            buf[section] = []
            continue
        if section:
            buf[section].append(p.text)
    flush()
    return out


def main() -> None:
    rows = _read_scan_manifest(MANIFEST)
    sorted_pages = sort_scan_pages(rows)
    work = _manifest_out_root(MANIFEST)
    raw_text = build_concatenated_raw_text(sorted_pages, work=work)
    (OUT / "assembled_raw.txt").write_text(raw_text, encoding="utf-8")
    print(f"拼接原文 {len(raw_text)} 字符，{len(sorted_pages)} 页，开始拆题...")

    items = run_lecture_scan_assemble(raw_text=raw_text, out_dir=OUT)
    print(f"拆题完成：{len(items)} 题")
    print("前 12 题题号:", [it["题号"] for it in items[:12]])
    (OUT / "assembled_questions_sorted.json").write_text(
        json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    old = extract_old_docx(OLD_DOCX)
    print(f"旧 docx 解析出 {len(old)} 题的要点/讲课内容")

    refined_rows = _items_to_refined_rows(items)
    missing = 0
    for row in refined_rows:
        key = (str(row["题号"]), str(row["题目类型"]))
        pt, lc = old.get(key, ("", ""))
        if not pt and not lc:
            missing += 1
        row["要点"] = pt
        row["讲课内容"] = lc
    print(f"新题目中有 {missing} 题未匹配到旧讲课内容")

    write_lecture_handout_docx(NEW_DOCX, refined_rows)
    print(f"已生成：{NEW_DOCX}")


if __name__ == "__main__":
    main()