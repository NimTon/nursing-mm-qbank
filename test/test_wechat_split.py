from __future__ import annotations

from pathlib import Path

from mm_qbank.wechat_split import (
    DEFAULT_MARKER_RE,
    apply_split,
    chapter_folder,
    is_recall_message,
    name_key,
    parse_chat_events,
    plan_split,
    summary_lines,
)

CHAT = """神童小敏敏
2026年12月13日 18:16
[图片] 微信图片_20261213181651_1967.dat

神童小敏敏
2026年12月13日 18:16
[图片] 微信图片_20261213181652_1968.dat

神童小敏敏
2026年12月13日 18:16
内科8

神童小敏敏
2026年12月13日 18:18
[图片] 微信图片_20261213181801_1971.dat

神童小敏敏
2026年12月13日 18:18
收到

神童小敏敏
2026年12月13日 18:19
内科9
"""

OTHER_MEMBERS_CHAT = """神童小敏敏
2026年12月13日 18:16
[图片] 微信图片_20261213181651_1967.dat

同学乙
2026年12月13日 18:17
内科7

神童小敏敏
2026年12月13日 18:17
神童小敏敏撤回了一条消息

神童小敏敏
2026年12月13日 18:18
内科8
"""


def _touch(d: Path, *names: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / n).write_bytes(b"x")


def test_name_key_normalizes_exported_suffix() -> None:
    assert name_key("微信图片_20261213181651_1967.dat") == "20261213181651_1967"
    assert name_key("微信图片_20261213181651_1967_13.png") == "20261213181651_1967"


def test_parse_chat_events_marks_images_and_chapters() -> None:
    import re

    events = parse_chat_events(CHAT, re.compile(DEFAULT_MARKER_RE))
    kinds = [e["kind"] for e in events]
    assert kinds.count("image") == 3
    assert [e["text"] for e in events if e["kind"] == "marker"] == ["内科8", "内科9"]
    # 「收到」不含数字，不能当章节
    assert "收到" not in [e["text"] for e in events if e["kind"] == "marker"]


def test_parse_chat_events_ignores_other_members_and_recalls() -> None:
    import re

    events = parse_chat_events(OTHER_MEMBERS_CHAT, re.compile(DEFAULT_MARKER_RE))
    # 同学乙没发过图片，他发的「内科7」不能成为章节；撤回提示整条丢弃。
    assert [e["text"] for e in events if e["kind"] == "marker"] == ["内科8"]
    assert all(e["sender"] == "神童小敏敏" for e in events)


def test_parse_chat_events_ignores_recall_even_with_loose_rule() -> None:
    import re

    # 自定义规则很宽时，撤回提示也不能被当成章节消息。
    events = parse_chat_events(OTHER_MEMBERS_CHAT, re.compile(r"^.{1,20}$"))
    assert [e["text"] for e in events if e["kind"] == "marker"] == ["内科8"]
    assert not any("撤回" in e.get("text", "") for e in events)


def test_recall_message_detection() -> None:
    assert is_recall_message("神童小敏敏撤回了一条消息")
    assert is_recall_message("你撤回了一条消息。")
    assert is_recall_message("消息已撤回")
    assert not is_recall_message("撤回了一条消息的截图，看看")
    assert not is_recall_message("内科8")


def test_chapter_folder_rules() -> None:
    assert chapter_folder("内科8") == "8"
    assert chapter_folder("第8章") == "8"
    assert chapter_folder("内科 9", "number") == "9"
    assert chapter_folder("内科8", "text") == "内科8"
    assert chapter_folder("") == "未归类"


def test_plan_split_groups_by_following_chapter(tmp_path: Path) -> None:
    _touch(
        tmp_path,
        "微信图片_20261213181651_1967_13.png",
        "微信图片_20261213181652_1968_13.png",
        "微信图片_20261213181801_1971_13.png",
    )
    plan = plan_split(CHAT, tmp_path)
    assert plan.n_images == 3
    assert plan.n_markers == 2
    assert [g.folder_name for g in plan.groups] == ["8", "9"]
    assert [len(g.found) for g in plan.groups] == [2, 1]
    assert plan.total_missing == 0
    assert plan.unused == []
    assert any("内科8" in line for line in summary_lines(plan))


def test_plan_split_ignores_other_members_and_recalls(tmp_path: Path) -> None:
    _touch(tmp_path, "微信图片_20261213181651_1967_13.png")
    plan = plan_split(OTHER_MEMBERS_CHAT, tmp_path)
    assert plan.n_markers == 1
    assert [g.folder_name for g in plan.groups] == ["8"]
    assert [i.name for i in plan.groups[0].images] == ["微信图片_20261213181651_1967.dat"]
    assert plan.total_found == 1 and plan.total_missing == 0 and plan.unused == []


def test_plan_split_reports_missing_and_unused(tmp_path: Path) -> None:
    _touch(
        tmp_path,
        "微信图片_20261213181651_1967_13.png",
        "微信图片_20261213190000_1999_13.png",
    )
    plan = plan_split(CHAT, tmp_path)
    assert plan.total_found == 1
    assert plan.total_missing == 2
    assert [p.name for p in plan.unused] == ["微信图片_20261213190000_1999_13.png"]


def test_plan_split_falls_back_to_order_when_names_unknown(tmp_path: Path) -> None:
    _touch(tmp_path, "a.png", "b.png", "c.png")
    plan = plan_split(CHAT, tmp_path)
    assert plan.order_mode is True
    assert [len(g.found) for g in plan.groups] == [2, 1]


def test_apply_split_moves_into_chapter_folders(tmp_path: Path) -> None:
    _touch(
        tmp_path,
        "微信图片_20261213181651_1967_13.png",
        "微信图片_20261213181652_1968_13.png",
        "微信图片_20261213181801_1971_13.png",
    )
    plan = plan_split(CHAT, tmp_path)
    moved, failed = apply_split(plan)
    assert (moved, failed) == (3, [])
    assert (tmp_path / "8" / "微信图片_20261213181651_1967_13.png").is_file()
    assert len(list((tmp_path / "8").iterdir())) == 2
    assert len(list((tmp_path / "9").iterdir())) == 1


def test_apply_split_keeps_existing_files(tmp_path: Path) -> None:
    _touch(tmp_path, "微信图片_20261213181651_1967_13.png")
    (tmp_path / "8").mkdir()
    (tmp_path / "8" / "微信图片_20261213181651_1967_13.png").write_bytes(b"old")
    plan = plan_split(CHAT, tmp_path)
    moved, failed = apply_split(plan)
    assert moved == 1
    assert failed == []
    assert (tmp_path / "8" / "微信图片_20261213181651_1967_13_2.png").is_file()
    assert (tmp_path / "8" / "微信图片_20261213181651_1967_13.png").read_bytes() == b"old"
