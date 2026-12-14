"""与界面无关的批处理执行器：逐批跑「扫描 → 拆题 → 讲课」，并把进度事件抛给界面。

GUI（Tkinter）和 WebView 前端都只订阅事件、调方法，不关心流水线细节：
    runner = BatchRunner(emit=...)
    runner.start(input_dir=..., by_folder=True)
    runner.toggle_pause() / runner.stop()
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from mm_qbank.config import ModelRoutes
from mm_qbank.pipeline.scan_pages import image_folders
from mm_qbank.pipeline.lecture_scan_run import detect_resume_state, run_lecture_scan_pipeline
from mm_qbank.task_log import TaskLog, explain, redact

_IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp"})

Emit = Callable[[dict[str, Any]], None]


# ── 目录与命名工具（GUI 与 Web 共用） ────────────────────────────────


def list_direct_images(folder: Path) -> list[Path]:
    """只取该层目录里的图片，不递归。"""
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _IMG_EXTS)


def dirs_with_direct_images(root: Path) -> list[Path]:
    """深度优先找出所有「直接包含图片」的文件夹，用于按文件夹分批。"""
    if not root.is_dir():
        return []
    found: list[Path] = []

    for folder, files in image_folders(root.resolve()):
        if any(Path(name).suffix.lower() in _IMG_EXTS for name in files):
            found.append(folder)
    return found


def safe_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned or "input"


def batch_output_slug(batch_src: Path, root: Path) -> str:
    src, base = batch_src.resolve(), root.resolve()
    root_seg = safe_name(base.name) or "root"
    if src == base:
        return root_seg
    try:
        rel = src.relative_to(base)
    except ValueError:
        return f"{root_seg}-{safe_name(src.name) or 'batch'}"
    return "-".join(safe_name(part) or "dir" for part in rel.parts) or root_seg


def output_dir_for(input_dir: Path, stamp: str) -> Path:
    """本次运行的输出目录放在输入目录内。"""
    return input_dir / f"_输出_{stamp}"


def folder_batch_display_name(batch_src: Path, root: Path) -> str:
    return batch_output_slug(batch_src, root)


def write_batch_done(
    batch_out: Path,
    batch_src: Path,
    root: Path,
    summary: dict[str, Any],
    summaries: list[dict[str, Any]],
) -> None:
    """每批跑完立即写 checkpoint，崩溃重跑时可以跳过已完成的批次。"""
    done = {
        "batch_index": len(summaries) - 1,
        "batch_name": folder_batch_display_name(batch_src, root),
        "batch_out": str(batch_out.resolve()),
        "mode": summary.get("mode") or "",
        "n_questions": summary.get("n_questions", 0),
        "n_pages": summary.get("n_pages", 0),
        "assemble_errors": summary.get("assemble_errors", ""),
        "docx": summary.get("out_docx", ""),
        "xlsx": summary.get("out_xlsx") or (summary.get("refine") or {}).get("out_xlsx", ""),
        "manifest": summary.get("manifest", ""),
        "cancelled": summary.get("cancelled", False),
        "summaries_so_far": summaries,
    }
    path = batch_out / "_batch_done.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class BatchRunner:
    """一次运行的完整生命周期，线程安全地暴露 start / toggle_pause / stop。"""

    def __init__(self, emit: Emit) -> None:
        self._emit = emit
        self._cancel = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.running = False
        self.out_dir: Path | None = None
        self._journal: TaskLog | None = None

    # ── 对外接口 ────────────────────────────────────────────────

    def start(self, input_dir: Path, *, by_folder: bool, resume: bool | None = None,
              routes: ModelRoutes | None = None, lecture_routes: ModelRoutes | None = None,
              options: dict | None = None) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return {"ok": False, "error": "任务已经在跑"}
            if not input_dir.is_dir():
                return {"ok": False, "error": "请先选择图片文件夹"}
            try:
                existing = detect_resume_state(input_dir) if resume is not False else {}
            except ValueError as exc:
                return {'ok': False, 'error': redact(explain(exc))}
            if resume is None:
                resume = bool(existing.get("resumable"))
            if routes is not None:
                if not routes.vlm and not existing.get("has_scan"):
                    return {"ok": False, "error": "请在模型配置中启用支持图片输入的模型，用于读图。"}
                if not routes.llm and not (existing.get("has_assemble") and existing.get("has_docx")):
                    return {"ok": False, "error": "请在模型配置中启用支持文本输入的模型，用于拆题和生成讲义。"}
            if not resume and not dirs_with_direct_images(input_dir):
                return {"ok": False, "error": "文件夹里没有可处理的图片"}
            self._cancel.clear()
            self._paused.clear()
            self.out_dir = None
            self._options = dict(options) if options is not None else None
            self._lecture_routes = lecture_routes or routes
            if routes:
                for endpoint in (*routes.llm, *routes.vlm):
                    if endpoint.policy is not None:
                        endpoint.policy.cancel_event = self._cancel
            self._journal = TaskLog(self._emit, routes, self._options)
            self.running = True
            self._thread = threading.Thread(
                target=self._work,
                args=(input_dir.resolve(), by_folder, resume, routes),
                daemon=True,
            )
            self._thread.start()
        return {"ok": True, "resume": resume}

    def toggle_pause(self) -> dict[str, Any]:
        if not self.running or self._cancel.is_set():
            return {"ok": False, "error": "当前没有任务"}
        if self._paused.is_set():
            self._paused.clear()
        else:
            self._paused.set()
        if self._journal:
            self._journal.log('控制', '已请求暂停，当前请求完成后暂停。' if self.paused else '继续处理。',
                              'PAUSE' if self.paused else 'INFO')
        return {"ok": True, "paused": self._paused.is_set()}

    def stop(self) -> dict[str, Any]:
        if not self.running:
            return {"ok": False, "error": "当前没有任务"}
        if not self._cancel.is_set() and self._journal:
            self._journal.log('控制', '已请求结束，正在收尾。', 'STOP')
        self._cancel.set()
        self._paused.clear()
        return {"ok": True}

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    # ── 内部实现 ────────────────────────────────────────────────

    def _paused_fn(self) -> bool:
        while self._paused.is_set() and not self._cancel.wait(0.15):
            pass
        return self._cancel.is_set()

    def heartbeat(self) -> None:
        journal = self._journal
        if journal and not self.paused and not self._cancel.is_set():
            journal.heartbeat()

    def _work(self, work_dir: Path, by_folder: bool, resume: bool, routes: ModelRoutes | None) -> None:
        journal = self._journal
        assert journal is not None
        logger = logging.getLogger('mm_qbank')
        logger.addHandler(journal)
        completed: list[dict] = []
        result: dict[str, Any] = {}
        failure = None
        try:
            result = self._run_batches(work_dir, by_folder, resume, routes, journal, completed)
        except Exception as exc:
            result = getattr(exc, 'summary', {}) or {}
            if self._cancel.is_set():
                result['cancelled'] = True
            else:
                failure = exc
                journal.log(journal.phase, explain(exc), 'ERROR', detail=f'{type(exc).__name__}: {exc}')
        finally:
            logger.removeHandler(journal)
        try:
            summary = journal.finish(result, failure, completed, self.out_dir)
            event = {'kind': 'failed' if failure else 'finished', 'summary': summary,
                     'cancelled': bool(result.get('cancelled')), 'out_dir': summary['out_dir'],
                     'summaries': completed, 'partial': any(s.get('partial') for s in completed),
                     'n_questions': summary['questions'], 'docx': next((s['docx'] for s in completed if s.get('docx')), ''),
                     'xlsx': next((s['xlsx'] for s in completed if s.get('xlsx')), ''),
                     'assemble_errors': [s['assemble_errors'] for s in completed if s.get('assemble_errors')]}
            if failure:
                event['error'] = redact(explain(failure), journal.keys)
        except Exception as exc:
            event = {'kind':'failed', 'error':f'任务汇总失败（{type(exc).__name__}），请核对输出目录。'}
        finally:
            journal.close()
        with self._lock:
            self.running = False
            self._paused.clear()
            self._journal = None
            self._emit(event)

    def _run_batches(self, work_dir: Path, by_folder: bool, resume: bool, routes: ModelRoutes | None,
                     journal: TaskLog, completed: list[dict]) -> dict[str, Any]:
        folders = [work_dir] if resume or not by_folder else dirs_with_direct_images(work_dir)
        total = len(folders)
        if not total:
            raise ValueError('没有找到可处理的图片。')
        options = self._options or {}
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        if resume:
            out = work_dir
            counts = [detect_resume_state(out).get('n_pages', 0)]
        else:
            counts = [len(list_direct_images(d)) for d in (folders if by_folder else dirs_with_direct_images(work_dir))]
            if not by_folder:
                counts = [sum(counts)]
            base = Path(options.get('storage.folder') or work_dir)
            pattern = options.get('storage.name','_输出_{date}_{time}')
            label = safe_name(pattern.format(date=stamp[:8], time=stamp[9:], batch=work_dir.name)).strip(' .')
            if not label or Path(label).is_reserved():
                raise ValueError('输出文件夹名称无效，请修改命名模板。')
            for suffix in range(10000):
                out = base / (label if not suffix else f'{label}_{suffix+1}')
                try:
                    out.mkdir(parents=True,exist_ok=False)
                    break
                except FileExistsError:
                    continue
            else:
                raise ValueError('同名输出目录过多，请更换命名模板。')
        self.out_dir = out
        self._emit({'kind':'started', 'out_dir':str(out), 'batches':total, 'resume':resume})
        journal.begin(out, total, sum(counts), resume)
        vision = routes.vlm[0].model if routes and routes.vlm else ''
        text = self._lecture_routes.llm[0].model if self._lecture_routes and self._lecture_routes.llm else ''

        def progress(phase: str, done: int, count: int) -> None:
            start, span, unit = {'图片识别': (0, 40, '张'), '题目拆分': (40, 10, '页'),
                                 '生成讲义': (50, 50, '题')}[phase]
            if not journal.progress(phase, done, count, unit):
                return
            value = start + span * done / max(1, count)
            self._emit({'kind': 'progress', 'percent': min(99, int(((journal.batch-1)*100 + value)/total)),
                        'label': f'{phase} {done}/{count}', 'phase': phase, 'batch': journal.batch, 'batches': total})

        def stage(name: str, data: dict) -> None:
            if name == 'resume':
                journal.log('断点续跑', data['text'])
            elif name == 'assemble':
                journal.images = data['pages']
                journal.log('图片识别', f"识别完成，共 {journal.images} 页。", 'SUCCESS', update='图片识别')
                journal.start_stage('题目拆分', data['windows'], '页', f"开始拆分 {data['pages']} 页题目。")
                self._emit({'kind':'progress','phase':journal.phase,'label':'正在拆题',
                            'percent':int(((journal.batch-1)*100+40)/total),'batch':journal.batch,'batches':total})
            elif name == 'assemble_progress':
                progress('题目拆分', data['done'], data['total'])
            elif name == 'lecture':
                journal.questions = data['questions']
                journal.log('题目拆分', f'共提取 {journal.questions} 道题。', 'SUCCESS', update='题目拆分')
                journal.start_stage('生成讲义', journal.questions, '题', f'开始生成 {journal.questions} 道题的讲义。' +
                                    (f'  模型：{text}' if text else ''))
                self._emit({'kind':'progress','phase':journal.phase,'label':'正在生成讲义',
                            'percent':int(((journal.batch-1)*100+50)/total),'batch':journal.batch,'batches':total})

        for index, src in enumerate(folders):
            if self._paused_fn():
                return {'cancelled':True}
            name = folder_batch_display_name(src, work_dir) if total > 1 else src.name
            dest = out / f'{index+1:03d}_{batch_output_slug(src, work_dir)}' if total > 1 else out
            self._emit({'kind':'batch','index':index,'count':total,'name':name,'out':str(dest)})
            journal.start_batch(index+1, name, counts[index], vision, resume)
            dest.mkdir(parents=True, exist_ok=True)
            draft = None if self._options is None else options | {'_stamp':stamp,'_batch':name}
            # 管线本身支持非递归扫描，直接使用原目录，避免拷贝图片与临时路径污染日志。
            try:
                result = run_lecture_scan_pipeline(
                    input_dir=src, out_dir=dest, config_path=None, cancel_event=self._cancel,
                    paused=self._paused.is_set, on_stage=stage,
                    on_vlm_page_done=lambda done, count: progress('图片识别', done, count),
                    on_lecture_progress=lambda done, count: progress('生成讲义', done, count),
                    resume=resume, recursive=not by_folder, routes=routes, options=draft, lecture_routes=self._lecture_routes,
                )
            finally:
                if not resume:
                    self._clean_intermediate(dest, options, journal)
            if result.get('cancelled'):
                return result
            docx = result.get('out_docx') or ''
            outputs = result.get('outputs') or ([docx] if docx else [])
            if not outputs or any(not Path(path).is_file() for path in outputs):
                raise ValueError('未找到导出的讲义，请检查输出目录。')
            partial = bool(result.get('partial') or result.get('assemble_errors') or result.get('failed_questions')
                           or result.get('failed_windows') or not result.get('n_questions'))
            item = {'name':name, 'out_sub':str(dest), 'docx':str(docx), 'xlsx':result.get('out_xlsx') or '',
                    'outputs':outputs, 'failed_pages':result.get('failed_pages',0),
                    'n_pages':result.get('n_pages',journal.images), 'n_questions':result.get('n_questions',0),
                    'failed_windows':result.get('failed_windows',0), 'failed_questions':result.get('failed_questions',0),
                    'failed_items':result.get('failed_items',[]), 'partial':partial,
                    'assemble_errors':result.get('assemble_errors','')}
            completed.append(item)
            journal.images = journal.questions = 0
            journal.phase = '文件导出'
            if not partial and options.get('storage.resume', True):
                write_batch_done(dest, src, work_dir, result, completed)
            level = 'WARNING' if partial else 'SUCCESS'
            journal.log('生成讲义', '部分内容需要核对。' if partial else '讲义生成完成。', level, update='生成讲义')
            for path in outputs:
                journal.log('文件导出', f'已保存「{Path(path).name}」。', 'SUCCESS', detail=str(path))
            label = '部分完成' if partial else '批次完成'
            journal.log(label, f"{name} · 共 {item['n_questions']} 道题，用时 {round(time.monotonic()-journal.batch_started)} 秒。",
                        level, detail='\n'.join(item['failed_items']))
            self._emit({'kind':'batch_done', 'index':index, 'partial':partial})
        return {'cancelled':False}

    @staticmethod
    def _clean_intermediate(dest: Path, options: dict, journal: TaskLog) -> None:
        # 仅针对本次新建的独立批次目录，绝不清理用户选择的续跑目录。
        if options.get('storage.resume', True):
            return
        try:
            if not options.get('storage.scan',True):
                folder = dest / 'scan_pages'
                if folder.is_dir() and folder.resolve().parent == dest.resolve():
                    for file in folder.iterdir():
                        if file.suffix in ('.json','.jsonl') and file.is_file():
                            file.unlink()
                    folder.rmdir()
                (dest/'assembled_raw.txt').unlink(missing_ok=True)
            if not options.get('storage.assemble',True):
                (dest/'assembled_questions.json').unlink(missing_ok=True)
        except OSError:
            journal.log('存储','部分中间文件仍保留在输出目录，请检查访问权限。','WARNING')
