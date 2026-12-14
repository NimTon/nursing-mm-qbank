from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image

from mm_qbank import config, desktop_settings as ds, go_usage
from mm_qbank.runner import BatchRunner

KEY = 'fixture-provider-secret'
GO = 'https://opencode.ai/inference/go/v1'


@pytest.mark.parametrize('key, expected', [('', ''), ('abcd', '****'), ('123456789012', '12****12'),
                                            ('abcdefghij1234', 'abcdefgh********1234'),
                                            ('abcdefgh12345', 'abcdefgh********2345')])
def test_key_preview(key, expected):
    assert ds.masked_key(key) == expected
    if key:
        assert key not in expected


def model(mid='reader', text=True, image=True, **kwargs):
    return dict(id=mid, name=mid, on=True, text=text, image=image) | kwargs


def provider(*models, **kwargs):
    return dict(id='', name='Example', on=True, base='https://example.invalid/v1', key=KEY,
                models=list(models) or [model()]) | kwargs


def settings(*providers, **kwargs):
    return ds.DesktopSettings().updated({'providers': list(providers), **kwargs})


def test_order_capabilities_disable_and_mask():
    first = provider(model('img', text=False), model('txt', image=False), model('both'), model('hidden', on=False))
    second = provider(model('backup', effort='high', efforts={'high': 'deep'}, maxTokens=500))
    cfg = settings(first, second, provider(model('disabled'), on=False))
    routes = cfg.routes()
    assert [r.model for r in routes.llm] == ['txt', 'both', 'backup']
    assert [r.model for r in routes.vlm] == ['img', 'both', 'backup']
    assert routes.llm[-1].reasoning_effort == 'deep' and routes.vlm[-1].max_tokens == 500
    assert KEY not in repr(cfg) + repr(routes) + json.dumps(cfg.public())
    public = cfg.public()
    public['providers'].pop(0)
    assert cfg.updated(public).routes().vlm[0].api_key == KEY
    assert cfg.updated({'providers': []}).routes().llm == ()


def test_save_and_discover_bind_keys_to_original_endpoint():
    cfg = settings(provider())
    draft = cfg.public()['providers'][0]
    assert draft['keyPreview'] == 'fixture-********cret'
    assert 'key' not in draft
    with pytest.raises(ds.SettingsError):
        cfg.target(draft | {'key': draft['keyPreview']})
    assert cfg.target(draft) == ('https://example.invalid/v1', KEY)
    draft['base'] = 'https://another.invalid/v1'
    with pytest.raises(ds.SettingsError):
        cfg.target(draft)
    with pytest.raises(ds.SettingsError):
        cfg.updated({'providers': [draft]})
    draft['key'] = 'replacement'
    assert cfg.updated({'providers': [draft]}).routes().llm[0].api_key == 'replacement'
    draft.update(clearKey=True, key='', on=False)
    assert not cfg.updated({'providers': [draft]}).public()['providers'][0]['hasKey']


@pytest.mark.parametrize('invalid', [provider(model('')), provider(model(), model()),
    provider(model(text=False, image=False)), provider(model(contextWindow=5, maxTokens=6)),
    provider(model(effort='invalid')), provider(model(maxTokens=-3)), provider(key=''),
    provider(base='https://user:pass@example.org/v1'), provider(base='https://example.org/v1?token=x'),
    provider(base='http://remote.invalid/v1')])
def test_invalid_draft_refused(invalid):
    with pytest.raises(ds.SettingsError):
        settings(invalid)


def test_local_no_auth_and_no_accidental_remote_quota():
    cfg = settings(provider(base='http://localhost:11434/v1', key=''),
                   provider(base='https://opencode.ai.proxy.invalid/zen/go/v1'),
                   provider(base='https://opencode.ai/zen/v1'), provider(base=GO, on=False),
                   provider(model(on=False), base=GO))
    assert cfg.routes().llm[0].api_key == 'local'
    assert cfg.usage_source() == ('', '')
    assert settings(provider(base=GO)).usage_source() == (KEY, 'Example')
    cfg = settings(provider(base='https://opencode.ai/zen/go/v1/'), goKey='independent')
    assert cfg.public()['goKeyPreview'] == 'in****nt'
    assert cfg.usage_source()[0] == 'independent'
    assert 'independent' not in json.dumps(cfg.public())
    assert cfg.updated(cfg.public() | {'clearGoKey': True}).usage_source()[0] == KEY


def test_import_merges_same_key_and_model_only(monkeypatch):
    monkeypatch.setattr(ds, 'load_config', lambda: {})
    monkeypatch.setattr(ds, 'model_endpoints', lambda kind, cfg: (
        config.ModelEndpoint('both', GO, KEY), config.ModelEndpoint(kind, GO, KEY),
        config.ModelEndpoint('separate', GO, kind)))
    monkeypatch.delenv('OPENCODE_GO_API_KEY', raising=False)
    cfg = ds.DesktopSettings.from_environment()
    assert len(cfg.providers) == 3
    assert [m.id for m in cfg.providers[0].models] == ['both', 'llm', 'vlm']
    assert [m.model for m in cfg.routes().llm] == ['both', 'llm', 'separate']
    assert [m.model for m in cfg.routes().vlm] == ['both', 'vlm', 'separate']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows DPAPI')
def test_dpapi_roundtrip_and_refused_save(tmp_path, monkeypatch):
    monkeypatch.setattr(ds.DesktopSettings, 'from_environment', classmethod(lambda cls: cls()))
    path = tmp_path / 'test.dpapi'
    store = ds.SettingsStore(path)
    cfg = store.save({'providers': [provider()], 'goKey': 'independent'})
    assert KEY.encode() not in path.read_bytes() and b'independent' not in path.read_bytes()
    assert ds.SettingsStore(path).load() == cfg
    with pytest.raises(ds.SettingsError):
        store.save({'providers': [provider(model(text=False, image=False))]})
    assert ds.SettingsStore(path).load() == cfg
    store.save({'providers': [], 'clearGoKey': True})
    assert ds.SettingsStore(path).load() == ds.DesktopSettings()


def test_usage_percent_reset_and_partial(monkeypatch):
    def fake(url, **kwargs):
        assert url == 'https://opencode.ai/inference/go/v1/usage'
        assert kwargs['headers']['Authorization'] == 'Bearer ' + KEY
        assert kwargs['follow_redirects'] is False
        return httpx.Response(200, json={'usage': {
            'rolling': {'percent': 82, 'resetsAt': '2026-12-15T08:00:00Z'},
            'weekly': {'percent': 100, 'status': 'rate-limited'}, 'monthly': {'percent': -1}}})
    monkeypatch.setattr(httpx, 'get', fake)
    assert not go_usage.fetch_usage('')['ok']
    result = go_usage.fetch_usage(KEY)
    assert result['ok'] and KEY not in str(result)
    assert result['meters']['rolling']['remaining'] == 18
    assert result['meters']['rolling']['reset'] == '2026-12-15T08:00:00+00:00'
    assert result['meters']['weekly']['limited'] and result['meters']['monthly'] is None


@pytest.mark.parametrize('code', [200, 302, 401, 403, 429, 502])
def test_usage_failure_no_body_or_key(monkeypatch, code):
    monkeypatch.setattr(httpx,'get', lambda *a, **kw: httpx.Response(code, text=KEY))
    result = go_usage.fetch_usage(KEY)
    assert not result['ok'] and KEY not in str(result)


def test_task_without_required_model_does_not_start(tmp_path):
    (tmp_path / 'sample.png').touch()
    for missing, item in [('图片', model(image=False)), ('文本', model(text=False))]:
        runner = BatchRunner(lambda e: None)
        result = runner.start(tmp_path, by_folder=True, routes=settings(provider(item)).routes())
        assert not result['ok'] and missing in result['error'] and not runner.running


def test_real_pipeline_uses_model_settings_and_offline_transport(monkeypatch, tmp_path):
    from mm_qbank.pipeline import lecture_scan_run as scan, lecture_content_run as content
    from docx import Document

    cfg = {'lecture_scan': {'vlm': {'use_preprocess': False}}}
    for module in (scan, content):
        monkeypatch.setattr(module, 'load_config', lambda path: cfg)
    monkeypatch.setenv('LLM_REASONING_EFFORT', 'max')
    calls = []
    def send(client, request, **kwargs):
        assert request.url.host == 'example.invalid'
        assert request.headers['Authorization'] == 'Bearer ' + KEY
        body = json.loads(request.content)
        calls.append(body)
        if body['model'] == 'reader':
            assert 'reasoning_effort' not in body and body['max_tokens'] == 600
            assert body['messages'][-1]['content'][-1]['type'] == 'image_url'
            result = {'页码': '1', '章节标题': '测试章节', 'lines': ['1. 测试问题？']}
        else:
            assert body['model'] == 'writer' and body['reasoning_effort'] == 'medium'
            assert body['max_tokens'] == 1000
            result = {'items': [{'题号': '1', '题目类型': 'A1', '问题': '测试问题？',
                                 '要点': '离线测试', '讲课内容': '模型路由已通过验证'}]}
        return httpx.Response(200, request=request, json={'id':'local','model':body['model'],
            'object':'chat.completion','created':0,'choices':[{'index':0,'finish_reason':'stop',
            'message':{'role':'assistant','content':json.dumps(result,ensure_ascii=False)}}]})

    monkeypatch.setattr(httpx.Client, 'send', send)
    Image.new('RGB', (80, 80), 'white').save(tmp_path / 'one.png')
    routes = settings(provider(model('reader', text=False, maxTokens=600), model('ignored',on=False),
                               model('writer', image=False, maxTokens=1000, effort='high', efforts={'high':'medium'}))).routes()
    events = []
    runner = BatchRunner(events.append)
    assert runner.start(tmp_path, by_folder=True, routes=routes)['ok']
    runner._thread.join(15)
    assert not runner.running
    assert events[-1]['kind'] == 'finished', events[-1]
    assert [req['model'] for req in calls] == ['reader','writer','writer']
    assert any('模型路由已通过验证' in p.text for p in Document(events[-1]['docx']).paragraphs)
    assert KEY not in str(events)
