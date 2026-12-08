"""模型网关客户端与配置面的用例。

锁住六条不变量：

1. **配置只从环境变量读**：缺失项显式报错，并**一次列全**缺哪几个变量。
2. **代码内无端点 / 令牌字面量**：端点由 ``CF_MODEL_BASE_URL`` 拼出，
   凭据只作为 ``Authorization: Bearer`` 头出现。
3. **请求形状正确**：方法 / 路径 / 请求头 / 请求体符合 OpenAI-compatible 协议。
4. **结构化输出严格**：下发 ``json_schema``，回程用 pydantic 校验。
5. **解析失败不兜底**：非 JSON、非对象、不合 schema 一律抛 ``E5006``，
   **不做正则兜底**。
6. **业务层零厂商 SDK 耦合**：厂商 SDK 只允许出现在 ``gateway/`` 模块里。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, Field

from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.gateway import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MAX_RETRIES,
    ENV_MODEL_NAME,
    ENV_TEMPERATURE,
    ENV_TIMEOUT,
    REQUIRED_ENV_VARS,
    ChatMessage,
    GatewayConfig,
    ModelGateway,
)

SRC = Path(__file__).resolve().parent.parent / "src" / "frontpage_fill"


# —— 测试替身：本地协议替身（只作协议兼容验证，不是最终对接面）——


class Candidate(BaseModel):
    """结构化输出契约（测试用）。"""

    field: str = Field(..., description="字段名")
    value: str = Field(..., description="候选值")
    reason: str = Field("", description="理由")


def make_env(**overrides: str) -> dict[str, str]:
    """一套完整可用的配置环境。"""
    env = {
        ENV_BASE_URL: "https://model-endpoint.example.internal/v1",
        ENV_API_KEY: "test-token-not-a-real-secret",
        ENV_MODEL_NAME: "hospital-llm",
    }
    env.update(overrides)
    return env


def make_gateway(handler, **config_overrides) -> tuple[ModelGateway, dict]:
    """用本地协议替身构造网关；返回网关与「收到的请求」记录。"""
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return handler(request)

    config = GatewayConfig.from_env(make_env(**config_overrides))
    gateway = ModelGateway(config, transport=httpx.MockTransport(_handler))
    return gateway, captured


def ok_response(content: str, request_id: str = "req_001") -> httpx.Response:
    """构造一条协议正确的成功响应。"""
    return httpx.Response(
        200,
        json={
            "id": request_id,
            "object": "chat.completion",
            "created": 1735689600,
            "model": "hospital-llm",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 128,
                "completion_tokens": 24,
                "total_tokens": 152,
            },
        },
    )


# —— 1. 配置面 ——


def test_config_reads_all_env_vars():
    config = GatewayConfig.from_env(
        make_env(
            **{
                ENV_TIMEOUT: "12.5",
                ENV_TEMPERATURE: "0.2",
                ENV_MAX_RETRIES: "3",
            }
        )
    )
    assert config.base_url == "https://model-endpoint.example.internal/v1"
    assert config.api_key == "test-token-not-a-real-secret"
    assert config.model == "hospital-llm"
    assert config.timeout == 12.5
    assert config.temperature == 0.2
    assert config.max_retries == 3


def test_config_defaults_when_optional_missing():
    config = GatewayConfig.from_env(make_env())
    assert config.timeout == 30.0
    assert config.temperature == 0.0
    assert config.max_retries == 2


def test_config_missing_names_every_missing_var():
    with pytest.raises(ExtractionError) as excinfo:
        GatewayConfig.from_env({ENV_BASE_URL: "https://x.example.internal/v1"})
    err = excinfo.value
    assert err.code is ErrorCode.MODEL_CONFIG_INVALID
    # 缺的变量一次性列全，不用来回试
    assert set(err.context["missing"]) == {ENV_API_KEY, ENV_MODEL_NAME}
    assert ENV_API_KEY in err.context["missing"]
    assert ENV_MODEL_NAME in err.context["missing"]
    assert set(err.context["required"]) == set(REQUIRED_ENV_VARS)


def test_config_blank_value_counts_as_missing():
    with pytest.raises(ExtractionError) as excinfo:
        GatewayConfig.from_env(make_env(**{ENV_MODEL_NAME: "   "}))
    assert excinfo.value.context["missing"] == [ENV_MODEL_NAME]


def test_config_illegal_number_is_rejected_not_defaulted():
    with pytest.raises(ExtractionError) as excinfo:
        GatewayConfig.from_env(make_env(**{ENV_TIMEOUT: "abc"}))
    err = excinfo.value
    assert err.code is ErrorCode.MODEL_CONFIG_INVALID
    assert err.context["variable"] == ENV_TIMEOUT
    assert err.context["raw"] == "abc"


def test_endpoint_joins_base_url_without_double_slash():
    config = GatewayConfig.from_env(make_env(**{ENV_BASE_URL: "https://x.internal/v1/"}))
    assert config.endpoint() == "https://x.internal/v1/chat/completions"


# —— 2 & 3. 请求形状 ——


def test_request_headers_and_path():
    gateway, captured = make_gateway(lambda req: ok_response("好的"))
    gateway.complete([{"role": "user", "content": "抽主要诊断"}])
    assert captured["method"] == "POST"
    assert captured["url"] == (
        "https://model-endpoint.example.internal/v1/chat/completions"
    )
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers["authorization"] == "Bearer test-token-not-a-real-secret"
    assert headers["content-type"] == "application/json"


def test_request_body_follows_protocol():
    gateway, captured = make_gateway(lambda req: ok_response("好的"))
    gateway.complete([{"role": "user", "content": "抽主要诊断"}])
    body = captured["body"]
    assert body["model"] == "hospital-llm"
    assert body["messages"] == [{"role": "user", "content": "抽主要诊断"}]
    assert body["temperature"] == 0.0
    assert body["stream"] is False


def test_request_body_carries_json_schema_when_structured_requested():
    gateway, captured = make_gateway(lambda req: ok_response('{"field":"主要诊断","value":"急性化脓性阑尾炎"}'))
    gateway.complete(
        [ChatMessage(role="user", content="抽主要诊断")],
        response_schema=Candidate,
    )
    rf = captured["body"]["response_format"]
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["strict"] is True
    assert rf["json_schema"]["name"] == "Candidate"
    assert rf["json_schema"]["schema"]["properties"]["field"]["type"] == "string"


def test_tools_are_passed_through_with_validated_shape():
    gateway, captured = make_gateway(lambda req: ok_response("好的"))
    gateway.complete(
        [{"role": "user", "content": "抽"}],
        tools=[{"type": "function", "function": {"name": "doc_extract", "parameters": {}}}],
    )
    tools = captured["body"]["tools"]
    assert tools[0]["function"]["name"] == "doc_extract"


def test_tool_without_name_is_rejected_before_call():
    gateway, captured = make_gateway(lambda req: ok_response("好的"))
    with pytest.raises(Exception):
        gateway.complete(
            [{"role": "user", "content": "抽"}],
            tools=[{"type": "function", "function": {"parameters": {}}}],
        )
    assert captured == {}  # 没发出去


# —— 4. 响应解析 ——


def test_response_parsed_into_reply():
    gateway, _ = make_gateway(lambda req: ok_response("候选值是急性化脓性阑尾炎"))
    reply = gateway.complete([{"role": "user", "content": "抽主要诊断"}])
    assert reply.content == "候选值是急性化脓性阑尾炎"
    assert reply.request_id == "req_001"
    assert reply.model == "hospital-llm"
    assert reply.finish_reason == "stop"
    assert reply.usage.total_tokens == 152
    assert reply.data is None  # 没要结构化输出 → 不给 data


def test_structured_output_parses_to_data():
    payload = {"field": "主要诊断", "value": "急性化脓性阑尾炎", "reason": "出院记录诊断栏"}
    gateway, _ = make_gateway(lambda req: ok_response(json.dumps(payload, ensure_ascii=False)))
    reply = gateway.complete(
        [{"role": "user", "content": "抽主要诊断"}],
        response_schema=Candidate,
    )
    assert reply.data == payload
    assert reply.data["field"] == "主要诊断"


# —— 5. 解析失败不兜底 ——


def test_non_json_response_raises_structured_error():
    gateway, _ = make_gateway(lambda req: httpx.Response(200, text="not json"))
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    assert excinfo.value.code is ErrorCode.MODEL_RESPONSE_INVALID


def test_response_without_choices_raises():
    gateway, _ = make_gateway(
        lambda req: httpx.Response(200, json={"id": "req_1", "choices": []})
    )
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    assert excinfo.value.code is ErrorCode.MODEL_RESPONSE_INVALID


def test_structured_output_with_prose_is_not_regex_fallbacked():
    """模型回「好的，结果是 {...}」：正则能捞出来，但必须判失败。"""
    prose = '好的，结果是 {"field": "主要诊断", "value": "急性化脓性阑尾炎"}'
    gateway, _ = make_gateway(lambda req: ok_response(prose))
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete(
            [{"role": "user", "content": "抽"}],
            response_schema=Candidate,
        )
    err = excinfo.value
    assert err.code is ErrorCode.MODEL_RESPONSE_INVALID
    assert "正则" in err.message
    # 且绝不返回「捞出来的」半成品
    assert err.context.get("content_preview") is not None


def test_structured_output_not_object_raises():
    gateway, _ = make_gateway(lambda req: ok_response("[1, 2, 3]"))
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete(
            [{"role": "user", "content": "抽"}],
            response_schema=Candidate,
        )
    assert excinfo.value.code is ErrorCode.MODEL_RESPONSE_INVALID


def test_structured_output_violating_schema_raises():
    payload = {"field": "主要诊断"}  # 缺 value
    gateway, _ = make_gateway(lambda req: ok_response(json.dumps(payload, ensure_ascii=False)))
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete(
            [{"role": "user", "content": "抽"}],
            response_schema=Candidate,
        )
    assert excinfo.value.code is ErrorCode.MODEL_RESPONSE_INVALID


def test_http_4xx_not_retried_and_raises_client_error():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    gateway, _ = make_gateway(handler)
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    err = excinfo.value
    assert err.code is ErrorCode.MODEL_HTTP_CLIENT_ERROR
    assert err.context["retryable"] is False
    assert calls["n"] == 1  # 4xx 不重试


def test_http_5xx_raises_server_error():
    gateway, _ = make_gateway(lambda req: httpx.Response(503, text="unavailable"))
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    assert excinfo.value.code is ErrorCode.MODEL_HTTP_SERVER_ERROR


def test_connect_failure_raises_connect_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    gateway, _ = make_gateway(handler)
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    assert excinfo.value.code is ErrorCode.MODEL_CONNECT_FAILED


def test_read_timeout_raises_read_timeout_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    gateway, _ = make_gateway(handler)
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    assert excinfo.value.code is ErrorCode.MODEL_READ_TIMEOUT


# —— 6. 业务层零厂商 SDK 耦合 ——


def test_business_layer_has_no_vendor_sdk_import():
    """厂商 SDK 只允许出现在 gateway/ 模块内。"""
    vendor_pattern = re.compile(
        r"^\s*(?:from|import)\s+(openai|anthropic|google\.generativeai|litellm|dashscope|zhipu|ollama)\b",
        re.MULTILINE,
    )
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if "gateway" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if vendor_pattern.search(text):
            offenders.append(str(path.relative_to(SRC)))
    assert offenders == [], f"业务层出现厂商 SDK 依赖：{offenders}"


def test_vendor_sdk_words_only_appear_in_gateway_module():
    """`openai` / `anthropic` 字样只允许命中 gateway/ 模块。"""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if "gateway" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"openai|anthropic", text, re.IGNORECASE):
            offenders.append(str(path.relative_to(SRC)))
    assert offenders == [], f"业务层出现厂商协议字样：{offenders}"


def test_gateway_has_single_public_entry():
    """网关只有一个对外入口：complete()。"""
    from frontpage_fill.gateway import model_gateway as mg

    public = {
        name
        for name in dir(mg.ModelGateway)
        if not name.startswith("_") and callable(getattr(mg.ModelGateway, name))
    }
    assert "complete" in public
    # 没有散落的「再调一次模型」的旁路方法
    assert not {"chat", "ask", "raw_call", "invoke"} & public
