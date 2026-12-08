"""SQLite 存储与逐字段审计行的验收用例。

本任务锁住六条不变量：

1. **五张表就位** —— 字段态 / 整单态 / 审计行 / 本地快照 + 状态迁移记录，
   表名与绑定库、幂等台账互不重叠。
2. **库路径由 CF_HOME 指定** —— 默认 ``CF_HOME/frontpage.sqlite3``，
   落点不随当前工作目录漂移。
3. **落库必带住院号** —— 没有权威主键的行不许进库（E1403）。
4. **任一字段 2 步内回放到出处** —— 第 1 步列栏、第 2 步给出处文书与原文句；
   这一条是质控岗与内审真正会用的那一条。
5. **审计行 CSV 导出字段齐全** —— 14 列齐全，含确认人 / 确认时间 / 变更原因。
6. **状态迁移全落库** —— 字段态与整单态的每一次迁移都留下一行痕。

另钉两条工程纪律：**写入幂等**（同一行落两遍库里仍是一行）与
**索引确实建在住院号 / 病案号 / 字段名上**（回放靠索引，不靠全表扫）。
"""

from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator  # noqa: E402
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.audit.ledger import (  # noqa: E402
    AUDIT_COLUMNS,
    AUDIT_ROW_FIELDS,
    AuditLedger,
    AuditRow,
)
from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate  # noqa: E402
from frontpage_fill.errors import ErrorCode, StoreError  # noqa: E402
from frontpage_fill.models import FieldState  # noqa: E402
from frontpage_fill.state.field_state import (  # noqa: E402
    FieldRecord,
    FieldStateMachine,
)
from frontpage_fill.state.order_state import (  # noqa: E402
    OrderRecord,
    OrderStateMachine,
)
from frontpage_fill.store.sqlite import (  # noqa: E402
    AUDIT_TABLE,
    FIELD_STATE_TABLE,
    ORDER_STATE_TABLE,
    REPLAY_STEPS,
    SNAPSHOT_TABLE,
    STORE_TABLES,
    TRANSITION_TABLE,
    FrontPageStore,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"
INPATIENT_NO = "住院号示例-001"
CASE_NO = "病案号示例-001"


# ------------------------------------------------------------------ 夹具

@pytest.fixture()
def store(tmp_path: Path) -> FrontPageStore:
    return FrontPageStore(db_path=tmp_path / "frontpage.sqlite3")


@pytest.fixture(scope="module")
def candidates():
    """编排产出的真实候选（含出处锚点）。"""
    package = load_case_pack(FIXTURE_DIR)
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    return orchestrator.run(package).candidates


@pytest.fixture()
def confirmed_ledger(candidates) -> AuditLedger:
    """真实确认动作留下的审计台账（含确认人与确认时间）。"""
    gate = ConfirmationGate()
    gate.load(candidates)
    gate.confirm(
        "主要诊断",
        ConfirmationChoice.ADOPT,
        confirmed_by="李编码员",
        confirmed_at="2026-12-07 09:12",
    )
    return gate.audit


# ------------------------------------------------------------------ 表结构与路径

def test_store_creates_five_tables(store: FrontPageStore):
    """五张表就位，且表名与绑定库 / 幂等台账不重叠。"""
    conn = store.connect()
    try:
        names = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        conn.close()
    for table in STORE_TABLES:
        assert table in names, f"缺表 {table}"
    assert names.isdisjoint({"entity_binding", "entity_pending", "idempotency_record"})


def test_indexes_cover_inpatient_case_and_field(store: FrontPageStore):
    """住院号 / 病案号 / 字段名三个索引都建了（回放靠索引，不靠全表扫）。"""
    store.save_audit_row(
        AuditRow(field_name="主要诊断", field_value="x").to_record(),
        inpatient_no=INPATIENT_NO,
        case_no=CASE_NO,
    )
    indexes = store.index_names()
    assert f"idx_{AUDIT_TABLE}_inpatient" in indexes
    assert f"idx_{AUDIT_TABLE}_case_no" in indexes
    assert f"idx_{AUDIT_TABLE}_field_name" in indexes
    assert f"idx_{FIELD_STATE_TABLE}_inpatient" in indexes
    assert f"idx_{FIELD_STATE_TABLE}_case_no" in indexes
    assert f"idx_{FIELD_STATE_TABLE}_field_name" in indexes

    conn = store.connect()
    try:
        plan = [
            str(row["detail"])
            for row in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT * FROM {AUDIT_TABLE} "
                "WHERE inpatient_no = ? AND field_name = ?",
                (INPATIENT_NO, "主要诊断"),
            ).fetchall()
        ]
    finally:
        conn.close()
    assert any(f"idx_{AUDIT_TABLE}_field" in item for item in plan), plan


def test_db_path_follows_cf_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """库路径由 CF_HOME 指定，不随当前工作目录漂移。"""
    monkeypatch.setenv("CF_HOME", str(tmp_path / "编码机A"))
    store = FrontPageStore()
    assert store.db_path == tmp_path / "编码机A" / "frontpage.sqlite3"
    store.save_audit_row(
        AuditRow(field_name="主要诊断", field_value="x").to_record(),
        inpatient_no=INPATIENT_NO,
    )
    assert store.db_path.exists()


def test_audit_row_without_inpatient_no_is_rejected(store: FrontPageStore):
    """落库缺住院号 → 显式报错 E1403（没有主键的行查不回去，等于没记）。"""
    with pytest.raises(StoreError) as excinfo:
        store.save_audit_row(
            AuditRow(field_name="主要诊断", field_value="x").to_record(),
            inpatient_no="",
        )
    assert excinfo.value.code is ErrorCode.STORE_IDENTITY_MISSING


def test_unwritable_db_path_reports_store_error(tmp_path: Path):
    """库打不开 → 显式报错 E1401，不静默跳过（跳过等于这一栏的来路没被记下）。"""
    broken = FrontPageStore(db_path=tmp_path / "不是目录" / "frontpage.sqlite3")
    (tmp_path / "不是目录").write_text("我是一个文件，不是目录", encoding="utf-8")
    with pytest.raises(StoreError) as excinfo:
        broken.connect()
    assert excinfo.value.code is ErrorCode.STORE_DB_UNAVAILABLE


# ------------------------------------------------------------------ 字段态 / 整单态

def test_field_and_order_state_round_trip(store: FrontPageStore):
    """字段态与整单态落库后可原样读回。"""
    machine = FieldStateMachine(FieldRecord(field_name="主要诊断"))
    machine.transition(FieldState.CANDIDATE, value="急性化脓性阑尾炎（穿孔性）")
    machine.transition(
        FieldState.CONFIRMED,
        confirmed_by="李编码员",
        confirmed_at="2026-12-07 09:12",
    )
    store.save_field_state(
        machine.record, inpatient_no=INPATIENT_NO, case_no=CASE_NO
    )

    order = OrderStateMachine(OrderRecord(inpatient_no=INPATIENT_NO))
    order.transition("extracting")
    order.transition("candidates_ready")
    store.save_order_state(order.record, case_no=CASE_NO)

    field = store.field_state(INPATIENT_NO, "主要诊断")
    assert field is not None
    assert field["字段态"] == "confirmed"
    assert field["最终值"] == "急性化脓性阑尾炎（穿孔性）"
    assert field["确认人"] == "李编码员"

    order_row = store.order_state(INPATIENT_NO)
    assert order_row is not None
    assert order_row["整单态"] == "candidates_ready"
    assert order_row["病案号"] == CASE_NO


def test_state_transitions_all_persisted(store: FrontPageStore):
    """字段态与整单态的每一次迁移都留下一行痕。"""
    machine = FieldStateMachine(FieldRecord(field_name="主要诊断"))
    machine.transition(FieldState.CANDIDATE, value="急性化脓性阑尾炎（穿孔性）")
    machine.transition(
        FieldState.CONFIRMED,
        confirmed_by="李编码员",
        confirmed_at="2026-12-07 09:12",
    )
    order = OrderStateMachine(OrderRecord(inpatient_no=INPATIENT_NO))
    order.transition("extracting")
    order.transition("candidates_ready")

    store.record_transitions(
        machine.history, inpatient_no=INPATIENT_NO
    )
    store.record_transitions(order.history, inpatient_no=INPATIENT_NO)

    rows = store.transitions(INPATIENT_NO)
    assert len(rows) == len(machine.history) + len(order.history) == 4
    field_rows = store.transitions(INPATIENT_NO, scope="field")
    assert [row["to_state"] for row in field_rows] == ["candidate", "confirmed"]
    assert all(row["住院号"] == INPATIENT_NO for row in rows)


# ------------------------------------------------------------------ 逐字段审计行

def test_confirmed_ledger_persists_to_store(store: FrontPageStore, confirmed_ledger: AuditLedger):
    """确认动作留下的审计行落进库里，逐字段齐全。"""
    added = confirmed_ledger.persist(
        store, inpatient_no=INPATIENT_NO, case_no=CASE_NO
    )
    assert added == 1
    rows = store.audit_rows(INPATIENT_NO)
    assert len(rows) == 1
    row = rows[0]
    assert row["field_name"] == "主要诊断"
    assert row["confirmed_by"] == "李编码员"
    assert row["confirmed_at"] == "2026-12-07 09:12"
    assert row["source_doc"]
    assert row["quote"]


def test_persist_is_idempotent(store: FrontPageStore, confirmed_ledger: AuditLedger):
    """写入幂等：同一行落两遍，库里仍是一行（台账行数与栏数才对得上）。"""
    confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    again = confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    assert again == 0
    assert len(store.audit_rows(INPATIENT_NO)) == 1


def test_ledger_load_from_store_round_trip(store: FrontPageStore, confirmed_ledger: AuditLedger):
    """从库里读回的台账与内存台账逐字段相等。"""
    confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    loaded = AuditLedger.load(store, INPATIENT_NO)
    assert len(loaded) == len(confirmed_ledger)
    original = confirmed_ledger.to_dicts()[0]
    restored = loaded.to_dicts()[0]
    assert restored == original


def test_two_step_replay_to_source(store: FrontPageStore, confirmed_ledger: AuditLedger):
    """任一字段 2 步内回放到「出自哪份文书哪一句」。"""
    confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)

    # 第 1 步：这一单有哪些栏
    fields = store.list_fields(INPATIENT_NO)
    assert [item["字段名"] for item in fields] == ["主要诊断"]
    assert fields[0]["取值状态"] == "filled"
    assert fields[0]["确认人"] == "李编码员"

    # 第 2 步：这一栏的出处
    replay = store.replay_field(INPATIENT_NO, "主要诊断")
    assert replay is not None
    assert replay.source_doc, "回放必须给出出处文书"
    assert replay.quote, "回放必须给出原文句"
    assert replay.source_locator, "回放必须给出出处位置"
    assert replay.confirmed_by == "李编码员"
    assert replay.confirmed_at == "2026-12-07 09:12"
    assert replay.steps == REPLAY_STEPS == 2
    assert len(replay.history) == 1


def test_replay_without_audit_row_returns_none(store: FrontPageStore):
    """没有审计行的栏不编一条出来（返回 None）。"""
    assert store.replay_field(INPATIENT_NO, "拟接收机构名称") is None


def test_replay_anchor_matches_source_document(
    store: FrontPageStore, confirmed_ledger: AuditLedger
):
    """回放出来的原文句必须能在原文里逐字切出来（锚点可回放）。"""
    package = load_case_pack(FIXTURE_DIR)
    confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    replay = store.replay_field(INPATIENT_NO, "主要诊断")
    assert replay is not None
    doc = next(d for d in package.documents if d.doc_id.endswith("出院记录.txt"))
    matched = re.search(r"字符 (\d+)-(\d+)", replay.source_locator)
    assert matched is not None, replay.source_locator
    start, end = int(matched.group(1)), int(matched.group(2))
    assert doc.text[start:end] == replay.quote
    assert replay.quote == "急性化脓性阑尾炎（穿孔性）"


def test_audit_csv_export_has_all_columns(
    store: FrontPageStore, confirmed_ledger: AuditLedger, tmp_path: Path
):
    """审计行 CSV 导出：14 列齐全，含确认人 / 确认时间 / 变更原因。"""
    confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    loaded = AuditLedger.load(store, INPATIENT_NO)
    target = loaded.to_csv(tmp_path / "audit.csv")

    with target.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader)
        rows = list(reader)
    assert header == AUDIT_COLUMNS
    assert len(header) == 14
    assert len(rows) == 1
    record = dict(zip(header, rows[0]))
    assert record["字段名"] == "主要诊断"
    assert record["确认人"] == "李编码员"
    assert record["确认时间"] == "2026-12-07 09:12"
    assert "变更原因" in record
    assert record["取值状态"] in ("filled", "absent", "failed")


def test_audit_row_record_round_trip(confirmed_ledger: AuditLedger):
    """落库口径（英文键）与内存行一一对应，不丢字段。"""
    row = confirmed_ledger.rows()[0]
    record = row.to_record()
    assert set(record) == set(AUDIT_ROW_FIELDS)
    restored = AuditRow.from_record(record)
    assert restored.to_record() == record


# ------------------------------------------------------------------ 本地快照

def test_snapshot_round_trip(store: FrontPageStore):
    """本地快照落库后可原样读回（原文被改写时还能对着当时那一版核）。"""
    snapshot = {"文书": [{"doc_id": "出院记录.txt", "chars": 603}], "候选数": 9}
    store.save_snapshot(
        snapshot, inpatient_no=INPATIENT_NO, case_no=CASE_NO, submit_version=1
    )
    loaded = store.load_snapshot(INPATIENT_NO, 1)
    assert loaded is not None
    assert loaded["文书"] == snapshot["文书"]
    assert loaded["住院号"] == INPATIENT_NO
    assert loaded["病案号"] == CASE_NO


def test_counts_report_five_tables(store: FrontPageStore, confirmed_ledger: AuditLedger):
    """五张表各报行数（自检口径）。"""
    confirmed_ledger.persist(store, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    counts = store.counts()
    assert set(counts) == set(STORE_TABLES)
    assert counts[AUDIT_TABLE] == 1
    assert counts[FIELD_STATE_TABLE] == 0
    assert counts[ORDER_STATE_TABLE] == 0
    assert counts[SNAPSHOT_TABLE] == 0
    assert counts[TRANSITION_TABLE] == 0


def test_store_shares_db_file_with_binding_and_idempotency(tmp_path: Path):
    """台账与绑定库、幂等台账共用同一个 SQLite 文件，表名互不重叠。"""
    from frontpage_fill.state.entity_binding import BindingRecord, EntityBindingStore
    from frontpage_fill.state.idempotency import IdempotencyKey, IdempotencyStore

    db_path = tmp_path / "frontpage.sqlite3"
    store = FrontPageStore(db_path=db_path)
    binding = EntityBindingStore(db_path=db_path)
    idem = IdempotencyStore(db_path=db_path)

    binding.put(
        BindingRecord(inpatient_no=INPATIENT_NO, case_no=CASE_NO, bound_at="2026-12-07 09:00")
    )
    idem.claim(IdempotencyKey(inpatient_no=INPATIENT_NO, submit_version=1))
    store.save_audit_row(
        AuditRow(field_name="主要诊断", field_value="x").to_record(),
        inpatient_no=INPATIENT_NO,
        case_no=CASE_NO,
    )

    assert binding.get(INPATIENT_NO) is not None
    assert idem.get(INPATIENT_NO, 1) is not None
    assert len(store.audit_rows(INPATIENT_NO)) == 1

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()
    assert {"entity_binding", "idempotency_record", AUDIT_TABLE}.issubset(tables)
