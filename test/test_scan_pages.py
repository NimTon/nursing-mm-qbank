from __future__ import annotations

from pathlib import Path

from mm_qbank.pipeline.scan_pages import list_input_images


def test_list_input_images_recursive_flag(tmp_path: Path) -> None:
    (tmp_path / "a.png").write_bytes(b"x")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.png").write_bytes(b"x")

    assert [p.name for p in list_input_images(tmp_path)] == ["a.png", "b.png"]
    assert [p.name for p in list_input_images(tmp_path, recursive=False)] == ["a.png"]


def test_list_input_images_ignores_non_images(tmp_path: Path) -> None:
    (tmp_path / "a.png").write_bytes(b"x")
    (tmp_path / "note.txt").write_text("x", encoding="utf-8")
    assert [p.name for p in list_input_images(tmp_path)] == ["a.png"]
