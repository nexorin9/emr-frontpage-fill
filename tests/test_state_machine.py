"""双层状态机（字段态 / 整单态）的验收用例。

本任务锁住七条不变量：

1. **合法路径按表走通**：字段 ``unresolved → candidate → confirmed → submitted →
   accepted``；整单 ``received → … → submitted → accepted``。
2. **非法迁移一律被拒，且带可读中文原因**（不是 ``invalid transition``）：
   消息里带当前态、目标态、当前态允许的目标态清单。
3. **failed 不是空值**：``failed → confirmed`` / ``failed → submitted`` /
   ``failed → blank_with_reason`` 全被拒，理由里明说「不得当作空值」。
4. **确认必须有责任人**：进 ``confirmed`` / ``blank_with_reason`` 必须带确认人与
   确认时间；留空必须写明原因。
5. **整单 pending_ack → replaying 合法**（超时重投），且重投仍超时可再落
   ``pending_ack``；``rejected → confirming`` 是被拒后的唯一恢复边。
6. **确认闸门在状态机里**：还有字段没确认时，整单不得进 ``submitting`` /
   ``submitted``。
7. **迁移留痕可回放**：每次迁移留一行，含起止态、业务语义、触发人与时间。
"""

from __future__ import annotations

import pytest

from frontpage_fill.errors import (
    ErrorCode,
    StatePreconditionError,
    StateTransitionError,
)
from frontpage_fill.models import FieldCandidate, FieldState, FieldStatus, OrderState
from frontpage_fill.state import (
    FIELD_TRANSITIONS,
    ORDER_TRANSITIONS,
    FieldRecord,
    FieldStateMachine,
    OrderRecord,
    OrderStateMachine,
)

CONFIRMER = "病案编码员 张"
CONFIRMED_AT = "2026-12-07 09:12"


# —— 构造夹具 ——


def candidate(
    field_name: str = "主要诊断",
    value: str | None = "急性化脓性阑尾炎（穿孔性）",
    status: FieldStatus = FieldStatus.FILLED,
) -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=value,
        status=status,
        basis="测试夹具",
        source_tool="doc_extract",
    )


def field_machine(**kwargs) -> FieldStateMachine:
    """一台字段状态机，起点为 unresolved。"""
    return FieldStateMachine(FieldRecord(field_name=kwargs.pop("field_name", "主要诊断"), **kwargs))


def confirmed_field_machine(field_name: str = "主要诊断") -> FieldStateMachine:
    """一台已到候选态、取值为空的机器（用于测试守卫）。"""
    machine = FieldStateMachine(FieldRecord(field_name=field_name, state=FieldState.CANDIDATE))
    machine.record = machine.record.__class__(
        field_name=field_name,
        state=FieldState.CANDIDATE,
        value=None,
        status=FieldStatus.ABSENT,
    )
    return machine


def order_machine() -> OrderStateMachine:
    return OrderStateMachine(OrderRecord(inpatient_no="ZY2026-0001"))


def drive_order_to(machine: OrderStateMachine, target: OrderState, **kwargs):
    """把整单沿合法路径推到指定态（推进时自动带上确认计数）。"""
    path = [
        OrderState.EXTRACTING,
        OrderState.CANDIDATES_READY,
        OrderState.CONFIRMING,
        OrderState.SUBMITTING,
        OrderState.SUBMITTED,
        OrderState.ACCEPTED,
    ]
    for state in path:
        if machine.state is target:
            break
        extra = {}
        if state is OrderState.CONFIRMING:
            extra = {"confirmed_fields": 0, "pending_fields": 40}
        elif state is OrderState.SUBMITTING:
            extra = {"confirmed_fields": 40, "pending_fields": 0}
        elif state is OrderState.SUBMITTED:
            extra = {"receipt_no": "RCPT-0001"}
        merged = dict(extra)
        merged.update(kwargs)
        machine.transition(state, **merged)
    return machine


# —— 1. 合法路径 ——


def test_field_legal_path_filled():
    machine = field_machine()
    machine.transition(FieldState.CANDIDATE, value="急性化脓性阑尾炎（穿孔性）")
    machine.transition(
        FieldState.CONFIRMED,
        confirmed_by=CONFIRMER,
        confirmed_at=CONFIRMED_AT,
    )
    machine.transition(FieldState.SUBMITTED)
    record = machine.transition(FieldState.ACCEPTED)

    assert record.state is FieldState.ACCEPTED
    assert record.confirmed_by == CONFIRMER
    assert record.confirmed_at == CONFIRMED_AT
    assert [h.to_state for h in machine.history] == [
        "candidate",
        "confirmed",
        "submitted",
        "accepted",
    ]


def test_field_legal_path_blank_with_reason():
    machine = field_machine()
    machine.transition(FieldState.CANDIDATE)
    record = machine.transition(
        FieldState.BLANK_WITH_REASON,
        reason="本次住院无手术记录",
        confirmed_by=CONFIRMER,
        confirmed_at=CONFIRMED_AT,
    )
    assert record.state is FieldState.BLANK_WITH_REASON
    assert record.value is None
    assert record.reason == "本次住院无手术记录"


def test_field_failure_branch_can_retry():
    machine = field_machine()
    machine.transition(FieldState.FAILED, reason="[E2002] 出院记录读取失败")
    assert machine.state is FieldState.FAILED
    assert machine.record.status is FieldStatus.FAILED

    machine.transition(FieldState.UNRESOLVED)
    # 重试取材成功：必须登记新的三态，不能只把状态标志翻回去
    machine.transition(
        FieldState.CANDIDATE,
        value="急性化脓性阑尾炎（穿孔性）",
        status=FieldStatus.FILLED,
    )
    record = machine.transition(
        FieldState.CONFIRMED,
        confirmed_by=CONFIRMER,
        confirmed_at=CONFIRMED_AT,
    )
    assert record.state is FieldState.CONFIRMED
    assert record.status is FieldStatus.FILLED
    assert [h.to_state for h in machine.history] == [
        "failed",
        "unresolved",
        "candidate",
        "confirmed",
    ]


def test_order_legal_full_path():
    machine = order_machine()
    drive_order_to(machine, OrderState.ACCEPTED)
    assert machine.state is OrderState.ACCEPTED
    assert machine.record.receipt_no == "RCPT-0001"
    assert [h.to_state for h in machine.history] == [
        "extracting",
        "candidates_ready",
        "confirming",
        "submitting",
        "submitted",
        "accepted",
    ]


def test_order_pending_ack_to_replaying_is_legal():
    machine = order_machine()
    drive_order_to(machine, OrderState.SUBMITTED, receipt_no="RCPT-0001")
    machine.transition(OrderState.PENDING_ACK, note="提交超时，未收到回执")
    machine.transition(OrderState.REPLAYING)

    assert machine.state is OrderState.REPLAYING
    assert [h.to_state for h in machine.history][-2:] == ["pending_ack", "replaying"]


def test_order_replaying_back_to_pending_ack_and_resubmit():
    machine = order_machine()
    drive_order_to(machine, OrderState.SUBMITTED, receipt_no="RCPT-0001")
    machine.transition(OrderState.PENDING_ACK, note="提交超时，未收到回执")
    machine.transition(OrderState.REPLAYING)
    machine.transition(OrderState.PENDING_ACK, note="重投仍超时")
    machine.transition(OrderState.REPLAYING)
    machine.transition(OrderState.SUBMITTING, confirmed_fields=40, pending_fields=0)

    assert machine.state is OrderState.SUBMITTING


def test_order_rejected_can_return_to_confirming():
    machine = order_machine()
    drive_order_to(machine, OrderState.SUBMITTED, receipt_no="RCPT-0002")
    machine.transition(OrderState.REJECTED, error_code="E4001")
    assert machine.record.confirmed_fields == 40

    record = machine.transition(
        OrderState.CONFIRMING,
        confirmed_fields=0,
        pending_fields=40,
    )
    assert record.state is OrderState.CONFIRMING
    # 重新确认意味着上一轮的确认数不再算数
    assert record.confirmed_fields == 0
    assert record.pending_fields == 40


# —— 2. 非法迁移 ——


def _illegal_field_pairs() -> list[tuple[FieldState, FieldState]]:
    pairs: list[tuple[FieldState, FieldState]] = []
    for source, targets in FIELD_TRANSITIONS._legal.items():
        for target in (state.value for state in FieldState):
            if target not in targets:
                pairs.append((FieldState(source), FieldState(target)))
    return pairs


@pytest.mark.parametrize("source,target", _illegal_field_pairs(), ids=lambda v: v.value)
def test_all_illegal_field_transitions_are_rejected(source: FieldState, target: FieldState):
    machine = field_machine()
    machine.record = machine.record.__class__(field_name="主要诊断", state=source)

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition(target)

    error = excinfo.value
    assert error.code is ErrorCode.STATE_TRANSITION_ILLEGAL
    assert error.current == source.value
    assert error.target == target.value
    message = str(error)
    assert message  # 拒绝理由不得为空
    assert source.value in message
    assert target.value in message
    # 合法目标态清单要写进消息，方便调用方知道下一步能去哪
    assert "当前态允许的目标态" in message
    assert error.scope == "field"
    # 状态不得被偷偷改掉
    assert machine.state is source


def test_illegal_field_transitions_count_at_least_twelve():
    assert len(_illegal_field_pairs()) >= 12


@pytest.mark.parametrize(
    "source,target,keyword",
    [
        (FieldState.UNRESOLVED, FieldState.CONFIRMED, "未经候选生成不得确认"),
        (FieldState.UNRESOLVED, FieldState.BLANK_WITH_REASON, "留空并说明必须建立在候选上"),
        (FieldState.CANDIDATE, FieldState.SUBMITTED, "候选态不得直接提交"),
        (FieldState.FAILED, FieldState.CONFIRMED, "不得当作空值"),
        (FieldState.FAILED, FieldState.SUBMITTED, "失败字段不得进提交体"),
        (FieldState.FAILED, FieldState.BLANK_WITH_REASON, "不得走留空并说明"),
        (FieldState.ACCEPTED, FieldState.CONFIRMED, "终态"),
    ],
)
def test_illegal_field_transition_reasons_are_specific(source, target, keyword):
    machine = field_machine()
    machine.record = machine.record.__class__(field_name="主要诊断", state=source)

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition(target)

    assert keyword in str(excinfo.value)


def test_failed_to_confirmed_is_rejected():
    machine = field_machine()
    machine.transition(FieldState.FAILED, reason="[E2002] 出院记录读取失败")

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition(
            FieldState.CONFIRMED,
            value="急性化脓性阑尾炎（穿孔性）",
            confirmed_by=CONFIRMER,
            confirmed_at=CONFIRMED_AT,
        )

    message = str(excinfo.value)
    assert "failed" in message
    assert "空值" in message
    assert machine.state is FieldState.FAILED


def test_failed_to_submitted_is_rejected():
    machine = field_machine()
    machine.transition(FieldState.FAILED, reason="[E2002] 出院记录读取失败")

    with pytest.raises(StateTransitionError):
        machine.transition(FieldState.SUBMITTED)

    assert machine.state is FieldState.FAILED


def test_failed_field_cannot_return_to_candidate_without_new_tristate():
    machine = field_machine()
    machine.transition(FieldState.FAILED, reason="[E2002] 出院记录读取失败")

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(FieldState.CANDIDATE, value="急性化脓性阑尾炎（穿孔性）")

    assert "重试取材" in str(excinfo.value)

    # 登记重试后的新三态才放行
    record = machine.transition(
        FieldState.CANDIDATE,
        value="急性化脓性阑尾炎（穿孔性）",
        status=FieldStatus.FILLED,
    )
    assert record.state is FieldState.CANDIDATE
    assert record.status is FieldStatus.FILLED


def test_unknown_field_state_is_rejected():
    machine = field_machine()

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition("not_a_state")

    assert excinfo.value.code is ErrorCode.STATE_UNKNOWN
    assert machine.can_transition("not_a_state") is False


# —— 3. 前置守卫 ——


def test_confirm_requires_non_empty_value():
    machine = confirmed_field_machine()

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(
            FieldState.CONFIRMED,
            confirmed_by=CONFIRMER,
            confirmed_at=CONFIRMED_AT,
        )

    assert "来源中确无" in str(excinfo.value)
    assert excinfo.value.requirement == "非空取值或改走留空并说明"


def test_blank_requires_reason():
    machine = field_machine()
    machine.transition(FieldState.CANDIDATE)

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(
            FieldState.BLANK_WITH_REASON,
            confirmed_by=CONFIRMER,
            confirmed_at=CONFIRMED_AT,
        )

    assert excinfo.value.requirement == "留空原因"


@pytest.mark.parametrize(
    "target,kwargs",
    [
        (FieldState.CONFIRMED, {"value": "急性化脓性阑尾炎（穿孔性）"}),
        (FieldState.BLANK_WITH_REASON, {"reason": "本次住院无手术记录"}),
    ],
)
def test_confirm_requires_actor_and_timestamp(target, kwargs):
    machine = field_machine()
    machine.transition(FieldState.CANDIDATE)

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(target, **kwargs)

    assert excinfo.value.requirement == "确认人 + 确认时间"
    assert "确认人" in str(excinfo.value)


def test_failed_branch_requires_reason():
    machine = field_machine()

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(FieldState.FAILED)

    assert excinfo.value.requirement == "失败原因"


def test_order_accepted_requires_receipt_no():
    machine = order_machine()
    drive_order_to(machine, OrderState.SUBMITTED, receipt_no="RCPT-0001")
    # 先把回执号清掉，模拟平台没回回执号
    machine.record = machine.record.__class__(
        inpatient_no=machine.record.inpatient_no,
        submit_version=machine.record.submit_version,
        state=machine.record.state,
        confirmed_fields=40,
        pending_fields=0,
    )

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(OrderState.ACCEPTED)

    assert excinfo.value.requirement == "回执号"


def test_order_rejected_requires_error_code():
    machine = order_machine()
    drive_order_to(machine, OrderState.SUBMITTED, receipt_no="RCPT-0001")

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(OrderState.REJECTED)

    assert excinfo.value.requirement == "平台回执错误码"


def test_order_pending_ack_requires_note():
    machine = order_machine()
    drive_order_to(machine, OrderState.SUBMITTED, receipt_no="RCPT-0001")

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(OrderState.PENDING_ACK)

    assert excinfo.value.requirement == "超时原因"


def test_order_submit_blocked_while_fields_unconfirmed():
    machine = order_machine()
    drive_order_to(machine, OrderState.CONFIRMING, confirmed_fields=0, pending_fields=40)

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(OrderState.SUBMITTING, confirmed_fields=0, pending_fields=40)

    assert "未确认" in str(excinfo.value)
    assert excinfo.value.requirement == "未确认字段数为 0"


def test_order_submit_requires_version():
    machine = OrderStateMachine(
        OrderRecord(inpatient_no="ZY2026-0001", submit_version=0, state=OrderState.CONFIRMING)
    )

    with pytest.raises(StatePreconditionError) as excinfo:
        machine.transition(OrderState.SUBMITTING, confirmed_fields=40, pending_fields=0)

    assert excinfo.value.requirement == "提交版本号 ≥ 1"


# —— 4. 整单非法迁移 ——


def _illegal_order_pairs() -> list[tuple[OrderState, OrderState]]:
    pairs: list[tuple[OrderState, OrderState]] = []
    for source, targets in ORDER_TRANSITIONS._legal.items():
        for target in (state.value for state in OrderState):
            if target not in targets:
                pairs.append((OrderState(source), OrderState(target)))
    return pairs


@pytest.mark.parametrize("source,target", _illegal_order_pairs(), ids=lambda v: v.value)
def test_all_illegal_order_transitions_are_rejected(source: OrderState, target: OrderState):
    machine = order_machine()
    machine.record = machine.record.__class__(
        inpatient_no="ZY2026-0001",
        state=source,
        confirmed_fields=40,
        pending_fields=0,
        receipt_no="RCPT-0001",
    )

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition(target)

    error = excinfo.value
    assert error.code is ErrorCode.STATE_TRANSITION_ILLEGAL
    assert error.current == source.value
    assert error.target == target.value
    message = str(error)
    assert source.value in message
    assert target.value in message
    assert "当前态允许的目标态" in message
    assert error.scope == "order"
    assert machine.state is source


def test_illegal_order_transitions_count_at_least_twelve():
    assert len(_illegal_order_pairs()) >= 12


@pytest.mark.parametrize(
    "source,target,keyword",
    [
        (OrderState.CANDIDATES_READY, OrderState.SUBMITTED, "确认环节未走完不得提交"),
        (OrderState.SUBMITTING, OrderState.ACCEPTED, "平台回执未到不得判为 accepted"),
        (OrderState.ACCEPTED, OrderState.REPLAYING, "终态"),
        (OrderState.REJECTED, OrderState.PENDING_ACK, "被拒收不是超时"),
        (OrderState.PENDING_ACK, OrderState.SUBMITTING, "重投须先进入 replaying"),
        (OrderState.RECEIVED, OrderState.REPLAYING, "replaying 只能由 pending_ack 进入"),
    ],
)
def test_illegal_order_transition_reasons_are_specific(source, target, keyword):
    machine = order_machine()
    machine.record = machine.record.__class__(
        inpatient_no="ZY2026-0001",
        state=source,
        confirmed_fields=40,
        pending_fields=0,
        receipt_no="RCPT-0001",
    )

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition(target)

    assert keyword in str(excinfo.value)


def test_unknown_order_state_is_rejected():
    machine = order_machine()

    with pytest.raises(StateTransitionError) as excinfo:
        machine.transition("not_a_state")

    assert excinfo.value.code is ErrorCode.STATE_UNKNOWN
    assert machine.can_transition("not_a_state") is False


# —— 5. 三态落态与枚举一致 ——


def test_from_candidate_maps_tristate_to_field_state():
    filled = FieldRecord.from_candidate(candidate(status=FieldStatus.FILLED))
    assert filled.state is FieldState.CANDIDATE
    assert filled.status is FieldStatus.FILLED

    absent = FieldRecord.from_candidate(candidate(value=None, status=FieldStatus.ABSENT))
    assert absent.state is FieldState.CANDIDATE
    assert absent.status is FieldStatus.ABSENT

    failed = FieldRecord.from_candidate(
        candidate(value=None, status=FieldStatus.FAILED),
    )
    assert failed.state is FieldState.FAILED
    assert failed.status is FieldStatus.FAILED
    assert failed.reason


def test_field_state_values_match_models_enum():
    assert len(list(FieldState)) == 7
    assert {state.value for state in FieldState} == {
        "unresolved",
        "candidate",
        "confirmed",
        "blank_with_reason",
        "submitted",
        "accepted",
        "failed",
    }


def test_order_state_values_match_models_enum():
    assert len(list(OrderState)) == 10
    assert {state.value for state in OrderState} == {
        "received",
        "extracting",
        "candidates_ready",
        "confirming",
        "submitting",
        "submitted",
        "accepted",
        "rejected",
        "pending_ack",
        "replaying",
    }


def test_state_machines_match_spec_lifecycle():
    """迁移表与 spec.md「业务状态生命周期」逐条对齐。"""
    assert FIELD_TRANSITIONS.allowed("unresolved") == ("candidate", "failed")
    assert FIELD_TRANSITIONS.allowed("candidate") == (
        "confirmed",
        "blank_with_reason",
        "failed",
    )
    assert FIELD_TRANSITIONS.allowed("confirmed") == ("submitted",)
    assert FIELD_TRANSITIONS.allowed("blank_with_reason") == ("submitted",)
    assert FIELD_TRANSITIONS.allowed("submitted") == ("accepted",)
    assert FIELD_TRANSITIONS.allowed("accepted") == ()
    assert FIELD_TRANSITIONS.allowed("failed") == ("unresolved", "candidate")

    assert ORDER_TRANSITIONS.allowed("received") == ("extracting",)
    assert ORDER_TRANSITIONS.allowed("extracting") == ("candidates_ready",)
    assert ORDER_TRANSITIONS.allowed("candidates_ready") == ("confirming",)
    assert ORDER_TRANSITIONS.allowed("confirming") == ("submitting",)
    assert ORDER_TRANSITIONS.allowed("submitting") == ("submitted",)
    assert ORDER_TRANSITIONS.allowed("submitted") == ("accepted", "rejected", "pending_ack")
    assert ORDER_TRANSITIONS.allowed("accepted") == ()
    assert ORDER_TRANSITIONS.allowed("rejected") == ("confirming",)
    assert ORDER_TRANSITIONS.allowed("pending_ack") == ("replaying",)
    assert ORDER_TRANSITIONS.allowed("replaying") == ("submitting", "pending_ack")


# —— 6. 留痕 ——


def test_transition_history_is_replayable():
    machine = field_machine()
    machine.transition(FieldState.CANDIDATE, value="急性化脓性阑尾炎（穿孔性）")
    machine.transition(
        FieldState.CONFIRMED,
        confirmed_by=CONFIRMER,
        confirmed_at=CONFIRMED_AT,
    )

    records = machine.history_dicts()
    assert len(records) == 2
    assert records[0]["from_state"] == "unresolved"
    assert records[0]["to_state"] == "candidate"
    assert records[0]["reason"]
    assert records[1]["actor"] == CONFIRMER
    assert records[1]["at"]
    assert all(record["scope"] == "field" for record in records)
    assert all(record["entity"] == "主要诊断" for record in records)
