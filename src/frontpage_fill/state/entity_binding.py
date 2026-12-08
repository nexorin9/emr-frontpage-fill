"""实体绑定与歧义拒绝：住院号 ↔ 病案号。

跨系统作业的权威实体只有一个：**住院号**。病案号不是「哪个包里写了就认」——
它由 HIS 住院登记给出，首次绑定后落本机绑定库，之后再来的同号病历包直接复用
这条绑定，不再各处重认。

三条纪律贯穿本模块：

1. **不自动合并**。同一个住院号出现在两份病历包里、或者同名却是不同住院号，
   本产品**拒判**并列出歧义，绝不替人挑一个。「哪一份才是对的」是编码员与信息科
   的判断，不是工具的判断；工具替人挑了，挑错的那一份会一路带到首页提交，
   最后变成一份对不上号的病案首页。
2. **拒判要落到能查的地方**。歧义清单写进整单记录（错误码 + 说明），并进待人工
   处理清单（落库）。编码员在界面上看到的不是一句「出错了」，而是「哪两份来源、
   候选住院号是什么、差在哪个字段」。
3. **绑定一次，落库一次**。首次绑定写进本机绑定库；之后再来的同住院号来源，
   若病案号与库里那条不一致，同样拒判 —— 这正是「同一住院号两份病历包」最早的
   发现点，也是编码员第二次投递同一份病历时能立刻看见提醒的地方。

本模块只管「身份对不对得上」，不管「值对不对」。取值判定在 ``tools/``，
字段态在 ``state/field_state.py``，整单态在 ``state/order_state.py``。
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from ..errors import (
    EntityAmbiguityError,
    EntityIdentityMissingError,
    ErrorCode,
)
from ..models import CasePackage, cell_text

#: 住院登记来源的表名（与 ``tools/structured_source.py`` 的 preferred_names 同口径）。
REGISTRATION_TABLE_NAMES = ("住院登记", "入院登记", "住院登记信息")

#: 参与差异比对的字段：同一住院号两份来源不一致时，逐项列出差在哪儿。
DIFF_FIELDS = ("病案号", "姓名", "性别", "年龄", "入院时间", "出院时间", "科别", "科室")

#: 绑定库里的表名（与字段态 / 整单态 / 审计行各表互不重叠）。
BINDING_TABLE = "entity_binding"
PENDING_TABLE = "entity_pending"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def default_home() -> Path:
    """本机作业台账目录（``CF_HOME``，默认 ``~/.frontpage_fill``）。"""
    raw = os.environ.get("CF_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".frontpage_fill"


def default_db_path() -> Path:
    """绑定库文件路径（``CF_HOME/frontpage.sqlite3``）。"""
    return default_home() / "frontpage.sqlite3"


class AmbiguityKind(str, Enum):
    """三类歧义。"""

    DUPLICATE_INPATIENT_NO = "duplicate_inpatient_no"
    SAME_NAME_DIFFERENT_INPATIENT_NO = "same_name_different_inpatient_no"
    CASE_NO_CONFLICT = "case_no_conflict"

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value

    @property
    def error_code(self) -> ErrorCode:
        """该类歧义的稳定错误码。"""
        if self is AmbiguityKind.DUPLICATE_INPATIENT_NO:
            return ErrorCode.ENTITY_DUPLICATE_INPATIENT
        if self is AmbiguityKind.SAME_NAME_DIFFERENT_INPATIENT_NO:
            return ErrorCode.ENTITY_SAME_NAME_DIFFERENT_INPATIENT
        return ErrorCode.ENTITY_CASE_NO_CONFLICT

    @property
    def title(self) -> str:
        """人可读的歧义名称（界面与待办清单里用）。"""
        if self is AmbiguityKind.DUPLICATE_INPATIENT_NO:
            return "同一住院号出现在多份病历包"
        if self is AmbiguityKind.SAME_NAME_DIFFERENT_INPATIENT_NO:
            return "同名不同住院号"
        return "病案号与已有绑定对不上"


class BindingStatus(str, Enum):
    """绑定结果状态。"""

    BOUND = "bound"
    AMBIGUOUS = "ambiguous"

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


@dataclass(frozen=True)
class BindingCandidate:
    """一条身份候选：来自一份病历包 / 一条取数来源的住院登记信息。

    ``source_ref`` 是来源定位（文件投递时为病历包路径），进歧义清单时原样带出，
    便于信息科直接找到是哪一份投递包重了。
    """

    inpatient_no: str
    case_no: str = ""
    patient_name: str = ""
    source_kind: str = ""
    source_ref: str = ""
    fields: dict[str, str] = field(default_factory=dict)

    def identity_key(self) -> tuple[Any, ...]:
        """同一来源同一份内容的去重键。"""
        return (
            self.source_ref,
            self.case_no,
            self.patient_name,
            tuple(sorted((k, v) for k, v in self.fields.items())),
        )


@dataclass(frozen=True)
class AmbiguityItem:
    """一条歧义：说清「哪几个住院号、来自哪几个文件、差在哪个字段」。"""

    kind: AmbiguityKind
    message: str
    candidate_inpatient_nos: list[str] = field(default_factory=list)
    source_paths: list[str] = field(default_factory=list)
    diff_fields: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "title": self.kind.title,
            "error_code": self.kind.error_code.value,
            "message": self.message,
            "candidate_inpatient_nos": list(self.candidate_inpatient_nos),
            "source_paths": list(self.source_paths),
            "diff_fields": list(self.diff_fields),
            "detail": dict(self.detail),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AmbiguityItem":
        return cls(
            kind=AmbiguityKind(data.get("kind", AmbiguityKind.DUPLICATE_INPATIENT_NO.value)),
            message=str(data.get("message", "")),
            candidate_inpatient_nos=[str(x) for x in data.get("candidate_inpatient_nos", [])],
            source_paths=[str(x) for x in data.get("source_paths", [])],
            diff_fields=[str(x) for x in data.get("diff_fields", [])],
            detail=dict(data.get("detail", {})),
        )

    def fingerprint(self) -> tuple[Any, ...]:
        """去重指纹（同一条歧义不重复进待办清单）。"""
        return (
            self.kind.value,
            tuple(self.candidate_inpatient_nos),
            tuple(self.source_paths),
            self.message,
        )


@dataclass(frozen=True)
class BindingRecord:
    """一条已落库的绑定：住院号 ↔ 病案号。"""

    inpatient_no: str
    case_no: str
    patient_name: str = ""
    source_kind: str = ""
    source_ref: str = ""
    bound_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "patient_name": self.patient_name,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "bound_at": self.bound_at,
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "BindingRecord":
        return cls(
            inpatient_no=str(row["inpatient_no"]),
            case_no=str(row["case_no"]),
            patient_name=str(row["patient_name"] or ""),
            source_kind=str(row["source_kind"] or ""),
            source_ref=str(row["source_ref"] or ""),
            bound_at=str(row["bound_at"] or ""),
        )


@dataclass(frozen=True)
class BindingOutcome:
    """一次绑定的结果。"""

    status: BindingStatus
    records: list[BindingRecord] = field(default_factory=list)
    ambiguities: list[AmbiguityItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "records": [record.to_dict() for record in self.records],
            "ambiguities": [item.to_dict() for item in self.ambiguities],
        }


def _source_paths(candidates: Iterable[BindingCandidate]) -> list[str]:
    """来源定位清单（去重保序）。"""
    paths: list[str] = []
    for candidate in candidates:
        ref = candidate.source_ref.strip()
        if ref and ref not in paths:
            paths.append(ref)
    return paths


def _diff_fields(candidates: Sequence[BindingCandidate]) -> list[str]:
    """逐项比对差异字段：哪几个字段在几份来源里对不上。"""
    names: list[str] = list(DIFF_FIELDS)
    for candidate in candidates:
        for key in candidate.fields:
            if key not in names:
                names.append(key)
    diff: list[str] = []
    for name in names:
        values = {
            candidate.fields.get(name, "").strip()
            for candidate in candidates
            if candidate.fields.get(name, "").strip()
        }
        if len(values) > 1:
            diff.append(name)
    return diff


def _dedupe(candidates: Sequence[BindingCandidate]) -> list[BindingCandidate]:
    """同一份来源被重复读到时折叠为一条（同一路径 + 同一内容）。"""
    seen: dict[tuple[Any, ...], BindingCandidate] = {}
    for candidate in candidates:
        seen.setdefault(candidate.identity_key(), candidate)
    return list(seen.values())


def candidates_from_package(
    package: CasePackage,
    *,
    source_path: str = "",
    source_kind: str = "",
) -> list[BindingCandidate]:
    """从统一内部结构里取住院登记身份候选。

    住院号与病案号一律取自**住院登记**来源：HIS 住院登记才是权威，首页导出表里
    带着的两列是首页的回抄，不是登记本身。包内没有登记来源时退回包头字段
    （``CasePackage.inpatient_no`` / ``case_no``），但拿不到住院号就返回空列表 ——
    由调用方按「身份缺失」处理，工具不猜。

    ``source_path`` 由调用方给出（文件投递时是病历包路径），它会原样进歧义清单。
    """
    kind = source_kind or package.source_kind
    # 认表口径与 tools/structured_source.py 一致：按表名**包含**业务名匹配
    # （文件投递的表名带扩展名，如「住院登记.csv」），不做全等匹配。
    table = None
    for candidate_table in package.tables:
        if any(preferred in candidate_table.name for preferred in REGISTRATION_TABLE_NAMES):
            table = candidate_table
            break

    fields: dict[str, str] = {}
    inpatient_no = package.inpatient_no.strip()
    case_no = package.case_no.strip()
    if table is not None and table.rows:
        row = table.rows[0]
        fields = {
            key: cell_text(value)
            for key, value in row.items()
            if isinstance(key, str) and not key.startswith("__")
        }
        inpatient_no = fields.get("住院号", "").strip() or inpatient_no
        case_no = fields.get("病案号", "").strip() or case_no
    fields.setdefault("住院号", inpatient_no)
    fields.setdefault("病案号", case_no)

    if not inpatient_no:
        return []

    return [
        BindingCandidate(
            inpatient_no=inpatient_no,
            case_no=case_no,
            patient_name=fields.get("姓名", "").strip(),
            source_kind=kind,
            source_ref=source_path or (table.doc_id if table is not None else ""),
            fields=fields,
        )
    ]


class EntityBindingStore:
    """本机绑定库：住院号 ↔ 病案号 绑定 + 待人工处理清单。

    库落在本机（``CF_HOME``，默认 ``~/.frontpage_fill/frontpage.sqlite3``）而不是
    院内共享库：绑定关系属于「这台编码机上的作业台账」，权威始终是 HIS 住院
    登记。库文件与后续的字段态 / 审计行共用同一个 SQLite 文件，表名各不相干。
    """

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else default_db_path()

    # —— 连接 ——

    def connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        self._ensure_schema(conn)
        return conn

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {BINDING_TABLE} (
                inpatient_no TEXT PRIMARY KEY,
                case_no      TEXT NOT NULL,
                patient_name TEXT NOT NULL DEFAULT '',
                source_kind  TEXT NOT NULL DEFAULT '',
                source_ref   TEXT NOT NULL DEFAULT '',
                bound_at     TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {PENDING_TABLE} (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                kind                   TEXT NOT NULL,
                error_code             TEXT NOT NULL DEFAULT '',
                message                TEXT NOT NULL,
                candidate_inpatient_nos TEXT NOT NULL DEFAULT '[]',
                source_paths           TEXT NOT NULL DEFAULT '[]',
                diff_fields            TEXT NOT NULL DEFAULT '[]',
                detail                 TEXT NOT NULL DEFAULT '{{}}',
                status                 TEXT NOT NULL DEFAULT 'pending',
                created_at             TEXT NOT NULL DEFAULT '',
                resolved_at            TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{BINDING_TABLE}_case_no "
            f"ON {BINDING_TABLE}(case_no)"
        )
        conn.commit()

    # —— 绑定 ——

    def get(self, inpatient_no: str) -> Optional[BindingRecord]:
        """按住院号查绑定。"""
        key = inpatient_no.strip()
        if not key:
            return None
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {BINDING_TABLE} WHERE inpatient_no = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
        return BindingRecord.from_row(row) if row is not None else None

    def get_by_case_no(self, case_no: str) -> Optional[BindingRecord]:
        """按病案号反查绑定（病案号被别的住院号占用时用）。"""
        key = case_no.strip()
        if not key:
            return None
        conn = self.connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {BINDING_TABLE} WHERE case_no = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
        return BindingRecord.from_row(row) if row is not None else None

    def put(self, record: BindingRecord) -> None:
        """写入绑定（首次绑定落库用）。"""
        conn = self.connect()
        try:
            conn.execute(
                f"""
                INSERT OR REPLACE INTO {BINDING_TABLE}
                    (inpatient_no, case_no, patient_name, source_kind, source_ref, bound_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.inpatient_no,
                    record.case_no,
                    record.patient_name,
                    record.source_kind,
                    record.source_ref,
                    record.bound_at or _now(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def count_bindings(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute(f"SELECT COUNT(*) AS n FROM {BINDING_TABLE}").fetchone()
        finally:
            conn.close()
        return int(row["n"])

    # —— 待人工处理清单 ——

    def add_pending(self, item: AmbiguityItem) -> int:
        """歧义进待人工处理清单，返回清单条目 id。"""
        conn = self.connect()
        try:
            cursor = conn.execute(
                f"""
                INSERT INTO {PENDING_TABLE}
                    (kind, error_code, message, candidate_inpatient_nos, source_paths,
                     diff_fields, detail, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    item.kind.value,
                    item.kind.error_code.value,
                    item.message,
                    json.dumps(item.candidate_inpatient_nos, ensure_ascii=False),
                    json.dumps(item.source_paths, ensure_ascii=False),
                    json.dumps(item.diff_fields, ensure_ascii=False),
                    json.dumps(item.detail, ensure_ascii=False),
                    _now(),
                ),
            )
            conn.commit()
            item_id = int(cursor.lastrowid or 0)
        finally:
            conn.close()
        return item_id

    def list_pending(self, status: str = "pending") -> list[dict[str, Any]]:
        """待人工处理清单（默认只列未处理的）。"""
        conn = self.connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM {PENDING_TABLE} WHERE status = ? ORDER BY id", (status,)
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "error_code": str(row["error_code"]),
                "message": str(row["message"]),
                "candidate_inpatient_nos": json.loads(row["candidate_inpatient_nos"]),
                "source_paths": json.loads(row["source_paths"]),
                "diff_fields": json.loads(row["diff_fields"]),
                "detail": json.loads(row["detail"]),
                "status": str(row["status"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def resolve_pending(self, item_id: int) -> bool:
        """人工处理完一条歧义：标记为已处理。"""
        conn = self.connect()
        try:
            cursor = conn.execute(
                f"UPDATE {PENDING_TABLE} SET status = 'resolved', resolved_at = ? WHERE id = ?",
                (_now(), int(item_id)),
            )
            conn.commit()
        finally:
            conn.close()
        return cursor.rowcount > 0


class EntityBindingService:
    """住院号 ↔ 病案号 的绑定服务：正常绑定落库，有歧义就拒判。

    用法::

        service = EntityBindingService()
        outcome = service.bind(candidates_from_package(package, source_path=str(case_dir)))
        # 有歧义时抛 EntityAmbiguityError，异常上带完整歧义清单

    拒判时做三件事：歧义清单进待人工处理清单（落库）、拒判原因写进整单记录
    （``OrderStateMachine.mark_blocked``）、抛出带清单的异常。全程**不自动合并、
    不自动取其一**。
    """

    def __init__(self, store: Optional[EntityBindingStore] = None) -> None:
        self.store = store or EntityBindingStore()

    # —— 对外 ——

    def bind(
        self,
        candidates: Sequence[BindingCandidate],
        *,
        order: Optional[Any] = None,
    ) -> BindingOutcome:
        """绑定住院号 ↔ 病案号；发现歧义则拒判并抛 ``EntityAmbiguityError``。

        ``order`` 传 ``OrderStateMachine`` 时，拒判原因会写进整单记录，
        整单状态**不推进**（仍停在 ``received``）。
        """
        usable = [c for c in candidates if c.inpatient_no.strip()]
        if not usable:
            raise EntityIdentityMissingError(
                "住院号缺失，无法绑定住院号 ↔ 病案号：没有住院号就没有权威主键，"
                "同名、同出院时间都不构成同一个人的证据。请先查取数配置（住院登记来源）。",
                candidate_count=len(candidates),
            )

        ambiguities = self._detect(usable)

        if ambiguities:
            for item in ambiguities:
                self.store.add_pending(item)
            code = ambiguities[0].kind.error_code
            message = "；".join(item.message for item in ambiguities)
            if order is not None:
                order.mark_blocked(code.value, message)
            raise EntityAmbiguityError(code, message, ambiguities=ambiguities)

        records: list[BindingRecord] = []
        for inpatient_no, group in self._groups(usable).items():
            existing = self.store.get(inpatient_no)
            if existing is not None:
                # 首次绑定为准：后来的来源不覆盖已有绑定（覆盖等于默默改号）。
                records.append(existing)
                continue
            head = group[0]
            record = BindingRecord(
                inpatient_no=inpatient_no,
                case_no=head.case_no,
                patient_name=head.patient_name,
                source_kind=head.source_kind,
                source_ref=head.source_ref,
                bound_at=_now(),
            )
            self.store.put(record)
            records.append(record)

        return BindingOutcome(status=BindingStatus.BOUND, records=records, ambiguities=[])

    def pending_list(self, status: str = "pending") -> list[dict[str, Any]]:
        """待人工处理清单。"""
        return self.store.list_pending(status=status)

    # —— 内部 ——

    @staticmethod
    def _groups(candidates: Sequence[BindingCandidate]) -> dict[str, list[BindingCandidate]]:
        groups: dict[str, list[BindingCandidate]] = {}
        for candidate in candidates:
            groups.setdefault(candidate.inpatient_no.strip(), []).append(candidate)
        return groups

    def _detect(self, candidates: Sequence[BindingCandidate]) -> list[AmbiguityItem]:
        """三类歧义的识别。返回去重后的歧义清单（空列表 = 没有歧义）。"""
        ambiguities: list[AmbiguityItem] = []
        groups = self._groups(candidates)

        # ① 同一住院号出现在多份来源
        for inpatient_no, group in groups.items():
            distinct = _dedupe(group)
            if len(distinct) <= 1:
                continue
            case_nos = {c.case_no.strip() for c in distinct if c.case_no.strip()}
            diff = _diff_fields(distinct)
            paths = _source_paths(distinct)
            if len(case_nos) > 1:
                ambiguities.append(
                    AmbiguityItem(
                        kind=AmbiguityKind.CASE_NO_CONFLICT,
                        message=(
                            f"住院号「{inpatient_no}」在 {len(distinct)} 份来源里对应了 "
                            f"{len(case_nos)} 个病案号（{'、'.join(sorted(case_nos))}）："
                            "病案号以 HIS 住院登记为准，工具不替人挑一个。"
                        ),
                        candidate_inpatient_nos=[inpatient_no],
                        source_paths=paths,
                        diff_fields=diff,
                        detail={"case_nos": sorted(case_nos)},
                    )
                )
                continue
            # 同一类来源重复出现（两份病历包投递）才拒判。
            # 跨来源（文件投递 vs HIS 只读视图）拿到同一个住院号且口径一致，
            # 那是互相印证，不是重复投递 —— 拒判反而把正常的交叉核对堵死。
            by_kind: dict[str, list[BindingCandidate]] = {}
            for candidate in distinct:
                by_kind.setdefault(candidate.source_kind, []).append(candidate)
            duplicated_kinds = sorted(kind for kind, items in by_kind.items() if len(items) > 1)
            if not duplicated_kinds:
                continue
            ambiguities.append(
                AmbiguityItem(
                    kind=AmbiguityKind.DUPLICATE_INPATIENT_NO,
                    message=(
                        f"住院号「{inpatient_no}」出现在 {len(distinct)} 份病历包中"
                        f"（{'、'.join(paths)}）：同一住院号只能对应一份首页，"
                        "重复投递须先由编码员确认保留哪一份。"
                    ),
                    candidate_inpatient_nos=[inpatient_no],
                    source_paths=paths,
                    diff_fields=diff,
                    detail={
                        "case_no": next(iter(case_nos), ""),
                        "duplicated_source_kinds": duplicated_kinds,
                    },
                )
            )

        # ② 同名不同住院号 —— 同名不是同一个人的证据
        by_name: dict[str, list[BindingCandidate]] = {}
        for candidate in candidates:
            name = candidate.patient_name.strip()
            if name:
                by_name.setdefault(name, []).append(candidate)
        for name, group in by_name.items():
            inpatient_nos = sorted({c.inpatient_no.strip() for c in group})
            if len(inpatient_nos) < 2:
                continue
            ambiguities.append(
                AmbiguityItem(
                    kind=AmbiguityKind.SAME_NAME_DIFFERENT_INPATIENT_NO,
                    message=(
                        f"「{name}」名下有 {len(inpatient_nos)} 个不同住院号"
                        f"（{'、'.join(inpatient_nos)}）：同名不是同一个人的证据，"
                        "不按姓名合并，须由编码员逐个核对住院号。"
                    ),
                    candidate_inpatient_nos=inpatient_nos,
                    source_paths=_source_paths(group),
                    diff_fields=[],
                    detail={"patient_name": name},
                )
            )

        # ③ 与已落库的绑定比对
        for inpatient_no, group in groups.items():
            existing = self.store.get(inpatient_no)
            if existing is None:
                continue
            incoming = {c.case_no.strip() for c in group if c.case_no.strip()}
            if not incoming or not existing.case_no.strip():
                continue
            if incoming == {existing.case_no.strip()}:
                continue
            ambiguities.append(
                AmbiguityItem(
                    kind=AmbiguityKind.CASE_NO_CONFLICT,
                    message=(
                        f"住院号「{inpatient_no}」已绑定病案号「{existing.case_no}」，"
                        f"新来源给出的是 {'、'.join(sorted(incoming))}："
                        "同一住院号只能有一个病案号，须先核对住院登记。"
                    ),
                    candidate_inpatient_nos=[inpatient_no],
                    source_paths=_source_paths(group),
                    diff_fields=["病案号"],
                    detail={
                        "bound_case_no": existing.case_no,
                        "incoming_case_nos": sorted(incoming),
                    },
                )
            )

        for candidate in candidates:
            case_no = candidate.case_no.strip()
            if not case_no:
                continue
            other = self.store.get_by_case_no(case_no)
            if other is None or other.inpatient_no == candidate.inpatient_no.strip():
                continue
            ambiguities.append(
                AmbiguityItem(
                    kind=AmbiguityKind.CASE_NO_CONFLICT,
                    message=(
                        f"病案号「{case_no}」已绑定住院号「{other.inpatient_no}」，"
                        f"新来源给出的是住院号「{candidate.inpatient_no}」："
                        "一个病案号只能对应一个住院号，须先核对住院登记。"
                    ),
                    candidate_inpatient_nos=sorted(
                        {other.inpatient_no, candidate.inpatient_no.strip()}
                    ),
                    source_paths=_source_paths([candidate]),
                    diff_fields=["住院号"],
                    detail={
                        "bound_inpatient_no": other.inpatient_no,
                        "incoming_inpatient_no": candidate.inpatient_no.strip(),
                        "case_no": case_no,
                    },
                )
            )

        # 同一条歧义不重复登记（三个来源各报一次会让待办清单没法看）
        unique: list[AmbiguityItem] = []
        seen: set[tuple[Any, ...]] = set()
        for item in ambiguities:
            fingerprint = item.fingerprint()
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            unique.append(item)
        return unique
