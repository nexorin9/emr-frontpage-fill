"""出处锚定：把抽取结果锚到「文书 + 行号 + 字符区间」，并随原文校验。

病历文书没有像素坐标系，因此锚点空间不是 bbox，而是**句子 + 位置**：
文书类型 / 文书标识 / 行号 / 字符区间 / 原文句（``models.Evidence``）。

机制来源（``github_ref/MedRAX/medrax/tools/grounding.py:140-190``）：
源产品的「短语定位」工具吃一张胸片 + 一个医学短语，交回该短语在影像里的
归一化 bbox（模型坐标与原图坐标两套），并把「找到 / 没找到 / 出错」分成
``completed`` / ``completed_no_finding`` / ``failed`` 三种 ``analysis_status``，
出错时另给 ``error_details``。本轮把这套机制从**影像坐标系**搬到**文书坐标系**：

=========================== ==================================================
源产品（胸片）              本产品（病历文书）
=========================== ==================================================
``image_path``              病历包 ``CasePackage``
``phrase``                 候选值 / 首页字段名
``bounding_boxes``（两套）  ``Evidence``（文书 + 行号 + 字符区间 + 原文句）
``visualization_path``      回跳原文窗口（高亮锚定句）+ 锚点回放 JSON
``completed``               锚点校验通过 ``verified``
``completed_no_finding``    来源中确无该取值 ``no_anchor``
``failed`` + ``error_details`` 锚点校验失败 ``drifted`` / ``out_of_range`` /
                             ``source_missing``（带错误码与原文对照）
=========================== ==================================================

**为什么区间必须随原文校验**：病历包会被重投、原文会被改写（补录、换页、
系统重新导出）。锚点记的是「当时那句原文在原文里的位置」—— 原文一改，
同一个区间指向的可能是另一句话。区间本身不会报错（切片照样切得出来），
但它指向的内容已经不是那一栏的依据了。因此**每次回放都重新校验**：区间里的
内容与锚定句逐字相等才算数；不等就**显式标记锚点漂移**，绝不静默把区间挪到
「差不多」的位置 —— 挪了之后锚点自洽，却指向别的内容。

**字符区间是权威锚，行号是给人看的导航**：区间落在哪一行才对得上原文，
行号错了不改变「这句话确实在这个位置」这一事实。因此行号与区间不一致时
标 ``line_mismatch`` 并写进结论，**不**把一次可回放的锚点判成漂移；
同一句在文书中出现多次时标 ``ambiguous_quote``，提醒人工确认是不是同一处。

**2 步回放**：字段 → 出处 → 原文句。编码员在表格里点一行，右栏给出处，
再点「回跳原文」即见原句并高亮 —— 中间不隔第三步。本模块的
``replay_field_anchor`` 就是这条路径的程序化入口：它返回**逐步的回放轨迹**
（``ReplayStep``），因此「2 步内可达」可以被断言，而不只是嘴上说说。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field

from ..errors import ErrorCode
from ..models import (
    CasePackage,
    Document,
    Evidence,
    FailureCause,
    FieldCandidate,
    StructuredTable,
    cell_text,
)
from ..source_tristate import (
    SOURCE_STATUS_COMPLETED,
    SOURCE_STATUS_COMPLETED_NO_FINDING,
    SOURCE_STATUS_FAILED,
    SOURCE_STATUS_VALUES,
)
from .base import BaseTool, ToolArgs, ToolResult
from .structured_source import row_evidence


class AnchorStatus(str, Enum):
    """锚点校验结论。

    前两档对应源产品 grounding 工具的 ``completed`` / ``completed_no_finding``，
    后三档对应它的 ``failed``（失败原因不同，处置动作也不同）。
    """

    VERIFIED = "verified"  # 区间内内容与锚定句逐字相等
    NO_ANCHOR = "no_anchor"  # 来源中确无该取值，无法建立锚点
    DRIFTED = "drifted"  # 原文被改写：区间内内容与锚定句不一致
    OUT_OF_RANGE = "out_of_range"  # 区间越界（原文长度变了 / 行号越界）
    SOURCE_MISSING = "source_missing"  # 锚点指向的来源不在包里

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value

    @property
    def ok(self) -> bool:
        """锚点是否可用（可回放）。"""
        return self is AnchorStatus.VERIFIED

    @property
    def failed(self) -> bool:
        """是否失败支（漂移 / 越界 / 来源缺失）。"""
        return self in (
            AnchorStatus.DRIFTED,
            AnchorStatus.OUT_OF_RANGE,
            AnchorStatus.SOURCE_MISSING,
        )


#: 锚点结论 → 源产品三态词汇的对应关系。
#:
#: 这张表把「源产品 grounding 工具的三态」与「本轮锚点校验结论」钉在一起：
#: 锚点工具是源产品 ``grounding`` 机制在本轮的直接领养，结论词换了
#: （``verified`` / ``no_anchor`` / 三个失败原因），**语义档位没换** ——
#: 「校验通过」＝ 源的 ``completed``，「来源中确无」＝ 源的
#: ``completed_no_finding``，三个失败原因同属源的 ``failed``。
#:
#: 表里的每个源词汇都必须在本轮登记的源词表内（``source_tristate``），
#: 否则就是拿一个不存在的机制当依据 —— 这条断言在导入时就会炸。
ANCHOR_STATUS_SOURCE_STATUS: dict[AnchorStatus, str] = {
    AnchorStatus.VERIFIED: SOURCE_STATUS_COMPLETED,
    AnchorStatus.NO_ANCHOR: SOURCE_STATUS_COMPLETED_NO_FINDING,
    AnchorStatus.DRIFTED: SOURCE_STATUS_FAILED,
    AnchorStatus.OUT_OF_RANGE: SOURCE_STATUS_FAILED,
    AnchorStatus.SOURCE_MISSING: SOURCE_STATUS_FAILED,
}

_unknown_source_statuses = sorted(
    {value for value in ANCHOR_STATUS_SOURCE_STATUS.values()}
    - set(SOURCE_STATUS_VALUES)
)
if _unknown_source_statuses:  # pragma: no cover - 词表漂移时的显式失败
    raise RuntimeError(
        "锚点结论引用了本轮未登记的源产品三态词汇："
        f"{_unknown_source_statuses}（已登记：{list(SOURCE_STATUS_VALUES)}）"
    )


@dataclass(frozen=True)
class AnchorCheck:
    """一次锚点校验的结论。"""

    status: AnchorStatus
    reason: str
    expected: str = ""  # 锚点记录的原文句
    actual: str = ""  # 当前原文在该区间的实际内容
    doc_type: str = ""
    doc_id: str = ""
    line_no: int = 0
    char_start: int = 0
    char_end: int = 0
    error_code: str = ""
    #: 行号与字符区间不在同一行（锚点仍可用，按字符区间定位）。
    line_mismatch: bool = False
    #: 同一句在来源里出现多次，人工核对时要看是不是同一处。
    ambiguous_quote: bool = False

    @property
    def ok(self) -> bool:
        return self.status is AnchorStatus.VERIFIED

    @property
    def failed(self) -> bool:
        """是否失败支（漂移 / 越界 / 来源缺失）。"""
        return self.status.failed

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "expected": self.expected,
            "actual": self.actual,
            "doc_type": self.doc_type,
            "doc_id": self.doc_id,
            "line_no": self.line_no,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "error_code": self.error_code,
            "line_mismatch": self.line_mismatch,
            "ambiguous_quote": self.ambiguous_quote,
        }


@dataclass(frozen=True)
class ReplayStep:
    """回放的一步。"""

    index: int
    action: str
    description: str
    target: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "action": self.action,
            "description": self.description,
            "target": self.target,
        }


@dataclass
class AnchorResolution:
    """一次 2 步回放的结果。"""

    field_name: str
    value: str = ""
    evidence: Optional[Evidence] = None
    check: Optional[AnchorCheck] = None
    document: Optional[Document] = None
    table: Optional[StructuredTable] = None
    quote: str = ""  # 回放终点：原文句（锚点未通过校验时为空）
    line_text: str = ""  # 锚定句所在的整行（给人看的上下文）
    steps: list[ReplayStep] = field(default_factory=list)
    reason: str = ""

    @property
    def step_count(self) -> int:
        """回放用了几步（成功路径恒为 2）。"""
        return len(self.steps)

    @property
    def replayed(self) -> bool:
        """是否已回放到原文句。"""
        return bool(self.quote) and self.check is not None and self.check.ok

    @property
    def status(self) -> AnchorStatus:
        if self.check is None:
            return AnchorStatus.NO_ANCHOR
        return self.check.status

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "value": self.value,
            "status": self.status.value,
            "reason": self.reason,
            "replayed": self.replayed,
            "step_count": self.step_count,
            "steps": [step.to_dict() for step in self.steps],
            "evidence": self.evidence.to_dict() if self.evidence else None,
            "check": self.check.to_dict() if self.check else None,
            "quote": self.quote,
            "line_text": self.line_text,
            "line_no": self.evidence.line_no if self.evidence else 0,
            "char_start": self.evidence.char_start if self.evidence else 0,
            "char_end": self.evidence.char_end if self.evidence else 0,
            "doc_type": self.evidence.doc_type if self.evidence else "",
            "doc_id": self.evidence.doc_id if self.evidence else "",
        }


# —— 行与偏移 ——


def line_span(text: str, line_no: int) -> Optional[tuple[int, int]]:
    """取第 ``line_no`` 行（1 起）的字符区间 ``[start, end)``（不含换行符）。

    行号不存在时返回 ``None``，由调用方显式提示，不静默改写。
    口径与取材工具产出锚点时用的 ``splitlines(keepends=True)`` 一致。
    """
    if line_no < 1:
        return None
    start = 0
    for index, raw in enumerate(text.splitlines(keepends=True), start=1):
        content = raw.rstrip("\r\n")
        end = start + len(content)
        if index == line_no:
            return (start, end)
        start += len(raw)
    return None


def line_of_offset(text: str, offset: int) -> tuple[int, int]:
    """全局字符偏移落在哪一行，返回 ``(行号, 行起始偏移)``。"""
    last = (1, 0)
    start = 0
    for index, raw in enumerate(text.splitlines(keepends=True), start=1):
        end = start + len(raw)
        if offset < end:
            return index, start
        last = (index, start)
        start = end
    return last


# —— 来源定位 ——


def find_document(evidence: Evidence, package: CasePackage) -> Optional[Document]:
    """按锚点找文书：先按文书标识，再按文书类型。"""
    for doc in package.documents:
        if evidence.doc_id and doc.doc_id == evidence.doc_id:
            return doc
    for doc in package.documents:
        if doc.doc_type == evidence.doc_type:
            return doc
    return None


def find_table(evidence: Evidence, package: CasePackage) -> Optional[StructuredTable]:
    """按锚点找结构化来源表：先按表标识，再按表名。"""
    for table in package.tables:
        if evidence.doc_id and table.doc_id == evidence.doc_id:
            return table
    for table in package.tables:
        if table.name == evidence.doc_type:
            return table
    return None


def locate_value_in_document(document: Document, value: str) -> Optional[Evidence]:
    """在文书正文里定位取值，返回首个命中的锚点。

    这是源产品「短语 → 位置」在文书上的对应物：病历没有 bbox，
    位置就是「第几行 + 字符区间」。
    """
    if not value:
        return None
    index = document.text.find(value)
    if index < 0:
        return None
    line_no, _start = line_of_offset(document.text, index)
    return Evidence(
        doc_type=document.doc_type,
        doc_id=document.doc_id,
        line_no=line_no,
        char_start=index,
        char_end=index + len(value),
        quote=value,
    )


def locate_value_in_table(table: StructuredTable, value: str) -> Optional[Evidence]:
    """在结构化来源里定位取值（整格相等），返回行锚点。"""
    if not value:
        return None
    for index, row in enumerate(table.rows):
        for column, cell in row.items():
            if str(column).startswith("__"):
                continue
            if cell_text(cell) == value:
                return row_evidence(table, index, row, str(column))
    return None


def locate_value(
    package: CasePackage,
    value: str,
    *,
    doc_type: str = "",
) -> Optional[Evidence]:
    """在整包里定位取值并建立锚点（**文书优先**）。

    文书优先的理由：编码员要核对的是原句，出处面板也是按文书给的；
    结构化来源里的同一取值排在其后。
    """
    for doc in package.documents:
        if doc_type and doc.doc_type != doc_type:
            continue
        found = locate_value_in_document(doc, value)
        if found is not None:
            return found
    for table in package.tables:
        if doc_type and table.name != doc_type:
            continue
        found = locate_value_in_table(table, value)
        if found is not None:
            return found
    return None


# —— 锚点校验 ——


def _failure_cause_of(status: AnchorStatus) -> FailureCause:
    """锚点校验失败的成因。

    三种锚点失败里，**漂移 / 越界**的成因是「出处失效」：值当时取到了，
    但原文后来被改了 —— 那是**文书被改**，不是来源读不动。该提示编码员
    「回原文核对该句」；写成「取材失败」会让他去重试一个根本没坏的东西。

    **来源缺失**则相反：锚点指向的文书根本不在包里，属于来源侧的问题
    （未投递 / 读不动），重试取材才是对的动作 —— 记成取材失败。
    """
    if status in (AnchorStatus.DRIFTED, AnchorStatus.OUT_OF_RANGE):
        return FailureCause.PROVENANCE
    return FailureCause.EXTRACTION


def verify_anchor_in_document(evidence: Evidence, document: Document) -> AnchorCheck:
    """按当前原文校验文书锚点。"""
    text = document.text
    start, end = evidence.char_start, evidence.char_end
    common = {
        "doc_type": evidence.doc_type,
        "doc_id": evidence.doc_id,
        "line_no": evidence.line_no,
        "char_start": start,
        "char_end": end,
        "expected": evidence.quote,
    }
    if start < 0 or end > len(text) or start >= end:
        return AnchorCheck(
            status=AnchorStatus.OUT_OF_RANGE,
            reason=(
                f"锚点区间 {start}-{end} 超出原文长度 {len(text)}"
                "（原文可能被改写、截断，或锚点区间本身非法）"
            ),
            error_code=ErrorCode.ANCHOR_OUT_OF_RANGE.value,
            **common,
        )
    actual = text[start:end]
    if actual != evidence.quote:
        return AnchorCheck(
            status=AnchorStatus.DRIFTED,
            reason=(
                "原文已被改写：该区间当前内容与锚定原文句不一致。"
                "区间保持原样，不静默挪到别处 —— 请人工核对该句"
            ),
            actual=actual,
            error_code=ErrorCode.ANCHOR_DRIFTED.value,
            **common,
        )
    span = line_span(text, evidence.line_no)
    line_mismatch = span is None or not (span[0] <= start and end <= span[1])
    ambiguous = text.count(evidence.quote) > 1
    reason = "锚点校验通过：区间内内容与锚定原文句逐字相等"
    if line_mismatch:
        reason += f"；行号（第 {evidence.line_no} 行）与字符区间不在同一行，按字符区间定位"
    if ambiguous:
        reason += "；该句在本文书中出现多次，人工核对时请确认是同一处"
    return AnchorCheck(
        status=AnchorStatus.VERIFIED,
        reason=reason,
        actual=actual,
        line_mismatch=line_mismatch,
        ambiguous_quote=ambiguous,
        **common,
    )


def _row_of(table: StructuredTable, row_no: int) -> Optional[dict[str, Any]]:
    """取表里第 ``row_no`` 数据行（行号取自 ``__meta__.row_no``）。"""
    for index, row in enumerate(table.rows):
        meta = row.get("__meta__") or {}
        actual = int(meta.get("row_no") or (index + 1))
        if actual == row_no:
            return row
    return None


def _cell_text_of(row: dict[str, Any], value: str) -> Optional[str]:
    """行内取与给定取值逐字相等的单元格文本。"""
    for column, cell in row.items():
        if str(column).startswith("__"):
            continue
        text = cell_text(cell)
        if text == value:
            return text
    return None


def verify_anchor_in_table(evidence: Evidence, table: StructuredTable) -> AnchorCheck:
    """按当前表格校验行锚点。"""
    common = {
        "doc_type": evidence.doc_type,
        "doc_id": evidence.doc_id,
        "line_no": evidence.line_no,
        "char_start": evidence.char_start,
        "char_end": evidence.char_end,
        "expected": evidence.quote,
    }
    row = _row_of(table, evidence.line_no)
    if row is None:
        return AnchorCheck(
            status=AnchorStatus.OUT_OF_RANGE,
            reason=f"锚点行号（第 {evidence.line_no} 行）已不在表「{table.name}」中",
            error_code=ErrorCode.ANCHOR_OUT_OF_RANGE.value,
            **common,
        )
    cell = _cell_text_of(row, evidence.quote)
    if cell is None:
        return AnchorCheck(
            status=AnchorStatus.DRIFTED,
            reason=(
                f"表「{table.name}」第 {evidence.line_no} 行已无此取值"
                "（表格内容被改写），区间保持原样，请人工核对"
            ),
            error_code=ErrorCode.ANCHOR_DRIFTED.value,
            **common,
        )
    start, end = evidence.char_start, evidence.char_end
    if not (0 <= start <= end <= len(cell)):
        return AnchorCheck(
            status=AnchorStatus.OUT_OF_RANGE,
            reason=(
                f"锚点区间 {start}-{end} 超出单元格取值长度 {len(cell)}"
                "（取值已被截断或改写）"
            ),
            error_code=ErrorCode.ANCHOR_OUT_OF_RANGE.value,
            **common,
        )
    actual = cell[start:end]
    if actual != evidence.quote:
        return AnchorCheck(
            status=AnchorStatus.DRIFTED,
            reason="单元格取值已被改写：区间内内容与锚定原文句不一致",
            actual=actual,
            error_code=ErrorCode.ANCHOR_DRIFTED.value,
            **common,
        )
    return AnchorCheck(
        status=AnchorStatus.VERIFIED,
        reason="锚点校验通过：区间内内容与锚定原文句逐字相等",
        actual=actual,
        **common,
    )


def verify_anchor(evidence: Evidence, package: CasePackage) -> AnchorCheck:
    """按当前原文校验锚点（文书锚点与表格行锚点各走各的口径）。"""
    document = find_document(evidence, package)
    if document is not None:
        return verify_anchor_in_document(evidence, document)
    table = find_table(evidence, package)
    if table is not None:
        return verify_anchor_in_table(evidence, table)
    return AnchorCheck(
        status=AnchorStatus.SOURCE_MISSING,
        reason=(
            f"锚点指向的来源「{evidence.doc_type}（{evidence.doc_id}）」不在本包里，"
            "无法校验（该来源可能未投递或整源读取失败）"
        ),
        doc_type=evidence.doc_type,
        doc_id=evidence.doc_id,
        line_no=evidence.line_no,
        char_start=evidence.char_start,
        char_end=evidence.char_end,
        expected=evidence.quote,
        error_code=ErrorCode.ANCHOR_SOURCE_MISSING.value,
    )


# —— 2 步回放 ——


def _pick_candidate(
    candidates: list[FieldCandidate],
    field_name: str,
    value: Optional[str],
) -> Optional[FieldCandidate]:
    """从候选池里挑一个要回放的：先按取值精确匹配，再按字段名。"""
    if value:
        for candidate in candidates:
            if candidate.field_name == field_name and candidate.value == value:
                return candidate
    for candidate in candidates:
        if candidate.field_name == field_name:
            return candidate
    return None


def replay_field_anchor(
    field_name: str,
    candidates: list[FieldCandidate],
    package: CasePackage,
    *,
    value: Optional[str] = None,
) -> AnchorResolution:
    """2 步回放入口：字段 → 出处 → 原文句。

    返回值里带**逐步轨迹**（``steps``），因此「2 步内可达」可被断言：
    成功路径恒为两步 —— 第 1 步从字段定位到出处锚点，第 2 步从锚点回放回
    原文句。锚点校验不通过时**不返回原文句**（回放未完成），但仍返回
    校验结论与该行的当前内容，供人工核对。
    """
    candidate = _pick_candidate(candidates, field_name, value)
    if candidate is None:
        return AnchorResolution(
            field_name=field_name,
            value=value or "",
            reason=f"本单没有「{field_name}」的候选值，无从回放",
        )

    evidence = candidate.evidence
    if evidence is None:
        return AnchorResolution(
            field_name=field_name,
            value=candidate.value or "",
            reason=(
                f"「{field_name}」这条候选没有出处锚点"
                "（取自结构化来源且未带行号），无法回放到原文句"
            ),
        )

    steps = [
        ReplayStep(
            index=1,
            action="字段 → 出处",
            description=f"从「{field_name}」这一栏定位到它的出处锚点",
            target=evidence.locator(),
        )
    ]
    check = verify_anchor(evidence, package)
    document = find_document(evidence, package)
    table = find_table(evidence, package)

    quote = ""
    line_text = ""
    if document is not None:
        span = line_span(document.text, evidence.line_no)
        if span is not None:
            line_text = document.text[span[0] : span[1]]
    elif table is not None:
        row = _row_of(table, evidence.line_no)
        if row is not None:
            line_text = " ｜ ".join(
                f"{column}={cell_text(cell)}"
                for column, cell in row.items()
                if not str(column).startswith("__") and cell_text(cell)
            )

    if check.ok:
        quote = evidence.quote
        steps.append(
            ReplayStep(
                index=2,
                action="出处 → 原文句",
                description="按锚点区间回放原文句并高亮",
                target=quote,
            )
        )
        reason = check.reason
    else:
        reason = check.reason

    return AnchorResolution(
        field_name=field_name,
        value=candidate.value or "",
        evidence=evidence,
        check=check,
        document=document,
        table=table,
        quote=quote,
        line_text=line_text,
        steps=steps,
        reason=reason,
    )


def replay_all_anchors(
    candidates: list[FieldCandidate],
    package: CasePackage,
) -> list[AnchorResolution]:
    """把所有带锚点的候选逐条回放（每个字段取第一条带锚点的候选）。"""
    seen: set[str] = set()
    resolutions: list[AnchorResolution] = []
    for candidate in candidates:
        if candidate.evidence is None or candidate.field_name in seen:
            continue
        seen.add(candidate.field_name)
        resolutions.append(replay_field_anchor(candidate.field_name, candidates, package))
    return resolutions


# —— 工具 ——


class AnchorQuery(ToolArgs):
    """出处锚定入参契约。"""

    field_name: str = Field(..., description="要锚定的首页字段名，如 主要诊断")
    value: str = Field(..., description="要定位到原文的候选值，如 急性化脓性阑尾炎（穿孔性）")
    doc_type: str = Field(
        "",
        description="限定在某类来源里找（如 出院记录）；为空则全包找（文书优先）",
    )
    expected: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "已记录的锚点（可选）：{doc_type, doc_id, line_no, char_start, char_end, quote}；"
            "给了就按它随原文校验，不重新定位"
        ),
    )


class EvidenceAnchorTool(BaseTool):
    """出处锚定工具：建立锚点，并随原文校验。

    两条路径：

    - **建立锚点**（不给 ``expected``）：在病历包里定位该取值，返回
      「文书 + 行号 + 字符区间 + 原文句」；
    - **校验锚点**（给 ``expected``）：按当前原文校验已记录的锚点 ——
      原文被改写、区间越界、来源缺失都**显式失败**，不静默改区间。

    三态口径：锚点校验通过 → ``filled``；来源中确无该取值 → ``absent``；
    锚点校验失败（漂移 / 越界 / 来源缺失）→ ``failed``（带错误码）。
    """

    name = "evidence_anchor"
    description = (
        "把候选值锚定到病历原文（文书 + 行号 + 字符区间 + 原文句），"
        "并随当前原文校验：原文被改写、区间越界或来源缺失时显式报错，不静默改区间。"
    )
    args_schema = AnchorQuery

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = AnchorQuery.model_validate(args.model_dump() if isinstance(args, BaseModel) else args)

        expected = _evidence_from_dict(query.expected) if query.expected else None
        if expected is not None:
            check = verify_anchor(expected, case)
            if not check.ok:
                return ToolResult.failed(
                    error_code=check.error_code or ErrorCode.ANCHOR_DRIFTED.value,
                    reason=check.reason,
                    field_name=query.field_name,
                    value=query.value,
                    anchor_status=check.status.value,
                    failure_cause=_failure_cause_of(check.status).value,
                    check=check.to_dict(),
                )
            evidence = expected
        else:
            evidence = locate_value(case, query.value, doc_type=query.doc_type)
            if evidence is None:
                return ToolResult.absent(
                    reason=(
                        f"来源中确无「{query.value}」：全包文书与结构化来源里都定位不到，"
                        "无法建立出处锚点"
                    ),
                    field_name=query.field_name,
                    value=query.value,
                    anchor_status=AnchorStatus.NO_ANCHOR.value,
                )
            check = verify_anchor(evidence, case)

        candidate = self.build_candidate(
            query.field_name,
            query.value,
            evidence=evidence,
            basis=(
                "出处锚点（随原文校验）：区间内原文与锚定原文句逐字相等 —— "
                f"{evidence.locator()}"
            ),
            confidence=1.0,
            note=(
                f"锚点校验通过（{check.reason}）；"
                "回放 2 步：字段 → 出处 → 原文句"
            ),
        )
        return ToolResult.filled(
            [candidate],
            field_name=query.field_name,
            value=query.value,
            anchor_status=check.status.value,
            check=check.to_dict(),
            steps=[
                {"index": 1, "action": "字段 → 出处", "target": evidence.locator()},
                {"index": 2, "action": "出处 → 原文句", "target": evidence.quote},
            ],
        )


def _evidence_from_dict(data: dict[str, Any]) -> Evidence:
    """从 dict 还原锚点（缺字段按 0 / 空串处理，不静默改写已有值）。"""
    return Evidence(
        doc_type=str(data.get("doc_type", "")),
        doc_id=str(data.get("doc_id", "")),
        line_no=int(data.get("line_no", 0)),
        char_start=int(data.get("char_start", 0)),
        char_end=int(data.get("char_end", 0)),
        quote=str(data.get("quote", "")),
    )


__all__ = [
    "AnchorCheck",
    "AnchorQuery",
    "AnchorResolution",
    "AnchorStatus",
    "EvidenceAnchorTool",
    "ReplayStep",
    "find_document",
    "find_table",
    "line_of_offset",
    "line_span",
    "locate_value",
    "locate_value_in_document",
    "locate_value_in_table",
    "replay_all_anchors",
    "replay_field_anchor",
    "verify_anchor",
    "verify_anchor_in_document",
    "verify_anchor_in_table",
]
