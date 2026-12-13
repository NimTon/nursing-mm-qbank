from __future__ import annotations

import pytest

from mm_qbank.llm.failover import RouteState, call_with_failover_timeout
from mm_qbank.llm.retry import call_with_retries_timeout, is_failover_error


class QuotaError(RuntimeError):
    """模拟 OpenCode Go 额度用尽：429 + usage limit 文案。"""

    status_code = 429

    def __init__(self) -> None:
        super().__init__(
            "Error code: 429 - {'type': 'error', 'error': {'type': 'GoUsageLimitError', "
            "'message': 'OpenCode Go usage limit reached (monthly, resets in 9d 9h).'}}"
        )


class TransientError(RuntimeError):
    status_code = 503

    def __init__(self) -> None:
        super().__init__("503 service unavailable")


def test_quota_error_is_failover_error() -> None:
    assert is_failover_error(QuotaError()) is True
    assert is_failover_error(TransientError()) is False


def test_quota_error_is_not_retried() -> None:
    """额度类错误重试无意义：call_with_retries_timeout 只尝试 1 次。"""
    calls: list[float] = []

    def _fn(t: float) -> str:
        calls.append(t)
        raise QuotaError()

    with pytest.raises(QuotaError):
        call_with_retries_timeout(_fn, base_timeout_s=1.0, tries=3, base_sleep_s=0.0)
    assert len(calls) == 1


def test_transient_error_still_retried() -> None:
    calls: list[float] = []

    def _fn(t: float) -> str:
        calls.append(t)
        raise TransientError()

    with pytest.raises(TransientError):
        call_with_retries_timeout(_fn, base_timeout_s=1.0, tries=3, base_sleep_s=0.0)
    assert len(calls) == 3


def test_quota_failure_switches_to_fallback_immediately() -> None:
    route = RouteState()
    primary_calls: list[str] = []
    fallback_calls: list[str] = []

    def _primary(t: float) -> str:
        primary_calls.append("p")
        raise QuotaError()

    def _fallback(t: float) -> str:
        fallback_calls.append("f")
        return "backup-ok"

    out = call_with_failover_timeout(
        _primary,
        _fallback,
        label="test",
        base_timeout_s=1.0,
        state=route,
        base_sleep_s=0.0,
    )
    assert out == "backup-ok"
    assert len(primary_calls) == 1, "主模型不应重试"
    assert len(fallback_calls) == 1
    assert route.is_down is True


def test_primary_down_skips_primary_on_later_calls() -> None:
    route = RouteState()
    primary_calls: list[int] = []
    fallback_calls: list[int] = []

    def _primary(t: float) -> str:
        primary_calls.append(1)
        raise QuotaError()

    def _fallback(t: float) -> str:
        fallback_calls.append(1)
        return "ok"

    for _ in range(3):
        assert (
            call_with_failover_timeout(
                _primary, _fallback, label="t", base_timeout_s=1.0, state=route, base_sleep_s=0.0
            )
            == "ok"
        )
    # 只在第一次试过主模型，后续直接走备用
    assert len(primary_calls) == 1
    assert len(fallback_calls) == 3


def test_no_fallback_raises_primary_error() -> None:
    def _primary(t: float) -> str:
        raise QuotaError()

    with pytest.raises(QuotaError):
        call_with_failover_timeout(
            _primary, None, label="t", base_timeout_s=1.0, base_sleep_s=0.0
        )


def test_both_fail_raises_runtime_error() -> None:
    def _primary(t: float) -> str:
        raise QuotaError()

    def _fallback(t: float) -> str:
        raise TransientError()

    with pytest.raises(RuntimeError) as ei:
        call_with_failover_timeout(
            _primary,
            _fallback,
            label="t",
            base_timeout_s=1.0,
            state=RouteState(),
            fallback_tries=1,
            base_sleep_s=0.0,
        )
    assert "均失败" in str(ei.value)


@pytest.mark.parametrize("first_fallback_works", [True, False])
def test_two_fallbacks_follow_priority_and_skip_failed_routes(first_fallback_works: bool) -> None:
    state = RouteState()
    calls: list[str] = []

    def primary(timeout: float) -> str:
        calls.append("primary")
        raise QuotaError()

    def first_fallback(timeout: float) -> str:
        calls.append("first")
        if first_fallback_works:
            return "first"
        raise QuotaError()

    def second_fallback(timeout: float) -> str:
        calls.append("second")
        return "second"

    for _ in range(2):
        result = call_with_failover_timeout(
            primary,
            label="test",
            base_timeout_s=1.0,
            state=state,
            base_sleep_s=0.0,
            fallbacks=[(first_fallback, "first"), (second_fallback, "second")],
        )
        assert result == ("first" if first_fallback_works else "second")

    expected = ["primary", "first", "first"] if first_fallback_works else ["primary", "first", "second", "second"]
    assert calls == expected
