"""任务阶段、并发进度、失败统计和取消。仅使用临时文件与本地假模型。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from docx import Document

from mm_qbank.config import ModelEndpoint, ModelRoutes
from mm_qbank.pipeline import lecture_content_run as content
from mm_qbank.pipeline import lecture_scan_run as scan


class FakeModel:
    def __init__(self) -> None:
        self.bad_pages: set[int] = set()
        self.bad_questions: set[int] = set()
        self.release_first = threading.Event()
        self.order: list[int] = []
        self.out_of_order = False

    def chat_vision(self, **kwargs):
        number = int(kwargs['image_bytes'])
        return json.dumps({'页码': str(number), 'lines': [f'题目{number}']})

    def chat_text_json(self, **kwargs):
        text = kwargs['messages'][1]['content']
        if text.startswith('**本次窗口'):
            number = int(text.split('第 ')[1].split(' 页')[0])
            if self.out_of_order and number == 1:
                assert self.release_first.wait(3)
            self.order.append(number)
            if number == 2:
                self.release_first.set()
            if number in self.bad_pages:
                raise ValueError('测试拆题失败')
            return json.dumps({'items': [{'题号': str(number), '问题': f'题目{number}'}]})
        if int(text) in self.bad_questions:
            raise ValueError('测试讲义失败')
        return json.dumps({'items': [{'要点': '测试要点', '讲课内容': f'测试讲课{text}'}]})


@pytest.fixture
def task(tmp_path: Path, monkeypatch):
    cfg = {'lecture_scan': {'vlm': {'use_preprocess': False}, 'assemble': {'max_workers': 3}}}
    for module in (scan, content):
        monkeypatch.setattr(module, 'load_config', lambda _: cfg)
    monkeypatch.setattr(scan, 'lecture_scan_vlm_prompts', lambda: ('', ''))
    monkeypatch.setattr(scan, 'lecture_scan_assemble_prompts', lambda: ('', '__RAW_TEXT__'))
    monkeypatch.setattr(content, 'lecture_content_user_payload_by_tihao', lambda **kw: kw['items'][0]['题号'])
    monkeypatch.setattr(content, 'lecture_content_system', lambda: '测试')
    model = FakeModel()
    monkeypatch.setattr(scan.OpenAICompatClient, 'for_endpoint', lambda *args, **kw: model)
    endpoint = ModelEndpoint('fake-model', 'https://example.invalid/v1', 'not-a-key')
    for i in (1, 2, 3):
        (tmp_path / f'{i}.png').write_bytes(str(i).encode())
    options = dict(input_dir=tmp_path, out_dir=tmp_path / 'out', routes=ModelRoutes((endpoint,), (endpoint,)))
    return model, options


def test_stage_order_counts_and_resume(task):
    model, options = task
    model.out_of_order = True
    events, lectures = [], []
    result = scan.run_lecture_scan_pipeline(**options, on_stage=lambda *e: events.append(e),
                                            on_lecture_progress=lambda *e: lectures.append(e))
    assert model.order.index(2) < model.order.index(1)
    assert events == [('assemble', {'pages': 3, 'windows': 3}),
                      *[('assemble_progress', {'done': i, 'total': 3}) for i in [1, 2, 3]],
                      ('lecture', {'questions': 3})]
    assert lectures == [(1, 3), (2, 3), (3, 3)]
    assert result['n_pages'] == result['n_questions'] == 3
    assert result['failed_windows'] == result['failed_questions'] == 0
    assert result['failed_items'] == [] and not result['partial']
    events.clear()
    retried = scan.run_lecture_scan_pipeline(**options, resume=True, on_stage=lambda *e: events.append(e))
    assert retried['lecture_content']['resumed']
    assert [event for event, _ in events] == ['resume'] * 3


def test_partial_keeps_valid_questions_and_retries(task):
    model, options = task
    model.bad_pages = {2}
    model.bad_questions = {3}
    result = scan.run_lecture_scan_pipeline(**options)
    assert result['partial'] and result['n_questions'] == 2
    assert result['failed_questions'] == result['failed_windows'] == 1
    assert result['failed_items'] == ['拆题窗口 2', '第 3 题']
    text = '\n'.join(p.text for p in Document(result['out_docx']).paragraphs)
    assert '测试讲课1' in text and '本题生成失败' in text
    model.bad_pages.clear()
    model.bad_questions.clear()
    retry = scan.run_lecture_scan_pipeline(**options, resume=True)
    assert not retry['partial'] and retry['n_questions'] == 3
    assert retry['assemble_errors'] == ''
    assert not (options['out_dir'] / 'lecture_errors.json').exists()


@pytest.mark.parametrize('phase,count', [('bad_pages', 'failed_windows'), ('bad_questions', 'failed_questions')])
def test_all_failures_are_not_success(task, phase, count):
    model, options = task
    setattr(model, phase, {1, 2, 3})
    with pytest.raises(scan.LectureStageError) as error:
        scan.run_lecture_scan_pipeline(**options)
    assert error.value.summary[count] == 3
    assert error.value.summary['n_pages'] == 3
    assert not list(options['out_dir'].glob('*.docx'))


@pytest.mark.parametrize('stage', ['assemble', 'assemble_progress', 'lecture'])
def test_cancelled_stage_never_reports_finished(task, stage):
    _, options = task
    cancel = threading.Event()
    result = scan.run_lecture_scan_pipeline(**options, cancel_event=cancel,
                                            on_stage=lambda s, _: cancel.set() if s == stage else None)
    assert result['cancelled'] and result['stage'].endswith('_cancelled')
    assert not list(options['out_dir'].glob('*.docx'))


def test_bad_scan_format_has_no_raw_response(task, monkeypatch):
    model, options = task
    monkeypatch.setattr(model, 'chat_vision', lambda **kw: '{"unexpected":"hidden-text"}')
    with pytest.raises(ValueError, match='识别结果解析失败') as error:
        scan.run_lecture_scan_pipeline(**options)
    assert 'hidden-text' not in str(error.value)


def test_invalid_scan_file_fails_resume(task):
    _, options = task
    result = scan.run_lecture_scan_pipeline(**options)
    manifest = Path(result['manifest'])
    row = json.loads(manifest.read_text(encoding='utf-8').splitlines()[0])
    (options['out_dir'] / row['scan_file']).write_text('bad', encoding='utf-8')
    with pytest.raises(ValueError, match='无法读取'):
        scan.run_lecture_scan_pipeline(**options, resume=True)


def test_paused_lecture_cancelled_before_first_request(task, monkeypatch):
    _, options = task
    cancel, paused = threading.Event(), threading.Event()
    observed = threading.Event()

    def is_paused():
        if paused.is_set():
            observed.set()
            return True
        return False

    calls = []
    monkeypatch.setattr(content, '_chat_json', lambda *_: calls.append(1))
    results = []

    def run():
        results.append(scan.run_lecture_scan_pipeline(
            **options, cancel_event=cancel, paused=is_paused,
            on_stage=lambda kind, _: paused.set() if kind == 'lecture' else None,
        ))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert observed.wait(5)
        assert thread.is_alive() and not calls
    finally:
        cancel.set()
        thread.join(5)
    assert results[0]['stage'] == 'lecture_cancelled' and not calls


def test_empty_lecture_response_not_counted_as_success(task, monkeypatch):
    _, options = task
    monkeypatch.setattr(content, '_chat_json', lambda *_: '{"items":[]}')
    with pytest.raises(scan.LectureStageError) as error:
        scan.run_lecture_scan_pipeline(**options)
    assert error.value.summary['failed_questions'] == 3
    assert not list(options['out_dir'].glob('*.docx'))
