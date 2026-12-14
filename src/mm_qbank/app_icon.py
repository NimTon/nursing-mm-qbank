"""Windows 窗口与打包程序共用的应用标识。"""

from __future__ import annotations

import sys
from pathlib import Path


def prepare_app_icon() -> str | None:
    """在创建首个窗口前设置任务栏分组，并定位本地 ICO。"""
    if sys.platform != "win32":
        return None

    import ctypes

    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("NursingMM.QBank.Desktop")
    # PyInstaller 将只读资源放在包内，开发环境直接读取项目资源目录。
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    icon = root / "assets" / "app.ico"
    return str(icon) if icon.is_file() else None
