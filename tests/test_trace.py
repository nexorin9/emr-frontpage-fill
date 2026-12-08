"""取材轨迹与模型调用元数据落盘：工具调用 + 模型调用逐条留痕，同批落审计行。

这一层是「事后说得清」的底座：质控岗与内审追问的不是「跑没跑」，
而是「这一栏当时凭什么那么填」—— 轨迹说「这次取材做了什么」，
逐字段审计行说「这一栏最后填成了什么」，两者必须成对留着。

锁住七条不变量：

1. **跑完一份病历包就有可解析的轨迹 JSON**（真实病历包 + 真实编排器，
   不是手写的假轨迹），里面含 ``tool_calls``；
2. **模型调用也留痕**：耗时 / token 数 / 请求 id / 输入摘要哈希 /
   结构化结果哈希 / 是否降级，逐条可查（模型这一段走**真实本地 HTTP 服务**
   + 真实 ``ModelGateway``，抓的是真发出去的那次请求）；
3. **降级调用标 ``is_degraded=true``**：端点 5xx 时既留痕又把异常原样抛出，
   业务层的降级路径不被绕过；
4. **轨迹与审计行同批落盘，文件名带住院号 + 提交版本**；
5. **轨迹里只有摘要哈希、不含原文**（轨迹要能外发做质量复盘）；
6. **缺住院号 / 版本非法 → 显式报错**，不静默出一个无名轨迹；
7. **同单同版本的历次运行并进同一份轨迹**（模型不可达 → 重试 → 恢复，
   三趟在轨迹里各留一条，事后数得清「这一栏试了几次」）。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator
from frontpage_fill.agent.registry import build_default_registry
from frontpage_fill.agent.trace import (
    TRACE_FORMAT_VERSION,
    TraceCollector,
    TracedGateway,
    audit_filename,
    digest_of,
    save_trace_batch,
    trace_filename,
)
from frontpage_fill.audit.ledger import AuditLedger
from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.gateway import GatewayConfig, ModelGateway

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"

#: 出院记录里的一句原文 —— 用来断言「轨迹里没有原文，只有摘要哈希」。
SOURCE_QUOTE = "急性化脓性阑尾炎（穿孔性）"


# —— 真实本地 HTTP 服务（OpenAI-compatible 回包）——


class _ChatHandler(BaseHTTPRequestHandler):
    """把请求转交给测试里给的 responder，并记录收到的请求体。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        self.server.captured.append(  # type: ignore[attr-defined]
            {"path": self.path, "body": json.loads(raw)}
        )
        status, payload = self.server.responder(len(self.server.captured))  # type: ignore[attr-defined]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # noqa: D102 - 静音访问日志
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


def chat_reply(content: Any, *, request_id: str = "srv-1") -> dict[str, Any]:
    """OpenAI-compatible 对话补全回包。"""
    return {
        "id": request_id,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(content, ensure_ascii=False)},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
    }


def make_gateway(server: ThreadingHTTPServer) -> ModelGateway:
    """指向本地服务的真实模型网关（绕开系统代理，避免被环境变量带偏）。"""
    host, port = server.server_address[0], server.server_address[1]
    config = GatewayConfig(
        base_url=f"http://{host}:{port}/v1",
        api_key="test-key",
        model="test-model",
        timeout=5.0,
    )
    return ModelGateway(config, transport=httpx.HTTPTransport(trust_env=False))


@pytest.fixture()
def package():
    return load_case_pack(FIXTURE_DIR)


def run_orchestrator(package):
    """跑一遍真实编排（确定性规划器，不调模型）。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    return orchestrator.run(package)


# —— 1. 工具调用留痕 ——


def test_case_pack_run_produces_parsable_trace_with_tool_calls(tmp_path, package):
    state = run_orchestrator(package)
    collector = TraceCollector(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        label="extract",
    )
    collector.begin_run("extract")
    merged = collector.ingest_tool_calls(state.tool_calls)

    assert merged == len(state.tool_calls) >= 1
    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=1,
        case_digest=digest_of(package.to_dict()),
    )

    document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    assert document["trace_format_version"] == TRACE_FORMAT_VERSION
    assert document["inpatient_no"] == package.inpatient_no
    assert document["submit_version"] == 1
    assert document["tool_calls"], "轨迹里必须留得住这次取材的工具调用"
    first = document["tool_calls"][0]
    assert first["tool"]
    assert first["status"] in ("filled", "absent", "failed")
    assert first["elapsed_ms"] >= 0
    assert first["call_id"].startswith("tc-")
    # 编排跑了几趟、轨迹里留了几条运行标记
    assert document["runs"] and document["runs"][0]["label"] == "extract"
    assert document["summary"]["tool_call_count"] == len(state.tool_calls)


def test_trace_filename_carries_inpatient_no_and_submit_version(tmp_path, package):
    collector = TraceCollector(inpatient_no=package.inpatient_no)
    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=3,
    )
    assert artifacts.trace_path.name == trace_filename(package.inpatient_no, 3)
    assert package.inpatient_no in artifacts.trace_path.name
    assert artifacts.trace_path.name.endswith("-v3.json")


# —— 2. 模型调用留痕 ——


def test_model_call_is_recorded_with_usage_and_digests(start_server, package):
    server = start_server(lambda n: (200, chat_reply({"candidates": [], "note": "无"})))
    collector = TraceCollector(inpatient_no=package.inpatient_no, case_no=package.case_no)
    gateway = TracedGateway(
        make_gateway(server),
        collector,
        tool="primary_diagnosis",
        field_name="主要诊断",
    )

    reply = gateway.complete(
        [{"role": "user", "content": "从出院记录里挑主要诊断候选"}],
        response_schema=None,
    )

    assert reply.data is None
    assert len(collector.model_calls) == 1
    call = collector.model_calls[0]
    assert call.tool == "primary_diagnosis"
    assert call.field_name == "主要诊断"
    assert call.request_id == "srv-1"
    assert call.model == "test-model"
    assert call.prompt_tokens == 120
    assert call.completion_tokens == 40
    assert call.total_tokens == 160
    assert call.elapsed_ms >= 0
    assert call.input_digest and call.output_digest
    assert call.is_degraded is False
    # 服务端确实收到了这一次请求（不是内存替身）
    assert len(server.captured) == 1
    assert server.captured[0]["path"] == "/v1/chat/completions"


def test_model_call_digest_is_stable_and_input_sensitive(start_server):
    server = start_server(lambda n: (200, chat_reply({"candidates": [], "note": "无"})))
    collector = TraceCollector(inpatient_no="住院号示例-001")
    gateway = TracedGateway(make_gateway(server), collector)

    gateway.complete([{"role": "user", "content": "第一段输入"}])
    gateway.complete([{"role": "user", "content": "第二段输入"}])

    first, second = collector.model_calls
    assert first.input_digest != second.input_digest, "输入不同，摘要哈希必须不同"
    assert len(first.input_digest) == 16


# —— 3. 降级调用标 is_degraded ——


def test_server_error_is_recorded_as_degraded_and_reraised(start_server):
    server = start_server(lambda n: (500, {"error": "upstream boom"}))
    collector = TraceCollector(inpatient_no="住院号示例-001")
    gateway = TracedGateway(make_gateway(server), collector)

    with pytest.raises(ExtractionError) as excinfo:
        gateway.complete([{"role": "user", "content": "挑主要诊断候选"}])

    assert excinfo.value.code is ErrorCode.MODEL_HTTP_SERVER_ERROR
    assert len(collector.model_calls) == 1
    call = collector.model_calls[0]
    assert call.is_degraded is True
    assert call.error_code == ErrorCode.MODEL_HTTP_SERVER_ERROR.value
    assert call.error_message
    assert call.input_digest, "失败的调用也要留输入摘要（才知道是拿哪份输入去试的）"


def test_unreachable_model_is_recorded_as_degraded():
    collector = TraceCollector(inpatient_no="住院号示例-001")
    config = GatewayConfig(
        base_url="http://127.0.0.1:9/v1",
        api_key="test-key",
        model="test-model",
        timeout=1.0,
    )
    gateway = TracedGateway(
        ModelGateway(config, transport=httpx.HTTPTransport(trust_env=False)),
        collector,
    )

    with pytest.raises(ExtractionError):
        gateway.complete([{"role": "user", "content": "挑主要诊断候选"}])

    assert collector.model_calls[0].is_degraded is True
    assert collector.model_calls[0].error_code == ErrorCode.MODEL_CONNECT_FAILED.value


def test_unusable_output_is_marked_degraded_with_its_own_code(start_server):
    """模型调通了、但产出不可用：降级码与「压根没调通」分开。"""
    server = start_server(lambda n: (200, chat_reply({"candidates": [], "note": "无"})))
    collector = TraceCollector(inpatient_no="住院号示例-001")
    gateway = TracedGateway(make_gateway(server), collector)

    gateway.complete([{"role": "user", "content": "挑主要诊断候选"}])
    marked = collector.degrade_last_model_call("候选出处对不上原文，人工核对")

    assert marked is not None
    assert marked.is_degraded is True
    assert marked.error_code == ErrorCode.TRACE_OUTPUT_UNUSABLE.value
    assert "人工核对" in marked.error_message
    assert collector.model_calls[-1].is_degraded is True


# —— 4. 轨迹与审计行同批落盘 ——


def test_trace_and_audit_rows_are_saved_in_one_batch(tmp_path, package):
    """一次调用把轨迹与逐字段审计行一起写出去，文件名带住院号 + 提交版本。"""
    state = run_orchestrator(package)
    collector = TraceCollector(inpatient_no=package.inpatient_no, case_no=package.case_no)
    collector.begin_run("extract")
    collector.ingest_tool_calls(state.tool_calls)

    # 审计行来自真实的确认动作（不是手写的假行）
    gate = ConfirmationGate(operator="李编码员")
    gate.load(state.candidates)
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    ledger: AuditLedger = gate.audit
    assert len(ledger) == 1

    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=2,
        ledger=ledger,
    )

    assert artifacts.audit_path is not None
    assert artifacts.audit_path.exists()
    assert artifacts.audit_path.name == audit_filename(package.inpatient_no, 2)
    assert artifacts.audit_rows == 1

    document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    assert document["audit"]["file"] == artifacts.audit_path.name
    assert document["audit"]["rows"] == 1

    # 审计行与轨迹成对：CSV 表头齐全，且记的是同一栏
    csv_text = artifacts.audit_path.read_text(encoding="utf-8-sig")
    assert "主要诊断" in csv_text
    assert "李编码员" in csv_text


def test_audit_section_is_explicit_when_no_audit_rows(tmp_path, package):
    """没有审计行时也要写清楚「本批无审计行」，而不是悄悄不写。"""
    collector = TraceCollector(inpatient_no=package.inpatient_no)
    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=1,
    )
    assert artifacts.audit_path is None
    document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    assert document["audit"] == {"file": "", "rows": 0}


def test_audit_row_is_kept_out_of_the_trace_body(tmp_path, package):
    """审计行归审计文件，轨迹里不留逐字段明细（各归各的，不互相复制）。"""
    gate = ConfirmationGate(operator="李编码员")
    gate.load(run_orchestrator(package).candidates)
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    collector = TraceCollector(inpatient_no=package.inpatient_no)
    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=1,
        ledger=gate.audit,
    )
    document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    assert "audit_rows" not in document
    assert document["audit"]["rows"] == 1


# —— 5. 轨迹只留摘要哈希、不留原文 ——


def test_trace_contains_digests_but_no_source_text(tmp_path, package):
    state = run_orchestrator(package)
    collector = TraceCollector(inpatient_no=package.inpatient_no)
    collector.ingest_tool_calls(state.tool_calls)
    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=1,
        case_digest=digest_of(package.to_dict()),
    )

    raw = artifacts.trace_path.read_text(encoding="utf-8")
    assert SOURCE_QUOTE not in raw, "轨迹里不得出现病历原文（轨迹要能外发做质量复盘）"
    # 摘要在，但原文不在
    assert document_digests(artifacts.trace_path)


def document_digests(trace_path: Path) -> bool:
    """轨迹里至少要有一个摘要哈希字段。"""
    document = json.loads(trace_path.read_text(encoding="utf-8"))
    if document.get("case_digest"):
        return True
    return any(item.get("input_digest") for item in document.get("model_calls", []))


# —— 6. 缺住院号 / 版本非法 → 显式报错 ——


def test_missing_inpatient_no_is_rejected(tmp_path):
    collector = TraceCollector()
    with pytest.raises(ExtractionError) as excinfo:
        save_trace_batch(collector, tmp_path, inpatient_no="", submit_version=1)
    assert excinfo.value.code is ErrorCode.TRACE_IDENTITY_MISSING


def test_invalid_submit_version_is_rejected(tmp_path):
    collector = TraceCollector(inpatient_no="住院号示例-001")
    with pytest.raises(ExtractionError) as excinfo:
        save_trace_batch(collector, tmp_path, inpatient_no="住院号示例-001", submit_version=0)
    assert excinfo.value.code is ErrorCode.TRACE_VERSION_INVALID


def test_file_name_sanitisation_keeps_chinese_and_avoids_collisions(tmp_path):
    """住院号里的中文保留；两个不同住院号 sanitize 后不撞文件名。"""
    from frontpage_fill.agent.trace import safe_name_part

    assert safe_name_part("住院号示例-001") == "住院号示例-001"
    assert "/" not in safe_name_part("a/b")
    assert safe_name_part("a/b") != safe_name_part("a\\b")


# —— 7. 同单同版本的历次运行并进同一份轨迹 ——


def test_runs_of_same_order_accumulate_in_one_trace(tmp_path, package):
    for _ in range(2):
        state = run_orchestrator(package)
        collector = TraceCollector(inpatient_no=package.inpatient_no)
        collector.begin_run("extract")
        collector.ingest_tool_calls(state.tool_calls)
        artifacts = save_trace_batch(
            collector,
            tmp_path,
            inpatient_no=package.inpatient_no,
            submit_version=1,
        )

    document = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    assert len(document["runs"]) == 2, "同一单跑两趟，轨迹里该有两趟"
    assert document["summary"]["tool_call_count"] == 2 * len(state.tool_calls)


# —— 8. 往返解析 ——


def test_collector_round_trips_through_disk(tmp_path, package):
    collector = TraceCollector(inpatient_no=package.inpatient_no, case_no=package.case_no)
    collector.begin_run("extract")
    collector.record_tool(tool="doc_extract", field_name="主要诊断", status="filled", elapsed_ms=1.5)
    collector.record_model(
        tool="primary_diagnosis",
        field_name="主要诊断",
        request_id="srv-9",
        total_tokens=42,
        is_degraded=True,
        error_code="E2703",
    )
    artifacts = save_trace_batch(
        collector,
        tmp_path,
        inpatient_no=package.inpatient_no,
        submit_version=1,
    )

    restored = TraceCollector.from_dict(
        json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    )
    assert len(restored.tool_calls) == 1
    assert len(restored.model_calls) == 1
    assert restored.model_calls[0].request_id == "srv-9"
    assert restored.model_calls[0].is_degraded is True
    assert restored.model_calls[0].error_code == "E2703"
    assert restored.inpatient_no == package.inpatient_no


# —— 9. CLI 端到端 ——


def test_cli_extract_writes_the_trace_batch(tmp_path):
    """CLI 跑一次取材，轨迹批次文件按住院号 + 提交版本落盘。"""
    project_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "frontpage_fill.cli",
            "extract",
            "--case",
            str(FIXTURE_DIR),
            "--out",
            str(tmp_path),
        ],
        cwd=project_root,
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "PYTHONPATH": str(project_root / "src")},
    )
    assert result.returncode == 0, result.stdout + result.stderr

    batches = list(tmp_path.glob("trace-*-v1.json"))
    assert len(batches) == 1, f"轨迹批次应按住院号 + 版本落一份，实际：{list(tmp_path.iterdir())}"
    document = json.loads(batches[0].read_text(encoding="utf-8"))
    assert document["tool_calls"], "CLI 跑完的取材必须留下工具调用留痕"
    assert document["model_calls"] == [], "确定性取材这一趟没调模型"
    assert document["summary"]["tool_call_count"] == len(document["tool_calls"])
