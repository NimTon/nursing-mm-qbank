"""单次任务的用户日志与 UTF-8 诊断记录。进度条事件与文字日志独立。"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TextIO

from mm_qbank.config import ModelRoutes


_AUTH = re.compile(r'''(?i)(?:\b(?:authorization|api[_ -]?key|access_token|x-api-key|password)\b["']?\s*[:=]\s*["']?(?:bearer\s+)?|\bbearer\s+)[^\s,"';&}]+''')
_TOKEN = re.compile(r'(?i)\b(?:oc_sk_|sk-)[\w.-]+')


def redact(value: object, keys: tuple[str, ...] = ()) -> str:
    text = str(value)
    for key in keys:
        if key:
            text = text.replace(key, '[已隐藏]')
    return _TOKEN.sub('[已隐藏]', _AUTH.sub('[认证信息已隐藏]', text))


def explain(error: object) -> str:
    raw = str(error).lower()
    if '主备模型均失败' in raw:
        return '主用和备用模型均调用失败，请检查配置与额度。'
    code = getattr(error, 'status_code', None)
    if not code:
        hit = re.search(r'(?:http(?:/\d\.\d)?|status(?: code)?|error code|错误码)[:= ]+(\d{3})\b', raw)
        code = int(hit[1]) if hit else None
    if code in (401, 403, 404, 402, 429):
        return {401:'密钥无效，请检查提供商的 API Key。', 403:'无访问权限，请检查模型授权。',
                404:'未找到服务或模型，请核对地址和模型 ID。', 402:'余额或可用额度不足。',
                429:'请求受限，请检查调用频率和可用额度。'}[code]
    if code and str(code).startswith('5'):
        return f'模型服务暂时异常（HTTP {code}）。'
    if 'timeout' in raw or 'timed out' in raw or '超时' in raw or isinstance(error, TimeoutError):
        return '模型请求超时。'
    if 'connection' in raw or 'connecterror' in raw or isinstance(error, ConnectionError):
        return '无法连接模型服务，请检查网络和地址。'
    if 'image' in raw and ('not support' in raw or 'unsupported' in raw):
        return '模型不支持图片输入，请检查模型能力设置。'
    if isinstance(error, PermissionError) or 'permission denied' in raw:
        return '文件被占用或没有写入权限，请关闭相关文件并检查目录权限。'
    if 'cannot identify image' in raw or '无法读取图片' in raw:
        return '图片无法读取，请检查文件是否损坏。'
    if 'json' in raw:
        return '模型返回格式异常。'
    if isinstance(error, FileNotFoundError):
        return '未找到所需文件，请检查文件路径。'
    if isinstance(error, (ValueError, RuntimeError)) and re.match(r'^[\u4e00-\u9fff]', str(error)):
        return str(error).splitlines()[0][:100]
    return '处理异常，请展开查看详情。'


class TaskLog(logging.Handler):
    """接收管线技术记录；界面仅展示阶段变化、里程碑和需要处理的异常。"""

    def __init__(self, emit: Callable[[dict[str, Any]], None], routes: ModelRoutes | None, options: dict | None = None):
        super().__init__(logging.INFO)
        self.options = options or {}
        self.interval = self.options.get('logs.seconds',30)
        self.send = emit
        self.keys = tuple(sorted({r.api_key for r in (*routes.llm, *routes.vlm)
                                 if r.api_key and r.api_key != 'local'}, key=len, reverse=True)) if routes else ()
        self.run_id = uuid.uuid4().hex
        self.started = self.batch_started = time.monotonic()
        self.stream: TextIO | None = None
        self.path: Path | None = None
        self.phase = '任务'
        self.batch = 0
        self.total = 0
        self.retries = self.switches = 0
        self.images = self.questions = 0
        self.issues: dict[tuple, tuple[str, int]] = {}
        self._progress: dict[str, tuple[int, float]] = {}
        self._current: tuple[str, int, str] | None = None
        self._done = False

    def begin(self, out: Path, total: int, images: int, resume: bool) -> None:
        self.total = total
        path = out / f'处理日志_{datetime.now():%Y%m%d_%H%M%S}_{self.run_id[:6]}.txt'
        if self.options.get('logs.save',True):
            try:
                self.stream = path.open('x', encoding='utf-8')
                self.path = path
                self.stream.write(f'护理题库任务日志 {self.run_id}\n')
            except OSError:
                self.log('日志', '无法写入本次历史日志，界面仍可查看和导出。', 'WARNING')
        days = self.options.get('logs.days',0)
        if days:
            self._expire(out if resume else out.parent, days)
        message = '检测到中间产物，开始断点续跑。' if resume else f'开始处理，共 {total} 批、{images} 张图片。'
        self.log('任务', message, detail=f'输出目录：{out}')

    def _expire(self, root: Path, days: int) -> None:
        """只清理同一输出位置内，本程序签名和文件名均吻合的历史记录。"""
        threshold = time.time() - days*86400
        for pattern in ('处理日志_*.txt', '*/处理日志_*.txt'):
            for file in root.glob(pattern):
                match = re.fullmatch(r'处理日志_\d{8}_\d{6}_([a-f0-9]{6})\.txt',file.name)
                try:
                    if (not match or file.is_symlink() or not file.resolve().is_relative_to(root.resolve())
                            or not file.is_file() or file.stat().st_mtime >= threshold):
                        continue
                    with file.open('rb') as stream:
                        first = stream.readline(100).decode('utf-8',errors='replace').strip()
                    if re.fullmatch(r'护理题库任务日志 '+match[1]+r'[a-f0-9]{26}',first):
                        file.unlink()
                except OSError:
                    self.log('日志','部分过期记录无法清理。','WARNING',merge='expiry')

    def _write(self, at: float, level: str, phase: str, text: str) -> None:
        if not self.stream:
            return
        try:
            batch = f'{self.batch:02}/{self.total:02}' if self.batch else '—'
            self.stream.write(f'{datetime.fromtimestamp(at):%Y-%m-%d %H:%M:%S}  {level:<7}  {batch}  {phase}  {text}\n')
            self.stream.flush()
        except OSError:
            try:
                self.stream.close()
            except OSError:
                pass
            self.stream = None
            self.path = None
            self.log('日志', '写入历史日志失败，请检查磁盘空间。', 'WARNING')

    def log(self, phase: str, text: str, level: str = 'INFO', *, detail: str = '',
            update: str = '', merge: str = '', at: float | None = None, summary: dict | None = None) -> None:
        with self.lock:
            if self._done:
                return
            now = at or time.time()
            text, detail = redact(text, self.keys), redact(detail, self.keys)
            count = 1
            if merge and self.options.get('logs.merge',True):
                group = (self.batch, self.phase, level, merge)
                update, previous = self.issues.get(group, (f'issue-{len(self.issues)}', 0))
                count = previous + 1
                self.issues[group] = (update, count)
            event = dict(kind='log', time=now, level=level, phase=phase, batch=self.batch,
                         batches=self.total, text=text, detail=detail, count=count)
            if update:
                event['update_id'] = f'{self.run_id}:{self.batch}:{update}'
            if summary:
                event['summary'] = summary
            self._write(now, level, phase, text + ('  ' + detail if detail else ''))
            self.send(event)

    def start_stage(self, phase: str, total: int, unit: str, message: str) -> None:
        with self.lock:
            self.phase = phase
            self._current = (phase, total, unit)
            self._progress[phase] = (0, time.monotonic())
            self.log(phase, message, update=phase)

    def heartbeat(self) -> None:
        """在长耗时请求之间也提供状态，不依赖模型返回才触发。"""
        with self.lock:
            if not self._current or self._done or self._current[0] != self.phase:
                return
            phase, total, unit = self._current
            done, last = self._progress[phase]
            now = time.monotonic()
            if now - last >= self.interval and done < total:
                self.log(phase, f'已处理 {done}/{total} {unit}，正在等待响应。', update=phase)
                self._progress[phase] = (done, now)

    def emit(self, record: logging.LogRecord) -> None:
        if self._done:
            return
        detail = redact(record.getMessage(), self.keys)
        if record.levelno < logging.WARNING:
            self._write(record.created, record.levelname, record.name, detail)
            if 'JSON 修复成功' in detail:
                self.log(self.phase, '模型返回格式已自动修复。', 'SUCCESS', merge='repair-ok', at=record.created)
            return
        level = 'ERROR' if record.levelno >= logging.ERROR else 'WARNING'
        phase = self.phase
        if hasattr(record, 'retry_info'):
            self.retries += 1
            model, attempt, tries, exc = record.retry_info
            reason = explain(exc)
            message = f'{model} {reason}正在重试（第 {attempt}/{tries} 次尝试）。'
            merge = f'retry:{model}:{reason}'
        elif hasattr(record, 'switch_info'):
            self.switches += 1
            old, new, exc = record.switch_info
            phase, merge = '模型切换', ''
            message = f'{old} {explain(exc)}切换至 {new}。'
        elif '已保留其余题目' in detail:
            self._write(record.created, level, record.name, detail)
            return
        elif '尝试调用 LLM 修复' in detail:
            message = '返回格式异常，正在自动修复。'
            merge = 'repair'
        elif '修复仍失败' in detail or '返回条数' in detail:
            message = '部分题目的讲义内容不完整，请核对导出文件。'
            merge = 'incomplete'
        elif '压缩为 JPEG' in detail:
            message, merge = '图片过大，已自动压缩后识别。', 'compress'
        else:
            message = explain(detail)
            if record.msg == '第 %s 题生成讲义失败：%s' and message.startswith('处理异常'):
                message = '讲义生成失败，请查看题号及失败原因。'
            elif str(record.msg).startswith('assemble 窗口') and message.startswith('处理异常'):
                message = '部分页面拆题失败，请展开查看详情。'
            if message == '处理异常，请展开查看详情。' and level == 'WARNING':
                message = '处理时出现警告，请展开查看详情。'
            merge = f'{record.msg}:{message}'
        self.log(phase, message, level, detail=detail, at=record.created, merge=merge)

    def start_batch(self, batch: int, name: str, images: int, model: str, resume: bool) -> None:
        with self.lock:
            self._current = None
            self.batch = batch
            self.batch_started = time.monotonic()
            self.phase = '图片识别'
            self.images = self.questions = 0
            self._progress.clear()
        self.log('分批处理', f'开始处理「{name}」。')
        if not resume:
            self.start_stage(self.phase, images, '张', f'开始识别 {images} 张图片。' + (f'  模型：{model}' if model else ''))

    def progress(self, phase: str, done: int, total: int, unit: str) -> bool:
        with self.lock:
            previous, last = self._progress.get(phase, (0, self.batch_started))
            if done <= previous:
                return False
            if phase == '图片识别':
                self.images = done
            now = time.monotonic()
            step = self.options.get('logs.questions' if phase=='生成讲义' else 'logs.images',10)
            if done < total and (done % step == 0 or now - last >= self.interval):
                self.log(phase, f'已处理 {done}/{total} {unit}。', update=phase)
                last = now
            self._progress[phase] = (done, last)
            return True

    def finish(self, result: dict, error: Exception | None, completed: list[dict], out: Path | None) -> dict:
        with self.lock:
            cancelled = bool(result.get('cancelled'))
            failed_items = [f"{item['name']} · {s}" for item in completed for s in item.get('failed_items', [])]
            failed_items.extend(result.get('failed_items', []))
            if error:
                failed_items.append(f'第 {self.batch} 批 · {self.phase}' if self.batch else '启动任务')
            partial = any(item.get('partial') or item.get('assemble_errors') for item in completed)
            elapsed = round(time.monotonic() - self.started)
            summary = dict(run_id=self.run_id, completed=len(completed), batches=self.total,
                           images=sum(item.get('n_pages', 0) for item in completed) + result.get('n_pages', self.images),
                           questions=sum(item.get('n_questions', 0) for item in completed) + result.get('n_questions', self.questions),
                           documents=sum(bool(item.get('outputs') or item.get('docx')) for item in completed), retries=self.retries,
                           failed_pages=sum(i.get('failed_pages',0) for i in completed)+result.get('failed_pages',0),
                           switches=self.switches, failed_questions=sum(i.get('failed_questions', 0) for i in completed) + result.get('failed_questions', 0),
                           failed_windows=sum(i.get('failed_windows', 0) for i in completed) + result.get('failed_windows', 0),
                           failed_items=[redact(s,self.keys) for s in failed_items], elapsed=elapsed,
                           out_dir=str(out or ''), log_file=str(self.path or ''))
            self.batch = 0
            if error:
                title, level = '任务失败', 'ERROR'
            elif cancelled:
                title, level = '已结束', 'STOP'
            elif partial:
                title, level = '部分完成', 'WARNING'
            else:
                title, level = '全部完成', 'SUCCESS'
            message = title + ('，请展开核对失败项。' if partial and not error and not cancelled else '')
            self.log('任务汇总', message, level, summary=summary)
            self._write(time.time(), level, '统计', redact(json.dumps(summary, ensure_ascii=False), self.keys))
            self._done = True
            if self.stream:
                try:
                    self.stream.close()
                except OSError:
                    self.send(dict(kind='log', level='WARNING', time=time.time(), phase='日志', text='日志文件关闭失败，请核对磁盘空间。'))
            return summary
