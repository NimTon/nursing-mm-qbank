from __future__ import annotations

import base64
import io
import logging
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx
from openai import OpenAI

from mm_qbank import __version__
from mm_qbank.config import ModelEndpoint
from mm_qbank.llm.policy import RequestPolicy

# 兼容网关（如 DashScope）对单张 image_url data-uri 的字节上限；略留余量避免等于边界仍被拒
_DATA_URI_ITEM_MAX_BYTES = 20971520
# 按 UTF-8 计量的整条 ``data:{mime};base64,...`` 长度上限（网关常见为 20MiB）
_DATA_URI_SAFE_OCTETS = _DATA_URI_ITEM_MAX_BYTES - 8192

# 表示“不要传 reasoning_effort”的取值
_EFFORT_OFF = {"", "off", "none", "0", "false"}

# 仅这些状态码 + 文案才认定“网关不认识这个参数”，从而降级重试；
# 429/超时/5xx 一律直接抛出，交给上层切备用模型（避免无谓重试放大额度消耗）。
_UNSUPPORTED_STATUS = (400, 422)


def _is_unsupported_param_error(e: BaseException, names: list[str]) -> bool:
    if getattr(e, "status_code", None) not in _UNSUPPORTED_STATUS:
        return False
    msg = (str(e) or "").lower()
    if any(n.lower() in msg for n in names):
        return True
    return any(
        h in msg for h in ("unsupported", "unknown parameter", "unrecognized", "not supported", "extra fields")
    )


def _default_effort(kind: str) -> str:
    """按 .env 读取思考档位；取不到时退回 max（'' 表示不传该参数）。"""
    try:
        from mm_qbank.config import llm_reasoning_effort, vlm_reasoning_effort

        return vlm_reasoning_effort() if kind == "vision" else llm_reasoning_effort()
    except Exception:  # noqa: BLE001
        return "max"


def _estimate_data_uri_octets(image_bytes: bytes, content_type: str) -> int:
    """估算 ``data:{mime};base64,...`` 在 UTF-8 下的字节长度（与常见网关计量一致）。"""
    b64_len = ((len(image_bytes) + 2) // 3) * 4
    prefix = f"data:{content_type};base64,"
    return len(prefix.encode("utf-8")) + b64_len


def _shrink_image_for_data_uri(image_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    """
    将图片压到网关允许的 data-uri 体积（``_DATA_URI_SAFE_OCTETS``）以下；必要时转 JPEG 并缩放。
    返回 ``(新字节, MIME 类型)``。
    """
    try:
        from PIL import Image
    except ImportError as e:
        raise ValueError(
            "单张图片超过网关 data-uri 大小上限，请安装 Pillow（PIL）以便自动压缩，或缩小原图后再试。"
        ) from e

    log = logging.getLogger(__name__)
    bio = io.BytesIO(image_bytes)
    im = Image.open(bio)
    im = im.convert("RGB")

    quality = 88
    scale = 1.0
    last_jpeg: bytes | None = None

    for _ in range(28):
        w, h = im.size
        if scale < 1.0:
            nw = max(320, int(w * scale))
            nh = max(320, int(h * scale))
            if (nw, nh) != (w, h):
                frame = im.resize((nw, nh), Image.Resampling.LANCZOS)
            else:
                frame = im
        else:
            frame = im

        out = io.BytesIO()
        frame.save(out, format="JPEG", quality=quality, optimize=True)
        last_jpeg = out.getvalue()
        mime = "image/jpeg"
        if _estimate_data_uri_octets(last_jpeg, mime) <= _DATA_URI_SAFE_OCTETS:
            if last_jpeg != image_bytes or mime != content_type:
                log.warning(
                    "VLM 输入图已压缩为 JPEG（约 %s KB）以满足网关单图 data-uri 上限",
                    len(last_jpeg) // 1024,
                )
            return last_jpeg, mime

        scale *= 0.86
        quality = max(52, quality - 7)

    raise ValueError(
        "图片无法在网关单图大小限制内压缩到可接受范围，请将原图长边缩小或降低分辨率后重试。"
    )


class _AzureV1(OpenAI):
    """Azure OpenAI v1 与 OpenAI 的补全路径相同，但使用 api-key 头。"""

    @property
    def auth_headers(self) -> dict[str, str]:
        return {'api-key': self.api_key}


class OpenAICompatClient:
    @classmethod
    def for_endpoint(cls, endpoint: ModelEndpoint, *, default_headers: dict[str, str] | None = None) -> OpenAICompatClient:
        client = cls(api_key=endpoint.api_key, base_url=endpoint.base_url, default_headers=default_headers,
                     policy=getattr(endpoint, 'policy', None), protocol=getattr(endpoint, 'protocol', 'openai'))
        client._reasoning_effort = endpoint.reasoning_effort
        client._max_tokens = endpoint.max_tokens
        client._provider_id = getattr(endpoint, 'provider_id', '')
        return client

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str | None,
        timeout: float = 180.0,
        default_headers: dict[str, str] | None = None,
        policy: RequestPolicy | None = None,
        protocol: str = 'openai',
    ) -> None:
        if not api_key:
            raise ValueError("缺少 API 密钥：多模态使用 VLM_API_KEY，纯文本使用 LLM_API_KEY（见 .env.example）")
        self._reasoning_effort: str | None = None
        self._max_tokens: int | None = None
        kw: dict[str, Any] = {"api_key": api_key, "base_url": base_url, "timeout": timeout}
        self._policy = policy
        self._provider_id = ''
        if policy is not None:
            kw['max_retries'] = 0  # 交给任务级策略调度，避免每次尝试又在 SDK 中重试。
        headers = dict(default_headers or {})
        # OpenCode Go 网关要求带 ``x-opencode-session`` 会话头才能路由；
        # 每个客户端实例（≈ 每次流水线运行/阶段）生成一个稳定会话 ID。
        if base_url and urlsplit(base_url).hostname == "opencode.ai":
            headers.setdefault("x-opencode-session", uuid.uuid4().hex)
            headers.setdefault("User-Agent", f"nursing-mm-qbank/{__version__}")
        if protocol not in ('openai', 'azure'):
            raise ValueError('请选择支持的 API 协议。')
        if protocol == 'azure':
            if not base_url:
                raise ValueError('请填写 Azure OpenAI v1 的基础地址。')
            headers = {k: v for k, v in headers.items() if k.lower() not in ('authorization', 'api-key')}
            # 自定义认证头不会被 HTTPX 自动剥离，禁止跟随跳转到其它地址。
            kw['http_client'] = httpx.Client(follow_redirects=False)
        if headers:
            kw["default_headers"] = headers
        self._client = (_AzureV1 if protocol == 'azure' else OpenAI)(**kw)

    def _effort_kwargs(self, effort: str | None, kind: str) -> dict[str, Any]:
        if effort is None:
            effort = self._reasoning_effort
        value = effort if effort is not None else _default_effort(kind)
        value = (value or "").strip()
        if value.lower() in _EFFORT_OFF:
            return {}
        return {"reasoning_effort": value}

    def _create(self, base: dict[str, Any], optional: list[tuple[str, Any]]) -> Any:
        """
        带可选参数降级：先带全部可选参数请求，若网关明确报“参数不支持”，
        逐个去掉该参数重试；其它错误（429/超时/5xx）直接抛出。
        """
        if self._max_tokens is not None:
            base["max_tokens"] = min(base.get("max_tokens", self._max_tokens), self._max_tokens)
        params = list(optional)
        while True:
            kwargs = {**base, **dict(params)}
            try:
                create = self._client.chat.completions.create
                response = self._policy.request(create, kwargs) if self._policy is not None else create(**kwargs)
                if self._policy is not None and self._policy.on_call:
                    self._policy.on_call(self._provider_id, kwargs['model'], True)
                return response
            except Exception as e:  # noqa: BLE001
                names = [k for k, _ in params]
                if not params or not _is_unsupported_param_error(e, names):
                    if self._policy is not None and self._policy.on_call and not self._policy.cancel_event.is_set():
                        self._policy.on_call(self._provider_id, kwargs['model'], False)
                    raise
                msg = (str(e) or "").lower()
                hit = next((k for k in names if k.lower() in msg), None)
                if hit is None:
                    params.pop()
                else:
                    params = [(k, v) for k, v in params if k != hit]

    def chat_text_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = int(max_tokens)
        if timeout is not None:
            kwargs["timeout"] = timeout
        resp = self._create(
            kwargs,
            [
                ("response_format", {"type": "json_object"}),
                *self._effort_kwargs(reasoning_effort, "text").items(),
            ],
        )
        choice = resp.choices[0].message
        return (choice.content or "").strip()

    def chat_text_plain(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.0,
        max_tokens: int = 64,
        timeout: float | None = 45.0,
        reasoning_effort: str | None = None,
    ) -> str:
        """纯文本补全，不要求 JSON；用于配置自检等。"""
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
        resp = self._create(kwargs, list(self._effort_kwargs(reasoning_effort, "text").items()))
        choice = resp.choices[0].message
        return (choice.content or "").strip()

    def chat_vision(
        self,
        *,
        model: str,
        system: str,
        user_text: str,
        image_bytes: bytes,
        content_type: str = "image/png",
        temperature: float = 0.1,
        timeout: float = 300.0,
        response_format_json: bool = False,
        reasoning_effort: str | None = None,
    ) -> str:
        """
        多模态：单张图片 + 文本。使用 ``data:`` URL 编码，便于 OpenAI 兼容类网关。

        注意：模型须支持视觉；费用与图尺寸、调用量相关，建议配合预处理限制长边。
        ``response_format_json=True`` 时尽量请求单 JSON 对象；若网关不支持会退回无该参数的请求。
        """
        if _estimate_data_uri_octets(image_bytes, content_type) > _DATA_URI_SAFE_OCTETS:
            image_bytes, content_type = _shrink_image_for_data_uri(image_bytes, content_type)
        b64 = base64.standard_b64encode(image_bytes).decode("ascii")
        data_url = f"data:{content_type};base64,{b64}"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url},
                    },
                ],
            },
        ]
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "timeout": timeout,
        }
        optional = list(self._effort_kwargs(reasoning_effort, "vision").items())
        if response_format_json:
            optional.insert(0, ("response_format", {"type": "json_object"}))
        resp = self._create(kwargs, optional)
        choice = resp.choices[0].message
        return (choice.content or "").strip()
