"""取材工具④：首页口径护栏（首页主诊断 ≠ 医保结算清单主诊断）。

医保结算清单与病案首页是两张表、两套口径。依据
``domain/dictionaries/医保结算清单字段规范.md §4``：

    结算清单主要诊断选择依据**住院诊疗过程**，病案首页主要诊断依据
    **病情最复杂/资源消耗最多**，两者可以不同，不能直接拿首页主诊断校验清单主诊断。
    清单是医保结算唯一依据，DRG/DIP 分组全部基于清单而非首页。

两套口径指向同一个「主要诊断」栏，于是有一个很具体的现场风险：
**病案室收到一份住院病历包，里面既有病历文书，又有医保办回传的结算清单导出，
而清单里的主要诊断与病历里的不一样。** 谁顺手把清单那一列抄进首页，
首页主诊断就换了一套口径 —— 而且这一栏在首页上看不出任何异常，
要到 DRG 入组或质控复核时才炸。

本工具就是拦这一下：

1. **认来源** —— 表名 / 文件名 / 文书名带「结算清单」特征的来源即清单来源
   （两种入站形态都认：医保办导出的**结构化表**，与回传的**清单节选文书**）；
2. **取清单口径取值** —— 清单里的主要诊断（连同出处锚点）；
3. **取首页口径取值** —— 病历包里的首页口径主要诊断（结构化出院诊断来源，
   没有结构化来源时回退出院记录文书）；
4. **冲突并列** —— 两边取值不同就**并列列出**，交人工裁定：本工具不自动择一、
   不改任何一边的取值、也不产出候选值；
5. **拦截回填** —— 清单口径取值不得用于回填首页主诊断，拦截理由写进逐字段审计行；
6. **交人工裁定** —— 冲突时该栏候选被标 ``needs_adjudication``：值仍在（两套口径
   都取到了），但这一栏**不许被自动采用**，须由编码员裁定后才进提交体。

**护栏只拦口径混用，不改变字段取值逻辑**：被拦下的候选不会被替换成别的值，
首页侧候选原样保留（值 / 出处 / 置信都不动）；这一栏最终填什么，仍由编码员逐条确认。

**为什么护栏自己的三态不落 absent**：本工具的三态说的是「护栏这一道检查做得
怎么样」，不是「首页主诊断这一栏有没有值」。包里没有清单来源时，护栏无事可拦 ——
若把它写成 absent，编排层会按「该来源中确无」把首页主诊断这一栏标成 absent，
等于用一次「没检查到」把真正待人工确认的一栏说成「确实没有」。因此本工具
正常路径一律 filled，具体结论放在 ``metadata.guardrail_state``：

===================== =====================================================
``guardrail_state``   含义
===================== =====================================================
``not_applicable``    包里没有清单来源（或清单里没有该栏），无口径混用风险
``consistent``         两侧口径取值相同（仍记录拦截：来源口径本就不同）
``conflict``           两侧口径取值不同 —— 并列列出，交人工裁定
``blocked``            清单取值已拦截，首页侧没有可用口径来源
===================== =====================================================

只有护栏自己跑不动（清单来源整源失败 —— 表读不动或清单节选编码不可解码）才落 failed。

**审计行的取值状态**：护栏行的 ``取值状态`` 记 ``blocked``（口径拦截），
既不计 filled 也不计 absent/failed —— 它记录的是「这个值没被采用」，不是
「这一栏的状态」。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Optional

from pydantic import BaseModel, Field

from ..audit.ledger import AuditRow
from ..errors import ErrorCode, ExtractionError
from ..models import (
    CasePackage,
    Document,
    Evidence,
    FieldCandidate,
    SourceResult,
    StructuredTable,
    cell_text,
)
from .base import BaseTool, ToolArgs, ToolResult

# —— 依据（文件 + 文号 + 条款）——

SOURCE_SETTLEMENT_SPEC = "domain/dictionaries/医保结算清单字段规范.md"
DOC_NUMBER_SETTLEMENT = "医保办发〔2021〕34号"
BASIS_CALIBER = (
    f"{SOURCE_SETTLEMENT_SPEC} §4（结算清单主要诊断选择依据住院诊疗过程；"
    "病案首页主要诊断依据病情最复杂/资源消耗最多，两者可以不同，"
    "不能直接拿首页主诊断校验清单主诊断），"
    f"{DOC_NUMBER_SETTLEMENT}《医疗保障基金结算清单填写规范》"
)

#: 结算清单来源的识别特征（表名 / 文件名 / 文书名）。
SETTLEMENT_LIST_MARKERS: tuple[str, ...] = (
    "结算清单",
    "医保清单",
    "基金结算清单",
    "settlement_list",
    "settlementlist",
)

#: 结算清单**以文书形态**入站时的取值标签（行首「标签：取值」）。
#: 清单节选常是医保办回传的文本节选，不是首页导出表 —— 护栏必须认得它，
#: 否则护栏在真实现场最常见的那份清单上会「什么都没查」。
SETTLEMENT_DOC_LABELS: dict[str, tuple[str, ...]] = {
    "主要诊断": ("主要诊断", "清单主要诊断", "结算清单主要诊断", "疾病名称_主要诊断"),
    "主要手术": ("主要手术", "主要手术名称", "手术及操作"),
}

#: 结算清单文书里的取值标签行（``标签：取值`` / ``标签:取值``）。
_SETTLEMENT_LABEL_RE = re.compile(r"^\s*(?P<label>[^:：]{2,12})\s*[:：]\s*(?P<value>\S.*?)\s*$")

#: 占位值不算取值（与 ``adapters/file_drop.py`` 的脏行口径一致）。
PLACEHOLDER_VALUES = frozenset({"", "NULL", "null", "None", "NONE", "N/A", "NA", "-", "—"})

#: 审计行里护栏动作的标签。
ACTION_GUARDRAIL_BLOCK = "口径拦截"

#: 审计行里护栏行的取值状态（既不计 filled 也不计 absent/failed）。
STATUS_BLOCKED = "blocked"

#: 首页侧「主要项」标志列的取值（1 / 是 / 主 / Y 都算）。
PRIMARY_FLAG_VALUES = frozenset({"1", "是", "主", "Y", "y", "true", "True"})

#: 尾部括注里的 ICD 编码（比较两套口径的取值时先剥掉）。
_CODE_SUFFIX_RE = re.compile(r"[（(]\s*(?:[A-Za-z]\d{2,5}(?:\.\d+)?|\d{6})\s*[)）]\s*$")
_WHITESPACE_RE = re.compile(r"[\s　]+")


@dataclass(frozen=True)
class FieldSpec:
    """一个受护栏保护的首页字段，以及两侧口径的取法。"""

    field_name: str
    #: 清单侧口径列（按优先级；取第一个命中的非空值）。
    settlement_columns: tuple[str, ...]
    #: 首页侧角色列（列里的取值等于 ``homepage_role_values`` 即为主要项）。
    homepage_role_columns: tuple[str, ...]
    homepage_role_values: frozenset[str]
    #: 首页侧取值列。
    homepage_name_columns: tuple[str, ...]
    #: 首页侧文书口径（结构化来源里没有时回退到文书抽取）。
    doc_type: str
    doc_field: str


FIELD_SPECS: dict[str, FieldSpec] = {
    "主要诊断": FieldSpec(
        field_name="主要诊断",
        settlement_columns=(
            "清单主要诊断",
            "结算清单主要诊断",
            "主要诊断名称",
            "主要诊断",
            "疾病名称_主要诊断",
        ),
        homepage_role_columns=("诊断类型", "诊断类别"),
        homepage_role_values=frozenset({"主要诊断"}),
        homepage_name_columns=("诊断名称", "疾病名称"),
        doc_type="出院记录",
        doc_field="主要诊断",
    ),
    "主要手术": FieldSpec(
        field_name="主要手术",
        settlement_columns=("主要手术名称", "主要手术", "手术及操作"),
        homepage_role_columns=("主要标识",),
        homepage_role_values=frozenset({"1", "是", "主", "Y", "y", "true", "True"}),
        homepage_name_columns=("手术名称",),
        doc_type="出院记录",
        doc_field="主要手术",
    ),
}


@dataclass(frozen=True)
class CaliberValue:
    """一侧口径下的取值 + 出处。"""

    value: str
    source: str
    locator: str = ""
    quote: str = ""
    evidence: Optional[Evidence] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "source": self.source,
            "locator": self.locator,
            "quote": self.quote,
        }


@dataclass(frozen=True)
class GuardrailFindings:
    """护栏一次检查的结论。"""

    state: str
    field_name: str
    settlement: Optional[CaliberValue] = None
    homepage: Optional[CaliberValue] = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)
    audit_rows: list[AuditRow] = field(default_factory=list)
    reason: str = ""

    @property
    def has_conflict(self) -> bool:
        return bool(self.conflicts)


class GuardrailQuery(ToolArgs):
    """护栏入参契约。"""

    field_name: str = Field(
        "主要诊断",
        description="要护哪一栏的首页口径（主要诊断 / 主要手术）",
    )
    homepage_value: str = Field(
        "",
        description="首页口径取值；留空则由工具从病历包自取（结构化来源优先，出院记录兜底）",
    )

    @classmethod
    def supported_fields(cls) -> list[str]:
        return sorted(FIELD_SPECS)


class GuardrailTool(BaseTool):
    """首页口径护栏：清单口径取值不得用于回填首页受护字段。"""

    name = "guardrail"
    description = (
        "首页口径护栏：医保结算清单的主要诊断依据住院诊疗过程，病案首页主要诊断依据"
        "病情最复杂/资源消耗最多，两套口径可以不同。核对清单口径取值与首页口径取值，"
        "异值并列交人工裁定，并把「清单取值不得回填首页」的拦截理由写进审计行。"
    )
    args_schema = GuardrailQuery

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = GuardrailQuery.model_validate(args.model_dump() if isinstance(args, BaseModel) else args)
        try:
            findings = self.findings(case, query.field_name, homepage_value=query.homepage_value)
        except ExtractionError as err:
            if err.code is ErrorCode.TOOL_ELEMENT_UNSUPPORTED:
                # 能力缺口不是数据状况：显式抛出去，与 doc_extract 同一口径。
                raise
            # 护栏自己跑不动（清单来源整源失败）：落 failed，不写成 absent。
            return ToolResult.failed(
                error_code=err.code.value,
                reason=err.message,
                field_name=query.field_name,
            )

        return ToolResult.filled(
            [],
            guardrail_state=findings.state,
            field_name=findings.field_name,
            settlement_value=findings.settlement.to_dict() if findings.settlement else None,
            homepage_value=findings.homepage.to_dict() if findings.homepage else None,
            conflicts=list(findings.conflicts),
            blocked=list(findings.blocked),
            audit_rows=[asdict(row) for row in findings.audit_rows],
            reason=findings.reason,
        )

    # —— 检查 ——

    def findings(
        self,
        case: CasePackage,
        field_name: str,
        *,
        homepage_value: str = "",
    ) -> GuardrailFindings:
        """跑一次口径检查，返回结论（不抛业务异常，除非护栏自身跑不动）。"""
        spec = FIELD_SPECS.get(field_name)
        if spec is None:
            raise ExtractionError(
                ErrorCode.TOOL_ELEMENT_UNSUPPORTED,
                "护栏只覆盖主要诊断与主要手术两栏的口径",
                tool=self.name,
                field_name=field_name,
                supported=sorted(FIELD_SPECS),
            )

        failure = self._settlement_failure(case)
        if failure is not None:
            raise ExtractionError(
                _error_code(failure.error_code),
                f"医保结算清单来源整源失败，口径无法核对：{failure.message}",
                tool=self.name,
                field_name=field_name,
                source_name=failure.source_name,
            )

        settlement = self._settlement_value(case, spec)
        if settlement is None:
            return GuardrailFindings(
                state="not_applicable",
                field_name=field_name,
                reason="本次病历包不含医保结算清单来源（或清单里没有该栏），无口径混用风险",
            )

        homepage = self._homepage_value(case, spec, homepage_value)
        same = homepage is not None and normalize_caliber_value(settlement.value) == normalize_caliber_value(
            homepage.value
        )

        conflicts: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        audit_rows: list[AuditRow] = []

        if not same:
            conflicts.append(
                {
                    "field_name": field_name,
                    "settlement_value": settlement.value,
                    "settlement_source": settlement.source,
                    "settlement_locator": settlement.locator,
                    "settlement_quote": settlement.quote,
                    "homepage_value": homepage.value if homepage else "",
                    "homepage_source": homepage.source if homepage else "",
                    "homepage_locator": homepage.locator if homepage else "",
                    "homepage_quote": homepage.quote if homepage else "",
                    "same_value": False,
                    "basis": BASIS_CALIBER,
                    "resolution": "两份口径并列，交人工裁定（本工具不自动择一、不改任何一边的取值）",
                }
            )

        blocked.append(
            {
                "field_name": field_name,
                "blocked_value": settlement.value,
                "blocked_source": settlement.source,
                "blocked_locator": settlement.locator,
                "basis": BASIS_CALIBER,
                "reason": self._block_reason(field_name, settlement, homepage, same),
            }
        )
        audit_rows.append(
            AuditRow(
                field_name=field_name,
                field_value="",
                candidate_value=settlement.value,
                action=ACTION_GUARDRAIL_BLOCK,
                status=STATUS_BLOCKED,
                source_doc=settlement.source,
                source_locator=settlement.locator,
                quote=settlement.quote,
                basis=BASIS_CALIBER,
                model_call_id="",
                confirmed_by="",
                confirmed_at="",
                change_reason=self._block_reason(field_name, settlement, homepage, same),
            )
        )

        if same:
            state = "consistent"
            reason = "清单口径与首页口径取值相同；仍按来源口径拦截清单取值，不作首页取值来源"
        elif homepage is None:
            state = "blocked"
            reason = "清单取值已拦截，且本包里没有首页口径来源，首页该栏需人工补齐"
        else:
            state = "conflict"
            reason = "清单口径与首页口径取值不同，两份取值已并列，待人工裁定"

        return GuardrailFindings(
            state=state,
            field_name=field_name,
            settlement=settlement,
            homepage=homepage,
            conflicts=conflicts,
            blocked=blocked,
            audit_rows=audit_rows,
            reason=reason,
        )

    # —— 清单侧 ——

    def _settlement_failure(self, case: CasePackage) -> Optional[SourceResult]:
        """清单来源整源失败时的失败登记（沿用适配层登记的原错误码）。

        清单来源有两种形态：**结构化表**（医保办导出的 xlsx / csv）与
        **文书**（清单节选 txt）。任一形态整源失败，口径就没法核对 ——
        这时护栏落 failed，不落 absent，更不静默当作「包里没有清单」。

        清单节选编码读不动时**根本进不了 ``case.documents``**，失败只登记在
        ``source_results`` 里（来源名就是文件名），所以这里既按已知清单来源
        名比对，也按来源名自身的清单特征认 —— 否则「清单读不动」会被
        静默当成「包里没有清单」，等于放行了一次没做的核对。
        """
        names = {table.name for table in case.tables if is_settlement_list_source(table.name)}
        names.update(
            doc.doc_id for doc in case.documents if is_settlement_list_source(doc.doc_id)
        )
        for result in case.source_results:
            if not result.failed:
                continue
            if result.source_name in names or is_settlement_list_source(result.source_name):
                return result
        return None

    def _settlement_value(self, case: CasePackage, spec: FieldSpec) -> Optional[CaliberValue]:
        """取清单口径取值。

        两种入站形态都认：**结构化清单表**（列名取）与**清单文书**（标签行取）。
        先结构化后文书 —— 结构化清单的取值带列名，判定更硬。
        """
        for table in case.tables:
            if not is_settlement_list_source(table.name):
                continue
            if table.status != "filled":
                continue
            value = _value_from_table(table, spec.settlement_columns)
            if value is None:
                # 清单导出有时也按「诊断类型 + 诊断名称」两列排版，与首页导出表同形。
                value = _role_value_from_table(table, spec)
            if value is not None:
                return value
        return self._settlement_document_value(case, spec)

    def _settlement_document_value(
        self,
        case: CasePackage,
        spec: FieldSpec,
    ) -> Optional[CaliberValue]:
        """取清单**文书**里的口径取值（「主要诊断：xxx」这类标签行）。

        医保办回传的清单节选常是文本，不是首页导出表 —— 只认表形态的护栏
        在这种包里会「什么都没查」，等于没有护栏。取值带文书行号与字符区间，
        锚点可回放（``doc.text[char_start:char_end] == quote``）。
        """
        labels = SETTLEMENT_DOC_LABELS.get(spec.field_name, ())
        if not labels:
            return None
        for doc in case.documents:
            if not (
                is_settlement_list_source(doc.doc_id) or is_settlement_list_source(doc.doc_type)
            ):
                continue
            value = _value_from_document(doc, labels)
            if value is not None:
                return value
        return None

    # —— 首页侧 ——

    def _homepage_value(
        self,
        case: CasePackage,
        spec: FieldSpec,
        given: str,
    ) -> Optional[CaliberValue]:
        """取首页口径取值：调用方给定 → 结构化来源 → 出院记录文书。"""
        if given.strip():
            return CaliberValue(value=given.strip(), source="调用方给定")

        from .structured_source import StructuredSourceTool  # 延迟导入：与 structured_source 互为口径依赖

        kind = "diagnosis" if spec.field_name == "主要诊断" else "operation"
        role = "primary"
        try:
            result = StructuredSourceTool().invoke({"kind": kind, "role": role}, case)
        except ExtractionError:
            result = None
        if result is not None and result.analysis_status.value == "filled":
            for candidate in result.payload:
                if candidate.field_name != spec.field_name or not candidate.value:
                    continue
                evidence = candidate.evidence
                return CaliberValue(
                    value=candidate.value,
                    source=evidence.doc_type if evidence else "",
                    locator=evidence.locator() if evidence else "",
                    quote=evidence.quote if evidence else "",
                    evidence=evidence,
                )

        from .doc_extract import DocExtractTool

        try:
            doc_result = DocExtractTool().invoke(
                {"doc_type": spec.doc_type, "field_name": spec.doc_field}, case
            )
        except ExtractionError:
            return None
        if doc_result.analysis_status.value != "filled":
            return None
        for candidate in doc_result.payload:
            if candidate.field_name != spec.field_name or not candidate.value:
                continue
            evidence = candidate.evidence
            return CaliberValue(
                value=candidate.value,
                source=evidence.doc_type if evidence else spec.doc_type,
                locator=evidence.locator() if evidence else "",
                quote=evidence.quote if evidence else "",
                evidence=evidence,
            )
        return None

    # —— 理由文本 ——

    @staticmethod
    def _block_reason(
        field_name: str,
        settlement: CaliberValue,
        homepage: Optional[CaliberValue],
        same: bool,
    ) -> str:
        """拦截理由（写进审计行的「变更原因」）。"""
        head = (
            f"医保结算清单口径取值「{settlement.value}」（来源 {settlement.source}）"
            f"不得用于回填病案首页{field_name}："
            "清单主要诊断依据住院诊疗过程，首页主要诊断依据病情最复杂/资源消耗最多。"
        )
        if same:
            return head + "两侧取值恰好相同，但来源口径不同，仍不作为首页取值来源。"
        if homepage is None:
            return head + "本包里没有首页口径来源，该栏需人工补齐，不得用清单取值顶替。"
        return (
            head
            + f"首页口径取值为「{homepage.value}」（来源 {homepage.source}），"
            "两份口径并列待人工裁定，本工具不自动择一。"
        )


# —— 模块级判定与工具函数 ——


def is_settlement_list_source(name: str) -> bool:
    """这个名字是不是医保结算清单来源（表名 / 文件名 / 文书名）。"""
    if not name:
        return False
    lowered = name.lower()
    return any(marker in lowered for marker in SETTLEMENT_LIST_MARKERS)


def normalize_caliber_value(value: str) -> str:
    """两套口径的取值归一后比较：剥掉尾部 ICD 编码与空白。

    清单侧多为「疾病名称」（不带码），首页侧结构化来源带「（K35.9）」这类编码括注；
    不剥掉就会把同一个诊断判成两个值。
    """
    text = cell_text(value)
    text = _CODE_SUFFIX_RE.sub("", text)
    return _WHITESPACE_RE.sub("", text)


def guard_candidates(
    candidates: list[FieldCandidate],
    case: CasePackage,
) -> tuple[list[FieldCandidate], list[dict[str, Any]]]:
    """拦截：清单口径来源的候选不得用于回填首页受护字段。

    返回 ``(保留的候选, 被拦截的记录)``。被拦截的记录带取值、出处与拦截理由，
    交审计行与取材轨迹留痕。**只拦口径混用**：首页侧候选原样保留，
    不替换取值、不改置信、不动其他字段。
    """
    kept: list[FieldCandidate] = []
    blocked: list[dict[str, Any]] = []
    for candidate in candidates:
        source = candidate.evidence.doc_type if candidate.evidence else ""
        spec = FIELD_SPECS.get(candidate.field_name)
        if spec is None or not is_settlement_list_source(source):
            kept.append(candidate)
            continue
        blocked.append(
            {
                "field_name": candidate.field_name,
                "blocked_value": candidate.value or "",
                "blocked_source": source,
                "blocked_locator": candidate.evidence.locator() if candidate.evidence else "",
                "basis": BASIS_CALIBER,
                "reason": (
                    f"清单口径取值「{candidate.value or ''}」（来源 {source}）"
                    f"不得用于回填病案首页{candidate.field_name}"
                    "（清单依据住院诊疗过程，首页依据病情最复杂/资源消耗最多）"
                ),
            }
        )
    return kept, blocked


def audit_rows_from_metadata(metadata: dict[str, Any]) -> list[AuditRow]:
    """从工具出参的 metadata 还原审计行对象（供台账直接 append / 导出）。

    metadata 里的审计行以 ``AuditRow`` 的字段名（英文键）存放，因此这里能
    逐字还原，不另立一套列名口径。
    """
    rows: list[AuditRow] = []
    for raw in metadata.get("audit_rows") or []:
        if not isinstance(raw, dict):
            continue
        rows.append(
            AuditRow(
                field_name=str(raw.get("field_name", "")),
                field_value=str(raw.get("field_value", "")),
                candidate_value=str(raw.get("candidate_value", "")),
                action=str(raw.get("action", "")),
                status=str(raw.get("status", "")),
                failure_kind=str(raw.get("failure_kind", "")),
                source_doc=str(raw.get("source_doc", "")),
                source_locator=str(raw.get("source_locator", "")),
                quote=str(raw.get("quote", "")),
                basis=str(raw.get("basis", "")),
                model_call_id=str(raw.get("model_call_id", "")),
                confirmed_by=str(raw.get("confirmed_by", "")),
                confirmed_at=str(raw.get("confirmed_at", "")),
                change_reason=str(raw.get("change_reason", "")),
            )
        )
    return rows


def mark_adjudication(
    candidates: list[FieldCandidate],
    findings: "GuardrailFindings",
) -> tuple[list[FieldCandidate], dict[str, Any]]:
    """口径冲突时，把这一栏的候选标成「须人工裁定」。

    值本身**不改**（首页侧候选的值 / 出处 / 置信都不动），只多一个
    ``needs_adjudication`` 标记与一句说明：两份口径取值并列，工具不自动择一，
    这一栏须由编码员裁定后才进提交体。

    返回 ``(标记后的候选, 冲突记录)``；没有冲突时原样返回候选、冲突记录为空。
    """
    if not findings.has_conflict:
        return candidates, {}

    conflict = dict(findings.conflicts[0])
    summary = (
        f"口径冲突待人工裁定：清单口径「{conflict.get('settlement_value', '')}」"
        f"（{conflict.get('settlement_source', '')}）"
        f"与首页口径「{conflict.get('homepage_value', '')}」"
        f"（{conflict.get('homepage_source', '')}）两份取值并列，"
        "工具不自动择一（依据 "
        "domain/dictionaries/医保结算清单字段规范.md §4）"
    )
    marked: list[FieldCandidate] = []
    for candidate in candidates:
        if candidate.field_name != findings.field_name:
            marked.append(candidate)
            continue
        marked.append(
            replace(
                candidate,
                needs_adjudication=True,
                note=f"{candidate.note}；{summary}" if candidate.note else summary,
            )
        )
    conflict["resolution"] = "两份口径并列，交人工裁定（本工具不自动择一、不改任何一边的取值）"
    conflict["needs_adjudication"] = True
    return marked, conflict


# —— 内部工具 ——


def _error_code(raw: str) -> ErrorCode:
    """把来源登记的错误码转成枚举；不认识就归到工具失败（不吞、不改写）。"""
    if raw:
        try:
            return ErrorCode(raw)
        except ValueError:
            return ErrorCode.TOOL_FAILED
    return ErrorCode.TOOL_FAILED


def _value_from_table(
    table: StructuredTable,
    columns: tuple[str, ...],
) -> Optional[CaliberValue]:
    """从一张表里取第一个非空取值（按列优先级），带出处锚点。"""
    for column in columns:
        if column not in table.columns:
            continue
        for index, row in enumerate(table.rows):
            value = cell_text(row.get(column))
            if not value or value in PLACEHOLDER_VALUES:
                continue
            evidence = _cell_evidence(table, index, row, column)
            return CaliberValue(
                value=value,
                source=table.name,
                locator=evidence.locator() if evidence else "",
                quote=evidence.quote if evidence else value,
                evidence=evidence,
            )
    return None


def _role_value_from_table(table: StructuredTable, spec: FieldSpec) -> Optional[CaliberValue]:
    """角色列 + 取值列（如「诊断类型=主要诊断」+「诊断名称」）。

    有些清单导出与首页导出表同形（两列排版），没有「清单主要诊断」这类专属列名，
    这时按角色列认主要项。
    """
    for role_column in spec.homepage_role_columns:
        if role_column not in table.columns:
            continue
        for name_column in spec.homepage_name_columns:
            if name_column not in table.columns:
                continue
            for index, row in enumerate(table.rows):
                role = cell_text(row.get(role_column))
                if role not in spec.homepage_role_values:
                    continue
                value = cell_text(row.get(name_column))
                if not value or value in PLACEHOLDER_VALUES:
                    continue
                evidence = _cell_evidence(table, index, row, name_column)
                return CaliberValue(
                    value=value,
                    source=table.name,
                    locator=evidence.locator() if evidence else "",
                    quote=evidence.quote if evidence else value,
                    evidence=evidence,
                )
    return None


def _value_from_document(doc: Document, labels: tuple[str, ...]) -> Optional[CaliberValue]:
    """从清单文书的标签行取口径取值（带行号与字符区间）。

    只认行首的「标签：取值」形态（``主要诊断：短暂性脑缺血发作``）。
    标签必须**精确**命中白名单 —— 否则「其他诊断：脑梗死、高血压…」这类行
    会被当成主要诊断取走，取到的就不是清单口径的主诊断了。

    锚点满足 ``doc.text[char_start:char_end] == quote``，可回放。
    """
    for line_no, offset, content in _iter_lines(doc.text):
        match = _SETTLEMENT_LABEL_RE.match(content)
        if not match:
            continue
        label = match.group("label").strip()
        if label not in labels:
            continue
        value = match.group("value").strip().strip("。；;，,、")
        if not value or value in PLACEHOLDER_VALUES:
            continue
        index = content.find(value)
        if index < 0:
            # 锚点漂移：不静默把区间挪到行首 —— 那会指向别的内容。
            continue
        char_start = offset + index
        evidence = Evidence(
            doc_type=doc.doc_type or doc.doc_id,
            doc_id=doc.doc_id,
            line_no=line_no,
            char_start=char_start,
            char_end=char_start + len(value),
            quote=value,
        )
        return CaliberValue(
            value=value,
            source=doc.doc_id or doc.doc_type,
            locator=evidence.locator(),
            quote=value,
            evidence=evidence,
        )
    return None


def _iter_lines(text: str):
    """逐行产出 (行号, 行起始字符偏移, 行内容) —— 与 ``tools/doc_extract.py`` 同口径。"""
    offset = 0
    for line_no, raw in enumerate(text.splitlines(keepends=True), start=1):
        content = raw.rstrip("\r\n")
        yield line_no, offset, content
        offset += len(raw)


def _cell_evidence(
    table: StructuredTable,
    index: int,
    row: dict[str, Any],
    column: str,
) -> Optional[Evidence]:
    """结构化行的出处锚点：表名 + 行号 + 单元格内的字符区间。"""
    meta = row.get("__meta__") or {}
    value = cell_text(row.get(column))
    if not value:
        return None
    return Evidence(
        doc_type=str(meta.get("table_name") or table.name),
        doc_id=str(meta.get("doc_id") or table.doc_id),
        line_no=int(meta.get("row_no") or (index + 1)),
        char_start=0,
        char_end=len(value),
        quote=value,
    )


def caliber_guardrail_summary(
    case: CasePackage,
    field_name: str = "主要诊断",
) -> dict[str, Any]:
    """护栏一次核对的**摘要**（可直接落进轨迹与守门报告）。

    摘要里带 ``analysis_status`` 与护栏自己的 ``metadata``（护栏态、冲突、
    拦截记录），不含候选值 —— 护栏不产候选，它只说「这两套口径是不是一样」。

    CLI 的 ``run`` / ``extract`` 与桌面界面的三件套导出都要带这一段，
    因此只有这一份实现。
    """
    result = GuardrailTool().invoke({"field_name": field_name}, case)
    return {
        "analysis_status": result.analysis_status.value,
        **{key: value for key, value in result.metadata.items() if key != "analysis_status"},
    }


__all__ = [
    "ACTION_GUARDRAIL_BLOCK",
    "BASIS_CALIBER",
    "DOC_NUMBER_SETTLEMENT",
    "FIELD_SPECS",
    "SETTLEMENT_DOC_LABELS",
    "SETTLEMENT_LIST_MARKERS",
    "SOURCE_SETTLEMENT_SPEC",
    "STATUS_BLOCKED",
    "CaliberValue",
    "FieldSpec",
    "GuardrailFindings",
    "GuardrailQuery",
    "GuardrailTool",
    "audit_rows_from_metadata",
    "caliber_guardrail_summary",
    "guard_candidates",
    "is_settlement_list_source",
    "mark_adjudication",
    "normalize_caliber_value",
]
