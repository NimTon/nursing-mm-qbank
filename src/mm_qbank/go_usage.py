"""只读获取 OpenCode Go 用量，固定查询官方端点且禁止重定向。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from mm_qbank import __version__

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
PERIODS = ("rolling", "weekly", "monthly")


def _meter(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    used = item.get("percent")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    reset = None
    value = item.get("resetsAt")
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                reset = dt.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass
    return {"used": used, "remaining": 100 - used, "reset": reset,
            "limited": item.get("status") == "rate-limited" or used >= 100}


def fetch_usage(key: str) -> dict[str, Any]:
    if not key:
        return {"ok": False, "status": "未配置", "error": "请启用 OpenCode Go 模型或在设置中填写独立查询密钥。"}
    try:
        response = httpx.get(
            USAGE_URL,
            headers={"Authorization": f"Bearer {key}", "User-Agent": f"nursing-mm-qbank/{__version__}"},
            timeout=httpx.Timeout(10, connect=5), follow_redirects=False,
        )
    except httpx.TimeoutException:
        return {"ok": False, "status": "超时", "error": "额度查询超时，请稍后刷新。"}
    except httpx.HTTPError:
        return {"ok": False, "status": "离线", "error": "无法连接 OpenCode Go，请检查网络。"}
    if response.status_code != 200:
        status, error = {
            401: ("密钥无效", "请检查 OpenCode Go API Key。"),
            403: ("无权限", "该密钥没有 Go 额度查询权限，请检查订阅和工作区。"),
            429: ("限流", "查询过于频繁，请稍后刷新。"),
        }.get(response.status_code, ("查询失败", f"额度服务返回 HTTP {response.status_code}，请稍后刷新。"))
        return {"ok": False, "status": status, "error": error}
    try:
        data = response.json()
    except ValueError:
        data = None
    usage = data.get("usage") if isinstance(data, dict) else None
    meters = {period: _meter(usage.get(period)) for period in PERIODS} if isinstance(usage, dict) else {}
    if not any(meters.values()):
        return {"ok": False, "status": "暂无数据", "error": "未收到可识别的额度数据，请稍后刷新。"}
    return {"ok": True, "meters": meters, "updated": datetime.now(timezone.utc).isoformat()}
