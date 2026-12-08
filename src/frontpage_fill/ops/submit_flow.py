"""端到端提交链路：病历包 → 候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出。

这条链路把产品的主干一次跑通：一份住院病历包进来，经过取材与守门，由编码员
逐栏三选一确认，走幂等闸门提交到病案平台，拿回回执，落出可核对的三件套
（填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON）。

链路里有**四道闸门**，顺序固定，任何一道不过都不往下走：

1. **守门**（``guard``）—— 硬违规当场拦下，**不出站**。不合规的首页发出去，
   平台上落的就是一份脏数据，撤不回来。
2. **确认闸门**（``confirm.ConfirmationGate``）—— 未确认的栏位与取材失败的栏位
   都不进提交体；只要还有未确认栏位（且不是取材失败），就拒绝提交。
3. **幂等闸门**（``state.idempotency``）—— 同一把键（住院号 + 提交版本）只发
   一次，重投拿首次回执，平台上不会落两份首页。
4. **降级闸门**（``outbound.mpi_submit``）—— 取材处在降级中（模型不可达）时
   一律拒绝提交：值还没判出来，送出去的是没人确认过的表。

出站对接面是**院内病案平台接口**（``POST {CF_MPI_BASE_URL}/api/v1/medical-record/frontpage``），
凭据（主机地址 / 令牌 / 应用标识）全部从环境变量读，代码里不写死端点。测试里
用的本地平台替身是**协议级测试替身**，只出现在测试层（``tests/mpi_stub.py``），
不进产品代码。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..confirm import ConfirmationChoice, ConfirmationGate
from ..errors import ErrorCode, ExtractionError
from ..export import ExportArtifacts, export_bundle
from ..guard import GuardReport
from ..models import FieldCandidate, OrderState
from ..outbound.mpi_submit import (
    FrontpageSubmitService,
    MpiSubmitClient,
    SubmitResult,
)
from ..state.idempotency import IdempotencyService, IdempotencyStore
from ..state.order_state import OrderStateMachine
from .inbound import SOURCE_FILE, load_inbound
from .pipeline import (
    build_trace_document,
    caliber_guardrail,
    candidate_rows,
    evaluate_guard,
    extract_state,
    write_candidates_csv,
    write_guard_report,
)

# —— 退出码（CLI 运维通道与端到端脚本共用） ——
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_CONVERGED = 3
EXIT_SUBMIT_ERROR = 4
EXIT_GUARD_BLOCKED = 7
EXIT_PENDING_FIELDS = 8
EXIT_REJECTED = 9
EXIT_PENDING_ACK = 10

#: 确认动作 → 闸门动作（同一套三选一：采纳 / 改写 / 留空并说明）。
CHOICE_BY_NAME: dict[str, ConfirmationChoice] = {
    "adopt": ConfirmationChoice.ADOPT,
    "rewrite": ConfirmationChoice.REWRITE,
    "blank_with_reason": ConfirmationChoice.BLANK_WITH_REASON,
}


@dataclass(frozen=True)
class ConfirmationInstruction:
    """一条确认指令（哪个栏、做什么动作、取值或原因是什么）。

    CLI 与端到端脚本用同一份指令结构：``--adopt 主要诊断`` 是一条
    ``adopt`` 指令，``--rewrite 离院方式=转院`` 是一条 ``rewrite`` 指令，
    ``--blank 其他诊断=本次住院无其他诊断`` 是一条 ``blank_with_reason``。
    """

    field_name: str
    choice: ConfirmationChoice
    value: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "choice": self.choice.value,
            "value": self.value,
            "reason": self.reason,
        }


def parse_instruction(raw: str, choice: str) -> ConfirmationInstruction:
    """把 ``"字段名=取值"`` 解析成一条确认指令。

    改写必须带取值、留空必须带原因 —— 这两条由闸门再判一次（守卫在
    ``state/field_state.py``），这里先给一句人话报错，不让人等到闸门才
    知道自己写漏了。
    """
    text = str(raw or "").strip()
    if not text:
        raise ExtractionError(
            ErrorCode.TOOL_ARGS_INVALID,
            "确认指令为空：写「字段名」或「字段名=取值」。",
        )
    field_name, _, tail = text.partition("=")
    field_name = field_name.strip()
    tail = tail.strip()
    resolved = CHOICE_BY_NAME.get(str(choice))
    if resolved is None:
        raise ExtractionError(
            ErrorCode.TOOL_ARGS_INVALID,
            f"未知的确认动作「{choice}」：可选值为 采纳 / 改写 / 留空并说明。",
        )
    if resolved is ConfirmationChoice.REWRITE and not tail:
        raise ExtractionError(
            ErrorCode.TOOL_ARGS_INVALID,
            f"改写「{field_name}」必须给出新取值：写成 --rewrite {field_name}=新取值。",
            field_name=field_name,
        )
    if resolved is ConfirmationChoice.BLANK_WITH_REASON and not tail:
        raise ExtractionError(
            ErrorCode.TOOL_ARGS_INVALID,
            f"留空并说明「{field_name}」必须写明原因：写成 --blank {field_name}=原因。",
            field_name=field_name,
        )
    value = tail if resolved is ConfirmationChoice.REWRITE else ""
    reason = tail if resolved is ConfirmationChoice.BLANK_WITH_REASON else ""
    return ConfirmationInstruction(
        field_name=field_name,
        choice=resolved,
        value=value,
        reason=reason,
    )


@dataclass
class SubmitFlowResult:
    """端到端链路的结论（界面 / CLI / 测试都看这一份）。"""

    inpatient_no: str
    case_no: str
    submit_version: int
    operator: str
    source: str
    candidates: list[FieldCandidate] = field(default_factory=list)
    source_tools: list[str] = field(default_factory=list)
    gate: Optional[ConfirmationGate] = None
    guard_report: Optional[GuardReport] = None
    guardrail: dict[str, Any] = field(default_factory=dict)
    submit_result: Optional[SubmitResult] = None
    artifacts: Optional[ExportArtifacts] = None
    trace_document: dict[str, Any] = field(default_factory=dict)
    receipt_path: Optional[Path] = None
    candidates_csv: Optional[Path] = None
    guard_report_path: Optional[Path] = None
    trace_path: Optional[Path] = None
    confirmed_fields: list[str] = field(default_factory=list)
    pending_fields: list[str] = field(default_factory=list)
    failed_fields: list[str] = field(default_factory=list)
    omitted_fields: list[str] = field(default_factory=list)
    order_state: str = ""
    blocked_reason: str = ""
    not_converged: bool = False
    gap_fields: list[str] = field(default_factory=list)
    exit_code: int = EXIT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "submit_version": int(self.submit_version),
            "operator": self.operator,
            "source": self.source,
            "source_tools": list(self.source_tools),
            "confirmed_fields": list(self.confirmed_fields),
            "pending_fields": list(self.pending_fields),
            "failed_fields": list(self.failed_fields),
            "omitted_fields": list(self.omitted_fields),
            "order_state": self.order_state,
            "blocked_reason": self.blocked_reason,
            "not_converged": self.not_converged,
            "gap_fields": list(self.gap_fields),
            "exit_code": int(self.exit_code),
            "guard_violations": (
                [item.to_dict() for item in self.guard_report.violations]
                if self.guard_report
                else []
            ),
            "submit_result": (
                self.submit_result.to_dict() if self.submit_result is not None else None
            ),
            "receipt_path": str(self.receipt_path) if self.receipt_path else "",
            "candidates_csv": str(self.candidates_csv) if self.candidates_csv else "",
            "guard_report_path": str(self.guard_report_path) if self.guard_report_path else "",
            "trace_path": str(self.trace_path) if self.trace_path else "",
            "artifacts": self.artifacts.to_dict() if self.artifacts is not None else None,
        }


def _order_machine(inpatient_no: str) -> OrderStateMachine:
    """把整单态推到「确认环节」——提交的前置条件。

    走的是真实迁移（``received → extracting → candidates_ready → confirming``），
    不是直接置态：非法迁移守卫要真的在跑，否则「提交必须建立在逐字段确认之后」
    这条纪律就没有牙齿。
    """
    machine = OrderStateMachine(inpatient_no=inpatient_no)
    machine.transition(OrderState.EXTRACTING)
    machine.transition(OrderState.CANDIDATES_READY)
    machine.transition(OrderState.CONFIRMING)
    return machine


def _write_receipt(
    path: Path,
    result: SubmitFlowResult,
) -> Path:
    """回执落盘（编码员事后要凭回执号去平台上核对）。"""
    document: dict[str, Any] = {
        "inpatient_no": result.inpatient_no,
        "case_no": result.case_no,
        "submit_version": int(result.submit_version),
        "operator": result.operator,
        "order_state": result.order_state,
        "confirmed_fields": list(result.confirmed_fields),
        "omitted_fields": list(result.omitted_fields),
        "idempotency_key": f"{result.inpatient_no}#{int(result.submit_version)}",
    }
    if result.submit_result is not None:
        document["receipt"] = result.submit_result.to_dict()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def run_submit_flow(
    *,
    case_path: Optional[Path] = None,
    out_dir: Path,
    operator: str = "",
    source: str = SOURCE_FILE,
    inpatient_no: str = "",
    instructions: Sequence[ConfirmationInstruction] = (),
    submit_version: int = 1,
    env: Optional[Mapping[str, str]] = None,
    client: Optional[MpiSubmitClient] = None,
    idempotency: Optional[IdempotencyService] = None,
    db_path: Optional[Path | str] = None,
    degraded: bool = False,
) -> SubmitFlowResult:
    """跑完整条链路。

    ``client`` / ``idempotency`` 可注入（测试用本地平台替身与临时台账）；
    不注入时走**环境变量里的院内正式对接面**（``CF_MPI_*``）。
    """
    package = load_inbound(source, case_path=case_path, inpatient_no=inpatient_no)
    package, state, not_converged = extract_state(package)

    result = SubmitFlowResult(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        submit_version=int(submit_version),
        operator=operator,
        source=source,
        candidates=list(state.candidates),
        source_tools=sorted({str(call.get("tool", "")) for call in state.tool_calls if call.get("tool")}),
        not_converged=not_converged is not None,
        gap_fields=[str(name) for name in (state.gap_fields or [])],
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    result.candidates_csv = write_candidates_csv(
        candidate_rows(state), out_dir / "frontpage-candidates.csv"
    )

    guardrail = caliber_guardrail(package)
    guard_report = evaluate_guard(state)
    result.guardrail = guardrail
    result.guard_report = guard_report
    result.guard_report_path = write_guard_report(
        out_dir / "guard-report.json",
        package,
        guard_report,
        guardrail,
        operator=operator,
    )

    result.trace_document = build_trace_document(package, state, guardrail)
    result.trace_path = out_dir / "frontpage-run.json"
    result.trace_path.write_text(
        json.dumps(result.trace_document, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if not_converged is not None:
        result.blocked_reason = (
            "取材未收敛，缺口字段：" + "、".join(result.gap_fields)
        )
        result.exit_code = EXIT_NOT_CONVERGED
        return result

    # —— 闸门一：守门。硬违规当场拦下，**不出站**。 ——
    if guard_report.violations:
        result.blocked_reason = "守门硬违规：" + "；".join(
            f"[{item.rule_id}] {item.title}" for item in guard_report.violations
        )
        result.exit_code = EXIT_GUARD_BLOCKED
        return result

    # —— 确认闸门：逐栏三选一。 ——
    document_ids = {doc.doc_id for doc in package.documents}
    gate = ConfirmationGate(operator=operator, document_ids=document_ids)
    gate.load(state.candidates)
    result.gate = gate

    for instruction in instructions:
        gate.confirm(
            instruction.field_name,
            instruction.choice,
            value=instruction.value or None,
            reason=instruction.reason,
            confirmed_by=operator or None,
        )

    result.confirmed_fields = gate.confirmed_fields()
    result.pending_fields = gate.pending_fields()
    result.failed_fields = gate.failed_fields()

    blocking = [name for name in result.pending_fields if name not in result.failed_fields]
    if blocking:
        result.blocked_reason = (
            f"尚有 {len(blocking)} 个字段未确认，不得提交：" + "、".join(blocking)
        )
        result.exit_code = EXIT_PENDING_FIELDS
        return result

    # —— 闸门三 / 四：幂等 + 降级，出站提交。 ——
    machine = _order_machine(package.inpatient_no)
    service = FrontpageSubmitService(
        client=client,
        env=env,
        idempotency=idempotency
        or IdempotencyService(store=IdempotencyStore(db_path=db_path)),
        order_machine=machine,
    )
    try:
        submit_result = service.submit(
            gate,
            inpatient_no=package.inpatient_no,
            case_no=package.case_no,
            submit_version=int(submit_version),
            operator=operator,
            degraded=degraded,
        )
    except ExtractionError as err:
        result.blocked_reason = f"[{err.code.value}] {err.message}"
        result.order_state = machine.record.state.value
        result.exit_code = EXIT_SUBMIT_ERROR
        return result
    finally:
        if client is None:
            service.client.close()

    result.submit_result = submit_result
    result.order_state = submit_result.order_state or machine.record.state.value
    result.omitted_fields = list(submit_result.omitted_fields)

    # —— 回执 + 三件套。 ——
    result.receipt_path = _write_receipt(
        out_dir / f"{package.inpatient_no}-v{int(submit_version)}-回执.json", result
    )
    result.artifacts = export_bundle(
        candidates=state.candidates,
        trace_document=result.trace_document,
        out_dir=out_dir,
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        submit_version=int(submit_version),
        audit_rows=gate.audit.rows(),
    )

    if submit_result.accepted:
        result.exit_code = EXIT_OK
    elif submit_result.rejected:
        result.exit_code = EXIT_REJECTED
    else:
        result.exit_code = EXIT_PENDING_ACK
    return result


__all__ = [
    "CHOICE_BY_NAME",
    "EXIT_GUARD_BLOCKED",
    "EXIT_NOT_CONVERGED",
    "EXIT_OK",
    "EXIT_PENDING_ACK",
    "EXIT_PENDING_FIELDS",
    "EXIT_REJECTED",
    "EXIT_SUBMIT_ERROR",
    "EXIT_USAGE",
    "ConfirmationInstruction",
    "SubmitFlowResult",
    "parse_instruction",
    "run_submit_flow",
]
