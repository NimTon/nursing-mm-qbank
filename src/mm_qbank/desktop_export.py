"""桌面讲义导出：四种格式共用安全文件名与定稿题目。"""
from __future__ import annotations

import csv
import re
import tempfile
from datetime import datetime
from pathlib import Path
from string import Formatter
from typing import Any

from mm_qbank.io.docx_out import write_lecture_handout_docx
from mm_qbank.io.result_row_qa import qa_from_export_row

_FORMATS = ('docx', 'xlsx', 'csv', 'txt')
_COLUMNS = ('题号', '题目类型', '问题', '解析', '要点', '讲课内容')
_ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_DEVICE = re.compile(r'^(?:CON|AUX|PRN|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]) *(?:\.|$)', re.I)


def handout_path(out: Path, chapter_title: str, options: dict) -> Path:
    """生成统一的 .docx 基准路径。即使关闭 Word 也以此确定其他导出路径。"""
    stamp = str(options.get('_stamp') or datetime.now().strftime('%Y%m%d_%H%M%S'))
    date, _, time = stamp.partition('_')
    chapter = re.sub(r'\s+', '_', _ILLEGAL.sub('_', str(chapter_title or '').strip())).strip('._')[:80]
    values = {'chapter': chapter or 'lecture_scan', 'date': date, 'time': time[:6],
              'batch': str(options.get('_batch') or out.name)}
    template = str(options.get('word.name') or '{chapter}_讲课稿').strip()
    pieces = []
    try:
        for literal, key, spec, conversion in Formatter().parse(template):
            pieces.append(literal)
            if key is not None:
                if key not in values or spec or conversion:
                    raise ValueError
                pieces.append(values[key])
    except ValueError:
        raise ValueError('讲义文件名只支持 {chapter}、{date}、{time} 和 {batch}，请检查模板。') from None
    stem = _ILLEGAL.sub('_', ''.join(pieces)).strip(' .')
    stem = re.sub(r'\.(docx|xlsx|txt|csv)$', '', stem, flags=re.I).rstrip(' .')
    # 限制 UTF-16 码元，避免非 BMP 字符导致文件名过长。
    stem = stem.encode('utf-16-le')[:400].decode('utf-16-le', errors='ignore').rstrip(' .')
    if not stem:
        stem = 'lecture_scan_讲课稿'
    if _DEVICE.match(stem) or stem.lower() == 'assembled_raw':
        stem = '_' + stem
    return out.resolve() / f'{stem}.docx'


def _fields(row: dict[str, Any], number: int) -> tuple[str, ...]:
    _, question, analysis = qa_from_export_row(row)
    return (str(row.get('题号') or number).strip(), str(row.get('题目类型') or '').strip(),
            question, analysis, str(row.get('要点') or '').strip(), str(row.get('讲课内容') or '').strip())


def _xlsx(path: Path, records: list[tuple[str, ...]]) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    sheet = book.active
    sheet.title = '讲义'
    sheet.freeze_panes = 'C2'
    sheet.sheet_view.showGridLines = False
    widths = (10, 16, 52, 46, 44, 70)
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    for r, values in enumerate([_COLUMNS, *records], 1):
        height = 1
        for c, text in enumerate(values, 1):
            if len(text) > 32767:
                raise ValueError(f'第 {r-1} 行的{_COLUMNS[c-1]}超出 Excel 单元格上限，请改用 TXT 或 CSV。')
            cell = sheet.cell(r, c, text)
            cell.data_type = 's'  # 模型输出可能以等号开头，始终按文本写入。
            cell.font = Font(name='Microsoft YaHei UI', size=10, bold=r == 1, color='FFFFFF' if r == 1 else '20382F')
            cell.fill = PatternFill('solid', fgColor='214838' if r == 1 else ('F0F5EE' if r % 2 == 0 else 'FFFFFF'))
            cell.alignment = Alignment(horizontal='center' if c <= 2 or r == 1 else 'left',
                                       vertical='center' if r == 1 else 'top', wrap_text=True)
            height = max(height, sum(1 + len(line) * 2 // widths[c-1] for line in text.splitlines()))
        sheet.row_dimensions[r].height = 27 if r == 1 else min(409, 18*height + 10)
    sheet.auto_filter.ref = sheet.dimensions
    book.save(path)


def _csv_field(text: str) -> str:
    # 避免 Excel 将以运算符开头的题干或要点当作公式执行。
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def export_lecture(dout: Path, rows: list, options: dict) -> list[str]:
    """先在同一文件系统内生成所选格式，全部写出成功后再替换目标文件。"""
    formats = [fmt for fmt in _FORMATS if options.get('storage.' + fmt, fmt == 'docx')]
    if not formats:
        raise ValueError('请至少选择一种讲义导出格式。')
    dout.parent.mkdir(parents=True, exist_ok=True)
    records = [_fields(row, i) for i, row in enumerate(rows, 1)]
    targets = [dout.with_suffix('.' + fmt) for fmt in formats]
    with tempfile.TemporaryDirectory(dir=dout.parent, prefix='.handout-') as staging:
        for target in targets:
            dest = Path(staging) / target.name
            if target.suffix == '.docx':
                word_rows = [dict(row, 原问题=q, 原解析=a) for row, (_, _, q, a, _, _) in zip(rows, records)]
                write_lecture_handout_docx(dest, word_rows, options=options)
            elif target.suffix == '.xlsx':
                _xlsx(dest, records)
            elif target.suffix == '.csv':
                with dest.open('w', encoding='utf-8-sig', newline='') as stream:
                    csv_writer = csv.writer(stream)
                    csv_writer.writerow(_COLUMNS)
                    csv_writer.writerows([_csv_field(value) for value in record] for record in records)
            else:
                with dest.open('w', encoding='utf-8') as stream:
                    for i, record in enumerate(records):
                        if i:
                            stream.write('\n')
                        stream.write(f'第 {record[0]} 题\n')
                        for label, value in zip(_COLUMNS[1:], record[1:]):
                            stream.write(f'【{label}】{value or "（无）"}\n')
        for target in targets:
            (Path(staging) / target.name).replace(target)
    return [str(path) for path in targets]
