from mm_qbank.pipeline.lecture_scan_run import (
    build_window_batches,
    build_window_raw_text,
    dedup_assemble_items,
    split_raw_text_by_page,
)


def _raw(*page_lines: str) -> str:
    parts = []
    for i, body in enumerate(page_lines, start=1):
        parts.append(f"=== 页码 {i} ===")
        parts.append(body)
    return "\n".join(parts)


def test_split_raw_text_by_page() -> None:
    pages = split_raw_text_by_page(_raw("A\nB", "C", "D\nE"))
    assert [no for no, _ in pages] == ["1", "2", "3"]
    assert pages[0][1] == "A\nB"
    assert pages[2][1] == "D\nE"


def test_split_raw_text_empty_pages_skipped() -> None:
    pages = split_raw_text_by_page("=== 页码 7 ===\n\n=== 页码 8 ===\n内容")
    assert [no for no, _ in pages] == ["7", "8"]
    assert pages[0][1] == ""


def test_window_batches_slide_by_one() -> None:
    pages = split_raw_text_by_page(_raw("a", "b", "c"))
    wins = build_window_batches(pages, supplement_pages=1)
    assert [[no for no, _ in w] for _, w in wins] == [["1", "2"], ["2", "3"], ["3"]]
    # 每页都作为一次主页
    assert [i for i, _ in wins] == [0, 1, 2]


def test_window_batches_supplement_2() -> None:
    pages = split_raw_text_by_page(_raw("a", "b", "c", "d"))
    wins = build_window_batches(pages, supplement_pages=2)
    assert [[no for no, _ in w] for _, w in wins] == [
        ["1", "2", "3"],
        ["2", "3", "4"],
        ["3", "4"],
        ["4"],
    ]


def test_window_batches_single_page() -> None:
    pages = split_raw_text_by_page(_raw("only"))
    assert build_window_batches(pages, supplement_pages=1) == [(0, pages)]


def test_window_raw_text_contains_markers() -> None:
    pages = split_raw_text_by_page(_raw("a", "b"))
    text = build_window_raw_text(pages)
    assert text.count("=== 页码") == 2
    assert "a" in text and "b" in text


def test_dedup_keeps_longer_question() -> None:
    items = dedup_assemble_items(
        [
            {"题号": "1", "题目类型": "单选", "问题": "残缺"},
            {"题号": "1", "题目类型": "单选", "问题": "补全后的完整题干\nA. x\nB. y\nC. z\nD. w"},
            {"题号": "1", "题目类型": "多选", "问题": "另一题型"},
        ]
    )
    assert len(items) == 2
    assert items[0]["问题"].startswith("补全后")
    assert items[1]["题目类型"] == "多选"


def test_dedup_preserves_order() -> None:
    items = dedup_assemble_items(
        [
            {"题号": "2", "题目类型": "判断", "问题": "甲"},
            {"题号": "1", "题目类型": "单选", "问题": "乙"},
            {"题号": "2", "题目类型": "判断", "问题": "丙（更长）"},
        ]
    )
    assert [(it["题号"], it["问题"]) for it in items] == [
        ("2", "丙（更长）"),
        ("1", "乙"),
    ]