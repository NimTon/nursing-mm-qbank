"""桌面提供商、模型能力及本机凭据。已保存的密钥永不回传给页面。"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from mm_qbank.preferences import SettingsError, checked, defaults, selected

from mm_qbank.config import (
    ModelEndpoint, ModelRoutes, llm_reasoning_effort, load_config, model_endpoints, vlm_reasoning_effort,
)

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
GO_PATHS = {"/zen/go/v1", "/inference/go/v1", "/inference/go/openai/v1"}


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    """使用 Windows 当前用户的 DPAPI。任何失败均禁止回退到明文。"""
    if sys.platform != "win32":
        raise SettingsError("保存模型配置需要 Windows 用户加密服务。")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    source, result = Blob(len(data), ctypes.addressof(buf)), Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    convert = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    convert.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    convert.restype = wintypes.BOOL
    if not convert(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip().isprintable():
        raise SettingsError("字段格式有误，请检查输入。")
    return value.strip()


def _base_url(value: str) -> str:
    base = _text(value).rstrip("/")
    try:
        url = urlsplit(base)
        if (not url.hostname or url.username is not None or '?' in base or '#' in base or "\\" in base
                or any(c.isspace() for c in base) or url.port == 0 or url.scheme not in {"http", "https"}):
            raise ValueError
    except ValueError:
        raise SettingsError("请填写有效的 Base URL，不要包含账号、密码或查询参数。") from None
    if url.scheme != "https" and url.hostname not in LOCAL_HOSTS:
        raise SettingsError("远程服务请使用 HTTPS，本机 localhost 可使用 HTTP。")
    return base


def _key(value: str) -> str:
    key = _text(value)
    if not key.isascii() or " " in key:
        raise SettingsError("API Key 含有空格、换行或无效字符。")
    return key


def masked_key(key: str) -> str:
    """长密钥保留首八尾四。短密钥至少隐藏中间部分。"""
    if not key:
        return ""
    if len(key) <= 4:
        return "****"
    if len(key) <= 12:
        return key[:2] + "****" + key[-2:]
    return key[:8] + "********" + key[-4:]


def _go(base: str) -> bool:
    url = urlsplit(base)
    return (url.scheme == "https" and url.hostname == "opencode.ai" and url.port in (None, 443)
            and url.path.rstrip("/") in GO_PATHS)


def _capacity(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if type(value) is not int or not 0 < value <= 2**31 - 1:
        raise SettingsError("上下文窗口和最大输出必须为正整数。")
    return value


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    on: bool
    text: bool
    image: bool
    effort: str = "off"
    efforts: dict[str, str] = field(default_factory=dict)
    contextWindow: int | None = None
    maxTokens: int | None = None

    @classmethod
    def parse(cls, draft: Any) -> Model:
        if not isinstance(draft, dict) or not all(type(draft.get(k)) is bool for k in ("on", "text", "image")):
            raise SettingsError("请检查模型开关和输入类型。")
        mid = _text(draft.get("id", ""))
        if not mid:
            raise SettingsError("模型 ID 不能为空。")
        if not (draft["text"] or draft["image"]):
            raise SettingsError("每个模型至少要选择一种输入类型。")
        effort = draft.get("effort", "off")
        raw = draft.get("efforts", {})
        if effort not in LEVELS or not isinstance(raw, dict) or any(k not in LEVELS for k in raw):
            raise SettingsError("请检查推理档位。")
        efforts = {k: _text(v) or k for k, v in raw.items() if k != "off"}
        context, limit = _capacity(draft.get("contextWindow")), _capacity(draft.get("maxTokens"))
        if context and limit and limit > context:
            raise SettingsError("最大输出不能超过上下文窗口。")
        return cls(mid, _text(draft.get("name", "")), draft["on"], draft["text"], draft["image"],
                   effort, efforts, context, limit)


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    base: str
    on: bool
    models: tuple[Model, ...]
    key: str = field(repr=False)
    protocol: str = 'openai'

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "base": self.base, "hasKey": bool(self.key),
                "keyPreview": masked_key(self.key), "on": self.on, "protocol": self.protocol,
                "models": [asdict(m) for m in self.models]}


@dataclass(frozen=True)
class DesktopSettings:
    providers: tuple[Provider, ...] = ()
    go_key: str = field(default="", repr=False)
    overrides: dict[str, Any] = field(default_factory=dict)

    def options(self) -> dict:
        return selected(checked(defaults() | self.overrides), list(self.providers))

    @classmethod
    def from_environment(cls) -> DesktopSettings:
        """首次启动合并相同网关和密钥，已声明读图的模型才获得图片能力。"""
        try:
            cfg = load_config()
        except FileNotFoundError:
            cfg = {}
        grouped: dict[tuple[str, str], dict[str, Model]] = {}
        for kind in ("llm", "vlm"):
            effort = llm_reasoning_effort() if kind == "llm" else vlm_reasoning_effort()
            if effort not in LEVELS:
                effort = "off"
            for route in model_endpoints(kind, cfg):
                if not route.api_key and not route.base_url and not os.getenv(f"{kind.upper()}_MODEL"):
                    continue
                base = route.base_url or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
                models = grouped.setdefault((_base_url(base), _key(route.api_key)), {})
                old = models.get(route.model)
                models[route.model] = Model(route.model, "", True, kind == "llm" or bool(old and old.text),
                                            kind == "vlm" or bool(old and old.image), old.effort if old else effort)
        providers = []
        for (base, key), models in grouped.items():
            host = urlsplit(base).hostname
            name = "OpenCode Go" if _go(base) else str(host)
            providers.append(Provider(uuid.uuid4().hex, name, base, bool(key) or host in LOCAL_HOSTS,
                                      tuple(models.values()), key))
        return cls(tuple(providers), _key(os.getenv("OPENCODE_GO_API_KEY", "")))

    def public(self) -> dict[str, Any]:
        return {"providers": [p.public() for p in self.providers], "hasGoKey": bool(self.go_key),
                "goKeyPreview": masked_key(self.go_key), "options": self.options(), "defaults": defaults()}

    def routes(self, options: dict | None = None, *, lecture: bool = False, policy=None) -> ModelRoutes:
        text, images = [], []
        options = options if options is not None else self.overrides
        for provider in self.providers:
            if not provider.on:
                continue
            for model in provider.models:
                if not model.on:
                    continue
                effort = model.efforts.get(model.effort, model.effort)
                # OpenAI SDK 要求非空凭据，本机无鉴权服务使用固定占位值。
                endpoint = ModelEndpoint(model.id, provider.base, provider.key or "local", effort, model.maxTokens,
                                         policy, provider.protocol, provider.id)
                ident = json.dumps([provider.id, model.id],ensure_ascii=False,separators=(',',':'))
                if model.text:
                    prefer = options.get('prefer.lecture' if lecture else 'prefer.assemble')
                    text.insert(0 if prefer == ident else len(text),endpoint)
                if model.image:
                    images.insert(0 if options.get('prefer.vision') == ident else len(images),endpoint)
        return ModelRoutes(tuple(text), tuple(images))

    def usage_source(self) -> tuple[str, str]:
        if self.go_key:
            return self.go_key, "独立查询密钥"
        for p in self.providers:
            if p.on and p.key and _go(p.base) and any(m.on for m in p.models):
                return p.key, p.name
        return "", ""

    def target(self, draft: dict[str, Any]) -> tuple[str, str]:
        """探测和保存共用地址校验。修改目标地址不得复用原来保存的密钥。"""
        if not isinstance(draft, dict):
            raise SettingsError("请检查提供商配置。")
        base = _base_url(draft.get("base", ""))
        key = _key(draft.get("key", ""))
        if "****" in key:
            raise SettingsError("请填写完整的 API Key，不能使用带星号的预览值。")
        if draft.get("id"):
            saved = next((p for p in self.providers if p.id == draft["id"]), None)
            if not saved:
                try:
                    uuid.UUID(str(draft['id']))
                except ValueError:
                    raise SettingsError("提供商已变动，请重新打开设置。") from None
                return base, key
            if saved.key and not key and draft.get("clearKey") is not True:
                if saved.base != base:
                    raise SettingsError("更换 Base URL 后请重新填写 API Key 或清除原密钥。")
                key = saved.key
        return base, key

    def updated(self, payload: dict[str, Any]) -> DesktopSettings:
        if not isinstance(payload, dict) or not isinstance(payload.get("providers"), list):
            raise SettingsError("配置列表不完整，请重新打开设置。")
        providers = []
        seen = set()
        for item in payload["providers"]:
            base, key = self.target(item)
            name = _text(item.get("name", "")) or str(urlsplit(base).hostname)
            pid = item.get("id") or uuid.uuid4().hex
            if pid in seen or type(item.get("on")) is not bool or not isinstance(item.get("models"), list):
                raise SettingsError("提供商重复或格式错误。")
            seen.add(pid)
            models = tuple(Model.parse(value) for value in item["models"])
            if not models or len({m.id for m in models}) != len(models):
                raise SettingsError(f"{name} 需要至少一个模型，同一提供商下的模型 ID 不能重复。")
            if item["on"] and not key and urlsplit(base).hostname not in LOCAL_HOSTS:
                raise SettingsError(f"请填写 {name} 的 API Key，或先将其禁用。")
            protocol = item.get('protocol','openai')
            if protocol not in ('openai','azure'):
                raise SettingsError('请选择受支持的 API 协议。')
            providers.append(Provider(pid, name, base, item["on"], models, key, protocol))
        go_key = _key(payload.get("goKey", "")) or ("" if payload.get("clearGoKey") is True else self.go_key)
        if "****" in go_key:
            raise SettingsError("请填写完整的额度查询密钥，不能使用带星号的预览值。")
        changes = payload.get('options', {})
        if not isinstance(changes, dict):
            raise SettingsError('请检查设置字段。')
        base_options = defaults()
        opts = selected(checked(base_options | self.overrides | changes), providers)
        return DesktopSettings(tuple(providers), go_key, {k:v for k,v in opts.items() if base_options[k]!=v})


class SettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        local = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        self.path = path or local / "NursingMMQBank" / "models.dpapi"
        self._lock = threading.RLock()
        self._current: DesktopSettings | None = None

    def load(self) -> DesktopSettings:
        with self._lock:
            if self._current is None:
                try:
                    if self.path.exists():
                        obj = json.loads(_dpapi(self.path.read_bytes(), decrypt=True))
                        self._current = DesktopSettings(tuple(
                            Provider(p['id'], p['name'], _base_url(p['base']), p['on'],
                                     tuple(Model.parse(m) for m in p['models']), _key(p['key']), p.get('protocol','openai'))
                            for p in obj['providers']
                        ), _key(obj['go_key']), obj.get('overrides', {}))
                    else:
                        self._current = DesktopSettings.from_environment()
                except SettingsError:
                    raise
                except Exception:
                    raise SettingsError("无法读取模型配置，请检查本机配置文件和 Windows 用户。") from None
            return self._current

    def save(self, payload: dict[str, Any]) -> DesktopSettings:
        with self._lock:
            updated = self.load().updated(payload)
            temp = None
            try:
                data = _dpapi(json.dumps(asdict(updated), ensure_ascii=False).encode(), decrypt=False)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
                    temp = Path(f.name)
                    f.write(data)
                temp.replace(self.path)
            except OSError:
                raise SettingsError("保存失败，请检查 Windows 加密服务和本地目录权限。") from None
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            self._current = updated
            return updated
