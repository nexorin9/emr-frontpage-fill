"""三选一确认：采纳 / 改写 / 留空并说明，以及提交体裁剪。

产品只有三个确认动作，对应编码员真实的三个手势：

* **采纳** —— 候选值就是对的，原样收下；
* **改写** —— 候选值方向对但表述要改（比如带上了不需要的限定语）；
* **留空并说明** —— 这一栏本院不填、或来源中确无，写明原因后按 ``-`` 提交。

三件事必须同时成立，少一件就只是「填了个表」：

1. **未确认的字段不进提交体** —— 没经过人过目的候选值不得随提交体送出；
2. **失败字段永不进提交体** —— ``failed`` 是取材失败，不是空值，不得用
   「留空并说明」把它抹掉（守卫在 ``state/field_state.py``）；
3. **每次确认留下审计行** —— 含确认人与确认时间，事后能回放「谁在什么时候
   把这一栏定成这个值」。

本模块只做**编排与裁剪**，判定能不能确认交给字段态迁移机：
非法确认（缺确认人、缺留空原因、给失败字段确认、重复确认）一律被守卫拒掉，
并带可读中文原因。守卫拒掉时不写审计行 —— 没发生的动作不该出现在台账上。

界面文案（采纳 / 改写 / 留空并说明 / 取值状态）也放在这里，
让界面层与提交体共用同一套措辞，避免「界面上说来源中确无、提交体里写成
取材失败」这种口径漂移。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Iterable, Optional

from .audit.ledger import AuditLedger, AuditRow
from .errors import ExtractionError, ErrorCode
from .models import FieldCandidate, FieldState, FieldStatus
from .state.field_state import FieldRecord, FieldStateMachine
from .tristate import (
    STATUS_HINTS,
    STATUS_LABELS,
    FieldOutcome,
    build_stats,
    candidate_rank,
    resolve_outcomes,
    status_hint,
    status_label,
)


class ConfirmationChoice(str, Enum):
    """三选一确认动作。"""

    ADOPT = "adopt"                        # 采纳
    REWRITE = "rewrite"                    # 改写
    BLANK_WITH_REASON = "blank_with_reason"  # 留空并说明

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


#: 三个动作的界面文案（动作名）
CHOICE_LABELS: dict[ConfirmationChoice, str] = {
    ConfirmationChoice.ADOPT: "采纳",
    ConfirmationChoice.REWRITE: "改写",
    ConfirmationChoice.BLANK_WITH_REASON: "留空并说明",
}

#: 三个动作各自对应的字段态目标
CHOICE_TARGETS: dict[ConfirmationChoice, FieldState] = {
    ConfirmationChoice.ADOPT: FieldState.CONFIRMED,
    ConfirmationChoice.REWRITE: FieldState.CONFIRMED,
    ConfirmationChoice.BLANK_WITH_REASON: FieldState.BLANK_WITH_REASON,
}

#: 字段三态的界面文案与下一步动作提示的唯一真源在 ``tristate`` 模块 ——
#: 界面、审计、统计与提交体都从那里取，避免两处措辞漂移。
#: （此处按原样再导出一次，是为了让既有 import 路径继续可用。）

#: 留空字段在提交体里的取值（与字段态迁移说明一致：按「-」提交并附说明）
BLANK_SUBMISSION_VALUE = "-"


@dataclass(frozen=True)
class ConfirmationRecord:
    """一次确认的结果记录。"""

    field_name: str
    choice: ConfirmationChoice
    state: FieldState
    value: Optional[str]
    reason: str
    confirmed_by: str
    confirmed_at: str
    candidate_value: Optional[str] = None
    status: Optional[FieldStatus] = None
    evidence_ref: str = ""
    basis: str = ""
    basis_kind: str = "明文"
    changed: bool = False

    @property
    def is_blank(self) -> bool:
        return self.state is FieldState.BLANK_WITH_REASON

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "choice": self.choice.value,
            "choice_label": CHOICE_LABELS[self.choice],
            "state": self.state.value,
            "value": self.value,
            "reason": self.reason,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "candidate_value": self.candidate_value,
            "status": self.status.value if self.status else "",
            "evidence_ref": self.evidence_ref,
            "basis": self.basis,
            "basis_kind": self.basis_kind,
            "changed": self.changed,
        }


class ConfirmationGate:
    """确认闸门：候选 → 人工确认 → 可提交的字段集。

    用法::

        gate = ConfirmationGate()
        gate.load(candidates)
        gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="张护士")
        body = gate.submission_body()   # 只含已确认字段
    """

    def __init__(
        self,
        *,
        audit: Optional[AuditLedger] = None,
        operator: str = "",
        document_ids: Optional[set[str]] = None,
    ) -> None:
        self._candidates: dict[str, list[FieldCandidate]] = {}
        self._machines: dict[str, FieldStateMachine] = {}
        self._records: dict[str, ConfirmationRecord] = {}
        self._audit = audit if audit is not None else AuditLedger()
        self._operator = operator
        self._document_ids = set(document_ids or set())

    # —— 候选装载 ——

    def load(self, candidates: Iterable[FieldCandidate]) -> None:
        for candidate in candidates:
            self.add_candidate(candidate)

    def add_candidate(self, candidate: FieldCandidate) -> None:
        """登记一条候选；同字段多条候选时按优先级选主候选。

        主候选可能在后到的候选里换人（先到的是取材失败、后到的才取到值），
        因此主候选变了就按新主候选重建字段记录 —— 但**已确认的字段不重建**，
        否则会把人的确认结果悄悄抹掉。
        """
        bucket = self._candidates.setdefault(candidate.field_name, [])
        bucket.append(candidate)
        primary = self.primary_candidate(candidate.field_name)
        if primary is None:
            return
        existing = self._machines.get(candidate.field_name)
        if existing is None:
            self._machines[candidate.field_name] = FieldStateMachine(
                FieldRecord.from_candidate(primary)
            )
            return
        if candidate.field_name in self._records:
            return
        record = existing.record
        if record.status != primary.status or record.value != primary.value:
            self._machines[candidate.field_name] = FieldStateMachine(
                FieldRecord.from_candidate(primary)
            )

    def primary_candidate(self, field_name: str) -> Optional[FieldCandidate]:
        """该字段的主候选。

        主候选就是**终态所依据的那条候选**（``tristate.resolve_outcomes`` 的
        收敛结果），因此界面上显示的那条、确认时采用的那条、审计行里记的
        那条、提交体里送出的那条**永远是同一条**。
        """
        outcome = self.field_outcome(field_name)
        return outcome.candidate if outcome else None

    def field_outcomes(self) -> dict[str, FieldOutcome]:
        """每栏的最终三态结论（每栏只有一种终态）。

        这是「编排 / 界面 / 审计 / 提交体四处一致」的中枢：四处都从这里取
        终态，不再各自判断一次 —— 各判一次就会出现某一处把 failed 当 absent
        的口径漂移。
        """
        flat: list[FieldCandidate] = []
        for bucket in self._candidates.values():
            flat.extend(bucket)
        return resolve_outcomes(flat, document_ids=self._document_ids)

    def field_outcome(self, field_name: str) -> Optional[FieldOutcome]:
        return self.field_outcomes().get(field_name)

    @property
    def document_ids(self) -> set[str]:
        """本份病历包里的文书标识集合（主候选排序的第二键）。"""
        return set(self._document_ids)

    def candidates(self, field_name: str) -> list[FieldCandidate]:
        return list(self._candidates.get(field_name, []))

    def field_names(self) -> list[str]:
        return list(self._candidates)

    # —— 确认 ——

    def confirm(
        self,
        field_name: str,
        choice: "ConfirmationChoice | str",
        *,
        value: Optional[str] = None,
        reason: str = "",
        confirmed_by: Optional[str] = None,
        confirmed_at: Optional[str] = None,
    ) -> ConfirmationRecord:
        """确认一个字段。

        动作到字段态的映射由守卫把关（``state/field_state.py``）：

        * 采纳 → ``confirmed``，取值取候选值；
        * 改写 → ``confirmed``，取改写值（不得为空）；
        * 留空并说明 → ``blank_with_reason``，必须写明原因。

        守卫拒掉时抛 ``ExtractionError``（E4001 非法迁移 / E4003 前置条件不满足），
        **不写审计行**。
        """
        resolved = self._resolve_choice(choice)
        machine = self._machine_for(field_name)
        candidate = self.primary_candidate(field_name)

        if resolved is ConfirmationChoice.ADOPT:
            target_value = candidate.value if candidate else None
        elif resolved is ConfirmationChoice.REWRITE:
            target_value = value
        else:
            target_value = None

        operator = confirmed_by if confirmed_by is not None else self._operator
        moment = confirmed_at if confirmed_at else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        record = machine.transition(
            CHOICE_TARGETS[resolved],
            value=target_value,
            reason=reason,
            confirmed_by=operator,
            confirmed_at=moment,
            actor=operator,
        )

        changed = bool(
            candidate is not None
            and resolved is ConfirmationChoice.REWRITE
            and (candidate.value or "") != (target_value or "")
        )
        confirmation = ConfirmationRecord(
            field_name=field_name,
            choice=resolved,
            state=record.state,
            value=record.value,
            reason=record.reason,
            confirmed_by=record.confirmed_by,
            confirmed_at=record.confirmed_at,
            candidate_value=candidate.value if candidate else None,
            status=candidate.status if candidate else None,
            evidence_ref=record.evidence_ref,
            basis=candidate.basis if candidate else "",
            basis_kind=candidate.basis_kind if candidate else "明文",
            changed=changed,
        )
        self._records[field_name] = confirmation
        self._audit.append(self._audit_row(confirmation, candidate))
        return confirmation

    def _audit_row(
        self,
        confirmation: ConfirmationRecord,
        candidate: Optional[FieldCandidate],
    ) -> AuditRow:
        """把确认结果落成一行审计行。

        留空并说明的字段，最终值记 ``-`` —— 与提交体送出的值逐字相同。
        审计行要能复现「送出去的那份表」，记成空串就对不上了。
        """
        evidence = candidate.evidence if candidate else None
        final_value = (
            BLANK_SUBMISSION_VALUE
            if confirmation.state is FieldState.BLANK_WITH_REASON
            else (confirmation.value or "")
        )
        return AuditRow(
            field_name=confirmation.field_name,
            field_value=final_value,
            candidate_value=confirmation.candidate_value or "",
            action=CHOICE_LABELS[confirmation.choice],
            status=confirmation.status.value if confirmation.status else "",
            failure_kind=(
                candidate.failure_cause.value
                if candidate and candidate.failure_cause
                else ""
            ),
            source_doc=evidence.doc_type if evidence else "",
            source_locator=evidence.locator() if evidence else "",
            quote=evidence.quote if evidence else "",
            basis=confirmation.basis,
            model_call_id=candidate.source_tool if candidate else "",
            confirmed_by=confirmation.confirmed_by,
            confirmed_at=confirmation.confirmed_at,
            change_reason=confirmation.reason,
        )

    def _resolve_choice(self, choice: "ConfirmationChoice | str") -> ConfirmationChoice:
        try:
            return choice if isinstance(choice, ConfirmationChoice) else ConfirmationChoice(str(choice))
        except ValueError:
            raise ExtractionError(
                ErrorCode.TOOL_ARGS_INVALID,
                f"未知的确认动作「{choice}」：可选值为 采纳 / 改写 / 留空并说明。",
                choice=str(choice),
                known=[c.value for c in ConfirmationChoice],
            ) from None

    def _machine_for(self, field_name: str) -> FieldStateMachine:
        machine = self._machines.get(field_name)
        if machine is None:
            raise ExtractionError(
                ErrorCode.TOOL_ARGS_INVALID,
                f"字段「{field_name}」不在候选表内，无从确认：确认必须建立在一条带出处的候选上。",
                field=field_name,
                known=list(self._candidates),
            )
        return machine

    # —— 查询 ——

    @property
    def audit(self) -> AuditLedger:
        return self._audit

    def record(self, field_name: str) -> Optional[ConfirmationRecord]:
        return self._records.get(field_name)

    def records(self) -> list[ConfirmationRecord]:
        return list(self._records.values())

    def confirmed_fields(self) -> list[str]:
        """已确认（含留空并说明）的字段名。"""
        return list(self._records)

    def pending_fields(self) -> list[str]:
        """尚未确认的字段名 —— 这些字段不进提交体。"""
        return [name for name in self._candidates if name not in self._records]

    def failed_fields(self) -> list[str]:
        """取材失败的字段名（阻塞项，永不进提交体）。

        按**终态**判定，不按「有没有一条失败候选」判定：一栏若已从别的来源
        取到值，它就不是失败栏 —— 那一路来源的失败记在
        ``FieldOutcome.degraded_sources`` 里，不占失败栏的名额。
        """
        return [name for name, outcome in self.field_outcomes().items() if outcome.failed]

    def absent_fields(self) -> list[str]:
        """来源中确无的字段名（可按「-」提交并附说明，不是缺口）。"""
        return [name for name, outcome in self.field_outcomes().items() if outcome.absent]

    def filled_fields(self) -> list[str]:
        """取到值的字段名。"""
        return [name for name, outcome in self.field_outcomes().items() if outcome.filled]

    def stats(self) -> dict[str, Any]:
        """统计口径：**覆盖率按 filled 计，失败率按 failed 计，不混算**。

        口径真源在 ``tristate.build_stats``：界面状态栏、CLI 摘要与本方法
        取同一份口径，不会出现「界面说 90%、台账说 80%」这种事。
        """
        return build_stats(self.field_outcomes(), confirmed_fields=self._records.keys())

    # —— 提交体 ——

    def submission_body(self) -> list[dict[str, Any]]:
        """裁剪出提交体：**只含已确认字段**。

        三条裁剪口径：

        1. 未确认字段不进提交体；
        2. 取材失败字段不进提交体（失败不是空值，不得按 ``-`` 蒙混过去）；
        3. 「留空并说明」的字段按 ``-`` 提交并附说明（来源中确无的合法终态）。
        """
        outcomes = self.field_outcomes()
        body: list[dict[str, Any]] = []
        for name, confirmation in self._records.items():
            outcome = outcomes.get(name)
            if outcome is not None and outcome.failed:
                # 兜底：即使这一栏后来又出了失败候选，也不许随提交体送出。
                continue
            if confirmation.state is FieldState.BLANK_WITH_REASON:
                value = BLANK_SUBMISSION_VALUE
            else:
                value = confirmation.value or BLANK_SUBMISSION_VALUE
            body.append(
                {
                    "字段名": name,
                    "值": value,
                    "说明": confirmation.reason,
                    "确认人": confirmation.confirmed_by,
                    "确认时间": confirmation.confirmed_at,
                    "取值状态": confirmation.status.value if confirmation.status else "",
                    "出处定位": confirmation.evidence_ref,
                    "依据": confirmation.basis,
                }
            )
        return body


__all__ = [
    "BLANK_SUBMISSION_VALUE",
    "CHOICE_LABELS",
    "CHOICE_TARGETS",
    "STATUS_HINTS",
    "STATUS_LABELS",
    "ConfirmationChoice",
    "ConfirmationGate",
    "ConfirmationRecord",
    "FieldOutcome",
    "build_stats",
    "candidate_rank",
    "resolve_outcomes",
    "status_hint",
    "status_label",
]
