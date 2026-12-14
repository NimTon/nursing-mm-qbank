"""单次任务共享的模型请求策略与 60 秒滚动限额。"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from dataclasses import dataclass
from typing import Any, TypeVar

from mm_qbank.llm.retry import is_failover_error

T = TypeVar('T')


class TokenBudgetError(ValueError):
    """单次请求超过限制，等待或换模型不能解决。"""


@dataclass
class _Charge:
    start: float
    tokens: int


def _estimate(messages: list[dict[str, Any]]) -> int:
    # 不将图片的 Base64 长度按文本计费。视觉输入按约 1K token/页预留。
    tokens = 3
    for message in messages:
        tokens += 4
        content = message.get('content', '')
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get('type') == 'image_url':
                    tokens += 1024
                elif isinstance(part, dict):
                    tokens += (len(str(part.get('text', '')).encode('utf-8')) + 2) // 3
        else:
            tokens += (len(str(content).encode('utf-8')) + 2) // 3
    return tokens


def _usage(response: Any) -> int | None:
    usage = response.get('usage') if isinstance(response, dict) else getattr(response, 'usage', None)
    total = usage.get('total_tokens') if isinstance(usage, dict) else getattr(usage, 'total_tokens', None)
    return total if type(total) is int and total > 0 else None


class RequestPolicy:
    def __init__(self, options: Mapping[str, Any]) -> None:
        self.cancel_event = threading.Event()
        self.on_call: Callable[[str, str, bool], None] | None = None
        retry = options.get('request.retry', True)
        self.primary_attempts = max(1, int(options.get('request.primary_attempts', 2))) if retry else 1
        self.backup_attempts = max(1, int(options.get('request.backup_attempts', 2))) if retry else 1
        self.initial = max(0.0, float(options.get('request.initial', 1)))
        self.maximum = max(0.0, float(options.get('request.maximum', 8)))
        self.exponential = options.get('request.exponential', True)
        self.multiplier = (max(1.0, float(options.get('request.multiplier', 2)))
                           if options.get('request.extend_timeout', True) else 1.0)
        self.quota = options.get('request.quota', True)
        self.auth = options.get('request.auth', True)
        self.not_found = options.get('request.not_found', True)
        self.cooldown = (max(0.0, float(options.get('request.cooldown', 10))) * 60
                         if options.get('request.disable_failed', True) else 0.0)
        self.concurrency = max(1, int(options.get('request.concurrency', 8)))
        self.rpm = max(0, int(options.get('request.rpm', 0)))
        self.tpm = max(0, int(options.get('request.tpm', 0)))
        self._lock = threading.Condition()
        self._active = 0
        self._history: deque[_Charge] = deque()
        self._total = 0

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise CancelledError('任务已取消')

    def immediate_switch(self, exc: BaseException) -> bool | None:
        """True 直接切换，False 直接报错，None 按网络错误的重试策略处理。"""
        if isinstance(exc, (CancelledError, TokenBudgetError)):
            return False
        code = getattr(exc, 'status_code', None)
        msg = str(exc).lower()
        if code is None and (match := re.search(r'\b(?:http|status(?: code)?|error code)[:= ]+(\d{3})\b', msg)):
            code = int(match[1])
        if code in (401, 403) or any(s in msg for s in ('invalid_api_key', 'invalid api key', 'unauthorized')):
            return self.auth
        if code == 404 or any(s in msg for s in ('model_not_found', 'model not found', '模型不存在', 'no available channel')):
            return self.not_found
        if code in (402, 429) or is_failover_error(exc):
            return self.quota
        return None

    def _acquire(self, estimate: int) -> _Charge:
        if self.tpm and estimate > self.tpm:
            raise TokenBudgetError(f'单次输入预估 {estimate} Token，超过每分钟上限 {self.tpm}，请调高限制或缩小输入。')
        with self._lock:
            while True:
                self.check_cancelled()
                now = time.monotonic()
                while self._history and self._history[0].start <= now - 60:
                    self._total -= self._history.popleft().tokens
                if (self._active < self.concurrency
                        and (not self.rpm or len(self._history) < self.rpm)
                        and (not self.tpm or self._total + estimate <= self.tpm)):
                    self._active += 1
                    charge = _Charge(now, estimate)
                    if self.rpm or self.tpm:
                        self._history.append(charge)
                        self._total += estimate
                    return charge
                # 释放锁，允许已完成请求校准实际用量；定期检查外部取消信号。
                self._lock.wait(0.2)

    def request(self, fn: Callable[..., T], kwargs: dict[str, Any]) -> T:
        """每个实际 HTTP 尝试独立计数，退避等待不占并发名额。"""
        charge = self._acquire(_estimate(kwargs.get('messages', [])) if self.tpm else 0)
        actual = None
        try:
            response = fn(**kwargs)
            if self.tpm:
                actual = _usage(response)
            return response
        finally:
            with self._lock:
                self._active -= 1
                # 长请求的预留可能已经离开滚动窗口，不重复计入新窗口。
                if actual is not None and charge.start > time.monotonic() - 60:
                    self._total += actual - charge.tokens
                    charge.tokens = actual
                self._lock.notify_all()
