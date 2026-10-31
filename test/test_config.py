from __future__ import annotations

import os
from pathlib import Path

import pytest

from mm_qbank.config import (
    load_config,
    llm_fallback_settings,
    llm_text_settings,
    project_root,
    reload_env,
    resolve_llm_model,
    resolve_vlm_model,
    vlm_settings,
)


def test_package_version() -> None:
    from mm_qbank import __version__

    assert __version__ == "0.1.9"


def test_project_root_points_to_repo_root() -> None:
    root = project_root()
    assert (root / "configs" / "default.yaml").is_file()
    assert (root / "configs" / "版本摘要.txt").is_file()


def test_load_default_config_has_scan_refine() -> None:
    cfg = load_config(project_root() / "configs" / "default.yaml")
    assert "preprocess" in cfg
    assert "lecture_scan" in cfg
    assert "refine" in cfg
    assert "lecture_content" in cfg
    assert "web_search" in (cfg.get("refine") or {})
    assert "stream_refine" not in (cfg.get("refine") or {})


def test_vlm_settings_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("VLM_BASE_URL", "VLM_API_KEY", "VLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VLM_BASE_URL", "https://vlm.example/v1")
    monkeypatch.setenv("VLM_API_KEY", "k-vlm")
    monkeypatch.setenv("VLM_MODEL", "mm-1")
    v = vlm_settings()
    assert v["base_url"] == "https://vlm.example/v1"
    assert v["api_key"] == "k-vlm"
    assert v["mm_model"] == "mm-1"


def test_vlm_settings_default_mm_model(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("VLM_BASE_URL", "VLM_API_KEY", "VLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VLM_API_KEY", "x")
    v = vlm_settings()
    assert v["mm_model"] == "gpt-4o"


def test_llm_text_settings_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "k-llm")
    monkeypatch.setenv("LLM_MODEL", "text-1")
    t = llm_text_settings()
    assert t["base_url"] == "https://llm.example/v1"
    assert t["api_key"] == "k-llm"
    assert t["text_model"] == "text-1"


def test_llm_fallback_settings_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSEMBLE_FALLBACK_BASE_URL", "https://backup.example/v1")
    monkeypatch.setenv("ASSEMBLE_FALLBACK_API_KEY", "k-backup")
    monkeypatch.setenv("ASSEMBLE_FALLBACK_MODEL", "backup-1")
    settings = llm_fallback_settings()
    assert settings == {
        "base_url": "https://backup.example/v1",
        "api_key": "k-backup",
        "text_model": "backup-1",
    }


def test_resolve_vlm_model_prefers_env_over_yaml(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VLM_MODEL", "from-env")
    cfg = {"lecture_scan": {"vlm": {"model": "from-yaml"}}}
    assert resolve_vlm_model(cfg) == "from-env"


def test_resolve_llm_model_yaml_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_MODEL", raising=False)
    cfg = {"refine": {"model": "qwen3-max"}}
    assert resolve_llm_model(cfg) == "qwen3-max"


def test_reload_env_overrides_existing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """修改 .env 后 reload_env 应覆盖进程里已存在的旧值（无需重启）。"""
    env_file = tmp_path / ".env"
    env_file.write_text("MM_QBANK_RELOAD_TEST=first\n", encoding="utf-8")
    monkeypatch.setattr("mm_qbank.config.project_root", lambda: tmp_path)
    monkeypatch.setenv("MM_QBANK_RELOAD_TEST", "stale")
    reload_env()
    assert os.environ["MM_QBANK_RELOAD_TEST"] == "first"
    env_file.write_text("MM_QBANK_RELOAD_TEST=second\n", encoding="utf-8")
    reload_env()
    assert os.environ["MM_QBANK_RELOAD_TEST"] == "second"


def test_load_config_rereads_yaml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """load_config 每次调用都重新读取 yaml，改完无需重启。"""
    monkeypatch.setattr("mm_qbank.config.project_root", lambda: tmp_path)
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text("refine:\n  max_workers: 1\n", encoding="utf-8")
    assert load_config(cfg_file)["refine"]["max_workers"] == 1
    cfg_file.write_text("refine:\n  max_workers: 9\n", encoding="utf-8")
    assert load_config(cfg_file)["refine"]["max_workers"] == 9

