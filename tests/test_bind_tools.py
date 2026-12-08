"""工具契约直绑模型：schema 下发 + 入参校验 + 上下文累积。

请求体走**真实本地 HTTP 服务**（``127.0.0.1`` 随机端口上的 ``ThreadingHTTPServer``），
不是内存替身：抓的是真的发出去的那份 JSON。

锁住四条不变量：

1. **请求体带全量工具 schema**：每一个已登记且可见的工具，其 pydantic 入参
   JSON Schema 都随请求下发，且与工具契约逐字一致。
2. **入参不合规 → 结构化校验失败**：报 ``E2004``，**未执行工具**、未改参数、
   未再发一次模型请求。
3. **上下文追加语义**：追问之后，上一轮的候选与出处锚点仍在上下文里；
   先前消息逐条不被改写。
4. **业务层零厂商 SDK 耦合**：绑定层只认自己的协议载荷与单一网关。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.registry import ToolRegistry, build_default_registry
from frontpage_fill.agent.tool_binding import AgentContext, BoundToolCall, ToolBinding
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.gateway import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MODEL_NAME,
    GatewayConfig,
    ModelGateway,
)
from frontpage_fill.tools.doc_extract import DocExtractTool

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"
SRC = Path(__file__).resolve().parent.parent / "src" / "frontpage_fill"


# —— 真实本地 HTTP 服务 ——


class _ChatHandler(BaseHTTPRequestHandler):
    """把请求转交给测试里给的 responder，并记录收到的请求体。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        self.server.captured.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "body": json.loads(raw),
                "headers": {key.lower(): value for key, value in self.headers.items()},
            }
        )
        status, payload = self.server.responder(len(self.server.captured))  # type: ignore[attr-defined]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args: Any) -> None:  # noqa: D401 - 静音访问日志
        return


Responder = Callable[[int], "tuple[int, dict[str, Any]]"]


@pytest.fixture()
def start_server():
    """起一个真实本地 HTTP 服务；用完自动关。"""
    started: list[tuple[ThreadingHTTPServer, threading.Thread]] = []

    def _start(responder: Responder) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
        server.responder = responder  # type: ignore[attr-defined]
        server.captured = []  # type: ignore[attr-defined]
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.daemon = True
        thread.start()
        started.append((server, thread))
        return server

    yield _start

    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def make_gateway(server: ThreadingHTTPServer) -> ModelGateway:
    """指向本地服务的网关（端点与凭据全走配置面）。"""
    env = {
        ENV_BASE_URL: f"http://127.0.0.1:{server.server_address[1]}/v1",
        ENV_API_KEY: "test-token-not-a-real-secret",
        ENV_MODEL_NAME: "hospital-llm",
    }
    return ModelGateway(GatewayConfig.from_env(env))


def plain_reply(content: str = "好的") -> dict[str, Any]:
    """一条协议正确的普通回复。"""
    return {
        "id": "req_001",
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


def tool_call_reply(name: str, args: dict[str, Any], call_id: str = "call_001") -> dict[str, Any]:
    """一条「模型要调工具」的回复。"""
    return {
        "id": "req_002",
        "object": "chat.completion",
        "created": 1735689600,
        "model": "hospital-llm",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 128, "completion_tokens": 24, "total_tokens": 152},
    }


class CountingDocExtract(DocExtractTool):
    """记自己被调用过几次的文书抽取工具。"""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    def run(self, args, case):  # type: ignore[override]
        self.calls.append(args.model_dump() if hasattr(args, "model_dump") else dict(args))
        return super().run(args, case)


def counting_registry() -> ToolRegistry:
    """登记两个真实取材工具；文书抽取工具带调用计数。"""
    registry = ToolRegistry()
    registry.register("doc_extract", CountingDocExtract)
    registry.register("structured_source", lambda: _dummy_structured())
    return registry


def _dummy_structured():
    from frontpage_fill.tools.structured_source import StructuredSourceTool

    return StructuredSourceTool()


# —— 1. 请求体带全量工具 schema ——


def test_request_body_carries_every_registered_tool_schema(start_server):
    server = start_server(lambda n: (200, plain_reply()))
    gateway = make_gateway(server)
    binding = ToolBinding(build_default_registry())

    gateway.complete(
        [{"role": "user", "content": "抽主要诊断"}],
        tools=binding.declarations(),
    )

    body = server.captured[0]["body"]
    tools = body["tools"]
    assert {spec["function"]["name"] for spec in tools} == set(binding.tool_names())
    assert len(tools) == len(binding.tool_names())
    for spec in tools:
        assert spec["type"] == "function"
        function = spec["function"]
        assert function["name"]
        assert function["description"]
        assert function["parameters"]["type"] == "object"
        assert "properties" in function["parameters"]


def test_schema_in_request_matches_pydantic_contract(start_server):
    """下发的 schema 与工具的 pydantic 契约逐字一致（不是手抄的摘要）。"""
    server = start_server(lambda n: (200, plain_reply()))
    gateway = make_gateway(server)
    binding = ToolBinding(build_default_registry())

    gateway.complete([{"role": "user", "content": "抽"}], tools=binding.declarations())

    tools = {spec["function"]["name"]: spec for spec in server.captured[0]["body"]["tools"]}
    doc = tools["doc_extract"]["function"]
    assert doc["parameters"] == DocExtractTool.args_schema.model_json_schema()
    assert set(doc["parameters"]["required"]) == {"doc_type", "field_name"}
    assert doc["parameters"]["properties"]["doc_type"]["type"] == "string"
    assert doc["parameters"]["additionalProperties"] is False  # extra="forbid" 落到 schema 上


def test_binding_does_not_instantiate_tools_to_declare_schema(start_server):
    """下发 schema 不构造工具：登记 100 个也不实例化。"""
    registry = ToolRegistry()
    for index in range(100):
        registry.register(f"tool_{index}", CountingDocExtract)
    binding = ToolBinding(registry)
    assert len(binding.declarations()) == 100
    assert registry.instantiated_count == 0


def test_whitelisted_registry_only_ships_visible_tools(start_server):
    """白名单裁掉的工具，其 schema 也不下发（模型看不见就调不了）。"""
    registry = build_default_registry()
    registry.restrict(["doc_extract"])
    binding = ToolBinding(registry)
    assert binding.tool_names() == ["doc_extract"]

    server = start_server(lambda n: (200, plain_reply()))
    gateway = make_gateway(server)
    gateway.complete([{"role": "user", "content": "抽"}], tools=binding.declarations())

    tools = server.captured[0]["body"]["tools"]
    assert [spec["function"]["name"] for spec in tools] == ["doc_extract"]


def test_tool_calls_are_parsed_from_reply(start_server):
    """模型给出的工具调用能被取出，arguments 是 JSON 字符串。"""
    server = start_server(
        lambda n: (200, tool_call_reply("doc_extract", {"doc_type": "出院记录", "field_name": "主要诊断"}))
    )
    gateway = make_gateway(server)
    binding = ToolBinding(build_default_registry())

    reply = gateway.complete([{"role": "user", "content": "抽"}], tools=binding.declarations())
    calls = binding.parse_tool_calls(reply)
    assert len(calls) == 1
    assert calls[0].name == "doc_extract"
    assert calls[0].args == {"doc_type": "出院记录", "field_name": "主要诊断"}
    assert calls[0].id == "call_001"


def test_malformed_tool_arguments_are_rejected_without_regex_fallback(start_server):
    """arguments 不是合法 JSON → E5006，不正则兜底。"""
    reply = {
        "id": "req_003",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_002",
                            "type": "function",
                            "function": {"name": "doc_extract", "arguments": "不是 JSON"},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    server = start_server(lambda n: (200, reply))
    gateway = make_gateway(server)
    binding = ToolBinding(build_default_registry())

    result = gateway.complete([{"role": "user", "content": "抽"}], tools=binding.declarations())
    with pytest.raises(ExtractionError) as excinfo:
        binding.parse_tool_calls(result)
    assert excinfo.value.code is ErrorCode.MODEL_RESPONSE_INVALID


# —— 2. 入参校验 ——


def test_invalid_args_rejected_before_tool_runs(start_server):
    """schema 不合意的入参 → E2004，工具没跑，也没再发一次模型请求。"""
    server = start_server(
        lambda n: (200, tool_call_reply("doc_extract", {"wrong_param": "出院记录"}))
    )
    gateway = make_gateway(server)
    registry = counting_registry()
    binding = ToolBinding(registry)

    reply = gateway.complete([{"role": "user", "content": "抽"}], tools=binding.declarations())
    call = binding.parse_tool_calls(reply)[0]

    with pytest.raises(ExtractionError) as excinfo:
        binding.validate_call(call)

    err = excinfo.value
    assert err.code is ErrorCode.TOOL_ARGS_INVALID
    assert err.context["tool"] == "doc_extract"
    assert err.context["tool_invoked"] is False
    assert err.context["args_unchanged"] is True
    assert err.context["errors"], "必须逐条说明哪里不合规"
    # 工具一次都没跑
    assert registry.get("doc_extract").calls == []
    # 也没有再发一次模型请求（不静默重试）
    assert len(server.captured) == 1


def test_invalid_args_are_not_silently_corrected(start_server):
    """模型多给/少给参数都不替它改：参数原样留在错误上下文里。"""
    server = start_server(
        lambda n: (
            200,
            tool_call_reply(
                "doc_extract",
                {"doc_type": "出院记录", "field_name": "主要诊断", "extra_hint": "顺便看看手术"},
            ),
        )
    )
    gateway = make_gateway(server)
    registry = counting_registry()
    binding = ToolBinding(registry)

    reply = gateway.complete([{"role": "user", "content": "抽"}], tools=binding.declarations())
    call = binding.parse_tool_calls(reply)[0]
    with pytest.raises(ExtractionError) as excinfo:
        binding.validate_call(call)

    err = excinfo.value
    assert err.code is ErrorCode.TOOL_ARGS_INVALID
    assert err.context["given_args"]["extra_hint"] == "顺便看看手术"
    assert registry.get("doc_extract").calls == []


def test_valid_args_pass_contract_and_are_normalised(start_server):
    """合规入参通过校验，返回规范化入参。"""
    server = start_server(lambda n: (200, plain_reply()))
    gateway = make_gateway(server)
    registry = counting_registry()
    binding = ToolBinding(registry)

    call = BoundToolCall(
        id="call_003",
        name="doc_extract",
        args={"doc_type": "出院记录", "field_name": "主要诊断"},
    )
    validated = binding.validate_call(call)
    assert validated == {"doc_type": "出院记录", "field_name": "主要诊断"}


def test_unknown_tool_name_is_rejected_explicitly():
    """不认识的名字显式报错，不静默吞掉。"""
    binding = ToolBinding(counting_registry())
    with pytest.raises(ExtractionError) as excinfo:
        binding.validate_call(BoundToolCall(id="call_004", name="no_such_tool", args={}))
    assert excinfo.value.code is ErrorCode.TOOL_UNKNOWN


def test_whitelisted_out_tool_is_rejected():
    """被白名单裁掉的工具不可调用。"""
    registry = counting_registry()
    registry.restrict(["structured_source"])
    binding = ToolBinding(registry)
    with pytest.raises(ExtractionError) as excinfo:
        binding.validate_call(BoundToolCall(id="call_005", name="doc_extract", args={}))
    assert excinfo.value.code is ErrorCode.TOOL_NOT_WHITELISTED


# —— 3. 上下文累积 ——


def test_followup_keeps_previous_candidates_and_evidence():
    """追问之后，上一轮的候选与出处锚点仍在上下文里。"""
    package = load_case_pack(FIXTURE_DIR)
    registry = counting_registry()
    binding = ToolBinding(registry)
    context = AgentContext(system_prompt="你是病案编码助手")

    context.add_user("抽主要诊断")
    tool = registry.get("doc_extract")
    validated = binding.validate_call(
        BoundToolCall(
            id="call_010",
            name="doc_extract",
            args={"doc_type": "出院记录", "field_name": "主要诊断"},
        )
    )
    result = tool.invoke(validated, package)
    context.add_assistant(tool_calls=[BoundToolCall(id="call_010", name="doc_extract", args=validated)])
    context.add_tool_result(BoundToolCall(id="call_010", name="doc_extract", args=validated), result)

    before = context.messages()
    candidate = context.candidate_for("主要诊断")
    assert candidate is not None
    assert candidate.value
    evidence = context.evidence_for("主要诊断")
    assert len(evidence) == 1

    # 追问
    context.ask("为什么主要诊断不是「急性化脓性腹膜炎」？")

    # 先前消息逐条不被改写
    after = context.messages()
    assert len(after) == len(before) + 1
    for old, new in zip(before, after):
        assert old is new

    # 候选与出处仍在
    assert context.candidate_for("主要诊断") is candidate
    assert context.evidence_for("主要诊断") == evidence
    assert context.candidates() == context.candidates()

    # 追问进入消息流，工具结果里带着原文句
    payload = context.payload()
    assert payload[0]["role"] == "system"
    assert payload[-1] == {"role": "user", "content": "为什么主要诊断不是「急性化脓性腹膜炎」？"}
    tool_messages = [item for item in payload if item["role"] == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call_010"
    assert tool_messages[0]["name"] == "doc_extract"
    summary = json.loads(tool_messages[0]["content"])
    assert summary["candidates"][0]["quote"] == evidence[0].quote
    assert summary["candidates"][0]["source_doc"] == evidence[0].doc_type
    assert summary["candidates"][0]["line_no"] == evidence[0].line_no


def test_context_payload_keeps_tool_call_id_for_round_trip():
    """回灌给模型的工具结果必须带 tool_call_id，否则模型对不上号。"""
    context = AgentContext()
    context.add_assistant(
        tool_calls=[BoundToolCall(id="call_020", name="doc_extract", args={"doc_type": "出院记录"})]
    )
    context.add_tool_result(
        BoundToolCall(id="call_020", name="doc_extract", args={"doc_type": "出院记录"}),
        _empty_filled_result(),
    )
    payload = context.payload()
    assert payload[0]["tool_calls"][0]["id"] == "call_020"
    assert payload[0]["tool_calls"][0]["function"]["name"] == "doc_extract"
    assert payload[0]["tool_calls"][0]["type"] == "function"
    assert payload[1]["tool_call_id"] == "call_020"


def _empty_filled_result():
    from frontpage_fill.tools.base import ToolResult

    return ToolResult.filled([])


# —— 4. 零厂商 SDK 耦合 ——


def test_binding_layer_has_no_vendor_sdk_dependency():
    """绑定层不许出现厂商 SDK / 厂商协议字样。"""
    import re

    text = (SRC / "agent" / "tool_binding.py").read_text(encoding="utf-8")
    assert re.search(r"\b(openai|anthropic|langchain|langgraph)\b", text, re.IGNORECASE) is None


def test_binding_layer_only_talks_to_gateway():
    """绑定层不认识 HTTP：端点与凭据只在网关里。"""
    text = (SRC / "agent" / "tool_binding.py").read_text(encoding="utf-8")
    assert "http://" not in text
    assert "https://" not in text
    assert "Authorization" not in text
