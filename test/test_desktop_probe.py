"""桌面测试只使用临时图片与内存 HTTP 传输。"""

import base64
import io
import json

import httpx
import pytest
from PIL import Image

from mm_qbank import desktop_probe as dp
from mm_qbank.preprocess import image


def decode(url):
    assert url.startswith('data:image/png;base64,')
    return Image.open(io.BytesIO(base64.b64decode(url.split(',')[1])))


def test_preview_draft_effect_and_cleanup(tmp_path, monkeypatch):
    path = tmp_path / '校正前.png'
    Image.new('RGB', (1200, 900), (180, 35, 27)).save(path)
    original = path.read_bytes()
    opts = {'lecture_scan.vlm.use_preprocess': False, 'preprocess.max_long_edge': 160,
            'preprocess.tone_mode': 'shaded', 'preprocess.deskew.enabled': False,
            'preprocess.perspective.enabled': False, 'preprocess.auto_rotate_ocr.enabled': False,
            'preprocess.perspective.approx_epsilon_ratios': [0.02, 0.04], 'other': 99}
    result = dp.preview(path, opts)
    assert result['name'] == path.name and result['before'] == result['after']
    assert decode(result['before']).size == (960, 720)
    dests = []
    actual = image.preprocess_image

    def capture(src, dst, **kwargs):
        dests.append(dst)
        assert kwargs['perspective'] == {'enabled': False, 'approx_epsilon_ratios': [0.02, 0.04]}
        return actual(src, dst, **kwargs)

    monkeypatch.setattr(image, 'preprocess_image', capture)
    opts['lecture_scan.vlm.use_preprocess'] = True
    result = dp.preview(path, opts)
    processed = decode(result['after'])
    assert processed.size == (160, 120) and len(set(processed.getpixel((5, 5)))) == 1
    assert path.read_bytes() == original and not dests[0].parent.exists()


def test_preview_invalid_and_temporary_file_cleanup(tmp_path, monkeypatch):
    path = tmp_path / 'private-name.jpg'
    path.write_bytes(b'invalid')
    assert dp.preview(path, {})['ok'] is False
    Image.new('RGB', (18, 18)).save(path)
    dests = []

    def fail(src, dst, **kwargs):
        dests.append(dst)
        dst.touch()
        raise OSError(str(path))

    monkeypatch.setattr(image, 'preprocess_image', fail)
    result = dp.preview(path, {})
    assert not result['ok'] and path.name not in result['error'] and not dests[0].parent.exists()


@pytest.fixture
def mock_http(monkeypatch):
    calls, replies = [], []

    def handler(request):
        calls.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            return httpx.Response(200, json={'choices': [{'message': {'content': reply}}]})
        return reply

    client = httpx.Client

    def factory(**kwargs):
        assert not kwargs['follow_redirects'] and not kwargs['trust_env']
        return client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, 'Client', factory)
    return calls, replies


def test_connection_delegates_without_returning_catalog(monkeypatch):
    def catalog(base, key, protocol):
        assert (base, key, protocol) == ('https://example.invalid/openai/v1', 'fake', 'azure')
        return {'ok': True, 'models': [{'id': 'unused'}]}

    monkeypatch.setattr(dp.model_catalog, 'discover_models', catalog)
    result = dp.probe('https://example.invalid/openai/v1/', 'fake', None, 'connection', 'azure')
    assert result['ok'] and '1' in result['message'] and 'unused' not in str(result)


def test_connection_gets_models_only(mock_http):
    calls, replies = mock_http
    replies.append(httpx.Response(200, json={'data': [{'id': 'one'}, {'id': 'two'}]}))
    result = dp.probe('https://example.invalid/openai/v1', 'fake-secret', None, 'connection', 'azure')
    req, = calls
    assert result['ok'] and '2' in result['message']
    assert req.method == 'GET' and req.url.path == '/openai/v1/models'
    assert req.headers['api-key'] == 'fake-secret' and 'Authorization' not in req.headers


@pytest.mark.parametrize('base, key, protocol', [('http://127.0.0.1:8080/v1', '', 'openai'),
    ('https://opencode.ai/inference/go/v1', 'test-key', 'openai'),
    ('https://example.invalid/openai/v1', 'test-key', 'azure')])
def test_text_auth_and_limits(mock_http, base, key, protocol):
    calls, replies = mock_http
    replies.append('OK！')
    assert dp.probe(base, key, {'id': 'one'}, 'text', protocol)['ok']
    req, = calls
    assert str(req.url) == base + '/chat/completions'
    assert ('x-opencode-session' in req.headers) == ('opencode.ai' in base)
    assert req.headers.get('api-key') == (key if protocol == 'azure' else None)
    assert req.headers.get('Authorization') == (f'Bearer {key}' if key and protocol == 'openai' else None)
    body = json.loads(req.content)
    assert body['model'] == 'one' and 0 < body['max_tokens'] <= 128
    assert len(body['messages']) == 1 and not body['stream']


def test_image_requires_recognizing_local_swatch(mock_http, monkeypatch):
    calls, replies = mock_http
    replies.extend(['蓝色', 'red'])
    monkeypatch.setattr(dp.secrets, 'choice', lambda _: 'BLUE')
    for success in (True, False):
        result = dp.probe('https://example.invalid/v1', 'fake', {'id': 'm', 'image': 'user-photo'}, 'image')
        assert result['ok'] is success
    req = calls[0]
    text, picture = json.loads(req.content)['messages'][0]['content']
    assert 'BLUE' not in text['text'] and b'user-photo' not in req.content
    assert decode(picture['image_url']['url']).getpixel((0, 0)) == (0, 0, 255)


@pytest.mark.parametrize('reply', ['private-content', httpx.Response(200, text='private-content'),
    httpx.Response(200, json={'choices': []}), httpx.ReadTimeout('private-content'),
    *[httpx.Response(n, text='private-content') for n in (301, 401, 403, 429, 500)]])
def test_safe_failure_never_retries(mock_http, reply):
    calls, replies = mock_http
    replies.append(reply)
    result = dp.probe('https://example.invalid/v1', 'fake-secret', {'id': 'm'}, 'text')
    assert len(calls) == 1 and not result['ok']
    assert 'fake-secret' not in result['error'] and 'private-content' not in result['error']


def test_refuses_invalid_endpoint_and_missing_model_without_io(mock_http):
    assert not dp.probe('http://remote.invalid/v1', 'fake', {'id': 'one'}, 'text')['ok']
    assert not dp.probe('https://example.invalid/v1', 'fake', None, 'text')['ok']
    assert not mock_http[0]
