from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv


def project_root() -> Path:
    # 开发态：src/mm_qbank/config.py → 项目根为 parents[2]
    # 打包态（PyInstaller）：__file__ 位于临时解压目录；以 exe 所在目录作为“项目根”（旁置 configs/ 与 .env）
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def reload_env() -> None:
    """重新读取项目根 ``.env`` 并**覆盖**已存在的环境变量。

    ``python-dotenv`` 默认不覆盖进程里已有的变量，这会导致运行中修改 ``.env``
    后旧值一直残留、必须重启才生效。这里显式 ``override=True``，便于 GUI / 流水线
    在每次运行前实时读取最新的 ``.env``。
    """
    load_dotenv(project_root() / ".env", override=True)


def vlm_settings() -> dict[str, str | None]:
    """
    多模态 VLM 网关：``VLM_BASE_URL``、``VLM_API_KEY``、``VLM_MODEL``（未设模型时默认 ``gpt-4o``）。
    """
    b = (os.getenv("VLM_BASE_URL") or "").strip()
    k = (os.getenv("VLM_API_KEY") or "").strip()
    mm = (os.getenv("VLM_MODEL") or "").strip() or "gpt-4o"
    return {
        "api_key": k or None,
        "base_url": b or None,
        "mm_model": mm,
    }


def llm_text_settings() -> dict[str, str | None]:
    """
    纯文本 LLM：``LLM_BASE_URL``、``LLM_API_KEY``、``LLM_MODEL``（未设模型时默认 ``gpt-4o-mini``）。

    用于 llm-compose、vlm-refine、xlsx-lecture-tips、xlsx-lecture-content。
    """
    b = (os.getenv("LLM_BASE_URL") or "").strip()
    k = (os.getenv("LLM_API_KEY") or "").strip()
    m = (os.getenv("LLM_MODEL") or "").strip() or "gpt-4o-mini"
    return {
        "api_key": k or None,
        "base_url": b or None,
        "text_model": m,
    }


def llm_fallback_settings() -> dict[str, str | None]:
    """assemble 失败时使用的可选备用纯文本 LLM。"""
    b = (os.getenv("ASSEMBLE_FALLBACK_BASE_URL") or "").strip()
    k = (os.getenv("ASSEMBLE_FALLBACK_API_KEY") or "").strip()
    m = (os.getenv("ASSEMBLE_FALLBACK_MODEL") or "").strip()
    return {
        "api_key": k or None,
        "base_url": b or None,
        "text_model": m or None,
    }


def llm_text_fallback_settings(*, second: bool = False) -> dict[str, str | None]:
    """读取纯文本备用 LLM，第一套兼容旧的 ``ASSEMBLE_FALLBACK_*``。"""
    prefixes = ("LLM_FALLBACK_2",) if second else ("LLM_FALLBACK", "ASSEMBLE_FALLBACK")
    for prefix in prefixes:
        k = (os.getenv(f"{prefix}_API_KEY") or "").strip()
        m = (os.getenv(f"{prefix}_MODEL") or "").strip()
        if k and m:
            b = (os.getenv(f"{prefix}_BASE_URL") or "").strip()
            return {"api_key": k, "base_url": b or None, "text_model": m}
    return {"api_key": None, "base_url": None, "text_model": None}


def vlm_fallback_settings(*, second: bool = False) -> dict[str, str | None]:
    """读取逐页识别使用的备用多模态 VLM。"""
    prefix = "VLM_FALLBACK_2" if second else "VLM_FALLBACK"
    b = (os.getenv(f"{prefix}_BASE_URL") or "").strip()
    k = (os.getenv(f"{prefix}_API_KEY") or "").strip()
    m = (os.getenv(f"{prefix}_MODEL") or "").strip()
    return {
        "api_key": k or None,
        "base_url": b or None,
        "mm_model": m or None,
    }


def _env_choice(name: str, default: str) -> str:
    v = (os.getenv(name) or "").strip().lower()
    return v or default


def llm_reasoning_effort() -> str:
    """
    纯文本调用的思考档位：``LLM_REASONING_EFFORT``，默认 ``max``。

    取值 ``off``/``none``/``0`` 表示不传该参数（关闭思考档位控制）。
    """
    return _env_choice("LLM_REASONING_EFFORT", "max")


def vlm_reasoning_effort() -> str:
    """多模态调用的思考档位：``VLM_REASONING_EFFORT``，默认 ``max``。"""
    return _env_choice("VLM_REASONING_EFFORT", "max")


def _yaml_model(cfg: dict[str, Any], *paths: tuple[str, ...]) -> str:
    for path in paths:
        node: Any = cfg
        for key in path:
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(key)
        if node is not None and str(node).strip() and str(node).strip().lower() != "null":
            return str(node).strip()
    return ""


def resolve_vlm_model(cfg: dict[str, Any], *, override: str | None = None) -> str:
    """模型优先级：CLI 覆盖 > .env ``VLM_MODEL`` > yaml（兼容旧配置）> 默认 ``gpt-4o``。"""
    if (override or "").strip():
        return override.strip()
    explicit = (os.getenv("VLM_MODEL") or "").strip()
    if explicit:
        return explicit
    yaml_m = _yaml_model(cfg, ("lecture_scan", "vlm", "model"), ("vlm", "model"))
    if yaml_m:
        return yaml_m
    return "gpt-4o"


def resolve_llm_model(cfg: dict[str, Any], *, override: str | None = None) -> str:
    """模型优先级：CLI 覆盖 > .env ``LLM_MODEL`` > yaml（兼容旧配置）> 默认 ``gpt-4o-mini``。"""
    if (override or "").strip():
        return override.strip()
    explicit = (os.getenv("LLM_MODEL") or "").strip()
    if explicit:
        return explicit
    yaml_m = _yaml_model(
        cfg,
        ("lecture_content", "model"),
        ("refine", "model"),
        ("lecture_scan", "assemble", "model"),
    )
    if yaml_m:
        return yaml_m
    return llm_text_settings()["text_model"] or "gpt-4o-mini"


@dataclass(frozen=True)
class ModelEndpoint:
    model: str
    base_url: str | None
    api_key: str = field(repr=False)
    reasoning_effort: str | None = None
    max_tokens: int | None = None
    policy: Any = field(default=None, repr=False, compare=False)
    protocol: str = 'openai'
    provider_id: str = ''


@dataclass(frozen=True)
class ModelRoutes:
    """一次桌面任务使用的有序模型列表。空列表代表用户已停用整组。"""

    llm: tuple[ModelEndpoint, ...]
    vlm: tuple[ModelEndpoint, ...]


def model_endpoints(
    kind: Literal["llm", "vlm"], cfg: dict[str, Any], *,
    override: str | None = None, routes: ModelRoutes | None = None,
) -> tuple[ModelEndpoint, ...]:
    if routes is not None:
        selected = routes.llm if kind == "llm" else routes.vlm
        if not selected:
            capability = "文本" if kind == "llm" else "图片"
            raise ValueError(f"请在模型配置中启用支持{capability}输入的模型。")
        return selected

    # 旧版 GUI 和命令行保留原来的环境变量、YAML 和命令行覆盖顺序。
    if kind == "llm":
        primary, backup = llm_text_settings(), llm_text_fallback_settings
        model, field_name = resolve_llm_model(cfg, override=override), "text_model"
    else:
        primary, backup = vlm_settings(), vlm_fallback_settings
        model, field_name = resolve_vlm_model(cfg, override=override), "mm_model"
    endpoints = [ModelEndpoint(model, primary["base_url"], primary["api_key"] or "")]
    for second in (False, True):
        settings = backup(second=second)
        key, name = settings["api_key"], settings[field_name]
        if key and name:
            endpoints.append(ModelEndpoint(name, settings["base_url"], key))
    return tuple(endpoints)


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    root = project_root()
    reload_env()
    if config_path is not None:
        path = config_path
    else:
        # 优先使用 exe 同目录的 configs（便于用户覆盖）；若打包在 _internal/_MEIPASS 下，则回退读取内置 configs。
        path = root / "configs" / "default.yaml"
        if (not path.exists()) and getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
            path = Path(sys._MEIPASS) / "configs" / "default.yaml"  # type: ignore[attr-defined]
    if path.exists() and path.is_dir():
        raise ValueError(f"--config 需要指向 YAML 文件，但你给的是目录: {path}")
    if not path.exists():
        raise FileNotFoundError(f"未找到配置文件: {path}")
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data
