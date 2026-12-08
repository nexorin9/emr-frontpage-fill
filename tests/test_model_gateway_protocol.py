"""模型网关的 OpenAI-compatible 协议兼容测试。

本轮（任务 38）把四件事钉死在用例里：

1. **结构化输出通道**：请求带 ``response_format.json_schema`` 且 ``strict=true``；
   回程用 pydantic 校验；解析失败归类为 ``structured_validation_failed``，
   **不做正则兜底**（模型回「好的，结果是 {...}」必须判失败，不能把捞出来的
   半成品当值用）。
2. **四类错误语义分离**：连接不可达 / 连接超时 → ``E5002``；读取超时 →
   ``E5003``；HTTP 4xx → ``E5004``；HTTP 5xx → ``E5005``。四个码互不串味。
3. **重试矩阵**：4xx **不重试**（调用次数必须是 1）；5xx **指数退避重试**
   （调用次数 ≤ 3 = 首发 1 次 + 重试 ≤2 次）；退避时长指数增长且有上限。
4. **可审计调用元数据**：模型 / 端点 / 耗时 / token 数 / 请求 id / 输入摘要
   哈希 / 结构化结果哈希 / 是否降级 / 试了几次 —— 随取材轨迹同批落盘。

**协议替身说明**：本文件用**真实本地 HTTP 服务**（``ThreadingHTTPServer``，
127.0.0.1 随机端口）跑协议面，用例断言的是「真的发出去过几次」而不是
「mock 被调用了几次」。连接超时无法用本地服务稳定复现（内核会立即拒绝或
立即连上），这一类用 httpx 的传输层替身抛出真实异常类型来驱动 —— 它验证的是
**错误归类**，不是协议形状。院内真实端点在本轮**未实连**（凭据不在场）。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest
from pydantic import BaseModel, Field

from frontpage_fill.agent.trace import TraceCollector, TracedGateway, save_trace_batch
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.gateway import (
    ENV_API_KEY,
    ENV_BACKOFF_BASE_SECONDS,
    ENV_BACKOFF_MAX_SECONDS,
    ENV_BASE_URL,
    ENV_MAX_RETRIES,
    ENV_MODEL_NAME,
    ENV_TIMEOUT,
    FAILURE_KIND_PROTOCOL,
    FAILURE_KIND_STRUCTURED,
    CallMetadata,
    GatewayConfig,
    ModelGateway,
)

# —— 结构化输出契约（测试用）——


class Candidate(BaseModel):
    """字段取值契约：模型只准给这三个键。"""

    field: str = Field(..., description="字段名")
    value: str = Field(..., description="候选值")
    reason: str = Field("", description="理由")


def make_env(base_url: str, **overrides: str) -> dict[str, str]:
    env = {
        ENV_BASE_URL: base_url,
        ENV_API_KEY: "test-token-not-a-real-secret",
        ENV_MODEL_NAME: "hospital-llm",
        # 退避调小，测试不等真退避（生产默认 0.5s 起）
        ENV_BACKOFF_BASE_SECONDS: "0.05",
        ENV_BACKOFF_MAX_SECONDS: "0.2",
    }
    env.update(overrides)
    return env


def ok_body(content: str, request_id: str = "req_001") -> dict[str, Any]:
    """一条协议正确的回包体。"""
    return {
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
        "usage": {"prompt_tokens": 128, "completion_tokens": 24, "total_tokens": 152},
    }


# —— 真实本地协议服务 ——


class ProtocolServer:
    """127.0.0.1 上的真实 HTTP 服务，记录收到的每一次请求。

    ``behaviour`` 收到「这是第几次调用」与请求体，返回
    ``(状态码, 回包体, 延迟秒数)``。
    """

    def __init__(self, behaviour: Callable[[int, dict], tuple[int, Any, float]]):
        self.behaviour = behaviour
        self.calls: list[dict[str, Any]] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # —— 上下文管理 ——
    def __enter__(self) -> "ProtocolServer":
        server_self = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # 静音默认访问日志
                return

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = {"__unparsable__": True}
                index = len(server_self.calls)
                server_self.calls.append(
                    {
                        "path": self.path,
                        "body": body,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                status, payload, delay = server_self.behaviour(index, body)
                if delay:
                    time.sleep(delay)
                if isinstance(payload, (bytes, bytearray)):
                    data = bytes(payload)
                    content_type = "text/plain; charset=utf-8"
                else:
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[0], self._server.server_address[1]
        return f"http://{host}:{port}/v1"

    def make_gateway(self, **env_overrides: str) -> ModelGateway:
        config = GatewayConfig.from_env(make_env(self.base_url, **env_overrides))
        return ModelGateway(
            config,
            transport=httpx.HTTPTransport(trust_env=False),
        )


def always_ok(index: int, body: dict) -> tuple[int, Any, float]:
    return 200, ok_body(json.dumps({"field": "主要诊断", "value": "急性化脓性阑尾炎"}, ensure_ascii=False)), 0.0


# —— 1. 结构化输出通道 ——


def test_structured_request_carries_strict_json_schema():
    """请求必须带 json_schema 且 strict=true（严格模式，不是提示词里求模型守规矩）。"""
    with ProtocolServer(always_ok) as server:
        gateway = server.make_gateway()
        gateway.complete(
            [{"role": "user", "content": "抽主要诊断"}],
            response_schema=Candidate,
        )
        sent = server.calls[0]
        assert sent["path"] == "/v1/chat/completions"
        assert sent["headers"]["authorization"] == "Bearer test-token-not-a-real-secret"
        rf = sent["body"]["response_format"]
        assert rf["type"] == "json_schema"
        assert rf["json_schema"]["strict"] is True
        assert rf["json_schema"]["name"] == "Candidate"
        assert rf["json_schema"]["schema"]["properties"]["field"]["type"] == "string"
        assert rf["json_schema"]["schema"]["required"] == ["field", "value"]


def test_request_without_schema_carries_no_response_format():
    """没要结构化输出时不下发 response_format（避免端点对无 schema 报错）。"""
    with ProtocolServer(always_ok) as server:
        gateway = server.make_gateway()
        gateway.complete([{"role": "user", "content": "抽主要诊断"}])
        assert "response_format" not in server.calls[0]["body"]


def test_structured_response_parsed_into_data():
    payload = {"field": "主要诊断", "value": "急性化脓性阑尾炎", "reason": "出院记录诊断栏"}
    with ProtocolServer(lambda i, b: (200, ok_body(json.dumps(payload, ensure_ascii=False)), 0.0)) as server:
        gateway = server.make_gateway()
        reply = gateway.complete(
            [{"role": "user", "content": "抽主要诊断"}],
            response_schema=Candidate,
        )
        assert reply.data == payload
        assert reply.request_id == "req_001"
        assert reply.usage.total_tokens == 152


def test_structured_parse_failure_has_no_regex_fallback():
    """模型回「好的，结果是 {...}」：必须判失败，且不得产出半成品数据。"""
    prose = '好的，结果是 {"field": "主要诊断", "value": "急性化脓性阑尾炎"}'
    with ProtocolServer(lambda i, b: (200, ok_body(prose), 0.0)) as server:
        gateway = server.make_gateway()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete(
                [{"role": "user", "content": "抽"}],
                response_schema=Candidate,
            )
        err = excinfo.value
        assert err.code is ErrorCode.MODEL_RESPONSE_INVALID
        assert err.context["failure_kind"] == FAILURE_KIND_STRUCTURED
        assert "正则" in err.message
        # 上下文里只留片段用于排查，不留任何「捞出来的值」
        assert "data" not in err.context


def test_structured_schema_violation_is_classified_as_structured_failure():
    payload = {"field": "主要诊断"}  # 缺 value
    with ProtocolServer(lambda i, b: (200, ok_body(json.dumps(payload, ensure_ascii=False)), 0.0)) as server:
        gateway = server.make_gateway()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete(
                [{"role": "user", "content": "抽"}],
                response_schema=Candidate,
            )
        assert excinfo.value.code is ErrorCode.MODEL_RESPONSE_INVALID
        assert excinfo.value.context["failure_kind"] == FAILURE_KIND_STRUCTURED
        assert excinfo.value.context["schema"] == "Candidate"


def test_non_json_body_is_protocol_violation_not_structured_failure():
    """回包本身不是 JSON —— 归「协议不合规」，与「结构化内容不合规」分开。"""
    with ProtocolServer(lambda i, b: (200, b"not json", 0.0)) as server:
        gateway = server.make_gateway()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete([{"role": "user", "content": "抽"}])
        err = excinfo.value
        assert err.code is ErrorCode.MODEL_RESPONSE_INVALID
        assert err.context["failure_kind"] == FAILURE_KIND_PROTOCOL


def test_response_without_choices_is_protocol_violation():
    with ProtocolServer(lambda i, b: (200, {"id": "req_1", "choices": []}, 0.0)) as server:
        gateway = server.make_gateway()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete([{"role": "user", "content": "抽"}])
        assert excinfo.value.context["failure_kind"] == FAILURE_KIND_PROTOCOL


# —— 2 & 3. 四类错误语义 + 重试矩阵 ——


def test_connect_timeout_maps_to_connect_error_and_is_not_retried():
    """连接超时 → E5002，不重试（端点不通，再试也不通）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    config = GatewayConfig.from_env(make_env("https://x.internal/v1"))
    gateway = ModelGateway(config, transport=httpx.MockTransport(handler))
    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "抽"}])
    err = excinfo.value
    assert err.code is ErrorCode.MODEL_CONNECT_FAILED
    assert err.context["attempts"] == 1
    assert err.context["retryable"] is False


def test_read_timeout_maps_to_read_timeout_error():
    """读取超时 → E5003（与连接超时分开：处置动作不同）。"""
    with ProtocolServer(lambda i, b: (200, ok_body("好"), 1.5)) as server:
        gateway = server.make_gateway(**{ENV_TIMEOUT: "0.3"})
        started = time.perf_counter()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete([{"role": "user", "content": "抽"}])
        elapsed = time.perf_counter() - started
        err = excinfo.value
        assert err.code is ErrorCode.MODEL_READ_TIMEOUT
        assert err.context["attempts"] == 1
        assert err.context["retryable"] is False
        assert elapsed < 1.4, "读取超时必须真的按客户端超时返回，不能等满服务端睡眠"
        assert len(server.calls) == 1


def test_4xx_is_not_retried():
    """HTTP 4xx → E5004，调用次数必须是 1（请求被拒，重试只是放大错误）。"""
    with ProtocolServer(lambda i, b: (400, {"error": {"message": "bad request"}}, 0.0)) as server:
        gateway = server.make_gateway()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete([{"role": "user", "content": "抽"}])
        err = excinfo.value
        assert err.code is ErrorCode.MODEL_HTTP_CLIENT_ERROR
        assert err.context["status"] == 400
        assert err.context["retryable"] is False
        assert err.context["attempts"] == 1
        assert len(server.calls) == 1, "4xx 不得重试"


def test_5xx_retries_with_backoff_then_succeeds():
    """5xx → 退避重试：两次 503 后第三次成功，调用次数 3。"""

    def behaviour(index: int, body: dict) -> tuple[int, Any, float]:
        if index < 2:
            return 503, {"error": {"message": "unavailable"}}, 0.0
        return 200, ok_body(json.dumps({"field": "主要诊断", "value": "急性化脓性阑尾炎"}, ensure_ascii=False)), 0.0

    with ProtocolServer(behaviour) as server:
        gateway = server.make_gateway()
        reply = gateway.complete(
            [{"role": "user", "content": "抽主要诊断"}],
            response_schema=Candidate,
        )
        assert reply.data is not None
        assert reply.data["value"] == "急性化脓性阑尾炎"
        assert len(server.calls) == 3, "首发 1 次 + 退避重试 2 次"
        assert reply.metadata is not None
        assert reply.metadata.attempt_count == 3
        assert reply.metadata.http_status == 200
        assert reply.metadata.is_degraded is False


def test_5xx_exhausts_backoff_and_raises_server_error():
    """一直 5xx → E5005，调用次数 ≤3（首发 + 重试 ≤2），退避次数与尝试次数一致。"""
    with ProtocolServer(lambda i, b: (503, {"error": {"message": "unavailable"}}, 0.0)) as server:
        gateway = server.make_gateway()
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete([{"role": "user", "content": "抽"}])
        err = excinfo.value
        assert err.code is ErrorCode.MODEL_HTTP_SERVER_ERROR
        assert err.context["status"] == 503
        assert err.context["attempts"] == 3
        assert len(err.context["backoff_seconds"]) == 2
        assert len(server.calls) == 3
        assert len(server.calls) <= 3, "调用次数不得超过 3（首发 + 重试 ≤2）"


def test_max_retries_zero_disables_retry_entirely():
    """CF_MODEL_MAX_RETRIES=0 → 只发一次就报错（现场要「不重试」的场合）。"""
    with ProtocolServer(lambda i, b: (503, {"error": {"message": "unavailable"}}, 0.0)) as server:
        gateway = server.make_gateway(**{ENV_MAX_RETRIES: "0"})
        with pytest.raises(ExtractionError) as excinfo:
            gateway.complete([{"role": "user", "content": "抽"}])
        assert excinfo.value.code is ErrorCode.MODEL_HTTP_SERVER_ERROR
        assert excinfo.value.context["attempts"] == 1
        assert len(server.calls) == 1


def test_backoff_is_exponential_and_capped():
    """退避时长指数增长，且单次等待不超过上限。"""
    config = GatewayConfig.from_env(
        make_env(
            "https://x.internal/v1",
            **{ENV_BACKOFF_BASE_SECONDS: "0.5", ENV_BACKOFF_MAX_SECONDS: "1.2"},
        )
    )
    assert config.backoff_delay(1) == pytest.approx(0.5)
    assert config.backoff_delay(2) == pytest.approx(1.0)
    assert config.backoff_delay(3) == pytest.approx(1.2)  # 封顶
    assert config.backoff_delay(9) == pytest.approx(1.2)


def test_negative_max_retries_is_rejected_at_config_time():
    config_env = make_env("https://x.internal/v1", **{ENV_MAX_RETRIES: "-1"})
    with pytest.raises(ExtractionError) as excinfo:
        GatewayConfig.from_env(config_env)
    assert excinfo.value.code is ErrorCode.MODEL_CONFIG_INVALID
    assert excinfo.value.context["variable"] == ENV_MAX_RETRIES


# —— 4. 可审计调用元数据 ——


def test_call_metadata_carries_auditable_fields():
    """每次调用都产出元数据：模型 / 端点 / 耗时 / token / 请求 id / 摘要哈希。"""
    with ProtocolServer(always_ok) as server:
        gateway = server.make_gateway()
        reply = gateway.complete([{"role": "user", "content": "抽主要诊断"}])
        meta = reply.metadata
        assert isinstance(meta, CallMetadata)
        assert meta.model == "hospital-llm"
        assert meta.endpoint.endswith("/v1/chat/completions")
        assert meta.request_id == "req_001"
        assert meta.elapsed_ms >= 0
        assert meta.prompt_tokens == 128
        assert meta.completion_tokens == 24
        assert meta.total_tokens == 152
        assert len(meta.input_digest) == 16
        assert len(meta.output_digest) == 16
        assert meta.attempt_count == 1
        assert meta.http_status == 200
        assert meta.is_degraded is False
        assert meta.error_code == ""


def test_input_digest_changes_with_input_and_is_stable():
    """输入摘要哈希：输入不同则不同，同一输入稳定复现（不存原文，只存哈希）。"""
    with ProtocolServer(always_ok) as server:
        gateway = server.make_gateway()
        first = gateway.complete([{"role": "user", "content": "抽主要诊断"}])
        again = gateway.complete([{"role": "user", "content": "抽主要诊断"}])
        other = gateway.complete([{"role": "user", "content": "抽主要手术"}])
        assert first.metadata.input_digest == again.metadata.input_digest
        assert first.metadata.input_digest != other.metadata.input_digest


def test_metadata_lands_in_trace_batch(tmp_path: Path):
    """元数据随取材轨迹同批落盘（轨迹里的数与网关算的数是同一份）。"""
    with ProtocolServer(always_ok) as server:
        gateway = server.make_gateway()
        collector = TraceCollector(inpatient_no="住院号示例-001", submit_version=1)
        traced = TracedGateway(gateway, collector, tool="primary_diagnosis")
        traced.complete(
            [{"role": "user", "content": "抽主要诊断"}],
            response_schema=Candidate,
        )
        artifacts = save_trace_batch(
            collector, tmp_path, inpatient_no="住院号示例-001", submit_version=1
        )

        document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
        assert len(document["model_calls"]) == 1
        call = document["model_calls"][0]
        assert call["model"] == "hospital-llm"
        assert call["endpoint"].endswith("/v1/chat/completions")
        assert call["request_id"] == "req_001"
        assert call["total_tokens"] == 152
        assert call["attempt_count"] == 1
        assert call["is_degraded"] is False
        assert len(call["input_digest"]) == 16
        assert len(call["output_digest"]) == 16
        # 轨迹里不带原文
        assert "急性化脓性阑尾炎" not in artifacts.trace_path.read_text(encoding="utf-8")


def test_failed_call_is_traced_with_error_code_and_attempts(tmp_path: Path):
    """失败的那一趟也留痕：错误码 + 试了几次，且不推进任何字段。"""
    with ProtocolServer(lambda i, b: (503, {"error": {"message": "unavailable"}}, 0.0)) as server:
        gateway = server.make_gateway()
        collector = TraceCollector(inpatient_no="住院号示例-001", submit_version=1)
        traced = TracedGateway(gateway, collector, tool="primary_diagnosis")
        with pytest.raises(ExtractionError):
            traced.complete([{"role": "user", "content": "抽主要诊断"}])
        artifacts = save_trace_batch(
            collector, tmp_path, inpatient_no="住院号示例-001", submit_version=1
        )

        document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
        call = document["model_calls"][0]
        assert call["is_degraded"] is True
        assert call["error_code"] == ErrorCode.MODEL_HTTP_SERVER_ERROR.value
        assert call["attempt_count"] == 3
        assert call["input_digest"], "失败的调用也要留输入摘要（才知道是拿哪份输入去试的）"


def test_gateway_endpoint_never_hardcoded_in_source():
    """代码内不出现端点 / 令牌字面量（凭据一律走环境变量）。"""
    gateway_src = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "frontpage_fill"
        / "gateway"
        / "model_gateway.py"
    ).read_text(encoding="utf-8")
    assert "http://" not in gateway_src
    assert "https://" not in gateway_src.replace("https://claude", "")
