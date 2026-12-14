"""主备模型切换：失败即走备用，不在主模型上反复重试。"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from functools import partial
from typing import TypeVar

from mm_qbank.llm.policy import RequestPolicy
from mm_qbank.llm.retry import call_with_retries_timeout

T = TypeVar("T")

_log = logging.getLogger(__name__)


def _short(e: BaseException, limit: int = 280) -> str:
    s = " ".join(str(e).split())
    return s[:limit]


class RouteState:
    """跨并行请求记录本阶段已经失败的路由。"""

    def __init__(self, policy: RequestPolicy | None = None) -> None:
        self.policy = policy
        self._lock = threading.Lock()
        self._reasons: dict[int, str] = {}
        self._expiry: dict[int, float] = {}

    def _expired(self, index: int) -> bool:
        if index in self._expiry and self._expiry[index] <= time.monotonic():
            del self._expiry[index]
            self._reasons.pop(index, None)
            return True
        return False

    @property
    def is_down(self) -> bool:
        return self.is_route_down(0)

    @property
    def reason(self) -> str:
        with self._lock:
            self._expired(0)
            return self._reasons.get(0, "")

    def is_route_down(self, index: int) -> bool:
        with self._lock:
            return not self._expired(index) and index in self._reasons

    def mark_down(self, reason: str = "", *, index: int = 0) -> bool:
        """标记路由不可用，首次标记时返回 True。"""
        with self._lock:
            if self.policy is not None:
                if not self.policy.cooldown:
                    return True  # 本次仍切换，下一次从主模型开始。
                self._expired(index)
                self._expiry.setdefault(index, time.monotonic() + self.policy.cooldown)
            first = index not in self._reasons
            if first or reason:
                self._reasons[index] = reason
            return first


def call_with_failover_timeout(
    primary: Callable[[float], T],
    fallback: Callable[[float], T] | None = None,
    *,
    label: str,
    base_timeout_s: float,
    state: RouteState | None = None,
    primary_tries: int = 2,
    fallback_tries: int = 2,
    base_sleep_s: float = 1.0,
    log: logging.Logger | None = None,
    primary_name: str = "",
    fallback_name: str = "",
    fallbacks: Sequence[tuple[Callable[[float], T], str]] = (),
) -> T:
    """
    按顺序调用主模型和备用模型。共享 ``state`` 的后续请求会跳过本阶段已经失败的前序路由。

    额度、限流和鉴权类错误立即切换。偶发网络错误由现有的超时重试机制处理。
    """
    logger = log or _log
    route_state = state if state is not None else RouteState()
    policy = route_state.policy
    if policy is not None:
        primary_tries = policy.primary_attempts
        fallback_tries = policy.backup_attempts
    routes = [(primary, primary_name or "主模型", primary_tries)]
    if fallback is not None:
        routes.append((fallback, fallback_name or "备用模型", fallback_tries))
    routes.extend((call, name, fallback_tries) for call, name in fallbacks)
    failures: list[str] = []
    last = len(routes) - 1

    def _on_retry(
        attempt: int, exc: BaseException, sleep_s: float, _timeout_s: float, *, name: str, tries: int
    ) -> None:
        logger.warning(
            "%s %s 重试 %s/%s sleep=%.2fs err=%s: %s",
            label,
            name,
            attempt + 1,
            tries,
            sleep_s,
            type(exc).__name__,
            _short(exc),
            extra={"retry_info": (name, attempt + 1, tries, exc)},
        )

    for index, (call, name, tries) in enumerate(routes):
        if index < last and route_state.is_route_down(index):
            continue
        try:
            return call_with_retries_timeout(
                call,
                base_timeout_s=base_timeout_s,
                tries=tries,
                base_sleep_s=base_sleep_s,
                on_retry=partial(_on_retry, name=name, tries=tries),
                policy=policy,
            )
        except Exception as exc:  # noqa: BLE001
            if policy is not None:
                policy.check_cancelled()
                if policy.immediate_switch(exc) is False:
                    raise
            if index == last:
                if failures:
                    failures.append(f"{name}={_short(exc)}")
                    raise RuntimeError(f"{label} 主备模型均失败：{'；'.join(failures)}") from exc
                raise
            reason = _short(exc)
            failures.append(f"{name}={reason}")
            if route_state.mark_down(reason, index=index):
                target = next(i for i in range(index + 1, last + 1) if i == last or not route_state.is_route_down(i))
                logger.warning("%s %s 失败，切换至 %s：%s", label, name, routes[target][1], reason,
                               extra={"switch_info": (name, routes[target][1], exc)})

    raise AssertionError("缺少可调用的模型路由")
