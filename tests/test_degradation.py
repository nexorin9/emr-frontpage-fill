"""降级路径与「状态不被误推进」的硬验收。

本文件把任务 39 的四件事钉成用例：

1. **降级路径** —— 模型不可达（连接拒绝）/ 读取超时 / HTTP 5xx /
   结构化校验失败，四类都只交出**原文候选片段与出处位置**：
   不自动选值、不填字段、不提交。
2. **状态不被误推进** —— 降级时整单停在 ``extracting``，**不进**
   ``candidates_ready``；字段态进失败支（``failed``），**不进** ``confirmed``。
3. **提交体为空** —— 降级时提交体为空；确认与提交动作一律被拒（E2801 / E2802）。
4. **恢复** —— 模型恢复后重跑同一单：已解决的栏**不再调模型**
   （不重复计费），同一幂等键**不重复提交**（不重复提交）。

**协议替身说明**：模型面走**真实本地 HTTP 服务**（``ThreadingHTTPServer``，
127.0.0.1 随机端口），用例断言的是「真的发出去过几次」而不是「mock 被调用了
几次」—— 「不重复计费」这条只能靠真实请求数证明。连接拒绝一类用真实已关闭
端口驱动（真连一次、真失败）。院内真实模型端点在本轮**未实连**（凭据不在场）。

**替身工具说明**：本文件里那个 ``SecondaryJudgementTool`` 是**测试替身**，
只用来给续跑用例造「第二栏」，它不参与任何产品判定，也不进产品代码；
产品里的两栏（主要诊断 / 入院病情标志）用的是真工具
（``tools/primary_diagnosis.py``）。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest
from pydantic import BaseModel, Field

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.trace import TraceCollector
from frontpage_fill.degrade import (
    ModelBackedExtraction,
    ModelJob,
    ResumeSnapshot,
    snapshot_path,
)
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.gateway import (
    ENV_API_KEY,
    ENV_BACKOFF_BASE_SECONDS,
    ENV_BACKOFF_MAX_SECONDS,
    ENV_BASE_URL,
    ENV_MAX_RETRIES,
    ENV_MODEL_NAME,
    ENV_TIMEOUT,
    GatewayConfig,
    ModelGateway,
)
from frontpage_fill.models import CasePackage, FieldCandidate, FieldStatus, OrderState
from frontpage_fill.state.idempotency import IdempotencyService, IdempotencyStore
from frontpage_fill.tools.base import BaseTool, ToolArgs, ToolResult
from frontpage_fill.tools.primary_diagnosis import PrimaryDiagnosisTool

FIXTURE = Path(__file__).parent / "fixtures" / "case_pack_demo"

#: 主要诊断的原文句（真出在出院记录里，字符区间在用例里现算，不写死）。
PRIMARY_QUOTE = "急性化脓性阑尾炎（穿孔性）"


# —— 本地模型服务 ——


class ModelServer:
    """127.0.0.1 上的真实 HTTP 服务，记录收到的每一次请求。

    ``behaviour`` 收到「第几次调用」与请求体，返回 ``(状态码, 回包体, 延迟秒数)``。
    """

    def __init__(self, behaviour: Callable[[int, dict], tuple[int, Any, float]]):
        self.behaviour = behaviour
        self.calls: list[dict[str, Any]] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "ModelServer":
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
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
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

    def schema_names(self) -> list[str]:
        """每次请求点的结构化输出契约名（用来断言「哪一栏被调过模型」）。"""
        names: list[str] = []
        for call in self.calls:
            rf = (call["body"] or {}).get("response_format") or {}
            names.append(str((rf.get("json_schema") or {}).get("name") or ""))
        return names

    def make_gateway(self, **env_overrides: str) -> ModelGateway:
        env = {
            ENV_BASE_URL: self.base_url,
            ENV_API_KEY: "test-token-not-a-real-secret",
            ENV_MODEL_NAME: "hospital-llm",
            ENV_BACKOFF_BASE_SECONDS: "0.05",
            ENV_BACKOFF_MAX_SECONDS: "0.2",
            ENV_MAX_RETRIES: "2",
        }
        env.update(env_overrides)
        config = GatewayConfig.from_env(env)
        return ModelGateway(config, transport=httpx.HTTPTransport(trust_env=False))


def _reply(content: str, request_id: str = "req-001") -> dict[str, Any]:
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


def _schema_name(body: dict) -> str:
    rf = (body or {}).get("response_format") or {}
    return str((rf.get("json_schema") or {}).get("name") or "")


def _primary_payload(case: CasePackage) -> dict[str, Any]:
    """按真实原文算出主要诊断候选的出处锚点（不写死字符区间）。"""
    document = next(doc for doc in case.documents if doc.doc_type == "出院记录")
    start = document.text.find(PRIMARY_QUOTE)
    assert start >= 0, "样例病历包里找不到主要诊断原文句"
    return {
        "candidates": [
            {
                "value": PRIMARY_QUOTE,
                "reason": "出院记录「入院诊断」栏写明该诊断",
                "source_doc": document.doc_id,
                "quote": PRIMARY_QUOTE,
                "line_no": document.text.count("\n", 0, start) + 1,
                "char_start": start,
                "char_end": start + len(PRIMARY_QUOTE),
                "confidence": 0.92,
            }
        ],
        "note": "候选，待编码员确认",
    }


def _secondary_payload() -> dict[str, Any]:
    return {"value": "第二栏取值", "reason": "测试替身给出的取值"}


def _behaviour_ok(case: CasePackage) -> Callable[[int, dict], tuple[int, Any, float]]:
    """按请求的结构化契约名给对应回包。"""

    def behaviour(index: int, body: dict) -> tuple[int, Any, float]:
        name = _schema_name(body)
        if name == "PrimaryDiagnosisReply":
            content = json.dumps(_primary_payload(case), ensure_ascii=False)
        else:
            content = json.dumps(_secondary_payload(), ensure_ascii=False)
        return 200, _reply(content, request_id=f"req-{index + 1:03d}"), 0.0

    return behaviour


def _free_port() -> int:
    """取一个当前没人监听的端口（用来真连一次、真失败）。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# —— 测试替身工具（只在测试里用）——


class SecondaryQuery(ToolArgs):
    """第二栏的入参契约。"""

    field_name: str = Field(default="第二栏", description="栏位名")


class SecondaryReply(BaseModel):
    """第二栏的结构化回包。"""

    model_config = {"extra": "forbid"}

    value: str = Field(description="取值")
    reason: str = Field(default="", description="理由")


class SecondaryJudgementTool(BaseTool):
    """**测试替身**：第二栏的模型判定。

    存在的唯一理由：续跑用例需要「两栏、其中一栏失败」的场景，而产品里的两栏
    都各有自己的结构化契约与出处核验，硬凑会让用例失焦。这个替身按产品工具
    的同一份契约写（pydantic 入参 + ``(Payload, Metadata)`` 出参 + 三态），
    走同一个 ``ModelGateway``、同一个真实 HTTP 服务 —— 因此「这一栏被调过模型
    几次」仍然是真实请求数。
    """

    name = "secondary_judgement"
    description = "测试替身：第二栏的模型判定（不参与产品判定）"
    args_schema = SecondaryQuery

    def __init__(self, gateway: Any = None) -> None:
        self.gateway = gateway

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        field_name = str(getattr(args, "field_name", "") or "第二栏")
        if self.gateway is None:
            return ToolResult.failed(
                error_code=ErrorCode.MODEL_CONFIG_INVALID.value,
                reason="模型网关未配置",
                degraded=True,
                raw_excerpts=[],
            )
        try:
            reply = self.gateway.complete(
                [{"role": "user", "content": f"判定{field_name}"}],
                response_schema=SecondaryReply,
            )
        except ExtractionError as err:
            return ToolResult.failed(
                error_code=err.code.value,
                reason=f"[{err.code.value}] {err.message}",
                degraded=True,
                raw_excerpts=[
                    {
                        "source_name": "出院记录.txt",
                        "doc_type": "出院记录",
                        "line_no": 25,
                        "char_start": 472,
                        "char_end": 485,
                        "quote": PRIMARY_QUOTE,
                    }
                ],
            )
        data = getattr(reply, "data", None) or {}
        return ToolResult.filled(
            [
                FieldCandidate(
                    field_name=field_name,
                    value=str(data.get("value") or ""),
                    status=FieldStatus.FILLED,
                    source_tool=self.name,
                    note=f"理由：{data.get('reason', '')}",
                )
            ],
            raw_excerpts=[],
        )


# —— 装配 ——


@pytest.fixture()
def case() -> CasePackage:
    return load_case_pack(FIXTURE)


def _runner(
    gateway: Any,
    *,
    collector: Optional[TraceCollector] = None,
    idempotency: Optional[Any] = None,
    snapshot_dir: Optional[Path] = None,
) -> ModelBackedExtraction:
    return ModelBackedExtraction(
        gateway=gateway,
        collector=collector if collector is not None else TraceCollector(),
        idempotency=idempotency,
        submit_version=1,
        snapshot_dir=snapshot_dir,
    )


def _primary_job(gateway: Any) -> ModelJob:
    return ModelJob(field_name="主要诊断", tool=PrimaryDiagnosisTool(gateway=gateway))


# —— 1. 四类模型故障都降级 ——


@pytest.mark.parametrize(
    ("label", "make_behaviour", "expected_code"),
    [
        ("HTTP 5xx", lambda case: (lambda i, b: (500, {"error": "boom"}, 0.0)), ErrorCode.MODEL_HTTP_SERVER_ERROR.value),
        ("结构化不合规", lambda case: (lambda i, b: (200, _reply("好的，结果是 {...}"), 0.0)), ErrorCode.MODEL_RESPONSE_INVALID.value),
    ],
)
def test_model_failure_degrades_to_raw_excerpts(case, label, make_behaviour, expected_code):
    """模型这一侧出问题时：只交出原文片段与出处位置，不选值、不填字段、不提交。"""
    with ModelServer(make_behaviour(case)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        outcome = runner.run(case, jobs=[_primary_job(gateway)])

    assert outcome.degraded is True, label
    assert outcome.error_code == expected_code, label
    # 整单停在 extracting：不得推进到 candidates_ready
    assert outcome.order_state == OrderState.EXTRACTING.value
    assert runner.order.state is OrderState.EXTRACTING
    # 这一栏没有候选值（failed ≠ absent）
    assert outcome.filled_fields == []
    assert outcome.absent_fields == []
    assert "主要诊断" in outcome.failed_fields
    # 降级时唯一交出去的东西：原文片段 + 出处位置
    assert outcome.raw_excerpts, "降级必须交出原文候选片段与出处位置"
    first = outcome.raw_excerpts[0]
    assert first.get("quote")
    assert first.get("line_no") or first.get("char_start") is not None
    # 没有自动选值
    assert outcome.auto_selected is False
    assert all(candidate.value is None for candidate in outcome.candidates)
    # 字段不进 confirmed，提交体为空
    assert outcome.confirmed_fields == []
    assert outcome.submission_body == []
    assert runner.submission_body() == []


def test_connection_refused_degrades(case):
    """端点不可达（真连一个没人监听的端口）：连不上也要降级，不静默挂住。"""
    port = _free_port()
    config = GatewayConfig.from_env(
        {
            ENV_BASE_URL: f"http://127.0.0.1:{port}/v1",
            ENV_API_KEY: "test-token-not-a-real-secret",
            ENV_MODEL_NAME: "hospital-llm",
        }
    )
    gateway = ModelGateway(config, transport=httpx.HTTPTransport(trust_env=False))
    runner = _runner(gateway)
    outcome = runner.run(case, jobs=[_primary_job(gateway)])

    assert outcome.degraded is True
    assert outcome.error_code == ErrorCode.MODEL_CONNECT_FAILED.value
    assert outcome.order_state == OrderState.EXTRACTING.value
    assert outcome.submission_body == []


def test_read_timeout_degrades(case):
    """读取超时：等服务端真睡一会儿，客户端超时先到 → 归类为超时并降级。"""
    with ModelServer(lambda i, b: (200, _reply("{}"), 1.5)) as server:
        gateway = server.make_gateway(**{ENV_TIMEOUT: "0.3"})
        runner = _runner(gateway)
        outcome = runner.run(case, jobs=[_primary_job(gateway)])

    assert outcome.degraded is True
    assert outcome.error_code == ErrorCode.MODEL_READ_TIMEOUT.value
    assert outcome.order_state == OrderState.EXTRACTING.value


# —— 2. 状态不被误推进 ——


def test_degraded_order_stays_extracting_and_records_reason(case):
    """降级时整单停在 extracting；降级原因登记但不推进状态。"""
    with ModelServer(lambda i, b: (500, {"error": "boom"}, 0.0)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        outcome = runner.run(case, jobs=[_primary_job(gateway)])

    order = runner.order
    assert order.state is OrderState.EXTRACTING
    # 迁移历史：只有 received → extracting 一条推进，其余是「登记但不推进」
    advanced = [item for item in order.history if item.from_state != item.to_state]
    assert len(advanced) == 1
    assert (advanced[0].from_state, advanced[0].to_state) == (
        OrderState.RECEIVED.value,
        OrderState.EXTRACTING.value,
    )
    assert order.record.error_code == outcome.error_code
    assert order.record.note
    # 不得进 candidates_ready（及其后的任何一态）
    for forbidden in (
        OrderState.CANDIDATES_READY,
        OrderState.CONFIRMING,
        OrderState.SUBMITTING,
        OrderState.SUBMITTED,
    ):
        assert order.state is not forbidden


def test_degraded_field_lands_in_failed_state_not_confirmed(case):
    """降级栏位的字段态是失败支（failed），不是 confirmed，也不是 absent。"""
    with ModelServer(lambda i, b: (500, {"error": "boom"}, 0.0)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        runner.run(case, jobs=[_primary_job(gateway)])

    outcome = runner.gate.field_outcome("主要诊断")
    assert outcome is not None
    assert outcome.status is FieldStatus.FAILED
    assert outcome.failed is True
    assert outcome.absent is False
    assert runner.gate.confirmed_fields() == []


def test_degraded_blocks_confirm_and_submit(case):
    """降级中：确认被拒（E2801）、提交被拒（E2802），提交函数一次都没被调用。"""
    with ModelServer(lambda i, b: (500, {"error": "boom"}, 0.0)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        runner.run(case, jobs=[_primary_job(gateway)])

    with pytest.raises(ExtractionError) as confirm_err:
        runner.confirm("主要诊断", "adopt", confirmed_by="李编码员")
    assert confirm_err.value.code is ErrorCode.DEGRADED_CONFIRM_BLOCKED

    sent: list[Any] = []

    def submit_fn(payload: Any) -> dict[str, Any]:
        sent.append(payload)
        return {
            "case_no": "病案号示例-001",
            "submit_version": 1,
            "receipt_no": "回执号-001",
            "status": "accepted",
        }

    with pytest.raises(ExtractionError) as submit_err:
        runner.submit({"字段名": "主要诊断", "值": PRIMARY_QUOTE}, submit_fn=submit_fn)
    assert submit_err.value.code is ErrorCode.DEGRADED_SUBMIT_BLOCKED
    assert sent == [], "降级中不得发出任何提交"


def test_degraded_records_model_call_as_degraded(case):
    """降级的那次模型调用要留痕（is_degraded=true + 错误码），事后看得出「模型没答」。"""
    collector = TraceCollector()
    with ModelServer(lambda i, b: (500, {"error": "boom"}, 0.0)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway, collector=collector)
        runner.run(case, jobs=[_primary_job(gateway)])

    degraded_calls = [item for item in collector.model_calls if item.is_degraded]
    assert degraded_calls, "降级调用必须留痕"
    assert degraded_calls[0].error_code == ErrorCode.MODEL_HTTP_SERVER_ERROR.value
    tool_calls = [item for item in collector.tool_calls if item.tool == "primary_diagnosis"]
    assert tool_calls and tool_calls[0].is_degraded is True


# —— 3. 恢复：续跑不重复计费、不重复提交 ——


def test_resume_reuses_resolved_fields_without_recalling_model(case, tmp_path):
    """模型恢复后重跑同一单：已解决的栏不再调模型（不重复计费），只补那一栏。"""
    state = {"fail_secondary": True}

    def behaviour(index: int, body: dict) -> tuple[int, Any, float]:
        name = _schema_name(body)
        if name == "PrimaryDiagnosisReply":
            content = json.dumps(_primary_payload(case), ensure_ascii=False)
            return 200, _reply(content, request_id=f"req-{index + 1:03d}"), 0.0
        if state["fail_secondary"]:
            return 500, {"error": "boom"}, 0.0
        content = json.dumps(_secondary_payload(), ensure_ascii=False)
        return 200, _reply(content, request_id=f"req-{index + 1:03d}"), 0.0

    with ModelServer(behaviour) as server:
        gateway = server.make_gateway()
        collector = TraceCollector()
        runner = _runner(gateway, collector=collector, snapshot_dir=tmp_path)
        jobs = [
            _primary_job(gateway),
            ModelJob(field_name="第二栏", tool=SecondaryJudgementTool(gateway=gateway)),
        ]

        # 第一趟：主要诊断成功，第二栏降级
        first = runner.run(case, jobs=jobs)
        assert first.degraded is True
        assert first.filled_fields == ["主要诊断"]
        assert "第二栏" in first.failed_fields
        calls_after_first = len(server.calls)

        # 快照落盘（跨进程续跑要用）
        snapshot_file = Path(first.snapshot_path)
        assert snapshot_file.exists()
        snapshot = ResumeSnapshot.read(snapshot_file)
        assert "主要诊断" in snapshot.resolved_fields()
        assert "第二栏" not in snapshot.resolved_fields()

        # 模型恢复
        state["fail_secondary"] = False

        # 第二趟：从快照续跑
        resumed = runner.resume(case, jobs=jobs, snapshot=snapshot_file)

        # 不重复计费：第二趟只补了失败的那一栏，主要诊断没再调模型
        assert len(server.calls) - calls_after_first == 1
        assert server.schema_names()[calls_after_first:] == ["SecondaryReply"]
        assert resumed.reused_fields == ["主要诊断"]
        assert resumed.invoked_fields == ["第二栏"]

        # 恢复后不降级：整单推进到 candidates_ready（此时才允许人工确认）
        assert resumed.degraded is False
        assert resumed.order_state == OrderState.CANDIDATES_READY.value
        assert resumed.failed_fields == []
        assert resumed.filled_fields == ["主要诊断", "第二栏"]


def test_resume_in_process_reuses_previous_outcome(case):
    """同一进程内续跑：直接用上一轮的结果对象复用候选，一样不重复调模型。"""
    state = {"fail_secondary": True}

    def behaviour(index: int, body: dict) -> tuple[int, Any, float]:
        name = _schema_name(body)
        if name == "PrimaryDiagnosisReply":
            content = json.dumps(_primary_payload(case), ensure_ascii=False)
            return 200, _reply(content, request_id=f"req-{index + 1:03d}"), 0.0
        if state["fail_secondary"]:
            return 500, {"error": "boom"}, 0.0
        content = json.dumps(_secondary_payload(), ensure_ascii=False)
        return 200, _reply(content, request_id=f"req-{index + 1:03d}"), 0.0

    with ModelServer(behaviour) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        jobs = [
            _primary_job(gateway),
            ModelJob(field_name="第二栏", tool=SecondaryJudgementTool(gateway=gateway)),
        ]
        first = runner.run(case, jobs=jobs)
        calls_after_first = len(server.calls)
        state["fail_secondary"] = False

        resumed = runner.resume(case, jobs=jobs, previous=first)

        assert len(server.calls) - calls_after_first == 1
        assert resumed.reused_fields == ["主要诊断"]
        assert resumed.degraded is False


def test_resume_without_previous_state_is_rejected(case):
    """续跑必须有上一轮的结论可依，否则报错（不假装是续跑）。"""
    with ModelServer(_behaviour_ok(case)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        with pytest.raises(ExtractionError) as err:
            runner.resume(case, jobs=[_primary_job(gateway)])
        assert err.value.code is ErrorCode.DEGRADE_STATE_INVALID


def test_same_idempotency_key_is_not_submitted_twice(case, tmp_path):
    """同一幂等键第二次提交不再发请求（不重复提交）：平台侧只落一份首页。"""
    with ModelServer(_behaviour_ok(case)) as server:
        gateway = server.make_gateway()
        service = IdempotencyService(store=IdempotencyStore(db_path=tmp_path / "idem.sqlite3"))
        runner = _runner(gateway, idempotency=service)
        outcome = runner.run(case, jobs=[_primary_job(gateway)])
        assert outcome.degraded is False

        runner.confirm("主要诊断", "adopt", confirmed_by="李编码员")
        sent: list[Any] = []

        def submit_fn(key: Any) -> dict[str, Any]:
            sent.append(key)
            return {
                "case_no": "病案号示例-001",
                "submit_version": 1,
                "receipt_no": "回执号-001",
                "status": "accepted",
            }

        payload = {"字段名": "主要诊断", "值": PRIMARY_QUOTE}
        first = runner.submit(payload, submit_fn=submit_fn, inpatient_no="住院号示例-001")
        second = runner.submit(payload, submit_fn=submit_fn, inpatient_no="住院号示例-001")

        assert len(sent) == 1, "同一幂等键不得发出第二次提交"
        assert first["replayed"] is False
        assert second["replayed"] is True
        assert second["receipt"]["receipt_no"] == first["receipt"]["receipt_no"]


def test_submit_with_unconfirmed_fields_is_refused(case):
    """未确认字段不进提交体：没有确认过就提交不了。"""
    with ModelServer(_behaviour_ok(case)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway)
        runner.run(case, jobs=[_primary_job(gateway)])
        sent: list[Any] = []

        with pytest.raises(ExtractionError) as err:
            runner.submit(
                {"字段名": "主要诊断", "值": PRIMARY_QUOTE},
                submit_fn=lambda payload: sent.append(payload) or {},
                inpatient_no="住院号示例-001",
            )
        assert err.value.code is ErrorCode.STATE_PRECONDITION_FAILED
        assert sent == []


# —— 4. 续跑快照 ——


def test_cli_degrade_exits_4_and_writes_artifacts(tmp_path, monkeypatch):
    """CLI 入口：模型端点没配 → 降级 → 退出码 4，产物落盘，提交体为空。"""
    from frontpage_fill.cli import main as cli_main

    for name in (ENV_BASE_URL, ENV_API_KEY, ENV_MODEL_NAME):
        monkeypatch.setenv(name, "")

    code = cli_main(
        [
            "degrade",
            "--case",
            str(FIXTURE),
            "--out",
            str(tmp_path),
        ]
    )
    assert code == 4

    report = json.loads((tmp_path / "degradation.json").read_text(encoding="utf-8"))
    assert report["degraded"] is True
    assert report["order_state"] == OrderState.EXTRACTING.value
    assert report["submission_body"] == []
    assert report["confirmed_fields"] == []
    assert report["auto_selected"] is False
    assert report["raw_excerpts"], "降级必须交出原文片段与出处位置"
    # 续跑快照落盘（跨进程续跑要用）
    snapshot_file = tmp_path / "resume-住院号示例-001-v1.json"
    assert snapshot_file.exists()


def test_snapshot_roundtrip_keeps_candidates(case, tmp_path):
    """快照存的是候选值与出处（带原文句），读回来逐字相等。"""
    with ModelServer(_behaviour_ok(case)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway, snapshot_dir=tmp_path)
        outcome = runner.run(case, jobs=[_primary_job(gateway)])

    assert not outcome.degraded
    path = snapshot_path(tmp_path, "住院号示例-001", 1)
    assert path.exists()
    snapshot = ResumeSnapshot.read(path)
    reusable = snapshot.reusable()
    assert "主要诊断" in reusable
    candidate = reusable["主要诊断"][0]
    assert candidate.value == PRIMARY_QUOTE
    assert candidate.evidence is not None
    assert candidate.evidence.quote == PRIMARY_QUOTE
    # 快照可被读成字典再读回来（跨进程续跑只拿得到文件）
    again = ResumeSnapshot.from_dict(json.loads(path.read_text(encoding="utf-8")))
    assert again.resolved_fields() == snapshot.resolved_fields()


def test_broken_snapshot_is_rejected(tmp_path):
    """快照读不动 / 结构非法都显式报错，不静默退回「空快照」。"""
    broken = tmp_path / "resume-坏.json"
    broken.write_text("{不是 JSON", encoding="utf-8")
    with pytest.raises(ExtractionError) as err:
        ResumeSnapshot.read(broken)
    assert err.value.code is ErrorCode.DEGRADE_STATE_INVALID

    wrong = tmp_path / "resume-错.json"
    wrong.write_text(json.dumps({"fields": []}), encoding="utf-8")
    with pytest.raises(ExtractionError) as err:
        ResumeSnapshot.read(wrong)
    assert err.value.code is ErrorCode.DEGRADE_STATE_INVALID


def test_failed_field_is_not_reusable(case, tmp_path):
    """失败栏不进快照的可复用部分：续跑时它必须重试（否则等于把失败当完成）。"""
    with ModelServer(lambda i, b: (500, {"error": "boom"}, 0.0)) as server:
        gateway = server.make_gateway()
        runner = _runner(gateway, snapshot_dir=tmp_path)
        outcome = runner.run(case, jobs=[_primary_job(gateway)])

    assert outcome.degraded is True
    snapshot = ResumeSnapshot.read(Path(outcome.snapshot_path))
    assert snapshot.degraded is True
    assert snapshot.error_code == outcome.error_code
    assert "主要诊断" not in snapshot.resolved_fields()
