"""主备模型切换：失败即走备用，不在主模型上反复重试。"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from functools import partial
from typing import TypeVar

from mm_qbank.llm.retry import call_with_retries_timeout

T = TypeVar("T")

_log = logging.getLogger(__name__)


def _short(e: BaseException, limit: int = 280) -> str:
    s = " ".join(str(e).split())
    return s[:limit]


class RouteState:
    """跨并行请求记录本阶段已经失败的路由。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reasons: dict[int, str] = {}

    @property
    def is_down(self) -> bool:
        return self.is_route_down(0)

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reasons.get(0, "")

    def is_route_down(self, index: int) -> bool:
        with self._lock:
            return index in self._reasons

    def mark_down(self, reason: str = "", *, index: int = 0) -> bool:
        """标记路由不可用，首次标记时返回 True。"""
        with self._lock:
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
            )
        except Exception as exc:  # noqa: BLE001
            if index == last:
                if failures:
                    failures.append(f"{name}={_short(exc)}")
                    raise RuntimeError(f"{label} 主备模型均失败：{'；'.join(failures)}") from exc
                raise
            reason = _short(exc)
            failures.append(f"{name}={reason}")
            if route_state.mark_down(reason, index=index):
                logger.warning("%s %s 失败，切换至 %s：%s", label, name, routes[index + 1][1], reason)

    raise AssertionError("缺少可调用的模型路由")
