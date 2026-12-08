"""界面侧「提交首页」接线：把窗口里的逐栏确认接到已有的端到端提交链路。

界面**不另写一份提交逻辑**。报文裁剪、幂等键、回执解析与四类错误语义都在
``outbound/mpi_submit``；整条链路的编排（守门 → 确认闸门 → 幂等 → 出站 →
回执 → 三件套导出）在 ``ops/submit_flow.run_submit_flow``。本模块只做界面
该做的三件事：

1. **判断能不能提交**（:func:`assess_readiness`）—— 已确认栏位齐备、无守门硬
   违规、无取材失败栏位、留了确认人；
2. **把窗口里的确认翻译成链路认识的指令**（:func:`instructions_from_gate`）
   —— 编码员在窗口里点的每一次「采纳 / 改写 / 留空并说明」都变成一条
   ``ConfirmationInstruction``。链路照单执行，**不替人拍板**；
3. **跑这条已有链路**（:func:`run_ui_submit`）—— 出站凭据从环境变量读，
   幂等键 = 住院号 + 提交版本。

**界面比链路严一档，这是有意的**：链路允许「取材失败的栏位不进提交体」
照发（CLI 运维通道用的就是这个口径），但窗口是岗位日常入口 —— 编码员面前
这份首页缺着一栏，多半是取材没跑完。因此窗口要求「有失败栏位就不给发」，
并把原因写在按钮上让人知道下一步该干什么（重试取材 / 人工核对原文）。

链路负责「发出去对不对」，界面负责「人看得懂吗」。两边共用同一套规则、
同一份三态口径，不各写一套判断。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from ..confirm import ConfirmationChoice, ConfirmationGate
from ..guard import GuardEngine, GuardReport
from ..ops.inbound import SOURCE_FILE
from ..ops.submit_flow import ConfirmationInstruction, SubmitFlowResult, run_submit_flow
from ..outbound.mpi_submit import MpiSubmitClient
from ..state.idempotency import IdempotencyService


@dataclass(frozen=True)
class SubmitReadiness:
    """能不能提交，以及为什么不能。

    ``reason`` 是**给人看的一句话**，直接写进按钮的 tooltip 与状态栏 ——
    禁用一个按钮却不说为什么，是最伤信任的一种做法。
    """

    ready: bool
    reason: str
    confirmed_fields: tuple[str, ...] = ()
    blocking_fields: tuple[str, ...] = ()
    failed_fields: tuple[str, ...] = ()
    violation_titles: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": bool(self.ready),
            "reason": self.reason,
            "confirmed_fields": list(self.confirmed_fields),
            "blocking_fields": list(self.blocking_fields),
            "failed_fields": list(self.failed_fields),
            "violation_titles": list(self.violation_titles),
        }


def guard_report_for(candidates: Sequence[Any]) -> GuardReport:
    """按当前候选集跑一遍守门（与链路同一套规则、同一份口径）。

    守门看的是**候选集**而不是最终值表 —— 同一栏可能从结构化来源和文书抽到
    两条不同表述，唯一性规则要在候选层面判（见 ``guard/rules.py``）。
    """
    if not candidates:
        return GuardReport()
    return GuardEngine().evaluate_candidates(candidates)


def assess_readiness(
    gate: ConfirmationGate,
    *,
    guard_report: Optional[GuardReport] = None,
    operator: str = "",
) -> SubmitReadiness:
    """判断窗口此刻能不能提交。

    四道前置条件，**按「先说不改的」排**：

    1. 有没有首页字段（没导入病历包）；
    2. 守门有没有硬违规（有就改字段，改完再提交）；
    3. 有没有取材失败的栏位（这一栏压根没取到值，不算已确认）；
    4. 有没有未确认的栏位（没确认的不进提交体，链路会拒发）。
    """
    confirmed = tuple(gate.confirmed_fields())
    failed = tuple(gate.failed_fields())
    failed_set = set(failed)
    pending = tuple(gate.pending_fields())
    blocking = tuple(name for name in pending if name not in failed_set)
    violations = tuple(
        f"[{item.rule_id}] {item.title}"
        for item in (guard_report.violations if guard_report is not None else [])
    )

    if not gate.field_names():
        return SubmitReadiness(
            False,
            "还没导入住院病历包：没有可提交的首页字段。",
        )

    if violations:
        return SubmitReadiness(
            False,
            "守门硬违规未处理：" + "；".join(violations),
            confirmed,
            blocking,
            failed,
            violations,
        )

    if failed:
        return SubmitReadiness(
            False,
            f"有 {len(failed)} 栏取材失败（{'、'.join(failed)}）："
            "没取到值的栏位不能算已确认。先重试取材，或人工核对原文后改写。",
            confirmed,
            blocking,
            failed,
            violations,
        )

    if blocking:
        return SubmitReadiness(
            False,
            f"尚有 {len(blocking)} 个字段未确认：{'、'.join(blocking)}。"
            "未确认的栏位不进提交体。",
            confirmed,
            blocking,
            failed,
            violations,
        )

    if confirmed and not str(operator or "").strip():
        return SubmitReadiness(
            False,
            "提交前必须填确认人（确认条右下的「确认人」）："
            "没有责任人的「已提交」不可追溯。",
            confirmed,
            blocking,
            failed,
            violations,
        )

    return SubmitReadiness(
        True,
        f"已确认 {len(confirmed)} 栏，可以提交。",
        confirmed,
        blocking,
        failed,
        violations,
    )


def instructions_from_gate(gate: ConfirmationGate) -> list[ConfirmationInstruction]:
    """把窗口里的逐栏确认翻译成链路的确认指令。

    **只翻译已确认的栏位** —— 没确认的就是没确认，链路据此拒发（退出码 8），
    界面不替人拍板。取值与原因按动作分：改写带取值、留空带原因，其余不带。
    """
    instructions: list[ConfirmationInstruction] = []
    for record in gate.records():
        choice = record.choice
        value = (record.value or "") if choice is ConfirmationChoice.REWRITE else ""
        reason = (
            (record.reason or "") if choice is ConfirmationChoice.BLANK_WITH_REASON else ""
        )
        instructions.append(
            ConfirmationInstruction(
                field_name=record.field_name,
                choice=choice,
                value=value,
                reason=reason,
            )
        )
    return instructions


def run_ui_submit(
    *,
    case_path: Path,
    out_dir: Path,
    operator: str,
    instructions: Sequence[ConfirmationInstruction],
    submit_version: int = 1,
    source: str = SOURCE_FILE,
    client: Optional[MpiSubmitClient] = None,
    idempotency: Optional[IdempotencyService] = None,
    db_path: Optional[Path | str] = None,
) -> SubmitFlowResult:
    """跑已有的端到端提交链路（界面侧入口）。

    出站对接面是院内病案平台接口（``POST {CF_MPI_BASE_URL}/api/v1/medical-record/frontpage``），
    凭据（主机地址 / 令牌 / 应用标识）全部从环境变量读，代码内不写死端点。

    ``client`` / ``idempotency`` / ``db_path`` 可注入（测试用本地平台替身与
    临时台账）；不注入时走**环境变量里的院内正式对接面**与本机幂等台账
    （``CF_HOME/frontpage.sqlite3``）。
    """
    return run_submit_flow(
        case_path=case_path,
        out_dir=out_dir,
        operator=operator,
        source=source,
        instructions=list(instructions),
        submit_version=int(submit_version),
        client=client,
        idempotency=idempotency,
        db_path=db_path,
    )


__all__ = [
    "SubmitReadiness",
    "assess_readiness",
    "guard_report_for",
    "instructions_from_gate",
    "run_ui_submit",
]
