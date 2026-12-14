from __future__ import annotations

import random
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from mm_qbank.llm.policy import RequestPolicy

try:
    # openai>=1.x
    from openai import (  # type: ignore
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
        RateLimitError,
    )
except Exception:  # noqa: BLE001
    APIConnectionError = APIStatusError = APITimeoutError = RateLimitError = ()  # type: ignore

T = TypeVar("T")


def _is_timeout_exc(e: BaseException) -> bool:
    if isinstance(e, APITimeoutError):
        return True
    msg = (str(e) or "").lower()
    return "timed out" in msg or "timeout" in msg


# 额度/计费/鉴权类错误：再怎么重试也不会成功，应立刻改用备用模型
_FAILOVER_HINTS = (
    "usage limit",
    "usagelimit",
    "quota",
    "insufficient_quota",
    "monthly",
    "billing",
    "exceeded your current",
    "out of credits",
    "extra usage",
    "go plus",
    "credit balance",
    "no available channel",
    "余额",
    "额度",
)


def is_failover_error(e: BaseException) -> bool:
    """
    判断是否属于「重试无意义、应直接切备用模型」的错误。

    覆盖：额度/套餐用尽（如 OpenCode Go 的 ``GoUsageLimitError``）、429 限流、
    401/402/403 鉴权或余额问题、以及“模型不存在”这类配置错误。
    """
    msg = (str(e) or "").lower()
    if any(h in msg for h in _FAILOVER_HINTS):
        return True
    code = getattr(e, "status_code", None)
    if code in (401, 402, 403, 429):
        return True
    if code == 404 and "model" in msg:
        return True
    return "429" in msg or "rate limit" in msg


def _is_retryable_exc(e: BaseException) -> bool:
    if isinstance(e, (APIConnectionError, APITimeoutError, RateLimitError)):
        return True
    if isinstance(e, APIStatusError):
        # 5xx/429 通常可重试；4xx 大多不可重试
        code = getattr(e, "status_code", None)
        if code in (429, 500, 502, 503, 504):
            return True
        if isinstance(code, int) and 500 <= code <= 599:
            return True
        return False
    # 兜底：某些兼容网关/底层 httpx 抛出来的异常类型不同，按文案做保守判断
    msg = (str(e) or "").lower()
    return any(
        k in msg
        for k in (
            "timeout",
            "timed out",
            "connection",
            "connect",
            "reset",
            "temporarily",
            "try again",
            "rate limit",
            "429",
            "502",
            "503",
            "504",
            "service unavailable",
            "bad gateway",
            "gateway",
        )
    )


def call_with_retries(
    fn: Callable[[], T],
    *,
    tries: int = 3,
    base_sleep_s: float = 1.0,
    max_sleep_s: float = 8.0,
    on_retry: Callable[[int, BaseException, float], Any] | None = None,
    fatal_check: Callable[[BaseException], bool] | None = None,
) -> T:
    """
    对网络/HTTP 类失败进行最多 tries 次重试（指数退避 + 抖动）。
    - tries: 总尝试次数（包含第一次）
    - on_retry: 当将要重试时回调 (attempt_idx 从 1 开始, exc, sleep_s)
    - fatal_check: 返回 True 的错误不再重试，直接抛出（默认：额度/限流/鉴权类错误）
    """
    check = fatal_check or is_failover_error
    if tries < 1:
        tries = 1
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if attempt >= tries or (not _is_retryable_exc(e)) or check(e):
                raise
            # exponential backoff with jitter
            sleep_s = min(max_sleep_s, base_sleep_s * (2 ** (attempt - 1)))
            sleep_s = sleep_s * (0.75 + random.random() * 0.5)
            if on_retry is not None:
                on_retry(attempt, e, float(sleep_s))
            time.sleep(float(sleep_s))
    # unreachable
    return fn()


def call_with_retries_timeout(
    fn: Callable[[float], T],
    *,
    base_timeout_s: float,
    tries: int = 3,
    base_sleep_s: float = 1.0,
    max_sleep_s: float = 8.0,
    on_retry: Callable[[int, BaseException, float, float], Any] | None = None,
    fatal_check: Callable[[BaseException], bool] | None = None,
    policy: RequestPolicy | None = None,
) -> T:
    """
    带 timeout 递增的重试：
    - 第 1 次使用 base_timeout_s
    - 超时后将后续请求延长至基准值的指定倍数（默认 2 倍，不累乘）。
    - 有任务策略时使用其退避参数，并在等待中响应取消。
    - fatal_check: 返回 True 的错误不再重试，直接抛出（默认：额度/限流/鉴权类错误）

    on_retry 回调参数: (attempt_idx, exc, sleep_s, next_timeout_s)
    """
    check = fatal_check or is_failover_error
    if tries < 1:
        tries = 1
    if policy:
        base_sleep_s, max_sleep_s = policy.initial, policy.maximum
    next_timeout_s = float(base_timeout_s)
    for attempt in range(1, tries + 1):
        if policy:
            policy.check_cancelled()
        timeout_s = next_timeout_s
        try:
            return fn(timeout_s)
        except Exception as e:  # noqa: BLE001
            retryable = _is_retryable_exc(e)
            if policy:
                policy.check_cancelled()
                if policy.immediate_switch(e) is not None:
                    raise
                status = getattr(e, 'status_code', None)
                retryable |= isinstance(e, (TimeoutError, ConnectionError)) or (
                    isinstance(status, int) and 500 <= status < 600
                )
            if attempt >= tries or not retryable or check(e):
                raise
            if _is_timeout_exc(e) or (policy and isinstance(e, TimeoutError)):
                next_timeout_s = float(base_timeout_s) * (policy.multiplier if policy else 2)
            step = 2 ** (attempt - 1) if not policy or policy.exponential else 1
            sleep_s = min(max_sleep_s, base_sleep_s * step)
            if not policy:
                sleep_s *= 0.75 + random.random() * 0.5
            if on_retry is not None:
                on_retry(attempt, e, float(sleep_s), float(next_timeout_s))
            if not policy:
                time.sleep(float(sleep_s))
            elif policy.cancel_event.wait(sleep_s):
                raise CancelledError('任务已取消') from None
    return fn(next_timeout_s)
