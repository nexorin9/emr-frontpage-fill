"""幂等键与并发重放防护：住院号 + 提交版本。

一份住院病历的首页**只能被提交一次**。这不是「尽量小心」的事，而是编码员
真实会做的动作：平台超时、界面卡住、托盘重投、换台机器重跑 —— 同一份首页
被推两遍，第二遍要么多出一份重复首页，要么把第一份已经写坏的字段覆盖掉。

所以提交这件事必须有幂等键，而幂等键只能由两样东西组成：

* **住院号** —— 一份住院病历的权威身份（来自 HIS 住院登记，见
  ``entity_binding.py``）；
* **提交版本** —— 第几次提交。第一版首页是版本 1，编码员改过字段再提是
  版本 2。

两样合起来是一个键：**同一住院号的同一版本，平台上只应有一份首页**。

几条纪律贯穿本模块：

1. **同键重投不重发**。同键第二次提交时，本产品**不再发第二次请求**，
   而是返回首次的回执（回执号、状态、错误码逐字相同）。这正是幂等键的
   用处：重投是安全的，重发是不安全的。
2. **并发同键只落一条**。两道闸门叠着用：库表上 ``(住院号, 提交版本)``
   唯一约束兜底（同库不同进程也拦得住），同进程内再按键串行化
   （``threading.Lock``），谁先拿到键谁去提交，另一道等它落地后拿首次回执。
3. **键变更 = 换版本，不是换住院号**。改完字段重提要**走新的提交版本**，
   旧版本的历史必须留着 —— 质控岗追问「上一版首页长什么样」时要有据可查。
   因此版本号只增不减，历史记录一条都不删。
4. **拒收的键不得复用**。平台明确拒收（``rejected``）说明这一版内容不行，
   拿同一个键再撞一次只会再被拒一次；修正后必须换版本号。
5. **超时（``pending_ack``）可以重投同一个键** —— 平台侧按同一个键去重，
   重投不会产生第二份首页。这正是幂等键存在的意义。

本模块只管**本机幂等台账**（哪一版提交过、提交结果是什么），不负责真正
发请求 —— 出站 HTTP 客户端在 ``outbound/mpi_submit.py``（任务 40），状态机
在 ``state/order_state.py``。台账与状态机各管一段：台账记「这个键提交过
没有、结果是什么」，状态机记「这一单走到哪一步了」。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..errors import ErrorCode, IdempotencyConflictError, IdempotencyError
from .entity_binding import default_db_path

#: 幂等台账表名（与绑定表 / 待人工清单表 / 字段态表 / 审计行表互不重叠）。
IDEMPOTENCY_TABLE = "idempotency_record"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SubmitStatus(str, Enum):
    """幂等台账里一条记录的状态。

    与整单态（``OrderState``）同名的那几个刻意用同一个词：``submitted`` /
    ``accepted`` / ``rejected`` / ``pending_ack`` 在两处的业务含义一致，
    读台账时不必在脑子里做一次映射。
    """

    IN_FLIGHT = "in_flight"      # 已占位，请求在途（尚未拿到回执）
    SUBMITTED = "submitted"      # 已提交并拿到回执（本地事实：请求已发出且有回执）
    ACCEPTED = "accepted"        # 平台回执 accepted
    REJECTED = "rejected"        # 平台回执 rejected（带 error_code）
    PENDING_ACK = "pending_ack"  # 提交超时，待重投（同一键可重投）
    ABORTED = "aborted"          # 提交调用本身失败（没拿到回执），键释放可重试

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


#: 已拿到回执、**不得再发第二次**的状态：同键重投直接返回首次回执。
REPLAYABLE_STATUSES: frozenset[str] = frozenset(
    {SubmitStatus.SUBMITTED.value, SubmitStatus.ACCEPTED.value}
)

#: 可以拿同一个键再发一次的状态（平台侧按键去重，重投不产生第二份首页）。
RETRYABLE_STATUSES: frozenset[str] = frozenset(
    {SubmitStatus.PENDING_ACK.value, SubmitStatus.ABORTED.value}
)

#: 平台回执里本产品认得的状态 → 台账状态。
RECEIPT_STATUS_MAP: dict[str, str] = {
    "accepted": SubmitStatus.ACCEPTED.value,
    "rejected": SubmitStatus.REJECTED.value,
    "pending_ack": SubmitStatus.PENDING_ACK.value,
    "submitted": SubmitStatus.SUBMITTED.value,
}


def payload_digest(payload: Any) -> str:
    """提交内容摘要（同一幂等键必须配同一份内容）。

    摘要算的是**规范化 JSON**：键排序、不含多余空白、UTF-8 编码。这样
    「同一份提交体两次序列化」得到同一个摘要，而「内容真的改了」一定得到
    不同的摘要 —— 判断的是事实，不是序列化顺序。
    """
    if payload is None:
        return ""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _strict_version(raw: Any, *, inpatient_no: str) -> int:
    """提交版本必须是**正整数**，不许被悄悄改写。

    ``int(1.5)`` 得 1 —— 版本 1.5 被截成 1，听起来像小事，实际后果是
    「版本 1.5 的那份首页」被记成「版本 1 的那份首页」，两份不同的提交
    挤进同一个幂等键里。因此带小数的版本、布尔值与非数字字符串一律
    显式报错，不静默取整。
    """
    if isinstance(raw, bool):
        raise IdempotencyError(
            "幂等键的提交版本必须是正整数，布尔值不是版本号。",
            code=ErrorCode.IDEMPOTENCY_KEY_INVALID,
            inpatient_no=inpatient_no,
            submit_version=repr(raw),
        )
    if isinstance(raw, float) and not raw.is_integer():
        raise IdempotencyError(
            f"幂等键的提交版本必须是正整数，收到「{raw}」"
            "（带小数的版本会被截断，两份提交会挤进同一把键）。",
            code=ErrorCode.IDEMPOTENCY_KEY_INVALID,
            inpatient_no=inpatient_no,
            submit_version=repr(raw),
        )
    try:
        version = int(raw)
    except (TypeError, ValueError):
        raise IdempotencyError(
            f"幂等键的提交版本必须是正整数，收到「{raw}」。",
            code=ErrorCode.IDEMPOTENCY_KEY_INVALID,
            inpatient_no=inpatient_no,
            submit_version=repr(raw),
        ) from None
    if version < 1:
        raise IdempotencyError(
            f"幂等键的提交版本必须从 1 起，收到「{version}」。",
            code=ErrorCode.IDEMPOTENCY_KEY_INVALID,
            inpatient_no=inpatient_no,
            submit_version=version,
        )
    return version


@dataclass(frozen=True)
class IdempotencyKey:
    """幂等键：住院号 + 提交版本。

    ``key`` 是给人看与给平台看的规范串（也是出站请求里的 ``Idempotency-Key``
    取值）；``digest`` 是同一把键的稳定摘要，用于比对与日志脱敏。
    """

    inpatient_no: str
    submit_version: int = 1

    def __post_init__(self) -> None:
        no = str(self.inpatient_no).strip()
        if not no:
            raise IdempotencyError(
                "幂等键缺住院号：没有住院号就没有权威主键，同一份首页可能被认成两份。",
                code=ErrorCode.IDEMPOTENCY_KEY_INVALID,
                inpatient_no=str(self.inpatient_no),
            )
        version = _strict_version(self.submit_version, inpatient_no=no)
        object.__setattr__(self, "inpatient_no", no)
        object.__setattr__(self, "submit_version", version)

    @property
    def key(self) -> str:
        """规范键串：``<住院号>#<提交版本>``。"""
        return f"{self.inpatient_no}#{self.submit_version}"

    @property
    def digest(self) -> str:
        """键的稳定摘要（十六进制）。"""
        return hashlib.sha256(self.key.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "submit_version": self.submit_version,
            "key": self.key,
            "digest": self.digest,
        }


@dataclass(frozen=True)
class IdempotencyRecord:
    """幂等台账里的一条记录（一个键一行）。"""

    inpatient_no: str
    submit_version: int
    idem_key: str
    status: str
    receipt_no: str = ""
    case_no: str = ""
    error_code: str = ""
    payload_hash: str = ""
    attempts: int = 0
    receipt: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    created_at: str = ""
    updated_at: str = ""
    submitted_at: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "IdempotencyRecord":
        try:
            receipt = json.loads(str(row["receipt_json"] or "{}"))
        except (TypeError, ValueError):
            receipt = {}
        if not isinstance(receipt, dict):
            receipt = {}
        return cls(
            inpatient_no=str(row["inpatient_no"]),
            submit_version=int(row["submit_version"]),
            idem_key=str(row["idem_key"]),
            status=str(row["status"]),
            receipt_no=str(row["receipt_no"] or ""),
            case_no=str(row["case_no"] or ""),
            error_code=str(row["error_code"] or ""),
            payload_hash=str(row["payload_hash"] or ""),
            attempts=int(row["attempts"] or 0),
            receipt=receipt,
            note=str(row["note"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
            submitted_at=str(row["submitted_at"] or ""),
        )

    @property
    def is_replayable(self) -> bool:
        """这个键是否已经拿到回执（不得再发第二次）。"""
        return self.status in REPLAYABLE_STATUSES

    @property
    def is_retryable(self) -> bool:
        """这个键是否可以拿同一个键再发一次。"""
        return self.status in RETRYABLE_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "submit_version": self.submit_version,
            "idem_key": self.idem_key,
            "status": self.status,
            "receipt_no": self.receipt_no,
            "case_no": self.case_no,
            "error_code": self.error_code,
            "payload_hash": self.payload_hash,
            "attempts": self.attempts,
            "receipt": dict(self.receipt),
            "note": self.note,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "submitted_at": self.submitted_at,
        }


@dataclass(frozen=True)
class ClaimResult:
    """占位结果：这次是不是我抢到了这个键。"""

    owned: bool
    record: Optional[IdempotencyRecord] = None


@dataclass(frozen=True)
class SubmitOutcome:
    """一次 ``submit_once`` 的结果。

    ``replayed=True`` 表示**这次没有真的发出去** —— 返回的是首次提交的
    回执。调用方据此可以明确告诉编码员「这次是重投，没有产生第二份首页」。
    """

    key: IdempotencyKey
    record: IdempotencyRecord
    replayed: bool = False
    receipt: dict[str, Any] = field(default_factory=dict)

    @property
    def receipt_no(self) -> str:
        return self.record.receipt_no

    @property
    def status(self) -> str:
        return self.record.status

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key.to_dict(),
            "status": self.record.status,
            "receipt_no": self.record.receipt_no,
            "case_no": self.record.case_no,
            "error_code": self.record.error_code,
            "replayed": self.replayed,
            "attempts": self.record.attempts,
            "receipt": dict(self.receipt),
        }


class IdempotencyStore:
    """本机幂等台账（SQLite）。

    库文件与绑定库、后续的字段态 / 审计行共用同一个 SQLite 文件
    （``CF_HOME/frontpage.sqlite3``），表名各不相干。台账落在本机而不是
    院内共享库：它是「这台编码机上的作业记录」，权威始终是平台侧的首页。

    两道并发闸门：

    1. **表级唯一约束** —— ``(住院号, 提交版本)`` 复合主键。同一个键被两个
       进程同时占位时，第二个必然撞唯一约束（``IntegrityError``），这是
       跨进程的兜底；
    2. **事务串行化** —— 占位走 ``BEGIN IMMEDIATE``（写锁），保证
       「查有没有 → 写占位」不是两步竞态。
    """

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else default_db_path()

    # —— 连接 ——

    def connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：自己管事务（占位要走 BEGIN IMMEDIATE 写锁）
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        self._ensure_schema(conn)
        return conn

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {IDEMPOTENCY_TABLE} (
                inpatient_no   TEXT    NOT NULL,
                submit_version INTEGER NOT NULL,
                idem_key       TEXT    NOT NULL,
                status         TEXT    NOT NULL,
                receipt_no     TEXT    NOT NULL DEFAULT '',
                case_no        TEXT    NOT NULL DEFAULT '',
                error_code     TEXT    NOT NULL DEFAULT '',
                payload_hash   TEXT    NOT NULL DEFAULT '',
                receipt_json   TEXT    NOT NULL DEFAULT '{{}}',
                attempts       INTEGER NOT NULL DEFAULT 0,
                note           TEXT    NOT NULL DEFAULT '',
                created_at     TEXT    NOT NULL DEFAULT '',
                updated_at     TEXT    NOT NULL DEFAULT '',
                submitted_at   TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (inpatient_no, submit_version)
            )
            """
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{IDEMPOTENCY_TABLE}_status "
            f"ON {IDEMPOTENCY_TABLE}(status)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{IDEMPOTENCY_TABLE}_inpatient "
            f"ON {IDEMPOTENCY_TABLE}(inpatient_no)"
        )

    # —— 读 ——

    def get(self, inpatient_no: str, submit_version: int) -> Optional[IdempotencyRecord]:
        """按住院号 + 提交版本查记录。"""
        no = str(inpatient_no).strip()
        if not no:
            return None
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {IDEMPOTENCY_TABLE} "
                "WHERE inpatient_no = ? AND submit_version = ?",
                (no, int(submit_version)),
            ).fetchone()
        finally:
            conn.close()
        return IdempotencyRecord.from_row(row) if row is not None else None

    def list_for(self, inpatient_no: str) -> list[IdempotencyRecord]:
        """某个住院号的**全部版本**（版本历史，按版本号升序）。"""
        no = str(inpatient_no).strip()
        if not no:
            return []
        conn = self.connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM {IDEMPOTENCY_TABLE} WHERE inpatient_no = ? "
                "ORDER BY submit_version",
                (no,),
            ).fetchall()
        finally:
            conn.close()
        return [IdempotencyRecord.from_row(row) for row in rows]

    def count(self, status: Optional[str] = None) -> int:
        """记录条数（可按状态过滤）。"""
        conn = self.connect()
        try:
            if status is None:
                row = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {IDEMPOTENCY_TABLE}"
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {IDEMPOTENCY_TABLE} WHERE status = ?",
                    (str(status),),
                ).fetchone()
        finally:
            conn.close()
        return int(row["n"])

    def max_version(self, inpatient_no: str) -> int:
        """某住院号已用到的最大提交版本（没有记录则 0）。"""
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT MAX(submit_version) AS v FROM {IDEMPOTENCY_TABLE} "
                "WHERE inpatient_no = ?",
                (str(inpatient_no).strip(),),
            ).fetchone()
        finally:
            conn.close()
        value = row["v"]
        return int(value) if value is not None else 0

    # —— 写 ——

    def claim(
        self,
        key: IdempotencyKey,
        *,
        payload_hash: str = "",
        note: str = "",
        now: Optional[str] = None,
    ) -> ClaimResult:
        """占位这个键：抢到返回 ``owned=True``，已有记录返回 ``owned=False``。

        「查有没有 → 写占位」在一个 ``BEGIN IMMEDIATE`` 事务里完成，
        同库的两个进程不会各占一次。唯一约束再兜一层底：万一事务被绕过
        （比如有人直接写库），第二次插入必然撞约束。
        """
        stamp = now or _now()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT * FROM {IDEMPOTENCY_TABLE} "
                "WHERE inpatient_no = ? AND submit_version = ?",
                (key.inpatient_no, key.submit_version),
            ).fetchone()
            if row is None:
                try:
                    conn.execute(
                        f"""
                        INSERT INTO {IDEMPOTENCY_TABLE}
                            (inpatient_no, submit_version, idem_key, status, payload_hash,
                             attempts, note, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                        """,
                        (
                            key.inpatient_no,
                            key.submit_version,
                            key.key,
                            SubmitStatus.IN_FLIGHT.value,
                            payload_hash,
                            note,
                            stamp,
                            stamp,
                        ),
                    )
                except sqlite3.IntegrityError:
                    # 唯一约束兜住了（理论上 BEGIN IMMEDIATE 已挡住，这里是双保险）
                    conn.execute("COMMIT")
                    row = conn.execute(
                        f"SELECT * FROM {IDEMPOTENCY_TABLE} "
                        "WHERE inpatient_no = ? AND submit_version = ?",
                        (key.inpatient_no, key.submit_version),
                    ).fetchone()
                    return ClaimResult(owned=False, record=IdempotencyRecord.from_row(row))
                conn.execute("COMMIT")
                return ClaimResult(owned=True, record=None)
            conn.execute("COMMIT")
            return ClaimResult(owned=False, record=IdempotencyRecord.from_row(row))
        finally:
            conn.close()

    def mark_in_flight(
        self,
        key: IdempotencyKey,
        *,
        payload_hash: str = "",
        now: Optional[str] = None,
    ) -> IdempotencyRecord:
        """接管一个可重试的键（超时待重投 / 上次调用失败 / 在途记录已过期）。"""
        stamp = now or _now()
        conn = self.connect()
        try:
            conn.execute(
                f"""
                UPDATE {IDEMPOTENCY_TABLE}
                   SET status = ?, attempts = attempts + 1, updated_at = ?,
                       payload_hash = CASE WHEN ? = '' THEN payload_hash ELSE ? END
                 WHERE inpatient_no = ? AND submit_version = ?
                """,
                (
                    SubmitStatus.IN_FLIGHT.value,
                    stamp,
                    payload_hash,
                    payload_hash,
                    key.inpatient_no,
                    key.submit_version,
                ),
            )
        finally:
            conn.close()
        record = self.get(key.inpatient_no, key.submit_version)
        if record is None:  # pragma: no cover - 并发删除才会走到
            raise IdempotencyError(
                f"幂等台账里找不到键「{key.key}」，占位丢失：不得在无记录的情况下继续提交。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        return record

    def complete(
        self,
        key: IdempotencyKey,
        receipt: Mapping[str, Any],
        *,
        payload_hash: str = "",
        now: Optional[str] = None,
    ) -> IdempotencyRecord:
        """写入平台回执（本次提交落地）。"""
        stamp = now or _now()
        status = self._receipt_status(receipt, key)
        conn = self.connect()
        try:
            conn.execute(
                f"""
                UPDATE {IDEMPOTENCY_TABLE}
                   SET status = ?, receipt_no = ?, case_no = ?, error_code = ?,
                       receipt_json = ?, payload_hash = CASE WHEN ? = '' THEN payload_hash ELSE ? END,
                       submitted_at = ?, updated_at = ?, note = ''
                 WHERE inpatient_no = ? AND submit_version = ?
                """,
                (
                    status,
                    str(receipt.get("receipt_no") or ""),
                    str(receipt.get("case_no") or ""),
                    str(receipt.get("error_code") or ""),
                    json.dumps(dict(receipt), ensure_ascii=False),
                    payload_hash,
                    payload_hash,
                    stamp,
                    stamp,
                    key.inpatient_no,
                    key.submit_version,
                ),
            )
        finally:
            conn.close()
        record = self.get(key.inpatient_no, key.submit_version)
        if record is None:  # pragma: no cover - 并发删除才会走到
            raise IdempotencyError(
                f"幂等台账里找不到键「{key.key}」，回执无处落库。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        return record

    def abort(
        self,
        key: IdempotencyKey,
        *,
        error_code: str = "",
        note: str = "",
        now: Optional[str] = None,
    ) -> IdempotencyRecord:
        """提交调用本身失败（没拿到回执）：键释放，允许用同一个键重试。"""
        stamp = now or _now()
        conn = self.connect()
        try:
            conn.execute(
                f"""
                UPDATE {IDEMPOTENCY_TABLE}
                   SET status = ?, error_code = ?, note = ?, updated_at = ?
                 WHERE inpatient_no = ? AND submit_version = ?
                """,
                (
                    SubmitStatus.ABORTED.value,
                    error_code,
                    note,
                    stamp,
                    key.inpatient_no,
                    key.submit_version,
                ),
            )
        finally:
            conn.close()
        record = self.get(key.inpatient_no, key.submit_version)
        if record is None:  # pragma: no cover - 并发删除才会走到
            raise IdempotencyError(
                f"幂等台账里找不到键「{key.key}」，失败原因无处落库。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        return record

    def mark_pending_ack(
        self,
        key: IdempotencyKey,
        *,
        receipt_no: str = "",
        note: str = "",
        error_code: str = "",
        now: Optional[str] = None,
    ) -> IdempotencyRecord:
        """提交超时 / 5xx 退避耗尽：落 ``pending_ack``（平台侧状态未知，待重投）。

        与 ``abort`` 的区别是本模块最重要的一条现场区分：

        * ``aborted`` —— **没发出去**（连不上）。键释放，可以重试；
        * ``pending_ack`` —— **可能已经落地**（超时、平台 5xx）。必须拿
          **同一把键**重投：平台侧按幂等键去重，重投不会产生第二份首页。

        把超时写成 ``aborted`` 会让编码员以为「什么都没发生」而直接改字段重提；
        实际平台上可能已经有一份首页了 —— 那就是两份首页、一份覆盖一份。
        """
        stamp = now or _now()
        conn = self.connect()
        try:
            conn.execute(
                f"""
                UPDATE {IDEMPOTENCY_TABLE}
                   SET status = ?, receipt_no = CASE WHEN ? = '' THEN receipt_no ELSE ? END,
                       error_code = ?, note = ?, updated_at = ?
                 WHERE inpatient_no = ? AND submit_version = ?
                """,
                (
                    SubmitStatus.PENDING_ACK.value,
                    receipt_no,
                    receipt_no,
                    error_code,
                    note,
                    stamp,
                    key.inpatient_no,
                    key.submit_version,
                ),
            )
        finally:
            conn.close()
        record = self.get(key.inpatient_no, key.submit_version)
        if record is None:  # pragma: no cover - 并发删除才会走到
            raise IdempotencyError(
                f"幂等台账里找不到键「{key.key}」，待重投状态无处落库。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        return record

    # —— 回执校验 ——

    @staticmethod
    def _receipt_status(receipt: Mapping[str, Any], key: IdempotencyKey) -> str:
        """回执结构校验 → 台账状态。结构不合规一律显式报错，不猜。"""
        if not isinstance(receipt, Mapping):
            raise IdempotencyError(
                f"幂等键「{key.key}」的平台回执不是对象：收到 {type(receipt).__name__}。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        raw_status = str(receipt.get("status") or "").strip()
        if raw_status not in RECEIPT_STATUS_MAP:
            raise IdempotencyError(
                f"幂等键「{key.key}」的平台回执状态不认得「{raw_status}」："
                f"可选值为 {'、'.join(sorted(RECEIPT_STATUS_MAP))}。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
                status=raw_status,
            )
        if not str(receipt.get("receipt_no") or "").strip():
            raise IdempotencyError(
                f"幂等键「{key.key}」的平台回执缺回执号：没有回执号的提交无法证明落地，"
                "不得记为已提交。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        if raw_status == "rejected" and not str(receipt.get("error_code") or "").strip():
            raise IdempotencyError(
                f"幂等键「{key.key}」的平台回执是 rejected 却没带 error_code："
                "编码员无从知道该改什么。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )
        return RECEIPT_STATUS_MAP[raw_status]


# —— 同进程内的按键串行化 ——
# 同一把键在一个进程里只允许一条提交在途：后来的等先到的落地，再拿首次回执。
# 锁表按 (库文件, 键) 分组，两个 service 实例指向同一个库时也共用同一把锁。
_LOCKS_GUARD = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


def _lock_for(db_path: Path, key: IdempotencyKey) -> threading.Lock:
    lock_id = f"{Path(db_path).resolve()}::{key.key}"
    with _LOCKS_GUARD:
        lock = _KEY_LOCKS.get(lock_id)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[lock_id] = lock
        return lock


def _invoke(fn: Callable[..., Any], key: IdempotencyKey) -> Any:
    """调用提交函数：能吃一个位置参数就传幂等键，否则零参调用。"""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):  # pragma: no cover - 内建函数等
        return fn(key)
    positional = [
        param
        for param in signature.parameters.values()
        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(
        param.kind == param.VAR_POSITIONAL for param in signature.parameters.values()
    )
    if positional or has_varargs:
        return fn(key)
    return fn()


class IdempotencyService:
    """幂等服务：同键只提交一次，重投拿首次回执。

    用法::

        service = IdempotencyService()
        outcome = service.submit_once(
            "住院号示例-001", 1,
            submit_fn=lambda key: platform.post(key, body),
            payload=body,
        )
        if outcome.replayed:
            print("这是重投，没有产生第二份首页，回执号", outcome.receipt_no)

    ``submit_fn`` 收到幂等键（能吃一个位置参数就传），返回平台回执
    （``{case_no, submit_version, receipt_no, status[, error_code]}``）。
    回执结构不合规会显式报错（E2603），不会被当成「提交成功」记进台账。
    """

    def __init__(
        self,
        store: Optional[IdempotencyStore] = None,
        *,
        stale_after_seconds: float = 300.0,
        wait_seconds: float = 10.0,
        poll_interval: float = 0.05,
    ) -> None:
        self.store = store or IdempotencyStore()
        self.stale_after_seconds = float(stale_after_seconds)
        self.wait_seconds = float(wait_seconds)
        self.poll_interval = float(poll_interval)

    # —— 键 ——

    def key_for(self, inpatient_no: str, submit_version: int = 1) -> IdempotencyKey:
        """算幂等键（住院号 + 提交版本）。"""
        return IdempotencyKey(inpatient_no=inpatient_no, submit_version=submit_version)

    def next_version(self, inpatient_no: str) -> int:
        """下一个提交版本号（= 已用最大版本 + 1；从未提交过则 1）。

        改完字段重提走**新版本**，不是复用旧键 —— 旧版本的历史留在台账里，
        一条都不删。
        """
        return self.store.max_version(inpatient_no) + 1

    def record(self, inpatient_no: str, submit_version: int = 1) -> Optional[IdempotencyRecord]:
        """查某个键的台账记录。"""
        return self.store.get(inpatient_no, submit_version)

    def version_history(self, inpatient_no: str) -> list[IdempotencyRecord]:
        """某个住院号的版本历史（按版本号升序）。"""
        return self.store.list_for(inpatient_no)

    # —— 提交 ——

    def submit_once(
        self,
        inpatient_no: str,
        submit_version: int,
        submit_fn: Callable[..., Any],
        *,
        payload: Any = None,
    ) -> SubmitOutcome:
        """在幂等保护下提交一次。

        同一个键第二次进来时**不再发请求**，直接返回首次回执
        （``replayed=True``）。并发同键时后来的等先到的落地再拿首次回执。
        """
        key = self.key_for(inpatient_no, submit_version)
        digest = payload_digest(payload)
        with _lock_for(self.store.db_path, key):
            return self._submit_locked(key, submit_fn, digest)

    def _submit_locked(
        self,
        key: IdempotencyKey,
        submit_fn: Callable[..., Any],
        digest: str,
    ) -> SubmitOutcome:
        claim = self.store.claim(key, payload_hash=digest)
        if claim.owned:
            return self._do_submit(key, submit_fn, digest)

        existing = claim.record
        if existing is None:  # pragma: no cover - claim 不会这么返回
            raise IdempotencyError(
                f"幂等键「{key.key}」占位结果异常：既没抢到也没有既有记录。",
                code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID,
                key=key.key,
            )

        if existing.payload_hash and digest and existing.payload_hash != digest:
            raise IdempotencyConflictError(
                f"幂等键「{key.key}」已经绑定了另一份提交内容"
                f"（摘要 {existing.payload_hash[:12]}… vs {digest[:12]}…）："
                "同一把键不得配两版内容，请拆成两个提交版本。",
                key=key.key,
                reason="payload_mismatch",
                existing_status=existing.status,
            )

        if existing.is_replayable:
            # 同键重投：返回首次回执，不再发第二次。
            return SubmitOutcome(
                key=key, record=existing, replayed=True, receipt=dict(existing.receipt)
            )

        if existing.status == SubmitStatus.REJECTED.value:
            raise IdempotencyConflictError(
                f"幂等键「{key.key}」已被平台拒收（error_code={existing.error_code or '未给出'}）："
                "修正字段后须以新的提交版本重提，不得复用这把键。",
                key=key.key,
                reason="rejected_key_reused",
                existing_status=existing.status,
                error_code=existing.error_code,
            )

        if existing.status == SubmitStatus.IN_FLIGHT.value and not self._is_stale(existing):
            settled = self._wait_for_settle(key)
            if settled is not None:
                return SubmitOutcome(
                    key=key, record=settled, replayed=True, receipt=dict(settled.receipt)
                )
            raise IdempotencyConflictError(
                f"幂等键「{key.key}」的提交正在另一处进行中："
                f"等待 {self.wait_seconds} 秒仍未落地，不得再发一次。",
                key=key.key,
                reason="concurrent_in_flight",
                existing_status=existing.status,
            )

        # 可重试状态（超时待重投 / 上次调用失败 / 在途记录已过期）：接管重投。
        self.store.mark_in_flight(key, payload_hash=digest)
        return self._do_submit(key, submit_fn, digest)

    def _do_submit(
        self,
        key: IdempotencyKey,
        submit_fn: Callable[..., Any],
        digest: str,
    ) -> SubmitOutcome:
        """真正发一次提交，并把回执落台账。"""
        try:
            receipt = _invoke(submit_fn, key)
        except Exception as exc:
            self.store.abort(
                key,
                error_code=ErrorCode.IDEMPOTENCY_RECEIPT_INVALID.value,
                note=f"提交调用失败：{exc}",
            )
            raise
        record = self.store.complete(key, receipt, payload_hash=digest)
        return SubmitOutcome(
            key=key, record=record, replayed=False, receipt=dict(receipt)
        )

    def _is_stale(self, record: IdempotencyRecord) -> bool:
        """在途记录是否已经过期（进程崩了留下的占位）。"""
        if not record.updated_at:
            return True
        try:
            updated = datetime.fromisoformat(record.updated_at)
        except ValueError:
            return True
        return (datetime.now() - updated).total_seconds() > self.stale_after_seconds

    def _wait_for_settle(self, key: IdempotencyKey) -> Optional[IdempotencyRecord]:
        """等另一个进程把这把键提交完（返回落定的记录）。"""
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            time.sleep(self.poll_interval)
            record = self.store.get(key.inpatient_no, key.submit_version)
            if record is None:
                return None
            if record.is_replayable:
                return record
            if record.status in (SubmitStatus.ABORTED.value, SubmitStatus.REJECTED.value):
                return record
        return None


__all__ = [
    "IDEMPOTENCY_TABLE",
    "RECEIPT_STATUS_MAP",
    "REPLAYABLE_STATUSES",
    "RETRYABLE_STATUSES",
    "ClaimResult",
    "IdempotencyKey",
    "IdempotencyRecord",
    "IdempotencyService",
    "IdempotencyStore",
    "SubmitOutcome",
    "SubmitStatus",
    "payload_digest",
]
