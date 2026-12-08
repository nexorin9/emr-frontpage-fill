"""取材工具⑧：其他诊断的排序（国卫办医发〔2016〕24号 第十九条）。

前面七类取材工具解决的是「取到了什么」与「这一栏该填哪一条」。本工具解决的是
**「其他诊断这一栏里，这几条按什么顺序写」**。

**为什么其他诊断排序有明文依据，而主要诊断没有**：
《住院病案首页数据填写质量规范（暂行）》（国卫办医发〔2016〕24号）第十九条规范了
其他诊断的填写顺序 —— **并发症先于合并症**；但同一条里**没有**给出

- 哪一条算「并发症」、哪一条算「合并症」的**判定算子**（归类），
- 同层内多条诊断的**相对顺序**。

因此本工具把两件事分开对待：

1. **跨层顺序（并发症 → 合并症）**：依据 **明文**（第十九条）。工具按归类结果排序，
   并逐条给出「本条为什么排在这里」的依据原文与条款号。
2. **归类（并发症 / 合并症）与同层相对顺序**：**经验推断** —— 无同等颗粒度条文。
   归类按「入院病情标志 + 经验词表 + 院内对照表（外置可更新）」给出**提示**，
   一律标 ``basis_kind="经验推断"``；同层内相对顺序沿用来源顺序，同样标「经验推断」。

**排序只改顺序，不改诊断内容**：工具不重写诊断名称、不改诊断代码、不增删条目。
排序结果只是一份**待人工核对的顺序建议**，工具不自动选定、不填字段、不提交
（确认权在编码员，见 ``confirm.py``）。

**每条诊断都带出处**：文书锚点（文书名 + 行号 + 字符区间 + 原文句）优先，
只有结构化来源的条目用表格行锚点（表名 + 行号 + 单元格内字符区间）。
两种锚点都能在两步内回放到来源那一行 / 那一句。

**缺诊断编码的条目落 ``failed``**：结算清单字段规范 §2 要求其他诊断「各带入院病情
标志与诊断代码」，§3 填报硬规则第 2 条要求「名称与代码同时填报」。来源里没给编码的
条目**不静默通过** —— 该条落 ``failed`` 并带原因，条目本身仍留在排序清单里
（排序只改顺序，不删条目），由编码员补齐编码后确认。

**工具契约**：入参 ``OtherDiagnosisQuery``（pydantic），出参统一
``(Payload, Metadata)``（``tools/base.py``）。本工具的元数据额外带排序清单、
规则判定（R-C）、同层顺序说明、归类来源与来源失败清单。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, Evidence, FailureCause, FieldCandidate, FieldStatus, cell_text
from .base import BaseTool, ToolArgs, ToolResult
from .consistency import normalize_claim

# —— 依据（文件 + 文号 + 条款）——

#: 2016 规范（其他诊断填写顺序有明文）。
SOURCE_SPEC_2016 = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
ARTICLE = "第十九条"

#: 跨层顺序（并发症先于合并症）的依据 —— 明文。
BASIS_ORDER = f"{SOURCE_SPEC_2016} {ARTICLE}（其他诊断按并发症先于合并症排序）"

#: 归类（并发症 / 合并症）的依据 —— 经验推断：第十九条只给排序规则，未给归类算子。
BASIS_CLASSIFY = (
    f"{SOURCE_SPEC_2016} {ARTICLE} 只规范了「并发症先于合并症」的排序规则，"
    "未给出并发症 / 合并症的判定算子 → 本次归类按入院病情标志与经验词表给出提示，"
    "一律标「经验推断」，须编码员核对"
)

#: 同层内相对顺序的依据 —— 经验推断：第十九条未规范同层顺序。
BASIS_INTRA_TIER = (
    f"{SOURCE_SPEC_2016} {ARTICLE} 只规范了并发症与合并症之间的先后，"
    "未规范同层内多条诊断的相对顺序 → 同层内沿用来源顺序，标「经验推断」，须编码员核对"
)

#: 诊断代码的依据（其他诊断须有诊断代码；名称与代码同时填报）。
BASIS_CODE = (
    "domain/dictionaries/医保结算清单字段规范.md §2（出院诊断：其他诊断各带入院病情标志"
    "与诊断代码）+ §3 填报硬规则第 2 条（名称与代码同时填报）"
)

# —— 归类取值 ——

#: 并发症：本次住院期间发生的并发症。
TIER_COMPLICATION = "并发症"
#: 合并症：入院前已有的基础疾病（合并症）。
TIER_COMORBIDITY = "合并症"
#: 未分类：既没命中入院病情标志的口径，也没命中经验词表 —— 不硬塞。
TIER_UNKNOWN = "未分类"

#: 排序位次：并发症在前、合并症在后、未分类垫底（避免未归类条目插在并发症之前
#: 干扰第十九条的核对；该调整本身标「经验推断」）。
TIER_RANK: dict[str, int] = {
    TIER_COMPLICATION: 0,
    TIER_COMORBIDITY: 1,
    TIER_UNKNOWN: 2,
}

#: 归类来源（写进候选备注，说明这条为什么这么归类）。
CLASSIFY_BY_ADMISSION = "入院病情标志"
CLASSIFY_BY_WORDLIST = "经验词表"
CLASSIFY_BY_OVERRIDE = "院内对照表 / 编码员指定"
CLASSIFY_UNKNOWN = "未命中任何口径"

# —— 经验词表（辅助归类的提示，不是诊断分类学依据）——
#
# 「并发症」是本次住院过程中发生的并发症；「合并症」是入院前就有的基础疾病。
# 这张表**只是排序辅助用的经验词表**：命中只说明「大概属于哪一类」，不说明
# 临床结论 —— 因此所有命中结果一律标「经验推断」，须编码员核对。
# 院内要改口径时改 ``CF_OTHER_DIAGNOSIS_TIERS`` 指向的对照表，不用改代码。
COMPLICATION_MARKERS: tuple[str, ...] = (
    "腹膜炎",
    "肺炎",
    "感染",
    "脓肿",
    "脓毒症",
    "出血",
    "血栓",
    "栓塞",
    "休克",
    "谵妄",
    "吻合口瘘",
    "肠梗阻",
    "切口感染",
    "手术部位感染",
    "蜂窝织炎",
    "尿路感染",
    "肺部感染",
    "脑疝",
    "应激性溃疡",
    "多器官功能障碍",
)

COMORBIDITY_MARKERS: tuple[str, ...] = (
    "高血压",
    "糖尿病",
    "冠心病",
    "慢性阻塞性肺疾病",
    "慢阻肺",
    "慢性肾脏病",
    "慢性肾衰竭",
    "骨质疏松",
    "甲状腺功能减退",
    "心房颤动",
    "房颤",
    "脑梗死后遗症",
    "截瘫",
    "慢性乙型肝炎",
    "消化性溃疡",
    "胆囊结石",
    "肾结石",
    "痛风",
    "帕金森病",
    "阿尔茨海默病",
)

#: 入院病情标志 → 归类提示。
#:
#: 「入院前已有」= 入院前就已经有的病 → 合并症；
#: 「非本次入院」= 不是本次入院原因（住院期间新出现）→ 并发症。
#: 「有」与「无」不指向并发症 / 合并症，不据此归类。
ADMISSION_TO_TIER: dict[str, str] = {
    "入院前已有": TIER_COMORBIDITY,
    "非本次入院": TIER_COMPLICATION,
}

# —— 规则判定三值 ——
VERDICT_OK = "满足"
VERDICT_FAIL = "不满足"
VERDICT_UNKNOWN = "判不了"

#: 规则 R-C：并发症条目全部排在合并症条目之前（依据第十九条，明文）。
RULE_RC = "R-C 并发症条目排在合并症条目之前"

#: 目标栏位名。
FIELD_NAME = "其他诊断"

#: 经验词表与对照表的环境变量位。
ENV_TIER_OVERRIDES = "CF_OTHER_DIAGNOSIS_TIERS"

#: 来源里的占位垃圾值（编码列为空时常见）。
GARBAGE_VALUES = {"", "NULL", "null", "None", "NONE", "-", "—", "N/A", "NA", "#N/A", "#REF!"}

#: 来源分类。
SOURCE_CLASS_STRUCTURED = "结构化来源"
SOURCE_CLASS_DOCUMENT = "文书"


# —— 入参契约 ——


class OtherDiagnosisQuery(ToolArgs):
    """入参契约。"""

    hint: str = Field(
        default="",
        description=(
            "编码员指定归类的提示（如「肠梗阻=并发症；高血压=合并症」）；"
            "为空则只按入院病情标志与经验词表归类"
        ),
    )


# —— 诊断条目 ——


@dataclass
class DiagnosisEntry:
    """一条其他诊断：名称 + 代码 + 归类 + 出处 + 来源内位置。

    ``source_index`` 是合并后的来源次序（结构化来源在前、文书独有条目在后），
    排序时同层内按它保持稳定。
    """

    name: str
    code: str = ""
    admission_condition: str = ""
    tier: str = TIER_UNKNOWN
    tier_reason: str = ""
    tier_basis_kind: str = "经验推断"
    source_class: str = ""
    source_name: str = ""
    evidence: Optional[Evidence] = None
    source_order: int = 0
    source_index: int = 0
    corroborating: list[str] = field(default_factory=list)
    order_basis: str = ""
    order_basis_kind: str = "明文"
    order_reason: str = ""
    original_index: int = 0

    @property
    def key(self) -> str:
        """归一后的名称（用来把结构化来源与文书里的同一条诊断合并）。"""
        return normalize_claim(self.name)

    @property
    def has_code(self) -> bool:
        return bool(self.code) and self.code not in GARBAGE_VALUES

    @property
    def display(self) -> str:
        """首页填写的取值形态：名称 + 代码（编码缺则只有名称）。"""
        return f"{self.name}（{self.code}）" if self.has_code else self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "code": self.code,
            "admission_condition": self.admission_condition,
            "tier": self.tier,
            "tier_reason": self.tier_reason,
            "tier_basis_kind": self.tier_basis_kind,
            "source_class": self.source_class,
            "source_name": self.source_name,
            "locator": self.evidence.locator() if self.evidence else "",
            "quote": self.evidence.quote if self.evidence else "",
            "source_order": self.source_order,
            "corroborating": list(self.corroborating),
            "order_basis": self.order_basis,
            "order_basis_kind": self.order_basis_kind,
            "order_reason": self.order_reason,
            "has_code": self.has_code,
        }


# —— 归类 ——


def parse_hint_overrides(hint: str) -> dict[str, str]:
    """解析编码员提示里的归类指定（``诊断名称=并发症``，多条用 ``；`` / ``,`` 分隔）。

    解析不出来就当没给 —— 提示写错不改变判定，只是少一条人工指定。
    """
    overrides: dict[str, str] = {}
    for piece in (hint or "").replace(",", "；").split("；"):
        if "=" not in piece and "＝" not in piece:
            continue
        raw_name, _, raw_tier = piece.replace("＝", "=").partition("=")
        name = raw_name.strip()
        tier = raw_tier.strip()
        if not name or tier not in (TIER_COMPLICATION, TIER_COMORBIDITY):
            continue
        overrides[normalize_claim(name)] = tier
    return overrides


def load_tier_overrides(path: Optional[Path] = None) -> dict[str, str]:
    """读院内自定义的「诊断名称 → 并发症 / 合并症」对照表（外置可更新）。

    路径取 ``CF_OTHER_DIAGNOSIS_TIERS``；未配置时返回空表（只用入院病情标志与
    经验词表）。**表坏了显式报错**，不静默退回默认表 —— 静默退回等于让院内
    改好的口径凭空失效，而界面上看不出任何区别。
    """
    raw_path = path or os.environ.get(ENV_TIER_OVERRIDES, "").strip()
    if not raw_path:
        return {}
    target = Path(raw_path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ExtractionError(
            ErrorCode.OTHER_DIAGNOSIS_TIER_TABLE_INVALID,
            "归类对照表文件不存在",
            path=str(target),
            env=ENV_TIER_OVERRIDES,
        ) from None
    except (OSError, json.JSONDecodeError) as err:
        raise ExtractionError(
            ErrorCode.OTHER_DIAGNOSIS_TIER_TABLE_INVALID,
            "归类对照表读不动（不是合法 JSON）",
            path=str(target),
            env=ENV_TIER_OVERRIDES,
            detail=f"{type(err).__name__}: {err}",
        ) from None
    if not isinstance(data, dict):
        raise ExtractionError(
            ErrorCode.OTHER_DIAGNOSIS_TIER_TABLE_INVALID,
            "归类对照表结构非法（应为「诊断名称 → 并发症 / 合并症」的对象）",
            path=str(target),
            env=ENV_TIER_OVERRIDES,
            got=type(data).__name__,
        ) from None
    table: dict[str, str] = {}
    for name, tier in data.items():
        if str(tier).strip() not in (TIER_COMPLICATION, TIER_COMORBIDITY):
            raise ExtractionError(
                ErrorCode.OTHER_DIAGNOSIS_TIER_TABLE_INVALID,
                f"归类对照表取值非法：{name!r} → {tier!r}（只允许 并发症 / 合并症）",
                path=str(target),
                env=ENV_TIER_OVERRIDES,
                name=str(name),
                tier=str(tier),
            )
        table[normalize_claim(str(name))] = str(tier).strip()
    return table


def classify_tier(
    name: str,
    admission_condition: str = "",
    overrides: Optional[dict[str, str]] = None,
) -> tuple[str, str]:
    """归类一条诊断：返回 ``(归类, 理由)``。

    判定的**先后**就是可信度的高低：

    1. **院内对照表 / 编码员指定** —— 院内自己定的口径，最可信；
    2. **入院病情标志** —— 「入院前已有」是合并症、「非本次入院」是并发症；
    3. **经验词表** —— 命中只是提示；
    4. 都没命中 → **未分类**（不硬塞进某一层）。
    """
    key = normalize_claim(name)
    table = {
        normalize_claim(str(raw_key)): str(raw_tier)
        for raw_key, raw_tier in (overrides or {}).items()
    }
    if key in table:
        return table[key], f"{CLASSIFY_BY_OVERRIDE}：院内口径指定为{table[key]}"

    flag = (admission_condition or "").strip()
    if flag in ADMISSION_TO_TIER:
        tier = ADMISSION_TO_TIER[flag]
        return tier, f"{CLASSIFY_BY_ADMISSION}「{flag}」→ {tier}"

    if any(marker in name for marker in COMPLICATION_MARKERS):
        return TIER_COMPLICATION, f"{CLASSIFY_BY_WORDLIST}命中并发症词"
    if any(marker in name for marker in COMORBIDITY_MARKERS):
        return TIER_COMORBIDITY, f"{CLASSIFY_BY_WORDLIST}命中合并症词"
    return TIER_UNKNOWN, f"{CLASSIFY_UNKNOWN}（不硬塞进并发症或合并症）"


# —— 采集 ——


def collect_other_diagnoses(case: CasePackage) -> tuple[list[DiagnosisEntry], list[dict[str, Any]]]:
    """采集本次住院的全部其他诊断条目。

    返回 ``(条目, 来源失败清单)``。来源失败清单非空而一条都没取到时，那一栏要落
    ``failed`` —— **读不动的来源不是「没有其他诊断」**。
    """
    from .doc_extract import DocExtractTool
    from .structured_source import StructuredSourceTool, row_evidence

    entries: list[DiagnosisEntry] = []
    failures: list[dict[str, Any]] = []
    by_key: dict[str, DiagnosisEntry] = {}

    # ① 结构化来源：出院诊断表里「诊断类型=其他诊断」的行。
    try:
        table = StructuredSourceTool().select_table(case, "diagnosis")
    except ExtractionError as err:
        failures.append(
            {
                "source_class": SOURCE_CLASS_STRUCTURED,
                "source_name": "出院诊断",
                "error_code": err.code.value,
                "reason": err.message,
            }
        )
        table = None
    if table is not None:
        for index, row in enumerate(table.rows):
            if cell_text(row.get("诊断类型")) != "其他诊断":
                continue
            name = cell_text(row.get("诊断名称"))
            if not name or name in GARBAGE_VALUES:
                continue
            entry = DiagnosisEntry(
                name=name,
                code=cell_text(row.get("诊断代码")),
                admission_condition=cell_text(row.get("入院病情")),
                source_class=SOURCE_CLASS_STRUCTURED,
                source_name=table.name,
                evidence=row_evidence(table, index, row, "诊断名称"),
                source_order=index + 1,
            )
            existing = by_key.get(entry.key)
            if existing is None:
                by_key[entry.key] = entry
                entries.append(entry)
            else:
                existing.code = existing.code or entry.code
                existing.admission_condition = (
                    existing.admission_condition or entry.admission_condition
                )
                existing.corroborating.append(entry.source_name)

    # ② 文书：出院记录「出院诊断」的非首条（文书锚点带原文句，出处更硬）。
    result = DocExtractTool().invoke(
        {"doc_type": "出院记录", "field_name": "其他诊断"}, case
    )
    if result.analysis_status is FieldStatus.FAILED:
        failures.append(
            {
                "source_class": SOURCE_CLASS_DOCUMENT,
                "source_name": "出院记录",
                "error_code": str(result.metadata.get("error_code") or ""),
                "reason": str(result.metadata.get("reason") or ""),
            }
        )
    elif result.analysis_status is FieldStatus.FILLED:
        for candidate in result.payload:
            name = (candidate.value or "").strip()
            if not name:
                continue
            evidence = candidate.evidence
            existing = by_key.get(normalize_claim(name))
            if existing is None:
                entry = DiagnosisEntry(
                    name=name,
                    source_class=SOURCE_CLASS_DOCUMENT,
                    source_name=evidence.doc_id if evidence else "出院记录",
                    evidence=evidence,
                    source_order=evidence.line_no if evidence else 0,
                )
                by_key[entry.key] = entry
                entries.append(entry)
            else:
                # 文书锚点优先：它带原文句与字符区间，回跳原文时能落到那一句。
                if evidence is not None:
                    existing.evidence = evidence
                    existing.source_class = SOURCE_CLASS_DOCUMENT
                    existing.source_name = evidence.doc_id
                if existing.source_name not in existing.corroborating:
                    existing.corroborating.append(existing.source_name)

    for index, entry in enumerate(entries):
        entry.source_index = index
        entry.original_index = index
    return entries, failures


# —— 排序 ——


def order_entries(entries: list[DiagnosisEntry]) -> list[DiagnosisEntry]:
    """按「并发症 → 合并症 → 未分类」排序，并逐条给出顺序依据。

    同层内**沿用来源顺序**（第十九条未规范同层相对顺序）。排序**只改顺序**：
    诊断名称、诊断代码、条目数量一律不动。
    """
    ordered = sorted(entries, key=lambda entry: (TIER_RANK[entry.tier], entry.source_index))
    positions = {id(entry): index for index, entry in enumerate(ordered)}
    for entry in ordered:
        _annotate_order(entry, entries, positions[id(entry)])
    return ordered


def _annotate_order(
    entry: DiagnosisEntry,
    entries: list[DiagnosisEntry],
    new_index: int,
) -> None:
    """给一条诊断写上「为什么排在这里」的依据（明文 / 经验推断 + 理由）。"""
    moved = new_index != entry.original_index
    if not moved:
        entry.order_basis = BASIS_ORDER
        entry.order_basis_kind = "明文"
        entry.order_reason = "保持来源顺序（本次未因第十九条调整位置）"
        return

    crossed = _crossed_tier(entry, entries)
    if crossed:
        entry.order_basis = BASIS_ORDER
        entry.order_basis_kind = "明文"
        entry.order_reason = (
            f"按第十九条，并发症条目排在合并症条目之前；本条（{entry.tier}）"
            f"因此移到第 {new_index + 1} 位"
        )
        return

    entry.order_basis = BASIS_INTRA_TIER
    entry.order_basis_kind = "经验推断"
    entry.order_reason = (
        f"本条归类为「{entry.tier}」（{entry.tier_reason}），"
        "与相邻条目之间没有明文可依的先后关系 → 位置调整仅作提示，须编码员核对"
    )


def _crossed_tier(entry: DiagnosisEntry, entries: list[DiagnosisEntry]) -> bool:
    """本条的移动是否由「并发症先于合并症」这条明文规则直接推出来的。

    只有**跨过了另一层**的移动才算 —— 跨未分类条目、与同层条目换位都不是
    第十九条管得着的，属「经验推断」。
    """
    for other in entries:
        if other is entry:
            continue
        if entry.tier == TIER_COMPLICATION and other.tier == TIER_COMORBIDITY:
            if other.original_index < entry.original_index:
                return True
        if entry.tier == TIER_COMORBIDITY and other.tier == TIER_COMPLICATION:
            if other.original_index > entry.original_index:
                return True
    return False


def rule_check(ordered: list[DiagnosisEntry]) -> dict[str, Any]:
    """规则 R-C 的判定：并发症条目是否全部排在合并症条目之前。

    三值：``满足`` / ``不满足`` / ``判不了``。本次住院只有一类条目时无从违反，
    判「判不了」，不假装这条规则被核对过。
    """
    complications = [index for index, entry in enumerate(ordered) if entry.tier == TIER_COMPLICATION]
    comorbidities = [index for index, entry in enumerate(ordered) if entry.tier == TIER_COMORBIDITY]
    if not complications or not comorbidities:
        return {
            "rule": RULE_RC,
            "verdict": VERDICT_UNKNOWN,
            "basis": BASIS_ORDER,
            "reason": (
                "本次住院没有并发症条目或没有合并症条目，第十九条无从违反 → 判不了"
                f"（并发症 {len(complications)} 条 / 合并症 {len(comorbidities)} 条）"
            ),
        }
    if max(complications) < min(comorbidities):
        return {
            "rule": RULE_RC,
            "verdict": VERDICT_OK,
            "basis": BASIS_ORDER,
            "reason": (
                f"并发症条目（{len(complications)} 条）全部排在合并症条目"
                f"（{len(comorbidities)} 条）之前，符合第十九条"
            ),
        }
    return {
        "rule": RULE_RC,
        "verdict": VERDICT_FAIL,
        "basis": BASIS_ORDER,
        "reason": (
            "排序结果里存在排在合并症条目之后的并发症条目，与第十九条不符，请核对归类"
        ),
    }


def intra_tier_note(ordered: list[DiagnosisEntry]) -> dict[str, Any]:
    """同层内相对顺序的说明（第十九条未规范 → 经验推断）。

    层内条目数 ≥ 2 时才需要说明 —— 一层只有一条时无所谓同层顺序。
    """
    tiers: dict[str, list[str]] = {}
    for entry in ordered:
        tiers.setdefault(entry.tier, []).append(entry.name)
    multi = {tier: names for tier, names in tiers.items() if len(names) >= 2}
    return {
        "basis": BASIS_INTRA_TIER,
        "basis_kind": "经验推断",
        "tiers": multi,
        "note": (
            "同层内相对顺序沿用来源顺序（第十九条未规范），须编码员核对"
            if multi
            else "本次每层只有一条诊断，无同层相对顺序问题"
        ),
    }


# —— 工具 ——


class OtherDiagnosisOrderTool(BaseTool):
    """其他诊断的排序（第十九条：并发症先于合并症）。"""

    name = "other_diagnosis_order"
    description = (
        "其他诊断排序：采集结构化来源与出院记录里的全部其他诊断，"
        "按「并发症先于合并症」排序（国卫办医发〔2016〕24号 第十九条），"
        "每条带出处锚点与顺序依据；归类与同层相对顺序标「经验推断」，缺诊断编码的条目落 failed。"
    )
    args_schema = OtherDiagnosisQuery

    def __init__(self, tier_overrides: Optional[dict[str, str]] = None) -> None:
        #: 归类对照表（外置可更新）；不注入时按 ``CF_OTHER_DIAGNOSIS_TIERS`` 读。
        self._tier_overrides = tier_overrides

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = OtherDiagnosisQuery.model_validate(
            args.model_dump() if isinstance(args, BaseModel) else args
        )

        entries, failures = collect_other_diagnoses(case)
        if not entries:
            if failures:
                first = failures[0]
                return ToolResult.failed(
                    error_code=str(first.get("error_code") or "") or ErrorCode.TOOL_FAILED.value,
                    reason=(
                        f"其他诊断来源取材失败：[{first.get('error_code', '')}] "
                        f"{first.get('reason', '')}"
                        "——读不动的来源不是「没有其他诊断」，请信息科处理该来源后重投"
                    ),
                    field_name=FIELD_NAME,
                    source_failures=failures,
                )
            return ToolResult.absent(
                reason=(
                    "本次住院病历包里没有其他诊断"
                    "（结构化来源与出院记录都没有）——其他诊断栏留空，不臆造"
                ),
                field_name=FIELD_NAME,
                source_failures=failures,
            )

        overrides = self._overrides(query)
        for entry in entries:
            tier, reason = classify_tier(
                entry.name, entry.admission_condition, overrides
            )
            entry.tier = tier
            entry.tier_reason = reason

        ordered = order_entries(entries)
        check = rule_check(ordered)
        intra = intra_tier_note(ordered)

        payload: list[FieldCandidate] = [
            self._entry_candidate(entry, index) for index, entry in enumerate(ordered)
        ]
        usable = [entry for entry in ordered if entry.has_code]
        if not usable:
            return ToolResult.failed(
                error_code=ErrorCode.OTHER_DIAGNOSIS_CODE_MISSING.value,
                reason=(
                    f"其他诊断共 {len(ordered)} 条，但每一条都缺诊断编码"
                    "（来源未给该条诊断代码）——按结算清单字段规范 §2 / §3 第 2 条，"
                    "名称与代码须同时填报，本栏待补编码，不静默通过"
                ),
                field_name=FIELD_NAME,
                ordered=[entry.to_dict() for entry in ordered],
                rule_checks=[check],
                intra_tier=intra,
                source_failures=failures,
                missing_code_entries=[entry.name for entry in ordered],
            )

        return ToolResult.filled(
            payload,
            field_name=FIELD_NAME,
            basis=BASIS_ORDER,
            basis_kind="明文",
            ordered=[entry.to_dict() for entry in ordered],
            rule_checks=[check],
            intra_tier=intra,
            classify_basis=BASIS_CLASSIFY,
            missing_code_entries=[entry.name for entry in ordered if not entry.has_code],
            source_failures=failures,
            auto_selected=False,
        )

    # —— 辅助 ——

    def _overrides(self, query: OtherDiagnosisQuery) -> dict[str, str]:
        """归类对照表 + 编码员提示里的指定（提示优先级更高）。"""
        table = dict(self._tier_overrides) if self._tier_overrides is not None else load_tier_overrides()
        table.update(parse_hint_overrides(query.hint))
        return table

    def _entry_candidate(self, entry: DiagnosisEntry, index: int) -> FieldCandidate:
        """一条诊断 → 一个字段候选（缺编码的那条落 failed）。"""
        position = f"第 {index + 1} 位"
        note_parts = [
            position,
            f"归类：{entry.tier}（{entry.tier_reason}）",
            f"顺序依据：{entry.order_reason}",
        ]
        if entry.corroborating:
            note_parts.append("旁证来源：" + "、".join(entry.corroborating))
        if entry.admission_condition:
            note_parts.append(f"入院病情={entry.admission_condition}")

        if not entry.has_code:
            return FieldCandidate(
                field_name=FIELD_NAME,
                value=None,
                status=FieldStatus.FAILED,
                evidence=entry.evidence,
                basis=BASIS_CODE,
                basis_kind="明文",
                confidence=0.0,
                source_tool=self.name,
                failure_cause=FailureCause.EXTRACTION,
                note=(
                    f"「{entry.name}」缺诊断编码：来源未给该条诊断代码"
                    f"（{BASIS_CODE}）——该条待补编码，不静默通过；"
                    + "；".join(note_parts)
                ),
                needs_adjudication=True,
            )

        return FieldCandidate(
            field_name=FIELD_NAME,
            value=entry.display,
            status=FieldStatus.FILLED,
            evidence=entry.evidence,
            basis=entry.order_basis,
            basis_kind=entry.order_basis_kind,
            confidence=0.85 if entry.corroborating else 0.8,
            source_tool=self.name,
            note="；".join(note_parts),
            needs_adjudication=entry.order_basis_kind == "经验推断",
        )


__all__ = [
    "ADMISSION_TO_TIER",
    "ARTICLE",
    "BASIS_CLASSIFY",
    "BASIS_CODE",
    "BASIS_INTRA_TIER",
    "BASIS_ORDER",
    "CLASSIFY_BY_ADMISSION",
    "CLASSIFY_BY_OVERRIDE",
    "CLASSIFY_BY_WORDLIST",
    "COMORBIDITY_MARKERS",
    "COMPLICATION_MARKERS",
    "ENV_TIER_OVERRIDES",
    "FIELD_NAME",
    "OtherDiagnosisOrderTool",
    "OtherDiagnosisQuery",
    "RULE_RC",
    "SOURCE_SPEC_2016",
    "TIER_COMORBIDITY",
    "TIER_COMPLICATION",
    "TIER_RANK",
    "TIER_UNKNOWN",
    "VERDICT_FAIL",
    "VERDICT_OK",
    "VERDICT_UNKNOWN",
    "DiagnosisEntry",
    "classify_tier",
    "collect_other_diagnoses",
    "intra_tier_note",
    "load_tier_overrides",
    "order_entries",
    "parse_hint_overrides",
    "rule_check",
]
