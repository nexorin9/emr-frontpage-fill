"""取材工具③：院内 ICD 字典映射 + 「字典未覆盖」显式标记。

这个工具解决的是编码员每天都会撞上的一件事：**病历里写着的诊断，手上这份字典
查不到码**。

院内用的 ICD 字典表是**外置**的（``CF_ICD_DICTIONARY`` 指向本院那张表），版本由
表自己声明（临床版 / 医保版 + 有效期）。因此本工具只做两件事：

1. **查表**：给定编码，查本院字典表；命中即给出字典名称与出处锚点（指到字典
   文件的那一行，可回放）。
2. **不命中就明说**：查不到绝不静默放行 —— 显式标「字典未覆盖」，并尽量给出
   最接近候选（编码前缀相近 / 名称相近），但**不替人取值**。

**为什么「字典未覆盖」不等于「编码错误」**：全量编码库在 code.nhsa.gov.cn 动态
维护、无静态全量下载（``domain/dictionaries/医保编码规则_ICD与药品.md`` §5），
所以「本院这张表里没有」只说明**这张表没覆盖**，推不出编码本身是错的。把两种
情况混为一谈，要么让编码员白查半天，要么让质控岗误判病案。

**为什么结构不合格要单独说**：编码校验分三层（结构 → 字典映射 → 业务，§5），
前层不过不进入后层。一个位数写错的码（该 6 位写成 5 位）就算碰巧能在表里找到，
也不该算「校验通过」—— 所以查表之前先做结构预检，把「结构不合格」与「字典未
覆盖」分成两回事：前者落 failed，后者落 absent 且显式标记、绝不进已映射结果。

**版本不合规给提示码，不静默放行**：依据 国卫办医发〔2016〕24号 第六条，院内
字典表 ``icd_version`` 须为临床版且在有效期内。版本不是临床版、已过期、或表里
压根没写版本与有效期时，本工具给出版本提示码，并把命中结果的置信降下来、备注
写明「待人工确认」—— 提示码是提示不是拦截：字典表本身没坏，拦下来整单也走不动。

三态口径（与全产品一致）：

============  ==================================================  ==========
情况          落法                                                出参
============  ==================================================  ==========
命中          产出候选（值 + 字典名称 + 出处锚点）                  filled
字典未覆盖    **不产出候选**，进 ``uncovered`` 清单（显式标记）        absent
结构不合格    不产出候选，进 ``invalid`` 清单；本类全不通过时 failed
字典表读不动  抛 ``E2101``（整单级）                               failed
============  ==================================================  ==========
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Mapping, Optional, Sequence

from pydantic import Field

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Evidence, FieldStatus, cell_text
from .base import BaseTool, ToolArgs, ToolResult

# —— 依据（文件 + 文号 + 条款）——

SOURCE_ICD_RULES = "domain/dictionaries/医保编码规则_ICD与药品.md"
DOC_NUMBER_ICD_RULES = "医保发〔2019〕55号附件"
SOURCE_FRONT_PAGE_SPEC = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"

#: §1 疾病诊断编码（ICD-10 医保版）6 位结构：1 位大写字母 + 2 位类目 + 1 位亚目 + 2 位条目。
BASIS_DIAGNOSIS_STRUCTURE = (
    f"{SOURCE_ICD_RULES} §1（ICD-10 医保版 6 位结构），{DOC_NUMBER_ICD_RULES}"
)
#: §2 手术操作编码（ICD-9-CM-3 医保版）6 位纯数字：2 位类目 + 1 位亚目 + 1 位细目 + 2 位条目。
BASIS_OPERATION_STRUCTURE = (
    f"{SOURCE_ICD_RULES} §2（ICD-9-CM-3 医保版 6 位纯数字结构），{DOC_NUMBER_ICD_RULES}"
)
#: §5 应用要点：第二层字典映射校验 —— 编码须存在于官方字典库；全量字典动态维护，落地须外置可更新。
BASIS_MAPPING = (
    f"{SOURCE_ICD_RULES} §5 应用要点（编码校验第二层：字典映射校验 —— 编码须存在于官方字典库；"
    f"全量字典在 code.nhsa.gov.cn 动态维护，落地产品须把字典表外置可更新），{DOC_NUMBER_ICD_RULES}"
)
#: 院内字典表的版本要求（临床版 + 有效期内）。
BASIS_VERSION = f"{SOURCE_FRONT_PAGE_SPEC} 第六条（院内字典表 icd_version 须为临床版且在有效期内）"

#: 「字典未覆盖」的显式标记。界面、审计行与待确认清单都按这个字串认。
MARKER_NOT_COVERED = "字典未覆盖"
#: 「结构不合格」的显式标记（与「字典未覆盖」严格分开）。
MARKER_STRUCTURE_INVALID = "结构不合格"

#: 院内字典表的环境变量位（指向本院自己的 ICD 字典表）。
ENV_ICD_DICTIONARY = "CF_ICD_DICTIONARY"

#: 随包发布的样例字典表（默认院区用；正式使用须用 CF_ICD_DICTIONARY 换成院内表）。
DEFAULT_ICD_DICTIONARY_PATH = Path(__file__).with_name("icd_dictionary.default.json")

#: 最接近候选：编码前缀至少同前 3 位（ICD-10 的类目「K35」/ 手术的「47.」「470」）才算同类。
MIN_PREFIX_LEN = 3
#: 最接近候选：名称相似度下限（最长公共子串比例）。
MIN_NAME_SIMILARITY = 0.5
#: 最多给几个最接近候选。
MAX_NEAREST = 3

#: 单元格里的占位值不是编码，跳过（并留痕，不静默）。
PLACEHOLDER_VALUES = {"NULL", "null", "None", "NONE", "N/A", "NA", "-", "无"}


class CodeType(str, Enum):
    """编码类别。"""

    DIAGNOSIS = "diagnosis"  # ICD-10 疾病诊断编码
    OPERATION = "operation"  # ICD-9-CM-3 手术操作编码

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


@dataclass(frozen=True)
class CodeTypeSpec:
    """一类编码的字典表口径。

    ``clinical_pattern`` / ``insurance_pattern`` 是**结构校验**用的两套正则：
    病案首页用《疾病分类与代码》**临床版**（带小数点，如 ``K35.9`` / ``47.07``），
    医保结算用医保版（6 位无点，如 ``K35900`` / ``470700``）。字典表自己声明是哪
    一版，结构校验就按哪一版走 —— 两套混用会把合法码判成不合格。

    ``identity_columns`` 是**承载本类数据的识别列**：一张表有识别列却没有编码列，
    说明这张表该有编码却没有（导出格式变了），按缺列处理（E1003），不许退化成
    「来源中确无」—— 否则就等于默许「按病名自行推码」。
    """

    code_type: CodeType
    title: str
    table_key: str
    field_name: str
    code_columns: tuple[str, ...]
    name_columns: tuple[str, ...]
    role_columns: tuple[str, ...]
    identity_columns: tuple[str, ...]
    clinical_pattern: str
    insurance_pattern: str
    structure_basis: str


CODE_TYPE_SPECS: dict[str, CodeTypeSpec] = {
    CodeType.DIAGNOSIS.value: CodeTypeSpec(
        code_type=CodeType.DIAGNOSIS,
        title="疾病诊断编码",
        table_key="icd10",
        field_name="诊断代码",
        code_columns=("诊断代码", "诊断编码"),
        name_columns=("诊断名称", "诊断"),
        role_columns=("诊断类型",),
        identity_columns=("诊断名称", "诊断类型"),
        clinical_pattern=r"^[A-Z]\d{2}\.\d{1,3}$",
        insurance_pattern=r"^[A-Z]\d{5}$",
        structure_basis=BASIS_DIAGNOSIS_STRUCTURE,
    ),
    CodeType.OPERATION.value: CodeTypeSpec(
        code_type=CodeType.OPERATION,
        title="手术操作编码",
        table_key="icd9cm3",
        field_name="手术代码",
        code_columns=("手术代码", "手术编码"),
        name_columns=("手术名称", "手术"),
        role_columns=("主要标识",),
        identity_columns=("手术名称",),
        clinical_pattern=r"^\d{2}\.\d{1,2}$",
        insurance_pattern=r"^\d{6}$",
        structure_basis=BASIS_OPERATION_STRUCTURE,
    ),
}


class VersionHint(str, Enum):
    """字典表版本的提示码。

    提示码不是错误码：字典表本身读得动，只是版本不合规或没法证明合规。
    它跟着候选一起走，让编码员看得见「这一条命中的是一张版本存疑的表」。
    """

    OK = "ICD_VERSION_OK"
    EDITION_NOT_CLINICAL = "ICD_VERSION_EDITION_NOT_CLINICAL"
    EXPIRED = "ICD_VERSION_EXPIRED"
    NOT_YET_VALID = "ICD_VERSION_NOT_YET_VALID"
    METADATA_MISSING = "ICD_VERSION_METADATA_MISSING"

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


@dataclass(frozen=True)
class VersionCheck:
    """字典表版本的判定结果。"""

    hint: VersionHint
    message: str
    icd_version: str = ""
    edition: str = ""
    valid_from: Optional[date] = None
    valid_until: Optional[date] = None
    basis: str = BASIS_VERSION

    @property
    def ok(self) -> bool:
        return self.hint is VersionHint.OK

    @property
    def code(self) -> str:
        return self.hint.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "ok": self.ok,
            "message": self.message,
            "icd_version": self.icd_version,
            "edition": self.edition,
            "valid_from": self.valid_from.isoformat() if self.valid_from else "",
            "valid_until": self.valid_until.isoformat() if self.valid_until else "",
            "basis": self.basis,
        }


@dataclass(frozen=True)
class IcdDictionary:
    """一份院内 ICD 字典表。

    ``entries`` 是 ``表段 → {编码: 名称}``（表段：``icd10`` / ``icd9cm3``）；
    ``anchors`` 记每个编码在原始文件里的行号与字符区间 —— 命中的候选因此能把
    出处指到**字典文件的那一行**，编码员点开就能核对。
    """

    path: str
    icd_version: str = ""
    edition: str = ""
    valid_from: Optional[date] = None
    valid_until: Optional[date] = None
    entries: dict[str, dict[str, str]] = field(default_factory=dict)
    raw_text: str = ""
    anchors: dict[str, dict[str, tuple[int, int, int]]] = field(default_factory=dict)

    def entries_for(self, code_type: str) -> dict[str, str]:
        spec = CODE_TYPE_SPECS[code_type]
        return self.entries.get(spec.table_key, {})

    def anchor_for(self, code_type: str, code: str) -> Optional[tuple[int, int, int]]:
        spec = CODE_TYPE_SPECS[code_type]
        return self.anchors.get(spec.table_key, {}).get(code)

    def code_system(self) -> str:
        """字典表用的是哪一套编码体系：``clinical`` / ``insurance`` / ``unknown``。"""
        if "临床版" in self.edition or "临床版" in self.icd_version:
            return "clinical"
        if "医保版" in self.edition or "医保版" in self.icd_version:
            return "insurance"
        return "unknown"

    def describe(self) -> str:
        version = self.icd_version or "未标版本"
        if self.valid_until:
            return f"{version}（{self.edition or '未标版本类型'}，有效期至 {self.valid_until.isoformat()}）"
        return version


@dataclass
class _Request:
    """一个待查表的编码。"""

    code: str
    name_hint: str = ""
    role: str = ""
    source: str = ""


class IcdMappingQuery(ToolArgs):
    """字典映射入参契约。"""

    code_type: Literal["diagnosis", "operation"] = Field(
        ...,
        description="查哪一类编码：diagnosis 疾病诊断（ICD-10）/ operation 手术操作（ICD-9-CM-3）",
    )
    codes: list[str] = Field(
        default_factory=list,
        description=(
            "待查表的编码列表；留空则从病历包的结构化来源取该类编码列"
            "（诊断代码 / 手术代码），并把同行的诊断名称、手术名称作为名称提示"
        ),
    )
    name_hints: dict[str, str] = Field(
        default_factory=dict,
        description="编码 → 名称提示，用于给「字典未覆盖」的编码找最接近候选",
    )


class IcdMappingTool(BaseTool):
    """查院内 ICD 字典表，产出带字典出处的编码候选。"""

    name = "icd_mapping"
    description = (
        "查院内 ICD 字典表（诊断 ICD-10 / 手术 ICD-9-CM-3，字典版本可换）："
        "命中即产出带字典名称与出处的编码候选；字典未收录的编码显式标「字典未覆盖」"
        "并给最接近候选，不静默通过；编码结构不合格与字典未覆盖分开报。"
    )
    args_schema = IcdMappingQuery

    # —— 字典表 ——

    def load_dictionary(self) -> IcdDictionary:
        """按环境变量取字典表；不设则用随包样例表。

        读不动就报错（``E2101``），**不静默退回样例表** —— 退回样例表等于让
        编码员拿着一张覆盖 3 个编码的表当全量库用，查不出来的编码会被统统标成
        「字典未覆盖」，把真问题淹掉。
        """
        path = str(os.environ.get(ENV_ICD_DICTIONARY, "") or "").strip()
        if not path:
            return default_icd_dictionary()
        return load_icd_dictionary(path)

    # —— 执行 ——

    def run(self, args: Any, case: CasePackage) -> ToolResult:
        query = IcdMappingQuery.model_validate(
            args.model_dump() if hasattr(args, "model_dump") else args
        )
        spec = CODE_TYPE_SPECS[query.code_type]
        dictionary = self.load_dictionary()
        version = check_dictionary_version(dictionary)

        requests, skipped = self._collect(query, spec, case)
        if not requests:
            return ToolResult.absent(
                reason=f"病历包与入参里都没有{spec.title}（来源中确无）",
                code_type=query.code_type,
                dictionary_version=dictionary.describe(),
                version_hint=version.to_dict(),
                skipped_placeholders=skipped,
            )

        entries = dictionary.entries_for(query.code_type)
        patterns = self._structure_patterns(dictionary, spec)

        # 第一层：结构预检。结构不过不进入字典层（§5 的层序）。
        invalid: list[dict[str, Any]] = []
        valid: list[_Request] = []
        for request in requests:
            if any(pattern.match(request.code) for pattern in patterns):
                valid.append(request)
            else:
                invalid.append(
                    {
                        "code": request.code,
                        "marker": MARKER_STRUCTURE_INVALID,
                        "reason": (
                            f"{request.code} 不符合{'/'.join(pattern.pattern for pattern in patterns)} 的编码结构"
                            f"（{spec.structure_basis}）"
                        ),
                        "basis": spec.structure_basis,
                        "source": request.source,
                    }
                )

        mapped: list[dict[str, Any]] = []
        uncovered: list[dict[str, Any]] = []
        candidates = []
        for request in valid:
            name = entries.get(request.code)
            if name is None:
                uncovered.append(
                    {
                        "code": request.code,
                        "marker": MARKER_NOT_COVERED,
                        "reason": (
                            f"院内 ICD 字典表（{dictionary.describe()}）未收录该编码"
                            f"（{MARKER_NOT_COVERED}，不等于编码错误）"
                        ),
                        "basis": BASIS_MAPPING,
                        "name_hint": request.name_hint,
                        "source": request.source,
                        "nearest_candidates": self._nearest(request, spec, entries),
                    }
                )
                continue
            candidates.append(self._candidate(request, spec, dictionary, name, version))
            mapped.append(
                {
                    "code": request.code,
                    "name": name,
                    "role": request.role,
                    "source": request.source,
                }
            )

        metadata: dict[str, Any] = {
            "code_type": query.code_type,
            "dictionary_path": dictionary.path,
            "dictionary_version": dictionary.describe(),
            "version_hint": version.to_dict(),
            "mapped": mapped,
            "uncovered": uncovered,
            "invalid": invalid,
        }
        if skipped:
            metadata["skipped_placeholders"] = skipped

        if candidates:
            # 命中的同时，未覆盖与结构不合格的编码照样留在清单里 —— 不因为
            # 「别的码查到了」就把这一条悄悄放过。
            return ToolResult(candidates, {**metadata, "analysis_status": FieldStatus.FILLED.value})

        if invalid:
            # 一个都没查到，且存在结构不合格的编码：这是失败，不是「来源中确无」。
            reason = (
                f"{len(invalid)} 个{spec.title}结构不合格，未进入字典映射层"
                f"（{spec.structure_basis}）"
            )
            return ToolResult.failed(ErrorCode.ICD_CODE_STRUCTURE_INVALID.value, reason, **metadata)

        reason = (
            f"{len(uncovered)} 个{spec.title}在院内 ICD 字典表（{dictionary.describe()}）中"
            f"{MARKER_NOT_COVERED}，未产出候选，交人工处理"
        )
        return ToolResult.absent(reason, **metadata)

    # —— 内部 ——

    def _structure_patterns(self, dictionary: IcdDictionary, spec: CodeTypeSpec) -> tuple[re.Pattern, ...]:
        """按字典表声明的编码体系取结构校验正则。

        表里没声明版本时，两套都认 —— 这时结构校验只能拦明显不成形的值
        （位数不对、字符集不对），版本提示码同时会把「表没声明版本」摆到台面上。
        """
        system = dictionary.code_system()
        if system == "clinical":
            patterns = (spec.clinical_pattern,)
        elif system == "insurance":
            patterns = (spec.insurance_pattern,)
        else:
            patterns = (spec.clinical_pattern, spec.insurance_pattern)
        return tuple(re.compile(pattern) for pattern in patterns)

    def _collect(
        self,
        query: IcdMappingQuery,
        spec: CodeTypeSpec,
        case: CasePackage,
    ) -> tuple[list[_Request], list[str]]:
        """收集待查表的编码。

        入参给了 ``codes`` 就用入参；没给就从病历包的结构化来源取该类编码列。
        承载编码列的表**整源失败**时沿用适配层登记的原错误码（多半是缺列），
        不静默当成「这张表里没有编码」。
        """
        skipped: list[str] = []
        if query.codes:
            requests = []
            for raw in query.codes:
                code = normalize_code(raw)
                if not code:
                    continue
                if code.upper() in PLACEHOLDER_VALUES:
                    skipped.append(raw)
                    continue
                requests.append(
                    _Request(
                        code=code,
                        name_hint=str(query.name_hints.get(raw, "") or query.name_hints.get(code, "") or ""),
                        source="入参",
                    )
                )
            return requests, skipped

        requests = []
        for table in case.tables:
            column = _first_present(table.columns, spec.code_columns)
            if column is None:
                # 这张表承载本类数据（带识别列）却没有编码列：导出格式变了，
                # 按缺列处理（E1003），不退化成「来源中确无」—— 否则等于默许
                # 「按病名自行推码」。
                if _first_present(table.columns, spec.identity_columns) is None:
                    continue
                raise ExtractionError(
                    _source_error_code(case, table)
                    if table.status != "filled"
                    else ErrorCode.COLUMN_MISSING,
                    f"承载{spec.title}的来源缺列：{spec.code_columns[0]}；不从残缺来源推断任何编码",
                    tool=self.name,
                    code_type=spec.code_type,
                    table=table.name,
                    missing=list(table.missing_columns) or [spec.code_columns[0]],
                )
            if table.status != "filled":
                raise ExtractionError(
                    _source_error_code(case, table),
                    f"承载{spec.title}的来源整源失败，不从中推断任何编码",
                    tool=self.name,
                    code_type=spec.code_type,
                    table=table.name,
                    missing=list(table.missing_columns),
                )
            for index, row in enumerate(table.rows):
                raw = cell_text(row.get(column))
                if not raw:
                    continue
                if raw.upper() in PLACEHOLDER_VALUES:
                    skipped.append(f"{table.name} 第 {index + 1} 行 {column}={raw}")
                    continue
                requests.append(
                    _Request(
                        code=normalize_code(raw),
                        name_hint=_first_cell(row, spec.name_columns),
                        role=self._role(spec, row),
                        source=f"{table.name} 第 {index + 1} 行 {column} 列",
                    )
                )
        return requests, skipped

    def _role(self, spec: CodeTypeSpec, row: Mapping[str, Any]) -> str:
        """取这一行编码的角色（主要 / 其他），写进候选备注。

        诊断行直接用「诊断类型」列的值（主要诊断 / 其他诊断）；手术行用
        「主要标识」列换算（1 / 是 / 主 → 主要手术）—— 直接把「1」写进备注，
        编码员看不懂这条码是主手术还是其他手术。
        """
        raw = _first_cell(row, spec.role_columns)
        if not raw:
            return ""
        if spec.code_type is CodeType.OPERATION:
            return "主要手术" if raw in {"1", "是", "主", "Y", "y", "True", "true"} else "其他手术"
        return raw

    def _candidate(
        self,
        request: _Request,
        spec: CodeTypeSpec,
        dictionary: IcdDictionary,
        name: str,
        version: VersionCheck,
    ):
        """命中字典 → 一条带字典出处的编码候选。"""
        notes = [f"字典名称={name}"]
        if request.role:
            notes.append(f"角色={request.role}")
        notes.append(f"取自{request.source}")
        notes.append(f"字典版本={dictionary.describe()}")
        if not version.ok:
            notes.append(f"字典版本提示[{version.code}]：{version.message} —— 命中结果待人工确认")
        return self.build_candidate(
            spec.field_name,
            request.code,
            status=FieldStatus.FILLED,
            evidence=self._evidence(dictionary, spec, request.code),
            basis=BASIS_MAPPING,
            basis_kind="明文",
            # 版本不合规的字典表，命中结果的可信度要降下来 —— 它不是「查错了」，
            # 是「查的是一张版本存疑的表」，编码员看到低置信会自己去核。
            confidence=0.95 if version.ok else 0.6,
            note="；".join(notes),
        )

    def _evidence(
        self,
        dictionary: IcdDictionary,
        spec: CodeTypeSpec,
        code: str,
    ) -> Optional[Evidence]:
        """字典条目在字典文件里的锚点（行号 + 字符区间），可回放。"""
        anchor = dictionary.anchor_for(spec.code_type, code)
        if anchor is None:
            return None
        line_no, char_start, char_end = anchor
        return Evidence(
            doc_type="院内ICD字典表",
            doc_id=Path(dictionary.path).name,
            line_no=line_no,
            char_start=char_start,
            char_end=char_end,
            quote=code,
        )

    def _nearest(
        self,
        request: _Request,
        spec: CodeTypeSpec,
        entries: dict[str, str],
    ) -> list[dict[str, Any]]:
        """给未覆盖的编码找最接近候选（仅供参考，不得直接采纳）。

        两条线索：

        - **编码前缀相近**：同前 3 位算同类（ICD-10 的类目「K35」/ 手术的「47.」「470」）；
        - **名称相近**：有名称提示时按最长公共子串比例找，取前几名。

        两条线索都找不到就是真的没有相近项 —— 此时返回空列表并在理由里说明，
        不硬凑一个「看起来差不多」的编码。
        """
        found: list[dict[str, Any]] = []
        seen: set[str] = set()

        best_prefix = ""
        prefix_hits: list[tuple[str, str]] = []
        for other, name in entries.items():
            common = _common_prefix(request.code, other)
            if len(common) > len(best_prefix):
                best_prefix = common
                prefix_hits = [(other, name)]
            elif common and common == best_prefix:
                prefix_hits.append((other, name))
        if len(best_prefix) >= MIN_PREFIX_LEN:
            for other, name in prefix_hits:
                if other in seen:
                    continue
                seen.add(other)
                found.append(
                    {
                        "code": other,
                        "name": name,
                        "match_kind": "编码前缀",
                        "score": round(len(best_prefix) / max(len(request.code), 1), 3),
                    }
                )

        if request.name_hint:
            scored = []
            for other, name in entries.items():
                score = name_similarity(request.name_hint, name)
                if score >= MIN_NAME_SIMILARITY:
                    scored.append((score, other, name))
            scored.sort(key=lambda item: (-item[0], item[1]))
            for score, other, name in scored:
                if other in seen:
                    continue
                seen.add(other)
                found.append(
                    {
                        "code": other,
                        "name": name,
                        "match_kind": "名称相近",
                        "score": round(score, 3),
                    }
                )

        found.sort(key=lambda item: (-item["score"], item["code"]))
        return found[:MAX_NEAREST]


# —— 字典表读取 ——


def load_icd_dictionary(path: Path | str) -> IcdDictionary:
    """读一份院内 ICD 字典表。读不动或结构不对一律显式报错（``E2101``）。"""
    target = Path(path)
    if not target.exists():
        raise ExtractionError(
            ErrorCode.ICD_DICTIONARY_INVALID,
            "院内 ICD 字典表不存在",
            path=str(target),
            variable=ENV_ICD_DICTIONARY,
        )
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ExtractionError(
            ErrorCode.ICD_DICTIONARY_INVALID,
            "院内 ICD 字典表读不动（须为 UTF-8 编码的 JSON）",
            path=str(target),
            detail=str(err),
        ) from None
    try:
        data = json.loads(raw)
    except ValueError as err:
        raise ExtractionError(
            ErrorCode.ICD_DICTIONARY_INVALID,
            "院内 ICD 字典表不是合法 JSON",
            path=str(target),
            detail=str(err),
        ) from None
    return parse_icd_dictionary(data, raw_text=raw, path=str(target))


def parse_icd_dictionary(data: Any, *, raw_text: str = "", path: str = "") -> IcdDictionary:
    """把字典表原始内容转成 ``IcdDictionary``；结构不对一律显式报错。"""
    if not isinstance(data, dict):
        raise ExtractionError(
            ErrorCode.ICD_DICTIONARY_INVALID,
            "院内 ICD 字典表顶层必须是对象",
            path=path,
            got=type(data).__name__,
        )
    entries: dict[str, dict[str, str]] = {}
    anchors: dict[str, dict[str, tuple[int, int, int]]] = {}
    for table_key in ("icd10", "icd9cm3"):
        section = data.get(table_key)
        if section is None:
            raise ExtractionError(
                ErrorCode.ICD_DICTIONARY_INVALID,
                f"院内 ICD 字典表缺 {table_key} 段（诊断或手术表段缺失，字典表本身就不完整）",
                path=path,
                section=table_key,
            )
        if not isinstance(section, dict):
            raise ExtractionError(
                ErrorCode.ICD_DICTIONARY_INVALID,
                f"院内 ICD 字典表的 {table_key} 段必须是对象",
                path=path,
                section=table_key,
                got=type(section).__name__,
            )
        table_entries: dict[str, str] = {}
        table_anchors: dict[str, tuple[int, int, int]] = {}
        for code, name in section.items():
            code_text = str(code).strip()
            if not code_text:
                raise ExtractionError(
                    ErrorCode.ICD_DICTIONARY_INVALID,
                    f"院内 ICD 字典表的 {table_key} 段有空编码",
                    path=path,
                    section=table_key,
                )
            if not isinstance(name, str) or not name.strip():
                raise ExtractionError(
                    ErrorCode.ICD_DICTIONARY_INVALID,
                    f"院内 ICD 字典表的 {table_key} 段编码 {code_text} 的名称不是非空文本",
                    path=path,
                    section=table_key,
                    code=code_text,
                )
            table_entries[code_text] = name.strip()
            anchor = _locate_in_text(raw_text, code_text)
            if anchor is not None:
                table_anchors[code_text] = anchor
        entries[table_key] = table_entries
        anchors[table_key] = table_anchors

    valid_from = _parse_date(data.get("valid_from"), field_name="valid_from", path=path)
    valid_until = _parse_date(data.get("valid_until"), field_name="valid_until", path=path)
    return IcdDictionary(
        path=path,
        icd_version=str(data.get("icd_version", "") or "").strip(),
        edition=str(data.get("edition", "") or "").strip(),
        valid_from=valid_from,
        valid_until=valid_until,
        entries=entries,
        raw_text=raw_text,
        anchors=anchors,
    )


@lru_cache(maxsize=1)
def default_icd_dictionary() -> IcdDictionary:
    """随包的样例字典表（只覆盖本项目脱敏样例病历包里的编码）。"""
    return load_icd_dictionary(DEFAULT_ICD_DICTIONARY_PATH)


def icd_dictionary_from_env(env: Optional[Mapping[str, str]] = None) -> IcdDictionary:
    """按环境变量取字典表：设了 ``CF_ICD_DICTIONARY`` 就读那份，否则用随包样例表。"""
    source = os.environ if env is None else env
    path = str(source.get(ENV_ICD_DICTIONARY, "") or "").strip()
    if not path:
        return default_icd_dictionary()
    return load_icd_dictionary(path)


def check_dictionary_version(
    dictionary: IcdDictionary,
    today: Optional[date] = None,
) -> VersionCheck:
    """判定字典表版本是否合规（国卫办医发〔2016〕24号 第六条）。

    合规 = **临床版** 且 **在有效期内**。表里没写版本类型或没写有效期时，
    判不了「合不合规」—— 判不了不等于合规，所以照样给提示码。
    """
    moment = today or date.today()
    version = dictionary.icd_version
    edition = dictionary.edition

    if not version or not edition:
        missing = "、".join(
            name for name, value in (("icd_version", version), ("edition", edition)) if not value
        )
        return VersionCheck(
            hint=VersionHint.METADATA_MISSING,
            message=(
                f"字典表未声明 {missing}，无法确认是否为临床版、是否在有效期内"
                f"（{BASIS_VERSION}）"
            ),
            icd_version=version,
            edition=edition,
            valid_from=dictionary.valid_from,
            valid_until=dictionary.valid_until,
        )

    if "临床版" not in edition and "临床版" not in version:
        return VersionCheck(
            hint=VersionHint.EDITION_NOT_CLINICAL,
            message=(
                f"字典表版本为「{edition}」，首页填报要求临床版字典"
                f"（{BASIS_VERSION}）"
            ),
            icd_version=version,
            edition=edition,
            valid_from=dictionary.valid_from,
            valid_until=dictionary.valid_until,
        )

    if dictionary.valid_until is None:
        return VersionCheck(
            hint=VersionHint.METADATA_MISSING,
            message=(
                "字典表未声明有效期（valid_until），无法确认是否在有效期内"
                f"（{BASIS_VERSION}）"
            ),
            icd_version=version,
            edition=edition,
            valid_from=dictionary.valid_from,
            valid_until=dictionary.valid_until,
        )

    if moment > dictionary.valid_until:
        return VersionCheck(
            hint=VersionHint.EXPIRED,
            message=(
                f"字典表有效期至 {dictionary.valid_until.isoformat()}，已过期"
                f"（{BASIS_VERSION}）"
            ),
            icd_version=version,
            edition=edition,
            valid_from=dictionary.valid_from,
            valid_until=dictionary.valid_until,
        )

    if dictionary.valid_from is not None and moment < dictionary.valid_from:
        return VersionCheck(
            hint=VersionHint.NOT_YET_VALID,
            message=(
                f"字典表自 {dictionary.valid_from.isoformat()} 起生效，尚未到生效日"
                f"（{BASIS_VERSION}）"
            ),
            icd_version=version,
            edition=edition,
            valid_from=dictionary.valid_from,
            valid_until=dictionary.valid_until,
        )

    return VersionCheck(
        hint=VersionHint.OK,
        message=f"字典表版本合规：{version}（{BASIS_VERSION}）",
        icd_version=version,
        edition=edition,
        valid_from=dictionary.valid_from,
        valid_until=dictionary.valid_until,
    )


# —— 小工具 ——


def normalize_code(raw: Any) -> str:
    """编码归一：去空白、字母转大写、小数点保留。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return text.upper()


def _parse_date(value: Any, *, field_name: str, path: str) -> Optional[date]:
    """解析日期字段；写坏一律显式报错（日期写错等于有效期不明）。"""
    if value is None or value == "":
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ExtractionError(
            ErrorCode.ICD_DICTIONARY_INVALID,
            f"院内 ICD 字典表的 {field_name} 不是 ISO 日期（YYYY-MM-DD）",
            path=path,
            field=field_name,
            value=text,
        ) from None


def _locate_in_text(raw_text: str, code: str) -> Optional[tuple[int, int, int]]:
    """在字典文件原文里定位某个编码键，返回（行号, 起始字符, 结束字符）。

    只认**键**的写法 ``"<code>":`` —— 值里不会出现编码，写成键就不会误命中
    名称里的巧合数字。
    """
    if not raw_text:
        return None
    needle = f'"{code}":'
    position = raw_text.find(needle)
    if position < 0:
        return None
    char_start = position + 1
    char_end = char_start + len(code)
    line_no = raw_text.count("\n", 0, position) + 1
    return (line_no, char_start, char_end)


def _first_present(columns: Sequence[str], candidates: Sequence[str]) -> Optional[str]:
    """列名匹配：按候选顺序取第一个真实存在的列。"""
    present = {str(column).strip() for column in columns}
    for candidate in candidates:
        if candidate in present:
            return candidate
    return None


def _first_cell(row: Mapping[str, Any], candidates: Sequence[str]) -> str:
    """按候选顺序取第一个有值的单元格。"""
    for candidate in candidates:
        value = cell_text(row.get(candidate))
        if value:
            return value
    return ""


def _source_error_code(case: CasePackage, table: Any) -> ErrorCode:
    """沿用适配层登记的原错误码（缺列 / 编码错 / 超时各归各的码）。"""
    for result in case.source_results:
        if result.source_name == table.name and result.failed and result.error_code:
            try:
                return ErrorCode(result.error_code)
            except ValueError:
                return ErrorCode.TOOL_FAILED
    return ErrorCode.COLUMN_MISSING


def _common_prefix(left: str, right: str) -> str:
    """两串的最长公共前缀。"""
    length = 0
    for a, b in zip(left, right):
        if a != b:
            break
        length += 1
    return left[:length]


def name_similarity(left: str, right: str) -> float:
    """名称相似度：最长公共子串比例（0–1）。

    先用字符计数做一次粗筛（至少两个共同字符才值得算），避免全量字典表逐条
    跑 DP —— 院内字典表动辄数万条，逐条算不动。
    """
    a = str(left or "").strip()
    b = str(right or "").strip()
    if not a or not b:
        return 0.0
    common = sum((Counter(a) & Counter(b)).values())
    if common < 2:
        return 0.0
    longest = _longest_common_substring(a, b)
    return 2.0 * longest / (len(a) + len(b))


def _longest_common_substring(left: str, right: str) -> int:
    """最长公共子串长度（滚动数组版）。"""
    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    best = 0
    for i in range(1, len(left) + 1):
        current = [0] * (len(right) + 1)
        for j in range(1, len(right) + 1):
            if left[i - 1] == right[j - 1]:
                current[j] = previous[j - 1] + 1
                if current[j] > best:
                    best = current[j]
        previous = current
    return best
