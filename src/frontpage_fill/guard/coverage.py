"""守门 R5：必填栏覆盖 —— 必填栏集合取自外置院内首页模板表。

**为什么必填栏集合不写死在代码里**：病案首页的栏目与「哪几栏必填」各院不同，
有的院把「血型」「民族」列为必填，有的院不列；模板本身还是**版本化**的 ——
2024 版加了一栏，2026 版又删了一栏。把必填集合写进代码，等于每换一次模板就要
改代码发一次版，改错了还得回滚。正确做法是：**集合在表里，代码只读表**。

**表在哪**：默认用随包样例表 ``frontpage_template.default.csv``（与本模块同目录）；
院内换自己的表时用环境变量 ``CF_FRONTPAGE_TEMPLATE`` 指过去（CSV / JSON 都行）。
表头名可配置 —— 各院导出的表头叫法不一（``栏位名称`` / ``栏目`` / ``字段名``…），
认不出来时按候选表头名自动匹配，也可用 ``columns=`` 显式指定。

**表读不动怎么办 —— 显式报错，绝不静默放行**：模板表缺失、读不动、列名不认得，
一律抛 ``ExtractionError``（E2501 / E2502）。这是本条规则与其它守门规则最大的
不同：别的规则读不到字典时判「判不了」（indeterminate），而模板表读不到时
**连必填集合是什么都不知道** —— 此时给出的「通过」是假的。宁可让引擎起不来，
也不能让一份首页在「必填集合为空」的情况下被判成合规。

**结论落在哪**：本条按 ``spec.md`` 规则表标注为**经验推断**（国卫办医发〔2016〕24号
附件1 注未逐字核对），因此结论进**待确认清单**（advisories），只提示、不拦提交；
真正拦住提交的是字段确认闸门（未确认字段不进提交体，见 ``confirm.py``）。
提示的内容是**可执行的**：必填栏没内容 → 建议按 ``-`` 填并写明说明
（``-`` 是本产品留空的既定写法，见 ``confirm.BLANK_SUBMISSION_VALUE``）。

**三态纪律**：取材失败（``failed``）的必填栏判「判不了」，**不当空值** ——
把一次取材故障写成「这一栏本来就没有」，等于把故障从台账里抹掉；这种栏位
先重试取材，不给「填 -」的建议。非必填栏缺内容**不拦**，一条提示都不出。
"""

from __future__ import annotations

import csv
import io
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..confirm import BLANK_SUBMISSION_VALUE
from ..errors import ErrorCode, ExtractionError
from ..models import FieldStatus
from .rules import BaseRule, FieldSnapshot, RuleBasis, RuleOutcome, RuleStatus, Violation

# —— 配置面 ——

#: 院内首页模板表路径（不设则用随包默认表）。
ENV_FRONTPAGE_TEMPLATE = "CF_FRONTPAGE_TEMPLATE"

#: 随包默认模板表（样例口径，院内请换成自己的表）。
DEFAULT_TEMPLATE_PATH = Path(__file__).with_name("frontpage_template.default.csv")

# —— 依据（文件 + 文号 + 条款）——

#: 主依据：2016 规范附件 1 的注。语料未收录该规范原文，因此按要点转述，
#: ``quote_kind`` 标「要点转述」，不冒充原文摘录。
SOURCE_SPEC_2016 = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
DOC_NUMBER_2016 = "国卫办医发〔2016〕24号"
CLAUSE_2016_ANNEX_NOTE = "附件1 注"

R5_BASIS = RuleBasis(
    source_file=SOURCE_SPEC_2016,
    clause=CLAUSE_2016_ANNEX_NOTE,
    quote=(
        "（规范要点转述，非原文逐字摘录；语料未收录该规范原文，"
        "院内复核请以规范原文附件1 注为准）"
        "病案首页各栏目均须填写，不得留空；确无内容的栏目按「-」填报并写明说明。"
    ),
    doc_number=DOC_NUMBER_2016,
    quote_kind="要点转述",
)

#: 旁证（**原文可查**）：结算清单字段规范 §3 填报硬规则第 3 条 ——
#: 「有则必填，无则空项；所有项目均为必填数据指标。」
SOURCE_SETTLEMENT_FIELDS = "domain/dictionaries/医保结算清单字段规范.md"
DOC_NUMBER_SETTLEMENT = "无独立文号（国家医保局《医疗保障基金结算清单填写规范》字段摘录）"

R5_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_SETTLEMENT_FIELDS,
        clause="§3 填报硬规则第 3 条",
        quote="有则必填，无则空项；所有项目均为必填数据指标。",
        doc_number=DOC_NUMBER_SETTLEMENT,
    ),
)

# —— 判定算子（与 spec.md 规则表逐字一致）——

OPERATOR = (
    "必填栏集合取自院内首页模板表（外置可更新） → 必填栏无内容时按 `-` 填并留说明；"
    "非必填栏缺内容不拦"
)

# —— 表头列名（可配置）——

#: 角色 → 候选表头名。认不出「栏位名称」与「是否必填」两列时显式报错（E2502）。
DEFAULT_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "name": ("栏位名称", "栏目名称", "字段名称", "栏目", "字段名", "栏目名", "name"),
    "required": ("是否必填", "必填", "必填性", "是否必填项", "required"),
    "note": ("备注", "说明", "填写说明", "note"),
    "aliases": ("别名", "同义栏位", "aliases"),
}

#: 必须认出的两列（其余列可缺省）。
REQUIRED_ROLES = ("name", "required")

#: 「是否必填」列的取值口径。
REQUIRED_TRUE = {"是", "必填", "必填项", "true", "yes", "y", "1"}
REQUIRED_FALSE = {"否", "选填", "非必填", "false", "no", "n", "0"}

#: 已被占位符占住的取值 —— 视为「这一栏已经处理过」，不再提示补 ``-``。
PLACEHOLDER_VALUES = frozenset({"-", "－", "—"})


# —— 模板表模型 ——


@dataclass(frozen=True)
class TemplateField:
    """模板表里的一栏。

    ``aliases`` 是这一栏在**产品侧**的其它名字：院内模板写「主要手术」，
    而院内导出表 / 结算清单写「主要手术操作」，两套叫法指的是同一栏 ——
    登记成别名，取值时按并集认，不必为每家医院改代码。
    """

    name: str
    required: bool
    note: str = ""
    aliases: tuple[str, ...] = ()
    order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "required": self.required,
            "note": self.note,
            "aliases": list(self.aliases),
            "order": self.order,
        }


@dataclass
class FrontpageTemplate:
    """院内首页模板表：栏位集合 + 必填标记 + 表的出处与版本。"""

    fields: list[TemplateField] = field(default_factory=list)
    source: str = ""
    version: str = ""

    def required_fields(self) -> list[TemplateField]:
        return [item for item in self.fields if item.required]

    def optional_fields(self) -> list[TemplateField]:
        return [item for item in self.fields if not item.required]

    def field(self, name: str) -> Optional[TemplateField]:
        for item in self.fields:
            if item.name == name:
                return item
        return None

    @property
    def required_names(self) -> list[str]:
        return [item.name for item in self.fields if item.required]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "version": self.version,
            "field_count": len(self.fields),
            "required_count": len(self.required_fields()),
            "fields": [item.to_dict() for item in self.fields],
        }


# —— 结论模型 ——


@dataclass(frozen=True)
class CoverageFinding:
    """一栏的必填覆盖结论。

    ``kind`` 四值：

    - ``filled`` —— 有实质内容；
    - ``placeholder`` —— 已经按 ``-`` 填过了（这一栏已处理，不再提示）；
    - ``empty`` —— 必填但没有内容 → 建议按 ``-`` 填并写明说明；
    - ``failed`` —— 取材失败，**判不了**（不当空值，不给填 ``-`` 的建议）。
    """

    field_name: str
    required: bool
    kind: str
    field_status: str
    recommended_value: str = ""
    reason: str = ""
    template_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "required": self.required,
            "kind": self.kind,
            "field_status": self.field_status,
            "recommended_value": self.recommended_value,
            "reason": self.reason,
            "template_note": self.template_note,
        }


@dataclass(frozen=True)
class CoverageFill:
    """一个「按 ``-`` 填并留说明」的补齐建议。"""

    field_name: str
    value: str
    reason: str
    template_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "value": self.value,
            "reason": self.reason,
            "template_note": self.template_note,
        }


# —— 模板表读取 ——


def _read_template_text(target: Path) -> str:
    """读模板表文本。UTF-8（含 BOM）优先，其次 GB18030；都读不动就显式报错。"""
    try:
        return target.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        pass
    except OSError as err:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表读不动",
            path=str(target),
            detail=str(err),
        ) from None
    try:
        return target.read_text(encoding="gb18030")
    except (OSError, UnicodeDecodeError) as err:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表读不动（须为 UTF-8 或 GB18030 编码）",
            path=str(target),
            detail=str(err),
        ) from None


def load_template(
    path: Path | str,
    *,
    columns: Optional[Mapping[str, str]] = None,
) -> FrontpageTemplate:
    """读一份院内首页模板表。读不动或结构不认一律显式报错（E2501 / E2502）。"""
    target = Path(path)
    if not target.exists():
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表不存在",
            path=str(target),
            variable=ENV_FRONTPAGE_TEMPLATE,
        )
    raw = _read_template_text(target)
    if target.suffix.lower() == ".json" or raw.lstrip()[:1] in ("{", "["):
        return _load_json_template(target, raw)
    return _load_csv_template(target, raw, columns=columns)


def _detect_columns(
    header: Sequence[str],
    columns: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """把表头映射到角色。认不出必需列时显式报错，不静默放行。"""
    names = [str(item).strip() for item in header]
    explicit = {str(key).strip(): str(value).strip() for key, value in (columns or {}).items()}
    mapping: dict[str, str] = {}
    for role, candidates in DEFAULT_COLUMN_CANDIDATES.items():
        wanted = explicit.get(role, "")
        if wanted:
            if wanted not in names:
                raise ExtractionError(
                    ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN,
                    f"模板表里没有指定的「{role}」列「{wanted}」",
                    header=names,
                    role=role,
                    wanted=wanted,
                )
            mapping[role] = wanted
            continue
        for candidate in candidates:
            if candidate in names:
                mapping[role] = candidate
                break
    missing = [role for role in REQUIRED_ROLES if role not in mapping]
    if missing:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN,
            "模板表表头不认得：找不到「栏位名称」与「是否必填」两列",
            header=names,
            missing_roles=missing,
            expected={role: list(DEFAULT_COLUMN_CANDIDATES[role]) for role in REQUIRED_ROLES},
        )
    return mapping


def _parse_required(raw: str, *, where: str) -> bool:
    """解析「是否必填」列的取值。认不出就报错，不猜。"""
    text = str(raw or "").strip()
    if not text:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN,
            f"模板表 {where} 的「是否必填」为空（须写「是」或「否」）",
            where=where,
        )
    lowered = text.lower()
    if text in REQUIRED_TRUE or lowered in REQUIRED_TRUE:
        return True
    if text in REQUIRED_FALSE or lowered in REQUIRED_FALSE:
        return False
    raise ExtractionError(
        ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN,
        f"模板表 {where} 的「是否必填」取值「{text}」不认得（只接受 是 / 否）",
        where=where,
        value=text,
    )


def _split_aliases(raw: str) -> tuple[str, ...]:
    text = str(raw or "")
    for separator in (";", "；", "|", "、"):
        text = text.replace(separator, ",")
    parts = [item.strip() for item in text.split(",")]
    return tuple(item for item in parts if item)


def _load_csv_template(
    target: Path,
    raw: str,
    *,
    columns: Optional[Mapping[str, str]] = None,
) -> FrontpageTemplate:
    """读 CSV 模板表：首行表头 + 每行一栏。"""
    reader = csv.reader(io.StringIO(raw))
    rows = [row for row in reader]
    header_index = next(
        (index for index, row in enumerate(rows) if any(cell.strip() for cell in row)),
        None,
    )
    if header_index is None:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表是空的",
            path=str(target),
        )
    mapping = _detect_columns(rows[header_index], columns=columns)
    # 列位置按表头下标取（表头里的名字可能重复，按第一次出现为准）。
    header_names = [str(item).strip() for item in rows[header_index]]
    index_of = {
        role: header_names.index(header_name)
        for role, header_name in mapping.items()
        if header_name in header_names
    }

    fields: list[TemplateField] = []
    for offset, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        if not any(cell.strip() for cell in row):
            continue
        name = _cell(row, index_of, "name")
        if not name:
            raise ExtractionError(
                ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN,
                f"模板表第 {offset} 行没有栏位名称",
                path=str(target),
                row_no=offset,
            )
        required = _parse_required(
            _cell(row, index_of, "required"),
            where=f"第 {offset} 行",
        )
        fields.append(
            TemplateField(
                name=name,
                required=required,
                note=_cell(row, index_of, "note"),
                aliases=_split_aliases(_cell(row, index_of, "aliases")),
                order=len(fields),
            )
        )
    if not fields:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表里没有任何栏目行",
            path=str(target),
        )
    return FrontpageTemplate(fields=fields, source=str(target))


def _cell(row: Sequence[str], indexes: Mapping[str, int], role: str) -> str:
    index = indexes.get(role)
    if index is None or index >= len(row):
        return ""
    return str(row[index]).strip()


def _load_json_template(target: Path, raw: str) -> FrontpageTemplate:
    """读 JSON 模板表：``{"meta": {...}, "fields": [{"name", "required", ...}]}``。"""
    try:
        data = json.loads(raw)
    except ValueError as err:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表不是合法 JSON",
            path=str(target),
            detail=str(err),
        ) from None

    meta: Mapping[str, Any] = {}
    if isinstance(data, Mapping):
        raw_meta = data.get("meta")
        if isinstance(raw_meta, Mapping):
            meta = raw_meta
        items = data.get("fields")
        if items is None:
            items = data.get("栏位")
    elif isinstance(data, list):
        items = data
    else:
        items = None
    if items is None or not isinstance(items, list):
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表顶层须是对象（含 fields 数组）或数组",
            path=str(target),
            got=type(data).__name__,
        )

    fields: list[TemplateField] = []
    for index, item in enumerate(items):
        where = f"fields[{index}]"
        if not isinstance(item, Mapping):
            raise ExtractionError(
                ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
                f"模板表 {where} 必须是对象",
                path=str(target),
                where=where,
                got=type(item).__name__,
            )
        name = str(item.get("name") or item.get("栏位名称") or "").strip()
        if not name:
            raise ExtractionError(
                ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
                f"模板表 {where} 缺栏位名称（name）",
                path=str(target),
                where=where,
            )
        if "required" not in item:
            raise ExtractionError(
                ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
                f"模板表 {where} 缺「是否必填」标记（required）",
                path=str(target),
                where=where,
            )
        raw_required = item.get("required")
        if isinstance(raw_required, bool):
            required = raw_required
        else:
            required = _parse_required(str(raw_required), where=where)
        aliases_raw = item.get("aliases") or ()
        if isinstance(aliases_raw, str):
            aliases = _split_aliases(aliases_raw)
        elif isinstance(aliases_raw, Sequence):
            aliases = tuple(str(value).strip() for value in aliases_raw if str(value).strip())
        else:
            raise ExtractionError(
                ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
                f"模板表 {where} 的 aliases 必须是数组或字符串",
                path=str(target),
                where=where,
            )
        fields.append(
            TemplateField(
                name=name,
                required=required,
                note=str(item.get("note") or ""),
                aliases=aliases,
                order=len(fields),
            )
        )
    if not fields:
        raise ExtractionError(
            ErrorCode.FRONTPAGE_TEMPLATE_INVALID,
            "院内首页模板表里没有任何栏目",
            path=str(target),
        )
    return FrontpageTemplate(
        fields=fields,
        source=str(target),
        version=str(meta.get("table_version") or meta.get("version") or ""),
    )


def template_from_env(env: Optional[Mapping[str, str]] = None) -> FrontpageTemplate:
    """按环境变量取院内首页模板表；没设就用随包默认表。"""
    source = os.environ if env is None else env
    path = str(source.get(ENV_FRONTPAGE_TEMPLATE, "") or "").strip()
    if not path:
        return load_template(DEFAULT_TEMPLATE_PATH)
    return load_template(path)


# —— 覆盖判定 ——


def coverage_findings(
    snapshot: FieldSnapshot,
    template: FrontpageTemplate,
) -> list[CoverageFinding]:
    """逐栏判定必填覆盖情况。"""
    findings: list[CoverageFinding] = []
    for spec in template.fields:
        names = (spec.name, *spec.aliases)
        status = snapshot.status_of(*names)
        values = snapshot.values_of(*names)
        real_values = [value for value in values if value.strip() not in PLACEHOLDER_VALUES]

        if status is FieldStatus.FAILED:
            findings.append(
                CoverageFinding(
                    field_name=spec.name,
                    required=spec.required,
                    kind="failed",
                    field_status=status.value,
                    reason=(
                        "取材失败，判不了：不是「这一栏本来就没有」。"
                        "先重试取材，不要按 `-` 填把故障抹掉。"
                    ),
                    template_note=spec.note,
                )
            )
            continue

        if real_values:
            findings.append(
                CoverageFinding(
                    field_name=spec.name,
                    required=spec.required,
                    kind="filled",
                    field_status=(status.value if status else "missing"),
                    reason="已有内容。",
                    template_note=spec.note,
                )
            )
            continue

        if values:
            # 只剩占位值：这一栏已经按 `-` 填过了，不再提示。
            findings.append(
                CoverageFinding(
                    field_name=spec.name,
                    required=spec.required,
                    kind="placeholder",
                    field_status=(status.value if status else "missing"),
                    reason="已按占位值处理。",
                    template_note=spec.note,
                )
            )
            continue

        findings.append(
            CoverageFinding(
                field_name=spec.name,
                required=spec.required,
                kind="empty",
                field_status=(status.value if status else "missing"),
                recommended_value=BLANK_SUBMISSION_VALUE,
                reason=(
                    "无内容：按 `-` 填并写明说明"
                    + ("（本院模板列为必填）" if spec.required else "")
                ),
                template_note=spec.note,
            )
        )
    return findings


def coverage_fill_plan(
    snapshot: FieldSnapshot,
    template: FrontpageTemplate,
) -> list[CoverageFill]:
    """必填且无内容的栏位 → 「按 `-` 填并留说明」的补齐清单。

    取材失败的栏位**不在清单里**：填 ``-`` 等于把一次取材故障写成「本来就没有」。
    """
    fills: list[CoverageFill] = []
    for finding in coverage_findings(snapshot, template):
        if finding.kind != "empty" or not finding.required:
            continue
        fills.append(
            CoverageFill(
                field_name=finding.field_name,
                value=BLANK_SUBMISSION_VALUE,
                reason=finding.reason,
                template_note=finding.template_note,
            )
        )
    return fills


# —— 规则 ——


class RequiredCoverageRule(BaseRule):
    """R5：必填栏覆盖（按院内首页模板表）。

    判定算子（与 ``spec.md`` 规则表「必填栏不得为空」一行逐字一致）::

        必填栏集合取自院内首页模板表（外置可更新） → 必填栏无内容时按 `-` 填并留说明；
        非必填栏缺内容不拦

    本条按 ``spec.md`` 标注为**经验推断**，因此结论进待确认清单（advisories），
    只提示、不拦提交 —— 拦住提交的是字段确认闸门（未确认字段不进提交体）。
    """

    rule_id = "R5"
    title = "必填栏覆盖（按院内首页模板表）"
    operator = OPERATOR
    basis = R5_BASIS
    corroborating = R5_CORROBORATING
    basis_kind = "经验推断"

    def __init__(self, template: Optional[FrontpageTemplate] = None) -> None:
        #: 模板表读不动时**显式报错**（E2501 / E2502），不在这里兜一个空集合。
        self.template = template if template is not None else template_from_env()

    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        findings = coverage_findings(snapshot, self.template)
        empty = [item for item in findings if item.required and item.kind == "empty"]
        failed = [item for item in findings if item.required and item.kind == "failed"]

        if empty:
            violations = tuple(self._violation_for(item) for item in empty)
            return RuleOutcome(
                rule_id=self.rule_id,
                status=RuleStatus.VIOLATION,
                message=(
                    f"{len(empty)} 个必填栏没有内容："
                    + "、".join(item.field_name for item in empty)
                    + f"；按 `{BLANK_SUBMISSION_VALUE}` 填并写明说明。"
                ),
                context={
                    "empty_fields": [item.field_name for item in empty],
                    "recommended_value": BLANK_SUBMISSION_VALUE,
                    "template_source": self.template.source,
                    "template_version": self.template.version,
                    "required_count": len(self.template.required_fields()),
                },
                violations=violations,
            )

        if failed:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "必填栏取材失败，判不了："
                + "、".join(item.field_name for item in failed)
                + "；失败不按空值处理，先重试取材。",
                failed_fields=[item.field_name for item in failed],
                template_source=self.template.source,
            )

        return self._outcome(
            RuleStatus.PASS,
            f"必填栏全部有内容（{len(self.template.required_fields())} 栏）。",
            required_count=len(self.template.required_fields()),
            template_source=self.template.source,
            template_version=self.template.version,
        )

    def _violation_for(self, finding: CoverageFinding) -> Violation:
        note = f"（模板备注：{finding.template_note}）" if finding.template_note else ""
        return Violation(
            rule_id=self.rule_id,
            title=self.title,
            message=(
                f"必填栏「{finding.field_name}」没有内容："
                f"按 `{finding.recommended_value}` 填并写明说明{note}。"
            ),
            basis=self.basis,
            corroborating=self.corroborating,
            context={
                "field": finding.field_name,
                "recommended_value": finding.recommended_value,
                "reason": finding.reason,
                "template_note": finding.template_note,
                "field_status": finding.field_status,
            },
        )


__all__ = [
    "DEFAULT_COLUMN_CANDIDATES",
    "DEFAULT_TEMPLATE_PATH",
    "ENV_FRONTPAGE_TEMPLATE",
    "OPERATOR",
    "CoverageFill",
    "CoverageFinding",
    "FrontpageTemplate",
    "RequiredCoverageRule",
    "TemplateField",
    "coverage_fill_plan",
    "coverage_findings",
    "load_template",
    "template_from_env",
]
