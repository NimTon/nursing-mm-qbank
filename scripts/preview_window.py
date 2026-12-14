"""最小验证程序：把原型放进一个原生 Windows 窗口里跑，不启动浏览器。

用法：
    python scripts/preview_window.py            # 正常打开
    python scripts/preview_window.py --debug    # 打开 DevTools（仅调试用）

窗口是 pywebview 创建的原生窗口，WebView2 只负责在窗口里绘制界面：
没有地址栏、没有标签页，任务栏显示的就是这个脚本的程序名。

窗口是无边框（frameless）的，标题栏和右上角控件由页面自己画，
点击后经 JS API 回调 Python 执行最小化 / 最大化还原 / 关闭，
拖动则走 pywebview 的拖拽区域（标题栏底层的 .drag-strip）。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
import threading
import time
from pathlib import Path

import webview

ROOT = Path(__file__).resolve().parent.parent
PROTOTYPE = ROOT / "docs" / "gui-prototype.html"

# 独立运行预览脚本时也能加载当前工作区的应用图标。
sys.path.insert(0, str(ROOT / "src"))
from mm_qbank.app_icon import prepare_app_icon  # noqa: E402
from mm_qbank.window_bounds import use_work_area  # noqa: E402

# 无边框后窗口没有系统标题栏，拖动交给 pywebview 的拖拽区域：
# 只有直接点在这条“拖拽条”上才移动窗口，点按钮不会误拖。
webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True

_user32 = ctypes.windll.user32


def fit_to_screen(preferred: tuple[int, int] = (1200, 780)) -> tuple[int, int]:
    """按屏幕尺寸收敛默认窗口，避免在小屏或高 DPI 下被任务栏挤掉。

    pywebview 的窗口尺寸按逻辑像素（DIP）计算，screens 给的却是物理像素，
    因此留出足够余量，100% 与 125% 缩放下都不会顶到屏幕边缘。
    """
    try:
        screen = webview.screens[0]
        width = min(preferred[0], int(screen.width * 0.70))
        height = min(preferred[1], int(screen.height * 0.70))
    except Exception:  # noqa: BLE001 - 取不到屏幕信息时退回默认尺寸
        return preferred
    return max(width, 960), max(height, 640)


def own_window_handle() -> int:
    """取本进程的主窗口句柄（不碰 window.native，避免 pywebview 的代理告警）。"""
    handles: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def callback(hwnd, _lparam):  # noqa: ANN001
        pid = ctypes.c_ulong()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid() and _user32.IsWindowVisible(hwnd):
            handles.append(int(hwnd))
        return True

    _user32.EnumWindows(callback, 0)
    return handles[0] if handles else 0


_WINDOWED_CSS = """
/* 在真实窗口里运行时，由页面充当标题栏：去掉模拟桌面、圆角和投影，
   让界面铺满客户区；右上角控件换成真正的窗口按钮。 */
body {
  background: var(--canvas) !important;
  background-image: none !important;
  padding: 0 !important;
}
.app-shell {
  width: 100% !important;
  height: 100svh !important;
  max-height: none !important;
  margin: 0 !important;
  border-radius: 0 !important;
  box-shadow: none !important;
  outline: 0 !important;
}
.app-shell .topbar {
  border-radius: 0 !important;
  position: relative;
  padding-right: 0 !important;
  user-select: none;
}
.titlebar-actions { position: relative; z-index: 2; }

/* 拖拽条：铺满标题栏底层，只有它接住鼠标时窗口才移动 */
.drag-strip {
  position: absolute; inset: 0; z-index: 0;
  cursor: default;
}
"""

_WINDOWED_JS = """
(() => {
  const bar = document.querySelector('.topbar');
  if (bar && !bar.querySelector('.drag-strip')) {
    const strip = document.createElement('div');
    strip.className = 'drag-strip pywebview-drag-region';
    bar.prepend(strip);
  }

  // 原型里的按钮只有假动作，换成干净的克隆件后重新接到真实窗口操作。
  // pywebview 的 api 对象可能晚于本脚本注入，所以每次点击时再取一次。
  const actions = { min: 'minimize_window', max: 'toggle_maximize', close: 'close_window' };
  document.querySelectorAll('.window-btn').forEach((old) => {
    const btn = old.cloneNode(true);
    old.replaceWith(btn);
    const name = actions[btn.dataset.win];
    if (!name) return;
    btn.addEventListener('click', (event) => {
      event.preventDefault();
      event.stopPropagation();
      const api = window.pywebview && window.pywebview.api;
      if (api && typeof api[name] === 'function') api[name]();
    });
  });
})();
"""


class WindowControls:
    """页面右上角控件调用的窗口操作。

    注意：这里只能放**方法**和私有属性。js_api 会把公开属性一并序列化，
    若挂一个 window 这样的公开属性，pywebview 会去遍历整个原生窗口对象，
    控制台会刷出成片的 COM 报错。
    """

    def __init__(self) -> None:
        self._window: webview.Window | None = None
        self._maximized = False

    def minimize_window(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def toggle_maximize(self) -> None:
        if self._window is None:
            return
        if self._maximized:
            self._window.restore()
        else:
            self._window.maximize()

    def close_window(self) -> None:
        if self._window is not None:
            self._window.destroy()

    def _sync(self, maximized: bool) -> None:
        self._maximized = maximized
        if self._window is None:
            return
        state = "add" if maximized else "remove"
        self._window.evaluate_js(
            f"document.querySelector('.app-shell').classList.{state}('maximized')"
        )

    def bind(self, window: webview.Window) -> None:
        self._window = window
        window.events.maximized += lambda: self._sync(True)
        window.events.restored += lambda: self._sync(False)


def apply_windowed_chrome(window: webview.Window) -> None:
    """页面加载完成后注入窗口化样式与窗口控件接线。"""
    window.load_css(_WINDOWED_CSS)
    window.evaluate_js(_WINDOWED_JS)


def _selftest(window: webview.Window) -> None:
    """点一遍三个窗口控件，确认 JS → Python → 窗口操作这条链路是通的。"""

    def run() -> None:
        def state() -> str:
            handle = own_window_handle()
            if not handle:
                return "no-window"
            iconic = bool(_user32.IsIconic(handle))
            zoomed = bool(_user32.IsZoomed(handle))
            return f"iconic={iconic} zoomed={zoomed}"

        time.sleep(1.2)
        report = [f"初始 {state()}"]
        window.evaluate_js("document.querySelector('[data-win=max]').click()")
        time.sleep(1.2)
        report.append(f"最大化 {state()}")
        window.evaluate_js("document.querySelector('[data-win=max]').click()")
        time.sleep(1.2)
        report.append(f"还原 {state()}")
        window.evaluate_js("document.querySelector('[data-win=min]').click()")
        time.sleep(1.2)
        report.append(f"最小化 {state()}")
        window.restore()
        time.sleep(1.0)
        report.append(f"再次还原 {state()}")
        print("SELFTEST " + " | ".join(report), flush=True)
        window.evaluate_js("document.querySelector('[data-win=close]').click()")
        time.sleep(1.5)

    threading.Thread(target=run, daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="在原生窗口里预览 GUI 原型")
    parser.add_argument("--debug", action="store_true", help="启用 DevTools 与右键菜单")
    parser.add_argument("--page", default=str(PROTOTYPE), help="要打开的 HTML 文件")
    parser.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    page = Path(args.page).expanduser().resolve()
    if not page.is_file():
        print(f"找不到页面：{page}", file=sys.stderr)
        return 1

    controls = WindowControls()
    icon = prepare_app_icon()
    width, height = fit_to_screen()
    window = webview.create_window(
        title="护理题库 · 图片转讲义",
        url=page.as_uri(),
        width=width,
        height=height,
        min_size=(940, 600),
        resizable=True,
        frameless=True,
        easy_drag=False,
        draggable=True,
        text_select=False,
        zoomable=False,
        confirm_close=False,
        js_api=controls,
        background_color="#f0f1ea",
    )
    if window is not None:
        controls.bind(window)
        window.events.shown += lambda: use_work_area(window)
        window.events.loaded += apply_windowed_chrome
        if args.selftest:
            window.events.loaded += lambda: _selftest(window)
    webview.start(debug=args.debug, private_mode=False, icon=icon)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
