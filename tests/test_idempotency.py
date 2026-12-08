"""幂等键与并发重放防护（住院号 + 提交版本）的验收用例。

本任务锁住七条不变量：

1. **键 = 住院号 + 提交版本**：键非法（住院号空 / 版本非正整数）显式报错，
   不猜、不补。
2. **同键两次提交只落一条 submitted**：第二次**不再发请求**，返回首次回执
   （回执号、状态、错误码逐字相同）。
3. **并发同键只落一条**：两个线程同时提交同一把键，出站只被调用一次，
   台账只有一行 submitted。
4. **跨实例也拦得住**：两个指向同一个库文件的 store（模拟两个进程），
   库级唯一约束保证第二个抢不到占位。
5. **键变更走新版本，历史一条不删**：同一住院号的版本 2 走新键；
   版本历史按版本号升序可查。
6. **拒收的键不得复用**：平台 rejected 之后拿同一个键再撞一次会被显式
   拒绝并要求换版本号。
7. **超时（pending_ack）可以拿同一个键重投**，且仍然只有一行记录。

失败语义也钉住：提交调用本身失败 → 键释放（aborted），异常原样抛出，
不得被当成「提交成功」记进台账。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from frontpage_fill.errors import ErrorCode, IdempotencyConflictError, IdempotencyError
from frontpage_fill.state.idempotency import (
    IDEMPOTENCY_TABLE,
    IdempotencyKey,
    IdempotencyService,
    IdempotencyStore,
    SubmitStatus,
    payload_digest,
)

INPATIENT_NO = "住院号示例-001"
CASE_NO = "病案号示例-001"


@pytest.fixture()
def store(tmp_path: Path) -> IdempotencyStore:
    return IdempotencyStore(db_path=tmp_path / "frontpage.sqlite3")


@pytest.fixture()
def service(store: IdempotencyStore) -> IdempotencyService:
    return IdempotencyService(store)


def make_receipt(
    *,
    status: str = "accepted",
    receipt_no: str = "回执号-001",
    error_code: str = "",
    case_no: str = CASE_NO,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "case_no": case_no,
        "submit_version": 1,
        "receipt_no": receipt_no,
        "status": status,
    }
    if error_code:
        receipt["error_code"] = error_code
    return receipt


# —— 1. 键的计算与校验 ——


def test_key_is_inpatient_no_plus_submit_version() -> None:
    key = IdempotencyKey(inpatient_no=INPATIENT_NO, submit_version=2)
    assert key.key == f"{INPATIENT_NO}#2"
    assert key.inpatient_no == INPATIENT_NO
    assert key.submit_version == 2
    # 摘要稳定：同一把键两次算出来一样
    assert key.digest == IdempotencyKey(INPATIENT_NO, 2).digest
    assert len(key.digest) == 64
    # 不同版本 → 不同键
    assert key.key != IdempotencyKey(INPATIENT_NO, 1).key


def test_key_rejects_blank_inpatient_no() -> None:
    with pytest.raises(IdempotencyError) as excinfo:
        IdempotencyKey(inpatient_no="   ", submit_version=1)
    assert excinfo.value.code is ErrorCode.IDEMPOTENCY_KEY_INVALID
    assert excinfo.value.code.value == "E2601"
    assert "住院号" in excinfo.value.message


@pytest.mark.parametrize("version", [0, -1, "abc", None, 1.5])
def test_key_rejects_non_positive_version(version: Any) -> None:
    with pytest.raises(IdempotencyError) as excinfo:
        IdempotencyKey(inpatient_no=INPATIENT_NO, submit_version=version)
    assert excinfo.value.code is ErrorCode.IDEMPOTENCY_KEY_INVALID


def test_service_next_version_starts_at_one(store: IdempotencyStore) -> None:
    service = IdempotencyService(store)
    assert service.next_version(INPATIENT_NO) == 1
    service.submit_once(INPATIENT_NO, 1, lambda key: make_receipt())
    assert service.next_version(INPATIENT_NO) == 2


# —— 2. 同键两次提交：只落一条 submitted，第二次返回首次回执 ——


def test_same_key_twice_keeps_one_submitted_record(service: IdempotencyService) -> None:
    calls: list[str] = []

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        calls.append(key.key)
        return make_receipt(receipt_no="回执号-001")

    first = service.submit_once(INPATIENT_NO, 1, submit, payload={"主要诊断": "急性化脓性阑尾炎"})
    second = service.submit_once(INPATIENT_NO, 1, submit, payload={"主要诊断": "急性化脓性阑尾炎"})

    # 出站只被调用一次：第二次是重投
    assert calls == [f"{INPATIENT_NO}#1"]
    assert first.replayed is False
    assert second.replayed is True
    # 两次拿到的回执逐字相同
    assert second.receipt_no == first.receipt_no == "回执号-001"
    assert second.receipt == first.receipt
    assert second.status == SubmitStatus.ACCEPTED.value

    # 本地只有一条 submitted 记录（且只有一行）
    assert service.store.count(SubmitStatus.ACCEPTED.value) == 1
    assert service.store.count(SubmitStatus.SUBMITTED.value) == 0
    assert service.store.count() == 1
    record = service.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.receipt_no == "回执号-001"
    assert record.case_no == CASE_NO
    assert record.attempts == 1


def test_replay_of_submitted_status_returns_first_receipt(service: IdempotencyService) -> None:
    """平台只回 submitted（未给终态）时，同键重投同样不得再发一次。"""
    calls: list[str] = []

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        calls.append(key.key)
        return make_receipt(status="submitted", receipt_no="回执号-002")

    service.submit_once(INPATIENT_NO, 1, submit)
    again = service.submit_once(INPATIENT_NO, 1, submit)

    assert calls == [f"{INPATIENT_NO}#1"]
    assert again.replayed is True
    assert again.receipt_no == "回执号-002"
    assert service.store.count(SubmitStatus.SUBMITTED.value) == 1


# —— 3. 并发：两线程同键只落一条 ——


def test_concurrent_same_key_submits_once(service: IdempotencyService) -> None:
    calls: list[str] = []
    lock = threading.Lock()

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        with lock:
            calls.append(key.key)
        # 拉长在途窗口，让两个线程真的撞在一起
        time.sleep(0.2)
        return make_receipt(receipt_no="回执号-并发")

    barrier = threading.Barrier(2)
    outcomes: list[Any] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            outcomes.append(service.submit_once(INPATIENT_NO, 1, submit))
        except BaseException as exc:  # noqa: BLE001 - 测试要看到真实异常
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert errors == []
    assert len(outcomes) == 2
    # 出站只被调用一次
    assert calls == [f"{INPATIENT_NO}#1"]
    # 恰好一个真发、一个重投；两条回执号相同
    assert sorted(outcome.replayed for outcome in outcomes) == [False, True]
    assert {outcome.receipt_no for outcome in outcomes} == {"回执号-并发"}
    # 本地只有一行，且只有一条 submitted/accepted
    assert service.store.count() == 1
    assert service.store.count(SubmitStatus.ACCEPTED.value) == 1


def test_concurrent_two_stores_on_one_db_claim_once(tmp_path: Path) -> None:
    """两个指向同一个库文件的 store（模拟两个进程）：库级唯一约束兜住双写。"""
    db = tmp_path / "frontpage.sqlite3"
    store_a = IdempotencyStore(db_path=db)
    store_b = IdempotencyStore(db_path=db)
    key = IdempotencyKey(INPATIENT_NO, 1)

    claim_a = store_a.claim(key)
    claim_b = store_b.claim(key)

    assert claim_a.owned is True
    assert claim_b.owned is False
    assert claim_b.record is not None
    assert claim_b.record.status == SubmitStatus.IN_FLIGHT.value
    assert store_a.count() == 1


def test_unique_constraint_rejects_direct_double_insert(store: IdempotencyStore) -> None:
    """绕过事务直接写库也撞唯一约束（双保险）。"""
    conn = store.connect()
    try:
        conn.execute(
            f"""
            INSERT INTO {IDEMPOTENCY_TABLE}
                (inpatient_no, submit_version, idem_key, status, attempts, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, '', '')
            """,
            (INPATIENT_NO, 1, f"{INPATIENT_NO}#1", SubmitStatus.IN_FLIGHT.value),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"""
                INSERT INTO {IDEMPOTENCY_TABLE}
                    (inpatient_no, submit_version, idem_key, status, attempts, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, '', '')
                """,
                (INPATIENT_NO, 1, f"{INPATIENT_NO}#1", SubmitStatus.IN_FLIGHT.value),
            )
    finally:
        conn.close()


# —— 4. 键变更策略：新版本走新键，版本历史一条不删 ——


def test_new_version_uses_new_key_and_keeps_history(service: IdempotencyService) -> None:
    first = service.submit_once(INPATIENT_NO, 1, lambda key: make_receipt(receipt_no="回执号-v1"))
    second = service.submit_once(
        INPATIENT_NO, 2, lambda key: make_receipt(receipt_no="回执号-v2")
    )

    assert first.key.key == f"{INPATIENT_NO}#1"
    assert second.key.key == f"{INPATIENT_NO}#2"
    assert first.key.key != second.key.key
    # 两行都在台账里
    assert service.store.count() == 2
    history = service.version_history(INPATIENT_NO)
    assert [record.submit_version for record in history] == [1, 2]
    assert [record.receipt_no for record in history] == ["回执号-v1", "回执号-v2"]
    assert service.next_version(INPATIENT_NO) == 3


def test_new_version_sends_again(service: IdempotencyService) -> None:
    calls: list[str] = []

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        calls.append(key.key)
        return make_receipt(receipt_no=f"回执号-{key.submit_version}")

    service.submit_once(INPATIENT_NO, 1, submit)
    service.submit_once(INPATIENT_NO, 2, submit)

    assert calls == [f"{INPATIENT_NO}#1", f"{INPATIENT_NO}#2"]


# —— 5. 拒收的键不得复用 ——


def test_rejected_key_cannot_be_reused(service: IdempotencyService) -> None:
    calls: list[str] = []

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        calls.append(key.key)
        return make_receipt(status="rejected", receipt_no="回执号-拒", error_code="MPI-4021")

    outcome = service.submit_once(INPATIENT_NO, 1, submit)
    assert outcome.status == SubmitStatus.REJECTED.value
    assert outcome.record.error_code == "MPI-4021"

    with pytest.raises(IdempotencyConflictError) as excinfo:
        service.submit_once(INPATIENT_NO, 1, submit)

    assert excinfo.value.code is ErrorCode.IDEMPOTENCY_KEY_CONFLICT
    assert excinfo.value.code.value == "E2602"
    assert excinfo.value.reason == "rejected_key_reused"
    assert "新的提交版本" in excinfo.value.message
    # 不得再发一次
    assert calls == [f"{INPATIENT_NO}#1"]
    # 修正后换版本即可提交
    fixed = service.submit_once(INPATIENT_NO, 2, submit)
    assert fixed.replayed is False


# —— 6. 超时待重投：同一个键可以再发一次，仍然只有一行 ——


def test_pending_ack_can_be_retried_with_same_key(service: IdempotencyService) -> None:
    calls: list[str] = []

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        calls.append(key.key)
        if len(calls) == 1:
            return make_receipt(status="pending_ack", receipt_no="回执号-超时")
        return make_receipt(status="accepted", receipt_no="回执号-重投成功")

    first = service.submit_once(INPATIENT_NO, 1, submit)
    assert first.status == SubmitStatus.PENDING_ACK.value

    second = service.submit_once(INPATIENT_NO, 1, submit)
    assert second.replayed is False
    assert second.receipt_no == "回执号-重投成功"
    assert calls == [f"{INPATIENT_NO}#1", f"{INPATIENT_NO}#1"]
    # 仍然只有一行记录
    assert service.store.count() == 1
    record = service.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.ACCEPTED.value
    assert record.attempts == 2


# —— 7. 提交调用失败：键释放，异常原样抛出 ——


def test_submit_failure_releases_key(service: IdempotencyService) -> None:
    boom = RuntimeError("病案平台连接被拒")

    def submit(key: IdempotencyKey) -> dict[str, Any]:
        raise boom

    with pytest.raises(RuntimeError) as excinfo:
        service.submit_once(INPATIENT_NO, 1, submit)
    assert excinfo.value is boom

    record = service.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.ABORTED.value
    assert "病案平台连接被拒" in record.note
    # 键释放后可以用同一个键重试
    ok = service.submit_once(INPATIENT_NO, 1, lambda key: make_receipt())
    assert ok.replayed is False
    assert service.store.count() == 1


# —— 8. 同键内容不一致 / 回执结构非法 ——


def test_same_key_with_different_payload_conflicts(service: IdempotencyService) -> None:
    service.submit_once(INPATIENT_NO, 1, lambda key: make_receipt(), payload={"主要诊断": "A"})

    with pytest.raises(IdempotencyConflictError) as excinfo:
        service.submit_once(INPATIENT_NO, 1, lambda key: make_receipt(), payload={"主要诊断": "B"})

    assert excinfo.value.reason == "payload_mismatch"
    assert "不得复用" not in excinfo.value.message  # 断言用的是具体理由，不是别的码


@pytest.mark.parametrize(
    "receipt",
    [
        {"case_no": CASE_NO, "status": "accepted"},            # 缺回执号
        {"case_no": CASE_NO, "receipt_no": "R-1", "status": "weird"},  # 状态不认得
        {"case_no": CASE_NO, "receipt_no": "R-1", "status": "rejected"},  # rejected 缺 error_code
    ],
)
def test_invalid_receipt_is_rejected_explicitly(
    service: IdempotencyService, receipt: dict[str, Any]
) -> None:
    with pytest.raises(IdempotencyError) as excinfo:
        service.submit_once(INPATIENT_NO, 1, lambda key: receipt)
    assert excinfo.value.code is ErrorCode.IDEMPOTENCY_RECEIPT_INVALID
    assert excinfo.value.code.value == "E2603"
    # 结构不合规的回执不得被记成「已提交」
    record = service.record(INPATIENT_NO, 1)
    assert record is None or record.status != SubmitStatus.ACCEPTED.value


# —— 9. 内容摘要 ——


def test_payload_digest_is_order_insensitive_but_content_sensitive() -> None:
    assert payload_digest({"a": 1, "b": 2}) == payload_digest({"b": 2, "a": 1})
    assert payload_digest({"a": 1}) != payload_digest({"a": 2})
    assert payload_digest(None) == ""


# —— 10. 在途记录：跨进程冲突显式报错，不静默再发一次 ——


def test_fresh_in_flight_row_blocks_second_submit(store: IdempotencyStore) -> None:
    service = IdempotencyService(store, wait_seconds=0.2, poll_interval=0.05)
    key = IdempotencyKey(INPATIENT_NO, 1)
    store.claim(key)  # 模拟另一个进程占位后卡住

    calls: list[str] = []

    def submit(k: IdempotencyKey) -> dict[str, Any]:
        calls.append(k.key)
        return make_receipt()

    with pytest.raises(IdempotencyConflictError) as excinfo:
        service.submit_once(INPATIENT_NO, 1, submit)

    assert excinfo.value.reason == "concurrent_in_flight"
    assert calls == []
    assert service.store.count() == 1


def test_stale_in_flight_row_is_taken_over(store: IdempotencyStore) -> None:
    service = IdempotencyService(store, stale_after_seconds=0.0, wait_seconds=0.1)
    key = IdempotencyKey(INPATIENT_NO, 1)
    store.claim(key)  # 留一条在途记录（视为已过期）

    outcome = service.submit_once(INPATIENT_NO, 1, lambda k: make_receipt())
    assert outcome.replayed is False
    assert outcome.receipt_no == "回执号-001"
    assert service.store.count() == 1
