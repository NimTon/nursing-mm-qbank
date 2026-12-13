from __future__ import annotations

import pytest

from mm_qbank.llm.client import OpenAICompatClient, _is_unsupported_param_error


class _Msg:
    content = '{"ok": 1}'
    reasoning_content = None


class _Choice:
    message = _Msg()


class _Resp:
    choices = [_Choice()]


class FakeCompletions:
    """记录请求参数；可选地按顺序抛错。"""

    def __init__(self, errors: list[Exception] | None = None) -> None:
        self.calls: list[dict] = []
        self._errors = list(errors or [])

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._errors:
            raise self._errors.pop(0)
        return _Resp()


class ApiError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _client(fake: FakeCompletions) -> OpenAICompatClient:
    c = OpenAICompatClient(api_key="dummy", base_url="https://example.invalid/v1")
    c._client = type("X", (), {"chat": type("Y", (), {"completions": fake})()})()  # type: ignore[assignment]
    return c


def test_text_request_carries_max_effort(monkeypatch) -> None:
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    fake = FakeCompletions()
    _client(fake).chat_text_json(model="m", messages=[{"role": "user", "content": "hi"}], timeout=5)
    assert fake.calls[-1]["reasoning_effort"] == "max"
    assert fake.calls[-1]["response_format"] == {"type": "json_object"}


def test_vision_request_carries_max_effort(monkeypatch) -> None:
    monkeypatch.setenv("VLM_REASONING_EFFORT", "max")
    fake = FakeCompletions()
    _client(fake).chat_vision(
        model="m",
        system="s",
        user_text="u",
        image_bytes=b"\x89PNG\r\n\x1a\n" + b"0" * 32,
        timeout=5,
    )
    assert fake.calls[-1]["reasoning_effort"] == "max"


def test_effort_off_is_not_sent(monkeypatch) -> None:
    monkeypatch.setenv("LLM_REASONING_EFFORT", "off")
    fake = FakeCompletions()
    _client(fake).chat_text_json(model="m", messages=[{"role": "user", "content": "hi"}], timeout=5)
    assert "reasoning_effort" not in fake.calls[-1]


def test_explicit_effort_overrides_env(monkeypatch) -> None:
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    fake = FakeCompletions()
    _client(fake).chat_text_json(
        model="m", messages=[{"role": "user", "content": "hi"}], timeout=5, reasoning_effort="low"
    )
    assert fake.calls[-1]["reasoning_effort"] == "low"


def test_unsupported_effort_falls_back_once(monkeypatch) -> None:
    """网关不认识 reasoning_effort 时，去掉它重试，而不是整体失败。"""
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    fake = FakeCompletions([ApiError("Unsupported parameter: reasoning_effort", 400)])
    out = _client(fake).chat_text_json(model="m", messages=[{"role": "user", "content": "hi"}], timeout=5)
    assert out == '{"ok": 1}'
    assert len(fake.calls) == 2
    assert "reasoning_effort" in fake.calls[0]
    assert "reasoning_effort" not in fake.calls[1]
    assert fake.calls[1]["response_format"] == {"type": "json_object"}


def test_quota_error_is_not_degraded(monkeypatch) -> None:
    """429 额度错误不能被当成“参数不支持”而降级重试。"""
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    fake = FakeCompletions([ApiError("openai.RateLimitError: GoUsageLimitError usage limit reached", 429)])
    with pytest.raises(ApiError):
        _client(fake).chat_text_json(model="m", messages=[{"role": "user", "content": "hi"}], timeout=5)
    assert len(fake.calls) == 1


def test_is_unsupported_param_error() -> None:
    assert _is_unsupported_param_error(ApiError("Unsupported parameter: reasoning_effort", 400), ["reasoning_effort"])
    assert not _is_unsupported_param_error(ApiError("rate limit", 429), ["reasoning_effort"])
    assert not _is_unsupported_param_error(ApiError("bad gateway", 502), ["reasoning_effort"])
