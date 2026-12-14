"""桌面设置的离线管线集成测试。启用快照时禁止触发磁盘配置重载。"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from mm_qbank.config import ModelEndpoint, ModelRoutes
from mm_qbank.pipeline import lecture_content_run as content
from mm_qbank.pipeline import lecture_scan_run as scan


class FixtureClient:
    def __init__(self):
        self.skip_pages = set()
        self.fail_windows = set()
        self.corrupt = False
        self.seen = []
        self.chapters = {}

    def chat_vision(self, **kw):
        n = int(kw['image_bytes'])
        self.seen.append((kw['model'], kw['temperature'], kw['timeout']))
        if n in self.skip_pages:
            raise ValueError('识别异常')
        return json.dumps({'页码': str(n), '章节标题': self.chapters.get(n, '第一章'), 'lines': [f'问题{n}']})

    def chat_text_json(self, **kw):
        self.seen.append((kw['model'], kw['temperature'], kw['timeout']))
        system, prompt = [m['content'] for m in kw['messages']]
        if system == 'assemble':
            n = int(prompt.split('第 ')[1].split(' 页')[0])
            if n in self.fail_windows:
                raise ValueError('拆题失败')
            return json.dumps({'items':[{'题号':'1', '问题':f'问题{n}'}]})
        if self.corrupt and system != 'repair':
            return 'not-json sample-secret'
        return json.dumps({'items':[{'要点': '要点', '讲课内容': f'讲课{prompt}'}]})


@pytest.fixture
def case(tmp_path, monkeypatch):
    fake = FixtureClient()
    for module in (scan, content):
        monkeypatch.setattr(module, 'load_config', lambda *_: pytest.fail('重新加载配置'))
    monkeypatch.setattr(scan.OpenAICompatClient, 'for_endpoint', lambda *a, **kw: fake)
    monkeypatch.setattr(scan, 'lecture_scan_vlm_prompts', lambda: ('scan', ''))
    monkeypatch.setattr(scan, 'lecture_scan_assemble_prompts', lambda: ('assemble', '__RAW_TEXT__'))
    monkeypatch.setattr(content, 'lecture_content_system', lambda: 'lecture')
    monkeypatch.setattr(content, 'lecture_content_user_payload_by_tihao', lambda **kw: kw['items'][0]['问题'])
    monkeypatch.setattr(content, 'lecture_content_repair_prompts', lambda **kw: ('repair','修复'))
    def model(name):
        return ModelEndpoint(name, 'https://fixture.invalid/v1', 'sample-secret')
    for n in range(1, 4):
        (tmp_path/f'{n}.jpg').write_bytes(str(n).encode())
    settings = {'lecture_scan.vlm.use_preprocess':False, 'lecture_scan.vlm.max_workers':1,
                'lecture_scan.vlm.temperature':0.12, 'lecture_scan.vlm.timeout_seconds':30,
                'lecture_scan.assemble.temperature':0.23, 'lecture_scan.assemble.timeout_seconds':31,
                'lecture_scan.assemble.max_workers':1, 'lecture_scan.assemble.dedup':False,
                'lecture_scan.lecture.max_workers':1, 'lecture_content.temperature':0.34,
                'lecture_content.timeout_seconds':32, 'storage.docx':False, 'storage.csv':True,
                'storage.txt':True, 'word.name':'{chapter}_导出'}
    params = dict(input_dir=tmp_path, out_dir=tmp_path/'out', options=settings,
                  routes=ModelRoutes((model('split'),),(model('read'),)),
                  lecture_routes=ModelRoutes((model('write'),),()))
    return fake, params


def run(params, **kw):
    return scan.run_lecture_scan_pipeline(**params, **kw)


def test_snapshot_routes_duplicate_ids_and_resume(case):
    fake, params = case
    def mutate(stage, data):
        if stage == 'assemble':
            params['options']['lecture_content.temperature'] = 0.99
            params['options']['storage.txt'] = False
    result = run(params, on_stage=mutate)
    assert not result['out_docx'] and result['n_questions'] == 3
    assert result['outputs'] == [result['out_csv'], result['out_txt']]
    assert [Path(p).name for p in result['outputs']] == ['第一章_导出.csv', '第一章_导出.txt']
    with Path(result['out_csv']).open(encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
        assert [r['讲课内容'] for r in rows] == ['讲课问题1','讲课问题2','讲课问题3']
    assert fake.seen == [('read',0.12,30)]*3 + [('split',0.23,31)]*3 + [('write',0.34,32)]*3
    fake.seen.clear()
    params['options']['storage.txt'] = True
    assert run(params,resume=True)['outputs'] == result['outputs']
    assert not fake.seen
    Path(result['out_txt']).unlink()
    assert run(params,resume=True)['outputs'] == result['outputs']
    assert fake.seen == [('write',0.99,32)]*3


def test_preprocess_snapshot_and_dedup(case,monkeypatch):
    fake, params = case
    seen = []
    def preprocess(src, dst, **kw):
        seen.append(kw)
        dst.write_bytes(src.read_bytes())
    monkeypatch.setattr(scan, 'preprocess_image',preprocess)
    params['options'].update({'lecture_scan.vlm.use_preprocess': True, 'preprocess.max_long_edge':1600,
                              'preprocess.deskew.enabled':True, 'preprocess.perspective.min_area_ratio':0.1,
                              'preprocess.auto_rotate_ocr.enabled':False, 'preprocess.tone_mode':'shaded',
                              'lecture_scan.assemble.dedup':True})
    assert run(params)['n_questions']==1
    assert seen==[dict(max_long_edge=1600, deskew={'enabled':True}, tone_mode='shaded',
                       perspective={'min_area_ratio':0.1}, auto_rotate_ocr={'enabled':False})]*3


def test_skip_bad_page_and_prevent_invalid_resume(case):
    fake, params=case
    fake.skip_pages.add(2)
    params['options']['lecture_scan.vlm.on_error']='skip'
    params['options']['lecture_scan.vlm.max_workers']=3
    r=run(params)
    assert r['partial'] and r['n_pages']==2 and r['failed_pages']==1 and r['n_questions']==2
    assert '2.jpg' in str(r['failed_items']) and '讲课问题3' in Path(r['out_txt']).read_text(encoding='utf-8-sig')
    with pytest.raises(ValueError,match='原图目录'):
        run(params,resume=True)


def test_skip_all_pages_stops(case):
    fake, params=case
    fake.skip_pages.update((1,2,3))
    params['options']['lecture_scan.vlm.on_error']='skip'
    with pytest.raises(scan.LectureStageError) as err:
        run(params)
    assert err.value.summary['failed_pages']==3


def test_disallow_partial_assemble(case):
    fake, params=case
    fake.fail_windows.add(2)
    params['options']['lecture_scan.assemble.allow_partial']=False
    with pytest.raises(scan.LectureStageError) as err:
        run(params)
    assert err.value.summary['failed_windows']==1 and not any(row[0]=='write' for row in fake.seen)
    fake.fail_windows.clear()
    assert not run(params,resume=True)['partial']


@pytest.mark.parametrize('keep,repair',[(False,False),(True,False),(True,True),(False,True)])
def test_repair_and_invalid_storage(case,keep,repair):
    fake,params=case
    fake.corrupt=True
    params['options'].update({'storage.keep_invalid':keep, 'lecture_content.repair_json':repair})
    if repair:
        assert not run(params)['partial']
    else:
        with pytest.raises(scan.LectureStageError) as err:
            run(params)
        assert err.value.summary['failed_questions']==3
    assert len([r for r in fake.seen if r[0]=='write'])==(6 if repair else 3)
    files=list((params['out_dir']/'lecture_content_invalid_json').glob('*.txt'))
    assert len(files)==(3 if keep else 0)
    assert all('sample-secret' not in p.read_text(encoding='utf8') for p in files)


def test_page_chapters_drive_word_paging(case):
    from docx import Document

    fake, params = case
    fake.chapters = {1: '第一章', 2: '第一章', 3: '第二章'}
    params['options'].update({'storage.docx': True, 'storage.csv': False, 'storage.txt': False,
                              'lecture_scan.assemble.dedup': False, 'word.new_page': False,
                              'word.chapter_page': True})
    result = run(params)
    assert result['n_questions'] == 3
    assert [Path(p).suffix for p in result['outputs']] == ['.docx']
    headings = [p for p in Document(result['out_docx']).paragraphs if p.style.name == 'Heading 1']
    # 每题一个标题；仅在章节变化的那题前分页（第一章首题不分页）。
    breaks = [bool(h.paragraph_format.page_break_before) for h in headings]
    assert breaks == [False, False, True]


def test_same_question_id_in_other_chapter_survives_dedup(case):
    fake, params = case
    fake.chapters = {1: '第一章', 2: '第二章', 3: '第二章'}
    params['options']['lecture_scan.assemble.dedup'] = True
    # 三个窗口都返回题号 1；不同章节的应保留，同章节的只留一条。
    result = run(params)
    assert result['n_questions'] == 2
    # 两章的讲义内容必须各自对应，不能被同号题覆盖。
    text = Path(result['out_txt']).read_text(encoding='utf-8-sig')
    assert '讲课问题1' in text and '讲课问题2' in text and '讲课问题3' not in text
