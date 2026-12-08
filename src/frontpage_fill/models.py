"""内部数据模型：病历包、字段候选、出处锚点、字段三态与来源结果。

字段三态（filled / absent / failed）是全产品的共同前提：
``absent`` 表示「来源中确无」，``failed`` 表示「取材失败」，二者不可互换。

三态互斥由两处显式守卫，不靠调用方自觉：

- ``FieldStatus.transition_to`` —— 三态之间换值，failed ↔ absent 抛
  ``TristateViolationError``；
- ``FieldCandidate.with_status`` —— 换字段状态时同样受此守卫。

理由很实在：把「取材失败」改写成「来源中确无」，等于把一次可见的故障从台账里
抹掉。守门、审计、提交体裁剪三处都按三态分流，一旦这里混了，后面三处会一起错。

字段态（``FieldState``）与整单态（``OrderState``）是业务状态生命周期的取值集合；
迁移规则分别在 ``state/field_state.py`` 与 ``state/order_state.py`` 落地。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import Enum
from typing import Any, Optional


class TristateViolationError(ValueError):
    """三态越界：failed 与 absent 不可互换。"""

    def __init__(self, source: "FieldStatus", target: "FieldStatus", field_name: str = "") -> None:
        self.source = source
        self.target = target
        self.field_name = field_name
        where = f"（字段「{field_name}」）" if field_name else ""
        super().__init__(
            f"字段三态越界{where}：{source.value} → {target.value} 不允许。"
            "failed（取材失败）与 absent（来源中确无）不可互换；"
            "失败必须保留为 failed，不得改写成「来源中确无」或空值。"
        )


class FieldStatus(str, Enum):
    """字段级三态。"""

    FILLED = "filled"  # 取到值
    ABSENT = "absent"  # 来源中确无（不是空值，也不是失败）
    FAILED = "failed"  # 取材失败（查询 / 解析 / 编码出错）

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value

    @property
    def is_failure(self) -> bool:
        """是否失败支。"""
        return self is FieldStatus.FAILED

    def can_transition_to(self, target: "FieldStatus | str") -> bool:
        """能否换到目标态。failed ↔ absent 互斥，其余允许。"""
        target = FieldStatus(target)
        if self is FieldStatus.FAILED and target is FieldStatus.ABSENT:
            return False
        if self is FieldStatus.ABSENT and target is FieldStatus.FAILED:
            return False
        return True

    def transition_to(self, target: "FieldStatus | str") -> "FieldStatus":
        """换态；failed ↔ absent 抛 ``TristateViolationError``。"""
        target = FieldStatus(target)
        if not self.can_transition_to(target):
            raise TristateViolationError(self, target)
        return target


class FailureCause(str, Enum):
    """失败支的成因分类（**与三态正交**，不改变取值可得性）。

    三态只回答「这一栏的值取到了没有」；成因回答「为什么没取到」——
    而两者的**下一步动作不同**，因此必须分开：

    - ``EXTRACTION``（取材失败）：来源读不动 / 查不到记录 / 工具异常。
      下一步是**重试取材**（换来源、换连接、让人补录）。
    - ``PROVENANCE``（出处失效）：值**取到了**，但出处锚点对不上当前原文
      （原文被改写、字符区间越界）。下一步是**人工核对原文句**——
      重试取材解决不了，因为原文本身变了。

    两种成因在**编排、界面、审计、提交体**四处必须说同一句话：
    把出处失效写成取材失败，会让编码员去重试一个根本没坏的东西，
    也会让失败率统计把「原文改了」误报成「来源挂了」。

    它不是第四种数据可得性状态 —— 两种成因下这一栏都**不可确认、
    不进提交体**，只是待办的人与动作不同。
    """

    EXTRACTION = "extraction"  # 取材失败：取不到值 → 重试取材
    PROVENANCE = "provenance"  # 出处失效：值取到了但出处对不上 → 人工核对原文

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


class FieldState(str, Enum):
    """字段态：一个首页字段在业务生命周期中的位置。

    依据 spec.md「业务状态生命周期」：``unresolved → candidate →
    confirmed｜blank_with_reason → submitted → accepted``，失败支 ``failed``。
    迁移规则见 ``state/field_state.py``。
    """

    UNRESOLVED = "unresolved"
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    BLANK_WITH_REASON = "blank_with_reason"
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    FAILED = "failed"

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


class OrderState(str, Enum):
    """整单态：一份住院病历包在整体流程中的位置。

    依据 spec.md：``received → extracting → candidates_ready → confirming →
    submitting → submitted → accepted｜rejected｜pending_ack → replaying``。
    迁移规则见 ``state/order_state.py``。
    """

    RECEIVED = "received"
    EXTRACTING = "extracting"
    CANDIDATES_READY = "candidates_ready"
    CONFIRMING = "confirming"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    PENDING_ACK = "pending_ack"
    REPLAYING = "replaying"

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


class SourceOutcome(str, Enum):
    """来源级结果：取到了 / 整源失败。"""

    FILLED = "filled"
    FAILED = "failed"

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


#: 高风险栏位：改一处牵动全局的那几栏，界面单列标记并置顶，但**不自动确认**
#: （确认权只在编码员点「采纳 / 改写 / 留空并说明」时发生，见 ``confirm.py``）。
HIGH_RISK_FIELDS: tuple[str, ...] = ("主要诊断",)

#: 高风险标记（界面、审计行、待确认清单共用一个字串）。
RISK_LABEL = "高风险"


@dataclass
class SourceResult:
    """单个来源（住院登记 / 诊断表 / 结构化导出表 / 报告接口 …）的取材结果。

    失败必须带错误码；缺列导致的失败必须带缺失列名，不静默留空。

    ``remote_error_code`` 是**对端系统回执里的错误码，原样透出**（如报告接口回的
    ``LIS-2043``）。本产品的错误码（``E12xx``）回答「哪一类失败」，回执码回答
    「对端为什么拒」——信息科只拿到本产品码还得再问一轮厂商，拿到回执码就能直接定位。
    两者分开存，不把对端码改写成自己的码。
    """

    source_name: str
    status: SourceOutcome = SourceOutcome.FILLED
    row_count: int = 0
    missing_columns: list[str] = field(default_factory=list)
    error_code: str = ""
    message: str = ""
    remote_error_code: str = ""

    @property
    def failed(self) -> bool:
        return self.status is SourceOutcome.FAILED

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_name": self.source_name,
            "status": self.status.value,
            "row_count": self.row_count,
            "missing_columns": list(self.missing_columns),
            "error_code": self.error_code,
            "message": self.message,
            "remote_error_code": self.remote_error_code,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceResult":
        return cls(
            source_name=str(data.get("source_name", "")),
            status=SourceOutcome(data.get("status", SourceOutcome.FILLED.value)),
            row_count=int(data.get("row_count", 0)),
            missing_columns=[str(c) for c in data.get("missing_columns", [])],
            error_code=str(data.get("error_code", "")),
            message=str(data.get("message", "")),
            remote_error_code=str(data.get("remote_error_code", "")),
        )


def cell_text(value: Any) -> str:
    """单元格取值转文本。

    取数适配层与取材工具共用同一套取值口径：``datetime`` 统一 ``YYYY-MM-DD HH:MM``，
    ``date`` 统一 ``YYYY-MM-DD``，其余按 ``str().strip()`` 处理。

    口径不统一的后果很具体：xlsx 的日期时间是 ``datetime`` 对象，直接 ``str()``
    会得到 ``2026-03-02 09:20:00``，而 CSV 形态是 ``2026-03-02 09:20``，
    时间勾稽规则会误判。因此这一层放在 ``models.py``，三个取数形态与全部取材工具共用。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    return str(value).strip()


#: 归一化时剥掉的尾部 ICD 编码括注（``急性化脓性阑尾炎（K35.9）`` /
#: ``腹腔镜下阑尾切除术（47.07）`` / ``结肠癌（435600）``）。
#:
#: 只认**编码形态**：字母起头的 ICD-10（K35.9 / C16000）、点分式 ICD-9-CM-3
#: （47.07）、纯数字 4–6 位（435600）。像「（穿孔性）」「（3 级）」这种临床限定
#: 一律保留 —— 那是结论的一部分，剥掉会把两个不同结论当成同一个。
CODE_SUFFIX_RE = re.compile(
    r"[（(]\s*(?:[A-Za-z]\d{2,6}(?:\.\d{1,3})?|\d{2}\.\d{2,3}|\d{4,6})\s*[)）]\s*$"
)
WHITESPACE_RE = re.compile(r"[\s　]+")


def normalize_conclusion(value: Any) -> str:
    """取值归一：去空白、剥掉尾部 ICD 编码括注。

    **为什么要归一**：结构化来源常把编码挂在结论后面
    （「急性化脓性阑尾炎（穿孔性）（K35.9）」），文书只给结论
    （「急性化脓性阑尾炎（穿孔性）」）—— 两者是**同一个结论的两种写法**。
    按原文去重会把它们当成两个取值，于是「主要诊断唯一」这类规则会把一份
    填得对的首页误判成「有两个主要诊断」。

    归一口径放在 ``models.py``（与 ``cell_text`` 同层）：跨来源一致性比对
    （``tools/consistency.py``）与守门唯一性规则（``guard/rules.py``）必须
    用**同一套**归一 —— 两处各写一份，迟早会分叉成「一处说一致、一处说冲突」。
    """
    text = cell_text(value)
    text = CODE_SUFFIX_RE.sub("", text)
    return WHITESPACE_RE.sub("", text)


@dataclass(frozen=True)
class Evidence:
    """出处锚点：文书 / 表格 + 行号 + 字符区间 + 原文句。

    ``doc_text[char_start:char_end] == quote`` 是锚点可回放的不变量。
    """

    doc_type: str
    doc_id: str
    line_no: int
    char_start: int
    char_end: int
    quote: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_type": self.doc_type,
            "doc_id": self.doc_id,
            "line_no": self.line_no,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "quote": self.quote,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Evidence":
        return cls(
            doc_type=str(data.get("doc_type", "")),
            doc_id=str(data.get("doc_id", "")),
            line_no=int(data.get("line_no", 0)),
            char_start=int(data.get("char_start", 0)),
            char_end=int(data.get("char_end", 0)),
            quote=str(data.get("quote", "")),
        )

    def locator(self) -> str:
        """人可读定位串，用于界面「回跳原文」。"""
        return f"{self.doc_type}（{self.doc_id}）第 {self.line_no} 行 字符 {self.char_start}-{self.char_end}"


@dataclass
class FieldCandidate:
    """一个首页字段的候选值 + 出处 + 依据 + 状态。"""

    field_name: str
    value: Optional[str]
    status: FieldStatus
    evidence: Optional[Evidence] = None
    basis: str = ""
    basis_kind: str = "明文"  # 明文 | 经验推断
    confidence: float = 0.0
    source_tool: str = ""
    note: str = ""
    #: 该栏存在**两套口径取值并列**（如首页主诊断 ≠ 医保结算清单主诊断），
    #: 须人工裁定：工具只把两份值摆出来，不自动择一（依据
    #: ``domain/dictionaries/医保结算清单字段规范.md §4``）。
    #: 它不是第四种数据可得性状态 —— 值仍取到了（``filled``），
    #: 但这一栏**不许被自动采用**，须由人裁定后才进提交体。
    needs_adjudication: bool = False
    #: 取值失败时的**成因**（只在 ``status`` 为 ``failed`` 时有意义）：
    #: ``extraction`` = 取材失败（取不到值，下一步重试取材）；
    #: ``provenance`` = 出处失效（值取到了但出处锚点对不上当前原文，
    #: 下一步人工核对原文句）。原因不同，**下一步动作也不同**，
    #: 因此界面文案与失败率统计必须分开，不能一律记成「取材失败」。
    failure_cause: Optional[FailureCause] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "value": self.value,
            "status": self.status.value,
            "evidence": self.evidence.to_dict() if self.evidence else None,
            "basis": self.basis,
            "basis_kind": self.basis_kind,
            "confidence": self.confidence,
            "source_tool": self.source_tool,
            "note": self.note,
            "needs_adjudication": self.needs_adjudication,
            "failure_cause": self.failure_cause.value if self.failure_cause else "",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FieldCandidate":
        evidence = data.get("evidence")
        raw_cause = str(data.get("failure_cause") or "")
        return cls(
            field_name=str(data.get("field_name", "")),
            value=data.get("value"),
            status=FieldStatus(data.get("status", FieldStatus.FILLED.value)),
            evidence=Evidence.from_dict(evidence) if evidence else None,
            basis=str(data.get("basis", "")),
            basis_kind=str(data.get("basis_kind", "明文")),
            confidence=float(data.get("confidence", 0.0)),
            source_tool=str(data.get("source_tool", "")),
            note=str(data.get("note", "")),
            needs_adjudication=bool(data.get("needs_adjudication", False)),
            failure_cause=FailureCause(raw_cause) if raw_cause else None,
        )

    def with_status(self, status: "FieldStatus | str", *, note: Optional[str] = None) -> "FieldCandidate":
        """换状态后返回新候选；failed ↔ absent 抛 ``TristateViolationError``（带字段名）。"""
        target = FieldStatus(status)
        if not self.status.can_transition_to(target):
            raise TristateViolationError(self.status, target, self.field_name)
        return replace(self, status=target, note=self.note if note is None else note)


@dataclass
class Document:
    """一份自由文书（出院记录 / 手术记录 / 病理报告 …）。"""

    doc_type: str
    doc_id: str
    text: str
    encoding: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_type": self.doc_type,
            "doc_id": self.doc_id,
            "text": self.text,
            "encoding": self.encoding,
            "chars": len(self.text),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Document":
        return cls(
            doc_type=str(data.get("doc_type", "")),
            doc_id=str(data.get("doc_id", "")),
            text=str(data.get("text", "")),
            encoding=str(data.get("encoding", "")),
        )


@dataclass
class StructuredTable:
    """一份结构化来源（住院病案首页导出表 / 住院登记 / 诊断表 …）。"""

    name: str
    doc_id: str
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    skipped_rows: int = 0
    status: str = "filled"  # filled | failed
    missing_columns: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: 列存在但整列取不到值（来源中确无，与「列都没取到」的 failed 分开）。
    empty_columns: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "doc_id": self.doc_id,
            "columns": list(self.columns),
            "rows": [dict(row) for row in self.rows],
            "skipped_rows": self.skipped_rows,
            "status": self.status,
            "missing_columns": list(self.missing_columns),
            "notes": list(self.notes),
            "empty_columns": list(self.empty_columns),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StructuredTable":
        return cls(
            name=str(data.get("name", "")),
            doc_id=str(data.get("doc_id", "")),
            columns=[str(c) for c in data.get("columns", [])],
            rows=[dict(row) for row in data.get("rows", [])],
            skipped_rows=int(data.get("skipped_rows", 0)),
            status=str(data.get("status", "filled")),
            missing_columns=[str(c) for c in data.get("missing_columns", [])],
            notes=[str(n) for n in data.get("notes", [])],
            empty_columns=[str(c) for c in data.get("empty_columns", [])],
        )


@dataclass
class CasePackage:
    """一份住院病历包的统一内部结构。

    三种取数形态（HIS 只读视图 / 文件投递 / 报告接口）最终都收敛到本结构。
    ``source_results`` 记录每个来源各自的成败，失败来源可查、不静默。
    """

    inpatient_no: str = ""
    case_no: str = ""
    admission_time: str = ""
    discharge_time: str = ""
    documents: list[Document] = field(default_factory=list)
    tables: list[StructuredTable] = field(default_factory=list)
    reports: list[dict[str, Any]] = field(default_factory=list)
    source_kind: str = "file_drop"
    warnings: list[str] = field(default_factory=list)
    source_results: list[SourceResult] = field(default_factory=list)

    def document_by_type(self, doc_type: str) -> Optional[Document]:
        for doc in self.documents:
            if doc.doc_type == doc_type:
                return doc
        return None

    def table_by_name(self, name: str) -> Optional[StructuredTable]:
        for table in self.tables:
            if table.name == name:
                return table
        return None

    def failed_sources(self) -> list[SourceResult]:
        """失败的来源清单（缺列、连不上、超时等）。"""
        return [result for result in self.source_results if result.failed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "admission_time": self.admission_time,
            "discharge_time": self.discharge_time,
            "source_kind": self.source_kind,
            "documents": [d.to_dict() for d in self.documents],
            "tables": [t.to_dict() for t in self.tables],
            "reports": [dict(report) for report in self.reports],
            "warnings": list(self.warnings),
            "source_results": [result.to_dict() for result in self.source_results],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CasePackage":
        return cls(
            inpatient_no=str(data.get("inpatient_no", "")),
            case_no=str(data.get("case_no", "")),
            admission_time=str(data.get("admission_time", "")),
            discharge_time=str(data.get("discharge_time", "")),
            documents=[Document.from_dict(d) for d in data.get("documents", [])],
            tables=[StructuredTable.from_dict(t) for t in data.get("tables", [])],
            reports=[dict(report) for report in data.get("reports", [])],
            source_kind=str(data.get("source_kind", "file_drop")),
            warnings=[str(w) for w in data.get("warnings", [])],
            source_results=[SourceResult.from_dict(r) for r in data.get("source_results", [])],
        )
