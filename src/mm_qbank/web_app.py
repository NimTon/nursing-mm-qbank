"""pywebview 版 GUI 入口：把 docs/gui-prototype.html 接上真实流水线。

    python -m mm_qbank.web_app          # 正式
    python -m mm_qbank.web_app --demo   # 假数据，只验界面联动

前端与后端的分工：
    JS 轮询 pywebview.api.poll() 取事件  →  更新进度、日志、批次列表
    JS 调 start_run / toggle_pause / stop_run  →  BatchRunner
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import webview

from mm_qbank.app_icon import prepare_app_icon
from mm_qbank.desktop_settings import SettingsError, SettingsStore
from mm_qbank.go_usage import fetch_usage
from mm_qbank.gui_launch import remember_startup_error, take_startup_error
from mm_qbank.model_catalog import discover_models
from mm_qbank.task_log import redact
from mm_qbank.desktop_general import General
from mm_qbank.desktop_probe import preview, probe
from mm_qbank.preferences import checked, snapshot_yaml
from mm_qbank.llm.policy import RequestPolicy
from mm_qbank.window_bounds import use_work_area
from mm_qbank.runner import (
    BatchRunner,
    dirs_with_direct_images,
    list_direct_images,
)

ROOT = Path(__file__).resolve().parent.parent.parent
PAGE = ROOT / "docs" / "gui-prototype.html"
ASSETS = Path(__file__).with_name("webui")

# 首帧窗口底色与页面色板保持一致，避免深色主题启动时闪白。
THEME_CANVAS = {
    'forest': '#f0f1ea', 'dark': '#131c19', 'dracula': '#21222c',
    'win11': '#f3f3f3', 'win11-dark': '#1f1f1f', 'nord': '#2e3440',
}


def system_dark() -> bool:
    """Windows 应用是否为深色主题；读取失败或非 Windows 时按浅色处理。"""
    if sys.platform != 'win32':
        return False
    try:
        import winreg
        key = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            return winreg.QueryValueEx(handle, 'AppsUseLightTheme')[0] == 0
    except (OSError, ValueError, ImportError):
        return False


def theme_canvas(theme: str) -> str:
    """把主题名换成窗口底色；system 跟随 Windows 深浅色。"""
    if theme == 'system':
        theme = 'dark' if system_dark() else 'forest'
    return THEME_CANVAS.get(theme, THEME_CANVAS['forest'])

# 无边框窗口：拖动交给页面里的 .drag-strip，只有直接点在它上面才移动窗口
webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True


def fit_to_screen(preferred: tuple[int, int] = (1200, 780)) -> tuple[int, int]:
    """按屏幕收敛默认尺寸：pywebview 用逻辑像素，screens 给的是物理像素。"""
    try:
        screen = webview.screens[0]
        width = min(preferred[0], int(screen.width * 0.70))
        height = min(preferred[1], int(screen.height * 0.70))
    except Exception:  # noqa: BLE001
        return preferred
    return max(width, 960), max(height, 640)


class Bridge:
    """仅公开面向页面的操作。模型和用量返回可序列化字典，任务事件沿用 JSON。"""

    def __init__(self, *, demo: bool = False, settings: SettingsStore | None = None) -> None:
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._demo = demo
        self._settings = settings or SettingsStore()
        self._runner = (DemoRunner if demo else BatchRunner)(emit=self._events.put)
        self._window: webview.Window | None = None
        self._folder: Path | None = Path.home() if demo else None
        self._split_folder: Path | None = None
        self._maximized = False
        self._first_poll = not demo
        self._history: dict[str, tuple[Path, Path | None]] = {}
        self._preview_path: Path | None = None
        self._calls: dict[tuple[str,str],str] = {}
        self._options = checked({})
        self._task_options = None
        if not demo:
            try:
                self._options = self._settings.load().options()
            except SettingsError as exc:
                self._events.put(dict(kind='log',level='ERROR',phase='配置',text=str(exc)))
        self._general = General(self._options, base_dir=self._settings.path.parent)

    # ── 窗口 ────────────────────────────────────────────────

    def theme_choice(self) -> str:
        """已保存的界面主题，用于窗口首帧底色和页面初始色板。"""
        return str(self._options.get('general.theme') or 'forest')

    def _bind(self, window: webview.Window) -> None:
        self._window = window
        if not self._demo:
            self._general.bind(window, lambda: self._runner.running)
        window.events.maximized += lambda: self._push_window_state(True)
        window.events.restored += lambda: self._push_window_state(False)

    def _push_window_state(self, maximized: bool) -> None:
        self._maximized = maximized
        if self._window is not None:
            action = "add" if maximized else "remove"
            self._window.evaluate_js(
                f"document.querySelector('.app-shell').classList.{action}('maximized')"
            )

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

    # ── 业务 ────────────────────────────────────────────────

    def _record_call(self, provider: str, model: str, ok: bool) -> None:
        self._calls[provider,model] = ('最近调用成功' if ok else '最近调用失败') + time.strftime(' · %H:%M:%S')

    def load_models(self) -> dict[str, Any]:
        if self._demo:
            return {"demo": True}
        try:
            data = self._settings.load().public()
            for p in data['providers']:
                for m in p['models']:
                    m['lastCall'] = self._calls.get((p['id'],m['id']), '')
            return {"ok": True, **data}
        except SettingsError as exc:
            return {"ok": False, "error": str(exc)}

    def save_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._demo:
            return {"demo": True}
        try:
            result = self._settings.save(payload).public()
            self._options = result['options']
            self._general.update(self._options)
            return {"ok": True, **result}
        except SettingsError as exc:
            return {"ok": False, "error": str(exc)}

    def go_usage(self) -> dict[str, Any]:
        if self._demo:
            return {"demo": True}
        try:
            key, source = self._settings.load().usage_source()
            return {**fetch_usage(key), "source": source}
        except SettingsError as exc:
            return {"ok": False, "status": "配置错误", "error": str(exc)}

    def discover_models(self, draft: dict[str, Any]) -> dict[str, Any]:
        if self._demo:
            return {"demo": True}
        try:
            base, key = self._settings.load().target(draft)
            return discover_models(base, key, draft.get('protocol','openai'))
        except SettingsError as exc:
            return {"ok": False, "error": str(exc)}

    def test_model(self, provider: dict, model: dict | None, kind: str) -> dict:
        if self._demo:
            return {'ok':False,'error':'离线演示不发送请求。'}
        try:
            base,key = self._settings.load().target(provider)
            return probe(base,key,model,kind,protocol=provider.get('protocol','openai'))
        except SettingsError as exc:
            return {'ok':False,'error':str(exc)}

    def open_config(self) -> dict:
        if self._demo:
            return {'ok':False,'error':'离线模式下无法查看实际配置。'}
        import subprocess
        path = self._settings.path.with_name('effective.yaml')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(snapshot_yaml(self._settings.load().options()),encoding='utf-8')
            subprocess.Popen(['notepad.exe',str(path)])
        except (OSError, SettingsError):
            return {'ok':False,'error':'无法打开生效配置，请检查本地目录和默认配置。'}
        return {'ok':True}

    def choose_output_folder(self) -> dict:
        if not self._window:
            return {'ok':False,'error':'窗口未就绪。'}
        choice = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=self._options['storage.folder'] or str(Path.home()))
        if not choice:
            return {'ok':False,'cancelled':True}
        return {'ok':True,'path':choice if isinstance(choice,str) else choice[0]}

    def preview_image(self, options: dict, choose: bool = True) -> dict:
        if not self._window:
            return {'ok':False,'error':'窗口未就绪。'}
        if choose or not self._preview_path:
            choice = self._window.create_file_dialog(webview.FileDialog.OPEN,allow_multiple=False,
                file_types=('图片 (*.jpg;*.jpeg;*.png;*.bmp;*.webp)',))
            if not choice:
                return {'ok':False,'cancelled':True}
            self._preview_path = Path(choice if isinstance(choice,str) else choice[0])
        try:
            draft = checked({k:v for k,v in options.items() if k.startswith('preprocess.') or k=='lecture_scan.vlm.use_preprocess'})
            return preview(self._preview_path,draft)
        except SettingsError as exc:
            return {'ok':False,'error':str(exc)}

    def general_state(self) -> dict:
        remembered = None if self._demo else self._general.folder()
        selection = None
        if remembered and self._folder is None:
            try:
                selection = self._select(remembered)
            except OSError:
                pass
        return {'options':self._options, 'selection':selection}

    def choose_split_folder(self) -> dict[str, Any]:
        """仅预览，用户确认分章后才切换主窗口任务。"""
        if self._window is None:
            return {'ok': False, 'error': '窗口未就绪。'}
        try:
            picked = self._window.create_file_dialog(
                webview.FileDialog.FOLDER, directory=str(self._split_folder or self._folder or Path.home()))
            if not picked:
                return {'ok': False, 'cancelled': True}
            folder = Path(picked if isinstance(picked, str) else picked[0]).absolute()
            if not folder.is_dir():
                return {'ok': False, 'error': '所选目录不存在，请重新选择。'}
            count = self._general.image_count(folder)
        except Exception:
            return {'ok': False, 'error': '无法打开或读取图片目录，请检查目录权限。'}
        self._general.invalidate_split()
        self._split_folder = folder
        return {'ok': True, 'path': str(folder), 'images': count}

    def preview_split(self, text: str) -> dict[str, Any]:
        folder = self._split_folder
        if not folder or not folder.is_dir():
            return {'ok': False, 'error': '请先选择微信图片文件夹。'}
        return self._general.preview(text,folder)

    def apply_split(self, token: str, confirm_move: bool = False) -> dict:
        if self._demo or self._runner.running:
            return {'ok':False,'error':'请在正式窗口任务空闲时执行分章。'}
        result = self._general.apply(token, confirm_move is True)
        if result.get('ok'):
            result['selection'] = self._select(Path(result['path']))
        return result

    def _select(self, folder: Path) -> dict:
        folder = folder.resolve()
        batches = [{'name':str(d.relative_to(folder)) if d!=folder else folder.name,
                    'images':len(list_direct_images(d))} for d in dirs_with_direct_images(folder)]
        self._folder = folder
        if not self._demo:
            self._general.remember(folder)
        return dict(ok=True,path=str(folder),name=folder.name,images=sum(row['images'] for row in batches),batches=batches)

    def choose_folder(self) -> str:
        if self._window is None:
            return json.dumps({"ok": False, "error": "窗口未就绪"}, ensure_ascii=False)
        picked = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(self._folder or Path.home()))
        if not picked:
            return json.dumps({"ok": False, "cancelled": True}, ensure_ascii=False)
        folder = Path(picked if isinstance(picked, str) else picked[0]).resolve()
        try:
            return json.dumps(self._select(folder),ensure_ascii=False)
        except OSError:
            return json.dumps({"ok": False, "error": "无法读取目录，请检查文件夹权限。"})

    def start_run(self, by_folder: bool = False) -> str:
        if self._folder is None:
            return json.dumps({"ok": False, "error": "请先选择图片文件夹"}, ensure_ascii=False)
        try:
            if self._demo:
                result = self._runner.start(self._folder, by_folder=bool(by_folder))
            else:
                config = self._settings.load()
                options = config.options()
                policy = RequestPolicy(options)
                policy.on_call = self._record_call
                result = self._runner.start(self._folder, by_folder=bool(by_folder), options=options,
                                            resume=None if options['general.resume'] and options['storage.resume'] else False,
                                            routes=config.routes(options, policy=policy),
                                            lecture_routes=config.routes(options,lecture=True,policy=policy))
                if result.get('ok'):
                    self._task_options = options
        except SettingsError as exc:
            result = {"ok": False, "error": str(exc)}
        except OSError:
            result = {"ok": False, "error": "读取图片目录失败，请检查路径和访问权限。"}
        return json.dumps(result, ensure_ascii=False)

    def toggle_pause(self) -> str:
        return json.dumps(self._runner.toggle_pause(), ensure_ascii=False)

    def stop_run(self) -> str:
        return json.dumps(self._runner.stop(), ensure_ascii=False)

    def _open_artifact(self, run_id: str, *, log: bool) -> dict[str, Any]:
        if not run_id and self._history:
            run_id = next(reversed(self._history))
        entry = self._history.get(run_id)
        target = entry[int(log)] if entry else None
        if not target or not (target.is_file() if log else target.is_dir()):
            return {"ok": False, "error": "未找到本次任务的日志文件。" if log else "未找到本次输出目录。"}
        try:
            os.startfile(str(target))
            return {"ok": True}
        except OSError:
            return {"ok": False, "error": "无法打开，请检查访问权限或默认应用。"}

    def open_output(self, run_id: str = '') -> dict[str, Any]:
        return self._open_artifact(run_id, log=False)

    def open_log(self, run_id: str = '') -> dict[str, Any]:
        return self._open_artifact(run_id, log=True)

    def export_log(self, text: str) -> dict[str, Any]:
        if not self._window or not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "当前没有可导出的日志。"}
        try:
            selected = self._window.create_file_dialog(
                webview.FileDialog.SAVE, save_filename=time.strftime('护理题库日志_%Y%m%d_%H%M%S.txt'),
                file_types=('文本文件 (*.txt)',),
            )
            if not selected:
                return {"ok": False, "cancelled": True}
            target = Path(selected if isinstance(selected, str) else selected[0])
            if target.suffix.lower() != '.txt':
                return {"ok": False, "error": "请使用 .txt 扩展名。"}
            target.write_text(redact(text), encoding='utf-8-sig')
            return {"ok": True}
        except OSError:
            return {"ok": False, "error": "导出失败，请检查文件是否被占用或目录是否可写。"}

    def poll(self) -> str:
        """把排队的事件一次性交给前端。"""
        batch: list[dict[str, Any]] = []
        if not self._demo:
            self._runner.heartbeat()
        if self._first_poll:
            self._first_poll = False
            previous = take_startup_error()
            if previous:
                batch.append({"kind": "log", "level": "ERROR", "text": previous})
        while len(batch) < 200:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            summary = event.get('summary')
            if not self._demo:
                self._general.mirror(event)
            if not self._demo and event['kind']=='finished' and not event.get('cancelled'):
                self._general.finished(Path(event['out_dir']) if event.get('out_dir') else None,self._task_options)
            if summary and summary.get('out_dir'):
                self._history[summary['run_id']] = (Path(summary['out_dir']),
                    Path(summary['log_file']) if summary.get('log_file') else None)
            if event['kind'] == 'progress' and batch and batch[-1]['kind'] == 'progress':
                batch[-1] = event
            else:
                batch.append(event)
        batch.append(
            {
                "kind": "state",
                "running": self._runner.running,
                "paused": self._runner.paused,
            }
        )
        return json.dumps(batch, ensure_ascii=False)


class DemoRunner:
    """--demo：不跑流水线，只发假事件，用来验证前端联动。"""

    def __init__(self, emit) -> None:
        self._emit = emit
        self.out_dir = None
        self.running = False
        self._cancel = threading.Event()
        self._paused = threading.Event()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def start(self, input_dir: Path, *, by_folder: bool = False) -> dict[str, Any]:
        if self.running:
            return {"ok": False, "error": "任务已经在跑"}
        self._cancel.clear()
        self._paused.clear()
        self.running = True
        threading.Thread(target=self._run, daemon=True).start()
        return {"ok": True}

    def toggle_pause(self) -> dict[str, Any]:
        if self._paused.is_set():
            self._paused.clear()
        else:
            self._paused.set()
        return {"ok": True, "paused": self._paused.is_set()}

    def stop(self) -> dict[str, Any]:
        self._cancel.set()
        self._paused.clear()
        return {"ok": True}

    def _run(self) -> None:
        batches = ["第一章 呼吸系统", "第二章 循环系统", "第三章 消化系统"]
        self._emit({"kind": "started", "out_dir": str(Path.home()), "batches": len(batches), "resume": False})
        for index, name in enumerate(batches):
            self._emit({"kind": "batch", "index": index, "count": len(batches), "name": name, "out": ""})
            for step in range(1, 11):
                while self._paused.is_set() and not self._cancel.is_set():
                    time.sleep(0.1)
                if self._cancel.is_set():
                    self._emit({"kind": "finished", "cancelled": True, "out_dir": "", "n_questions": 0})
                    self.running = False
                    return
                time.sleep(0.18)
                percent = round((index + step / 10) / len(batches) * 100)
                self._emit({"kind": "progress", "percent": percent, "label": f"生成讲义 {step}/10", "batch": index + 1, "batches": len(batches)})
                if step in (3, 7):
                    self._emit({"kind": "log", "level": "INFO", "text": f"{name}：完成 {step * 3} 张图片"})
        self._emit({"kind": "finished", "cancelled": False, "out_dir": str(Path.home()), "docx": "", "n_questions": 42})
        self.running = False


def apply_windowed_chrome(window: webview.Window, *, demo: bool = False) -> None:
    """注入窗口化样式与前端接线脚本。"""
    try:
        window.load_css((ASSETS / "windowed.css").read_text(encoding="utf-8"))
        window.evaluate_js((ASSETS / "app.js").read_text(encoding="utf-8"))
        if not demo:
            window.evaluate_js((ASSETS / "settings.js").read_text(encoding="utf-8"))
            window.evaluate_js((ASSETS / "general.js").read_text(encoding="utf-8"))
        window.evaluate_js("document.documentElement.classList.remove('connecting')")
    except Exception as exc:
        message = remember_startup_error(exc)
        window.evaluate_js(f"document.body.textContent = {json.dumps(message)};document.body.style.cssText='padding:24px;background:white;color:#912f22'")


def main() -> int:
    parser = argparse.ArgumentParser(description="护理题库图形界面（WebView）")
    parser.add_argument("--demo", action="store_true", help="用假数据验证界面联动，不调用模型")
    parser.add_argument("--debug", action="store_true", help="打开 DevTools")
    parser.add_argument("--page", default=str(PAGE), help="界面 HTML")
    args = parser.parse_args()

    page = Path(args.page).expanduser().resolve()
    if not page.is_file():
        if sys.stderr is None:
            raise FileNotFoundError(page)
        print(f"找不到界面文件：{page}", file=sys.stderr)
        return 1

    if not args.demo and page != PAGE.resolve():
        parser.error("自定义页面只能在 --demo 模式下使用。")
    logging.getLogger("mm_qbank").setLevel(logging.INFO)
    bridge = Bridge(demo=args.demo)

    icon = prepare_app_icon()
    width, height = fit_to_screen()
    theme = bridge.theme_choice()
    # pywebview 会把 file 地址里的 ? 转义成路径的一部分，主题只能走 hash。
    url = page.as_uri() + ("#demo" if args.demo else f"#desktop&theme={quote(theme)}")
    window = webview.create_window(
        title="护理题库 · 图片转讲义",
        url=url,
        width=width,
        height=height,
        min_size=(960, 620),
        resizable=True,
        frameless=True,
        easy_drag=False,
        draggable=True,
        text_select=False,
        zoomable=False,
        confirm_close=False,
        js_api=bridge,
        background_color=theme_canvas(theme),
    )
    if window is not None:
        bridge._bind(window)
        window.events.shown += lambda: use_work_area(window)
        window.events.loaded += lambda: apply_windowed_chrome(window, demo=args.demo)
    previous_hook = threading.excepthook

    def thread_error(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit:
            bridge._events.put({"kind": "log", "level": "ERROR",
                                "text": f"后台线程异常（{args.exc_type.__name__}），请检查当前任务是否仍在运行。"})

    threading.excepthook = thread_error
    try:
        webview.start(debug=args.debug, private_mode=True, icon=icon)
    finally:
        threading.excepthook = previous_hook
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
