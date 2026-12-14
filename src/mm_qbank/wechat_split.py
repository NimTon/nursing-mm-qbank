"""微信聊天记录 → 图片按章节分文件夹（GUI「一键分章」的后端，纯标准库）。

原理
----
在微信里框选若干消息并「复制」，得到的文本中图片以这样的形式按顺序出现::

    神童小敏敏
    2026年12月13日 18:16
    [图片] 微信图片_20261213181651_1967.dat

而从微信拖出来的图片，文件名里保留着同样的 ``微信图片_<14位时间>_<序号>``
（通常还会多一个 ``_13`` 之类的后缀）。两边用「时间_序号」配对即可，
**不需要解密任何微信数据**。

分组规则：一段图片后面紧跟的那条「章节消息」（例如 ``内科8``）就是这组图片的归属；
末尾没有章节消息的图片归入「未归类」。

只采用**发过图片的人**的消息：群聊里其他人发的闲聊常带数字，会被误判成章节消息。
「某某撤回了一条消息」这类提示整条忽略，不参与配对。
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

IMG_TAG = "[图片]"
NAME_RE = re.compile(r"微信图片_(\d{14})_(\d+)")
TIME_RE = re.compile(
    r"^\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*\d{1,2}:\d{2}"
    r"|^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}"
)
# 撤回提示：整条消息只有撤回通知时忽略。
RECALL_RE = re.compile(r"[^\n]{0,40}?(?:撤回了一条消息|消息已撤回)[。.!！]?")
# 12 个字符以内、且包含数字的短消息视为章节消息（内科8 / 第8章 / 内科 9 / 8）。
# 「好的」「收到」等不含数字的闲聊不会被误判。
DEFAULT_MARKER_RE = r"^(?=.*\d).{1,12}$"
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')
UNSORTED_DIR = "未归类"


@dataclass
class SplitImage:
    """聊天记录里的一张图片占位。"""

    name: str
    path: Path | None = None


@dataclass
class SplitGroup:
    """一组图片 + 它们的章节消息。"""

    chapter: str
    folder_name: str
    images: list[SplitImage] = field(default_factory=list)

    @property
    def found(self) -> list[SplitImage]:
        return [i for i in self.images if i.path is not None]

    @property
    def missing(self) -> list[SplitImage]:
        return [i for i in self.images if i.path is None]


@dataclass
class SplitPlan:
    """分章方案（只算不动文件）。"""

    src_dir: Path
    groups: list[SplitGroup] = field(default_factory=list)
    unused: list[Path] = field(default_factory=list)
    n_images: int = 0
    n_markers: int = 0
    order_mode: bool = False

    @property
    def n_groups(self) -> int:
        return len(self.groups)

    @property
    def total_found(self) -> int:
        return sum(len(g.found) for g in self.groups)

    @property
    def total_missing(self) -> int:
        return sum(len(g.missing) for g in self.groups)


def sanitize_name(name: str) -> str:
    """把章节文字变成安全的文件夹名。"""
    cleaned = _BAD_CHARS.sub("_", (name or "").strip()).strip(" .")
    return cleaned or "未命名"


def chapter_folder(chapter: str, rule: str = "number") -> str:
    """章节消息 → 子文件夹名。``number`` 取最后一个数字，``text`` 用原文。"""
    if not chapter:
        return UNSORTED_DIR
    if rule == "text":
        return sanitize_name(chapter)
    nums = re.findall(r"\d+", chapter)
    return str(int(nums[-1])) if nums else sanitize_name(chapter)


def name_key(name: str) -> str:
    """文件名 → 配对键（时间_序号）；对不上则退回 stem。"""
    stem = Path(name).stem
    m = NAME_RE.search(stem)
    return f"{m.group(1)}_{m.group(2)}" if m else "stem:" + stem


def is_recall_message(content: str) -> bool:
    """整条消息只是「某某撤回了一条消息」这类提示时返回 True。"""
    return bool(RECALL_RE.fullmatch((content or "").strip()))


def _emit_message(lines: list[str], events: list[dict], marker_re: re.Pattern) -> None:
    body = lines
    sender = ""
    if len(lines) >= 2 and TIME_RE.match(lines[1]):
        sender = lines[0].strip()
        body = lines[2:]
    content = "\n".join(body).strip()
    if not content or is_recall_message(content):
        return
    if content.startswith(IMG_TAG):
        events.append({"kind": "image", "name": content[len(IMG_TAG) :].strip(), "sender": sender})
    elif content.startswith("["):
        events.append({"kind": "other", "text": content.splitlines()[0], "sender": sender})
    elif len(body) == 1 and marker_re.match(content):
        events.append({"kind": "marker", "text": content, "sender": sender})
    else:
        events.append({"kind": "text", "text": content.splitlines()[0], "sender": sender})


def _drop_other_members(events: list[dict]) -> list[dict]:
    """只保留发过图片的人的消息，其他人发的整段忽略。

    没有可识别的图片发送者（例如记录里没有昵称行）时保持原样，
    避免把整段聊天当成「别人」丢掉。
    """
    senders = {e["sender"] for e in events if e["kind"] == "image" and e.get("sender")}
    if not senders:
        return events
    return [
        e for e in events
        if e["kind"] == "image" or not e.get("sender") or e["sender"] in senders
    ]


def parse_chat_events(text: str, marker_re: re.Pattern) -> list[dict]:
    """按行扫描聊天记录，产出 image / marker / text / other 事件序列。

    同时兼容「消息之间有空行」和「只靠 发送者 + 时间 两行分隔」两种复制格式。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    events: list[dict] = []
    cur: list[str] = []

    def flush() -> None:
        nonlocal cur
        if cur:
            _emit_message(cur, events, marker_re)
        cur = []

    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            flush()
            continue
        # 已在一条完整消息里又碰到「时间行」：上一行其实是下一条消息的发送者
        if TIME_RE.match(line) and len(cur) >= 2:
            sender = cur.pop()
            flush()
            cur.append(sender)
            cur.append(line)
            continue
        cur.append(line)
    flush()
    return _drop_other_members(events)


def _list_files(src_dir: Path, recursive: bool) -> list[Path]:
    if not src_dir.is_dir():
        return []
    it = src_dir.rglob("*") if recursive else src_dir.iterdir()
    return sorted(p for p in it if p.is_file())


def plan_split(
    chat_text: str,
    src_dir: Path,
    *,
    dir_rule: str = "number",
    marker_regex: str | None = None,
    recursive: bool = False,
    images_only: bool = False,
) -> SplitPlan:
    """解析聊天记录并扫描 ``src_dir``，给出分章方案（不移动文件）。"""
    marker_re = re.compile(marker_regex or DEFAULT_MARKER_RE)
    src_dir = Path(src_dir)
    events = parse_chat_events(chat_text, marker_re)

    pending: list[SplitImage] = []
    groups: list[SplitGroup] = []
    n_markers = 0
    for ev in events:
        if ev["kind"] == "image":
            pending.append(SplitImage(name=str(ev.get("name") or "")))
        elif ev["kind"] == "marker":
            n_markers += 1
            if pending:
                groups.append(
                    SplitGroup(
                        chapter=str(ev["text"]),
                        folder_name=chapter_folder(str(ev["text"]), dir_rule),
                        images=pending,
                    )
                )
                pending = []
    if pending:
        groups.append(SplitGroup(chapter="", folder_name=UNSORTED_DIR, images=pending))

    files = _list_files(src_dir, recursive)
    if images_only:
        files = [p for p in files if p.suffix.lower() in {'.png', '.jpg', '.jpeg', '.bmp', '.webp'}]
    index: dict[str, Path] = {}
    for p in files:
        index.setdefault(name_key(p.name), p)

    plan = SplitPlan(src_dir=src_dir, groups=groups, n_markers=n_markers)
    plan.n_images = sum(len(g.images) for g in groups)

    hits = sum(1 for g in groups for img in g.images if name_key(img.name) in index)
    if hits == 0 and plan.n_images and len(files) == plan.n_images:
        # 文件名完全对不上，但数量一致：退回「按时间顺序一一对应」
        plan.order_mode = True
        ordered = sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.stat().st_ctime_ns, p.name))
        used: set[Path] = set()
        for img, path in zip((i for g in groups for i in g.images), ordered):
            img.path = path
            used.add(path)
        plan.unused = [p for p in files if p not in used]
        return plan

    for g in groups:
        for img in g.images:
            path = index.get(name_key(img.name))
            if path is None:
                path = index.get("stem:" + Path(img.name).stem)
            img.path = path
    used_set = {img.path for g in groups for img in g.images if img.path is not None}
    plan.unused = [p for p in files if p not in used_set]
    return plan


def apply_split(plan: SplitPlan, *, copy: bool = False) -> tuple[int, list[tuple[Path, str]]]:
    """按方案把图片移进 ``src_dir/<章节>/``。返回 (成功数, [(路径, 错误)])。"""
    moved = 0
    failed: list[tuple[Path, str]] = []
    for g in plan.groups:
        if not g.found:
            continue
        folder = plan.src_dir / g.folder_name
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            for img in g.found:
                failed.append((img.path, str(exc)))  # type: ignore[arg-type]
            continue
        for img in g.found:
            assert img.path is not None
            target = folder / img.path.name
            n = 2
            while target.exists():
                target = folder / f"{img.path.stem}_{n}{img.path.suffix}"
                n += 1
            try:
                if copy:
                    shutil.copy2(img.path, target)
                else:
                    shutil.move(str(img.path), str(target))
                moved += 1
            except OSError as exc:
                failed.append((img.path, str(exc)))
    return moved, failed


def summary_lines(plan: SplitPlan, *, limit: int = 15) -> list[str]:
    """给 GUI 用的方案摘要。"""
    lines = [
        f"{plan.n_images} 张图片 / {plan.n_markers} 条章节消息 → {plan.n_groups} 组",
    ]
    if plan.order_mode:
        lines.append("（文件名对不上，已按时间顺序对应）")
    lines.append("")
    for g in plan.groups[:limit]:
        label = g.chapter or "（末尾无章节消息）"
        tail = f"  缺 {len(g.missing)}" if g.missing else ""
        lines.append(f"「{label}」 → {g.folder_name}\\  {len(g.found)}/{len(g.images)} 张{tail}")
    if plan.n_groups > limit:
        lines.append(f"…… 另外 {plan.n_groups - limit} 组")
    lines.append("")
    lines.append(f"可移动 {plan.total_found} 张；缺 {plan.total_missing} 张；未使用 {len(plan.unused)} 个文件")
    return lines
