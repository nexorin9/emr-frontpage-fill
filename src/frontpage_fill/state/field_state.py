"""字段态迁移机：unresolved → candidate → confirmed｜blank_with_reason → submitted → accepted。

为什么字段态要单独一套：整单走到 ``submitted`` 不等于每一栏都定了。病案首页
40 余栏里，有的取到了值、有的来源中确无、有的取材失败、有的被编码员改写过 ——
每栏各有一条生命线，必须能逐栏查到「这一栏现在在哪一态、为什么、谁确认的」。

迁移表（依据 spec.md「业务状态生命周期」）::

    unresolved ──▶ candidate ──▶ confirmed ─────────▶ submitted ──▶ accepted
                       │             └▶ blank_with_reason ──┘
                       └▶ failed ──▶ unresolved（重试取材）──▶ candidate

三条硬纪律：

1. **failed 不是空值**：失败支只能回到 ``unresolved`` / ``candidate``（重试取材），
   不得直接进 ``confirmed`` 或 ``submitted``，也不得走「留空并说明」——
   把取材失败记成「来源中确无」，等于把一次可见的故障从台账里抹掉。
2. **确认必须有责任人**：进 ``confirmed`` / ``blank_with_reason`` 必须带确认人与
   确认时间。否则「已确认」只是一句话，不是可追溯的事实。
3. **留空必须写明原因**：``blank_with_reason`` 缺原因即被拒。来源中确无的字段
   也要先落一条 ``absent`` 候选再走留空，避免把「没查」当成「没有」。

非法迁移一律抛 ``StateTransitionError``（E4001），消息里带当前态、目标态、
当前态允许的目标态清单与该条迁移被拒的具体原因；迁移合法但前置条件不满足时
抛 ``StatePreconditionError``（E4003），并说清缺哪一条。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Optional

from ..errors import ErrorCode, StatePreconditionError, StateTransitionError
from ..models import FieldCandidate, FieldState, FieldStatus
from .base import StateTransitionRecord, TransitionTable

# —— 合法迁移表 ——

LEGAL_TRANSITIONS: dict[FieldState, tuple[FieldState, ...]] = {
    FieldState.UNRESOLVED: (FieldState.CANDIDATE, FieldState.FAILED),
    FieldState.CANDIDATE: (FieldState.CONFIRMED, FieldState.BLANK_WITH_REASON, FieldState.FAILED),
    FieldState.CONFIRMED: (FieldState.SUBMITTED,),
    FieldState.BLANK_WITH_REASON: (FieldState.SUBMITTED,),
    FieldState.SUBMITTED: (FieldState.ACCEPTED,),
    FieldState.ACCEPTED: (),
    FieldState.FAILED: (FieldState.UNRESOLVED, FieldState.CANDIDATE),
}

# —— 合法边的业务语义（写进迁移留痕）——

LEGAL_NOTES: dict[tuple[FieldState, FieldState], str] = {
    (FieldState.UNRESOLVED, FieldState.CANDIDATE): "已产出候选值（来源中确无的也落一条 absent 候选）",
    (FieldState.UNRESOLVED, FieldState.FAILED): "取材失败，落失败支并留原因",
    (FieldState.CANDIDATE, FieldState.CONFIRMED): "人工采纳或改写候选值",
    (FieldState.CANDIDATE, FieldState.BLANK_WITH_REASON): "人工选择留空并写明原因",
    (FieldState.CANDIDATE, FieldState.FAILED): "候选作废，需重新取材",
    (FieldState.CONFIRMED, FieldState.SUBMITTED): "随提交体送出",
    (FieldState.BLANK_WITH_REASON, FieldState.SUBMITTED): "按「-」提交并附说明",
    (FieldState.SUBMITTED, FieldState.ACCEPTED): "平台回执确认接收",
    (FieldState.FAILED, FieldState.UNRESOLVED): "重试取材，回到未解析态",
    (FieldState.FAILED, FieldState.CANDIDATE): "重试取材直接命中候选",
}

# —— 重要非法边的专属拒绝理由 ——

REJECTION_HINTS: dict[tuple[FieldState, FieldState], str] = {
    (FieldState.UNRESOLVED, FieldState.CONFIRMED): "未经候选生成不得确认：候选态是取值与出处的载体，确认必须建立在一条带出处的候选上。",
    (FieldState.UNRESOLVED, FieldState.BLANK_WITH_REASON): "留空并说明必须建立在候选上：来源中确无的字段也应先落一条 absent 候选，再走留空并说明，避免把「没查」当成「没有」。",
    (FieldState.UNRESOLVED, FieldState.SUBMITTED): "未经确认的字段不得提交。",
    (FieldState.UNRESOLVED, FieldState.ACCEPTED): "未经确认与提交的字段不可能被平台接收。",
    (FieldState.CANDIDATE, FieldState.SUBMITTED): "候选态不得直接提交：须先经人工确认（confirmed）或留空并说明（blank_with_reason）。",
    (FieldState.CANDIDATE, FieldState.ACCEPTED): "候选态不得直接被平台接收：须先确认再提交。",
    (FieldState.CANDIDATE, FieldState.UNRESOLVED): "候选态不可回退到未解析态；改写候选值是值变更而非状态变更，须在审计行留痕。",
    (FieldState.CONFIRMED, FieldState.ACCEPTED): "已确认字段须先随提交体送出并拿到回执，才谈得上被平台接收。",
    (FieldState.CONFIRMED, FieldState.BLANK_WITH_REASON): "已确认字段不得改走留空并说明：确需留空须先退回候选态重新走确认。",
    (FieldState.CONFIRMED, FieldState.CANDIDATE): "已确认字段不得退回候选态：确需改值按值变更处理，在审计行留痕。",
    (FieldState.BLANK_WITH_REASON, FieldState.CONFIRMED): "留空并说明是确认的一种终选，不得在两者之间来回改；确需补值须退回候选态。",
    (FieldState.BLANK_WITH_REASON, FieldState.CANDIDATE): "留空并说明后不得退回候选态；确需补值须重新取材。",
    (FieldState.SUBMITTED, FieldState.CONFIRMED): "已提交的字段不得退回已确认态：修正须走新一轮提交版本。",
    (FieldState.SUBMITTED, FieldState.CANDIDATE): "已提交的字段不得退回候选态：修正须走新一轮提交版本。",
    (FieldState.SUBMITTED, FieldState.UNRESOLVED): "已提交的字段不得退回未解析态：修正须走新一轮提交版本。",
    (FieldState.SUBMITTED, FieldState.FAILED): "已提交字段不得改判失败：提交后的成败以整单回执为准。",
    (FieldState.ACCEPTED, FieldState.CONFIRMED): "已被平台接收的字段是终态，不得回退。",
    (FieldState.ACCEPTED, FieldState.SUBMITTED): "已被平台接收的字段是终态，不得回退。",
    (FieldState.ACCEPTED, FieldState.CANDIDATE): "已被平台接收的字段是终态，不得回退。",
    (FieldState.ACCEPTED, FieldState.UNRESOLVED): "已被平台接收的字段是终态，不得回退。",
    (FieldState.ACCEPTED, FieldState.FAILED): "已被平台接收的字段是终态，不得回退。",
    (FieldState.FAILED, FieldState.CONFIRMED): "失败支不得直接确认：取材失败必须重试取材（failed → unresolved → candidate）；failed 与「来源中确无」不可互换，不得当作空值确认。",
    (FieldState.FAILED, FieldState.SUBMITTED): "失败字段不得进提交体：failed 不是空值，不得随提交体送出。",
    (FieldState.FAILED, FieldState.BLANK_WITH_REASON): "失败字段不得走留空并说明：把取材失败记成「留空并说明」等于把一次可见的故障从台账里抹掉。",
    (FieldState.FAILED, FieldState.ACCEPTED): "失败字段不可能被平台接收：失败支只能回到重试取材。",
}

FIELD_TRANSITIONS = TransitionTable(
    scope="field",
    label="字段态",
    legal={key.value: tuple(v.value for v in values) for key, values in LEGAL_TRANSITIONS.items()},
    notes={(key.value, value.value): note for (key, value), note in LEGAL_NOTES.items()},
    hints={(key.value, value.value): hint for (key, value), hint in REJECTION_HINTS.items()},
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass(frozen=True)
class FieldRecord:
    """一个首页字段的当前状态记录。

    ``status`` 是字段级三态（filled / absent / failed），与 ``state`` 互补：
    ``state`` 讲「这一栏走到哪一步了」，``status`` 讲「这一栏的取值来没来」。
    两者混为一谈正是「把失败当空值」的起点，因此这里分成两个字段并各自设守卫。
    """

    field_name: str
    state: FieldState = FieldState.UNRESOLVED
    value: Optional[str] = None
    status: Optional[FieldStatus] = None
    reason: str = ""
    confirmed_by: str = ""
    confirmed_at: str = ""
    evidence_ref: str = ""

    @classmethod
    def from_candidate(cls, candidate: FieldCandidate) -> "FieldRecord":
        """由候选建记录：filled / absent 落候选态，failed 直接落失败支。"""
        if candidate.status is FieldStatus.FAILED:
            state = FieldState.FAILED
            reason = candidate.note or "取材失败"
        else:
            state = FieldState.CANDIDATE
            reason = ""
        evidence = candidate.evidence
        return cls(
            field_name=candidate.field_name,
            state=state,
            value=candidate.value,
            status=candidate.status,
            reason=reason,
            evidence_ref=evidence.locator() if evidence else "",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "state": self.state.value,
            "value": self.value,
            "status": self.status.value if self.status else "",
            "reason": self.reason,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "evidence_ref": self.evidence_ref,
        }


class FieldStateMachine:
    """单个字段的状态机。

    用法：``machine.transition(FieldState.CONFIRMED, confirmed_by="张护士",
    confirmed_at="2026-12-07 09:12")``。非法迁移抛 ``StateTransitionError``，
    前置条件不满足抛 ``StatePreconditionError``，两者都带可读中文原因。
    """

    def __init__(self, record: Optional[FieldRecord] = None, *, field_name: str = "") -> None:
        self.record = record or FieldRecord(field_name=field_name)
        self.history: list[StateTransitionRecord] = []

    # —— 查询 ——

    @property
    def state(self) -> FieldState:
        return self.record.state

    @property
    def field_name(self) -> str:
        return self.record.field_name

    def allowed_targets(self) -> tuple[FieldState, ...]:
        """当前态允许的目标态。"""
        return tuple(FieldState(value) for value in FIELD_TRANSITIONS.allowed(self.record.state.value))

    def can_transition(self, target: "FieldState | str") -> bool:
        """能否迁到目标态（未知状态名返回 False，不抛错）。"""
        try:
            resolved = self._resolve(target)
        except StateTransitionError:
            return False
        return FIELD_TRANSITIONS.is_legal(self.record.state.value, resolved.value)

    # —— 迁移 ——

    def transition(
        self,
        target: "FieldState | str",
        *,
        value: Optional[str] = None,
        reason: Optional[str] = None,
        confirmed_by: Optional[str] = None,
        confirmed_at: Optional[str] = None,
        status: Optional[FieldStatus] = None,
        actor: str = "",
        at: str = "",
    ) -> FieldRecord:
        """迁到目标态并返回新记录。

        ``value`` / ``reason`` / ``confirmed_by`` / ``confirmed_at`` / ``status``
        传 ``None`` 表示沿用原值。``status`` 用于离开失败支时登记重试后的新三态。
        """
        resolved = self._resolve(target)
        current = self.record.state
        if not FIELD_TRANSITIONS.is_legal(current.value, resolved.value):
            FIELD_TRANSITIONS.reject(current.value, resolved.value, entity=self.record.field_name)

        new_record = self._apply_guards(
            resolved,
            value=value,
            reason=reason,
            confirmed_by=confirmed_by,
            confirmed_at=confirmed_at,
            status=status,
        )
        self.record = new_record
        self.history.append(
            StateTransitionRecord(
                scope="field",
                entity=self.record.field_name,
                from_state=current.value,
                to_state=resolved.value,
                reason=FIELD_TRANSITIONS.note(current.value, resolved.value),
                actor=actor or new_record.confirmed_by,
                at=at or _now(),
            )
        )
        return new_record

    # —— 内部 ——

    def _resolve(self, target: "FieldState | str") -> FieldState:
        """把入参解析成 ``FieldState``；未知状态名显式报错。"""
        if isinstance(target, FieldState):
            return target
        try:
            return FieldState(str(target))
        except ValueError:
            raise StateTransitionError(
                f"未知字段态「{target}」：可选值为 {'、'.join(s.value for s in FieldState)}。",
                current=self.record.state.value,
                target=str(target),
                allowed=[],
                scope="field",
                entity=self.record.field_name,
                code=ErrorCode.STATE_UNKNOWN,
            ) from None

    def _apply_guards(
        self,
        target: FieldState,
        *,
        value: Optional[str],
        reason: Optional[str],
        confirmed_by: Optional[str],
        confirmed_at: Optional[str],
        status: Optional[FieldStatus],
    ) -> FieldRecord:
        """前置条件守卫：迁移合法但条件不满足时，抛 E4003 并说清缺哪一条。"""
        new_value = self.record.value if value is None else value
        new_reason = self.record.reason if reason is None else reason
        new_by = self.record.confirmed_by if confirmed_by is None else confirmed_by
        new_at = self.record.confirmed_at if confirmed_at is None else confirmed_at
        new_status = self.record.status if status is None else status
        name = self.record.field_name

        def fail(message: str, requirement: str) -> None:
            raise StatePreconditionError(
                message,
                current=self.record.state.value,
                target=target.value,
                allowed=list(FIELD_TRANSITIONS.allowed(self.record.state.value)),
                scope="field",
                entity=name,
                requirement=requirement,
            )

        if target is FieldState.FAILED:
            if not new_reason.strip():
                fail(
                    f"字段「{name}」转入失败支必须写明失败原因：失败不静默，原因要留在台账上。",
                    "失败原因",
                )
            # 失败态与三态 failed 必须同时成立，否则「状态是失败、三态是空值」这种
            # 混账就又出现了。
            new_status = FieldStatus.FAILED

        elif target is FieldState.CANDIDATE:
            if new_status is FieldStatus.FAILED:
                fail(
                    f"字段「{name}」三态仍是 failed（取材失败），不得直接回到候选态："
                    "须先重试取材（failed → unresolved → candidate），并登记重试后的新三态。",
                    "重试后的新三态",
                )

        elif target is FieldState.CONFIRMED:
            if new_status is FieldStatus.FAILED:
                fail(
                    f"字段「{name}」三态为 failed（取材失败），不得进入 confirmed："
                    "failed 不是空值，不得当作「来源中确无」确认。",
                    "三态不为 failed",
                )
            if not (new_value or "").strip():
                if new_status is FieldStatus.ABSENT:
                    fail(
                        f"字段「{name}」在来源中确无（absent），不得走确认："
                        "请走「留空并说明」并写明原因。",
                        "非空取值或改走留空并说明",
                    )
                fail(
                    f"字段「{name}」确认为空：确认的字段必须有取值，或走「留空并说明」并写明原因。",
                    "非空取值或改走留空并说明",
                )
            if not new_by.strip() or not new_at.strip():
                fail(
                    f"字段「{name}」确认必须带确认人与确认时间："
                    "没有责任人的「已确认」不是可追溯的事实。",
                    "确认人 + 确认时间",
                )

        elif target is FieldState.BLANK_WITH_REASON:
            if new_status is FieldStatus.FAILED:
                fail(
                    f"字段「{name}」三态为 failed（取材失败），不得走留空并说明："
                    "把取材失败记成「留空并说明」等于把一次可见的故障从台账里抹掉。",
                    "三态不为 failed",
                )
            if not new_reason.strip():
                fail(
                    f"字段「{name}」留空并说明必须写明原因：没有原因的留空说不清是「查过没有」还是「压根没查」。",
                    "留空原因",
                )
            if not new_by.strip() or not new_at.strip():
                fail(
                    f"字段「{name}」留空同样需要确认人与确认时间：留空也要有人负责。",
                    "确认人 + 确认时间",
                )
            new_value = None

        elif target is FieldState.SUBMITTED:
            if new_status is FieldStatus.FAILED:
                fail(
                    f"字段「{name}」三态为 failed（取材失败），不得进入 submitted："
                    "失败字段不进提交体。",
                    "三态不为 failed",
                )
            if not new_by.strip() or not new_at.strip():
                fail(
                    f"字段「{name}」提交前必须有确认人与确认时间。",
                    "确认人 + 确认时间",
                )

        return replace(
            self.record,
            state=target,
            value=new_value,
            status=new_status,
            reason=new_reason,
            confirmed_by=new_by,
            confirmed_at=new_at,
        )

    # —— 留痕 ——

    def history_dicts(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self.history]
