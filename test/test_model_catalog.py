"""目录测试只使用 httpx 的内存传输，不访问网络或环境配置。"""

from __future__ import annotations

import json

import httpx
import pytest

from mm_qbank.model_catalog import discover_models


TOKEN = "example-test-token-123"


@pytest.fixture(autouse=True)
def endpoint(monkeypatch):
    requests = []
    replies = []

    def handle(request):
        requests.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = httpx.Client

    def make_client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", make_client)
    return requests, replies


@pytest.mark.parametrize("prefix", ["https://opencode.ai/zen/go/v1", "https://opencode.ai/inference/go/v1/",
                                    "https://provider.invalid/custom/v1", "http://localhost:11434/v1",
                                    "http://127.0.0.1:9000", "http://[::1]:8080"])
def test_base_path_and_openai_defaults(endpoint, prefix):
    requests, replies = endpoint
    replies.append(httpx.Response(200, json={"data": [{"id": "vision-image-name"}]}))
    assert discover_models(prefix, TOKEN) == {"ok": True, "models": [{
        "id": "vision-image-name", "name": "vision-image-name", "on": True,
        "text": True, "image": False, "knownInput": False, "effort": "off",
        "efforts": {}, "contextWindow": None, "maxTokens": None,
    }]}
    request, = requests
    assert str(request.url) == prefix.rstrip("/") + "/models"
    assert request.method == "GET" and not request.content
    assert request.headers["Authorization"] == "Bearer " + TOKEN
    assert all(0 < seconds <= 15 for seconds in request.extensions["timeout"].values())


@pytest.mark.parametrize("base, key", [("http://localhost.example.invalid", TOKEN),
                                      ("http://192.168.10.2:11434/v1", TOKEN),
                                      ("https://provider.invalid", "  ")])
def test_no_auth_on_remote_http_or_blank_key(endpoint, base, key):
    requests, replies = endpoint
    replies.append(httpx.Response(200, json=[{"id": "public"}]))
    assert discover_models(base, key)["ok"]
    assert "Authorization" not in requests[0].headers


def test_inputs_and_limits(endpoint):
    _, replies = endpoint
    replies.append(httpx.Response(200, json={"data": [
        {"id": "router/one", "name": "Router One", "architecture": {
            "input_modalities": ["text", "image"], "output_modalities": ["text"]},
         "context_length": 8192, "top_provider": {"max_completion_tokens": 2048},
         "supported_parameters": ["reasoning"]},
        {"id": "two", "inputModalities": ["text"], "contextWindow": "2048", "maxTokens": 512,
         "supportedReasoningEfforts": ["low", {"effort": "high"}]},
        {"id": "three", "input": ["image"], "max_output_tokens": 1500},
        {"id": "four", "modalities": {"input": ["text", "IMAGE"], "output": ["audio"]},
         "limit": {"context": 16384, "output": 1024}, "reasoning": {"effort": {"enum": ["medium"]}}},
        {"id": "five", "architecture": {"modality": "text->image"}},
        {"id": "six", "output_modalities": ["image"], "context_length": True, "max_tokens": -1},
        {"id": "seven", "input": {"text": True, "image": False}},
    ]}))
    rows = discover_models("https://provider.invalid/v1", TOKEN)["models"]
    assert [(m["text"], m["image"], m["knownInput"], m["contextWindow"], m["maxTokens"]) for m in rows] == [
        (True, True, True, 8192, 2048), (True, False, True, 2048, 512),
        (False, True, True, None, 1500), (True, True, True, 16384, 1024),
        (True, False, True, None, None), (True, False, False, None, None),
        (True, False, True, None, None),
    ]
    assert rows[0]["name"] == "Router One" and rows[0]["efforts"] == {}
    assert rows[1]["efforts"] == {"low": "low", "high": "high"}
    assert rows[3]["efforts"] == {"medium": "medium"}


def test_ollama_and_mixed_rows(endpoint):
    _, replies = endpoint
    replies.append(httpx.Response(200, json={"models": [
        None, 43, {}, {"id": " "},
        {"model": "sample:7b", "name": "Sample", "capabilities": ["completion", "vision"],
         "model_info": {"llama.context_length": 65536}},
        {"id": "sample:7b"}, {"name": "just-name"},
        {"id": "unsafe", "name": "Bearer " + TOKEN}, {"id": TOKEN},
        {"id": "last", "capabilities": {"vision": True}, "private": TOKEN},
    ]}))
    result = discover_models("http://localhost:11434/v1", TOKEN)
    assert TOKEN not in json.dumps(result)
    rows = result["models"]
    assert [m["id"] for m in rows] == ["sample:7b", "just-name", "last"]
    assert rows[0]["contextWindow"] == 65536 and rows[0]["image"] and rows[0]["text"]
    assert rows[1]["knownInput"] is False and rows[2]["image"] is True


def test_explicit_flags_and_limits(endpoint):
    _, replies = endpoint
    replies.append(httpx.Response(200, json=[{
        "id": "sample", "capabilities": {"text": False, "image": True},
        "limits": {"contextWindow": 16384, "maxTokens": 4096},
        "reasoningEffort": {"low": True, "medium": False},
    }]))
    row, = discover_models("https://provider.invalid/v1", TOKEN)["models"]
    assert row["image"] and row["knownInput"] and not row["text"]
    assert (row["contextWindow"], row["maxTokens"]) == (16384, 4096)
    assert row["efforts"] == {"low": "low"}


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://elsewhere.invalid/"}),
    *(httpx.Response(status, text="sensitive body " + TOKEN) for status in [401, 403, 404, 429, 500]),
    httpx.Response(200, text="sensitive body " + TOKEN), httpx.Response(200, json={"error": TOKEN}),
    httpx.Response(200, json={"data": []}), httpx.Response(200, json={"models": [{"id": TOKEN}]}),
    httpx.ReadTimeout("sensitive body " + TOKEN), httpx.ConnectError("sensitive body " + TOKEN),
])
def test_failure_is_safe_to_display(endpoint, response):
    requests, replies = endpoint
    replies.append(response)
    result = discover_models("https://provider.invalid/v1", TOKEN)
    assert len(requests) == 1
    assert result["ok"] is False and set(result) == {"ok", "error"}
    assert TOKEN not in result["error"] and "sensitive body" not in result["error"]
    assert any("\u4e00" <= char <= "\u9fff" for char in result["error"])
