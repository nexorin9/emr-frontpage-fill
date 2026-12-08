"""两节点取材编排的验收用例。

锁住本轮最核心的编排语义：

1. **状态图**：process / execute 两节点 + 条件边 + execute→process 回边
   （机制来源：``github_ref/MedRAX/medrax/agent/agent.py:91-98``）；
2. **多工具派发**：一条病历包跑下来，轨迹里出现 ≥3 个不同工具名，
   说明编排层确实按名字键派发，而不是只会调一个工具；
3. **收敛条件**：必填字段齐备且无 failed 阻塞项才收敛；否则显式报
   「编排未收敛」并给出缺口字段清单，不静默结束；
4. **失败不静默**：工具失败落字段级 failed，并且**不被 absent 盖住**
   —— 失败是阻塞项，「来源中确无」不是；
5. **上下文追加语义**：每轮只追加、不改写（对应源实现
   ``Annotated[List[AnyMessage], operator.add]``）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import Field

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.orchestrator import (
    DEFAULT_FIELD_PLAN,
    NODE_EXECUTE,
    NODE_PROCESS,
    NODE_SETTLE,
    DeterministicPlanner,
    ExtractionOrchestrator,
)
from frontpage_fill.agent.registry import ToolRegistry, build_default_registry
from frontpage_fill.errors import ErrorCode, NotConvergedError
from frontpage_fill.models import CasePackage, FieldStatus, OrderState
from frontpage_fill.tools.base import BaseTool, ToolArgs, ToolResult

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"


class CaseHeaderQuery(ToolArgs):
    """病历包抬头查询入参契约。"""

    field_name: str = Field("住院号", description="要取的登记字段：住院号 / 病案号 / 入院时间 / 出院时间")


class CaseHeaderTool(BaseTool):
    """编排用例用的第三个来源（病历包抬头）。

    产品侧的第 3–7 个取材来源由任务 23–29 落地；这里放一个契约完整的替身，
    目的只有一个：证明编排层按名字键派发到**多个不同工具**，且其中一个
    失败时其余工具仍能产出候选。
    """

    name = "case_header"
    description = "读病历包抬头登记信息（住院号 / 病案号 / 入出院时间）"
    args_schema = CaseHeaderQuery

    def run(self, args, case: CasePackage) -> ToolResult:
        query = CaseHeaderQuery.model_validate(args.model_dump() if isinstance(args, CaseHeaderQuery) else args)
        mapping = {
            "住院号": case.inpatient_no,
            "病案号": case.case_no,
            "入院时间": case.admission_time,
            "出院时间": case.discharge_time,
        }
        value = str(mapping.get(query.field_name) or "").strip()
        if not value:
            return ToolResult.absent(reason=f"病历包抬头无「{query.field_name}」")
        return ToolResult.filled(
            [
                self.build_candidate(
                    query.field_name,
                    value,
                    basis="病历包抬头登记信息",
                    confidence=0.99,
                )
            ]
        )


# 三工具取材计划：主要诊断走文书 + 结构化来源，住院号走抬头 + 结构化登记表
MULTI_TOOL_PLAN = {
    "主要诊断": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "主要诊断"}),
        ("structured_source", {"kind": "diagnosis", "role": "primary"}),
    ],
    "住院号": [
        ("case_header", {"field_name": "住院号"}),
        ("structured_source", {"kind": "registration", "role": "any"}),
    ],
}


def build_registry() -> ToolRegistry:
    """登记三个工具（登记不实例化，取用时惰性构造）。"""
    registry = build_default_registry()
    registry.register("case_header", CaseHeaderTool)
    return registry


@pytest.fixture()
def case() -> CasePackage:
    return load_case_pack(FIXTURE_DIR)


# —— 状态图 ——


def test_trace_shows_three_distinct_tools_and_execute_to_process_back_edge(case):
    """一条病历包跑下来：≥3 个不同工具被调用，且轨迹里有 execute→process 回边。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_registry(),
        required_fields=["主要诊断", "住院号"],
        planner=DeterministicPlanner(MULTI_TOOL_PLAN),
    )
    state = orchestrator.run(case)

    tools = {call["tool"] for call in state.tool_calls}
    assert len(tools) >= 3, f"应至少调用 3 个不同工具，实际 {tools}"
    assert tools == {"doc_extract", "structured_source", "case_header"}

    back_edges = [
        entry for entry in state.node_trace if entry["from"] == NODE_EXECUTE and entry["to"] == NODE_PROCESS
    ]
    assert back_edges, "必须存在 execute→process 回边"
    assert back_edges[0]["edge"] == "back"

    # 条件边两种判定都走过：有 pending 调用 → execute；无 pending 调用 → settle
    edges = [entry["edge"] for entry in state.node_trace]
    assert any(edge.startswith("conditional:has_pending_calls=True") for edge in edges)
    assert any(edge.startswith("conditional:has_pending_calls=False") for edge in edges)

    # 节点序列闭合在 settle 上
    assert state.node_trace[-1]["to"] == NODE_SETTLE
    assert {entry["from"] for entry in state.node_trace} >= {NODE_PROCESS, NODE_EXECUTE}


def test_one_source_failure_does_not_stop_other_tools(case):
    """一源失败不中断整单：住院号的结构化登记表取不到，其余来源仍产出候选。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_registry(),
        required_fields=["主要诊断", "住院号"],
        planner=DeterministicPlanner(MULTI_TOOL_PLAN),
    )
    state = orchestrator.run(case)

    primary = [c for c in state.candidates if c.field_name == "主要诊断"]
    assert primary and any(c.status is FieldStatus.FILLED for c in primary)

    failed = [c for c in state.candidates if c.status is FieldStatus.FAILED]
    assert failed, "登记表缺列应当落 failed"
    assert failed[0].note.startswith("取材失败")

    # 该字段另有来源取到值 → 已齐备，失败不把它变成缺口
    inpatient = [c for c in state.candidates if c.field_name == "住院号"]
    assert any(c.status is FieldStatus.FILLED for c in inpatient)
    assert "住院号" not in state.gap_fields


# —— 收敛条件 ——


def test_converges_when_required_fields_filled(case):
    """必填字段齐备且无 failed 阻塞项 → 收敛，整单态进 candidates_ready。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
        planner=DeterministicPlanner(DEFAULT_FIELD_PLAN),
    )
    state = orchestrator.run(case)

    assert state.converged is True
    assert state.gap_fields == []
    assert state.blocked_fields == []
    assert state.order_state is OrderState.CANDIDATES_READY


def test_absent_field_does_not_block_convergence(case):
    """来源中确无（absent）是合法终态，按「-」提交，不算缺口。"""
    empty_case = CasePackage(inpatient_no="<示例住院号>", case_no="<示例病案号>")
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
        planner=DeterministicPlanner(
            {"主要诊断": [("doc_extract", {"doc_type": "出院记录", "field_name": "主要诊断"})]}
        ),
    )
    state = orchestrator.run(empty_case)

    assert state.converged is True
    assert state.gap_fields == []
    absent = [c for c in state.candidates if c.status is FieldStatus.ABSENT]
    assert absent, "缺文书应落 absent"
    assert not [c for c in state.candidates if c.status is FieldStatus.FAILED]


def test_failed_field_blocks_convergence(case):
    """取材失败不得被「来源中确无」盖住：failed 字段是收敛阻塞项。"""
    broken = load_case_pack(FIXTURE_DIR)
    broken.tables[0].columns = ["住院号", "病案号"]  # 缺诊断列 → 整源 failed
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
        planner=DeterministicPlanner(
            {"主要诊断": [("structured_source", {"kind": "diagnosis", "role": "primary"})]}
        ),
    )
    with pytest.raises(NotConvergedError) as excinfo:
        orchestrator.run(broken)

    err = excinfo.value
    assert err.code is ErrorCode.NOT_CONVERGED
    assert err.gap_fields == ["主要诊断"]
    assert err.blocked_fields == ["主要诊断"]
    assert err.state.converged is False
    assert err.state.order_state is OrderState.EXTRACTING


def test_missing_required_field_does_not_converge(case):
    """必填字段没有任何来源 → 不收敛，缺口字段清单点名该字段。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "本轮不存在的字段"],
        planner=DeterministicPlanner(DEFAULT_FIELD_PLAN),
    )
    with pytest.raises(NotConvergedError) as excinfo:
        orchestrator.run(case)

    err = excinfo.value
    assert err.code.value == "E3001"
    assert err.gap_fields == ["本轮不存在的字段"]
    assert err.rounds >= 1
    assert "编排未收敛" in str(err)


def test_non_strict_run_returns_state_with_gap_list(case):
    """非严格模式不抛异常，但状态显式标未收敛并给缺口清单。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["本轮不存在的字段"],
        planner=DeterministicPlanner(DEFAULT_FIELD_PLAN),
    )
    state = orchestrator.run(case, strict=False)

    assert state.converged is False
    assert state.gap_fields == ["本轮不存在的字段"]
    assert state.order_state is OrderState.EXTRACTING
    assert state.node_trace  # 轨迹仍在，可复盘


def test_max_rounds_reports_not_converged_with_gap_list(case):
    """超过编排轮次上限 → 显式报未收敛，并给缺口字段清单。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["住院号"],
        planner=DeterministicPlanner(
            {"住院号": [("structured_source", {"kind": "registration", "role": "any"})]}
        ),
        max_rounds=1,
    )
    with pytest.raises(NotConvergedError) as excinfo:
        orchestrator.run(case)

    err = excinfo.value
    assert err.rounds == 1
    assert err.gap_fields == ["住院号"]
    assert err.blocked_fields == ["住院号"]


# —— 失败不静默 ——


def test_unknown_tool_name_marks_field_failed(case):
    """非法工具名 → 该字段落 failed 并记错误码，不静默吞掉。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
        planner=DeterministicPlanner({"主要诊断": [("no_such_tool", {})]}),
    )
    state = orchestrator.run(case, strict=False)

    failed = [c for c in state.candidates if c.status is FieldStatus.FAILED]
    assert failed and failed[0].field_name == "主要诊断"
    assert state.converged is False
    assert "主要诊断" in state.blocked_fields

    errors = [call["error"] for call in state.tool_calls if call.get("error")]
    assert ErrorCode.TOOL_UNKNOWN.value in errors


# —— 上下文追加语义 ——


def test_context_is_append_only_and_monotonic(case):
    """上下文每轮只追加、不改写：轮次单调递增，规划与结果各一条。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_registry(),
        required_fields=["主要诊断", "住院号"],
        planner=DeterministicPlanner(MULTI_TOOL_PLAN),
    )
    state = orchestrator.run(case)

    plans = [entry for entry in state.context if entry.kind == "plan"]
    results = [entry for entry in state.context if entry.kind == "tool_result"]
    assert plans and results
    assert [entry.round_index for entry in plans] == sorted(entry.round_index for entry in plans)
    assert len(plans) == state.round_index
    assert len(results) == len(state.tool_calls)

    # 候选值随轮次累积，不覆盖前面的轮次
    assert len(state.candidates) >= len(results)
    assert all(entry.detail for entry in plans)
