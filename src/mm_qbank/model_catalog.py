"""读取 OpenAI 兼容网关的模型目录，仅返回供设置界面使用的字段。"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

import httpx

from mm_qbank.desktop_settings import LEVELS


def _local(host: str) -> bool:
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _first(obj: dict, *names: str) -> Any:
    return next((obj[key] for key in names if obj.get(key) is not None), None)


def _mapping(obj: Any) -> dict:
    return obj if isinstance(obj, dict) else {}


def _positive(*values: Any) -> int | None:
    for value in values:
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
            value = int(value)
        if type(value) is int and 0 < value <= 2**31 - 1:
            return value
    return None


def _modalities(value: Any) -> set[str]:
    if isinstance(value, str):
        # OpenRouter 的旧字段形如 text+image->text，输出能力不能当作输入能力。
        value = re.split(r"[+,|\s]+", value.partition("->")[0])
    if isinstance(value, dict):
        value = [name for name, enabled in value.items() if enabled is True]
    if not isinstance(value, list):
        return set()
    return {name.strip().lower() for name in value if isinstance(name, str) and name.strip()}


def _inputs(row: dict) -> tuple[bool, bool, bool]:
    caps = row.get("capabilities")
    for obj in (row, _mapping(row.get("architecture")), _mapping(caps)):
        modalities = obj.get("modalities")
        for field in (
            _first(obj, "input_modalities", "inputModalities", "input"),
            _mapping(modalities).get("input"),
            modalities if isinstance(modalities, list) else obj.get("modality"),
        ):
            kinds = _modalities(field)
            if kinds & {"text", "image", "vision", "audio", "video", "pdf", "file"}:
                return "text" in kinds, bool(kinds & {"image", "vision"}), True

    # Ollama 在 capabilities 中声明 completion 和 vision。没有明确声明时不从 ID 推断。
    kinds = _modalities(caps)
    if isinstance(caps, list) and kinds & {"completion", "chat", "vision", "text", "image"}:
        return True, bool(kinds & {"vision", "image"}), True
    for obj in (_mapping(caps), row):
        image = _first(obj, "vision", "image", "supports_vision", "supportsVision")
        if isinstance(image, bool):
            return obj.get("text") is not False, image, True
    return True, False, False


def _efforts(row: dict) -> dict[str, str]:
    """只列出网关提供的具体档位，不把支持 reasoning 等同于支持固定几档。"""
    for obj in (row, _mapping(row.get("capabilities")), _mapping(row.get("reasoning"))):
        raw = _first(
            obj, "efforts", "reasoning_efforts", "reasoningEfforts", "supported_reasoning_efforts",
            "supportedReasoningEfforts", "reasoning_effort", "reasoningEffort", "effort",
        )
        if isinstance(raw, dict) and 'enum' not in raw:
            result = {name: value.strip() if isinstance(value, str) and value.strip() else name
                      for name, value in raw.items() if name in LEVELS and value is not False}
            if result:
                return result
        if isinstance(raw, dict):
            raw = raw.get('enum')
        if not isinstance(raw, list):
            continue
        result = {}
        for entry in raw:
            name = _first(entry, "effort", "id", "value", "name") if isinstance(entry, dict) else entry
            if name in LEVELS:
                result[name] = name
        if result:
            return result
    return {}


def _model(row: dict) -> dict | None:
    ident = _first(row, "id", "model", "name")
    if not isinstance(ident, str) or not ident.strip():
        return None
    name = _first(row, "name", "display_name", "displayName")
    limit = _mapping(_first(row, "limit", "limits"))
    provider = _mapping(row.get("top_provider"))
    info = _mapping(row.get("model_info"))
    text, image, known = _inputs(row)
    return {
        "id": ident.strip(), "name": name.strip() if isinstance(name, str) and name.strip() else ident.strip(),
        "on": True, "text": text, "image": image, "knownInput": known,
        "effort": "off", "efforts": _efforts(row),
        "contextWindow": _positive(
            _first(row, "contextWindow", "context_window", "context_length", "contextLength", "max_model_len"),
            _first(limit, "context", "contextWindow", "context_window"), provider.get("context_length"),
            *(n for key, n in info.items() if key.endswith(".context_length")),
        ),
        "maxTokens": _positive(
            _first(row, "maxTokens", "max_tokens", "max_output_tokens", "maxOutputTokens", "max_completion_tokens"),
            _first(limit, "output", "maxTokens", "max_tokens"), provider.get("max_completion_tokens"),
        ),
    }


def discover_models(base: str, key: str, protocol: str = 'openai') -> dict:
    """查询调用方选定的基础路径，保留包括 OpenCode Go 新旧路径在内的所有前缀。"""
    try:
        url = httpx.URL(base.rstrip("/") + "/models")
        if url.scheme not in ("http", "https") or not url.host or url.userinfo or url.query or url.fragment:
            return {"ok": False, "error": "请检查模型服务的基础地址。"}
        key = key.strip()
        headers = {"Accept": "application/json"}
        if key and (url.scheme == "https" or _local(url.host)):
            if protocol == 'azure':
                headers['api-key'] = key
            else:
                headers["Authorization"] = f"Bearer {key}"
        with httpx.Client(timeout=httpx.Timeout(10, connect=5), follow_redirects=False, trust_env=False) as client:
            response = client.get(url, headers=headers)
        if response.is_redirect:
            return {"ok": False, "error": "模型目录地址发生重定向，请直接填写最终基础地址。"}
        if response.status_code in (401, 403):
            return {"ok": False, "error": "无权读取模型目录，请检查 API Key 和访问权限。"}
        if response.status_code == 404:
            return {"ok": False, "error": "未找到模型目录，请检查基础地址是否包含所需的版本路径。"}
        if response.status_code == 429:
            return {"ok": False, "error": "请求过于频繁，请稍后重试。"}
        if not response.is_success:
            return {"ok": False, "error": f"模型目录请求失败（HTTP {response.status_code}）。"}
        payload = response.json()
    except httpx.TimeoutException:
        return {"ok": False, "error": "获取模型目录超时，请稍后重试。"}
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return {"ok": False, "error": "无法连接模型服务，请检查网络和基础地址。"}
    except (ValueError, RecursionError):
        return {"ok": False, "error": "无法解析模型目录，请检查基础地址和服务配置。"}

    rows = _first(payload, "data", "models") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return {"ok": False, "error": "服务返回的模型目录格式不受支持。"}
    models = {}
    for row in rows:
        model = _model(row) if isinstance(row, dict) else None
        if not model:
            continue
        if key and any(key in value for value in (model["id"], model["name"], *model["efforts"].values())):
            continue
        models.setdefault(model["id"], model)
    if not models:
        return {"ok": False, "error": "服务未返回可用模型，请检查服务配置和访问权限。"}
    return {"ok": True, "models": list(models.values())}
