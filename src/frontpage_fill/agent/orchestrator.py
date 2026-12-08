"""两节点取材编排：process → execute → process（回边），必填字段齐备才收敛。

机制来源（``github_ref/MedRAX/medrax/agent/agent.py``）：

- ``:91-98`` 两节点状态图：``StateGraph`` + ``add_node("process")`` +
  ``add_node("execute")`` + ``add_conditional_edges("process", has_tool_calls,
  {True: "execute", False: END})`` + ``add_edge("execute", "process")`` 回边 +
  ``set_entry_point("process")``；
- ``:104-131`` ``process_request`` / ``has_tool_calls`` —— process 节点与出边判定；
- ``:133-166`` ``execute_tools`` —— execute 节点按名字键派发并把结果回灌上下文；
- ``:45`` ``Annotated[List[AnyMessage], operator.add]`` —— 上下文追加语义。

与源实现的三处差别（都往「院内可核对、不静默」的方向走）：

1. **出边判据**：源实现问「模型这一轮还想调工具吗」；本轮问「首页必填字段还缺什么」。
   判据从模型意愿换成字段缺口，编排因此可复现、可回放、可测。
2. **收敛上限**：源实现没有上限（模型一直想调就一直转）；本轮有 ``max_rounds``，
   超限显式报「编排未收敛」并列出缺口字段，不静默结束。
3. **失败语义**：源实现把工具异常交给模型重试；本轮把失败落成字段级 ``failed``，
   failed 与 absent 不可互换，failed 字段是收敛阻塞项。

状态图：

    process ──[有 pending 调用]──▶ execute
       │                            │
       │ [无 pending 调用]           │ 回边
       ▼                            │
    settle ◀────────────────────────┘

节点语义：

- ``process``：按字段需求决定下一个要调的取材工具（当前是确定性方案；
  模型接入后由规划器替换，节点与边不变）
- ``execute``：按名字键派发到工具、执行、把结果并入上下文（追加语义）
- ``settle``：收敛判定（源实现这里直接 END；本轮要判定必填字段是否齐备）
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional

from ..errors import ErrorCode, ExtractionError, NotConvergedError
from ..models import CasePackage, FailureCause, FieldCandidate, FieldStatus, OrderState
from ..tools.base import BaseTool, ToolResult
from ..tristate import FieldOutcome, resolve_outcomes
from ..tools.consistency import GROUPS as CONSISTENCY_GROUPS
from ..tools.consistency import (
    ConsistencyTool,
    mark_consistency,
)
from ..tools.guardrail import (
    FIELD_SPECS as GUARDED_FIELDS,
)
from ..tools.guardrail import (
    GuardrailTool,
    guard_candidates,
    mark_adjudication,
)
from .dispatch import ensure_field_candidates
from .registry import ToolRegistry

# —— 状态图节点名 ——
NODE_PROCESS = "process"
NODE_EXECUTE = "execute"
NODE_SETTLE = "settle"

# 字段 → 取材来源计划（每个字段可有多来源，结果并入同一上下文供交叉核对）
DEFAULT_FIELD_PLAN: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "主要诊断": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "主要诊断"}),
        ("structured_source", {"kind": "diagnosis", "role": "primary"}),
    ],
    "其他诊断": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "其他诊断"}),
        ("structured_source", {"kind": "diagnosis", "role": "other"}),
    ],
    "主要手术": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "主要手术"}),
        ("structured_source", {"kind": "operation", "role": "primary"}),
    ],
    "离院方式": [
        ("doc_extract", {"doc_type": "出院记录", "field_name": "离院方式"}),
    ],
}

MAX_TOOL_RETRIES = 2


# —— 状态图定义 ——


@dataclass(frozen=True)
class ConditionalEdge:
    """条件边：出边由判定函数决定去哪个节点（对应 ``add_conditional_edges``）。"""

    source: str
    router: str
    mapping: dict[str, str]


@dataclass(frozen=True)
class PlainEdge:
    """无条件边（对应 ``add_edge``）。``kind="back"`` 标出回边。"""

    source: str
    target: str
    kind: str = "forward"


@dataclass(frozen=True)
class ExtractionGraph:
    """两节点取材状态图：节点 + 条件边 + 回边。"""

    entry: str
    nodes: tuple[str, ...]
    conditional_edges: tuple[ConditionalEdge, ...]
    edges: tuple[PlainEdge, ...]

    def targets_from(self, source: str) -> list[str]:
        """从某节点出发的所有目标（条件边按 mapping 展开）。"""
        targets = [edge.mapping[key] for edge in self.conditional_edges if edge.source == source for key in edge.mapping]
        targets += [edge.target for edge in self.edges if edge.source == source]
        return targets


EXTRACTION_GRAPH = ExtractionGraph(
    entry=NODE_PROCESS,
    nodes=(NODE_PROCESS, NODE_EXECUTE, NODE_SETTLE),
    conditional_edges=(
        ConditionalEdge(
            source=NODE_PROCESS,
            router="has_pending_calls",
            mapping={"True": NODE_EXECUTE, "False": NODE_SETTLE},
        ),
    ),
    edges=(PlainEdge(source=NODE_EXECUTE, target=NODE_PROCESS, kind="back"),),
)


# —— 编排状态 ——


@dataclass
class ToolCall:
    """一次取材调用计划。"""

    field_name: str
    tool_name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContextEntry:
    """上下文条目（追加语义）。

    对应源实现 ``Annotated[List[AnyMessage], operator.add]``：每轮的规划与结果
    只追加、不改写，因此「这一轮之后上下文里多了什么」可以逐条回放。
    """

    round_index: int
    node: str
    kind: str  # plan | tool_result
    field_name: str = ""
    tool_name: str = ""
    status: str = ""
    detail: str = ""


@dataclass
class OrchestrationState:
    """编排过程中的累积上下文。"""

    case: CasePackage
    context: list[ContextEntry] = field(default_factory=list)
    candidates: list[FieldCandidate] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 被口径护栏拦下的候选（清单口径取值不得回填首页受护字段）。
    blocked_candidates: list[dict[str, Any]] = field(default_factory=list)
    #: 口径冲突（清单口径 ≠ 首页口径）：两份取值并列，该栏须人工裁定。
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    #: 跨来源冲突（结构化来源 / 文书 / 报告接口之间结论互斥）：两份取值并列，
    #: 该栏须人工裁定（依据 ``domain/dictionaries/医保结算清单字段规范.md``
    #: §3 填报硬规则第 4 条与 §4）。
    source_conflicts: list[dict[str, Any]] = field(default_factory=list)
    #: 跨来源一致性结论（一栏一记）：一致 / 单源 / 冲突。
    consistency_states: dict[str, str] = field(default_factory=dict, repr=False)
    #: 护栏结论缓存（一次取材内同一栏只查一次；随本次运行走，不跨病例复用）。
    guardrail_cache: dict[str, Any] = field(default_factory=dict, repr=False)
    node_trace: list[dict[str, Any]] = field(default_factory=list)
    attempted: set[tuple[str, str]] = field(default_factory=set)
    pending: list[ToolCall] = field(default_factory=list)
    round_index: int = 0
    gap_fields: list[str] = field(default_factory=list)
    blocked_fields: list[str] = field(default_factory=list)
    converged: bool = False
    order_state: OrderState = OrderState.EXTRACTING

    # —— 追加语义（只追加，不改写） ——

    def append_candidates(self, candidates: list[FieldCandidate]) -> None:
        """并入本轮候选值。"""
        self.candidates.extend(candidates)

    def append_context(self, entry: ContextEntry) -> None:
        """并入本轮上下文条目。"""
        self.context.append(entry)

    # —— 字段态视图 ——

    def field_outcomes(self) -> dict[str, FieldOutcome]:
        """每栏的最终三态结论（每栏只有一种终态）。

        口径真源在 ``tristate`` 模块：编排、界面、审计、提交体四处都从那里
        取终态，不再各判一次 —— 各判一次就会出现某一处把 failed 当 absent
        的口径漂移。

        一栏可能同时收到三种回报（出院记录抽到了值 / 结构化表缺列读不动 /
        住院登记里查不到），终态按「取到值 > 取材失败 > 来源中确无」收敛：
        有一路取到值，这一栏就是有值的；那一路的失败记在
        ``FieldOutcome.degraded_sources`` 里留痕，不改判本栏。
        """
        document_ids = {doc.doc_id for doc in self.case.documents}
        return resolve_outcomes(self.candidates, document_ids=document_ids)

    def field_outcome(self, field_name: str) -> Optional[FieldOutcome]:
        return self.field_outcomes().get(field_name)

    def filled_fields(self) -> set[str]:
        """终态为「取到值」的栏位。"""
        return {name for name, outcome in self.field_outcomes().items() if outcome.filled}

    def absent_fields(self) -> set[str]:
        """终态为「来源中确无」的栏位。"""
        return {name for name, outcome in self.field_outcomes().items() if outcome.absent}

    def failed_fields(self) -> set[str]:
        """终态为「取材失败」的栏位（收敛阻塞项）。"""
        return {name for name, outcome in self.field_outcomes().items() if outcome.failed}

    def resolve_required(self, required_fields: list[str]) -> tuple[list[str], list[str]]:
        """判定必填字段是否齐备，返回 ``(缺口字段, 失败阻塞字段)``。

        口径三条：

        - 取到值（filled）→ 齐备；
        - 来源中确无（absent）→ 齐备（按「-」提交并附说明，不是缺口）；
        - 只有 failed → **缺口且阻塞**：失败不能被「确无」盖住。
        """
        filled = self.filled_fields()
        absent = self.absent_fields()
        failed = self.failed_fields()
        gaps: list[str] = []
        blocked: list[str] = []
        for name in required_fields:
            if name in filled:
                continue
            if name in failed:
                gaps.append(name)
                blocked.append(name)
            elif name in absent:
                continue
            else:
                gaps.append(name)
        return gaps, blocked


class DeterministicPlanner:
    """确定性规划器：模型不可达时的取材计划来源。

    按字段顺序逐个尝试尚未调用过的来源，保证每个来源最多被调一次，
    编排轨迹因此可复现、可回放。
    """

    def __init__(self, field_plan: Optional[dict[str, list[tuple[str, dict[str, Any]]]]] = None) -> None:
        self.field_plan = field_plan or DEFAULT_FIELD_PLAN

    def next_call(self, state: OrchestrationState) -> Optional[ToolCall]:
        for field_name, sources in self.field_plan.items():
            for tool_name, args in sources:
                if (field_name, tool_name) in state.attempted:
                    continue
                return ToolCall(field_name=field_name, tool_name=tool_name, args=dict(args))
        return None


class ExtractionOrchestrator:
    """两节点取材编排器。

    ``run`` 默认 ``strict=True``：未收敛时抛 ``NotConvergedError``（错误码 E3001），
    上下文里带缺口字段清单与部分状态，调用方既拿得到失败原因，也拿得到已取到的候选。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        required_fields: Optional[list[str]] = None,
        planner: Optional[Any] = None,
        max_rounds: int = 32,
        graph: ExtractionGraph = EXTRACTION_GRAPH,
    ) -> None:
        self.registry = registry
        self.required_fields = list(required_fields or ["主要诊断"])
        self.planner = planner or DeterministicPlanner()
        self.max_rounds = max_rounds
        self.graph = graph

    # —— 主循环 ——

    def run(self, case: CasePackage, *, strict: bool = True) -> OrchestrationState:
        """跑完 process → execute → process 循环，直到收敛或显式报未收敛。"""
        state = OrchestrationState(case=case)
        node = self.graph.entry

        while node != NODE_SETTLE:
            if node == NODE_PROCESS:
                self._process(state)
            elif node == NODE_EXECUTE:
                self._execute(state)
            else:
                raise ExtractionError(
                    ErrorCode.TOOL_FAILED,
                    "状态图出现未知节点",
                    node=node,
                    known=list(self.graph.nodes),
                )
            next_node, edge_kind = self._next_node(state, node)
            state.node_trace.append(
                {
                    "step": len(state.node_trace),
                    "from": node,
                    "to": next_node,
                    "edge": edge_kind,
                    "round": state.round_index,
                }
            )
            node = next_node

        self._apply_consistency(state)
        self._settle(state)
        if not state.converged and strict:
            raise self._not_converged(state, "必填字段未齐备")
        return state

    def _next_node(self, state: OrchestrationState, current: str) -> tuple[str, str]:
        """按边定义决定下一个节点，返回 ``(下一节点, 边说明)``。"""
        for edge in self.graph.conditional_edges:
            if edge.source != current:
                continue
            decision = "True" if self._route(edge.router, state) else "False"
            return edge.mapping[decision], f"conditional:{edge.router}={decision}"
        for edge in self.graph.edges:
            if edge.source == current:
                return edge.target, edge.kind
        raise ExtractionError(
            ErrorCode.TOOL_FAILED,
            "状态图没有从该节点出发的边",
            node=current,
            known=list(self.graph.nodes),
        )

    def _route(self, router: str, state: OrchestrationState) -> bool:
        """条件边的判定函数。"""
        if router == "has_pending_calls":
            return bool(state.pending)
        raise ExtractionError(ErrorCode.TOOL_FAILED, "未知的条件边判定函数", router=router)

    # —— 节点实现 ——

    def _process(self, state: OrchestrationState) -> None:
        """process 节点：按字段需求决定下一个要调的取材工具。"""
        if state.round_index >= self.max_rounds:
            raise self._not_converged(state, f"达到编排轮次上限（{self.max_rounds} 轮）")

        state.round_index += 1
        call = self.planner.next_call(state)
        state.pending = [call] if call is not None else []
        state.append_context(
            ContextEntry(
                round_index=state.round_index,
                node=NODE_PROCESS,
                kind="plan",
                field_name=call.field_name if call else "",
                tool_name=call.tool_name if call else "",
                detail="已规划取材调用" if call else "无待执行调用",
            )
        )

    def _execute(self, state: OrchestrationState) -> None:
        """execute 节点：按名派发 → 执行 → 结果并入上下文（追加语义）。"""
        pending, state.pending = state.pending, []
        for call in pending:
            state.attempted.add((call.field_name, call.tool_name))
            started = time.perf_counter()
            try:
                tool = self.registry.get(call.tool_name)
            except ExtractionError as err:
                self._record_invalid_tool(state, call, err, started)
                continue

            try:
                result = self._invoke(tool, call, state)
            except ExtractionError as err:
                self._record_failure(state, call, err.code.value, f"[{err.code.value}] {err.message}", started)
                continue
            except Exception as err:  # 工具异常不吞，转成该字段 failed
                code = ErrorCode.TOOL_FAILED.value
                self._record_failure(state, call, code, f"[{code}] {type(err).__name__}: {err}", started)
                continue

            payload = list(result.payload)
            status = result.analysis_status
            payload = self._ensure_field_state(call, result, payload)
            # 口径护栏：清单口径来源的候选不得回填首页受护字段（拦截即留痕）。
            payload, blocked = guard_candidates(payload, state.case)
            if blocked:
                state.blocked_candidates.extend(blocked)
            # 口径冲突：两份取值并列，该栏标成「须人工裁定」，工具不自动择一。
            payload = self._apply_caliber_adjudication(call.field_name, payload, state)
            state.append_candidates(payload)
            state.append_context(
                ContextEntry(
                    round_index=state.round_index,
                    node=NODE_EXECUTE,
                    kind="tool_result",
                    field_name=call.field_name,
                    tool_name=call.tool_name,
                    status=status.value,
                    detail=f"产出候选 {len(payload)} 条",
                )
            )
            state.tool_calls.append(
                self._trace_entry(
                    state,
                    call,
                    status=status,
                    elapsed=started,
                    notes=list(result.metadata.get("notes") or []),
                    degraded=bool(result.metadata.get("degraded")),
                )
            )

    def _ensure_field_state(
        self,
        call: ToolCall,
        result: ToolResult,
        payload: list[FieldCandidate],
    ) -> list[FieldCandidate]:
        """把工具级三态落成**字段级**三态。

        口径与模型派发那条路共用同一份实现（``agent/dispatch.py`` 的
        ``ensure_field_candidates``）：两条路都把「工具说了什么」翻译成
        「这一栏现在是什么状态」，口径只有一处，改一处不会漏另一处。
        """
        return ensure_field_candidates(call.field_name, call.tool_name, result, payload)

    # —— 跨来源一致性比对（交人工裁定） ——

    def _apply_consistency(self, state: OrchestrationState) -> None:
        """取材跑完后做一次跨来源一致性比对。

        比对放在**取材之后**而不是之间：一致性这件事要看到「各来源各自说了什么」
        才谈得上 —— 只比到一半就下结论，等于拿一份来源去否定另一份来源。

        三种结论各自落点：

        - **一致**：来源清单合并、置信上浮，备注写明几处来源一致；
        - **单源**：置信压低并标「单源」，但**不判冲突**（一处有值不等于错）；
        - **冲突**：该栏候选标「须人工裁定」，取值与出处一律不动 ——
          两份取值并列进 ``source_conflicts``，由编码员裁定。
        """
        tool = ConsistencyTool()
        for field_name in self._consistency_fields(state):
            try:
                findings = tool.findings(state.case, field_name)
            except ExtractionError:
                # 比对能力缺口（这一栏不在比较组内 / 入参不合规）：不静默当成
                # 「一致」，只是这一栏不做一致性标注。
                continue
            state.consistency_states[field_name] = findings.state
            marked, conflicts = mark_consistency(state.candidates, findings)
            state.candidates = marked
            for conflict in conflicts:
                conflict["round"] = state.round_index
                if not any(
                    c.get("field_name") == conflict.get("field_name")
                    and c.get("kind") == conflict.get("kind")
                    for c in state.source_conflicts
                ):
                    state.source_conflicts.append(conflict)

    def _consistency_fields(self, state: OrchestrationState) -> list[str]:
        """要比对的栏位：比较组里有、且这一轮真的取到过值的。"""
        planned = list(self.planner.field_plan.keys()) if hasattr(self.planner, "field_plan") else []
        seen = {candidate.field_name for candidate in state.candidates}
        names = [name for name in planned if name in CONSISTENCY_GROUPS]
        names.extend(sorted(name for name in seen if name in CONSISTENCY_GROUPS and name not in names))
        return names

    # —— 口径护栏（交人工裁定） ——

    def _apply_caliber_adjudication(
        self,
        field_name: str,
        payload: list[FieldCandidate],
        state: OrchestrationState,
    ) -> list[FieldCandidate]:
        """口径冲突时把这一栏的候选标成「须人工裁定」。

        值 / 出处 / 置信都不动 —— 只多一个 ``needs_adjudication`` 标记。
        工具因此**不自动择一**：两份口径取值并列，须由编码员裁定后才进提交体。
        """
        if field_name not in GUARDED_FIELDS:
            return payload
        findings = self._guardrail_findings(state, field_name)
        if findings is None or not findings.has_conflict:
            return payload
        marked, conflict = mark_adjudication(payload, findings)
        if conflict:
            conflict["round"] = state.round_index
            # 同一栏会被多个取材来源各调一次；冲突**记一次**（两值并列是同一个事实）。
            if not any(c.get("field_name") == conflict.get("field_name") for c in state.conflicts):
                state.conflicts.append(conflict)
        return marked

    def _guardrail_findings(self, state: OrchestrationState, field_name: str):
        """跑一次口径护栏并缓存（同一份病历包内同一栏只查一次）。

        护栏自己跑不动（清单来源整源失败）时返回 ``None``：失败由适配层登记的
        错误码与 CLI 产物 ``caliber-guardrail.json`` 显式报出，不在这里静默吞掉，
        也不把「没查成」写成「查过了没问题」。
        """
        if field_name in state.guardrail_cache:
            return state.guardrail_cache[field_name]
        try:
            findings = GuardrailTool().findings(state.case, field_name)
        except ExtractionError:
            findings = None
        state.guardrail_cache[field_name] = findings
        return findings

    def _invoke(self, tool: BaseTool, call: ToolCall, state: OrchestrationState) -> ToolResult:
        """按工具的 pydantic 入参契约校验参数后执行。

        入参校验与出参三态校验都在 ``BaseTool.invoke`` 里做，编排层不重复实现，
        也不在这里替工具猜三态 —— 工具声明什么态，轨迹就记什么态。
        """
        return tool.invoke(call.args, state.case)

    # —— 失败记录 ——

    def _record_failure(
        self,
        state: OrchestrationState,
        call: ToolCall,
        error_code: str,
        message: str,
        started: float,
    ) -> None:
        """取材失败：落字段级 failed（绝不写成 absent），并在轨迹留错误码。

        工具**抛异常**只可能是取材侧的故障（工具跑不动 / 非法工具名 / 重试耗尽），
        因此成因固定是 ``extraction`` —— 下一步是重试取材。
        「出处失效」（原文被改写）由锚点工具自己判，走 ``ensure_field_candidates``
        那条路，不经过这里。
        """
        state.append_candidates(
            [
                FieldCandidate(
                    field_name=call.field_name,
                    value=None,
                    status=FieldStatus.FAILED,
                    basis="",
                    source_tool=call.tool_name,
                    note=f"取材失败：{message}",
                    failure_cause=FailureCause.EXTRACTION,
                )
            ]
        )
        state.append_context(
            ContextEntry(
                round_index=state.round_index,
                node=NODE_EXECUTE,
                kind="tool_result",
                field_name=call.field_name,
                tool_name=call.tool_name,
                status=FieldStatus.FAILED.value,
                detail=message,
            )
        )
        state.tool_calls.append(
            self._trace_entry(state, call, status=FieldStatus.FAILED, error=error_code, elapsed=started)
        )

    def _record_invalid_tool(
        self,
        state: OrchestrationState,
        call: ToolCall,
        err: ExtractionError,
        started: float,
    ) -> None:
        """非法工具名：显式落 failed，不静默吞掉。

        重试上限（``MAX_TOOL_RETRIES``）仍然记在轨迹里；但同一个
        ``(字段, 工具)`` 对不会被规划器重复安排，非法名没有重试价值，
        因此一次非法名即把该字段落 failed —— 字段不能因此悬空。
        """
        retries = sum(
            1
            for t in state.tool_calls
            if t.get("field") == call.field_name and t.get("error") == err.code.value
        )
        state.tool_calls.append(
            {
                "round": state.round_index,
                "node": NODE_EXECUTE,
                "tool": call.tool_name,
                "field": call.field_name,
                "args": dict(call.args),
                "status": FieldStatus.FAILED.value,
                "error": err.code.value,
                "message": err.message,
                "retry": retries + 1,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            }
        )
        self._record_failure(
            state,
            call,
            err.code.value,
            f"[{err.code.value}] {err.message}",
            started,
        )

    # —— 收敛判定 ——

    def _settle(self, state: OrchestrationState) -> None:
        """settle 节点：必填字段齐备且无 failed 阻塞项才算收敛。"""
        gaps, blocked = state.resolve_required(self.required_fields)
        state.gap_fields = gaps
        state.blocked_fields = blocked
        state.converged = not gaps
        state.order_state = OrderState.CANDIDATES_READY if state.converged else OrderState.EXTRACTING

    def _not_converged(self, state: OrchestrationState, reason: str) -> NotConvergedError:
        """显式报「编排未收敛」：给缺口字段清单，不静默结束。"""
        gaps, blocked = state.resolve_required(self.required_fields)
        state.gap_fields = gaps
        state.blocked_fields = blocked
        state.converged = False
        state.order_state = OrderState.EXTRACTING
        return NotConvergedError(
            f"编排未收敛：{reason}",
            gap_fields=gaps,
            blocked_fields=blocked,
            rounds=state.round_index,
            state=state,
        )

    # —— 轨迹 ——

    def _trace_entry(
        self,
        state: OrchestrationState,
        call: ToolCall,
        status: FieldStatus,
        elapsed: float,
        error: Optional[str] = None,
        notes: Optional[list[str]] = None,
        degraded: bool = False,
    ) -> dict[str, Any]:
        return {
            "round": state.round_index,
            "node": NODE_EXECUTE,
            "tool": call.tool_name,
            "field": call.field_name,
            "args": dict(call.args),
            "status": status.value,
            "error": error,
            "notes": list(notes or []),
            # 降级标记：工具自己说「这次是降级」（如模型不可达只给原文片段），
            # 轨迹据此把「降级」与「普通失败」分开 —— 两者的下一步动作不同。
            "degraded": degraded,
            "elapsed_ms": round((time.perf_counter() - elapsed) * 1000, 3),
        }
