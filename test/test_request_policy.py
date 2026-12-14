"""桌面请求策略。仅使用内存模型与可控时钟。"""
from __future__ import annotations

import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from mm_qbank.llm import client, policy
from mm_qbank.llm.failover import RouteState, call_with_failover_timeout
from mm_qbank.llm.policy import RequestPolicy, TokenBudgetError


def run(state, primary, backup):
    return call_with_failover_timeout(primary, backup, state=state, label='测试', base_timeout_s=12)


@pytest.mark.parametrize('enabled, waits', [(True, [2, 4, 5]), (False, [2, 2, 2])])
def test_backoff(monkeypatch, enabled, waits):
    p = RequestPolicy({'request.primary_attempts': 4, 'request.initial': 2, 'request.maximum': 5,
                       'request.exponential': enabled, 'request.multiplier': 3})
    delays, timeouts = [], []
    monkeypatch.setattr(p.cancel_event, 'wait', delays.append)

    def slow(timeout):
        timeouts.append(timeout)
        raise TimeoutError()

    assert run(RouteState(p), slow, lambda t: t) == 12
    assert timeouts == [12, 36, 36, 36] and delays == waits


@pytest.mark.parametrize('retry, attempts', [(True, 5), (False, 2)])
def test_fallback_attempts(retry, attempts):
    p = RequestPolicy({'request.primary_attempts': 2, 'request.backup_attempts': 3, 'request.initial': 0,
                       'request.retry': retry, 'request.extend_timeout': False})
    seen = []

    def fail(timeout):
        seen.append(timeout)
        raise TimeoutError('timeout')

    with pytest.raises(RuntimeError, match='主备模型均失败'):
        run(RouteState(p), fail, fail)
    assert seen == [12] * attempts


@pytest.mark.parametrize('code, option', [(401,'auth'), (403,'auth'), (402,'quota'), (429,'quota'), (404,'not_found')])
@pytest.mark.parametrize('enabled', [True, False])
def test_switches(code, option, enabled):
    state = RouteState(RequestPolicy({'request.' + option: enabled}))
    attempts = []

    def deny(timeout):
        attempts.append(timeout)
        error = RuntimeError('connection refused')
        error.status_code = code
        raise error

    if enabled:
        assert run(state, deny, lambda t: '备用') == '备用'
    else:
        with pytest.raises(RuntimeError, match='refused'):
            run(state, deny, lambda t: '备用')
    assert attempts == [12] and state.is_down == enabled


def test_cooldown(monkeypatch):
    now = [0]
    monkeypatch.setattr(policy.time, 'monotonic', lambda: now[0])
    state = RouteState(RequestPolicy({'request.cooldown': 2}))
    assert state.mark_down('HTTP 429')
    now[0] = 119
    assert run(state, lambda _: 1, lambda _: 2) == 2
    now[0] = 120
    assert run(state, lambda _: 1, lambda _: 2) == 1
    assert not state.reason
    other = RouteState(RequestPolicy({'request.disable_failed': False}))
    assert other.mark_down('HTTP 429') and not other.is_down


def test_cancel_during_retry():
    state = RouteState(RequestPolicy({'request.initial': 100, 'request.maximum': 100}))
    ready = threading.Event()

    def fail(timeout):
        ready.set()
        raise TimeoutError()

    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(run, state, fail, lambda t: pytest.fail('unexpected fallback'))
        assert ready.wait(1)
        state.policy.cancel_event.set()
        with pytest.raises(CancelledError):
            work.result(timeout=1)
    assert not state.is_down


def test_concurrency_and_cancellation():
    p = RequestPolicy({'request.concurrency': 1})
    active, release = threading.Event(), threading.Event()

    def slow():
        active.set()
        return release.wait(3)

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(p.request, slow, {})
        assert active.wait(1)
        two = pool.submit(p.request, lambda: 'unexpected', {})
        try:
            with pytest.raises(TimeoutError):
                two.result(timeout=.1)
            p.cancel_event.set()
            with pytest.raises(CancelledError):
                two.result(timeout=1)
        finally:
            release.set()
        assert one.result()


@pytest.mark.parametrize('limits', [{'request.tpm': 100}, {'request.rpm': 1}])
def test_sliding_window_and_actual_usage(limits, monkeypatch):
    p = RequestPolicy(limits)
    now = [0]
    monkeypatch.setattr(policy.time, 'monotonic', lambda: now[0])
    waits = []

    def wait(_):
        waits.append(now[0])
        assert len(waits) == 1
        now[0] += 1

    monkeypatch.setattr(p._lock, 'wait', wait)
    p.request(lambda: SimpleNamespace(usage=SimpleNamespace(total_tokens=99)), {})
    now[0] = 59
    assert p.request(lambda: 'ok', {}) == 'ok'
    assert waits == [59]


def test_image_limit_without_encoding_as_text():
    p = RequestPolicy({'request.tpm': 1200})
    image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'a' * 5000}}
    assert p.request(lambda **kw: 'ok', {'messages':[{'content':[image]}]}) == 'ok'
    with pytest.raises(TokenBudgetError):
        p.request(lambda **kw: 'unexpected', {'messages':[{'content':[image, image]}]})


def test_sdk_no_nested_retry_and_parameter_downgrade(monkeypatch):
    options, attempts = [], []

    def create(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            exc = RuntimeError('unsupported reasoning_effort')
            exc.status_code = 400
            raise exc
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='test'))])

    def sdk(**kwargs):
        options.append(kwargs)
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setattr(client, 'OpenAI', sdk)
    p = RequestPolicy({'request.rpm': 5})
    endpoint = SimpleNamespace(api_key='dummy', base_url='https://test.invalid/v1', reasoning_effort='high',
                               max_tokens=100, policy=p)
    c = client.OpenAICompatClient.for_endpoint(endpoint)
    assert c.chat_text_json(model='fake', messages=[]) == 'test'
    assert len(p._history) == len(attempts) == 2
    assert options[0]['max_retries'] == 0 and 'reasoning_effort' not in attempts[1]
    client.OpenAICompatClient(api_key='dummy', base_url=endpoint.base_url)
    assert 'max_retries' not in options[1]


@pytest.mark.parametrize('protocol', ['openai', 'azure'])
def test_wire_protocol(monkeypatch, protocol):
    calls = []

    def send(session, request, **kwargs):
        calls.append(request)
        assert str(request.url) == 'https://example.invalid/openai/v1/chat/completions'
        if protocol == 'azure':
            assert request.headers['api-key'] == 'dummy'
            assert 'authorization' not in request.headers
            assert not session.follow_redirects
        else:
            assert request.headers['authorization'] == 'Bearer dummy'
            assert 'api-key' not in request.headers
        return httpx.Response(503, request=request, json={'error': {'message':'unavailable'}})

    monkeypatch.setattr(httpx.Client, 'send', send)
    ep = SimpleNamespace(api_key='dummy', base_url='https://example.invalid/openai/v1', reasoning_effort='off',
                         max_tokens=None, policy=RequestPolicy({}), protocol=protocol)
    c = client.OpenAICompatClient.for_endpoint(ep)
    with pytest.raises(Exception) as err:
        c.chat_text_json(model='fake', messages=[])
    assert err.value.status_code == 503 and len(calls) == 1
    c._client.close()
