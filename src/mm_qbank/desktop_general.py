"""桌面偏好及微信分章。选择/预览只读，文件操作绑定单次确认的清单。"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Callable

from mm_qbank.wechat_split import DEFAULT_MARKER_RE, chapter_folder, name_key, parse_chat_events

_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}
_OUTPUT = re.compile(r'微信分章_\d{8}_\d{6}_[0-9a-f]{6}$')
_log = logging.getLogger('mm_qbank.general')


def _link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _check(path: Path) -> None:
    # Windows junctions, mount points and symlinks are all excluded, including in parent components.
    if not path.is_absolute() or '..' in path.parts or any(_link(p) for p in (*reversed(path.parents), path)):
        raise ValueError('请选择实际图片目录，不能使用符号链接或目录联接。')


def _fingerprint(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _pictures(root: Path, recursive: bool) -> list[Path]:
    _check(root)
    todo, files = [root], []
    while todo:
        directory = todo.pop()
        for p in directory.iterdir():
            if _link(p):
                continue
            if p.is_dir():
                if recursive and not _OUTPUT.fullmatch(p.name) and not p.name.startswith('_输出_'):
                    todo.append(p)
            elif p.suffix.lower() in _EXT and p.is_file():
                files.append(p)
    return sorted(files)


def _chapter(label: str, rule: str) -> str:
    folder = chapter_folder(label, rule)
    if (not folder.isprintable() or len(folder) > 100 or folder in {'.', '..'} or
            PureWindowsPath(folder).is_reserved() or Path(folder).name != folder):
        raise ValueError('章节名称无法用于 Windows 文件夹，请修改章节消息。')
    return folder


@dataclass(frozen=True)
class _Transfer:
    source: Path
    chapter: str
    filename: str
    stamp: tuple[int, int, int, int]


@dataclass(frozen=True)
class _Plan:
    token: str
    root: Path
    output: Path
    mode: str
    transfers: tuple[_Transfer, ...]


def _plan(root: Path, chat: str, options: dict) -> tuple[dict, _Plan | None]:
    files = _pictures(root, options.get('split.recursive', False))
    regex = re.compile(options.get('split.pattern') or DEFAULT_MARKER_RE)
    events = parse_chat_events(chat, regex)
    labels, groups, pending = 0, [], []
    for item in events:
        if item['kind'] == 'image':
            pending.append(item['name'])
        elif item['kind'] == 'marker':
            labels += 1
            if pending:
                groups.append((item['text'], pending))
                pending = []
    if pending:
        groups.append(('', pending))
    index = defaultdict(list)
    for path in files:
        index[name_key(path.name).casefold()].append(path)
    names = [name for _, images in groups for name in images]
    by_time = bool(options.get('split.by_time', True) and names and len(names) == len(files)
                   and not any(name_key(name).casefold() in index for name in names))
    if by_time:
        files.sort(key=lambda p: (p.stat().st_mtime_ns, p.stat().st_ctime_ns, p))
    ordered = iter(files)
    token = uuid.uuid4().hex
    output = root / f'微信分章_{datetime.now():%Y%m%d_%H%M%S}_{token[:6]}'
    mode = 'move' if options.get('split.mode') == 'move' else 'copy'
    used: set[Path] = set()
    taken: set[str] = set()
    transfers, preview = [], []
    missing = kept = 0
    for chapter, images in groups:
        keep = not chapter and options.get('split.unsorted') == 'keep'
        folder = _chapter(chapter, options.get('split.rule', 'text'))
        display = []
        for name in images:
            hits = [next(ordered)] if by_time else index.get(name_key(name).casefold(), [])
            if len(hits) != 1 or hits[0] in used:
                reason = '未找到' if not hits else '重名或重复，已跳过'
                display.append(f'{reason} · {name or "无文件名"}')
                missing += 1
                continue
            path = hits[0]
            used.add(path)
            relative = str(path.relative_to(root))
            if keep:
                kept += 1
                display.append(relative)
                continue
            dest = path.name
            k = 2
            while (folder + '/' + dest).casefold() in taken:
                dest = f'{path.stem}_{k}{path.suffix}'
                k += 1
            taken.add((folder + '/' + dest).casefold())
            transfers.append(_Transfer(path, folder, dest, _fingerprint(path)))
            display.append(relative + (f' → {dest}' if dest != path.name else ''))
        preview.append(dict(folder='未归类（保留原位）' if keep else folder, chapter=chapter, images=display))
    plan = _Plan(token, root, output, mode, tuple(transfers)) if transfers else None
    return dict(ok=True, groups=preview, images=len(names), chapters=labels, matched=len(used),
                missing=missing, unused=len(files)-len(used), byTime=by_time, kept=kept,
                count=len(transfers), mode=mode, token=token if plan else '', target=str(output)), plan


def _execute(plan: _Plan) -> dict:
    """预检所有源，再复制；移动仅在全部副本完成后移除经复核的源文件。"""
    def check(item: _Transfer) -> None:
        _check(item.source)
        if not item.source.is_relative_to(plan.root) or _fingerprint(item.source) != item.stamp:
            raise ValueError('预览后原图已变化，请重新预览。')

    _check(plan.root)
    for item in plan.transfers:
        check(item)
    out = plan.output
    out.mkdir(exist_ok=False)
    removed = 0
    try:
        copies = []
        for item in plan.transfers:
            check(item)
            _check(out)
            chapter = out / item.chapter
            chapter.mkdir(exist_ok=True)
            _check(chapter)
            destination = chapter / item.filename
            with item.source.open('rb') as src, destination.open('xb') as dst:
                shutil.copyfileobj(src, dst)
            _check(destination)
            check(item)
            if destination.stat().st_size != item.stamp[2]:
                raise OSError('图片未完整写入')
            shutil.copystat(item.source, destination, follow_symlinks=False)
            copies.append((item, destination, _fingerprint(destination)))
        if plan.mode == 'move':
            for item, destination, stamp in copies:
                check(item)
                _check(destination)
                if stamp != _fingerprint(destination):
                    raise ValueError('副本已变化')
                item.source.unlink()
                removed += 1
    except (OSError, ValueError):
        detail = f'已移除 {removed} 张原图，对应副本已保存。' if removed else '未删除任何原图。'
        return dict(ok=False, error=f'分章未完成。{detail}请核对输出目录 {out} 后重新预览。')
    return dict(ok=True, path=str(out), images=len(plan.transfers), mode=plan.mode)


def _fit(rect: tuple[int, int, int, int], areas: list[tuple[int, int, int, int]],
         minimum: tuple[int, int]) -> tuple[int, int, int, int]:
    """使用保存位置所在屏幕；屏幕已断开时将窗口收回到主屏。"""
    x, y, w, h = rect
    def overlap(area):
        ax, ay, aw, ah = area
        return max(0, min(x+w, ax+aw)-max(x, ax)) * max(0, min(y+h, ay+ah)-max(y, ay))
    ax, ay, aw, ah = max(areas, key=overlap)
    w, h = min(aw, max(w, minimum[0])), min(ah, max(h, minimum[1]))
    return max(ax, min(x, ax+aw-w)), max(ay, min(y, ay+ah-h)), w, h


class General:
    def __init__(self, options: dict, *, base_dir: Path | None = None) -> None:
        self.options = dict(options)
        self._path = (base_dir or Path(os.getenv('LOCALAPPDATA', Path.home())) / 'NursingMMQBank') / 'window.json'
        self._lock = threading.RLock()
        self._split_lock = threading.Lock()
        self._plan: _Plan | None = None
        self._window = self._tray = self._console = None
        self._was_maximized = False
        self._running: Callable[[], bool] = lambda: False
        self._state = {}
        try:
            state = json.loads(self._path.read_text(encoding='utf-8'))
            if isinstance(state, dict):
                self._state = {k: state[k] for k in ('folder', 'size', 'position') if k in state}
        except (OSError, ValueError):
            pass

    def _save(self):
        with self._lock:
            for field in ('folder','size','position'):
                if not self.options.get('general.' + field, True):
                    self._state.pop(field, None)
            tmp = None
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False) as f:
                    tmp = Path(f.name)
                    f.write(json.dumps(self._state, ensure_ascii=False).encode())
                tmp.replace(self._path)
            except OSError:
                _log.warning('无法保存窗口状态，请检查本地目录权限。')
                if tmp:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass

    def folder(self) -> Path | None:
        raw = self._state.get('folder')
        if self.options.get('general.folder', True) and isinstance(raw, str) and raw:
            path = Path(raw)
            try:
                if path.is_absolute() and path.is_dir():
                    return path
            except OSError:
                pass
        return None

    def remember(self, folder: Path) -> None:
        with self._lock:
            self._state['folder'] = str(folder)
            self._save()

    def image_count(self, folder: Path) -> int:
        return len(_pictures(folder.absolute(), self.options.get('split.recursive', False)))

    def invalidate_split(self):
        with self._split_lock:
            self._plan = None

    def preview(self, text: str, folder: Path) -> dict:
        with self._split_lock:
            self._plan = None
            try:
                result, self._plan = _plan(folder.absolute(), text, self.options)
                return result
            except re.error:
                return dict(ok=False, error='分章规则无效，请检查设置中的正则表达式。')
            except (OSError, ValueError, OverflowError):
                return dict(ok=False, error='无法核对分章目录或章节名，请选择实际目录并检查章节文字。')

    def apply(self, token: str, confirm_move: bool = False) -> dict:
        with self._split_lock:
            plan = self._plan
            if not plan or plan.token != token:
                return dict(ok=False, error='分章预览已失效，请重新预览。')
            if self._running():
                return dict(ok=False, error='请在当前任务结束后分章。')
            if plan.mode == 'move' and confirm_move is not True:
                return dict(ok=False, error='移动会移除原图，请先确认移动。')
            self._plan = None
            try:
                return _execute(plan)
            except (OSError, ValueError):
                return dict(ok=False, error='目录或原图已变化，或目录无法写入，请重新预览。')

    def update(self, options: dict) -> None:
        self.invalidate_split()
        self.options = dict(options)
        self._save()
        if self._window and self._window.native is not None and sys.platform == 'win32':
            from System import Action
            form = self._window.native
            if not form.IsDisposed:
                form.Invoke(Action(self._apply_native)) if form.InvokeRequired else self._apply_native()

    def bind(self, window, running: Callable[[], bool]) -> None:
        self._window, self._running = window, running
        if sys.platform == 'win32':
            window.events.shown += self._shown

    def _shown(self):
        from System import Action
        from System.Drawing import Rectangle
        from System.Windows.Forms import Screen
        form = self._window.native
        def init():
            def pair(key, default):
                value = self._state.get(key)
                if (self.options.get('general.' + key, True) and isinstance(value, list) and len(value) == 2
                        and all(type(x) is int and abs(x) < 1_000_000 for x in value)):
                    return tuple(value)
                return default
            rect = (*pair('position', (form.Left,form.Top)), *pair('size', (form.Width,form.Height)))
            screens = sorted(Screen.AllScreens, key=lambda s:not s.Primary)
            areas = [(s.WorkingArea.X,s.WorkingArea.Y,s.WorkingArea.Width,s.WorkingArea.Height) for s in screens]
            fitted = _fit(rect, areas, (form.MinimumSize.Width, form.MinimumSize.Height))
            form.Bounds = Rectangle(*fitted)
            form.FormClosing += self._closing
            form.FormClosed += self._closed
            form.Resize += self._resize
            self._apply_native()
        form.Invoke(Action(init)) if form.InvokeRequired else init()

    def _closing(self, form, event):
        from System.Windows.Forms import DialogResult, FormWindowState, MessageBox, MessageBoxButtons, MessageBoxIcon
        if self._running() and self.options.get('general.confirm_close', True):
            answer = MessageBox.Show(form, '仍有任务在处理。关闭会中断任务，确定退出吗？', '护理题库',
                                     MessageBoxButtons.YesNo, MessageBoxIcon.Warning)
            if answer != DialogResult.Yes:
                event.Cancel = True
                return
        bounds = form.Bounds if form.WindowState == FormWindowState.Normal else form.RestoreBounds
        with self._lock:
            self._state.update(position=[bounds.Left,bounds.Top], size=[bounds.Width,bounds.Height])
            self._save()

    def _closed(self, *_):
        if self._tray is not None:
            self._tray.Visible = False
            self._tray.Dispose()
            self._tray = None
        self._show_console(False)

    def _resize(self, form, _):
        from System.Windows.Forms import FormWindowState
        if form.WindowState != FormWindowState.Minimized:
            self._was_maximized = form.WindowState == FormWindowState.Maximized
        if form.WindowState == FormWindowState.Minimized and self.options.get('general.tray', False):
            from System.Windows.Forms import NotifyIcon
            from System.Drawing import SystemIcons
            if self._tray is None:
                self._tray = NotifyIcon()
                self._tray.Icon = form.Icon or SystemIcons.Application
                self._tray.Text = '护理题库 · 单击恢复窗口'
                self._tray.Click += self._restore
            self._tray.Visible = True
            form.Hide()

    def _restore(self, *_):
        from System.Windows.Forms import FormWindowState
        form = self._window.native
        maximized = self._was_maximized
        form.Show()
        form.WindowState = FormWindowState.Maximized if maximized else FormWindowState.Normal
        form.Activate()
        self._tray.Visible = False

    def _apply_native(self):
        if self._tray is not None and self._tray.Visible and not self.options.get('general.tray', False):
            self._restore()
        self._show_console(self.options.get('general.console', False))

    def _show_console(self, enabled: bool):
        if sys.platform != 'win32':
            return
        kernel = ctypes.windll.kernel32
        if self._console is not None and not enabled:
            _log.removeHandler(self._console)
            self._console.stream.close()
            self._console.close()
            self._console = None
            kernel.FreeConsole()
        if enabled and self._console is None and kernel.AllocConsole():
            try:
                kernel.SetConsoleOutputCP(65001)
                kernel.SetConsoleTitleW('护理题库 · 后台日志')
                self._console = logging.StreamHandler(open('CONOUT$', 'w', encoding='utf-8'))
                self._console.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
                _log.addHandler(self._console)
            except OSError:
                kernel.FreeConsole()

    def mirror(self, event: dict) -> None:
        # 仅转发已经脱敏的面板消息，不输出模型原文或调用参数。
        if self._console and event.get('kind') == 'log':
            self._console.handle(logging.LogRecord('任务',getattr(logging,event.get('level','INFO'),logging.INFO),
                                                   '',0,'%s  %s',(event.get('phase','系统'),event.get('text','')),None))

    def finished(self, out: Path | None, options: dict | None = None) -> None:
        if sys.platform != 'win32':
            return
        options = options or self.options
        if options.get('general.sound', False):
            import winsound
            winsound.MessageBeep(winsound.MB_OK)
        if out and options.get('general.open_output', False):
            try:
                os.startfile(str(out))
            except OSError:
                _log.warning('任务已完成，但无法自动打开输出目录。')
