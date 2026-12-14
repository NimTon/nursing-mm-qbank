"""
图形界面：教师讲解分支 + 一键分章（微信聊天记录 → 按章节拆分文件夹）。

运行：mm-qbank-gui  或  python -m mm_qbank.gui_app
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            try:
                import ctypes

                ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk
except ImportError as e:  # noqa: F841
    tk = None  # type: ignore[misc, assignment]
    filedialog = messagebox = scrolledtext = ttk = None  # type: ignore[misc, assignment]
    _tk_import_error = e
else:
    _tk_import_error = None

from PIL import Image  # noqa: F401

try:
    import sv_ttk
except Exception:  # noqa: BLE001
    sv_ttk = None  # type: ignore[assignment]

from mm_qbank import __version__
from mm_qbank.app_icon import prepare_app_icon
from mm_qbank.config import load_config, llm_text_settings, project_root, reload_env, vlm_settings
from mm_qbank.logging_utils import configure_logging
from mm_qbank.pipeline.lecture_scan_run import (
    detect_resume_state,
    run_lecture_scan_pipeline,
)
from mm_qbank.wechat_split import SplitPlan, apply_split, plan_split, summary_lines

_LOG_QUEUE: "queue.Queue[str] | None" = None
_IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp"})


class _TextQueueHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:  # noqa: N802
        if _LOG_QUEUE is not None:
            _LOG_QUEUE.put(self.format(record) + "\n")


def _env_startup_hint() -> str:
    vs = vlm_settings()
    ls = llm_text_settings()
    missing: list[str] = []
    if not vs.get("api_key"):
        missing.append("VLM_API_KEY")
    if not vs.get("base_url"):
        missing.append("VLM_BASE_URL")
    if not ls.get("api_key"):
        missing.append("LLM_API_KEY")
    if not ls.get("base_url"):
        missing.append("LLM_BASE_URL")
    if missing:
        return f"请在 exe 同目录 .env 中配置：{', '.join(missing)}。\n"
    vlm_m = vs.get("mm_model") or "?"
    llm_m = ls.get("text_model") or "?"
    hint = f"已加载 .env：VLM={vlm_m}，LLM={llm_m}。"
    base = f"{vs.get('base_url') or ''}{ls.get('base_url') or ''}".lower()
    if "dashscope" in base and (vlm_m.startswith("gpt-") or llm_m.startswith("gpt-")):
        hint += " 阿里云网关请在 .env 设置 VLM_MODEL=qwen-vl-max、LLM_MODEL=qwen-plus（勿用默认 gpt-4o）。"
    return hint + "\n"


def _reveal_dir(path: Path) -> None:
    p = path.resolve()
    if not p.is_dir():
        p = p.parent
    s = str(p)
    if sys.platform == "win32":
        os.startfile(s)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", s], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", s], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _list_direct_images_in_dir(d: Path) -> list[Path]:
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in _IMG_EXTS)


def _dirs_with_direct_images_dfs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    rt = root.resolve()
    out: list[Path] = []

    def walk(d: Path) -> None:
        if _list_direct_images_in_dir(d):
            out.append(d)
        for sub in sorted((p for p in d.iterdir() if p.is_dir()), key=lambda p: p.name.lower()):
            walk(sub)

    walk(rt)
    return out


def _safe_name(name: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|]+", "_", (name or "").strip())
    s = re.sub(r"\s+", "_", s)
    return s or "input"


def _batch_output_slug(batch_src: Path, root: Path) -> str:
    bs, rt = batch_src.resolve(), root.resolve()
    root_seg = _safe_name(rt.name) or "root"
    if bs == rt:
        return root_seg
    try:
        rel = bs.relative_to(rt)
    except ValueError:
        return f"{root_seg}-{_safe_name(bs.name) or 'batch'}"
    # 输出目录已经在输入目录里了，批次名只保留相对路径，避免「根目录名-」前缀重复
    return "-".join(_safe_name(p) or "dir" for p in rel.parts) or root_seg


def _output_dir_for(input_dir: Path, ts: str) -> Path:
    """本次运行的输出目录：放在输入目录下，不再写到项目的 data/out。"""
    return input_dir / f"_输出_{ts}"


def _folder_batch_display_name(batch_src: Path, root: Path) -> str:
    return _batch_output_slug(batch_src, root)


def _write_batch_done(
    batch_out: Path,
    batch_src: Path,
    root: Path,
    sm_b: dict[str, Any],
    summaries: list[dict[str, Any]],
) -> None:
    """每批次跑完后立即写 checkpoint，记录该批次状态；崩溃重启后可检测跳过。"""
    done = {
        "batch_index": len(summaries) - 1,
        "batch_name": _folder_batch_display_name(batch_src, root),
        "batch_out": str(batch_out.resolve()),
        "mode": sm_b.get("mode") or "",
        "n_questions": sm_b.get("n_questions", 0),
        "assemble_errors": sm_b.get("assemble_errors", ""),
        "docx": sm_b.get("out_docx", ""),
        "xlsx": sm_b.get("out_xlsx") or (sm_b.get("refine") or {}).get("out_xlsx", ""),
        "manifest": sm_b.get("manifest", ""),
        "cancelled": sm_b.get("cancelled", False),
        "summaries_so_far": summaries,
    }
    ckpt_path = batch_out / "_batch_done.json"
    tmp = ckpt_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ckpt_path)


def _install_gui_mascot_strip(parent: tk.Misc, font: tuple[Any, ...]) -> None:
    fr = ttk.Frame(parent)
    fr.pack(fill=tk.X, anchor=tk.E, pady=(2, 0))
    frames = (
        "      ∧∧\n"
        "     (·ω·)っ ❚ 敏敏加油 ❚\n"
        "     ( U U)  挥挥~",
        "      ∧∧\n"
        "    ⊂(·ω· ) ❚ 敏敏加油 ❚っ\n"
        "     ( U U)  挥挥~",
        "      ∧∧\n"
        "     (·ω·)⊃ ❚ 敏敏加油 ❚\n"
        "     ( U U)  加油!",
        "      ∧∧\n"
        "    ⊂(·ω· ) ❚ 敏敏加油 ❚っ\n"
        "     ( U U)  挥挥~",
    )
    lbl = tk.Label(fr, text=frames[0], font=font, justify=tk.LEFT, fg="#5a5a5a")
    try:
        bg = parent.tk.call("ttk::style", "lookup", "TFrame", "-background")
        if bg:
            lbl.configure(bg=bg)
    except Exception:  # noqa: BLE001
        pass
    lbl.pack(anchor=tk.E, padx=0, pady=0)
    idx = 0
    after_id: list[Any] = [None]

    def tick() -> None:
        nonlocal idx
        try:
            if not parent.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        idx = (idx + 1) % len(frames)
        lbl.config(text=frames[idx])
        after_id[0] = parent.winfo_toplevel().after(480, tick)

    def on_destroy(_: tk.Event[Any]) -> None:
        aid = after_id[0]
        if aid is not None:
            try:
                parent.winfo_toplevel().after_cancel(aid)
            except Exception:  # noqa: BLE001
                pass
            after_id[0] = None

    fr.bind("<Destroy>", on_destroy)
    tick()


def main() -> None:
    global _LOG_QUEUE  # noqa: PLW0603

    if tk is None:
        print("当前解释器未带 tkinter。", file=sys.stderr)  # noqa: T201
        raise SystemExit(1) from _tk_import_error

    reload_env()
    _LOG_QUEUE = queue.Queue()
    configure_logging(verbose=False, quiet=False)
    th = _TextQueueHandler()
    th.setLevel(logging.INFO)
    th.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(th)
    for name in ("httpx", "httpcore", "openai", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)

    icon = prepare_app_icon()
    root = tk.Tk()
    if icon:
        root.iconbitmap(default=icon)
    root.title(f"nursing-mm-qbank v{__version__} · 教师讲解")
    root.geometry("1200x780")
    root.minsize(720, 520)
    if sv_ttk is not None:
        try:
            sv_ttk.set_theme("light")
        except Exception:  # noqa: BLE001
            pass

    _font_main: tuple[Any, ...] | None = None
    _font_mono: tuple[Any, ...] | None = None
    try:
        import tkinter.font as tkfont

        base_family = "Segoe UI" if sys.platform == "win32" else "TkDefaultFont"
        main_size = 10
        mono_family = "Consolas" if os.name == "nt" else "monospace"

        tkfont.nametofont("TkDefaultFont").configure(family=base_family, size=main_size)
        tkfont.nametofont("TkTextFont").configure(family=base_family, size=main_size)
        tkfont.nametofont("TkHeadingFont").configure(family=base_family, size=main_size, weight="bold")
        tkfont.nametofont("TkMenuFont").configure(family=base_family, size=main_size)
        tkfont.nametofont("TkTooltipFont").configure(family=base_family, size=main_size)
        tkfont.nametofont("TkFixedFont").configure(family=mono_family, size=main_size)

        _font_main = (base_family, main_size)
        _font_mono = (mono_family, main_size)

        style = ttk.Style()
        style.configure(".", font=_font_main)
        style.configure("TLabelframe.Label", font=_font_main)
        for sty in (
            "TLabel",
            "TButton",
            "TCheckbutton",
            "TRadiobutton",
            "TEntry",
            "TCombobox",
            "TSpinbox",
            "TNotebook.Tab",
            "Treeview",
            "Treeview.Heading",
        ):
            style.configure(sty, font=_font_main)

        root.option_add("*TCombobox*Listbox.font", _font_main)
        root.option_add("*Listbox.font", _font_main)
    except Exception:  # noqa: BLE001
        style = ttk.Style()

    content = ttk.Frame(root)
    content.pack(fill=tk.BOTH, expand=True)

    work_dir: list[Path | None] = [None]
    last_out: list[Path | None] = [None]
    run_cancel = threading.Event()
    user_paused: list[bool] = [False]
    is_running: list[bool] = [False]
    gui_llm_persist_cb: list[Any] = []
    folder_batch_var = tk.BooleanVar(value=True)

    fr_top = ttk.LabelFrame(content, text="图片输入", padding=8)
    fr_top.pack(fill=tk.X, padx=8, pady=4)
    fr_top_bar = ttk.Frame(fr_top)
    fr_top_bar.pack(fill=tk.X)
    fr_top_right = ttk.Frame(fr_top_bar)
    fr_top_right.pack(side=tk.RIGHT, padx=(4, 0))
    fr_ver = ttk.Frame(fr_top_right)
    fr_ver.pack(anchor=tk.E)
    ttk.Label(
        fr_ver,
        text=f"v{__version__}",
        foreground="#666",
    ).pack(side=tk.LEFT, padx=(0, 6))
    ttk.Label(
        fr_ver,
        text="教师讲解",
        foreground="#666",
    ).pack(side=tk.LEFT)
    if _font_mono is not None:
        _install_gui_mascot_strip(fr_top_right, _font_mono)
    btn_dir = ttk.Button(fr_top_bar, text="选择图片文件夹或工作目录…")
    btn_dir.pack(side=tk.LEFT)
    btn_split = ttk.Button(fr_top_bar, text="一键分章…")
    btn_split.pack(side=tk.LEFT, padx=(6, 0))
    lbl_in = ttk.Label(fr_top, text="未选择", foreground="#666")
    lbl_in.pack(anchor=tk.W, pady=(4, 0))
    lbl_thumb_note = ttk.Label(
        fr_top,
        text=(
            "「一键分章」：选一个文件夹 → 粘贴微信聊天记录 → 图片按章节自动分到子文件夹，"
            "分完可直接点「开始」。"
        ),
        foreground="#666",
        wraplength=780,
    )
    lbl_thumb_note.pack(anchor=tk.W, pady=(2, 0))

    chk_folder_batch = ttk.Checkbutton(
        fr_top,
        text="按文件夹分层分批（每个「当前层有直属图片」的文件夹单独一轮）",
        variable=folder_batch_var,
    )
    chk_folder_batch.pack(anchor=tk.W, pady=(4, 0))

    fr_mode = ttk.LabelFrame(fr_top, text="处理分支", padding=4)
    fr_mode.pack(fill=tk.X, pady=(6, 0))
    ttk.Label(
        fr_mode,
        text="教师讲解：逐图 VLM → 按页码拼接 → LLM 拆题 → 生成讲课 Word",
    ).pack(anchor=tk.W)

    def _refresh_input_label() -> None:
        wd = work_dir[0]
        if not wd or not wd.is_dir():
            return
        st = detect_resume_state(wd)
        if st.get("resumable"):
            done = [
                nm
                for nm, k in (
                    ("VLM识别", "has_scan"),
                    ("拆题", "has_assemble"),
                    ("讲课内容", "has_docx"),
                    ("教材修正", "has_xlsx"),
                )
                if st.get(k)
            ]
            extra = f"（{st.get('n_items', 0)} 题）" if st.get("has_assemble") else ""
            lbl_in.config(
                text=(
                    f"工作目录: {wd}\n检测到流水线中间产物{extra}，将断点续跑，"
                    f"跳过已完成阶段：{('、'.join(done)) or '无'}"
                ),
                foreground="#0a7",
            )
            return
        if folder_batch_var.get():
            batches = _dirs_with_direct_images_dfs(wd)
            nic = sum(len(_list_direct_images_in_dir(b)) for b in batches)
            lbl_in.config(text=f"文件夹: {wd}  （分批 {len(batches)} 层，{nic} 张直属图）", foreground="black")
        else:
            n = len(_list_direct_images_in_dir(wd))
            lbl_in.config(text=f"文件夹: {wd}  （本层 {n} 张；不分批只处理本层）", foreground="black")

    folder_batch_var.trace_add("write", lambda *_: _refresh_input_label())

    def on_pick_dir() -> None:
        p = filedialog.askdirectory(title="选择图片文件夹或已有流水线输出目录", mustexist=True)
        if not p:
            return
        work_dir[0] = Path(p)
        _refresh_input_label()
        if (
            not detect_resume_state(Path(p)).get("resumable")
            and not folder_batch_var.get()
            and not _list_direct_images_in_dir(Path(p))
        ):
            messagebox.showwarning("提示", "该目录下没有支持的图片，也不是可续跑的流水线输出目录。")

    btn_dir["command"] = on_pick_dir

    fr_out = ttk.LabelFrame(content, text="输出位置", padding=6)
    fr_out.pack(fill=tk.X, padx=8, pady=4)
    lbl_path = ttk.Label(
        fr_out,
        text="开始后在输入目录下生成「_输出_<时间戳>」文件夹",
        wraplength=800,
    )
    lbl_path.pack(anchor=tk.W)

    fr_pb = ttk.LabelFrame(content, text="进度", padding=6)
    fr_pb.pack(fill=tk.X, padx=8, pady=2)
    pb = ttk.Progressbar(fr_pb, mode="determinate", maximum=1000, value=0)
    pb.pack(fill=tk.X, pady=(0, 4))
    st_lbl = ttk.Label(fr_pb, text="空闲")
    st_lbl.pack(anchor=tk.W)
    btn_ref = ttk.Button(fr_pb, text="打开输出目录", state=tk.DISABLED)
    btn_ref.pack(anchor=tk.W, pady=4)

    fr_ops = ttk.LabelFrame(content, text="转写控制", padding=6)
    fr_ops.pack(fill=tk.X, padx=8, pady=4)
    fr_ops_btns = ttk.Frame(fr_ops)
    fr_ops_btns.pack(fill=tk.X)
    btn_s = ttk.Button(fr_ops_btns, text="开始", width=10)
    btn_s.pack(side=tk.LEFT, padx=(0, 6))
    btn_pause = ttk.Button(fr_ops_btns, text="暂停", width=10, state=tk.DISABLED)
    btn_pause.pack(side=tk.LEFT, padx=6)
    btn_end = ttk.Button(fr_ops_btns, text="结束", width=10, state=tk.DISABLED)
    btn_end.pack(side=tk.LEFT, padx=6)

    fr_llm = ttk.Frame(fr_ops)
    fr_llm.pack(fill=tk.X, pady=(6, 0))
    ttk.Label(fr_llm, text="LLM 参数：").pack(side=tk.LEFT)
    try:
        _cfg0 = load_config(None)
    except Exception:
        _cfg0 = {}
    _rcfg0 = dict((_cfg0.get("refine") or {}) if isinstance(_cfg0, dict) else {})
    _lcc0 = dict((_cfg0.get("lecture_content") or {}) if isinstance(_cfg0, dict) else {})
    _web0 = bool(_rcfg0.get("web_search", False)) or bool(_lcc0.get("web_search", False))
    web_search_var = tk.BooleanVar(value=_web0)
    ttk.Checkbutton(fr_llm, text="联网检索", variable=web_search_var).pack(side=tk.LEFT, padx=(6, 0))
    _gui_yaml = (project_root() / "configs" / "default.yaml").resolve()

    def _persist_web_search() -> None:
        try:
            cfg = load_config(None)
        except Exception:
            cfg = deepcopy(_cfg0) if isinstance(_cfg0, dict) else {}
        if not isinstance(cfg, dict):
            cfg = {}
        ws = bool(web_search_var.get())
        rcfg = dict(cfg.get("refine") or {})
        lccfg = dict(cfg.get("lecture_content") or {})
        rcfg["web_search"] = ws
        lccfg["web_search"] = ws
        cfg["refine"] = rcfg
        cfg["lecture_content"] = lccfg
        text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
        tmp = _gui_yaml.with_suffix(_gui_yaml.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(_gui_yaml)

    web_search_var.trace_add("write", lambda *_: _persist_web_search())
    gui_llm_persist_cb.append(_persist_web_search)

    def _reload_from_disk() -> None:
        """运行前实时重读 ``.env`` 与 ``configs/default.yaml``。

        这样在 GUI 运行过程中修改配置后，无需重启即可在下次「开始」时生效。
        """
        reload_env()
        try:
            cfg = load_config(None)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(cfg, dict):
            return
        rcfg = dict(cfg.get("refine") or {})
        lccfg = dict(cfg.get("lecture_content") or {})
        ws = bool(rcfg.get("web_search", False)) or bool(lccfg.get("web_search", False))
        if web_search_var.get() != ws:
            web_search_var.set(ws)

    fr_log = ttk.LabelFrame(content, text="日志", padding=4)
    fr_log.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
    fr_log_bar = ttk.Frame(fr_log)
    fr_log_bar.pack(fill=tk.X, pady=(0, 4))
    ttk.Label(fr_log_bar, text="主题：").pack(side=tk.LEFT)
    builtin_themes = list(style.theme_names() or [])
    theme_var = tk.StringVar(value="sv-light" if sv_ttk is not None else (builtin_themes[0] if builtin_themes else ""))
    theme_values: list[str] = []
    if sv_ttk is not None:
        theme_values.extend(["sv-light", "sv-dark"])
    theme_values.extend(builtin_themes)
    cb_theme = ttk.Combobox(
        fr_log_bar,
        textvariable=theme_var,
        values=theme_values,
        width=14,
        state="readonly",
    )
    cb_theme.pack(side=tk.LEFT, padx=(0, 12))

    def _apply_theme(_: Any | None = None) -> None:
        v = (theme_var.get() or "").strip()
        if not v:
            return
        if v.startswith("sv-"):
            if sv_ttk is None:
                return
            try:
                sv_ttk.set_theme("dark" if v == "sv-dark" else "light")
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("GUI theme 切换失败: %s", v, exc_info=True)
        else:
            try:
                style.theme_use(v)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("ttk theme 切换失败: %s", v, exc_info=True)

    cb_theme.bind("<<ComboboxSelected>>", _apply_theme)
    _apply_theme()

    ttk.Label(fr_log_bar, text="日志级别：").pack(side=tk.LEFT)
    log_level_var = tk.StringVar(value="info")
    cb_level = ttk.Combobox(
        fr_log_bar,
        textvariable=log_level_var,
        values=["info", "debug", "warning"],
        width=10,
        state="readonly",
    )
    cb_level.pack(side=tk.LEFT)

    def _apply_log_level(_: Any | None = None) -> None:
        v = (log_level_var.get() or "info").strip().lower()
        level = logging.INFO
        if v == "debug":
            level = logging.DEBUG
        elif v in ("warn", "warning"):
            level = logging.WARNING
        logging.getLogger().setLevel(level)
        th.setLevel(level)
        logging.getLogger("mm_qbank").setLevel(level)

    cb_level.bind("<<ComboboxSelected>>", _apply_log_level)
    _apply_log_level()

    log_t = scrolledtext.ScrolledText(
        fr_log,
        height=14,
        state=tk.DISABLED,
        font=_font_mono or _font_main or ("Consolas", 10),
    )

    def _append_t(msg: str) -> None:
        log_t.config(state=tk.NORMAL)
        log_t.insert(tk.END, msg if msg.endswith("\n") else msg + "\n")
        log_t.see(tk.END)
        log_t.config(state=tk.DISABLED)

    log_t.pack(fill=tk.BOTH, expand=True)
    _append_t(_env_startup_hint())

    def poll_q() -> None:
        if _LOG_QUEUE is None:
            return
        buf: list[str] = []
        for _ in range(200):
            try:
                buf.append(_LOG_QUEUE.get_nowait())
            except queue.Empty:
                break
        if buf:
            _append_t("".join(buf))
        root.after(100, poll_q)

    root.after(150, poll_q)

    def _set_input_state(state: str) -> None:
        btn_dir["state"] = state
        btn_split["state"] = state
        chk_folder_batch["state"] = state

    def _reset_ui(*, keep_out: bool = True) -> None:
        work_dir[0] = None
        lbl_in.config(text="未选择", foreground="#666")
        chk_folder_batch["state"] = tk.NORMAL
        pb["value"] = 0
        st_lbl.config(text="空闲", foreground="black")
        root.config(cursor="")
        if not (keep_out and last_out[0] and Path(str(last_out[0])).is_dir()):
            last_out[0] = None
            btn_ref["state"] = tk.DISABLED

    def _set_run_btns(working: bool, paused: bool) -> None:
        is_running[0] = working
        btn_s["state"] = tk.DISABLED if working else tk.NORMAL
        btn_pause["state"] = tk.NORMAL if working else tk.DISABLED
        btn_pause["text"] = "继续" if paused else "暂停"
        btn_end["state"] = tk.NORMAL if working else tk.DISABLED

    batch_prog = {"idx": 0, "n": 1}

    def on_run() -> None:
        if is_running[0]:
            return
        wd = work_dir[0]
        if not wd or not wd.is_dir():
            messagebox.showwarning("提示", "请先选择图片文件夹。")
            return
        mode = "lecture"
        resume = bool(detect_resume_state(wd).get("resumable"))
        folder_batches: list[Path] | None = None
        if resume:
            n = 0
        elif folder_batch_var.get():
            folder_batches = _dirs_with_direct_images_dfs(wd)
            if not folder_batches:
                messagebox.showwarning("提示", "分批模式：没有含直属图片的文件夹层。")
                return
            n = sum(len(_list_direct_images_in_dir(b)) for b in folder_batches)
        else:
            n = len(_list_direct_images_in_dir(wd))
            if n < 1:
                messagebox.showwarning("提示", "文件夹内没有可处理的图片。")
                return
        _reload_from_disk()
        _append_t("\n" + _env_startup_hint())
        run_cancel.clear()
        user_paused[0] = False
        if resume:
            out = wd.resolve()
            _append_t("断点续跑：检测到已有中间产物，将跳过已完成阶段\n")
        else:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out = _output_dir_for(wd, ts)
            try:
                out.mkdir(parents=True, exist_ok=True)
            except OSError as ex:
                messagebox.showerror("无法创建输出目录", f"{out}\n{ex}")
                return
        last_out[0] = out
        lbl_path.config(text=f"本次输出: {out.resolve()}", foreground="black")
        mode_label = "教师讲解"
        if resume:
            st_lbl.config(text=f"断点续跑 · 0%（{mode_label}）")
        else:
            st_lbl.config(text=f"合计 {n} 张 · 0%（{mode_label}）")
        _set_input_state(tk.DISABLED)
        _set_run_btns(True, False)
        btn_ref["state"] = tk.DISABLED
        root.config(cursor="wait")
        pb["value"] = 0

        def scale_prog(v: int, bi: int, nbt: int) -> int:
            if nbt <= 1:
                return max(0, min(1000, v))
            span = 1000.0 / nbt
            return min(1000, int(bi * span + v / 1000.0 * span))

        def paused_fn() -> bool:
            return user_paused[0]

        def on_vlm(done: int, total: int) -> None:
            v = int(400 * done / max(1, total))
            bi, nbt = batch_prog["idx"], batch_prog["n"]
            tag = f"[批次 {bi + 1}/{nbt}] " if nbt > 1 else ""

            def u() -> None:
                pb["value"] = scale_prog(v, bi, nbt)
                st_lbl.config(text=f"{tag}VLM {done}/{total} · {100 * done // max(1, total)}%")

            root.after(0, u)

        def on_final(done: int, total: int) -> None:
            v = 400 + int(600 * done / max(1, total))
            bi, nbt = batch_prog["idx"], batch_prog["n"]
            label = "讲课"
            tag = f"[批次 {bi + 1}/{nbt}] " if nbt > 1 else ""

            def u() -> None:
                pb["value"] = scale_prog(v, bi, nbt)
                st_lbl.config(text=f"{tag}{label} {done}/{total} · {100 * done // max(1, total)}%")

            root.after(0, u)

        def work() -> None:
            err: str | None = None
            sm_acc: dict[str, Any] = {}
            try:
                if gui_llm_persist_cb:
                    gui_llm_persist_cb[0]()
                assert wd is not None
                if folder_batches:
                    loops = [(b, out / f"{i + 1:03d}_{_batch_output_slug(b, wd)}") for i, b in enumerate(folder_batches)]
                else:
                    loops = [(wd, out)]
                batch_prog["n"] = len(loops)
                summaries: list[dict[str, Any]] = []

                for bi, (batch_src, batch_out) in enumerate(loops):
                    batch_prog["idx"] = bi
                    while user_paused[0] and not run_cancel.is_set():
                        time.sleep(0.15)
                    if run_cancel.is_set():
                        sm_acc = {"cancelled": True, "mode": mode, "out_dir": str(out)}
                        break
                    batch_out.mkdir(parents=True, exist_ok=True)
                    batch_name = (
                        _folder_batch_display_name(batch_src, wd) if folder_batches else batch_src.name
                    )
                    if len(loops) > 1:
                        _append_t(f"\n[批次 {bi + 1}/{len(loops)}] {batch_name}\n")
                        root.after(
                            0,
                            lambda i=bi, n=len(loops), nm=batch_name: st_lbl.config(
                                text=f"[批次 {i + 1}/{n}] {nm} · 0%"
                            ),
                        )

                    # --- 批次级断点恢复：若已有 .done 标记则跳过该批次 ---
                    batch_done_marker = batch_out / "_batch_done.json"
                    if batch_done_marker.exists():
                        _append_t(f"\n[批次 {bi + 1}/{len(loops)}] 已完成，跳过（断点恢复）\n")
                        try:
                            prev = json.loads(batch_done_marker.read_text(encoding="utf-8"))
                            summaries.append(
                                {
                                    "name": _folder_batch_display_name(batch_src, wd) if folder_batches else batch_src.name,
                                    "out_sub": str(batch_out),
                                    "docx": prev.get("docx", ""),
                                    "xlsx": prev.get("xlsx", ""),
                                    "n_questions": prev.get("n_questions", 0),
                                    "assemble_errors": prev.get("assemble_errors", ""),
                                }
                            )
                        except Exception:  # noqa: BLE001
                            pass
                        continue

                    pipeline_in = batch_src
                    staging: Path | None = None
                    if folder_batches:
                        staging = Path(tempfile.mkdtemp(prefix="mm_qbank_batch_"))
                        for img in _list_direct_images_in_dir(batch_src):
                            shutil.copy2(img, staging / img.name)
                        pipeline_in = staging
                    try:
                        sm_b = run_lecture_scan_pipeline(
                            input_dir=pipeline_in,
                            out_dir=batch_out,
                            config_path=None,
                            cancel_event=run_cancel,
                            paused=paused_fn,
                            on_vlm_page_done=on_vlm,
                            on_assemble_done=lambda: root.after(
                                0, lambda: st_lbl.config(text="LLM 拆题与讲课内容…")
                            ),
                            on_lecture_progress=on_final,
                            resume=resume,
                            recursive=not folder_batches,
                        )
                    finally:
                        if staging:
                            shutil.rmtree(staging, ignore_errors=True)

                    if sm_b.get("cancelled"):
                        # 用户点结束：仍写当前已完成的批次 checkpoint
                        _write_batch_done(batch_out, batch_src, wd, sm_b, summaries)
                        sm_acc = {**sm_b, "mode": mode, "out_dir": str(out)}
                        break

                    summaries.append(
                        {
                            "name": _folder_batch_display_name(batch_src, wd) if folder_batches else batch_src.name,
                            "out_sub": str(batch_out),
                            "docx": sm_b.get("out_docx", ""),
                            "xlsx": sm_b.get("out_xlsx") or (sm_b.get("refine") or {}).get("out_xlsx", ""),
                            "n_questions": sm_b.get("n_questions", 0),
                            "assemble_errors": sm_b.get("assemble_errors", ""),
                        }
                    )
                    _write_batch_done(batch_out, batch_src, wd, sm_b, summaries)

                if err is None and not sm_acc.get("cancelled"):
                    n_questions = sum(int(x.get("n_questions", 0) or 0) for x in summaries)
                    first_docx = next((str(x.get("docx") or "") for x in summaries if x.get("docx")), "")
                    first_xlsx = next((str(x.get("xlsx") or "") for x in summaries if x.get("xlsx")), "")
                    assemble_errors = [
                        str(x.get("assemble_errors") or "")
                        for x in summaries
                        if x.get("assemble_errors")
                    ]
                    sm_acc = {
                        "cancelled": False,
                        "mode": mode,
                        "out_dir": str(out),
                        "folder_batch_summaries": summaries,
                        "folder_batch_count": len(summaries),
                        "n_questions": n_questions,
                        "out_docx": first_docx,
                        "out_xlsx": first_xlsx,
                        "assemble_errors": assemble_errors,
                    }
            except Exception as ex:  # noqa: BLE001
                err = str(ex)
                sm_acc = {}
            root.after(0, lambda e=err, s=sm_acc: on_done(e, s))

        def on_done(e: str | None, s: dict[str, Any]) -> None:
            root.config(cursor="")
            run_cancel.clear()
            _set_input_state(tk.NORMAL)
            _set_run_btns(False, False)
            if e:
                pb["value"] = 0
                st_lbl.config(text="失败", foreground="red")
                _append_t(f"\n[错误] {e}\n")
                messagebox.showerror("失败", e)
                _reset_ui(keep_out=True)
                return
            if s.get("cancelled"):
                st_lbl.config(text="已结束", foreground="#a60")
                messagebox.showinfo("已结束", f"输出: {s.get('out_dir', out)}")
                _reset_ui(keep_out=True)
                return
            pb["value"] = 1000
            od = str(s.get("out_dir") or out)
            last_out[0] = Path(od)
            btn_ref["state"] = tk.NORMAL
            st_lbl.config(text="完成（教师讲解）", foreground="green")
            docx = s.get("out_docx") or ""
            err_paths = s.get("assemble_errors") or []
            err_note = ""
            if err_paths:
                err_note = "\n部分窗口失败，详情文件:\n" + "\n".join(str(p) for p in err_paths)
            n_batch = int(s.get("folder_batch_count") or 0)
            head = f"分批 {n_batch} 组，共拆题 {s.get('n_questions', 0)} 道\n" if n_batch > 1 else f"拆题 {s.get('n_questions', 0)} 道\n"
            msg = f"{head}讲义 Word:\n{docx or '（未生成）'}{err_note}\n\n{od}"
            _append_t(f"\n==== 完成 ====\n{msg}\n")
            messagebox.showinfo("完成", msg)
            try:
                _reveal_dir(Path(od))
            except Exception as ex:  # noqa: BLE001
                _append_t(f"打开目录失败: {ex}\n")
            _reset_ui(keep_out=True)

        threading.Thread(target=work, daemon=True).start()

    def _ask_chat_text(target: Path) -> str | None:
        """弹窗让用户粘贴微信聊天记录；剪贴板里已是聊天记录时自动填好。"""
        dlg = tk.Toplevel(root)
        dlg.title("一键分章 · 粘贴聊天记录")
        dlg.transient(root)
        dlg.geometry("760x520")
        dlg.minsize(560, 360)
        ttk.Label(
            dlg,
            text=(
                f"目标文件夹：{target}\n"
                "把微信里框选复制的那段聊天记录粘贴到下面"
                "（从这批图片的第一条消息，到最后一条章节消息）："
            ),
            wraplength=720,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=10, pady=(10, 6))
        txt = scrolledtext.ScrolledText(
            dlg,
            height=18,
            wrap=tk.WORD,
            font=_font_mono or _font_main or ("Consolas", 10),
        )
        txt.pack(fill=tk.BOTH, expand=True, padx=10)
        result: list[str | None] = [None]

        def from_clipboard() -> None:
            try:
                data = root.clipboard_get()
            except tk.TclError:
                messagebox.showwarning("一键分章", "剪贴板里没有文本。", parent=dlg)
                return
            txt.delete("1.0", tk.END)
            txt.insert("1.0", data)

        def ok() -> None:
            result[0] = txt.get("1.0", tk.END)
            dlg.destroy()

        def cancel() -> None:
            dlg.destroy()

        bar = ttk.Frame(dlg)
        bar.pack(fill=tk.X, padx=10, pady=8)
        ttk.Button(bar, text="从剪贴板粘贴", command=from_clipboard).pack(side=tk.LEFT)
        ttk.Button(bar, text="取消", command=cancel).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(bar, text="确定", command=ok).pack(side=tk.RIGHT)
        txt.bind("<Control-Return>", lambda _e: ok())
        dlg.protocol("WM_DELETE_WINDOW", cancel)
        try:
            clip = root.clipboard_get()
            if clip and ("微信图片_" in clip or "[图片]" in clip):
                txt.insert("1.0", clip)
        except tk.TclError:
            pass
        txt.focus_set()
        dlg.grab_set()
        root.wait_window(dlg)
        return result[0]

    def on_split() -> None:
        """一键分章：选文件夹 → 粘贴聊天记录 → 按章节消息分到子文件夹。"""
        if is_running[0]:
            return
        picked = filedialog.askdirectory(
            title="选择存放图片的文件夹（章节子文件夹会建在它下面）",
            mustexist=True,
        )
        if not picked:
            return
        target = Path(picked)
        text = _ask_chat_text(target)
        if text is None:
            return
        if not text.strip():
            messagebox.showwarning("一键分章", "没有粘贴聊天记录。")
            return
        try:
            plan: SplitPlan = plan_split(text, target)
        except Exception as ex:  # noqa: BLE001
            messagebox.showerror("一键分章", f"解析失败：{ex}")
            return
        if plan.n_images == 0:
            messagebox.showwarning(
                "一键分章",
                "聊天记录里没有解析到「[图片]」，请确认复制的是消息而不是图片本身。",
            )
            return
        if plan.total_found == 0:
            messagebox.showwarning(
                "一键分章",
                "没有在本层找到与聊天记录对应的图片。\n"
                "请选择图片实际所在的那一层文件夹（分章只扫描该文件夹本层，不递归子目录）。",
            )
            return
        body = "\n".join([f"目标文件夹：{target}", ""] + summary_lines(plan))
        _append_t("\n==== 一键分章 ====\n" + body + "\n")
        if not messagebox.askyesno("一键分章 · 确认", body + "\n\n确认按以上方案移动文件？"):
            return
        moved, failed = apply_split(plan)
        msg = f"已移动 {moved} 张"
        if failed:
            msg += f"，失败 {len(failed)} 张（文件被占用？）"
        _append_t(msg + "\n")
        for pth, err in failed[:5]:
            _append_t(f"  {pth.name}: {err}\n")
        messagebox.showinfo("一键分章", msg)
        work_dir[0] = target
        _refresh_input_label()

    btn_s["command"] = on_run
    btn_split["command"] = on_split
    btn_ref["command"] = lambda: _reveal_dir(last_out[0]) if last_out[0] else None

    def on_toggle_pause() -> None:
        if not is_running[0]:
            return
        user_paused[0] = not user_paused[0]
        btn_pause["text"] = "继续" if user_paused[0] else "暂停"

    def on_end() -> None:
        if is_running[0]:
            run_cancel.set()
            user_paused[0] = False
            st_lbl.config(text="正在结束…", foreground="#a60")

    btn_pause["command"] = on_toggle_pause
    btn_end["command"] = on_end

    root.mainloop()
    _LOG_QUEUE = None


if __name__ == "__main__":
    main()
