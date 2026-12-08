"""降级路径与恢复：模型不可达时，产品负起的那份责任。

**这一模块解决的是「模型答不出来的时候，产品怎么办」**。

前面那些工具解决的都是「取到了什么」；这一模块解决的是「**取不到的时候不许
发生什么**」。模型不可达、读取超时、结构化校验失败 —— 这三种情况在院内每天
都会发生（端点挂了、网络抖了、模型回了段散文），处理方式只有一条：

> **只把来源里的原文候选片段与出处位置交出去，不自动选值、不填字段、不提交；
> 整单停在 ``extracting``，状态不被误推进。**

四条纪律，每一条都有对应的硬断言：

1. **不自动选值** —— 降级时这一栏没有候选值，只有原文片段。片段是给人看的
   线索，不是结论。模型给的候选本来就不是结论（依据
   ``spec.md``「模型接口」：模型输出一律是候选值，不是已生效事实），
   模型**没答**的时候更不能由产品替他答。
2. **不填字段** —— 字段态进失败支（``failed``），不进 ``confirmed``。失败支与
   「来源中确无」不可互换（``state/field_state.py``）。
3. **不提交** —— 降级中调用提交一律被拒（E2802），提交体为空。
4. **状态不被误推进** —— 整单停在 ``extracting``，**不进** ``candidates_ready``；
   降级原因用 ``mark_blocked`` 登记（登记但不推进），界面上这一单显示成
   「取材中 · 模型不可达」，而不是「候选已就绪」。

**为什么这四条必须写在代码里而不是写在文档里**：它们全部是「本来不会发生」的事。
没有模型的时候，产品少做一件事看起来更稳妥 —— 但只要有一条路径漏了（某个分支
顺手把候选填上了、某个异常被 ``except: pass`` 吞了），整单就会带着一份没人
确认过的首页流到平台上去。们只能靠断言守住。

**恢复**：模型恢复后重跑同一单。这一步有两条「不许重复」：

- **不重复计费** —— 上一轮已经取到值的栏**不再调模型**（候选值从续跑快照里
  复用，见 ``snapshot.py``）；只有上一轮失败 / 没跑成的栏才重新调模型。
- **不重复提交** —— 提交走幂等键（住院号 + 提交版本，``state/idempotency.py``），
  同一把键第二次进来直接拿首次回执，不再发第二次请求。

**这一模块与参考仓库的关系**：参考实现（``github_ref/MedRAX/``）在模型调不通时
是「把异常抛回给模型，让模型换个工具再试」—— 那是通用 Agent 的做法。本轮是
院内填报产品：模型不可达不是「换个工具再试」的事，而是「这一栏判不了，人来
判」的边界。因此本模块**不领养**源实现的自动重试路径，而是把责任边界显式化：
降级即状态、状态即界面、界面即下一步动作（重试取材 / 人工回原文核对）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..agent.trace import TraceCollector, TracedGateway
from ..confirm import ConfirmationGate, ConfirmationRecord
from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, FailureCause, FieldCandidate, FieldStatus, OrderState
from ..state.order_state import OrderStateMachine
from ..tools.base import BaseTool
from ..tristate import resolve_outcomes
from .snapshot import ResumeSnapshot, build_snapshot, snapshot_path

#: 降级后的下一步动作（与 ``FailureCause`` 的两类成因一一对应）。
NEXT_ACTION_RETRY = "重试取材"        # 取材失败：端点挂了 / 超时 / 回包不合规
NEXT_ACTION_REVIEW = "人工回原文核对"  # 出处失效：值取到了但锚点对不上原文

#: 模型网关的错误码族（这些码出现即视为「模型这一侧的问题」）。
MODEL_ERROR_CODES: frozenset[str] = frozenset(
    {
        ErrorCode.MODEL_CONFIG_INVALID.value,
        ErrorCode.MODEL_CONNECT_FAILED.value,
        ErrorCode.MODEL_READ_TIMEOUT.value,
        ErrorCode.MODEL_HTTP_CLIENT_ERROR.value,
        ErrorCode.MODEL_HTTP_SERVER_ERROR.value,
        ErrorCode.MODEL_RESPONSE_INVALID.value,
    }
)


@dataclass(frozen=True)
class ModelJob:
    """一栏需要模型判定的取材任务。

    ``field_name`` 是首页栏目名（**不一定等于**工具内部产出的栏位名：入院病情
    标志一栏会拆成「入院病情标志·<诊断名>」多条），因此这里显式给出栏位名，
    让降级事件能指名道姓地说「哪一栏没答上来」。
    """

    field_name: str
    tool: BaseTool
    args: dict[str, Any] = field(default_factory=dict)
    tool_name: str = ""

    def __post_init__(self) -> None:
        if not self.tool_name:
            object.__setattr__(self, "tool_name", getattr(self.tool, "name", "") or self.field_name)


@dataclass(frozen=True)
class DegradationEvent:
    """一次降级：这一栏没答上来。"""

    field_name: str
    tool: str = ""
    error_code: str = ""
    reason: str = ""
    next_action: str = NEXT_ACTION_RETRY
    #: 来源原文候选片段 + 出处位置（降级时唯一交出去的东西）。
    raw_excerpts: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "tool": self.tool,
            "error_code": self.error_code,
            "reason": self.reason,
            "next_action": self.next_action,
            "raw_excerpts": [dict(item) for item in self.raw_excerpts],
        }


@dataclass
class ExtractionOutcome:
    """一趟模型相关取材的结果（降级与否都在这里）。"""

    degraded: bool = False
    order_state: str = OrderState.EXTRACTING.value
    candidates: list[FieldCandidate] = field(default_factory=list)
    filled_fields: list[str] = field(default_factory=list)
    absent_fields: list[str] = field(default_factory=list)
    failed_fields: list[str] = field(default_factory=list)
    confirmed_fields: list[str] = field(default_factory=list)
    submission_body: list[dict[str, Any]] = field(default_factory=list)
    #: 降级时交出去的原文候选片段 + 出处位置（唯一交出去的东西）。
    raw_excerpts: list[dict[str, Any]] = field(default_factory=list)
    events: list[DegradationEvent] = field(default_factory=list)
    error_code: str = ""
    reason: str = ""
    resumed: bool = False
    #: 本轮复用上一轮候选的栏位（没有重复调模型 → 没有重复计费）。
    reused_fields: list[str] = field(default_factory=list)
    #: 本轮真正调过模型的栏位。
    invoked_fields: list[str] = field(default_factory=list)
    #: 本轮真实发出的模型调用次数。
    model_call_count: int = 0
    #: 本轮真实发出的提交次数（重投不计）。
    submit_attempts: int = 0
    #: 恒为 False：降级路径不选值，模型给的也只是候选。
    auto_selected: bool = False
    snapshot_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "degraded": self.degraded,
            "order_state": self.order_state,
            "candidates": [item.to_dict() for item in self.candidates],
            "filled_fields": list(self.filled_fields),
            "absent_fields": list(self.absent_fields),
            "failed_fields": list(self.failed_fields),
            "confirmed_fields": list(self.confirmed_fields),
            "submission_body": list(self.submission_body),
            "raw_excerpts": [dict(item) for item in self.raw_excerpts],
            "events": [event.to_dict() for event in self.events],
            "error_code": self.error_code,
            "reason": self.reason,
            "resumed": self.resumed,
            "reused_fields": list(self.reused_fields),
            "invoked_fields": list(self.invoked_fields),
            "model_call_count": self.model_call_count,
            "submit_attempts": self.submit_attempts,
            "auto_selected": self.auto_selected,
            "snapshot_path": self.snapshot_path,
        }


class ModelBackedExtraction:
    """模型相关的那一段取材 + 降级守护。

    用法::

        runner = ModelBackedExtraction(gateway=gateway, collector=collector)
        outcome = runner.run(case, jobs=[ModelJob("主要诊断", PrimaryDiagnosisTool(gateway=gateway))])
        if outcome.degraded:
            print(outcome.raw_excerpts)   # 只有原文片段与出处位置
        else:
            runner.confirm("主要诊断", "adopt", confirmed_by="李编码员")
    """

    def __init__(
        self,
        *,
        gateway: Any = None,
        collector: Optional[TraceCollector] = None,
        order: Optional[OrderStateMachine] = None,
        gate: Optional[ConfirmationGate] = None,
        idempotency: Optional[Any] = None,
        operator: str = "",
        submit_version: int = 1,
        snapshot_dir: Optional[Path | str] = None,
    ) -> None:
        self.gateway = gateway
        self.collector = collector if collector is not None else TraceCollector()
        self._order = order
        self._injected_gate = gate
        self.gate = gate if gate is not None else ConfirmationGate(operator=operator)
        self.idempotency = idempotency
        self.operator = operator
        self.submit_version = submit_version
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir is not None else None
        self.outcome: Optional[ExtractionOutcome] = None

    # —— 只读视图 ——

    @property
    def order(self) -> OrderStateMachine:
        """整单状态机（降级时停在 ``extracting``）。"""
        if self._order is None:
            self._order = OrderStateMachine()
        return self._order

    # —— 主流程 ——

    def run(self, case: CasePackage, *, jobs: Sequence[ModelJob]) -> ExtractionOutcome:
        """跑一趟模型相关取材。"""
        self._ensure_order(case)
        outcome = self._execute(case, jobs, reused={}, resumed=False)
        self._settle(outcome)
        self._persist_snapshot(case, outcome)
        self.outcome = outcome
        return outcome

    def resume(
        self,
        case: CasePackage,
        *,
        jobs: Sequence[ModelJob],
        previous: Optional[ExtractionOutcome] = None,
        snapshot: Optional[Path | str | Mapping[str, Any]] = None,
        previous_trace: Optional[Any] = None,
    ) -> ExtractionOutcome:
        """模型恢复后重跑同一单。

        「不重复计费」在这里落地：上一轮**已解决**的栏（取到值 / 来源中确无）
        直接复用候选，**不再调模型**；只有上一轮失败或没跑成的栏才重新调。

        复用来源二选一：

        - ``previous``：上一轮的结果对象（同一进程内续跑）；
        - ``snapshot``：上一轮的续跑快照文件或字典（跨进程续跑）。

        两者都没给时报错 —— 「从轨迹续跑」必须有上一轮的结论可依，
        否则「续跑」就变成了「从头再跑一遍还假装是续跑」。
        """
        self._ensure_order(case)
        reusable = self._reusable(previous=previous, snapshot=snapshot)
        if previous_trace is not None:
            self._merge_trace(previous_trace)
        outcome = self._execute(case, jobs, reused=reusable, resumed=True)
        self._settle(outcome)
        self._persist_snapshot(case, outcome)
        self.outcome = outcome
        return outcome

    # —— 执行 ——

    def _execute(
        self,
        case: CasePackage,
        jobs: Sequence[ModelJob],
        *,
        reused: Mapping[str, list[FieldCandidate]],
        resumed: bool,
    ) -> ExtractionOutcome:
        candidates: list[FieldCandidate] = []
        events: list[DegradationEvent] = []
        invoked: list[str] = []
        reused_fields: list[str] = []
        model_calls_before = len(self.collector.model_calls)

        for job in jobs:
            if job.field_name in reused:
                # 上一轮已经解决：复用候选，不再调模型（不重复计费）。
                candidates.extend(reused[job.field_name])
                reused_fields.append(job.field_name)
                self.collector.record_tool(
                    tool=job.tool_name,
                    field_name=job.field_name,
                    status=FieldStatus.FILLED.value,
                    is_degraded=False,
                    notes=["复用上一轮候选，未重复调用模型（不重复计费）"],
                )
                continue

            invoked.append(job.field_name)
            self._attach_traced_gateway(job)
            started = time.perf_counter()
            try:
                result = job.tool.invoke(job.args, case)
            except ExtractionError as err:
                events.append(self._event_from_error(job, err))
                candidates.append(self._failed_candidate(job, err.code.value, err.message))
                self.collector.record_tool(
                    tool=job.tool_name,
                    field_name=job.field_name,
                    status=FieldStatus.FAILED.value,
                    error_code=err.code.value,
                    is_degraded=True,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                    notes=[err.message],
                )
                continue

            status = result.analysis_status
            elapsed = round((time.perf_counter() - started) * 1000, 3)
            if status is FieldStatus.FAILED:
                reason = str(result.metadata.get("reason") or "")
                error_code = str(result.metadata.get("error_code") or "")
                events.append(
                    DegradationEvent(
                        field_name=job.field_name,
                        tool=job.tool_name,
                        error_code=error_code or ErrorCode.MODEL_RESPONSE_INVALID.value,
                        reason=reason,
                        next_action=NEXT_ACTION_RETRY,
                        raw_excerpts=tuple(result.metadata.get("raw_excerpts") or []),
                    )
                )
                candidates.append(self._failed_candidate(job, error_code, reason))
                self.collector.record_tool(
                    tool=job.tool_name,
                    field_name=job.field_name,
                    status=FieldStatus.FAILED.value,
                    error_code=error_code,
                    is_degraded=True,
                    elapsed_ms=elapsed,
                    notes=[reason],
                )
                continue

            candidates.extend(result.payload)
            self.collector.record_tool(
                tool=job.tool_name,
                field_name=job.field_name,
                status=status.value,
                elapsed_ms=elapsed,
                notes=[str(item) for item in (result.metadata.get("notes") or [])],
            )

        # 三态终态（每栏一种）——与界面 / 审计 / 提交体同一口径。
        outcomes = resolve_outcomes(
            candidates, document_ids={doc.doc_id for doc in case.documents}
        )
        filled = [name for name, item in outcomes.items() if item.filled]
        absent = [name for name, item in outcomes.items() if item.absent]
        failed = [name for name, item in outcomes.items() if item.failed]

        # 候选进确认闸门（降级时这一栏以失败支进闸门，不是候选态）。
        self.gate.load(candidates)

        raw_excerpts: list[dict[str, Any]] = []
        for event in events:
            raw_excerpts.extend(dict(item) for item in event.raw_excerpts)

        first = events[0] if events else None
        outcome = ExtractionOutcome(
            degraded=bool(events),
            order_state=self._order_state(),
            candidates=candidates,
            filled_fields=filled,
            absent_fields=absent,
            failed_fields=failed,
            confirmed_fields=list(self.gate.confirmed_fields()),
            submission_body=self.gate.submission_body(),
            raw_excerpts=raw_excerpts,
            events=events,
            error_code=first.error_code if first else "",
            reason=first.reason if first else "",
            resumed=resumed,
            reused_fields=reused_fields,
            invoked_fields=invoked,
            model_call_count=max(0, len(self.collector.model_calls) - model_calls_before),
            auto_selected=False,
        )
        return outcome

    # —— 状态与闸门 ——

    def _ensure_order(self, case: CasePackage) -> None:
        if self._order is None:
            self._order = OrderStateMachine(inpatient_no=case.inpatient_no or "")
        if self._order.state is OrderState.RECEIVED:
            self._order.transition(
                OrderState.EXTRACTING,
                note="开始模型相关取材（主诊断候选 / 入院病情标志 / 主次排序）",
            )
        elif self._order.state is not OrderState.EXTRACTING:
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                f"整单当前态是「{self._order.state.value}」，不能开始取材："
                "降级路径只从 received / extracting 进入。",
                current=self._order.state.value,
            )

    def _settle(self, outcome: ExtractionOutcome) -> None:
        """降级 → 停在 extracting；不降级 → 进 candidates_ready。"""
        if outcome.degraded:
            # 登记但不推进：状态停在 extracting，界面上这一单显示「取材中」。
            self._order.mark_blocked(
                outcome.error_code or ErrorCode.MODEL_RESPONSE_INVALID.value,
                outcome.reason or "模型不可达：整单停在 extracting，未推进状态",
            )
            outcome.order_state = self._order.state.value
            outcome.submission_body = []
            outcome.confirmed_fields = []
            return
        if self._order.state is OrderState.EXTRACTING:
            self._order.transition(OrderState.CANDIDATES_READY, note="候选齐备，可交人工确认")
        outcome.order_state = self._order.state.value

    def _order_state(self) -> str:
        return self._order.state.value if self._order is not None else OrderState.EXTRACTING.value

    def confirm(
        self,
        field_name: str,
        choice: Any,
        **kwargs: Any,
    ) -> ConfirmationRecord:
        """确认一个字段。**降级中一律拒绝**（E2801）。"""
        self._require_not_degraded("确认")
        return self.gate.confirm(field_name, choice, **kwargs)

    def submission_body(self) -> list[dict[str, Any]]:
        """提交体。**降级中恒为空**（E2802 那条纪律的正面表现）。"""
        if self.outcome is not None and self.outcome.degraded:
            return []
        return self.gate.submission_body()

    def submit(
        self,
        payload: Any,
        *,
        submit_fn: Any,
        inpatient_no: str = "",
        submit_version: Optional[int] = None,
    ) -> dict[str, Any]:
        """提交一次。**降级中一律拒绝**（E2802）；同一幂等键不重复提交。

        出站协议由 ``outbound/mpi_submit.py``（任务 40）实现；本模块只做
        **守门**与**幂等**：降不放行、同键不重发。
        """
        self._require_not_degraded("提交")
        body = self.gate.submission_body()
        if not body:
            raise ExtractionError(
                ErrorCode.STATE_PRECONDITION_FAILED,
                "提交体为空：未确认字段不进提交体，不得提交。",
                requirement="提交体非空（字段已逐条确认）",
                confirmed=len(self.gate.confirmed_fields()),
                pending=len(self.gate.pending_fields()),
            )
        key_no = inpatient_no or (self._order.inpatient_no if self._order else "")
        version = submit_version if submit_version is not None else self.submit_version
        if self.idempotency is not None:
            result = self.idempotency.submit_once(
                key_no, version, submit_fn, payload=payload
            )
            if self.outcome is not None:
                self.outcome.submit_attempts += 0 if result.replayed else 1
            return result.to_dict()
        receipt = submit_fn(payload)
        if self.outcome is not None:
            self.outcome.submit_attempts += 1
        return {"replayed": False, "receipt": receipt}

    def _require_not_degraded(self, action: str) -> None:
        if self.outcome is not None and self.outcome.degraded:
            raise ExtractionError(
                ErrorCode.DEGRADED_CONFIRM_BLOCKED
                if action == "确认"
                else ErrorCode.DEGRADED_SUBMIT_BLOCKED,
                f"降级中不得{action}：模型不可达这一栏还没判出来，"
                "只交出原文片段与出处位置，等模型可达后重跑或由编码员人工判断。",
                action=action,
                error_code=self.outcome.error_code,
                failed_fields=list(self.outcome.failed_fields),
            )

    # —— 续跑 ——

    def _reusable(
        self,
        *,
        previous: Optional[ExtractionOutcome],
        snapshot: Optional[Path | str | Mapping[str, Any]],
    ) -> dict[str, list[FieldCandidate]]:
        """算出「上一轮已解决、可直接复用」的栏位。"""
        reusable: dict[str, list[FieldCandidate]] = {}
        if previous is not None:
            outcomes = resolve_outcomes(previous.candidates)
            for name, item in outcomes.items():
                if item.status is FieldStatus.FAILED:
                    continue
                reusable[name] = [
                    candidate
                    for candidate in previous.candidates
                    if candidate.field_name == name and candidate.status is not FieldStatus.FAILED
                ]
        if snapshot is not None:
            loaded = self._load_snapshot(snapshot)
            for name, candidates in loaded.reusable().items():
                reusable[name] = candidates
        if not reusable:
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                "续跑缺少上一轮的结论：既没有上一轮的结果对象，也没有续跑快照。"
                "没有可复用的栏位时，续跑等于从头再跑一遍 —— 请显式改走新的一趟。",
            )
        return reusable

    def _load_snapshot(self, snapshot: Path | str | Mapping[str, Any]) -> ResumeSnapshot:
        if isinstance(snapshot, Mapping):
            return ResumeSnapshot.from_dict(dict(snapshot))
        return ResumeSnapshot.read(Path(snapshot))

    def _merge_trace(self, previous_trace: Any) -> None:
        """把上一轮的轨迹并进来（一单的多次运行合在一份轨迹里）。"""
        collector = previous_trace
        if isinstance(previous_trace, Mapping):
            collector = TraceCollector.from_dict(dict(previous_trace))
        if isinstance(collector, TraceCollector):
            self.collector.merge_from(collector)

    def _persist_snapshot(self, case: CasePackage, outcome: ExtractionOutcome) -> None:
        """落续跑快照（供跨进程续跑复用候选，避免重复调模型）。"""
        if self.snapshot_dir is None:
            return
        snapshot = build_snapshot(
            inpatient_no=case.inpatient_no or "",
            case_no=case.case_no or "",
            submit_version=self.submit_version,
            degraded=outcome.degraded,
            error_code=outcome.error_code,
            reason=outcome.reason,
            candidates=outcome.candidates,
        )
        path = snapshot_path(self.snapshot_dir, case.inpatient_no or "", self.submit_version)
        snapshot.write(path)
        outcome.snapshot_path = str(path)

    # —— 辅助 ——

    def _attach_traced_gateway(self, job: ModelJob) -> None:
        """给工具的模型网关套一层轨迹记录器。

        套在**网关外层**：调用成功记用量与摘要哈希，调用失败记 ``is_degraded``
        与错误码后把异常原样抛出。降级与否的判定仍在工具层 —— 网关不替工具做主。
        """
        tool = job.tool
        raw = getattr(tool, "gateway", None)
        if raw is None or isinstance(raw, TracedGateway):
            return
        tool.gateway = TracedGateway(
            raw,
            self.collector,
            tool=job.tool_name,
            field_name=job.field_name,
        )

    def _failed_candidate(self, job: ModelJob, error_code: str, reason: str) -> FieldCandidate:
        """降级栏位的字段级失败候选。

        落成 ``failed`` 而不是 ``absent``：来源里**有**这句话，只是模型没答上来，
        把它写成「来源中确无」等于把一次故障伪装成一次业务事实。
        """
        return FieldCandidate(
            field_name=job.field_name,
            value=None,
            status=FieldStatus.FAILED,
            basis="",
            source_tool=job.tool_name,
            note=f"取材失败：[{error_code}] {reason}",
            failure_cause=FailureCause.EXTRACTION,
        )

    def _event_from_error(self, job: ModelJob, err: ExtractionError) -> DegradationEvent:
        """工具抛异常时的降级事件（异常原样带进原因，不吞）。"""
        return DegradationEvent(
            field_name=job.field_name,
            tool=job.tool_name,
            error_code=err.code.value,
            reason=err.message,
            next_action=NEXT_ACTION_RETRY,
            raw_excerpts=(),
        )


def build_model_jobs(
    *,
    gateway: Any = None,
    pending: Optional[Any] = None,
) -> list[ModelJob]:
    """本轮产品里**需要模型判定**的那两栏。

    - **主要诊断**（候选与理由，标「经验推断」，见
      ``tools/primary_diagnosis.py``）；
    - **入院病情标志**（四取值候选，见 ``tools/admission_condition.py``）。

    这两栏的共同点是「没有明文判定算子，只能由模型给候选、由人确认」——
    因此它们也是模型不可达时最先卡住的两栏。
    """
    from ..tools.admission_condition import AdmissionConditionTool
    from ..tools.primary_diagnosis import PrimaryDiagnosisTool

    jobs = [
        ModelJob(
            field_name="主要诊断",
            tool=PrimaryDiagnosisTool(gateway=gateway, pending=pending),
        ),
    ]
    if pending is not None:
        jobs.append(
            ModelJob(
                field_name="入院病情标志",
                tool=AdmissionConditionTool(gateway=gateway, pending=pending),
            )
        )
    return jobs


__all__ = [
    "MODEL_ERROR_CODES",
    "NEXT_ACTION_RETRY",
    "NEXT_ACTION_REVIEW",
    "DegradationEvent",
    "ExtractionOutcome",
    "ModelBackedExtraction",
    "ModelJob",
    "build_model_jobs",
]
