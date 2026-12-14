from __future__ import annotations

import csv
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from openpyxl import load_workbook
import pytest

from mm_qbank.desktop_export import export_lecture, handout_path


@pytest.fixture
def rows():
    return [
        {'题号':'01', '题目类型':'A1', '原问题':'旧题目', '修正后问题':'测量体温应注意什么？',
         '原解析':'按规范操作。', '要点':'· 检查设备\n· **记录时间**', '讲课内容':'先与患者核对身份。', '章节':'体温'},
        {'题号':'02', '问题':'=1+2', '解析':'例题，保留表达式。', '章节':'体温'},
        {'题号':'03', '原问题':'如何评估呼吸频率？', '修正后解析':'观察胸廓起伏。', '章节':'呼吸'},
    ]


def test_baseline(tmp_path: Path, rows):
    path = handout_path(tmp_path, '', {})
    assert path.name == 'lecture_scan_讲课稿.docx'
    assert handout_path(tmp_path, '内科 8 / 体温', {}).name == '内科_8___体温_讲课稿.docx'
    assert export_lecture(path, rows, {}) == [str(path)]
    assert list(tmp_path.iterdir()) == [path]
    doc = Document(path)
    assert [p.text for p in doc.paragraphs if p.style.name == 'List Bullet'] == ['检查设备', '记录时间']
    assert any(p.text == '测量体温应注意什么？' and p.runs[0].font.size.pt == 11 for p in doc.paragraphs)
    assert doc.paragraphs[0].runs[0].font.size.pt == 14
    assert sum(bool(p.paragraph_format.page_break_before) for p in doc.paragraphs) == 2
    assert any(p.text == '【讲课内容】' for p in doc.paragraphs)


def test_custom_properties(tmp_path, rows):
    path = tmp_path / '讲义.docx'
    export_lecture(path, rows, {'word.font':'宋体', 'word.size':12.5, 'word.title_size':17,
        'word.line_spacing':1.5, 'word.paragraph_spacing':6, 'word.bold':True, 'word.points':False,
        'word.content':False,'word.divider':True,'word.new_page':False,'word.chapter_page':True,
        'word.paper':'A5','word.margin':1.7})
    doc = Document(path)
    assert doc.sections[0].page_width.cm == pytest.approx(14.8, abs=.01)
    assert doc.sections[0].top_margin.cm == pytest.approx(1.7, abs=.01)
    assert doc.styles['Normal'].paragraph_format.line_spacing == 1.5
    assert doc.styles['Normal'].paragraph_format.space_after.pt == 6
    stem = next(p for p in doc.paragraphs if p.text == '测量体温应注意什么？')
    assert stem.runs[0].bold and stem.runs[0].font.size.pt == 12.5
    assert stem.runs[0]._r.rPr.rFonts.get(qn('w:eastAsia')) == '宋体'
    assert doc.paragraphs[0].runs[0].font.size.pt == 17
    assert '【要点】' not in doc._element.xml and '【讲课内容】' not in doc._element.xml
    assert [p.text for p in doc.paragraphs if p.paragraph_format.page_break_before] == ['第 03 题']
    assert len(doc._element.xpath('//w:pBdr/w:top')) == 2


def test_template_and_multiformat(tmp_path, rows):
    options = {'word.name':'{batch}_{chapter}_{date}_{time}.docx', '_batch':'第1批', '_stamp':'20261214_110637',
               'storage.xlsx':True, 'storage.csv':True, 'storage.txt':True}
    path = handout_path(tmp_path, '第一章', options)
    assert path.name == '第1批_第一章_20261214_110637.docx'
    generated = export_lecture(path, rows, options)
    assert generated == [str(path.with_suffix(ext)) for ext in ('.docx', '.xlsx', '.csv', '.txt')]
    wb = load_workbook(generated[1]); sheet = wb.active
    assert sheet['A2'].value == '01' and sheet['C2'].value == '测量体温应注意什么？'
    assert sheet['C3'].value == '=1+2' and sheet['C3'].data_type == 's'
    assert sheet['E2'].alignment.wrap_text and '记录时间' in sheet['E2'].value
    assert sheet.freeze_panes == 'C2' and sheet.max_row == 4
    wb.close()
    with Path(generated[2]).open(encoding='utf-8-sig', newline='') as stream:
        data = list(csv.DictReader(stream))
    assert data[0]['要点']==rows[0]['要点'] and data[1]['问题']=="'=1+2"
    assert '【解析】观察胸廓起伏。' in Path(generated[3]).read_text(encoding='utf-8')


@pytest.mark.parametrize('name', ['../{chapter}', '..\\..\\{batch}\\x', 'C:/foo/bad"file:*?|', '...', 'CON', 'nul.txt', 'LPT1', 'A'*500])
def test_filename_cannot_escape(tmp_path, name):
    path = handout_path(tmp_path, '../x', {'word.name':name, '_batch':'../bad'})
    assert path.parent == tmp_path.resolve() and path.suffix == '.docx'
    assert not set('\\/:*?"<>|').intersection(path.name)
    assert path.name.split('.')[0].lower() not in {'con', 'nul', 'lpt1'}
    assert len(path.name) < 256


@pytest.mark.parametrize('bad', ['{chapter.__class__}', '{chapter:999999999}', '{', '{unknown}'])
def test_invalid_template(tmp_path, bad):
    with pytest.raises(ValueError, match='模板'):
        handout_path(tmp_path,'',{'word.name':bad})


def test_optional_export_and_failed_write(tmp_path, rows):
    path = tmp_path/'handoff.docx'
    with pytest.raises(ValueError, match='至少'):
        export_lecture(path, rows, {'storage.docx':False})
    assert export_lecture(path, rows, {'storage.docx':False,'storage.txt':True}) == [str(path.with_suffix('.txt'))]
    assert not path.exists()
    with pytest.raises(ValueError,match='页边距'):
        export_lecture(path, rows, {'word.paper':'A5','word.margin':9})
    assert not path.exists()
