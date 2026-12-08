"""取材工具⑦：主要手术的选择与排序（国卫办医发〔2016〕24号 第二十二条）。

前面六类取材工具解决的是「取到了什么」：查表拿到结构化取值、从文书抽到要素、
查字典拿到编码、护栏挡住口径混用、一致性比对把打架的取值并列、主要诊断给候选。
本工具解决的是**「这一栏该填哪一条、按什么顺序填」**。

**为什么主要手术这一栏有明文依据，而主要诊断没有**：
《住院病案首页数据填写质量规范（暂行）》（国卫办医发〔2016〕24号）第二十二条规范了
主要手术的**选择与排序**（手术及操作按时间先后排序，主要手术填在首位）；
但主要诊断的选取（「病情最复杂 / 资源消耗最多」）没有同等颗粒度的条文
（见 ``spec.md``「判不了的判定」①）。因此本栏的候选标 ``basis_kind="明文"``，
而主要诊断那一栏标「经验推断」—— 两者的差别在代码里是能看出来的。

**本工具做四件事**：

1. **采集整张手术单子** —— 结构化来源（手术操作表 / 带手术名称的医嘱执行表）
   与文书（出院记录「手术操作」节 / 手术记录「手术名称」标注行）里的**全部**手术
   条目合并成一份清单（同名合并、旁证来源留痕）。排序看的是整张单子，不是第一条。
2. **排序** —— 手术及操作按**手术时间先后**排序（日期缺失的排在后面并留痕）。
3. **判定主手术** —— 先看来源自己标没标「主要标识」（院内导出表里的主要项标志）；
   来源没标或标了多条时，**语义判断才真的需要模型**（哪一条是主手术，
   例如「剖腹探查」之后改做的「阑尾切除」）。模型不可达时退回文书首行；
   两条路都没有 → **判不了**，落 ``failed``，不臆造。
4. **规则校验（不静默通过）** —— 两条规则逐条给判定：

   - **R-A 主手术在首行**：来源把主手术标在第 N 行（N>1）时，首页须把它移到首位；
     本工具已置首，但要把「来源顺序与首页要求不一致」摆出来让人核对。
   - **R-B 主手术与主要诊断有对应关系**：手术与主要诊断应落在同一部位。
     判定是**三值**的：对应 / 不对应 / **判不了** —— 探查、引流一类的支持性手术
     与诊断部位本来就不必然一致，判不了就说判不了，不硬凑一个「不对应」。

**三态**：

- ``absent`` —— 本次住院**没有手术 / 操作记录**（结构化来源与文书都没有）→
  主手术留空（按 ``-`` 填），**不臆造**；
- ``failed`` —— 手术来源整源失败（字段改名等）/ 模型不可达且来源也定不了主手术 /
  模型给出的排序不是来源手术项的排列；
- ``filled`` —— 取到候选，规则判定逐条写在元数据里。

**手术日期单独成栏**：首页「手术操作」栏要填手术日期（依据
``domain/dictionaries/医保结算清单字段规范.md`` §2 住院诊疗信息关键字段）。
主手术有名字却查不到日期时，**手术日期这一栏落 ``failed``**（不落 absent、
也不静默留空）—— 日期缺失是「查了没查到 / 来源里没写」，与「本次没做手术」是两回事。

**工具契约**：入参 ``MainOperationQuery``（pydantic），出参统一
``(Payload, Metadata)``（``tools/base.py``）。本工具的元数据额外带排序清单、
规则判定、选取来源与冲突清单。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Evidence, FailureCause, FieldCandidate, FieldStatus, cell_text
from .base import BaseTool, ToolArgs, ToolResult
from .consistency import SITE_ROOTS, normalize_claim

# —— 依据（文件 + 文号 + 条款）——

#: 2016 规范（主要手术的选择与排序有明文）。
SOURCE_SPEC_2016 = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
ARTICLE = "第二十二条"

#: 主手术候选的依据（明文）。
BASIS_MAIN_OPERATION = f"{SOURCE_SPEC_2016} {ARTICLE}（主要手术的选择与排序）"
#: R-A（主手术在首行）的依据。
BASIS_FIRST_ROW = f"{SOURCE_SPEC_2016} {ARTICLE}（手术及操作按时间先后排序，主要手术填在首位）"
#: R-B（与主要诊断的部位对应关系）的依据。
BASIS_CORRESPONDENCE = (
    f"{SOURCE_SPEC_2016} {ARTICLE}"
    " + domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条"
    "（手术操作不为空时主手术操作有且只有一个）"
)
#: 手术日期的依据（首页手术及操作栏须有名称 + 代码 + 日期 + 麻醉方式）。
BASIS_DATE = (
    "domain/dictionaries/医保结算清单字段规范.md §2 住院诊疗信息关键字段"
    "（手术及操作：名称 + 代码 + 日期 + 麻醉方式）"
)

# —— 栏位名 ——
FIELD_NAME = "主要手术"
DATE_FIELD_NAME = "手术日期"

# —— 来源分类 ——
SOURCE_CLASS_STRUCTURED = "结构化来源"
SOURCE_CLASS_DOCUMENT = "文书"

# —— 规则判定三值 ——
VERDICT_OK = "满足"
VERDICT_FAIL = "不满足"
VERDICT_UNKNOWN = "判不了"

# —— 主手术的选取来源 ——
SELECTION_MODEL = "模型排序"
SELECTION_FLAG = "来源主要标识"
SELECTION_DOC = "文书首行"

#: 支持性 / 诊断性操作词：这类手术与主要诊断**不一定同部位**，对应关系判不了。
#:
#: 「剖腹探查术」之于「急性化脓性阑尾炎」是同一台手术的两面，拿部位词根一比就
#: 会误报「不对应」—— 探查开的是腹、处理的是阑尾。因此这类操作名只判「判不了」，
#: 交人工看，不硬凑结论。
SUPPORTIVE_OPERATION_MARKERS: tuple[str, ...] = (
    "探查",
    "引流",
    "清创",
    "冲洗",
    "减压",
    "穿刺",
)

#: 备注里取手术日期（文书抽取把日期写在候选备注里，格式固定为「手术日期=YYYY-MM-DD」）。
_DATE_IN_NOTE_RE = re.compile(r"手术日期\s*=\s*(\d{4}-\d{2}-\d{2})")


# —— 模型结构化输出 ——


class OperationOrderItem(BaseModel):
    """模型给出的一条手术排序条目。

    字段全部**必填**：结构化输出的严格模式要求每个属性都在 ``required`` 里。
    模型给不出理由，说明它没真读来源 —— 那条排序不进结果。
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="手术名称（逐字取自来源清单，不得改写、不得新增）")
    reason: str = Field(description="为什么排在这个位置（依据哪份来源的哪条信息）")


class MainOperationReply(BaseModel):
    """模型的结构化回包：手术及操作栏的填写顺序。"""

    model_config = ConfigDict(extra="forbid")

    operations: list[OperationOrderItem] = Field(
        description="手术及操作栏的填写顺序：主要手术在首行，其余按手术时间先后"
    )
    note: str = Field(description="给编码员的一句话说明（可选）")


class MainOperationQuery(ToolArgs):
    """入参契约。"""

    hint: str = Field(
        default="",
        description="编码员给的侧重提示（如「探查后改行根治术」）；为空则只看来源",
    )
    primary_diagnosis: str = Field(
        default="",
        description="编码员指定的主要诊断（为空则取来源里的主要诊断，用于部位对应关系核对）",
    )


# —— 手术条目 ——


@dataclass(frozen=True)
class OperationItem:
    """一条手术 / 操作：名称 + 代码 + 日期 + 出处 + 来源内行序。

    ``key`` 是归一后的名称（剥掉尾部编码括注），用来把同名手术合并成一条。
    """

    name: str
    code: str = ""
    date: str = ""
    anesthesia: str = ""
    source_class: str = ""
    source_name: str = ""
    evidence: Optional[Evidence] = None
    flagged_primary: bool = False
    source_order: int = 0
    order_index: int = 0
    corroborating: tuple[str, ...] = ()
    #: 有文书旁证的手术（文书写了同一台手术）。文书里的排序是医生自己排的，
    #: 因此「文书首行」这个信号要在合并之后仍然找得到。
    document_sources: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return normalize_claim(self.name)

    @property
    def display(self) -> str:
        """首页填写的取值形态：名称 + 编码（编码缺则只有名称）。"""
        return f"{self.name}（{self.code}）" if self.code else self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "code": self.code,
            "date": self.date,
            "anesthesia": self.anesthesia,
            "source_class": self.source_class,
            "source_name": self.source_name,
            "locator": self.evidence.locator() if self.evidence else "",
            "quote": self.evidence.quote if self.evidence else "",
            "flagged_primary": self.flagged_primary,
            "source_order": self.source_order,
            "corroborating": list(self.corroborating),
        }


@dataclass
class _Selection:
    """主手术的选取结果。"""

    item: OperationItem
    source: str
    reason: str = ""
    order: list[OperationItem] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    uncertain: bool = False


# —— 采集 ——


def collect_operations(case: CasePackage) -> tuple[list[OperationItem], list[dict[str, Any]]]:
    """采集本次住院的全部手术 / 操作条目。

    返回 ``(条目, 来源失败清单)``。来源失败清单非空而一条都没取到时，那一栏要落
    ``failed`` —— **读不动的来源不是「没有手术」**。
    """
    from .doc_extract import DocExtractTool
    from .structured_source import StructuredSourceTool, row_evidence

    items: list[OperationItem] = []
    failures: list[dict[str, Any]] = []

    # ① 结构化来源：手术操作表（或带手术名称的医嘱执行表）。
    try:
        table = StructuredSourceTool().select_table(case, "operation")
    except ExtractionError as err:
        failures.append(
            {
                "source_class": SOURCE_CLASS_STRUCTURED,
                "source_name": "手术操作",
                "error_code": err.code.value,
                "reason": err.message,
            }
        )
        table = None
    if table is not None:
        for index, row in enumerate(table.rows):
            name = cell_text(row.get("手术名称"))
            if not name:
                continue
            items.append(
                OperationItem(
                    name=name,
                    code=cell_text(row.get("手术代码")),
                    date=normalize_date(cell_text(row.get("手术日期"))),
                    anesthesia=cell_text(row.get("麻醉方式")),
                    source_class=SOURCE_CLASS_STRUCTURED,
                    source_name=table.name,
                    evidence=row_evidence(table, index, row, "手术名称"),
                    flagged_primary=_is_primary_flag(row.get("主要标识")),
                    source_order=index + 1,
                )
            )

    # ② 文书：出院记录「手术操作」节 / 手术记录「手术名称」标注行。
    for doc_type in ("出院记录", "手术记录"):
        result = DocExtractTool().invoke(
            {"doc_type": doc_type, "field_name": "手术操作"}, case
        )
        if result.analysis_status is FieldStatus.FAILED:
            failures.append(
                {
                    "source_class": SOURCE_CLASS_DOCUMENT,
                    "source_name": doc_type,
                    "error_code": str(result.metadata.get("error_code") or ""),
                    "reason": str(result.metadata.get("reason") or ""),
                }
            )
            continue
        for candidate in result.payload:
            if not candidate.value:
                continue
            evidence = candidate.evidence
            source_name = evidence.doc_id if evidence else doc_type
            items.append(
                OperationItem(
                    name=str(candidate.value),
                    date=normalize_date(_date_from_note(candidate.note)),
                    source_class=SOURCE_CLASS_DOCUMENT,
                    source_name=source_name,
                    evidence=evidence,
                    source_order=evidence.line_no if evidence else 0,
                    document_sources=(source_name,),
                )
            )
    return merge_operations(items), failures


def merge_operations(items: list[OperationItem]) -> list[OperationItem]:
    """同名手术合并成一条（结构化来源优先，旁证来源记在 ``corroborating``）。

    同一条手术常常同时出现在结构化导出表与出院记录里 —— 两处各算一条的话，
    排序清单就会把同一次手术数两遍，"主手术在首行"也就判错了。
    """
    merged: dict[str, OperationItem] = {}
    order: list[str] = []
    for item in items:
        key = item.key
        if key not in merged:
            merged[key] = item
            order.append(key)
            continue
        current = merged[key]
        sources = tuple(dict.fromkeys(current.corroborating + (item.source_name,)))
        documents = current.document_sources
        if item.source_class == SOURCE_CLASS_DOCUMENT and item.source_name not in documents:
            documents = documents + (item.source_name,)
        merged[key] = replace(
            current,
            code=current.code or item.code,
            date=current.date or item.date,
            anesthesia=current.anesthesia or item.anesthesia,
            flagged_primary=current.flagged_primary or item.flagged_primary,
            source_order=min(current.source_order, item.source_order),
            corroborating=sources,
            document_sources=documents,
        )
    result = []
    for index, key in enumerate(order):
        item = merged[key]
        result.append(replace(item, order_index=index))
    return result


def order_operations(items: list[OperationItem]) -> list[OperationItem]:
    """按手术时间先后排序；日期缺失的排在后面并保留来源内次序。

    日期缺失不是「日期是零」，它意味着**这一栏还没填上**（首页的手术日期栏），
    因此排序时排在最后，好让缺日期的那条被看见。
    """
    dated = [item for item in items if item.date]
    undated = [item for item in items if not item.date]
    dated.sort(key=lambda item: (item.date, item.order_index))
    return dated + undated


# —— 规则判定 ——


def site_roots(text: str) -> set[str]:
    """文本里出现的解剖部位词根（与 ``tools/consistency.py`` 同一份词表）。"""
    return {root for root in SITE_ROOTS if root in text}


def correspondence(operation: str, diagnosis: str) -> tuple[str, str]:
    """手术与主要诊断的部位对应关系：返回 ``(判定, 说明)``。

    三值：``满足`` / ``不满足`` / ``判不了``。

    - 同一部位词根 → **满足**；
    - 手术是探查 / 引流一类的支持性操作，或诊断里认不出部位词 → **判不了**
      （这类关系由人工判断，工具不硬凑结论）；
    - 两侧都认得出部位词但没有交集 → **不满足**。
    """
    op_roots = site_roots(operation)
    dx_roots = site_roots(diagnosis)
    if not op_roots:
        return (
            VERDICT_UNKNOWN,
            "手术名称里认不出解剖部位词，与主要诊断的部位关系判不了",
        )
    if not dx_roots:
        return (
            VERDICT_UNKNOWN,
            "主要诊断里认不出解剖部位词，与手术的部位关系判不了",
        )
    shared = op_roots & dx_roots
    if shared:
        return VERDICT_OK, f"手术与主要诊断同部位（{'、'.join(sorted(shared))}）"
    if any(marker in operation for marker in SUPPORTIVE_OPERATION_MARKERS):
        return (
            VERDICT_UNKNOWN,
            "该手术为探查 / 引流一类的支持性操作，与主要诊断的部位关系由人工判断",
        )
    return (
        VERDICT_FAIL,
        f"手术部位（{'、'.join(sorted(op_roots))}）与主要诊断部位"
        f"（{'、'.join(sorted(dx_roots))}）不是同一部位",
    )


def collect_primary_diagnosis(case: CasePackage) -> tuple[str, list[str]]:
    """取本次住院的主要诊断（结构化来源 + 出院记录），供部位对应关系核对。"""
    from .doc_extract import DocExtractTool
    from .structured_source import StructuredSourceTool

    values: list[str] = []
    result = StructuredSourceTool().invoke(
        {"kind": "diagnosis", "role": "primary"}, case
    )
    if result.analysis_status is FieldStatus.FILLED:
        for candidate in result.payload:
            if candidate.field_name == "主要诊断" and candidate.value:
                values.append(str(candidate.value))
    doc = DocExtractTool().invoke(
        {"doc_type": "出院记录", "field_name": "主要诊断"}, case
    )
    if doc.analysis_status is FieldStatus.FILLED:
        for candidate in doc.payload:
            if candidate.value:
                values.append(str(candidate.value))
    return (values[0] if values else ""), values


# —— 模型提示词 ——


def build_messages(
    ordered: list[OperationItem],
    diagnosis: str,
    query: MainOperationQuery,
) -> list[dict[str, str]]:
    """构造给模型的对话消息。

    提示词只做三件事：把手术清单与主要诊断摆给模型、把「主手术在首行、其余按
    时间先后」的规则讲清楚、把「不许编造来源里没有的手术、不许给诊疗建议」立成
    硬约束。**不在提示词里暗示哪一条是主手术** —— 一暗示，模型给的「理由」就成了
    替提示词背书，不是它自己读来源的结论。
    """
    system = (
        "你是病案编码员的助手，负责给住院病历的手术及操作栏排序。"
        "规则："
        "① 只能对给出的手术清单排序，不得新增清单里没有的手术，也不得漏项；"
        "② 主要手术（选择性手术）排在第一位，其余手术按手术时间先后排列；"
        "③ 每条都要给出排序理由（依据哪份来源的哪条信息）；"
        "④ 手术名称逐字照抄来源，不得改写；"
        "⑤ 只做排序与原文搬运，不给诊断建议、不给治疗建议。"
    )
    lines = []
    for index, item in enumerate(ordered, start=1):
        lines.append(
            f"[{index}] {item.name}"
            + (f"（代码 {item.code}）" if item.code else "")
            + (f"，手术日期 {item.date}" if item.date else "，手术日期未写明")
            + f"，来源 {item.source_name}"
        )
    body = "手术清单：\n" + "\n".join(lines)
    if diagnosis:
        body += f"\n\n本次主要诊断：{diagnosis}"
    if query.hint.strip():
        body += f"\n\n编码员提示：{query.hint.strip()}"
    body += (
        "\n\n请给出完整的手术及操作栏填写顺序（主要手术在首行）。"
        "name 逐字照抄清单里的手术名称，reason 写清排序依据。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": body},
    ]


# —— 工具 ——


class MainOperationTool(BaseTool):
    """主要手术的选择与排序（规则判定 + 必要时模型排序）。"""

    name = "main_operation"
    description = (
        "主要手术的选择与排序：采集结构化来源与文书里的全部手术条目，"
        "按手术时间先后排序并把主手术置首，核对「主手术在首行」"
        "「主手术与主要诊断有对应关系」两条规则；"
        "无手术记录时主手术留空不臆造，手术日期缺失时该栏落 failed。"
    )
    args_schema = MainOperationQuery

    def __init__(self, gateway: Any = None) -> None:
        #: 模型网关（``gateway/model_gateway.py`` 的 ``ModelGateway``）。
        #: 允许注入替身；不注入时按环境变量自建（缺配置即降级，不静默）。
        self.gateway = gateway

    # —— 主流程 ——

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = MainOperationQuery.model_validate(
            args.model_dump() if isinstance(args, BaseModel) else args
        )
        operations, failures = collect_operations(case)

        if not operations:
            if failures:
                first = failures[0]
                return ToolResult.failed(
                    error_code=str(first.get("error_code") or "") or ErrorCode.TOOL_FAILED.value,
                    reason=(
                        f"手术来源取材失败：[{first.get('error_code', '')}] {first.get('reason', '')}"
                        "——读不动的来源不是「没有手术」，请信息科处理该来源后重投"
                    ),
                    field_name=FIELD_NAME,
                    source_failures=failures,
                )
            return ToolResult.absent(
                reason=(
                    "本次住院病历包里没有手术 / 操作记录"
                    "（结构化来源与出院记录 / 手术记录都没有）"
                    "——主手术留空（按 `-` 填），不臆造"
                ),
                field_name=FIELD_NAME,
                source_failures=failures,
            )

        ordered = order_operations(operations)
        diagnosis, diagnosis_sources = collect_primary_diagnosis(case)
        if query.primary_diagnosis.strip():
            diagnosis = query.primary_diagnosis.strip()

        selection = self._select_main(ordered, diagnosis, query)
        if selection is None:
            source_conflicts = self._source_conflicts(ordered)
            if source_conflicts:
                reason = (
                    f"判不出主手术：{source_conflicts[0]['reason']}"
                    "—— 主手术留空待人工裁定，不臆造"
                )
            else:
                reason = (
                    "判不出主手术：来源没有标主要项，模型也不可达或给出的排序与来源"
                    "手术项不一致 —— 主手术留空待人工判定，不臆造"
                )
            return ToolResult.failed(
                error_code=ErrorCode.MAIN_OPERATION_UNDECIDABLE.value,
                reason=reason,
                field_name=FIELD_NAME,
                operations=[item.to_dict() for item in ordered],
                conflicts=source_conflicts,
                primary_diagnosis=diagnosis,
                source_failures=failures,
                raw_excerpts=[item.to_dict() for item in ordered],
            )

        checks = self._rule_checks(ordered, selection, diagnosis)
        filled_order = [selection.item] + [
            item for item in ordered if item.key != selection.item.key
        ]
        conflicts = list(selection.conflicts)
        needs_adjudication = any(
            check["verdict"] == VERDICT_FAIL for check in checks
        ) or bool(conflicts)

        note_parts = [f"主手术取自：{selection.source}"]
        if selection.reason:
            note_parts.append(selection.reason)
        for check in checks:
            note_parts.append(f"{check['rule']}：{check['verdict']} —— {check['reason']}")
        for conflict in conflicts:
            note_parts.append(str(conflict.get("reason") or ""))
        if selection.degraded:
            note_parts.append("模型不可达，本次取来源能确定的主手术，待人工确认")
        if selection.uncertain:
            note_parts.append("来源未标主要项，取值来自文书首行，待人工确认")

        payload: list[FieldCandidate] = [
            FieldCandidate(
                field_name=FIELD_NAME,
                value=selection.item.display,
                status=FieldStatus.FILLED,
                evidence=selection.item.evidence,
                basis=BASIS_MAIN_OPERATION,
                basis_kind="明文",
                confidence=_confidence_of(selection),
                source_tool=self.name,
                note="；".join(part for part in note_parts if part),
                needs_adjudication=needs_adjudication,
            )
        ]
        payload.append(self._date_candidate(selection.item))

        return ToolResult.filled(
            payload,
            field_name=FIELD_NAME,
            basis=BASIS_MAIN_OPERATION,
            basis_kind="明文",
            main_operation=selection.item.to_dict(),
            selection_source=selection.source,
            selection_reason=selection.reason,
            filled_order=[item.to_dict() for item in filled_order],
            operations=[item.to_dict() for item in ordered],
            rule_checks=checks,
            conflicts=conflicts,
            rejected=selection.rejected,
            primary_diagnosis=diagnosis,
            primary_diagnosis_sources=diagnosis_sources,
            date_field_status="filled" if selection.item.date else "failed",
            degraded=selection.degraded,
            uncertain=selection.uncertain,
            auto_selected=False,
            source_failures=failures,
            raw_excerpts=[item.to_dict() for item in ordered],
        )

    # —— 主手术选取 ——

    def _select_main(
        self,
        ordered: list[OperationItem],
        diagnosis: str,
        query: MainOperationQuery,
    ) -> Optional[_Selection]:
        """判定主手术：来源定得了就用来源，来源定不了才请模型。

        - **来源定得了**（导出表里唯一一条「主要标识」）：直接取它，不调模型 ——
          这一栏本来就有答案，再问模型只是多一次可能出错的调用；
        - **来源定不了**（没标 / 标了多条 / 只有一条手术时无所谓）：语义判断才
          真的需要模型（哪一条是主手术）；
        - **模型也不可用**：退回文书首行；再退不了就**判不了**（``failed``）。
        """
        flagged = [item for item in ordered if item.flagged_primary]
        if len(flagged) == 1:
            item = flagged[0]
            return _Selection(
                item=item,
                source=SELECTION_FLAG,
                reason=f"来源「{item.source_name}」已把这条标为主要项",
                order=[item] + [other for other in ordered if other.key != item.key],
            )
        if len(ordered) == 1:
            item = ordered[0]
            return _Selection(
                item=item,
                source=SELECTION_FLAG,
                reason="本次只有一条手术 / 操作，它就是主手术",
                order=list(ordered),
            )

        model_result = self._ask_model(ordered, diagnosis, query)
        if model_result is not None:
            order, reasons, rejected = model_result
            main = order[0]
            selection = _Selection(
                item=main,
                source=SELECTION_MODEL,
                reason=reasons.get(main.key, ""),
                order=order,
                rejected=rejected,
            )
            selection.conflicts.extend(self._detect_conflicts(ordered, selection))
            return selection

        doc_first = next(
            (item for item in ordered if item.document_sources),
            None,
        )
        if doc_first is not None:
            selection = _Selection(
                item=doc_first,
                source=SELECTION_DOC,
                reason="来源未标主要项，取文书首行作候选（须人工确认）",
                order=[doc_first] + [item for item in ordered if item.key != doc_first.key],
                degraded=True,
                uncertain=True,
            )
            selection.conflicts.extend(self._detect_conflicts(ordered, selection))
            return selection
        return None

    @staticmethod
    def _source_conflicts(ordered: list[OperationItem]) -> list[dict[str, Any]]:
        """来源自身自相矛盾的情形（与选了哪一条无关，恒可判定）。

        目前一种：**来源把多条手术都标成主要项** —— 院内导出表本身自相矛盾，
        首页主手术有且只有一个，这两份取值并列，须人工裁定。
        """
        conflicts: list[dict[str, Any]] = []
        flagged = [item for item in ordered if item.flagged_primary]
        if len(flagged) >= 2:
            conflicts.append(
                {
                    "field_name": FIELD_NAME,
                    "kind": "来源主要标识自相矛盾",
                    "values": [item.name for item in flagged],
                    "reason": (
                        f"来源把 {len(flagged)} 条手术都标成了主要项"
                        f"（{'、'.join(item.name for item in flagged)}），"
                        "首页主手术有且只有一个，须人工裁定"
                    ),
                }
            )
        return conflicts

    @staticmethod
    def _detect_conflicts(
        ordered: list[OperationItem],
        selection: _Selection,
    ) -> list[dict[str, Any]]:
        """两份取值并列的情形（工具不自动择一，交人工裁定）。

        两种：

        1. **来源把多条手术都标成主要项** —— 院内导出表本身自相矛盾；
        2. **模型排序首项与文书首行不一致** —— 出院记录里医生自己排的顺序与
           模型排的不一样，两份都是「说得通」的读法。
        """
        conflicts = MainOperationTool._source_conflicts(ordered)
        if selection.source == SELECTION_MODEL:
            doc_first = next(
                (item for item in ordered if item.document_sources),
                None,
            )
            if doc_first is not None and doc_first.key != selection.item.key:
                conflicts.append(
                    {
                        "field_name": FIELD_NAME,
                        "kind": "模型排序与文书首行不一致",
                        "values": [selection.item.name, doc_first.name],
                        "reason": (
                            f"模型排序首项是「{selection.item.name}」，"
                            f"文书「{doc_first.source_name}」首行是「{doc_first.name}」，"
                            "两份取值并列，须人工裁定"
                        ),
                    }
                )
        return conflicts

    def _ask_model(
        self,
        ordered: list[OperationItem],
        diagnosis: str,
        query: MainOperationQuery,
    ) -> Optional[tuple[list[OperationItem], dict[str, str], list[dict[str, Any]]]]:
        """请模型给排序；模型不可达或排序不合规时返回 ``None``（不猜）。

        排序必须是来源手术项的一个**排列**：漏一条（首页就会少一行手术）或多一条
        （首页会多出一台没做过的手术）都不能接受，因此整份拒收，不做「尽力而为」的
        修补。
        """
        gateway = self._resolve_gateway()
        if gateway is None:
            return None
        try:
            reply = gateway.complete(
                build_messages(ordered, diagnosis, query),
                response_schema=MainOperationReply,
            )
        except ExtractionError:
            return None

        data = getattr(reply, "data", None) or {}
        by_key = {item.key: item for item in ordered}
        picked: list[OperationItem] = []
        reasons: dict[str, str] = {}
        rejected: list[dict[str, Any]] = []
        for raw in list(data.get("operations") or []):
            name = str(raw.get("name") or "").strip()
            reason = str(raw.get("reason") or "").strip()
            item = by_key.get(normalize_claim(name))
            if item is None:
                rejected.append({"name": name, "reason": "模型给出的手术不在来源清单里（编造），已拒收"})
                continue
            if not reason:
                rejected.append({"name": name, "reason": "模型没给排序理由，已拒收"})
                continue
            picked.append(item)
            reasons[item.key] = reason
        picked_keys = {item.key for item in picked}
        missing = [item.name for item in ordered if item.key not in picked_keys]
        if missing or rejected or len(picked) != len(ordered):
            return None
        return picked, reasons, rejected

    def _resolve_gateway(self) -> Any:
        """拿模型网关：注入的优先，否则按环境变量自建（配置缺失返回 ``None``）。"""
        if self.gateway is not None:
            return self.gateway
        try:
            from ..gateway.model_gateway import ModelGateway

            return ModelGateway()
        except ExtractionError:
            return None

    # —— 规则判定 ——

    def _rule_checks(
        self,
        ordered: list[OperationItem],
        selection: _Selection,
        diagnosis: str,
    ) -> list[dict[str, Any]]:
        """逐条判定两条规则（不静默通过）。"""
        checks: list[dict[str, Any]] = []
        main = selection.item

        # R-A：主手术在首行 + 其余手术按时间先后。
        flagged = [item for item in ordered if item.flagged_primary]
        if flagged:
            position = next(
                (index for index, item in enumerate(ordered) if item.key == flagged[0].key),
                None,
            )
            if position == 0:
                checks.append(
                    {
                        "rule": "R-A 主手术在首行",
                        "verdict": VERDICT_OK,
                        "basis": BASIS_FIRST_ROW,
                        "reason": "来源已标的主要项本来就在首位，首页照此顺序填写",
                    }
                )
            else:
                checks.append(
                    {
                        "rule": "R-A 主手术在首行",
                        "verdict": VERDICT_FAIL,
                        "basis": BASIS_FIRST_ROW,
                        "reason": (
                            f"来源里主手术排在第 {position + 1} 行；按第二十二条，"
                            "首页须把主手术填在首位（本次已置首，请核对）"
                        ),
                    }
                )
        else:
            checks.append(
                {
                    "rule": "R-A 主手术在首行",
                    "verdict": VERDICT_OK,
                    "basis": BASIS_FIRST_ROW,
                    "reason": "本次已按手术时间先后排序并把主手术置首",
                }
            )

        rest = [item for item in selection.order[1:]] or [
            item for item in ordered if item.key != main.key
        ]
        dates = [item.date for item in rest if item.date]
        if len(dates) < 2:
            checks.append(
                {
                    "rule": "R-A 其余手术按时间先后排序",
                    "verdict": VERDICT_OK,
                    "basis": BASIS_FIRST_ROW,
                    "reason": "其余手术不足两条（或缺手术日期），排序无从核对",
                }
            )
        elif dates == sorted(dates):
            checks.append(
                {
                    "rule": "R-A 其余手术按时间先后排序",
                    "verdict": VERDICT_OK,
                    "basis": BASIS_FIRST_ROW,
                    "reason": "其余手术已按手术日期先后排列",
                }
            )
        else:
            checks.append(
                {
                    "rule": "R-A 其余手术按时间先后排序",
                    "verdict": VERDICT_FAIL,
                    "basis": BASIS_FIRST_ROW,
                    "reason": (
                        f"其余手术的日期顺序为 {'、'.join(dates)}，与时间先后不符，请核对"
                    ),
                }
            )

        # R-B：主手术与主要诊断的部位对应关系。
        verdict, reason = correspondence(main.name, diagnosis)
        checks.append(
            {
                "rule": "R-B 主手术与主要诊断有对应关系",
                "verdict": verdict,
                "basis": BASIS_CORRESPONDENCE,
                "reason": reason,
            }
        )
        return checks

    # —— 手术日期栏 ——

    def _date_candidate(self, item: OperationItem) -> FieldCandidate:
        """手术日期栏的候选：有日期就填上，没日期就落 ``failed``。

        日期缺失落 ``failed`` 而不是 ``absent``：``absent`` 的意思是「来源中确无」，
        而这里恰恰是**来源里有这台手术、就是没写日期** —— 首页的手术日期栏因此
        填不上，是待补的活，不是「本次没做手术」。
        """
        if item.date:
            return FieldCandidate(
                field_name=DATE_FIELD_NAME,
                value=item.date,
                status=FieldStatus.FILLED,
                evidence=item.evidence,
                basis=BASIS_DATE,
                basis_kind="明文",
                confidence=0.9,
                source_tool=self.name,
                note=f"取自主手术「{item.name}」所在来源的手术日期",
            )
        return FieldCandidate(
            field_name=DATE_FIELD_NAME,
            value=None,
            status=FieldStatus.FAILED,
            evidence=None,
            basis=BASIS_DATE,
            basis_kind="明文",
            confidence=0.0,
            source_tool=self.name,
            failure_cause=FailureCause.EXTRACTION,
            note=(
                f"手术日期缺失：主手术「{item.name}」在结构化来源与文书中都没有手术日期；"
                "按结算清单字段规范 §2，手术及操作须有日期，本栏不静默留空"
            ),
        )


# —— 内部工具 ——


def normalize_date(text: str) -> str:
    """取日期部分（``YYYY-MM-DD``）。

    结构化来源里的日期可能是 ``datetime``（``cell_text`` 会格式化成
    ``2026-03-03 09:20``），排序只按到天，所以这里只取日期段。
    """
    value = cell_text(text)
    match = re.match(r"(\d{4}-\d{2}-\d{2})", value)
    return match.group(1) if match else ""


def _date_from_note(note: str) -> str:
    """从候选备注里取手术日期（文书抽取写的是「手术日期=YYYY-MM-DD」）。"""
    match = _DATE_IN_NOTE_RE.search(note or "")
    return match.group(1) if match else ""


def _is_primary_flag(value: Any) -> bool:
    """主要标识：1 / 是 / 主 / Y 视为主要项（与 ``tools/structured_source.py`` 同口径）。"""
    return cell_text(value) in {"1", "是", "主", "Y", "y", "True", "true"}


def _confidence_of(selection: _Selection) -> float:
    """候选置信：来源有旁证的高一些，模型判断与文书首行低一些。"""
    item = selection.item
    corroborated = bool(item.corroborating)
    if selection.source == SELECTION_MODEL:
        return 0.85 if corroborated else 0.8
    if selection.source == SELECTION_FLAG:
        return 0.95 if corroborated else 0.9
    return 0.8 if corroborated else 0.7


__all__ = [
    "ARTICLE",
    "BASIS_CORRESPONDENCE",
    "BASIS_DATE",
    "BASIS_FIRST_ROW",
    "BASIS_MAIN_OPERATION",
    "DATE_FIELD_NAME",
    "FIELD_NAME",
    "MainOperationQuery",
    "MainOperationReply",
    "MainOperationTool",
    "OperationItem",
    "OperationOrderItem",
    "SELECTION_DOC",
    "SELECTION_FLAG",
    "SELECTION_MODEL",
    "SOURCE_SPEC_2016",
    "SUPPORTIVE_OPERATION_MARKERS",
    "VERDICT_FAIL",
    "VERDICT_OK",
    "VERDICT_UNKNOWN",
    "build_messages",
    "collect_operations",
    "collect_primary_diagnosis",
    "correspondence",
    "merge_operations",
    "normalize_date",
    "order_operations",
    "site_roots",
]
