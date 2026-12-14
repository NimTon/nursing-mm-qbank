"""无控制台启动入口。依赖导入失败时仍可记录启动错误。"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path


def _pending() -> Path:
    return Path(os.getenv('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / 'NursingMMQBank' / 'startup-error.txt'


def remember_startup_error(exc: BaseException) -> str:
    # 不记录异常原文、请求正文或环境变量，以免泄漏凭据。
    reason = type(exc).__name__
    if isinstance(exc, ModuleNotFoundError) and exc.name:
        reason = f'缺少组件 {exc.name}'
    elif isinstance(exc, FileNotFoundError):
        reason = '缺少界面资源'
    message = f'{datetime.now():%Y-%m-%d %H:%M:%S} 启动失败（{reason}），请检查安装环境和界面资源。'
    path = _pending()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(message, encoding='utf-8')
    except OSError:
        pass
    return message


def take_startup_error() -> str:
    path = _pending()
    try:
        message = path.read_text(encoding='utf-8')
        path.unlink()
        return message
    except (OSError, UnicodeError):
        return ''


def main() -> int:
    try:
        from mm_qbank.web_app import main as run

        return run()
    except Exception as exc:
        message = remember_startup_error(exc)
        if sys.stderr is not None:
            print(message, file=sys.stderr)
        elif sys.platform == 'win32':
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, '护理题库', 0x10)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
