"""本机存储：字段态 / 整单态 / 逐字段审计行 / 本地快照 四张表 + 状态迁移记录表。

病案首页填完之后，质控岗与内审追问的从来不是「填了没有」，而是
**「这一栏为什么填成这个」**。这个问题只有一处能回答：落库的审计行。

因此本模块是审计链的最后一环，也是唯一一处把「这一栏的来路」钉死的地方：

.. code-block:: text

    ┌──────────────┐   字段态    ┌────────────────┐
    │ 字段态记录    │ ─────────▶ │ field_state    │  这一栏现在在哪一态
    │ (FieldRecord) │            └────────────────┘
    │              │   整单态    ┌────────────────┐
    │ 整单态记录    │ ─────────▶ │ order_state    │  这一单走到哪一步
    │ (OrderRecord)│            └────────────────┘
    │              │   审计行    ┌────────────────┐
    │ 审计行        │ ─────────▶ │ audit_row      │  这一栏凭什么填成这个
    │ (AuditRow)   │            └────────────────┘
    │              │   快照      ┌────────────────┐
    │ 本地快照      │ ─────────▶ │ case_snapshot  │  这一单当时看到的原文
    └──────────────┘            └────────────────┘
             状态迁移记录 ───────▶ state_transition  谁在什么时候把状态推到哪一步

库文件与绑定库、幂等台账**共用同一个 SQLite 文件**（``CF_HOME/frontpage.sqlite3``，
默认 ``~/.frontpage_fill/frontpage.sqlite3``），表名各不相干 —— 一台编码机上的
作业台账是一个整体，不该散成三个文件互相引用。

三条纪律贯穿本模块：

1. **落库必须带住院号**。没有权威主键的行不许进库（E1403）：没有住院号的
   审计行查不回去，等于没记。
2. **写入幂等**。同一行审计行重复落库不会变成两行（按内容摘要去重）——
   「保存一次」被点了两遍，或程序重跑了一遍，台账上不能凭空多出一栏。
3. **回放两步可达**。任一字段可在**两步**之内回到「出自哪份文书哪一句」：
   第 1 步 ``list_fields(住院号)`` 列出这一单的栏，第 2 步
   ``replay_field(住院号, 字段名)`` 给出出处文书、定位、原文句与确认人。
   质控岗、内审与信息科问的就是这一句，不该需要翻库文件才能回答。

落库与状态迁移在此完成，**导出**（审计行 CSV / 填报表 xlsx / 轨迹 JSON）在
``audit/ledger.py`` 与任务 43；**真正把首页写回平台**在 ``outbound/mpi_submit.py``
（任务 40）。本模块只管「记下来」，不碰任何对外接口。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional, Sequence

from ..audit.ledger import AUDIT_ROW_FIELDS
from ..errors import ErrorCode, StoreError
from ..state.entity_binding import default_db_path

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注，运行期不引入，避免循环依赖
    from ..state.base import StateTransitionRecord
    from ..state.field_state import FieldRecord
    from ..state.order_state import OrderRecord

# —— 表名（与绑定表 / 待办表 / 幂等表互不重叠）——
FIELD_STATE_TABLE = "field_state"
ORDER_STATE_TABLE = "order_state"
AUDIT_TABLE = "audit_row"
SNAPSHOT_TABLE = "case_snapshot"
TRANSITION_TABLE = "state_transition"

#: 本模块管的五张表（顺序固定，计数与自检按此顺序报）。
STORE_TABLES: tuple[str, ...] = (
    FIELD_STATE_TABLE,
    ORDER_STATE_TABLE,
    AUDIT_TABLE,
    SNAPSHOT_TABLE,
    TRANSITION_TABLE,
)

#: 回放两步：第 1 步列栏，第 2 步给出处。
REPLAY_STEPS = 2

#: 审计行的英文列名（落库口径）由 ``audit.ledger`` 持有 —— 「行」只有一份定义，
#: 台账、导出、库里三处共用同一个字段序，避免长得不一样。
#: 界面与导出用中文列名（``audit.ledger.AUDIT_COLUMNS``），库里存英文键 ——
#: 一份台账要能被 SQL 直接查，才谈得上「按字段回放」。


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row_digest(payload: Mapping[str, Any]) -> str:
    """审计行内容摘要（写入去重用）。"""
    blob = json.dumps(
        {key: str(payload.get(key, "")) for key in AUDIT_ROW_FIELDS},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FieldReplay:
    """一栏的回放结果：这一栏凭什么填成这个。

    ``history`` 是这一栏的**全部**审计行（改写前后各一行），因此回放出来的不只是
    「现在是什么」，还有「中途改过没有、谁改的、为什么改」。
    """

    field_name: str
    status: str = ""
    failure_kind: str = ""
    action: str = ""
    candidate_value: str = ""
    field_value: str = ""
    source_doc: str = ""
    source_locator: str = ""
    quote: str = ""
    basis: str = ""
    model_call_id: str = ""
    confirmed_by: str = ""
    confirmed_at: str = ""
    change_reason: str = ""
    steps: int = REPLAY_STEPS
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "字段名": self.field_name,
            "取值状态": self.status,
            "失败类型": self.failure_kind,
            "动作": self.action,
            "候选值": self.candidate_value,
            "最终值": self.field_value,
            "出处文书": self.source_doc,
            "出处定位": self.source_locator,
            "原文句": self.quote,
            "依据": self.basis,
            "模型调用": self.model_call_id,
            "确认人": self.confirmed_by,
            "确认时间": self.confirmed_at,
            "变更原因": self.change_reason,
            "回放步数": self.steps,
            "该栏审计行": list(self.history),
        }


class FrontPageStore:
    """本机作业台账（SQLite）。

    用法::

        store = FrontPageStore()                       # 库路径取自 CF_HOME
        store.save_field_state(record, inpatient_no=...)
        store.save_audit_row(row, inpatient_no=...)
        replay = store.replay_field(住院号, "主要诊断")  # ← 回到「哪份文书哪一句」
    """

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else default_db_path()

    # —— 连接与表结构 ——

    def connect(self) -> sqlite3.Connection:
        """打开库并确保五张表与索引就位。"""
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        except (OSError, sqlite3.Error) as exc:
            raise StoreError(
                f"本机台账库打不开（{self.db_path}）：{exc}。"
                "台账落不了库，这一栏的来路就查不回去了；"
                "请确认 CF_HOME 指向的目录可写、磁盘有空间。",
                code=ErrorCode.STORE_DB_UNAVAILABLE,
                db_path=str(self.db_path),
                cause=str(exc),
            ) from exc
        conn.row_factory = sqlite3.Row
        try:
            self._ensure_schema(conn)
        except sqlite3.Error as exc:
            conn.close()
            raise StoreError(
                f"本机台账库表结构非法（{self.db_path}）：{exc}。"
                "库可能被手工改过或版本升级后缺列；请让信息科核对该文件后再继续。",
                code=ErrorCode.STORE_SCHEMA_INVALID,
                db_path=str(self.db_path),
                cause=str(exc),
            ) from exc
        return conn

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        """建表建索引。

        五张表各自记一件事，互不覆盖：

        - ``field_state`` —— 一栏现在在哪一态（字段态迁移机的落点）；
        - ``order_state`` —— 一单走到哪一步（整单态迁移机的落点）；
        - ``audit_row`` —— 一栏凭什么填成这个（逐字段审计行）；
        - ``case_snapshot`` —— 一单当时看到的原文与结构化来源（本地快照）；
        - ``state_transition`` —— 谁在什么时候把状态推到了哪一步。
        """
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {FIELD_STATE_TABLE} (
                inpatient_no TEXT    NOT NULL,
                case_no      TEXT    NOT NULL DEFAULT '',
                field_name   TEXT    NOT NULL,
                state        TEXT    NOT NULL DEFAULT '',
                value        TEXT,
                status       TEXT    NOT NULL DEFAULT '',
                reason       TEXT    NOT NULL DEFAULT '',
                confirmed_by TEXT    NOT NULL DEFAULT '',
                confirmed_at TEXT    NOT NULL DEFAULT '',
                evidence_ref TEXT    NOT NULL DEFAULT '',
                updated_at   TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (inpatient_no, field_name)
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {ORDER_STATE_TABLE} (
                inpatient_no     TEXT    NOT NULL PRIMARY KEY,
                case_no          TEXT    NOT NULL DEFAULT '',
                submit_version   INTEGER NOT NULL DEFAULT 1,
                order_state      TEXT    NOT NULL DEFAULT '',
                receipt_no       TEXT    NOT NULL DEFAULT '',
                error_code       TEXT    NOT NULL DEFAULT '',
                confirmed_fields INTEGER NOT NULL DEFAULT 0,
                pending_fields   INTEGER NOT NULL DEFAULT 0,
                note             TEXT    NOT NULL DEFAULT '',
                updated_at       TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {AUDIT_TABLE} (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                inpatient_no    TEXT    NOT NULL,
                case_no         TEXT    NOT NULL DEFAULT '',
                field_name      TEXT    NOT NULL,
                status          TEXT    NOT NULL DEFAULT '',
                failure_kind    TEXT    NOT NULL DEFAULT '',
                action          TEXT    NOT NULL DEFAULT '',
                candidate_value TEXT    NOT NULL DEFAULT '',
                field_value     TEXT    NOT NULL DEFAULT '',
                source_doc      TEXT    NOT NULL DEFAULT '',
                source_locator  TEXT    NOT NULL DEFAULT '',
                quote           TEXT    NOT NULL DEFAULT '',
                basis           TEXT    NOT NULL DEFAULT '',
                model_call_id   TEXT    NOT NULL DEFAULT '',
                confirmed_by    TEXT    NOT NULL DEFAULT '',
                confirmed_at    TEXT    NOT NULL DEFAULT '',
                change_reason   TEXT    NOT NULL DEFAULT '',
                row_hash        TEXT    NOT NULL DEFAULT '',
                created_at      TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {SNAPSHOT_TABLE} (
                inpatient_no   TEXT    NOT NULL,
                submit_version INTEGER NOT NULL DEFAULT 1,
                case_no        TEXT    NOT NULL DEFAULT '',
                snapshot_json  TEXT    NOT NULL DEFAULT '{{}}',
                updated_at     TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (inpatient_no, submit_version)
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {TRANSITION_TABLE} (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                scope        TEXT    NOT NULL,
                entity       TEXT    NOT NULL,
                inpatient_no TEXT    NOT NULL DEFAULT '',
                from_state   TEXT    NOT NULL DEFAULT '',
                to_state     TEXT    NOT NULL DEFAULT '',
                reason       TEXT    NOT NULL DEFAULT '',
                actor        TEXT    NOT NULL DEFAULT '',
                at           TEXT    NOT NULL DEFAULT '',
                recorded_at  TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        # —— 索引：住院号 / 病案号 / 字段名 ——
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{FIELD_STATE_TABLE}_inpatient "
            f"ON {FIELD_STATE_TABLE}(inpatient_no)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{FIELD_STATE_TABLE}_case_no "
            f"ON {FIELD_STATE_TABLE}(case_no)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{FIELD_STATE_TABLE}_field_name "
            f"ON {FIELD_STATE_TABLE}(field_name)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{ORDER_STATE_TABLE}_case_no "
            f"ON {ORDER_STATE_TABLE}(case_no)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{AUDIT_TABLE}_inpatient "
            f"ON {AUDIT_TABLE}(inpatient_no)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{AUDIT_TABLE}_field "
            f"ON {AUDIT_TABLE}(inpatient_no, field_name)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{AUDIT_TABLE}_case_no "
            f"ON {AUDIT_TABLE}(case_no)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{AUDIT_TABLE}_field_name "
            f"ON {AUDIT_TABLE}(field_name)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{TRANSITION_TABLE}_inpatient "
            f"ON {TRANSITION_TABLE}(inpatient_no, entity)"
        )
        conn.commit()

    # —— 内部工具 ——

    @staticmethod
    def _require_identity(inpatient_no: str, *, what: str) -> str:
        """落库必须带住院号。"""
        no = str(inpatient_no or "").strip()
        if not no:
            raise StoreError(
                f"{what}落库缺住院号：没有住院号就没有权威主键，这一行查不回去，"
                "等于没记。请先完成住院号 ↔ 病案号绑定。",
                code=ErrorCode.STORE_IDENTITY_MISSING,
                what=what,
            )
        return no

    @staticmethod
    def _enum_value(value: Any) -> str:
        """枚举取 ``.value``，普通对象取 ``str``。"""
        if value is None:
            return ""
        return str(getattr(value, "value", value))

    # —— 写：字段态 ——

    def save_field_state(
        self,
        record: "FieldRecord",
        *,
        inpatient_no: str,
        case_no: str = "",
        now: Optional[str] = None,
    ) -> None:
        """落一栏的字段态（同一栏重复落库覆盖为最新态）。"""
        no = self._require_identity(inpatient_no, what="字段态")
        stamp = now or _now()
        conn = self.connect()
        try:
            conn.execute(
                f"""
                INSERT OR REPLACE INTO {FIELD_STATE_TABLE}
                    (inpatient_no, case_no, field_name, state, value, status, reason,
                     confirmed_by, confirmed_at, evidence_ref, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    no,
                    case_no,
                    str(getattr(record, "field_name", "")),
                    self._enum_value(getattr(record, "state", "")),
                    getattr(record, "value", None),
                    self._enum_value(getattr(record, "status", "")),
                    str(getattr(record, "reason", "") or ""),
                    str(getattr(record, "confirmed_by", "") or ""),
                    str(getattr(record, "confirmed_at", "") or ""),
                    str(getattr(record, "evidence_ref", "") or ""),
                    stamp,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    # —— 写：整单态 ——

    def save_order_state(
        self,
        record: "OrderRecord",
        *,
        case_no: str = "",
        now: Optional[str] = None,
    ) -> None:
        """落一单的整单态。"""
        no = self._require_identity(
            str(getattr(record, "inpatient_no", "") or ""), what="整单态"
        )
        stamp = now or _now()
        conn = self.connect()
        try:
            conn.execute(
                f"""
                INSERT OR REPLACE INTO {ORDER_STATE_TABLE}
                    (inpatient_no, case_no, submit_version, order_state, receipt_no,
                     error_code, confirmed_fields, pending_fields, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    no,
                    case_no,
                    int(getattr(record, "submit_version", 1) or 1),
                    self._enum_value(getattr(record, "state", "")),
                    str(getattr(record, "receipt_no", "") or ""),
                    str(getattr(record, "error_code", "") or ""),
                    int(getattr(record, "confirmed_fields", 0) or 0),
                    int(getattr(record, "pending_fields", 0) or 0),
                    str(getattr(record, "note", "") or ""),
                    stamp,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    # —— 写：审计行 ——

    def save_audit_row(
        self,
        row: Mapping[str, Any],
        *,
        inpatient_no: str,
        case_no: str = "",
        now: Optional[str] = None,
    ) -> int:
        """落一行逐字段审计行，返回该行 id。

        **写入幂等**：内容摘要相同的行不重复插（返回既有 id）。「保存」被点了
        两遍、或程序重跑了一遍，台账上都只该有一行 —— 否则「这一栏被确认了
        两次」会被算成两件事，审计行数与界面显示的栏数对不上。
        """
        no = self._require_identity(inpatient_no, what="审计行")
        stamp = now or _now()
        digest = _row_digest(row)
        conn = self.connect()
        try:
            existing = conn.execute(
                f"SELECT id FROM {AUDIT_TABLE} "
                "WHERE inpatient_no = ? AND row_hash = ? ORDER BY id LIMIT 1",
                (no, digest),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            cursor = conn.execute(
                f"""
                INSERT INTO {AUDIT_TABLE}
                    (inpatient_no, case_no, field_name, status, failure_kind, action,
                     candidate_value, field_value, source_doc, source_locator, quote,
                     basis, model_call_id, confirmed_by, confirmed_at, change_reason,
                     row_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    no,
                    case_no,
                    str(row.get("field_name", "")),
                    str(row.get("status", "") or ""),
                    str(row.get("failure_kind", "") or ""),
                    str(row.get("action", "") or ""),
                    str(row.get("candidate_value", "") or ""),
                    str(row.get("field_value", "") or ""),
                    str(row.get("source_doc", "") or ""),
                    str(row.get("source_locator", "") or ""),
                    str(row.get("quote", "") or ""),
                    str(row.get("basis", "") or ""),
                    str(row.get("model_call_id", "") or ""),
                    str(row.get("confirmed_by", "") or ""),
                    str(row.get("confirmed_at", "") or ""),
                    str(row.get("change_reason", "") or ""),
                    digest,
                    stamp,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)
        finally:
            conn.close()

    def save_audit_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        inpatient_no: str,
        case_no: str = "",
        now: Optional[str] = None,
    ) -> int:
        """批量落审计行，返回**新增**行数（重复行不计）。"""
        no = self._require_identity(inpatient_no, what="审计行")
        stamp = now or _now()
        payloads = list(rows)
        conn = self.connect()
        try:
            before = int(
                conn.execute(
                    f"SELECT COUNT(*) AS n FROM {AUDIT_TABLE} WHERE inpatient_no = ?", (no,)
                ).fetchone()["n"]
            )
            for payload in payloads:
                digest = _row_digest(payload)
                existing = conn.execute(
                    f"SELECT id FROM {AUDIT_TABLE} "
                    "WHERE inpatient_no = ? AND row_hash = ? ORDER BY id LIMIT 1",
                    (no, digest),
                ).fetchone()
                if existing is not None:
                    continue
                conn.execute(
                    f"""
                    INSERT INTO {AUDIT_TABLE}
                        (inpatient_no, case_no, field_name, status, failure_kind, action,
                         candidate_value, field_value, source_doc, source_locator, quote,
                         basis, model_call_id, confirmed_by, confirmed_at, change_reason,
                         row_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        no,
                        case_no,
                        str(payload.get("field_name", "")),
                        str(payload.get("status", "") or ""),
                        str(payload.get("failure_kind", "") or ""),
                        str(payload.get("action", "") or ""),
                        str(payload.get("candidate_value", "") or ""),
                        str(payload.get("field_value", "") or ""),
                        str(payload.get("source_doc", "") or ""),
                        str(payload.get("source_locator", "") or ""),
                        str(payload.get("quote", "") or ""),
                        str(payload.get("basis", "") or ""),
                        str(payload.get("model_call_id", "") or ""),
                        str(payload.get("confirmed_by", "") or ""),
                        str(payload.get("confirmed_at", "") or ""),
                        str(payload.get("change_reason", "") or ""),
                        digest,
                        stamp,
                    ),
                )
            conn.commit()
            after = int(
                conn.execute(
                    f"SELECT COUNT(*) AS n FROM {AUDIT_TABLE} WHERE inpatient_no = ?", (no,)
                ).fetchone()["n"]
            )
        finally:
            conn.close()
        return after - before

    # —— 写：状态迁移记录 ——

    def record_transition(
        self,
        record: "StateTransitionRecord",
        *,
        inpatient_no: str = "",
        now: Optional[str] = None,
    ) -> int:
        """落一条状态迁移留痕，返回该行 id。

        迁移记录**不带住院号也可以落**（字段态迁移机单独跑时可能还没有住院号），
        但带了住院号时就能按住院号回放「这一单的状态是怎么一步步走过来的」。
        """
        stamp = now or _now()
        conn = self.connect()
        try:
            cursor = conn.execute(
                f"""
                INSERT INTO {TRANSITION_TABLE}
                    (scope, entity, inpatient_no, from_state, to_state, reason, actor, at, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(getattr(record, "scope", "") or ""),
                    str(getattr(record, "entity", "") or ""),
                    str(inpatient_no or "").strip(),
                    str(getattr(record, "from_state", "") or ""),
                    str(getattr(record, "to_state", "") or ""),
                    str(getattr(record, "reason", "") or ""),
                    str(getattr(record, "actor", "") or ""),
                    str(getattr(record, "at", "") or ""),
                    stamp,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)
        finally:
            conn.close()

    def record_transitions(
        self,
        records: Sequence["StateTransitionRecord"],
        *,
        inpatient_no: str = "",
        now: Optional[str] = None,
    ) -> int:
        """批量落状态迁移留痕，返回落库条数。"""
        count = 0
        for record in records:
            self.record_transition(record, inpatient_no=inpatient_no, now=now)
            count += 1
        return count

    # —— 写：本地快照 ——

    def save_snapshot(
        self,
        snapshot: Mapping[str, Any],
        *,
        inpatient_no: str,
        case_no: str = "",
        submit_version: int = 1,
        now: Optional[str] = None,
    ) -> None:
        """落一份本地快照（这一单当时看到的原文与结构化来源）。

        快照的意义是「事后还能对着原文核」：首页提交后原文被改写时，
        快照里留着当时那一版，光靠审计行的锚点对不上新原文。
        """
        no = self._require_identity(inpatient_no, what="本地快照")
        stamp = now or _now()
        blob = json.dumps(dict(snapshot), ensure_ascii=False, default=str)
        conn = self.connect()
        try:
            conn.execute(
                f"""
                INSERT OR REPLACE INTO {SNAPSHOT_TABLE}
                    (inpatient_no, submit_version, case_no, snapshot_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (no, int(submit_version), case_no, blob, stamp),
            )
            conn.commit()
        finally:
            conn.close()

    # —— 读：字段态 ——

    def list_fields(self, inpatient_no: str) -> list[dict[str, Any]]:
        """第 1 步：列出这一单有哪些栏（字段名 / 状态 / 最终值 / 出处定位）。

        只有审计行、还没落字段态的栏也会列出来 —— 台账上看得见的栏就是这一单的栏。
        这类栏的取值状态与确认人取自**该栏最后一条审计行**（它就是这一栏的终态），
        与字段态表的说法一致，不另立一套口径。
        """
        no = str(inpatient_no or "").strip()
        if not no:
            return []
        conn = self.connect()
        try:
            rows = conn.execute(
                f"""
                SELECT * FROM {FIELD_STATE_TABLE}
                 WHERE inpatient_no = ?
                 ORDER BY field_name
                """,
                (no,),
            ).fetchall()
            latest_audit = conn.execute(
                f"""
                SELECT field_name, status, failure_kind, action, candidate_value,
                       field_value, source_doc, source_locator, quote,
                       confirmed_by, confirmed_at
                  FROM {AUDIT_TABLE} a
                 WHERE inpatient_no = ?
                   AND id = (
                        SELECT MAX(id) FROM {AUDIT_TABLE} b
                         WHERE b.inpatient_no = a.inpatient_no
                           AND b.field_name = a.field_name
                     )
                """,
                (no,),
            ).fetchall()
        finally:
            conn.close()

        fields: list[dict[str, Any]] = [
            {
                "字段名": str(row["field_name"]),
                "字段态": str(row["state"] or ""),
                "取值状态": str(row["status"] or ""),
                "最终值": row["value"] if row["value"] is not None else "",
                "确认人": str(row["confirmed_by"] or ""),
                "确认时间": str(row["confirmed_at"] or ""),
                "出处定位": str(row["evidence_ref"] or ""),
                "病案号": str(row["case_no"] or ""),
            }
            for row in rows
        ]
        known = {item["字段名"] for item in fields}
        for row in latest_audit:
            name = str(row["field_name"])
            if name in known:
                continue
            fields.append(
                {
                    "字段名": name,
                    "字段态": "",
                    "取值状态": str(row["status"] or ""),
                    "最终值": str(row["field_value"] or ""),
                    "确认人": str(row["confirmed_by"] or ""),
                    "确认时间": str(row["confirmed_at"] or ""),
                    "出处定位": str(row["source_locator"] or ""),
                    "病案号": "",
                }
            )
        fields.sort(key=lambda item: item["字段名"])
        return fields

    def field_state(self, inpatient_no: str, field_name: str) -> Optional[dict[str, Any]]:
        """查一栏的字段态。"""
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {FIELD_STATE_TABLE} WHERE inpatient_no = ? AND field_name = ?",
                (str(inpatient_no).strip(), str(field_name).strip()),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "字段名": str(row["field_name"]),
            "字段态": str(row["state"] or ""),
            "取值状态": str(row["status"] or ""),
            "最终值": row["value"] if row["value"] is not None else "",
            "原因": str(row["reason"] or ""),
            "确认人": str(row["confirmed_by"] or ""),
            "确认时间": str(row["confirmed_at"] or ""),
            "出处定位": str(row["evidence_ref"] or ""),
            "病案号": str(row["case_no"] or ""),
            "更新时间": str(row["updated_at"] or ""),
        }

    # —— 读：整单态 ——

    def order_state(self, inpatient_no: str) -> Optional[dict[str, Any]]:
        """查一单的整单态。"""
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {ORDER_STATE_TABLE} WHERE inpatient_no = ?",
                (str(inpatient_no).strip(),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "住院号": str(row["inpatient_no"]),
            "病案号": str(row["case_no"] or ""),
            "提交版本": int(row["submit_version"] or 1),
            "整单态": str(row["order_state"] or ""),
            "回执号": str(row["receipt_no"] or ""),
            "错误码": str(row["error_code"] or ""),
            "已确认栏数": int(row["confirmed_fields"] or 0),
            "未确认栏数": int(row["pending_fields"] or 0),
            "备注": str(row["note"] or ""),
            "更新时间": str(row["updated_at"] or ""),
        }

    # —— 读：审计行与回放 ——

    def audit_rows(
        self,
        inpatient_no: str,
        field_name: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """读审计行（可按字段名过滤，走 (住院号, 字段名) 复合索引）。"""
        no = str(inpatient_no or "").strip()
        if not no:
            return []
        conn = self.connect()
        try:
            if field_name:
                rows = conn.execute(
                    f"SELECT * FROM {AUDIT_TABLE} WHERE inpatient_no = ? AND field_name = ? ORDER BY id",
                    (no, str(field_name).strip()),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM {AUDIT_TABLE} WHERE inpatient_no = ? ORDER BY id",
                    (no,),
                ).fetchall()
        finally:
            conn.close()
        return [self._audit_row_dict(row) for row in rows]

    @staticmethod
    def _audit_row_dict(row: sqlite3.Row) -> dict[str, Any]:
        data: dict[str, Any] = {"id": int(row["id"])}
        for key in AUDIT_ROW_FIELDS:
            data[key] = str(row[key] or "")
        data["created_at"] = str(row["created_at"] or "")
        return data

    def replay_field(
        self,
        inpatient_no: str,
        field_name: str,
    ) -> Optional[FieldReplay]:
        """第 2 步：回放一栏 —— 回到「出自哪份文书哪一句」。

        返回该栏**最后一条**审计行（这一栏现在的样子）与它的全部历史
        （改写前后各一行）。这一栏还没有审计行时返回 ``None``（而不是编一条）。
        """
        rows = self.audit_rows(inpatient_no, field_name)
        if not rows:
            return None
        last = rows[-1]
        return FieldReplay(
            field_name=str(last.get("field_name", "")),
            status=str(last.get("status", "")),
            failure_kind=str(last.get("failure_kind", "")),
            action=str(last.get("action", "")),
            candidate_value=str(last.get("candidate_value", "")),
            field_value=str(last.get("field_value", "")),
            source_doc=str(last.get("source_doc", "")),
            source_locator=str(last.get("source_locator", "")),
            quote=str(last.get("quote", "")),
            basis=str(last.get("basis", "")),
            model_call_id=str(last.get("model_call_id", "")),
            confirmed_by=str(last.get("confirmed_by", "")),
            confirmed_at=str(last.get("confirmed_at", "")),
            change_reason=str(last.get("change_reason", "")),
            steps=REPLAY_STEPS,
            history=rows,
        )

    # —— 读：状态迁移与快照 ——

    def transitions(
        self,
        inpatient_no: str = "",
        scope: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """读状态迁移留痕（可按住院号 / 作用域过滤）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if inpatient_no:
            clauses.append("inpatient_no = ?")
            params.append(str(inpatient_no).strip())
        if scope:
            clauses.append("scope = ?")
            params.append(str(scope))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self.connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM {TRANSITION_TABLE}{where} ORDER BY id", params
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "id": int(row["id"]),
                "scope": str(row["scope"] or ""),
                "entity": str(row["entity"] or ""),
                "住院号": str(row["inpatient_no"] or ""),
                "from_state": str(row["from_state"] or ""),
                "to_state": str(row["to_state"] or ""),
                "reason": str(row["reason"] or ""),
                "actor": str(row["actor"] or ""),
                "at": str(row["at"] or ""),
            }
            for row in rows
        ]

    def load_snapshot(
        self,
        inpatient_no: str,
        submit_version: int = 1,
    ) -> Optional[dict[str, Any]]:
        """读回一份本地快照。"""
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {SNAPSHOT_TABLE} WHERE inpatient_no = ? AND submit_version = ?",
                (str(inpatient_no).strip(), int(submit_version)),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["snapshot_json"] or "{}"))
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {"value": payload}
        payload.setdefault("住院号", str(row["inpatient_no"]))
        payload.setdefault("病案号", str(row["case_no"] or ""))
        payload.setdefault("提交版本", int(row["submit_version"] or 1))
        payload.setdefault("更新时间", str(row["updated_at"] or ""))
        return payload

    # —— 计数 ——

    def counts(self) -> dict[str, int]:
        """五张表各有多少行（自检与测试用）。"""
        conn = self.connect()
        try:
            result: dict[str, int] = {}
            for table in STORE_TABLES:
                row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                result[table] = int(row["n"])
        finally:
            conn.close()
        return result

    def index_names(self) -> list[str]:
        """本模块建的索引名（自检用：住院号 / 病案号 / 字段名索引都在不在）。"""
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY name"
            ).fetchall()
        finally:
            conn.close()
        return [str(row["name"]) for row in rows]


__all__ = [
    "AUDIT_ROW_FIELDS",
    "AUDIT_TABLE",
    "FIELD_STATE_TABLE",
    "ORDER_STATE_TABLE",
    "REPLAY_STEPS",
    "SNAPSHOT_TABLE",
    "STORE_TABLES",
    "TRANSITION_TABLE",
    "FieldReplay",
    "FrontPageStore",
]
