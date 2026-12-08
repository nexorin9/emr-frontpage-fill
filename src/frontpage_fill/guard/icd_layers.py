"""守门 R12 / R13：ICD 编码三层校验（结构 → 字典映射 → 业务）。

**这一层是编码员最需要「机器先替我挡住」的地方**：一个位数写错的诊断码、
一个本院字典表里查不到的手术码、一个性别对不上的生殖系统诊断 —— 这三类错在
纸质首页上**看不出来**，进了结算清单却会被医保审核退回来，事后还得翻病历重查。

依据（文件 + 文号 + 条款 + 原文）：

- 主依据：``domain/dictionaries/医保编码规则_ICD与药品.md`` §1 / §2 / §5
  （医保发〔2019〕55号附件）——
  「编码校验的第一层是**结构校验**（位数、字符集、章节归属），第二层是**字典
  映射校验**（编码存在于官方字典库），第三层是**业务校验**（性别与诊断匹配、
  年龄限定、诊断与操作匹配）。」
- 旁证：``domain/cases/settlement_qc_cases.json`` qc-005（ICD-10 结构正例）、
  qc-007（性别不匹配负例）；``domain/cases/drg_mdc_cases.json``（急性阑尾炎 +
  腹腔镜下阑尾切除术 → MDCG 外科；新生儿肺炎 年龄 0 天 → MDCP）；
  ``domain/groupers/CHS-DRG分组逻辑.md`` §2 先期分组（年龄 < 29 天 → MDCP）
  与 §3 备注（生殖系统诊断按性别分流 MDCN / MDCM）。

**层序是硬约束，不是性能优化**：前一层**阻断**时，后一层**不被调用**。一个位数
就不对的码，就算它碰巧能在字典表里查到，也不该被判成「字典映射通过」。
因此本模块把三层做成三个**可数**的对象，``IcdLayerChecker`` 按固定次序调用并
记录**调用序列**，测试直接断言「结构层失败时字典层与业务层调用次数为 0」。

**唯一不阻断的例外是「字典未覆盖」**：它说明的是「本院这张表没收录」，不是
「编码错了」（§5：全量编码库在 code.nhsa.gov.cn 动态维护）。业务校验看的是
**诊断名称**与**术式名称**，与字典是否收录无关 —— 让一个字典覆盖问题把
「男 + 子宫肌瘤」这种真问题盖住，是本末倒置。所以字典未覆盖照样报出来
（要人工核对或更新字典表），但不拦住业务层继续判。

**「字典未覆盖」不等于「编码错误」**：全量编码库在 code.nhsa.gov.cn 动态维护、
无静态全量下载（§5），落地产品把字典表外置可更新（``CF_ICD_DICTIONARY``）。
本院表里查不到，只说明**这张表没覆盖**。因此字典层不过时的结论写成
「字典未覆盖（≠ 编码错误）」，改法是人工核对或更新院内字典表，不是改编码。

**结构层按「字典表声明的编码体系」判定**：§1 / §2 描述的是**医保版** 6 位骨架
（诊断 1 字母 + 5 数字、手术 6 位纯数字），而病案首页用的是**临床版**
（带小数点，如 ``K35.9`` / ``47.07``，依据 国卫办医发〔2016〕24号 第六条要求
院内字典表为临床版）。两套混用会把合法码判成不合格，因此结构层**按字典表
声明的版本选口径**，表没声明版本时两套都认 —— 与取材工具
``tools/icd_mapping.py`` 的口径完全一致，两层不会出现两套结论。

**业务层的口径走外置规则表**（``CF_ICD_BUSINESS_RULES``）：性别限定、年龄限定、
诊断与操作配对三类条目各自带依据与依据类型；``basis_kind = 经验推断`` 的条目
命中时只进**待确认清单**（advisories），只提示、不拦提交 —— 与全项目「没有
依据的判断不进硬规则」一致。

**三态纪律**：编码栏取材失败（``failed``）→ 判不了，不当成「没有编码」；
字典表 / 规则表读不动 → 判不了，不当成「校验通过」。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..errors import ErrorCode, ExtractionError
from ..models import FieldStatus
from ..tools.icd_mapping import (
    CODE_TYPE_SPECS,
    IcdDictionary,
    icd_dictionary_from_env,
    normalize_code,
)
from .rules import (
    BaseRule,
    FieldSnapshot,
    RuleBasis,
    RuleOutcome,
    RuleStatus,
    Violation,
)

# —— 层名（固定次序；前层不过不进入后层）——

LAYER_STRUCTURE = "structure"
LAYER_MAPPING = "mapping"
LAYER_BUSINESS = "business"
LAYER_ORDER: tuple[str, ...] = (LAYER_STRUCTURE, LAYER_MAPPING, LAYER_BUSINESS)

LAYER_TITLES = {
    LAYER_STRUCTURE: "结构校验",
    LAYER_MAPPING: "字典映射校验",
    LAYER_BUSINESS: "业务校验",
}

# —— 依据（文件 + 文号 + 条款 + 原文摘录）——

SOURCE_ICD_RULES = "domain/dictionaries/医保编码规则_ICD与药品.md"
DOC_NUMBER_ICD_RULES = "医保发〔2019〕55号附件"
SOURCE_QC_CASES = "domain/cases/settlement_qc_cases.json"
SOURCE_DRG_CASES = "domain/cases/drg_mdc_cases.json"
SOURCE_CHS_DRG = "domain/groupers/CHS-DRG分组逻辑.md"
DOC_NUMBER_CHS_DRG = "医保办发〔2019〕36号"

#: §5 应用要点（三层顺序）—— 主依据原文，逐字摘录。
QUOTE_LAYER_ORDER = (
    "编码校验的第一层是**结构校验**（位数、字符集、章节归属），"
    "第二层是**字典映射校验**（编码存在于官方字典库），"
    "第三层是**业务校验**（性别与诊断匹配、年龄限定、诊断与操作匹配）。"
)

R12_BASIS = RuleBasis(
    source_file=SOURCE_ICD_RULES,
    clause="§1 疾病诊断编码（ICD-10 医保版）6 位结构 + §5 应用要点（编码校验三层）",
    quote=(
        "疾病诊断编码 6 位结构：第 1-3 位类目为 1 位大写英文字母 + 2 位阿拉伯数字，"
        "第 4 位亚目为 1 位阿拉伯数字，第 5-6 位延拓的区分码为 2 位阿拉伯数字。"
        "／" + QUOTE_LAYER_ORDER
    ),
    doc_number=DOC_NUMBER_ICD_RULES,
)

R13_BASIS = RuleBasis(
    source_file=SOURCE_ICD_RULES,
    clause="§2 手术操作编码（ICD-9-CM-3 医保版）6 位结构 + §5 应用要点（编码校验三层）",
    quote=(
        "手术操作编码全部由阿拉伯数字组成的 6 位码：第 1-2 位类目为手术章节，"
        "第 3 位亚目为手术大类，第 4 位细目为手术大类细分，"
        "第 5-6 位延拓的区分码为具体手术操作名称。"
        "／" + QUOTE_LAYER_ORDER
    ),
    doc_number=DOC_NUMBER_ICD_RULES,
)

#: 结构层的默认依据（§1 / §2 的编码骨架）—— 规则自带依据时用规则那份。
STRUCTURE_BASIS = RuleBasis(
    source_file=SOURCE_ICD_RULES,
    clause="§1 / §2 编码结构（位数 + 字符集 + 章节归属）",
    quote=(
        "疾病诊断编码 6 位结构：1 位大写英文字母 + 2 位阿拉伯数字为类目，"
        "第 4 位亚目 1 位阿拉伯数字，第 5-6 位延拓的区分码 2 位阿拉伯数字。"
        "／手术操作编码全部由阿拉伯数字组成的 6 位码。"
    ),
    doc_number=DOC_NUMBER_ICD_RULES,
)

#: 字典映射层的依据（§5 第二层）——「编码存在于官方字典库」。
MAPPING_BASIS = RuleBasis(
    source_file=SOURCE_ICD_RULES,
    clause="§5 应用要点（编码校验第二层：字典映射校验 —— 编码存在于官方字典库）",
    quote=(
        "第二层是**字典映射校验**（编码存在于官方字典库）。"
        "全量字典数据在 code.nhsa.gov.cn 动态维护，落地产品应设计成字典表外置可更新，不要硬编码。"
    ),
    doc_number=DOC_NUMBER_ICD_RULES,
)

R12_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_QC_CASES,
        clause="qc-005",
        quote="1 字母+2 数字类目 + 亚目 + 延拓码共 6 位结构合规",
        doc_number="—（案例集依据栏：医保编码规则 §1，医保发〔2019〕55号）",
    ),
    RuleBasis(
        source_file=SOURCE_QC_CASES,
        clause="qc-007",
        quote="生殖系统诊断按性别分流，男性出现女性专属诊断不符",
        doc_number="—（案例集依据栏：CHS-DRG MDC 性别分流规则 + 编码业务校验三层 §5-3）",
    ),
    RuleBasis(
        source_file=SOURCE_CHS_DRG,
        clause="§3 26 个 MDC 全表（备注）",
        quote="注意：生殖系统诊断按性别差异分入 MDCN 或 MDCM。",
        doc_number=DOC_NUMBER_CHS_DRG,
    ),
)

R13_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_DRG_CASES,
        clause="主诊断 急性阑尾炎 + 主要操作 腹腔镜下阑尾切除术",
        quote="女性生殖系统 + 手术室手术；生殖系统诊断按性别分流 MDCN/MDCM",
        doc_number=DOC_NUMBER_CHS_DRG,
    ),
    RuleBasis(
        source_file=SOURCE_CHS_DRG,
        clause="§5 审核场景要点（高编码风险点）",
        quote="主要操作与主要诊断不匹配",
        doc_number=DOC_NUMBER_CHS_DRG,
    ),
)

# —— 判定算子（与 spec.md 规则表两行呼应）——

OPERATOR_R12 = (
    "结构层（位数 + 字符集 + 章节归属）→ 字典映射层（编码 ∈ 字典库）"
    "→ 业务层（性别与诊断匹配 / 年龄限定）；前层不过不进入后层"
)
OPERATOR_R13 = (
    "结构层（位数 + 字符集 + 章节归属）→ 字典映射层（编码 ∈ 字典库）"
    "→ 业务层（诊断与操作匹配）；前层不过不进入后层"
)

# —— 业务规则表（外置可更新）——

ENV_ICD_BUSINESS_RULES = "CF_ICD_BUSINESS_RULES"
DEFAULT_BUSINESS_RULES_PATH = Path(__file__).with_name("icd_business_rules.default.json")

# —— 栏位名（候选里的字段名；院内导出表列名不完全一致，取并集）——

DIAGNOSIS_CODE_FIELDS = ("诊断代码", "诊断编码")
OPERATION_CODE_FIELDS = ("手术代码", "手术编码")
DIAGNOSIS_NAME_FIELDS = ("主要诊断", "其他诊断")
OPERATION_NAME_FIELDS = ("主要手术", "主要手术操作", "其他手术", "其他手术操作")
SEX_FIELDS = ("性别",)
AGE_FIELDS = ("年龄",)

#: 名称栏里尾部括号包着的编码（如「急性化脓性阑尾炎（穿孔性）（K35.9）」）。
_CODE_IN_PARENS = re.compile(r"[（(]\s*([A-Za-z0-9.]+)\s*[）)]\s*$")
#: 看起来像编码的取值（用于判断括号里那一段是不是编码）。
_CODE_LOOKALIKE = (
    re.compile(r"^[A-Z]\d{5}$"),  # ICD-10 医保版 6 位
    re.compile(r"^[A-Z]\d{2}\.\d{1,3}$"),  # ICD-10 临床版
    re.compile(r"^\d{6}$"),  # ICD-9-CM-3 医保版 6 位
    re.compile(r"^\d{2}\.\d{1,2}$"),  # ICD-9-CM-3 临床版
)

#: 性别取值归一。
_SEX_MAP = {
    "男": "男",
    "男性": "男",
    "m": "男",
    "male": "男",
    "1": "男",
    "女": "女",
    "女性": "女",
    "f": "女",
    "female": "女",
    "2": "女",
}

#: 年龄取值：数字 + 可选单位。
_AGE_PATTERN = re.compile(
    r"^(?:出生\s*)?(\d+(?:\.\d+)?)\s*(周岁|岁|年|个月|月|周|天|日|days?)?$",
    re.IGNORECASE,
)

#: 一年按 365 天折算（仅用于把「岁」换算成天，好与「< 29 天」这类日限比较）。
DAYS_PER_YEAR = 365


# —— 结构口径 ——


@dataclass(frozen=True)
class StructureProfile:
    """一套编码体系下的结构口径。

    正则直接取自 ``tools/icd_mapping.py`` 的 ``CODE_TYPE_SPECS``（同一套口径，
    两处不各写一份），这里只补上「位数 / 字母数 / 小数点」的诊断信息 ——
    校验不通过时要能说清是**哪一项**不对，而不是只说「格式错」。
    """

    name: str
    pattern: re.Pattern
    digits: tuple[int, ...]
    letters: int
    dot: str  # required | forbidden


def _structure_profiles(code_type: str) -> tuple[StructureProfile, ...]:
    """取某类编码的两套结构口径（医保版 / 临床版）。"""
    spec = CODE_TYPE_SPECS[code_type]
    if code_type == "diagnosis":
        return (
            StructureProfile("医保版", re.compile(spec.insurance_pattern), (5,), 1, "forbidden"),
            StructureProfile("临床版", re.compile(spec.clinical_pattern), (3, 4, 5), 1, "required"),
        )
    return (
        StructureProfile("医保版", re.compile(spec.insurance_pattern), (6,), 0, "forbidden"),
        StructureProfile("临床版", re.compile(spec.clinical_pattern), (3, 4), 0, "required"),
    )


# —— 层结果 ——


@dataclass(frozen=True)
class LayerResult:
    """一层的判定结果。

    ``ok`` 为真表示本层**通过**（可以进入下一层）；为假时 ``status`` 说明
    未过的性质：``violation``（不合规）/ ``not_covered``（字典未覆盖）/
    ``indeterminate``（判不了，字典表或规则表不可用）。

    ``blocking`` 说明本层未过是否**阻断**下一层：

    - 结构不合格 → 阻断（码都不成形，谈后面的校验没意义）；
    - 字典映射判不了（字典表读不动）→ 阻断（后层的结论依赖字典状态）；
    - **字典未覆盖 → 不阻断**：它说明的是「本院这张表没收录」，不是「编码错了」。
      业务校验看的是**诊断名称**与**术式名称**，与字典是否收录无关 —— 让一个
      字典覆盖问题把「男 + 子宫肌瘤」这种真问题盖住，是本末倒置。
    """

    layer: str
    code: str
    ok: bool
    status: str
    kind: str = ""
    message: str = ""
    basis: Optional[RuleBasis] = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    #: 本层未过时是否阻断下一层（通过时恒为 False）。
    blocking: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "layer_title": LAYER_TITLES.get(self.layer, self.layer),
            "code": self.code,
            "ok": self.ok,
            "status": self.status,
            "kind": self.kind,
            "message": self.message,
            "basis": self.basis.to_dict() if self.basis else None,
            "detail": dict(self.detail),
            "blocking": self.blocking,
        }


@dataclass(frozen=True)
class LayerFinding:
    """一条要交给人的发现（业务层用，也用于汇总违规）。"""

    layer: str
    code: str
    kind: str
    message: str
    basis: RuleBasis
    basis_kind: str = "明文"
    context: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "layer_title": LAYER_TITLES.get(self.layer, self.layer),
            "code": self.code,
            "kind": self.kind,
            "message": self.message,
            "basis": self.basis.to_dict(),
            "basis_kind": self.basis_kind,
            "context": dict(self.context),
        }


@dataclass
class CodeEntry:
    """待校验的一条编码。"""

    code: str
    code_type: str
    name: str = ""
    field_name: str = ""
    is_main: bool = False
    sources: list[str] = field(default_factory=list)


@dataclass
class LayerReport:
    """一次三层校验的完整结果。"""

    checks: list[CodeCheck] = field(default_factory=list)
    findings: list[LayerFinding] = field(default_factory=list)
    layer_calls: dict[str, int] = field(default_factory=dict)
    call_sequence: list[list[str]] = field(default_factory=list)
    error_code: str = ""
    error_message: str = ""

    @property
    def ok(self) -> bool:
        return not self.findings and not self.error_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "layer_calls": dict(self.layer_calls),
            "call_sequence": [list(item) for item in self.call_sequence],
            "findings": [item.to_dict() for item in self.findings],
            "checks": [item.to_dict() for item in self.checks],
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


@dataclass
class CodeCheck:
    """一条编码走完三层的记录。"""

    entry: CodeEntry
    layers: list[LayerResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.layers) and bool(self.layers)

    @property
    def stopped_at(self) -> str:
        """停在哪一层（通过到底时为空）。"""
        for item in self.layers:
            if not item.ok:
                return item.layer
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.entry.code,
            "code_type": self.entry.code_type,
            "name": self.entry.name,
            "field_name": self.entry.field_name,
            "is_main": self.entry.is_main,
            "ok": self.ok,
            "stopped_at": self.stopped_at,
            "layers": [item.to_dict() for item in self.layers],
        }


# —— 业务规则表 ——


@dataclass(frozen=True)
class SexRestriction:
    """性别限定条目：某条诊断只出现在某一性别。"""

    entry_id: str
    name_includes: str
    code_prefix: str
    required_sex: str
    basis: RuleBasis
    basis_kind: str = "明文"
    note: str = ""


@dataclass(frozen=True)
class AgeRestriction:
    """年龄限定条目：某条诊断有年龄区间。"""

    entry_id: str
    name_includes: str
    code_prefix: str
    min_age_days: Optional[int]
    max_age_days: Optional[int]
    basis: RuleBasis
    basis_kind: str = "明文"
    note: str = ""


@dataclass(frozen=True)
class OperationPair:
    """诊断与操作配对条目：主诊断要求主手术落在某类码 / 某类术式。"""

    entry_id: str
    diagnosis_name_includes: str
    diagnosis_code_prefix: str
    operation_name_includes: str
    operation_code_prefix: str
    basis: RuleBasis
    basis_kind: str = "明文"
    note: str = ""


@dataclass
class BusinessRuleTable:
    """业务校验规则表（外置可更新）。"""

    sex_restrictions: list[SexRestriction] = field(default_factory=list)
    age_restrictions: list[AgeRestriction] = field(default_factory=list)
    operation_pairs: list[OperationPair] = field(default_factory=list)
    source: str = ""
    version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "version": self.version,
            "sex_restrictions": len(self.sex_restrictions),
            "age_restrictions": len(self.age_restrictions),
            "operation_pairs": len(self.operation_pairs),
        }


def _basis_from_json(raw: Any, *, where: str) -> RuleBasis:
    """把规则表里的依据段转成 ``RuleBasis``；写坏一律显式报错。"""
    if not isinstance(raw, Mapping):
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            f"业务规则表 {where} 的 basis 必须是对象",
            where=where,
            got=type(raw).__name__,
        )
    missing = [
        key
        for key in ("source_file", "clause", "quote")
        if not str(raw.get(key, "") or "").strip()
    ]
    if missing:
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            f"业务规则表 {where} 的 basis 缺字段：{missing}",
            where=where,
            missing=missing,
        )
    return RuleBasis(
        source_file=str(raw["source_file"]).strip(),
        clause=str(raw["clause"]).strip(),
        quote=str(raw["quote"]).strip(),
        doc_number=str(raw.get("doc_number", "") or "").strip(),
        quote_kind=str(raw.get("quote_kind", "原文摘录") or "原文摘录").strip(),
    )


def load_business_rules(path: Path | str) -> BusinessRuleTable:
    """读一份业务校验规则表。读不动或结构不对一律显式报错（E2401）。"""
    target = Path(path)
    if not target.exists():
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            "业务校验规则表不存在",
            path=str(target),
            variable=ENV_ICD_BUSINESS_RULES,
        )
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            "业务校验规则表读不动（须为 UTF-8 编码的 JSON）",
            path=str(target),
            detail=str(err),
        ) from None
    try:
        data = json.loads(raw)
    except ValueError as err:
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            "业务校验规则表不是合法 JSON",
            path=str(target),
            detail=str(err),
        ) from None
    if not isinstance(data, Mapping):
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            "业务校验规则表顶层必须是对象",
            path=str(target),
            got=type(data).__name__,
        )

    table = BusinessRuleTable(
        source=str(target),
        version=str(data.get("meta", {}).get("table_version", "") or "")
        if isinstance(data.get("meta"), Mapping)
        else "",
    )

    for item in _table_items(data, "sex_restricted"):
        where = f"sex_restricted[{item.get('id', '?')}]"
        basis_kind = str(item.get("basis_kind", "明文") or "明文")
        if basis_kind not in {"明文", "经验推断"}:
            raise ExtractionError(
                ErrorCode.ICD_BUSINESS_RULES_INVALID,
                f"{where} 的 basis_kind 只能是「明文」或「经验推断」",
                where=where,
                basis_kind=basis_kind,
            )
        required_sex = str(item.get("required_sex", "") or "").strip()
        if required_sex not in {"男", "女"}:
            raise ExtractionError(
                ErrorCode.ICD_BUSINESS_RULES_INVALID,
                f"{where} 的 required_sex 只能是「男」或「女」",
                where=where,
                required_sex=required_sex,
            )
        table.sex_restrictions.append(
            SexRestriction(
                entry_id=str(item.get("id", "") or ""),
                name_includes=str(item.get("name_includes", "") or ""),
                code_prefix=str(item.get("code_prefix", "") or "").upper(),
                required_sex=required_sex,
                basis=_basis_from_json(item.get("basis"), where=where),
                basis_kind=basis_kind,
                note=str(item.get("note", "") or ""),
            )
        )

    for item in _table_items(data, "age_restricted"):
        where = f"age_restricted[{item.get('id', '?')}]"
        basis_kind = str(item.get("basis_kind", "明文") or "明文")
        if basis_kind not in {"明文", "经验推断"}:
            raise ExtractionError(
                ErrorCode.ICD_BUSINESS_RULES_INVALID,
                f"{where} 的 basis_kind 只能是「明文」或「经验推断」",
                where=where,
                basis_kind=basis_kind,
            )
        table.age_restrictions.append(
            AgeRestriction(
                entry_id=str(item.get("id", "") or ""),
                name_includes=str(item.get("name_includes", "") or ""),
                code_prefix=str(item.get("code_prefix", "") or "").upper(),
                min_age_days=_optional_int(item.get("min_age_days")),
                max_age_days=_optional_int(item.get("max_age_days")),
                basis=_basis_from_json(item.get("basis"), where=where),
                basis_kind=basis_kind,
                note=str(item.get("note", "") or ""),
            )
        )

    for item in _table_items(data, "operation_pairs"):
        where = f"operation_pairs[{item.get('id', '?')}]"
        basis_kind = str(item.get("basis_kind", "明文") or "明文")
        if basis_kind not in {"明文", "经验推断"}:
            raise ExtractionError(
                ErrorCode.ICD_BUSINESS_RULES_INVALID,
                f"{where} 的 basis_kind 只能是「明文」或「经验推断」",
                where=where,
                basis_kind=basis_kind,
            )
        table.operation_pairs.append(
            OperationPair(
                entry_id=str(item.get("id", "") or ""),
                diagnosis_name_includes=str(item.get("diagnosis_name_includes", "") or ""),
                diagnosis_code_prefix=str(item.get("diagnosis_code_prefix", "") or "").upper(),
                operation_name_includes=str(item.get("operation_name_includes", "") or ""),
                operation_code_prefix=str(item.get("operation_code_prefix", "") or "").upper(),
                basis=_basis_from_json(item.get("basis"), where=where),
                basis_kind=basis_kind,
                note=str(item.get("note", "") or ""),
            )
        )

    return table


def _table_items(data: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """取规则表里的一段；必须是数组，元素必须是对象。"""
    items = data.get(key, [])
    if items is None:
        return []
    if not isinstance(items, list):
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            f"业务规则表 {key} 段必须是数组",
            section=key,
            got=type(items).__name__,
        )
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ExtractionError(
                ErrorCode.ICD_BUSINESS_RULES_INVALID,
                f"业务规则表 {key}[{index}] 必须是对象",
                section=key,
                index=index,
                got=type(item).__name__,
            )
    return [dict(item) for item in items]


def _optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ExtractionError(
            ErrorCode.ICD_BUSINESS_RULES_INVALID,
            "业务规则表的年龄上下限必须是整数",
            value=str(value),
        ) from None


def business_rules_from_env(env: Optional[Mapping[str, str]] = None) -> BusinessRuleTable:
    """按环境变量取业务规则表；没设就用随包默认表。"""
    source = os.environ if env is None else env
    path = str(source.get(ENV_ICD_BUSINESS_RULES, "") or "").strip()
    if not path:
        return load_business_rules(DEFAULT_BUSINESS_RULES_PATH)
    return load_business_rules(path)


# —— 上下文（患者性别 / 年龄 / 主诊断 / 主手术）——


@dataclass
class AgeParse:
    """年龄解析结果。"""

    ok: bool
    years: Optional[float] = None
    days: Optional[int] = None
    unit: str = ""
    reason: str = ""
    note: str = ""


def parse_age(raw: str) -> AgeParse:
    """把年龄取值解析成「岁」与「天」。

    单位缺失时按**岁**处理并在 ``note`` 里说明 —— 结算清单字段规范写明
    「不足1周岁按天」，因此带单位的「0 天」与不带单位的「0」含义不同，
    判不出来时宁可说明，也不默默换一种口径。
    """
    text = (raw or "").strip()
    if not text:
        return AgeParse(False, None, None, "", "empty", "取值为空")
    matched = _AGE_PATTERN.match(text)
    if not matched:
        return AgeParse(False, None, None, "", "unparsable", "无法解析为年龄")
    value = float(matched.group(1))
    unit = (matched.group(2) or "").strip().lower()
    if unit in {"天", "日", "day", "days"}:
        return AgeParse(True, value / DAYS_PER_YEAR, int(value), unit)
    if unit in {"周"}:
        days = int(value * 7)
        return AgeParse(True, value / 52.0, days, unit)
    if unit in {"月", "个月"}:
        days = int(value * 30)
        return AgeParse(True, value / 12.0, days, unit)
    return AgeParse(
        True,
        value,
        int(value * DAYS_PER_YEAR),
        "岁",
        note="取值未带单位，按岁处理",
    )


@dataclass
class CaseContext:
    """业务层需要的病例上下文（性别 / 年龄 / 主诊断 / 主手术）。"""

    sex: str = ""
    sex_state: str = "missing"  # ok | missing | failed | ambiguous
    age: AgeParse = field(default_factory=lambda: AgeParse(False))
    age_state: str = "missing"
    main_diagnosis_name: str = ""
    main_diagnosis_code: str = ""
    main_operation_name: str = ""
    main_operation_code: str = ""


def build_case_context(snapshot: FieldSnapshot) -> CaseContext:
    """从候选快照里取业务层要的上下文。

    三态纪律与全项目一致：取值失败 → ``failed``；来源中确无 → ``missing``；
    多个不同取值 → ``ambiguous``（不自动择一）。
    """
    context = CaseContext()

    sex_raw, sex_state = _resolve_field(snapshot, SEX_FIELDS)
    context.sex_state = sex_state
    context.sex = _normalize_sex(sex_raw) if sex_state == "ok" else ""

    age_raw, age_state = _resolve_field(snapshot, AGE_FIELDS)
    context.age_state = age_state
    context.age = parse_age(age_raw) if age_state == "ok" else AgeParse(False)

    for entry in collect_code_entries(snapshot, "diagnosis"):
        if not entry.is_main:
            continue
        context.main_diagnosis_name = entry.name
        context.main_diagnosis_code = entry.code
        break
    for entry in collect_code_entries(snapshot, "operation"):
        if not entry.is_main:
            continue
        context.main_operation_name = entry.name
        context.main_operation_code = entry.code
        break
    return context


def _resolve_field(snapshot: FieldSnapshot, names: Sequence[str]) -> tuple[str, str]:
    """取某栏的取值与状态，返回 ``(取值, 状态)``。"""
    status = snapshot.status_of(*names)
    if status is FieldStatus.FAILED:
        return "", "failed"
    values = snapshot.values_of(*names)
    if not values:
        return "", "missing"
    if len(values) > 1:
        return values[0], "ambiguous"
    return values[0], "ok"


def _normalize_sex(raw: str) -> str:
    text = (raw or "").strip()
    return _SEX_MAP.get(text, _SEX_MAP.get(text.lower(), ""))


# —— 取编码条目 ——


def split_name_code(value: str, source_tool: str = "") -> tuple[str, str]:
    """把「名称（编码）」拆成 ``(名称, 编码)``；括号里不是编码就原样返回。"""
    text = (value or "").strip()
    matched = _CODE_IN_PARENS.search(text)
    if not matched:
        return text, ""
    token = matched.group(1).strip().upper()
    if not _looks_like_code(token, source_tool):
        return text, ""
    return text[: matched.start()].strip(), token


def _looks_like_code(token: str, source_tool: str = "") -> bool:
    """判断括号里那一段是不是编码。

    两种认法：

    - **严格**：符合 ICD 编码的正规写法（字母 + 数字 / 6 位纯数字）；
    - **宽松**：只对结构化来源工具产出的候选放宽 —— 那个工具是把「诊断名称 +
      诊断代码」拼在一起的，括号里那一段**就是**来源表里的编码单元格，
      哪怕写错了（位数不对、字母漏了）也要提取出来，交给结构层判不合格 ——
      结构层的活儿正是抓这种码。对文书抽取出来的名称不��宽，免得把
      「术后随访（2026）」里的年份当成编码。
    """
    if any(pattern.match(token) for pattern in _CODE_LOOKALIKE):
        return True
    if source_tool != "structured_source":
        return False
    if not re.match(r"^[A-Z0-9.]+$", token):
        return False
    if re.match(r"^[A-Z]\d", token):
        return True
    return token.isdigit() and 3 <= len(token) <= 6


def collect_code_entries(snapshot: FieldSnapshot, code_type: str) -> list[CodeEntry]:
    """从候选快照里收集待校验的编码条目。

    两个来源合并：**编码栏**（字典映射工具产出）与**名称栏**（名称尾部括号里
    带的编码）。按编码去重，同一编码先从编码栏收、后从名称栏补名称 ——
    两处是同一个编码的两条证据，不该算成两条编码。
    """
    code_fields = DIAGNOSIS_CODE_FIELDS if code_type == "diagnosis" else OPERATION_CODE_FIELDS
    name_fields = DIAGNOSIS_NAME_FIELDS if code_type == "diagnosis" else OPERATION_NAME_FIELDS

    entries: dict[str, CodeEntry] = {}

    def _upsert(code: str, name: str, field_name: str, is_main: bool) -> None:
        existing = entries.get(code)
        if existing is None:
            entries[code] = CodeEntry(
                code=code,
                code_type=code_type,
                name=name,
                field_name=field_name,
                is_main=is_main,
                sources=[field_name],
            )
            return
        if not existing.name and name:
            existing.name = name
            existing.field_name = field_name
        existing.is_main = existing.is_main or is_main
        if field_name not in existing.sources:
            existing.sources.append(field_name)

    for field_name in code_fields:
        for candidate in snapshot.candidates(field_name):
            if candidate.status is not FieldStatus.FILLED:
                continue
            code = normalize_code(candidate.value)
            if not code:
                continue
            _upsert(code, "", field_name, field_name.startswith("主要"))

    for field_name in name_fields:
        for candidate in snapshot.candidates(field_name):
            if candidate.status is not FieldStatus.FILLED:
                continue
            name, code = split_name_code(candidate.value or "", candidate.source_tool)
            if not code:
                continue
            _upsert(code, name, field_name, field_name.startswith("主要"))

    return list(entries.values())


# —— 三层 ——


class StructureLayer:
    """第一层：结构校验（位数 + 字符集 + 章节归属）。

    口径按字典表声明的编码体系选：``clinical`` 只认临床版、``insurance`` 只认
    医保版、``unknown``（表没声明版本）两套都认。
    """

    name = LAYER_STRUCTURE

    def __init__(self, system: str = "unknown", basis: Optional[RuleBasis] = None) -> None:
        self.system = system
        self.basis = basis or STRUCTURE_BASIS

    def check(self, entry: CodeEntry) -> LayerResult:
        code = entry.code
        profiles = _structure_profiles(entry.code_type)
        accepted = [item for item in profiles if self.system in ("unknown", self._system_of(item))]
        if not accepted:
            accepted = list(profiles)

        for profile in accepted:
            if profile.pattern.match(code):
                return LayerResult(
                    layer=self.name,
                    code=code,
                    ok=True,
                    status="pass",
                    kind="structure_ok",
                    message=f"结构合规（{profile.name}）",
                    detail={"profile": profile.name},
                )

        return self._diagnose(entry, accepted)

    @staticmethod
    def _system_of(profile: StructureProfile) -> str:
        return "insurance" if profile.name == "医保版" else "clinical"

    def _diagnose(self, entry: CodeEntry, accepted: Sequence[StructureProfile]) -> LayerResult:
        """不匹配时逐项说清：字符集、章节归属、位数各是什么问题。"""
        code = entry.code
        letters = [char for char in code if char.isalpha()]
        digits = [char for char in code if char.isdigit()]
        illegal = sorted({char for char in code if not (char.isalnum() or char == ".")})

        if illegal:
            return self._fail(entry, "charset", f"编码含非法字符 {'、'.join(illegal)}")
        if code.count(".") > 1:
            return self._fail(entry, "charset", "编码含多个小数点")

        if entry.code_type == "diagnosis":
            if len(letters) != 1:
                return self._fail(
                    entry,
                    "charset",
                    f"ICD-10 诊断码须含且只含 1 位英文字母，当前 {len(letters)} 位",
                )
            if not ("A" <= letters[0] <= "Z"):
                return self._fail(
                    entry,
                    "chapter",
                    "章节归属不符：ICD-10 首位须为 A–Z 的章节字母（U 为特殊目的章），"
                    f"当前为「{letters[0]}」",
                )
        elif letters:
            return self._fail(
                entry,
                "charset",
                f"ICD-9-CM-3 手术码须全部由阿拉伯数字组成，当前含字母 {'、'.join(letters)}",
            )

        allowed_digits = sorted({count for profile in accepted for count in profile.digits})
        if len(digits) not in allowed_digits:
            return self._fail(
                entry,
                "length",
                f"编码位数不符：当前 {len(digits)} 位数字，须为 {' / '.join(str(c) for c in allowed_digits)} 位",
            )

        has_dot = "." in code
        requires_dot = any(profile.dot == "required" for profile in accepted)
        if has_dot and not requires_dot:
            return self._fail(entry, "charset", "医保版编码不含小数点，请按 6 位纯数字填写")
        if has_dot and requires_dot:
            return self._fail(
                entry,
                "charset",
                "编码的小数点位置不符：临床版须为「类目 + 小数点 + 延拓码」，如 K35.9 / 47.07",
            )
        return self._fail(
            entry,
            "charset",
            "编码缺小数点：临床版须写作「类目 + 小数点 + 延拓码」，如 K35.9 / 47.07",
        )

    def _fail(self, entry: CodeEntry, kind: str, message: str) -> LayerResult:
        return LayerResult(
            layer=self.name,
            code=entry.code,
            ok=False,
            status="violation",
            kind=f"structure_{kind}",
            message=message,
            basis=self.basis,
            detail={"kind": kind},
            # 结构不合格阻断后两层：码都不成形，谈后面的校验没意义。
            blocking=True,
        )


class MappingLayer:
    """第二层：字典映射校验（编码存在于字典库）。

    字典表外置可更新（``CF_ICD_DICTIONARY``）。查不到 → **字典未覆盖**，
    这是「这张表没覆盖」，**不是**「编码写错了」；改法是人工核对或更新院内
    字典表，不是把编码改掉。
    """

    name = LAYER_MAPPING

    def __init__(
        self,
        dictionary: Optional[IcdDictionary],
        basis: Optional[RuleBasis] = None,
    ) -> None:
        self.dictionary = dictionary
        self.basis = basis or MAPPING_BASIS

    def check(self, entry: CodeEntry) -> LayerResult:
        if self.dictionary is None:
            return LayerResult(
                layer=self.name,
                code=entry.code,
                ok=False,
                status="indeterminate",
                kind="dictionary_unavailable",
                message="院内 ICD 字典表不可用，字典映射层判不了",
                basis=self.basis,
                # 字典表不可用 → 判不了，后层结论依赖字典状态，阻断。
                blocking=True,
            )
        entries = self.dictionary.entries_for(entry.code_type)
        if entry.code in entries:
            return LayerResult(
                layer=self.name,
                code=entry.code,
                ok=True,
                status="pass",
                kind="mapping_ok",
                message=f"字典命中：{entries[entry.code]}",
                detail={"dictionary": self.dictionary.describe()},
            )
        return LayerResult(
            layer=self.name,
            code=entry.code,
            ok=False,
            status="not_covered",
            kind="mapping_not_covered",
            message=(
                f"编码 {entry.code} 在院内 ICD 字典表（{self.dictionary.describe()}）中"
                "字典未覆盖（≠ 编码错误），须人工核对或更新院内字典表"
            ),
            basis=self.basis,
            detail={"dictionary": self.dictionary.describe()},
            # 字典未覆盖**不阻断**业务层：业务校验看的是诊断名称与术式名称，
            # 与字典是否收录无关。让字典覆盖问题盖住「男 + 子宫肌瘤」这种真问题
            # 是本末倒置（见 LayerResult.blocking 的说明）。
            blocking=False,
        )


class BusinessLayer:
    """第三层：业务校验（性别与诊断匹配 / 年龄限定 / 诊断与操作匹配）。

    口径走外置规则表。每条命中都带**条目自己的依据**；``basis_kind=经验推断``
    的条目命中时只进待确认清单，不拦提交。
    """

    name = LAYER_BUSINESS

    def __init__(self, table: BusinessRuleTable) -> None:
        self.table = table

    def check(
        self,
        entry: CodeEntry,
        context: CaseContext,
    ) -> tuple[LayerResult, list[LayerFinding]]:
        findings: list[LayerFinding] = []
        indeterminate: list[str] = []

        if entry.code_type == "diagnosis":
            findings.extend(self._sex_findings(entry, context, indeterminate))
            findings.extend(self._age_findings(entry, context, indeterminate))
        elif entry.code_type == "operation" and entry.is_main:
            findings.extend(self._pair_findings(entry, context, indeterminate))

        if findings:
            return (
                LayerResult(
                    layer=self.name,
                    code=entry.code,
                    ok=False,
                    status="violation",
                    kind="business_violation",
                    message="；".join(item.message for item in findings),
                    detail={"finding_kinds": [item.kind for item in findings]},
                    blocking=True,
                ),
                findings,
            )
        if indeterminate:
            return (
                LayerResult(
                    layer=self.name,
                    code=entry.code,
                    ok=False,
                    status="indeterminate",
                    kind="business_indeterminate",
                    message=f"业务校验判不了：{'、'.join(indeterminate)}",
                    detail={"indeterminate": indeterminate},
                    blocking=True,
                ),
                [],
            )
        return (
            LayerResult(
                layer=self.name,
                code=entry.code,
                ok=True,
                status="pass",
                kind="business_ok",
                message="业务校验通过",
            ),
            [],
        )

    # —— 性别与诊断匹配 ——

    def _sex_findings(
        self,
        entry: CodeEntry,
        context: CaseContext,
        indeterminate: list[str],
    ) -> list[LayerFinding]:
        findings: list[LayerFinding] = []
        for rule in self.table.sex_restrictions:
            if not _match_entry(rule.name_includes, rule.code_prefix, entry):
                continue
            if context.sex_state == "failed":
                indeterminate.append("性别与诊断匹配（性别取材失败）")
                continue
            if context.sex_state != "ok" or not context.sex:
                indeterminate.append("性别与诊断匹配（性别取不到）")
                continue
            if context.sex == rule.required_sex:
                continue
            findings.append(
                LayerFinding(
                    layer=self.name,
                    code=entry.code,
                    kind="business_sex_mismatch",
                    message=(
                        f"诊断「{entry.name or entry.code}」按性别限定只出现在"
                        f"{rule.required_sex}性，当前患者性别为 {context.sex}，"
                        "与诊断不匹配，请核对诊断或性别取值"
                    ),
                    basis=rule.basis,
                    basis_kind=rule.basis_kind,
                    context={
                        "rule_id": rule.entry_id,
                        "required_sex": rule.required_sex,
                        "patient_sex": context.sex,
                        "note": rule.note,
                    },
                )
            )
        return findings

    # —— 年龄限定 ——

    def _age_findings(
        self,
        entry: CodeEntry,
        context: CaseContext,
        indeterminate: list[str],
    ) -> list[LayerFinding]:
        findings: list[LayerFinding] = []
        for rule in self.table.age_restrictions:
            if not _match_entry(rule.name_includes, rule.code_prefix, entry):
                continue
            if context.age_state == "failed":
                indeterminate.append("年龄限定（年龄取材失败）")
                continue
            if context.age_state != "ok" or not context.age.ok or context.age.days is None:
                indeterminate.append("年龄限定（年龄取不到）")
                continue
            days = context.age.days
            too_young = rule.min_age_days is not None and days < rule.min_age_days
            too_old = rule.max_age_days is not None and days > rule.max_age_days
            if not (too_young or too_old):
                continue
            bound = []
            if rule.min_age_days is not None:
                bound.append(f"不早于 {rule.min_age_days} 天")
            if rule.max_age_days is not None:
                bound.append(f"不大于 {rule.max_age_days} 天")
            findings.append(
                LayerFinding(
                    layer=self.name,
                    code=entry.code,
                    kind="business_age_limit",
                    message=(
                        f"诊断「{entry.name or entry.code}」的年龄限定为"
                        f"{' 且 '.join(bound)}，当前患者年龄折合 {days} 天，不符，"
                        "请核对诊断或年龄取值"
                    ),
                    basis=rule.basis,
                    basis_kind=rule.basis_kind,
                    context={
                        "rule_id": rule.entry_id,
                        "age_days": days,
                        "min_age_days": rule.min_age_days,
                        "max_age_days": rule.max_age_days,
                        "note": rule.note,
                    },
                )
            )
        return findings

    # —— 诊断与操作匹配 ——

    def _pair_findings(
        self,
        entry: CodeEntry,
        context: CaseContext,
        indeterminate: list[str],
    ) -> list[LayerFinding]:
        findings: list[LayerFinding] = []
        for rule in self.table.operation_pairs:
            if not _match_text(rule.diagnosis_name_includes, rule.diagnosis_code_prefix, context.main_diagnosis_name, context.main_diagnosis_code):
                continue
            name_ok = (
                True
                if not rule.operation_name_includes
                else _match_text(rule.operation_name_includes, "", entry.name, "")
            )
            code_ok = (
                True
                if not rule.operation_code_prefix
                else entry.code.startswith(rule.operation_code_prefix)
            )
            if name_ok and code_ok:
                continue
            if not entry.name and not entry.code:
                indeterminate.append("诊断与操作匹配（手术名称与编码都取不到）")
                continue
            findings.append(
                LayerFinding(
                    layer=self.name,
                    code=entry.code,
                    kind="business_operation_mismatch",
                    message=(
                        f"主要诊断「{context.main_diagnosis_name or context.main_diagnosis_code}」"
                        f"与主要手术「{entry.name or entry.code}」不匹配"
                        f"（要求术式含「{rule.operation_name_includes}」"
                        f"／编码前缀 {rule.operation_code_prefix}），请核对主诊断与主手术"
                    ),
                    basis=rule.basis,
                    basis_kind=rule.basis_kind,
                    context={
                        "rule_id": rule.entry_id,
                        "main_diagnosis": context.main_diagnosis_name,
                        "main_operation": entry.name,
                        "operation_code": entry.code,
                        "note": rule.note,
                    },
                )
            )
        return findings


def _match_text(
    name_includes: str,
    code_prefix: str,
    name: str,
    code: str,
) -> bool:
    """名称包含或编码前缀命中即算匹配。"""
    if code_prefix and code and code.upper().startswith(code_prefix.upper()):
        return True
    if name_includes and name and name_includes in name:
        return True
    return False


def _match_entry(name_includes: str, code_prefix: str, entry: CodeEntry) -> bool:
    return _match_text(name_includes, code_prefix, entry.name, entry.code)


# —— 编排：三层固定次序 ——


class IcdLayerChecker:
    """按 **结构 → 字典映射 → 业务** 的固定次序逐条校验编码。

    层序纪律：一条编码只有在本层**通过**（或本层未过但不阻断）时才进入
    下一层；本层**阻断**（结构不合格 / 字典表不可用）就停在本层，后层
    **不被调用**。因此 ``layer_calls`` 记的是各层**实际被调用**的次数，
    测试据此断言层序。
    """

    def __init__(
        self,
        dictionary: Optional[IcdDictionary] = None,
        business_rules: Optional[BusinessRuleTable] = None,
        basis: Optional[RuleBasis] = None,
    ) -> None:
        self.dictionary = dictionary
        self.business_rules = business_rules
        self.basis = basis

    def check(
        self,
        entries: Sequence[CodeEntry],
        context: CaseContext,
    ) -> LayerReport:
        report = LayerReport()
        if not entries:
            return report

        system = self.dictionary.code_system() if self.dictionary else "unknown"
        structure = StructureLayer(system, self.basis)
        mapping = MappingLayer(self.dictionary, self.basis)
        business = BusinessLayer(self.business_rules or BusinessRuleTable())

        for entry in entries:
            check = CodeCheck(entry=entry)
            report.checks.append(check)

            result = self._call(report, structure, entry)
            check.layers.append(result)
            self._collect(report, result, entry)
            if result.blocking:
                continue

            result = self._call(report, mapping, entry)
            check.layers.append(result)
            self._collect(report, result, entry)
            if result.blocking:
                continue

            result, findings = self._call_business(report, business, entry, context)
            check.layers.append(result)
            report.findings.extend(findings)

        return report

    @staticmethod
    def _collect(report: LayerReport, result: LayerResult, entry: CodeEntry) -> None:
        """把「未通过且有依据」的层结果转成一条发现（交给规则汇总）。"""
        if result.ok or result.basis is None:
            return
        if result.status not in {"violation", "not_covered"}:
            return
        report.findings.append(
            LayerFinding(
                layer=result.layer,
                code=entry.code,
                kind=result.kind,
                message=result.message,
                basis=result.basis,
                basis_kind="明文",
                context=dict(result.detail),
            )
        )

    @staticmethod
    def _call(report: LayerReport, layer: Any, entry: CodeEntry) -> LayerResult:
        report.layer_calls[layer.name] = report.layer_calls.get(layer.name, 0) + 1
        report.call_sequence.append([layer.name, entry.code])
        return layer.check(entry)

    @staticmethod
    def _call_business(
        report: LayerReport,
        layer: BusinessLayer,
        entry: CodeEntry,
        context: CaseContext,
    ) -> tuple[LayerResult, list[LayerFinding]]:
        report.layer_calls[layer.name] = report.layer_calls.get(layer.name, 0) + 1
        report.call_sequence.append([layer.name, entry.code])
        return layer.check(entry, context)


# —— 规则 R12 / R13 ——


class IcdLayerRule(BaseRule):
    """ICD 编码三层校验规则的公共实现（R12 诊断 / R13 手术）。"""

    code_type: str = ""
    rule_basis: RuleBasis = R12_BASIS
    rule_corroborating: tuple[RuleBasis, ...] = ()
    rule_operator: str = OPERATOR_R12

    def __init__(
        self,
        dictionary: Optional[IcdDictionary] = None,
        business_rules: Optional[BusinessRuleTable] = None,
    ) -> None:
        self._dictionary = dictionary
        self._business_rules = business_rules

    # —— 规则元信息（BaseRule 的类属性契约）——

    @property
    def basis(self) -> RuleBasis:  # type: ignore[override]
        return self.rule_basis

    @property
    def corroborating(self) -> tuple[RuleBasis, ...]:  # type: ignore[override]
        return self.rule_corroborating

    @property
    def operator(self) -> str:  # type: ignore[override]
        return self.rule_operator

    # —— 判定 ——

    def evaluate_with_advisories(
        self, snapshot: FieldSnapshot
    ) -> tuple[RuleOutcome, list[Violation]]:
        outcome, advisories = self._run(snapshot)
        return outcome, advisories

    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        return self._run(snapshot)[0]

    def _run(self, snapshot: FieldSnapshot) -> tuple[RuleOutcome, list[Violation]]:
        code_fields = DIAGNOSIS_CODE_FIELDS if self.code_type == "diagnosis" else OPERATION_CODE_FIELDS
        name_fields = DIAGNOSIS_NAME_FIELDS if self.code_type == "diagnosis" else OPERATION_NAME_FIELDS

        status = snapshot.status_of(*code_fields, *name_fields)
        if status is FieldStatus.FAILED:
            return (
                self._outcome(
                    RuleStatus.INDETERMINATE,
                    f"{self.title}：编码栏取材失败，三层校验判不了；失败不按空值处理，须先修取材。",
                    field_status=status.value,
                ),
                [],
            )

        entries = collect_code_entries(snapshot, self.code_type)
        if not entries:
            return (
                self._outcome(
                    RuleStatus.NOT_APPLICABLE,
                    f"{self.title}：来源中确无{self._code_title()}，规则不触发。",
                    codes=[],
                ),
                [],
            )

        dictionary = self._load_dictionary()
        rules = self._load_business_rules()
        if dictionary is None or rules is None:
            reason = (
                "院内 ICD 字典表不可用" if dictionary is None else "业务校验规则表不可用"
            )
            return (
                self._outcome(
                    RuleStatus.INDETERMINATE,
                    f"{self.title}：{reason}，三层校验判不了。",
                    codes=[item.code for item in entries],
                ),
                [],
            )

        context = build_case_context(snapshot)
        checker = IcdLayerChecker(
            dictionary=dictionary,
            business_rules=rules,
            basis=self.rule_basis,
        )
        report = checker.check(entries, context)

        hard = [item for item in report.findings if item.basis_kind == "明文"]
        soft = [item for item in report.findings if item.basis_kind != "明文"]

        common_context: dict[str, Any] = {
            "codes": [item.code for item in entries],
            "layer_calls": dict(report.layer_calls),
            "call_sequence": [list(item) for item in report.call_sequence],
            "findings": [item.to_dict() for item in report.findings],
        }

        if hard:
            outcome = self._outcome(
                RuleStatus.VIOLATION,
                "；".join(item.message for item in hard),
                **common_context,
            )
            # 逐条违规各自带自己的依据原文：结构层依据 §1/§2，业务层依据
            # 具体案例条目 —— 合成一条就把「哪条发现靠哪条依据」弄丢了。
            outcome = replace(
                outcome,
                violations=tuple(
                    Violation(
                        rule_id=self.rule_id,
                        title=self.title,
                        message=item.message,
                        basis=item.basis,
                        corroborating=self.rule_corroborating,
                        context=dict(item.context),
                    )
                    for item in hard
                ),
            )
        else:
            outcome = self._outcome(
                RuleStatus.PASS,
                f"{self.title}：{len(entries)} 条{self._code_title()}通过结构、字典映射与业务三层校验。",
                **common_context,
            )

        advisories = [
            Violation(
                rule_id=self.rule_id,
                title=f"{self.title}（经验推断 · 待确认清单）",
                message=item.message,
                basis=item.basis,
                corroborating=self.rule_corroborating,
                context=dict(item.context),
            )
            for item in soft
        ]
        return outcome, advisories

    # —— 内部 ——

    def _code_title(self) -> str:
        return "诊断编码" if self.code_type == "diagnosis" else "手术操作编码"

    def _load_dictionary(self) -> Optional[IcdDictionary]:
        if self._dictionary is not None:
            return self._dictionary
        try:
            return icd_dictionary_from_env()
        except ExtractionError:
            return None

    def _load_business_rules(self) -> Optional[BusinessRuleTable]:
        if self._business_rules is not None:
            return self._business_rules
        try:
            return business_rules_from_env()
        except ExtractionError:
            return None


class DiagnosisIcdLayerRule(IcdLayerRule):
    """R12：ICD-10 诊断编码三层校验（结构 → 字典映射 → 业务）。"""

    rule_id = "R12"
    title = "ICD-10 诊断编码三层校验"
    code_type = "diagnosis"
    rule_basis = R12_BASIS
    rule_corroborating = R12_CORROBORATING
    rule_operator = OPERATOR_R12


class OperationIcdLayerRule(IcdLayerRule):
    """R13：ICD-9-CM-3 手术操作编码三层校验（结构 → 字典映射 → 业务）。"""

    rule_id = "R13"
    title = "ICD-9-CM-3 手术操作编码三层校验"
    code_type = "operation"
    rule_basis = R13_BASIS
    rule_corroborating = R13_CORROBORATING
    rule_operator = OPERATOR_R13


def default_icd_layer_rules() -> list[BaseRule]:
    """本模块单独出两条规则时用（与 ``guard.rules.default_rules`` 同契约）。"""
    return [DiagnosisIcdLayerRule(), OperationIcdLayerRule()]
