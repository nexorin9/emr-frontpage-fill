"""整单态迁移机：received → extracting → candidates_ready → confirming → submitting → submitted → accepted｜rejected｜pending_ack → replaying。

整单态回答的是「这一份住院病历包现在走到哪一步了、卡在谁手上」。字段态回答
的是「这一栏填成什么样了」。两套状态机各管一段，谁也不替谁说话 —— 整单走到
``submitted`` 不代表每栏都定了，每栏都确认了也不代表整单已送出。

迁移表（依据 spec.md「业务状态生命周期」）::

    received ──▶ extracting ──▶ candidates_ready ──▶ confirming ──▶ submitting
                                                                      │
                                                                      ▼
                            replaying ◀── pending_ack ◀── submitted ──▶ accepted
                                             ▲              │
                                             │              └──▶ rejected
                                             └── replaying ──┘

几条边界纪律：

1. **submitted 之前不许跳**：``confirming → submitted`` 与 ``submitting →
   accepted`` 都非法 —— 没走过提交动作的东西不可能已经收到平台回执。
2. **超时是一等状态**：提交超时落 ``pending_ack``（不是 rejected），
   重投走 ``pending_ack → replaying → submitting``；同一幂等键重投不产生第二份
   首页（幂等键本身在 ``state/idempotency.py`` 落，本任务只管状态）。
3. **被拒绝不是终态**：``rejected → confirming`` 是唯一的恢复边 —— 平台拒收后
   编码员改字段、重新确认、重新提交。进 ``confirming`` 时确认计数清零，
   免得带着上一轮的确认数直接放行。
4. **确认闸门在状态机里**：只要还有字段没确认，整单就不许进 ``submitting``，
   更不许进 ``submitted``。这条闸门写在状态机里，而不是散在各调用方。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Optional

from ..errors import ErrorCode, StatePreconditionError, StateTransitionError
from ..models import OrderState
from .base import StateTransitionRecord, TransitionTable

# —— 合法迁移表 ——

LEGAL_TRANSITIONS: dict[OrderState, tuple[OrderState, ...]] = {
    OrderState.RECEIVED: (OrderState.EXTRACTING,),
    OrderState.EXTRACTING: (OrderState.CANDIDATES_READY,),
    OrderState.CANDIDATES_READY: (OrderState.CONFIRMING,),
    OrderState.CONFIRMING: (OrderState.SUBMITTING,),
    OrderState.SUBMITTING: (OrderState.SUBMITTED,),
    OrderState.SUBMITTED: (OrderState.ACCEPTED, OrderState.REJECTED, OrderState.PENDING_ACK),
    OrderState.ACCEPTED: (),
    OrderState.REJECTED: (OrderState.CONFIRMING,),
    OrderState.PENDING_ACK: (OrderState.REPLAYING,),
    OrderState.REPLAYING: (OrderState.SUBMITTING, OrderState.PENDING_ACK),
}

# —— 合法边的业务语义 ——

LEGAL_NOTES: dict[tuple[OrderState, OrderState], str] = {
    (OrderState.RECEIVED, OrderState.EXTRACTING): "开始三路取材编排",
    (OrderState.EXTRACTING, OrderState.CANDIDATES_READY): "必填字段齐备且无失败阻塞项，候选可交人工确认",
    (OrderState.CANDIDATES_READY, OrderState.CONFIRMING): "编码员逐字段三选一确认",
    (OrderState.CONFIRMING, OrderState.SUBMITTING): "确认完毕，开始向病案平台提交",
    (OrderState.SUBMITTING, OrderState.SUBMITTED): "已发出提交请求并收到回执",
    (OrderState.SUBMITTED, OrderState.ACCEPTED): "平台回执 accepted",
    (OrderState.SUBMITTED, OrderState.REJECTED): "平台回执 rejected（带 error_code）",
    (OrderState.SUBMITTED, OrderState.PENDING_ACK): "提交超时，落待重投，不判失败",
    (OrderState.REJECTED, OrderState.CONFIRMING): "平台拒收后改字段，重新确认",
    (OrderState.PENDING_ACK, OrderState.REPLAYING): "同一幂等键重投",
    (OrderState.REPLAYING, OrderState.SUBMITTING): "重投发出",
    (OrderState.REPLAYING, OrderState.PENDING_ACK): "重投仍超时，继续待重投",
}

# —— 重要非法边的专属拒绝理由 ——

REJECTION_HINTS: dict[tuple[OrderState, OrderState], str] = {
    (OrderState.RECEIVED, OrderState.CANDIDATES_READY): "必须先经 extracting 取材并收敛，才能进 candidates_ready。",
    (OrderState.RECEIVED, OrderState.CONFIRMING): "未经取材就进确认环节，等于没查就填。",
    (OrderState.RECEIVED, OrderState.SUBMITTING): "未经取材与确认不得提交。",
    (OrderState.RECEIVED, OrderState.SUBMITTED): "未经取材与确认不得提交。",
    (OrderState.RECEIVED, OrderState.ACCEPTED): "未经取材、确认与提交的单据不可能被平台接收。",
    (OrderState.RECEIVED, OrderState.REJECTED): "未经提交的单据不会被平台拒收。",
    (OrderState.RECEIVED, OrderState.PENDING_ACK): "尚未发出提交请求，不存在超时待重投。",
    (OrderState.RECEIVED, OrderState.REPLAYING): "replaying 只能由 pending_ack 进入（提交超时待重投）。",
    (OrderState.EXTRACTING, OrderState.CONFIRMING): "未经候选就进确认环节，等于没取材就填报。",
    (OrderState.EXTRACTING, OrderState.SUBMITTING): "未经候选与确认不得提交。",
    (OrderState.EXTRACTING, OrderState.SUBMITTED): "未经候选与确认不得提交。",
    (OrderState.EXTRACTING, OrderState.ACCEPTED): "未经候选、确认与提交的单据不可能被平台接收。",
    (OrderState.EXTRACTING, OrderState.REJECTED): "未经提交的单据不会被平台拒收。",
    (OrderState.EXTRACTING, OrderState.PENDING_ACK): "尚未发出提交请求，不存在超时待重投。",
    (OrderState.EXTRACTING, OrderState.REPLAYING): "replaying 只能由 pending_ack 进入（提交超时待重投）。",
    (OrderState.CANDIDATES_READY, OrderState.SUBMITTING): "确认环节未走完不得提交：先 confirming 再 submitting。",
    (OrderState.CANDIDATES_READY, OrderState.SUBMITTED): "确认环节未走完不得提交：先 confirming → submitting → submitted。",
    (OrderState.CANDIDATES_READY, OrderState.ACCEPTED): "未经确认与提交的单据不可能被平台接收。",
    (OrderState.CANDIDATES_READY, OrderState.REJECTED): "未经提交的单据不会被平台拒收。",
    (OrderState.CANDIDATES_READY, OrderState.PENDING_ACK): "尚未发出提交请求，不存在超时待重投。",
    (OrderState.CANDIDATES_READY, OrderState.REPLAYING): "replaying 只能由 pending_ack 进入（提交超时待重投）。",
    (OrderState.CONFIRMING, OrderState.SUBMITTED): "确认环节未走完不得提交：先 submitting 再 submitted。",
    (OrderState.CONFIRMING, OrderState.ACCEPTED): "未经提交的单据不可能被平台接收。",
    (OrderState.CONFIRMING, OrderState.REJECTED): "未经提交的单据不会被平台拒收。",
    (OrderState.CONFIRMING, OrderState.PENDING_ACK): "尚未发出提交请求，不存在超时待重投。",
    (OrderState.CONFIRMING, OrderState.REPLAYING): "replaying 只能由 pending_ack 进入（提交超时待重投）。",
    (OrderState.SUBMITTING, OrderState.ACCEPTED): "平台回执未到不得判为 accepted：先 submitted 再 accepted。",
    (OrderState.SUBMITTING, OrderState.REJECTED): "平台回执未到不得判为 rejected。",
    (OrderState.SUBMITTING, OrderState.PENDING_ACK): "pending_ack 由 submitted 超时进入；提交请求尚未发出。",
    (OrderState.SUBMITTING, OrderState.REPLAYING): "replaying 只能由 pending_ack 进入（提交超时待重投）。",
    (OrderState.SUBMITTED, OrderState.RECEIVED): "已提交的单据不得退回 received：修正须走新一轮提交版本。",
    (OrderState.SUBMITTED, OrderState.EXTRACTING): "已提交的单据不得退回 extracting：修正须走新一轮提交版本。",
    (OrderState.SUBMITTED, OrderState.CANDIDATES_READY): "已提交的单据不得退回 candidates_ready：修正须走新一轮提交版本。",
    (OrderState.SUBMITTED, OrderState.CONFIRMING): "已提交的单据不得退回 confirming：修正须走新一轮提交版本。",
    (OrderState.SUBMITTED, OrderState.SUBMITTING): "已提交的单据不得直接重发：重投须先 pending_ack → replaying → submitting。",
    (OrderState.ACCEPTED, OrderState.CONFIRMING): "已被平台接收的单据是终态，不得回退或重提。",
    (OrderState.ACCEPTED, OrderState.REJECTED): "已被平台接收的单据是终态，不得回退或重提。",
    (OrderState.ACCEPTED, OrderState.PENDING_ACK): "已被平台接收的单据是终态，不得回退或重提。",
    (OrderState.ACCEPTED, OrderState.REPLAYING): "已被平台接收的单据是终态，不得重投。",
    (OrderState.ACCEPTED, OrderState.SUBMITTING): "已被平台接收的单据是终态，不得重提。",
    (OrderState.ACCEPTED, OrderState.SUBMITTED): "已被平台接收的单据是终态，不得回退。",
    (OrderState.REJECTED, OrderState.RECEIVED): "被拒绝的单据不得退回 received：改完后重新走 confirming → submitting。",
    (OrderState.REJECTED, OrderState.EXTRACTING): "被拒绝的单据不得退回 extracting：改完后重新走 confirming → submitting。",
    (OrderState.REJECTED, OrderState.CANDIDATES_READY): "被拒绝的单据不得退回 candidates_ready：改完后重新走 confirming → submitting。",
    (OrderState.REJECTED, OrderState.SUBMITTING): "被拒绝的单据不得直接重发：改完后须重新走 confirming → submitting。",
    (OrderState.REJECTED, OrderState.SUBMITTED): "被拒绝的单据不得直接判为已提交：改完后须重新走 confirming → submitting。",
    (OrderState.REJECTED, OrderState.ACCEPTED): "被平台拒收的单据不得判为 accepted。",
    (OrderState.REJECTED, OrderState.PENDING_ACK): "被拒收不是超时：不得记为待重投。",
    (OrderState.REJECTED, OrderState.REPLAYING): "replaying 只服务于超时待重投；被拒收的单据改完后重新走确认与提交。",
    (OrderState.PENDING_ACK, OrderState.RECEIVED): "待重投的单据不得退回 received。",
    (OrderState.PENDING_ACK, OrderState.EXTRACTING): "待重投的单据不得退回 extracting。",
    (OrderState.PENDING_ACK, OrderState.CANDIDATES_READY): "待重投的单据不得退回 candidates_ready。",
    (OrderState.PENDING_ACK, OrderState.CONFIRMING): "待重投的单据不得退回 confirming：重投走 replaying。",
    (OrderState.PENDING_ACK, OrderState.SUBMITTING): "重投须先进入 replaying。",
    (OrderState.PENDING_ACK, OrderState.SUBMITTED): "超时单须先重投（replaying）拿到回执才能判为 submitted。",
    (OrderState.PENDING_ACK, OrderState.ACCEPTED): "超时单须先重投（replaying）拿到回执才能判为 accepted。",
    (OrderState.PENDING_ACK, OrderState.REJECTED): "超时单须先重投（replaying）拿到回执才能判为 rejected。",
    (OrderState.REPLAYING, OrderState.RECEIVED): "重投中不得退回 received。",
    (OrderState.REPLAYING, OrderState.EXTRACTING): "重投中不得退回 extracting。",
    (OrderState.REPLAYING, OrderState.CANDIDATES_READY): "重投中不得退回 candidates_ready。",
    (OrderState.REPLAYING, OrderState.CONFIRMING): "重投中不得退回 confirming。",
    (OrderState.REPLAYING, OrderState.SUBMITTED): "重投后须先收到回执才判为 submitted。",
    (OrderState.REPLAYING, OrderState.ACCEPTED): "重投后须先收到回执才判为 accepted。",
    (OrderState.REPLAYING, OrderState.REJECTED): "重投后须先收到回执才判为 rejected。",
}

#: 整单的**阶段链**：托盘进度、状态栏进度、后台取材进度共用这一份。
#:
#: 它是整单态里「走完就是一份首页」的那一段（received → submitted），
#: 后面的 accepted / rejected / pending_ack / replaying 是**回执分支**，
#: 不在阶段链上 —— 托盘把它们单独当「提醒」处理（pending_ack 亮起），
#: 不混进进度条，否则编码员会以为「进度到头了就是办完了」。
STAGE_CHAIN: tuple[str, ...] = (
    OrderState.RECEIVED.value,
    OrderState.EXTRACTING.value,
    OrderState.CANDIDATES_READY.value,
    OrderState.CONFIRMING.value,
    OrderState.SUBMITTING.value,
    OrderState.SUBMITTED.value,
)

ORDER_TRANSITIONS = TransitionTable(
    scope="order",
    label="整单态",
    legal={key.value: tuple(v.value for v in values) for key, values in LEGAL_TRANSITIONS.items()},
    notes={(key.value, value.value): note for (key, value), note in LEGAL_NOTES.items()},
    hints={(key.value, value.value): hint for (key, value), hint in REJECTION_HINTS.items()},
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass(frozen=True)
class OrderRecord:
    """一份住院病历包的整单状态记录。

    ``confirmed_fields`` / ``pending_fields`` 是确认闸门的计数口径：
    ``pending_fields > 0`` 时整单不得进 ``submitting`` / ``submitted``。
    ``submit_version`` 是幂等键的另一半（另一半是 ``inpatient_no``），
    在 ``state/idempotency.py`` 落查重，本任务只保证它随记录一起流转。
    """

    inpatient_no: str
    submit_version: int = 1
    state: OrderState = OrderState.RECEIVED
    receipt_no: str = ""
    error_code: str = ""
    confirmed_fields: int = 0
    pending_fields: int = 0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "submit_version": self.submit_version,
            "state": self.state.value,
            "receipt_no": self.receipt_no,
            "error_code": self.error_code,
            "confirmed_fields": self.confirmed_fields,
            "pending_fields": self.pending_fields,
            "note": self.note,
        }


class OrderStateMachine:
    """整单的状态机。

    用法：``machine.transition(OrderState.SUBMITTING, confirmed_fields=40,
    pending_fields=0)``。非法迁移抛 ``StateTransitionError``，前置条件不满足
    抛 ``StatePreconditionError``。
    """

    def __init__(self, record: Optional[OrderRecord] = None, *, inpatient_no: str = "") -> None:
        self.record = record or OrderRecord(inpatient_no=inpatient_no)
        self.history: list[StateTransitionRecord] = []

    # —— 查询 ——

    @property
    def state(self) -> OrderState:
        return self.record.state

    @property
    def inpatient_no(self) -> str:
        return self.record.inpatient_no

    def allowed_targets(self) -> tuple[OrderState, ...]:
        return tuple(OrderState(value) for value in ORDER_TRANSITIONS.allowed(self.record.state.value))

    def can_transition(self, target: "OrderState | str") -> bool:
        try:
            resolved = self._resolve(target)
        except StateTransitionError:
            return False
        return ORDER_TRANSITIONS.is_legal(self.record.state.value, resolved.value)

    # —— 迁移 ——

    def transition(
        self,
        target: "OrderState | str",
        *,
        receipt_no: Optional[str] = None,
        error_code: Optional[str] = None,
        confirmed_fields: Optional[int] = None,
        pending_fields: Optional[int] = None,
        note: Optional[str] = None,
        actor: str = "",
        at: str = "",
    ) -> OrderRecord:
        """迁到目标态并返回新记录。参数传 ``None`` 表示沿用原值。"""
        resolved = self._resolve(target)
        current = self.record.state
        if not ORDER_TRANSITIONS.is_legal(current.value, resolved.value):
            ORDER_TRANSITIONS.reject(current.value, resolved.value, entity=self.record.inpatient_no)

        new_record = self._apply_guards(
            resolved,
            receipt_no=receipt_no,
            error_code=error_code,
            confirmed_fields=confirmed_fields,
            pending_fields=pending_fields,
            note=note,
        )
        self.record = new_record
        self.history.append(
            StateTransitionRecord(
                scope="order",
                entity=self.record.inpatient_no,
                from_state=current.value,
                to_state=resolved.value,
                reason=ORDER_TRANSITIONS.note(current.value, resolved.value),
                actor=actor,
                at=at or _now(),
            )
        )
        return new_record

    # —— 拒判登记 ——

    def mark_blocked(
        self,
        error_code: str,
        note: str,
        *,
        actor: str = "",
        at: str = "",
    ) -> OrderRecord:
        """把拒判原因写进整单记录，**但不推进状态**。

        歧义拒判（实体绑定对不上）不是「提交被平台驳回」，因此不落
        ``rejected`` —— 那一位专指平台回执 ``rejected``，混用会让编码员分不清
        是自己没确认还是平台不收。整单停在原地（通常是 ``received``），
        拒判原因写进 ``error_code`` 与 ``note``，并留一行痕。

        状态不推进是这里的关键：一旦推进到 ``extracting`` / ``candidates_ready``，
        界面上就会把这单显示成「已在处理」，而实际上它连身份都没对齐。
        """
        if not error_code.strip():
            raise StatePreconditionError(
                f"住院号「{self.record.inpatient_no}」登记拒判必须带错误码：错误码缺失等于没登记。",
                current=self.record.state.value,
                target=self.record.state.value,
                allowed=list(ORDER_TRANSITIONS.allowed(self.record.state.value)),
                scope="order",
                entity=self.record.inpatient_no,
                requirement="拒判错误码",
            )
        if not note.strip():
            raise StatePreconditionError(
                f"住院号「{self.record.inpatient_no}」登记拒判必须写明原因：只留错误码没人看得懂。",
                current=self.record.state.value,
                target=self.record.state.value,
                allowed=list(ORDER_TRANSITIONS.allowed(self.record.state.value)),
                scope="order",
                entity=self.record.inpatient_no,
                requirement="拒判原因说明",
            )
        self.record = replace(self.record, error_code=error_code, note=note)
        self.history.append(
            StateTransitionRecord(
                scope="order",
                entity=self.record.inpatient_no,
                from_state=self.record.state.value,
                to_state=self.record.state.value,
                reason=note,
                actor=actor,
                at=at or _now(),
            )
        )
        return self.record

    # —— 内部 ——

    def _resolve(self, target: "OrderState | str") -> OrderState:
        if isinstance(target, OrderState):
            return target
        try:
            return OrderState(str(target))
        except ValueError:
            raise StateTransitionError(
                f"未知整单态「{target}」：可选值为 {'、'.join(s.value for s in OrderState)}。",
                current=self.record.state.value,
                target=str(target),
                allowed=[],
                scope="order",
                entity=self.record.inpatient_no,
                code=ErrorCode.STATE_UNKNOWN,
            ) from None

    def _apply_guards(
        self,
        target: OrderState,
        *,
        receipt_no: Optional[str],
        error_code: Optional[str],
        confirmed_fields: Optional[int],
        pending_fields: Optional[int],
        note: Optional[str],
    ) -> OrderRecord:
        """前置条件守卫：确认闸门、回执号、错误码都在这里拦。"""
        new_receipt = self.record.receipt_no if receipt_no is None else receipt_no
        new_error = self.record.error_code if error_code is None else error_code
        new_confirmed = self.record.confirmed_fields if confirmed_fields is None else confirmed_fields
        new_pending = self.record.pending_fields if pending_fields is None else pending_fields
        new_note = self.record.note if note is None else note
        case_no = self.record.inpatient_no

        def fail(message: str, requirement: str) -> None:
            raise StatePreconditionError(
                message,
                current=self.record.state.value,
                target=target.value,
                allowed=list(ORDER_TRANSITIONS.allowed(self.record.state.value)),
                scope="order",
                entity=case_no,
                requirement=requirement,
            )

        if target is OrderState.CONFIRMING:
            # 重新确认意味着上一轮的确认数不再算数：不清零会带着旧计数直接放行。
            new_confirmed = 0

        elif target is OrderState.SUBMITTING:
            if self.record.submit_version < 1:
                fail(
                    f"住院号「{case_no}」提交版本号必须 ≥ 1：幂等键 = 住院号 + 提交版本，版本号缺失无法查重。",
                    "提交版本号 ≥ 1",
                )
            if new_pending > 0:
                fail(
                    f"住院号「{case_no}」尚有 {new_pending} 个字段未确认，不得进入 submitting："
                    "未确认字段不进提交体。",
                    "未确认字段数为 0",
                )

        elif target is OrderState.SUBMITTED:
            if new_pending > 0:
                fail(
                    f"住院号「{case_no}」尚有 {new_pending} 个字段未确认，不得标记为 submitted："
                    "未确认字段不进提交体。",
                    "未确认字段数为 0",
                )
            if not new_receipt.strip():
                fail(
                    f"住院号「{case_no}」标记为 submitted 必须带回执号：没有回执就不知道平台收没收。",
                    "回执号",
                )

        elif target is OrderState.ACCEPTED:
            if not new_receipt.strip():
                fail(
                    f"住院号「{case_no}」标记为 accepted 必须带回执号：平台回执缺失时不得判为已接收。",
                    "回执号",
                )

        elif target is OrderState.REJECTED:
            if not new_error.strip():
                fail(
                    f"住院号「{case_no}」标记为 rejected 必须带平台回执错误码：错误码原样显示，不自造。",
                    "平台回执错误码",
                )

        elif target is OrderState.PENDING_ACK:
            if not new_note.strip():
                fail(
                    f"住院号「{case_no}」落 pending_ack 必须写明超时原因：超时待重投与失败是两回事。",
                    "超时原因",
                )

        return replace(
            self.record,
            state=target,
            receipt_no=new_receipt,
            error_code=new_error,
            confirmed_fields=new_confirmed,
            pending_fields=new_pending,
            note=new_note,
        )

    # —— 留痕 ——

    def history_dicts(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self.history]
