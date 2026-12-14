from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from mm_qbank.io.result_row_qa import handout_stem_analysis

# 讲义 Word 全文字体（Windows 随附 UI 版雅黑）
HANDOUT_FONT_NAME = "Microsoft YaHei UI"


def _apply_handout_font_to_run(run: Any, *, pt: Any, fn: str) -> None:
    """
    Word 对汉字实际读 ``w:rFonts/@w:eastAsia``；仅设 ``run.font.name`` 往往只写 ascii/hAnsi，
    界面仍显示宋体等。此处四类脚本统一为同一字体。
    """
    from docx.oxml.ns import qn

    run.font.name = fn
    run.font.size = pt
    rfonts = run._element.get_or_add_rPr().get_or_add_rFonts()
    rfonts.set(qn("w:eastAsia"), fn)
    rfonts.set(qn("w:cs"), fn)


def _apply_handout_font_to_paragraph_style(style: Any, *, pt: Any, fn: str) -> None:
    """段落样式（Normal / Heading / List Bullet 等）上的默认字体 + 东亚字体。"""
    from docx.oxml.ns import qn

    style.font.name = fn
    style.font.size = pt
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:eastAsia"), fn)
    rfonts.set(qn("w:cs"), fn)


# 行首「点标记」：间隔号 ·、项目符号 •，以及 Markdown 式 ``- `` / ``* ``（须有空格）
_RE_DOT_BULLET = re.compile(r"^\s*[·•‧]\s*(.*)$")
_RE_MD_BULLET = re.compile(r"^\s*[-*＊]\s+(.+)$")


def _md_merge_star_parts(text: str) -> list[str]:
    parts = (text or "").split("**")
    if len(parts) % 2 == 0:
        parts[-2] = parts[-2] + "**" + parts[-1]
        parts = parts[:-1]
    return parts


def _add_runs_md_bold_to_paragraph(p: Any, text: str, *, pt: Any, fn: str, bold: bool = False) -> None:
    """向已有段落追加 run：识别 ``**加粗**``。"""
    raw = text if text and text.strip() else "（无）"
    for i, seg in enumerate(_md_merge_star_parts(raw)):
        if seg == "":
            continue
        run = p.add_run(seg)
        run.bold = bold or i % 2 == 1
        _apply_handout_font_to_run(run, pt=pt, fn=fn)


def _bullet_line_payload(line: str) -> str | None:
    """
    若本行为「点标记」列表行，返回去掉标记后的正文；否则返回 None。
    支持：· • ‧ 以及 ``- `` / ``* ``（须后跟空格，避免误伤「5–12」类连字符）。
    """
    s = line.strip()
    if not s:
        return None
    m = _RE_DOT_BULLET.match(s)
    if m:
        return m.group(1).strip()
    m = _RE_MD_BULLET.match(s)
    if m:
        return m.group(1).strip()
    return None


def _append_points_with_native_bullets(doc: Any, text: str, *, pt: Any, fn: str) -> None:
    """
    【要点】专用：行首 ``·`` / ``•`` / ``- `` / ``* `` 转为 Word 原生项目符号段，
    段内仍支持 ``**加粗**``。
    """
    raw = (text or "").strip()
    if not raw:
        _add_runs_md_bold_to_paragraph(doc.add_paragraph(), "", pt=pt, fn=fn)
        return

    lines = raw.splitlines()
    list_bullet_style = "List Bullet"
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        payload = _bullet_line_payload(s)
        if payload is not None:
            try:
                p = doc.add_paragraph(style=list_bullet_style)
            except (KeyError, ValueError):
                p = doc.add_paragraph()
                _add_runs_md_bold_to_paragraph(p, "· " + payload, pt=pt, fn=fn)
                continue
            _add_runs_md_bold_to_paragraph(p, payload, pt=pt, fn=fn)
        else:
            p = doc.add_paragraph()
            _add_runs_md_bold_to_paragraph(p, s, pt=pt, fn=fn)


def write_lecture_handout_docx(
    path: Path, rows: list[dict[str, Any]], *, options: dict[str, Any] | None = None,
) -> None:
    """
    按题生成讲义 Word：每题含【题目】【解析】【要点】【讲课内容】；
    题目与解析为修正后定稿（无修正列时回退原列）。
    """
    try:
        from docx import Document  # type: ignore[import-untyped]
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Cm, Pt  # type: ignore[import-untyped]
    except ModuleNotFoundError as e:
        raise ModuleNotFoundError(
            "导出 Word 需要安装 python-docx：pip install python-docx"
        ) from e

    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    # 旧调用不传 options，沿用 python-docx 原始页面和段落设置。
    cfg = options or {}
    font = str(cfg.get('word.font') or HANDOUT_FONT_NAME).strip() or HANDOUT_FONT_NAME
    size = Pt(float(cfg.get('word.size', 11)))
    title_size = Pt(float(cfg.get('word.title_size', 14)))
    if options is not None:
        section = doc.sections[0]
        width, height = {'A4': (21, 29.7), 'A5': (14.8, 21)}[cfg.get('word.paper', 'A4')]
        margin = float(cfg.get('word.margin', 2.54))
        if not 0 <= margin < width / 2:
            raise ValueError('页边距超出所选纸张允许的范围。')
        section.page_width, section.page_height = Cm(width), Cm(height)
        section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Cm(margin)
    for sid in ('Normal', 'Heading 1', 'List Bullet', 'List Paragraph'):
        style = doc.styles[sid]
        _apply_handout_font_to_paragraph_style(style, pt=title_size if sid == 'Heading 1' else size, fn=font)
        if options is not None:
            style.paragraph_format.line_spacing = float(cfg.get('word.line_spacing', 1.15))
            style.paragraph_format.space_after = Pt(float(cfg.get('word.paragraph_spacing', 10)))

    def _section(heading: str, body: str, *, points_block: bool = False, bold: bool = False) -> None:
        p0 = doc.add_paragraph()
        p0.paragraph_format.keep_with_next = True
        r0 = p0.add_run(heading)
        r0.bold = True
        _apply_handout_font_to_run(r0, pt=size, fn=font)
        if points_block:
            _append_points_with_native_bullets(doc, body, pt=size, fn=font)
        else:
            _add_runs_md_bold_to_paragraph(doc.add_paragraph(), body, pt=size, fn=font, bold=bold)

    chapter = ''
    for i, row in enumerate(rows):
        tihao = str(row.get("题号") or "").strip()
        stem, analysis = handout_stem_analysis(row)
        points = str(row.get("要点") or "").strip()
        lecture = str(row.get("讲课内容") or "").strip()

        current = str(row.get('章节标题') or row.get('章节') or '').strip() or chapter
        page = cfg.get('word.new_page', True) or (cfg.get('word.chapter_page', False) and current != chapter)
        chapter = current
        title = f"第 {tihao} 题" if tihao else f"第 {i + 1} 题"
        h = doc.add_heading(title, level=1)
        if i and page:
            h.paragraph_format.page_break_before = True
        if i and cfg.get('word.divider', False):
            borders = OxmlElement('w:pBdr')
            border = OxmlElement('w:top')
            for key, value in {'val':'single', 'sz':'6', 'color':'9EB6A3', 'space':'6'}.items():
                border.set(qn('w:' + key), value)
            borders.append(border)
            h._p.get_or_add_pPr().append(borders)
        for run in h.runs:
            _apply_handout_font_to_run(run, pt=title_size, fn=font)

        qt = str(row.get("题目类型") or "").strip()
        if qt:
            pq = doc.add_paragraph()
            rq = pq.add_run(f"【题目类型】{qt}")
            rq.bold = True
            _apply_handout_font_to_run(rq, pt=size, fn=font)

        _section("【题目】", stem, bold=cfg.get('word.bold', False))
        _section("【解析】", analysis)
        if cfg.get('word.points', True):
            _section("【要点】", points, points_block=True)
        if cfg.get('word.content', True):
            _section("【讲课内容】", lecture)

    doc.save(path)
