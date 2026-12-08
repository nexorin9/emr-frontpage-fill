"""按名派发 + 非法工具名显式拒绝 + 重试上限的验收用例。

锁住本轮「模型驱动的执行节点」的三条语义：

1. **按名派发**：模型给出工具名 → 注册表查表 → 执行 → 出参回灌下一轮上下文
   （机制来源：``github_ref/MedRAX/medrax/agent/agent.py:133-166``）；
2. **非法工具名显式拒绝**：不认识的名字给**明确错误**并要求重试，重试次数上限
   ≤2；用尽即把整单标为**可恢复失败**，不静默空转
   （源实现只回灌一句 ``invalid tool, please retry``，且没有上限）；
3. **工具异常不吞**：异常转成该工具的字段级 failed，其余工具继续产出候选，
   异常对象原样留着可重抛。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import Field

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.dispatch import (
    MAX_DISPATCH_RETRIES,
    ToolDispatcher,
    ensure_field_candidates,
    resolve_field_name,
)
from frontpage_fill.agent.registry import ToolRegistry, build_default_registry
from frontpage_fill.agent.tool_binding import AgentContext, BoundToolCall
from frontpage_fill.errors import ErrorCode
from frontpage_fill.models import CasePackage, FieldStatus, OrderState
from frontpage_fill.state.order_state import OrderStateMachine
from frontpage_fill.tools.base import BaseTool, ToolArgs, ToolResult

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"


# —— 测试用工具 ——


class DiagnosisQuery(ToolArgs):
    """出院诊断查询入参契约。"""

    role: str = Field("primary", description="主要诊断 / 其他诊断")


class DiagnosisTool(BaseTool):
    """结构化出院诊断来源（派发用例的「合法工具」）。"""

    name = "diagnosis_tool"
    description = "读出院诊断"
    args_schema = DiagnosisQuery

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, args, case: CasePackage) -> ToolResult:
        self.calls.append(args.model_dump())
        return ToolResult.filled(
            [
                self.build_candidate(
                    "主要诊断",
                    "急性化脓性阑尾炎（穿孔性）",
                    basis="出院诊断（结构化）",
                    confidence=0.93,
                )
            ]
        )


class BoomTool(BaseTool):
    """一调用就炸的工具（派发用例的「异常工具」）。"""

    name = "boom_tool"
    description = "故意抛异常的工具"
    args_schema = ToolArgs

    def run(self, args, case: CasePackage) -> ToolResult:
        raise RuntimeError("数据库连接池耗尽")


class EmptyTool(BaseTool):
    """出参违约的工具：返回的不是统一形状 ``(Payload, Metadata)``（E2005）。"""

    name = "empty_tool"
    description = "出参违约的工具"
    args_schema = ToolArgs

    def run(self, args, case: CasePackage) -> ToolResult:
        return {"candidates": []}  # type: ignore[return-value]


def build_registry() -> ToolRegistry:
    registry = build_default_registry()
    registry.register("diagnosis_tool", DiagnosisTool)
    registry.register("boom_tool", BoomTool)
    registry.register("empty_tool", EmptyTool)
    return registry


@pytest.fixture()
def case() -> CasePackage:
    return load_case_pack(FIXTURE_DIR)


def make_dispatcher(case: CasePackage, **kwargs) -> tuple[ToolDispatcher, AgentContext]:
    context = AgentContext()
    dispatcher = ToolDispatcher(build_registry(), context, case, **kwargs)
    return dispatcher, context


# —— 按名派发 ——


def test_valid_tool_name_hits_correct_tool_and_fills_context(case):
    """合法工具名 → 命中正确工具 → 出参回灌上下文（下一轮模型看得见）。"""
    dispatcher, context = make_dispatcher(case)
    call = BoundToolCall(id="call_001", name="diagnosis_tool", args={"role": "primary"}, field_name="主要诊断")

    outcome = dispatcher.dispatch(call)

    assert outcome.tool_invoked is True
    assert outcome.status is FieldStatus.FILLED
    assert outcome.error_code == ""
    assert outcome.retry_requested is False
    assert [c.field_name for c in outcome.candidates] == ["主要诊断"]
    assert outcome.candidates[0].value == "急性化脓性阑尾炎（穿孔性）"

    # 出参已回灌上下文：一条 role=tool 的消息，带 tool_call_id
    messages = context.messages()
    assert len(messages) == 1
    assert messages[0].role == "tool"
    assert messages[0].tool_call_id == "call_001"
    assert messages[0].name == "diagnosis_tool"
    assert "主要诊断" in messages[0].content

    # 字段级候选进了上下文候选池（不是只在 outcome 里）
    assert context.candidate_for("主要诊断") is not None
    assert dispatcher.candidates[0].field_name == "主要诊断"

    # 轨迹可查
    assert dispatcher.trace[-1]["tool"] == "diagnosis_tool"
    assert dispatcher.trace[-1]["status"] == "filled"


def test_dispatch_all_runs_every_call_in_order(case):
    """一轮里的多个调用逐个派发，出参按顺序回灌。"""
    dispatcher, context = make_dispatcher(case)
    calls = [
        BoundToolCall(id="call_001", name="diagnosis_tool", args={"role": "primary"}, field_name="主要诊断"),
        BoundToolCall(id="call_002", name="doc_extract", args={"doc_type": "出院记录", "field_name": "离院方式"}),
    ]

    outcomes = dispatcher.dispatch_all(calls)

    assert [o.call_id for o in outcomes] == ["call_001", "call_002"]
    assert all(o.tool_invoked for o in outcomes)
    assert len(context.messages()) == 2


def test_field_name_resolved_from_args_when_call_has_none(case):
    """模型只给工具名与参数时，字段名从参数里取。"""
    call = BoundToolCall(id="call_001", name="doc_extract", args={"doc_type": "出院记录", "field_name": "离院方式"})
    assert resolve_field_name(call) == "离院方式"

    # 取不到字段名时退回工具名，失败不会静默丢掉
    blind = BoundToolCall(id="call_002", name="unknown_tool", args={})
    assert resolve_field_name(blind) == "unknown_tool"


# —— 非法工具名：显式拒绝 + 重试上限 ——


def test_unknown_tool_name_is_rejected_explicitly_and_requests_retry(case):
    """非法工具名 → 明确错误 + 要求重试；此阶段不落字段级 failed。"""
    dispatcher, context = make_dispatcher(case)
    call = BoundToolCall(id="call_001", name="no_such_tool", args={}, field_name="主要诊断")

    outcome = dispatcher.dispatch(call)

    assert outcome.retry_requested is True
    assert outcome.exhausted is False
    assert outcome.error_code == ErrorCode.TOOL_UNKNOWN.value
    assert outcome.status is FieldStatus.FAILED
    assert outcome.retry_count == 1

    # 字段级候选还没落 failed：模型下一轮可能就叫对了
    assert not [c for c in dispatcher.candidates if c.status is FieldStatus.FAILED]
    # 也绝不写成 absent（来源中确无）—— 失败不是确无
    assert not [c for c in dispatcher.candidates if c.status is FieldStatus.ABSENT]

    # 整单还没被标成可恢复失败
    assert dispatcher.recoverable_failure is False

    # 回灌给模型的消息要带上「有哪些工具可用」与已重试次数
    echo = context.messages()[-1].content
    assert "请改用可用工具重试" in echo
    assert "diagnosis_tool" in echo
    assert "已重试 1/2 次" in echo


def test_invalid_tool_name_retry_count_is_capped_at_two_then_order_marked(case):
    """重试次数上限 ≤2：用尽即 E2003，整单标为可恢复失败。"""
    dispatcher, context = make_dispatcher(case)
    order = OrderStateMachine(inpatient_no=case.inpatient_no)
    dispatcher.order_machine = order

    call = BoundToolCall(id="call_001", name="no_such_tool", args={}, field_name="主要诊断")
    outcomes = [dispatcher.dispatch(call) for _ in range(3)]

    # 前两次：要求重试；第 3 次：重试用尽
    assert [o.retry_requested for o in outcomes] == [True, True, False]
    assert [o.retry_count for o in outcomes] == [1, 2, 2]
    assert outcomes[-1].exhausted is True
    assert outcomes[-1].error_code == ErrorCode.TOOL_RETRY_EXHAUSTED.value
    assert MAX_DISPATCH_RETRIES == 2

    # 整单标为可恢复失败：错误码与原因都登记，**状态不被误推进**
    assert dispatcher.recoverable_failure is True
    assert dispatcher.failure_error_code == ErrorCode.TOOL_RETRY_EXHAUSTED.value
    assert "no_such_tool" in dispatcher.failure_reason
    assert order.record.error_code == ErrorCode.TOOL_RETRY_EXHAUSTED.value
    assert order.state is OrderState.RECEIVED  # 未被推进
    assert order.record.note

    # 重试耗尽时该字段落 failed（不是 absent）
    failed = [c for c in dispatcher.candidates if c.status is FieldStatus.FAILED]
    assert len(failed) == 1
    assert failed[0].field_name == "主要诊断"
    assert failed[0].note.startswith("取材失败")
    assert not [c for c in dispatcher.candidates if c.status is FieldStatus.ABSENT]


def test_whitelisted_out_tool_uses_same_retry_budget(case):
    """被白名单裁掉的工具名走同一套重试预算（E2006），不另开一条路。"""
    registry = build_default_registry()
    registry.register("diagnosis_tool", DiagnosisTool)
    registry.restrict(["diagnosis_tool"])
    context = AgentContext()
    dispatcher = ToolDispatcher(registry, context, case)

    call = BoundToolCall(id="call_001", name="doc_extract", args={}, field_name="主要诊断")
    outcome = dispatcher.dispatch(call)

    assert outcome.error_code == ErrorCode.TOOL_NOT_WHITELISTED.value
    assert outcome.retry_requested is True
    assert outcome.retry_count == 1


def test_invalid_args_are_retryable_and_do_not_invoke_the_tool(case):
    """入参不合规 → 可重试的拒绝；工具**未被调用**。"""
    dispatcher, context = make_dispatcher(case)
    call = BoundToolCall(id="call_001", name="diagnosis_tool", args={"wrong_param": "x"}, field_name="主要诊断")

    outcome = dispatcher.dispatch(call)

    assert outcome.error_code == ErrorCode.TOOL_ARGS_INVALID.value
    assert outcome.retry_requested is True
    assert outcome.tool_invoked is False
    assert dispatcher.registry.get("diagnosis_tool").calls == []


# —— 工具异常：不吞、其余工具继续 ——


def test_tool_exception_becomes_failed_and_other_tools_still_produce(case):
    """一工具抛异常 → 该工具 failed，其余工具仍产出候选；异常不吞。"""
    dispatcher, context = make_dispatcher(case)
    calls = [
        BoundToolCall(id="call_001", name="boom_tool", args={}, field_name="主要诊断"),
        BoundToolCall(id="call_002", name="diagnosis_tool", args={"role": "primary"}, field_name="主要诊断"),
    ]

    outcomes = dispatcher.dispatch_all(calls)

    boom = outcomes[0]
    assert boom.status is FieldStatus.FAILED
    assert boom.error_code == ErrorCode.TOOL_FAILED.value
    assert "RuntimeError" in boom.message
    assert "数据库连接池耗尽" in boom.message
    # 异常对象原样留着，可重抛
    assert isinstance(boom.cause, RuntimeError)

    # 另一个工具照常产出候选
    good = outcomes[1]
    assert good.status is FieldStatus.FILLED
    assert good.candidates[0].value == "急性化脓性阑尾炎（穿孔性）"

    # 字段级：坏的那次落 failed，好的那次落 filled；failed 没被 absent 盖住
    statuses = {c.status for c in dispatcher.candidates}
    assert FieldStatus.FAILED in statuses
    assert FieldStatus.FILLED in statuses
    assert FieldStatus.ABSENT not in statuses

    # 轨迹可查：异常那一条带着错误码与原文
    boom_trace = [t for t in dispatcher.trace if t["tool"] == "boom_tool"][0]
    assert boom_trace["error"] == ErrorCode.TOOL_FAILED.value
    assert boom_trace["status"] == "failed"
    assert "RuntimeError" in boom_trace["message"]


def test_contract_violation_is_not_retried(case):
    """出参违约（E2005）→ 直接落 failed，不进重试预算。"""
    dispatcher, context = make_dispatcher(case)
    call = BoundToolCall(id="call_001", name="empty_tool", args={}, field_name="主要诊断")

    outcome = dispatcher.dispatch(call)

    assert outcome.error_code == ErrorCode.TOOL_CONTRACT_VIOLATION.value
    assert outcome.retry_requested is False
    assert outcome.exhausted is False
    failed = [c for c in dispatcher.candidates if c.status is FieldStatus.FAILED]
    assert len(failed) == 1


# —— 三态贯通 ——


def test_tool_level_absent_becomes_field_level_absent():
    """工具说 absent → 字段级 absent（来源中确无，可按「-」提交）。"""
    result = ToolResult.absent(reason="该文书无此要素")
    payload = ensure_field_candidates("离院方式", "doc_extract", result, [])

    assert len(payload) == 1
    assert payload[0].status is FieldStatus.ABSENT
    assert payload[0].note.startswith("来源中确无")


def test_tool_level_failed_becomes_field_level_failed():
    """工具说 failed → 字段级 failed（阻塞项，不得被 absent 盖住）。"""
    result = ToolResult.failed(ErrorCode.TOOL_FAILED.value, "查询超时")
    payload = ensure_field_candidates("主要诊断", "structured_source", result, [])

    assert len(payload) == 1
    assert payload[0].status is FieldStatus.FAILED
    assert "E2002" in payload[0].note
