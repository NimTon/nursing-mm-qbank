"""界面主题与设置项保持一致：可选主题都要有色板、卡片示例和前端识别。"""
from __future__ import annotations

import re
from pathlib import Path

from mm_qbank.config import project_root
from mm_qbank.preferences import CHOICES

PAGE = project_root() / "docs" / "gui-prototype.html"
THEMES = set(CHOICES["general.theme"]) - {"forest", "system"}
PALETTE = re.compile(r'html\[data-theme="([a-z0-9-]+)"\]\s*\{(.*?)\}', re.S)
TOKENS = ("--canvas", "--paper", "--ink", "--muted", "--line", "--moss", "--panel", "--field",
          "--hero-ink", "--switch-on", "--brand-1", "--art-bg", "--chip-bg", "--primary", "--scroll-thumb")


def _css() -> str:
    return PAGE.read_text(encoding="utf-8")


def _palettes() -> dict[str, str]:
    return dict(PALETTE.findall(_css()))


def test_every_choice_has_palette() -> None:
    assert THEMES <= set(_palettes()), "设置里可选的主题缺少 data-theme 色板"


def test_palette_defines_core_tokens() -> None:
    for theme, block in _palettes().items():
        if theme not in THEMES:
            continue
        missing = [token for token in TOKENS if not re.search(re.escape(token) + r"\s*:", block)]
        assert not missing, f"{theme} 缺少变量 {missing}"


def test_frontend_knows_every_theme() -> None:
    match = re.search(r"const known = new Set\(\[(.*?)\]\)", _css(), re.S)
    assert match, "页面缺少主题白名单"
    known = set(re.findall(r"'([a-z0-9-]+)'", match.group(1)))
    assert THEMES <= known, "设置里可选的主题没有被前端识别"
    assert known <= set(CHOICES["general.theme"]), "前端出现了设置不接受的取值"


def test_theme_picker_has_swatches() -> None:
    match = re.search(r"const themeSwatches = \{(.*?)\n      \};", _css(), re.S)
    assert match, "设置页缺少主题卡片配色"
    keys = set(re.findall(r"^\s*'?([a-z0-9-]+)'?:\[", match.group(1), re.M))
    assert keys == set(CHOICES["general.theme"]), "主题卡片配色与设置项不一致"
