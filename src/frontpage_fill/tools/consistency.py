"""取材工具⑤：跨来源一致性比对（同一要素在多份来源之间是否自洽）。

前四个取材工具各自只看一个来源：结构化来源查表、文书抽要素、字典查编码、
护栏核口径。编码员真正要判断的却是**几份来源放在一起是否自洽** ——
出院记录写「胃癌」，术后病理回报「胃间质瘤」，首页主诊断填哪一个？
出院诊断列了「开放性颅骨骨折」，影像与手术记录里却没有开放性骨折的描述，
这一条要不要采信？这些都不是「某一个来源取不到值」，而是**取到了但互相打架**。

本工具做三件事：

1. **同一栏位跨来源比对** —— 结构化来源（诊断表 / 手术表）、文书（出院记录 /
   手术记录）、报告接口（病理 / 影像报告结论）三类来源的取值放在一起比：
   - **一致**（同一取值有多处来源）→ 合并来源并提升置信；
   - **冲突**（不同来源给出互斥结论）→ 两份取值并列进冲突清单，
     **不自动择一**，交编码员裁定；
   - **单源**（只有一处来源有值、无旁证）→ 标「单源」并保留较低置信，
     **不判为冲突**（只有一处有值不等于错）。
2. **最终报告与主栏位的对账** —— 病理 / 影像结论是本次住院的**最终诊断依据**。
   它若与主栏位取值无关、却支持着出院诊断里的另一条（本工具叫「兄弟诊断」），
   说明主次取舍存疑 → 报冲突交人工（依据
   ``domain/dictionaries/医保结算清单字段规范.md §3`` 填报硬规则第 4 条与 ``§4``）。
3. **限定词互斥检测** —— 同一栏位内两条诊断的限定词互相排斥
   （开放性 / 闭合性、良性 / 恶性、原发性 / 继发性）且指向同一部位词根时，
   两条不可能同时成立 → 报冲突交人工。

**为什么冲突不自动择一**：主诊断的选取规则（病情最复杂 / 资源消耗最多）在
2016 规范里没有同等颗粒度条文（见 ``spec.md``「判不了的判定」），工具替编码员
选一个，就是把一条经验推断伪装成规范结论。因此本工具在冲突状态下**不产出
候选值**：两份取值、各自出处并列放在冲突清单里，由人裁定。

**三态**：本工具正常路径一律 ``filled``（比对这件事做成了）；包里没有可参与
比对的来源取值时落 ``absent``；本工具自己跑不动（入参不合规、比较组不存在）
时按 ``E2007`` 显式报错，不落 absent。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from pydantic import BaseModel, Field

from ..errors import ErrorCode, ExtractionError
from ..models import (
    CODE_SUFFIX_RE,
    CasePackage,
    Evidence,
    FieldCandidate,
    FieldStatus,
    cell_text,
    normalize_conclusion,
)
from .base import BaseTool, ToolArgs, ToolResult

# —— 来源分类 ——

#: 结构化来源（诊断表 / 手术表 / 住院登记）。
SOURCE_CLASS_STRUCTURED = "结构化来源"
#: 病历文书（出院记录 / 手术记录）。
SOURCE_CLASS_DOCUMENT = "文书"
#: 报告接口（病理 / 影像报告正文，经报告接口入站）。
SOURCE_CLASS_REPORT = "报告接口"

#: 一致性结论三态。
STATE_CONSISTENT = "consistent"
STATE_SINGLE_SOURCE = "single_source"
STATE_CONFLICT = "conflict"
STATE_NOT_APPLICABLE = "not_applicable"

#: 出参 metadata 里放结论状态的键名（CLI 与取材轨迹都按它读）。
CONSISTENCY_STATE_KEY = "consistency_state"

# —— 依据 ——

SOURCE_SPEC_SETTLEMENT = "domain/dictionaries/医保结算清单字段规范.md"
BASIS_CONSISTENCY = (
    f"{SOURCE_SPEC_SETTLEMENT} §3 填报硬规则第 4 条"
    "（主诊断有且只有一个，其余诊断亦须有出处；来源之间结论互斥时不得自动择一）"
    f" + §4（首页主诊断口径与最终报告口径的取舍）"
)

#: 归一化时剥掉的尾部 ICD 编码括注 —— 口径真源在 ``models.normalize_conclusion``
#: （守门规则与本模块共用同一套，见该函数说明）。本模块内直接用
#: ``CODE_SUFFIX_RE``，不再另立一份正则。

#: 互斥限定词对（两条诊断的限定词互相排斥时不可能同时成立）。
EXCLUSIVE_QUALIFIERS: tuple[tuple[str, str], ...] = (
    ("开放性", "闭合性"),
    ("良性", "恶性"),
    ("原发性", "继发性"),
)

#: 部位词根（判定「同一部位」用）。只收解剖部位词，不收「肿瘤 / 炎症」这类
#: 病变类型词 —— 否则「肺部占位」与「恶性肿物」会被误当同一部位。
SITE_ROOTS: tuple[str, ...] = (
    "颅", "脑", "脊", "椎", "颈", "颌", "面", "唇", "齿", "牙", "眼", "耳", "鼻", "咽", "喉",
    "胸", "肺", "心", "冠", "主动脉", "乳腺", "甲状腺", "食管", "胃", "肠", "阑尾", "腹",
    "腹壁", "腹膜", "肠系膜", "网膜", "盆腔", "会阴", "肝", "胆", "胰", "脾", "肾", "输尿管",
    "膀胱", "子宫", "卵巢", "前列腺", "睾", "阴茎", "股骨", "胫骨", "肱骨", "桡骨", "尺骨",
    "指", "趾", "关节", "皮肤", "血管", "动脉", "静脉", "淋巴", "骨髓",
)

#: 单源取值的置信上限（只有一处来源、无旁证时不该跟多处来源同等可信）。
SINGLE_SOURCE_CONFIDENCE_CAP = 0.65
#: 多处来源一致时的置信上限。
CORROBORATED_CONFIDENCE_CAP = 0.98
#: 每多一处来源，置信上调的幅度。
CONFIDENCE_STEP = 0.05


@dataclass(frozen=True)
class SourcePlan:
    """一个来源计划：调哪个工具、吃什么参、收哪一栏的候选。"""

    source_class: str
    tool: str
    args: dict[str, str]
    accept: tuple[str, ...]


@dataclass(frozen=True)
class ConsistencyGroup:
    """一个比较组：同一首页栏位在多类来源之间比对。"""

    field_name: str
    #: 单值栏（主要诊断 / 主要手术）——两个来源给出不同结论就是冲突；
    #: 多值栏（其他诊断）——不同取值可以同时成立，只有互斥限定词才判冲突。
    single_valued: bool
    #: 本栏位自身的来源计划（结构化来源 + 文书）。
    plans: tuple[SourcePlan, ...]
    #: 最终报告类来源（病理 / 影像结论）。
    report_plans: tuple[SourcePlan, ...] = ()
    #: 兄弟诊断来源计划（用于「最终报告支持的是另一条诊断」这一核对）。
    sibling_plans: tuple[SourcePlan, ...] = ()


#: 比较组定义。
GROUPS: dict[str, ConsistencyGroup] = {
    "主要诊断": ConsistencyGroup(
        field_name="主要诊断",
        single_valued=True,
        plans=(
            SourcePlan(
                SOURCE_CLASS_STRUCTURED,
                "structured_source",
                {"kind": "diagnosis", "role": "primary"},
                ("主要诊断",),
            ),
            SourcePlan(
                SOURCE_CLASS_DOCUMENT,
                "doc_extract",
                {"doc_type": "出院记录", "field_name": "主要诊断"},
                ("主要诊断",),
            ),
        ),
        report_plans=(
            SourcePlan(
                SOURCE_CLASS_REPORT,
                "doc_extract",
                {"doc_type": "病理报告", "field_name": "病理诊断"},
                ("病理诊断",),
            ),
            SourcePlan(
                SOURCE_CLASS_REPORT,
                "doc_extract",
                {"doc_type": "影像报告", "field_name": "影像诊断"},
                ("影像诊断",),
            ),
        ),
        sibling_plans=(
            SourcePlan(
                SOURCE_CLASS_STRUCTURED,
                "structured_source",
                {"kind": "diagnosis", "role": "other"},
                ("其他诊断",),
            ),
            SourcePlan(
                SOURCE_CLASS_DOCUMENT,
                "doc_extract",
                {"doc_type": "出院记录", "field_name": "其他诊断"},
                ("其他诊断",),
            ),
        ),
    ),
    "其他诊断": ConsistencyGroup(
        field_name="其他诊断",
        single_valued=False,
        plans=(
            SourcePlan(
                SOURCE_CLASS_STRUCTURED,
                "structured_source",
                {"kind": "diagnosis", "role": "other"},
                ("其他诊断",),
            ),
            SourcePlan(
                SOURCE_CLASS_DOCUMENT,
                "doc_extract",
                {"doc_type": "出院记录", "field_name": "其他诊断"},
                ("其他诊断",),
            ),
        ),
        report_plans=(
            SourcePlan(
                SOURCE_CLASS_REPORT,
                "doc_extract",
                {"doc_type": "病理报告", "field_name": "病理诊断"},
                ("病理诊断",),
            ),
            SourcePlan(
                SOURCE_CLASS_REPORT,
                "doc_extract",
                {"doc_type": "影像报告", "field_name": "影像诊断"},
                ("影像诊断",),
            ),
        ),
    ),
    "主要手术": ConsistencyGroup(
        field_name="主要手术",
        single_valued=True,
        plans=(
            SourcePlan(
                SOURCE_CLASS_STRUCTURED,
                "structured_source",
                {"kind": "operation", "role": "primary"},
                ("主要手术",),
            ),
            SourcePlan(
                SOURCE_CLASS_DOCUMENT,
                "doc_extract",
                {"doc_type": "出院记录", "field_name": "主要手术"},
                ("主要手术",),
            ),
            SourcePlan(
                SOURCE_CLASS_DOCUMENT,
                "doc_extract",
                {"doc_type": "手术记录", "field_name": "主要手术"},
                ("主要手术",),
            ),
        ),
    ),
}


@dataclass(frozen=True)
class Claim:
    """一条来源主张：某个来源对某栏位给出的取值 + 出处。"""

    value: str
    normalized: str
    source_class: str
    source_name: str
    evidence: Optional[Evidence]
    confidence: float
    basis: str
    slot: str = "primary"  # primary | sibling | report

    @property
    def instance(self) -> tuple[str, str]:
        """来源实例标识（来源类别 + 来源名）：同一份表被两条路径取到算一处。"""
        return (self.source_class, self.source_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "normalized": self.normalized,
            "source_class": self.source_class,
            "source_name": self.source_name,
            "locator": self.evidence.locator() if self.evidence else "",
            "quote": self.evidence.quote if self.evidence else "",
            "confidence": self.confidence,
            "slot": self.slot,
        }


@dataclass
class ConsistencyFindings:
    """一次比对的结论。"""

    state: str
    field_name: str
    claims: list[Claim] = field(default_factory=list)
    sibling_claims: list[Claim] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    merged_sources: list[dict[str, Any]] = field(default_factory=list)
    failed_sources: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""

    @property
    def has_conflict(self) -> bool:
        return bool(self.conflicts)


class ConsistencyQuery(ToolArgs):
    """一致性比对入参契约。"""

    field_name: str = Field(
        "主要诊断",
        description="要比对哪一栏（主要诊断 / 其他诊断 / 主要手术）",
    )

    @classmethod
    def supported_fields(cls) -> list[str]:
        return sorted(GROUPS)


class ConsistencyTool(BaseTool):
    """跨来源一致性比对：一致合并来源、冲突并列交人工、单源保留较低置信。"""

    name = "consistency"
    description = (
        "跨来源一致性比对：把结构化来源、病历文书、报告接口三类来源对同一栏位的取值放在一起比。"
        "取值一致则合并来源并提升置信；来源之间结论互斥则把两份取值并列进冲突清单交人工裁定，"
        "不自动择一；只有一处来源有值则标「单源」并保留较低置信，不判为冲突。"
    )
    args_schema = ConsistencyQuery

    def run(self, args: BaseModel, case: CasePackage) -> ToolResult:
        query = ConsistencyQuery.model_validate(args.model_dump() if isinstance(args, BaseModel) else args)
        findings = self.findings(case, query.field_name)
        if findings.state == STATE_NOT_APPLICABLE:
            return ToolResult.absent(
                reason=findings.reason or f"本包里没有可比对的{query.field_name}来源取值",
                consistency_state=findings.state,
                field_name=findings.field_name,
            )
        return ToolResult.filled(
            build_payload(findings),
            consistency_state=findings.state,
            field_name=findings.field_name,
            claims=[claim.to_dict() for claim in findings.claims],
            sibling_claims=[claim.to_dict() for claim in findings.sibling_claims],
            conflicts=list(findings.conflicts),
            merged_sources=list(findings.merged_sources),
            failed_sources=list(findings.failed_sources),
            reason=findings.reason,
        )

    # —— 比对 ——

    def findings(self, case: CasePackage, field_name: str) -> ConsistencyFindings:
        """跑一次跨来源比对，返回结论。"""
        group = GROUPS.get(field_name)
        if group is None:
            raise ExtractionError(
                ErrorCode.TOOL_ELEMENT_UNSUPPORTED,
                "本工具不比对这一栏（工具能力缺口，不是「来源中确无」）",
                tool=self.name,
                field_name=field_name,
                supported=sorted(GROUPS),
            )

        claims: list[Claim] = []
        failures: list[dict[str, Any]] = []
        for plan in group.plans:
            got, failed = self._collect(plan, case, slot="primary")
            claims.extend(got)
            failures.extend(failed)
        for plan in group.report_plans:
            got, failed = self._collect(plan, case, slot="report")
            claims.extend(got)
            failures.extend(failed)
        sibling_claims: list[Claim] = []
        for plan in group.sibling_plans:
            got, failed = self._collect(plan, case, slot="sibling")
            sibling_claims.extend(got)
            failures.extend(failed)

        if not claims and not sibling_claims:
            return ConsistencyFindings(
                state=STATE_NOT_APPLICABLE,
                field_name=field_name,
                failed_sources=failures,
                reason=f"本包里没有可比对的{field_name}来源取值",
            )

        conflicts = self._detect_conflicts(group, claims, sibling_claims)
        merged = self._merge_sources(group, claims)
        state = self._state_of(group, claims, merged, conflicts)
        return ConsistencyFindings(
            state=state,
            field_name=field_name,
            claims=claims,
            sibling_claims=sibling_claims,
            conflicts=conflicts,
            merged_sources=merged,
            failed_sources=failures,
            reason=self._reason_of(state, field_name, claims, merged, conflicts),
        )

    # —— 取材 ——

    def _collect(
        self,
        plan: SourcePlan,
        case: CasePackage,
        *,
        slot: str,
    ) -> tuple[list[Claim], list[dict[str, Any]]]:
        """按来源计划取一处来源的取值；取不动时登记失败，不静默。"""
        from .doc_extract import DocExtractTool
        from .structured_source import StructuredSourceTool

        tool = StructuredSourceTool() if plan.tool == "structured_source" else DocExtractTool()
        try:
            result = tool.invoke(dict(plan.args), case)
        except ExtractionError as err:
            return [], [
                {
                    "source_class": plan.source_class,
                    "source_name": _plan_label(plan),
                    "error_code": err.code.value,
                    "reason": err.message,
                }
            ]

        status = result.analysis_status
        if status is FieldStatus.FAILED:
            return [], [
                {
                    "source_class": plan.source_class,
                    "source_name": _plan_label(plan),
                    "error_code": str(result.metadata.get("error_code") or ""),
                    "reason": str(result.metadata.get("reason") or ""),
                }
            ]
        if status is FieldStatus.ABSENT:
            return [], []

        claims: list[Claim] = []
        for candidate in result.payload:
            if candidate.field_name not in plan.accept or not candidate.value:
                continue
            claims.append(
                Claim(
                    value=str(candidate.value),
                    normalized=normalize_claim(str(candidate.value)),
                    source_class=plan.source_class,
                    source_name=_source_name_of(candidate, plan),
                    evidence=candidate.evidence,
                    confidence=float(candidate.confidence),
                    basis=candidate.basis,
                    slot=slot,
                )
            )
        return claims, []

    # —— 冲突判定 ——

    def _detect_conflicts(
        self,
        group: ConsistencyGroup,
        claims: list[Claim],
        sibling_claims: list[Claim],
    ) -> list[dict[str, Any]]:
        """三类冲突：同栏位跨来源互斥、最终报告与主栏位矛盾、限定词互斥。"""
        conflicts: list[dict[str, Any]] = []
        slot_claims = [c for c in claims if c.slot == "primary"]
        report_claims = [c for c in claims if c.slot == "report"]

        # ① 同栏位跨来源互斥（只对单值栏成立：多值栏不同取值可以同时成立）。
        if group.single_valued:
            clusters = _cluster(slot_claims)
            distinct = [cluster for cluster in clusters.values() if cluster]
            for index, left in enumerate(distinct):
                for right in distinct[index + 1 :]:
                    relation = relate_values(left[0].normalized, right[0].normalized)
                    if relation != "different":
                        continue
                    conflicts.append(
                        _conflict_entry(
                            group.field_name,
                            kind="跨来源取值互斥",
                            left=left,
                            right=right,
                            reason=(
                                f"同一栏位两个来源给出不同结论：「{left[0].value}」"
                                f"（{_instances_text(left)}）与「{right[0].value}」"
                                f"（{_instances_text(right)}）互斥，不得自动择一"
                            ),
                        )
                    )

        # ② 最终报告（病理 / 影像）与主栏位取值矛盾。
        for report in report_claims:
            sibling = _matching_sibling(report, sibling_claims)
            if sibling is None:
                continue
            if not _slot_values_conflict(slot_claims, report):
                continue
            conflicts.append(
                _conflict_entry(
                    group.field_name,
                    kind="最终报告与本栏位矛盾",
                    left=[report],
                    right=[sibling],
                    reason=(
                        f"最终报告结论「{report.value}」（{report.source_name}）"
                        f"支持的是出院诊断里的另一条「{sibling.value}」"
                        f"（{sibling.source_name}），与本栏位取值不一致，"
                        "主次取舍须人工裁定"
                    ),
                )
            )

        # ③ 限定词互斥（开放性 / 闭合性 等），同一部位词根才成立。
        for index, left in enumerate(slot_claims + sibling_claims):
            for right in (slot_claims + sibling_claims)[index + 1 :]:
                if left.instance == right.instance:
                    continue
                hit = qualify_conflict(left.value, right.value)
                if hit is None:
                    continue
                pair, site = hit
                conflicts.append(
                    _conflict_entry(
                        group.field_name,
                        kind="限定词互斥",
                        left=[left],
                        right=[right],
                        reason=(
                            f"「{left.value}」与「{right.value}」的限定词 {pair[0]} / {pair[1]} 互斥"
                            f"（同一部位：{site}），两条不可能同时成立，须人工裁定"
                        ),
                    )
                )
        return conflicts

    # —— 合并来源 ——

    def _merge_sources(self, group: ConsistencyGroup, claims: list[Claim]) -> list[dict[str, Any]]:
        """把同一取值的多个来源合并成一条（来源清单 + 提升后的置信）。"""
        merged: list[dict[str, Any]] = []
        for normalized, cluster in _cluster(claims).items():
            if not cluster:
                continue
            instances = sorted({claim.instance for claim in cluster})
            best = _pick_primary_claim(cluster)
            corroborated = len(instances) >= 2
            confidence = min(
                CORROBORATED_CONFIDENCE_CAP,
                max(claim.confidence for claim in cluster)
                + CONFIDENCE_STEP * (len(instances) - 1),
            )
            if not corroborated:
                confidence = min(SINGLE_SOURCE_CONFIDENCE_CAP, confidence)
            merged.append(
                {
                    "field_name": group.field_name,
                    "value": best.value,
                    "normalized": normalized,
                    "source_count": len(instances),
                    "sources": [
                        {
                            "source_class": claim.source_class,
                            "source_name": claim.source_name,
                            "locator": claim.evidence.locator() if claim.evidence else "",
                            "quote": claim.evidence.quote if claim.evidence else "",
                        }
                        for claim in cluster
                    ],
                    "corroborated": corroborated,
                    "confidence": round(confidence, 4),
                    "slot": best.slot,
                }
            )
        merged.sort(key=lambda item: (-item["source_count"], item["normalized"]))
        return merged

    # —— 结论 ——

    @staticmethod
    def _state_of(
        group: ConsistencyGroup,
        claims: list[Claim],
        merged: list[dict[str, Any]],
        conflicts: list[dict[str, Any]],
    ) -> str:
        if conflicts:
            return STATE_CONFLICT
        if not claims:
            return STATE_NOT_APPLICABLE
        if any(item["corroborated"] for item in merged):
            return STATE_CONSISTENT
        return STATE_SINGLE_SOURCE

    @staticmethod
    def _reason_of(
        state: str,
        field_name: str,
        claims: list[Claim],
        merged: list[dict[str, Any]],
        conflicts: list[dict[str, Any]],
    ) -> str:
        if state == STATE_CONFLICT:
            kinds = "、".join(sorted({str(c.get("kind")) for c in conflicts}))
            return f"{field_name} 存在跨来源冲突（{kinds}），取值并列待人工裁定，工具不自动择一"
        if state == STATE_CONSISTENT:
            best = next(item for item in merged if item["corroborated"])
            names = "、".join(sorted({s["source_name"] for s in best["sources"]}))
            return f"{field_name} 多处来源取值一致（{names}），已合并来源"
        if state == STATE_SINGLE_SOURCE:
            return f"{field_name} 只有一处来源有值，无旁证，保留较低置信（不判为冲突）"
        return f"本包里没有可比对的{field_name}来源取值"


# —— 模块级判定 ——


def normalize_claim(value: str) -> str:
    """取值归一：去空白、剥掉尾部 ICD 编码括注。

    括注里的临床限定（``（穿孔性）`` / ``（低危）``）**保留** —— 那是结论的一部分，
    剥掉会把「急性化脓性阑尾炎」与「急性化脓性阑尾炎（穿孔性）」当成两个结论。

    实现委托给 ``models.normalize_conclusion``：守门唯一性规则（``guard/rules.py``）
    与本模块必须用**同一套**归一口径 —— 两处各写一份，迟早分叉成
    「一处说一致、一处说冲突」。
    """
    return normalize_conclusion(value)


def relate_values(left: str, right: str) -> str:
    """两个取值的关系：equal（同值）/ refinement（同结论不同颗粒度）/ different（互斥）。"""
    if not left or not right:
        return "different"
    if left == right:
        return "equal"
    if left in right or right in left:
        return "refinement"
    return "different"


def qualify_conflict(left: str, right: str) -> Optional[tuple[tuple[str, str], str]]:
    """两条取值的限定词是否互斥（互斥且同一部位词根时才算矛盾）。"""
    left_text = normalize_claim(left)
    right_text = normalize_claim(right)
    for pair in EXCLUSIVE_QUALIFIERS:
        first, second = pair
        hit_left = first in left_text
        hit_right = second in right_text
        if not (hit_left and hit_right):
            continue
        site = _shared_site(left_text, right_text)
        if site is None:
            continue
        return pair, site
    return None


def build_payload(findings: ConsistencyFindings) -> list[FieldCandidate]:
    """把比对结论落成字段候选。

    冲突状态下**不产出候选值** —— 两份取值并列放在冲突清单里，工具不替人择一。
    """
    if findings.state == STATE_CONFLICT:
        return []
    payload: list[FieldCandidate] = []
    for item in findings.merged_sources:
        source = item["sources"][0] if item["sources"] else {}
        evidence = _evidence_of(findings, item)
        if item["corroborated"]:
            names = "、".join(sorted({str(s["source_name"]) for s in item["sources"]}))
            note = f"跨来源一致：{item['source_count']} 处来源取值相同（{names}），已合并来源"
        else:
            names = "、".join(sorted({str(s["source_name"]) for s in item["sources"]}))
            note = f"单源：仅 {item['source_count']} 处来源有值（{names}），无旁证，保留较低置信"
        payload.append(
            FieldCandidate(
                field_name=findings.field_name,
                value=item["value"],
                status=FieldStatus.FILLED,
                evidence=evidence,
                basis=BASIS_CONSISTENCY,
                basis_kind="明文",
                confidence=float(item["confidence"]),
                source_tool="consistency",
                note=note,
            )
        )
    return payload


def mark_consistency(
    candidates: list[FieldCandidate],
    findings: ConsistencyFindings,
) -> tuple[list[FieldCandidate], list[dict[str, Any]]]:
    """把比对结论落到已有候选上（编排层用）。

    - **一致**：置信按合并后的取值上浮，备注写明几处来源一致；
    - **冲突**：该栏候选标 ``needs_adjudication``，值与出处都不动 ——
      工具不替编码员择一；
    - **单源**：置信压到单源上限，备注写明只有一处来源、无旁证。
    """
    if findings.state == STATE_NOT_APPLICABLE:
        return candidates, []

    merged_by_value = {item["normalized"]: item for item in findings.merged_sources}
    marked: list[FieldCandidate] = []
    for candidate in candidates:
        if candidate.field_name != findings.field_name:
            marked.append(candidate)
            continue
        normalized = normalize_claim(candidate.value or "")
        item = merged_by_value.get(normalized)
        if findings.state == STATE_CONFLICT:
            summary = (
                f"跨来源冲突待人工裁定：{findings.reason}"
                f"（依据 {SOURCE_SPEC_SETTLEMENT} §3 填报硬规则第 4 条与 §4）"
            )
            marked.append(
                replace(
                    candidate,
                    needs_adjudication=True,
                    note=f"{candidate.note}；{summary}" if candidate.note else summary,
                )
            )
            continue
        if item is None:
            marked.append(candidate)
            continue
        note = candidate.note
        if item["corroborated"]:
            names = "、".join(sorted({str(s["source_name"]) for s in item["sources"]}))
            extra = f"跨来源一致：{item['source_count']} 处来源取值相同（{names}）"
            confidence = float(item["confidence"])
        else:
            names = "、".join(sorted({str(s["source_name"]) for s in item["sources"]}))
            extra = f"单源：仅 {item['source_count']} 处来源有值（{names}），无旁证"
            confidence = min(SINGLE_SOURCE_CONFIDENCE_CAP, float(item["confidence"]))
        marked.append(
            replace(
                candidate,
                confidence=confidence,
                note=f"{note}；{extra}" if note else extra,
            )
        )
    return marked, list(findings.conflicts)


# —— 内部工具 ——


def _cluster(claims: list[Claim]) -> dict[str, list[Claim]]:
    """按归一取值聚类（同一取值的多个来源落在一处）。"""
    clusters: dict[str, list[Claim]] = {}
    for claim in claims:
        clusters.setdefault(claim.normalized, []).append(claim)
    return clusters


def _pick_primary_claim(cluster: list[Claim]) -> Claim:
    """挑一个「代表取值」。

    优先取**不带 ICD 编码后缀**的那条（首页「诊断名称」栏填名称，编码归
    「诊断代码」栏）；同名同码时取更具体的那条（同结论不同颗粒度取细的）；
    再同则取置信高的。
    """
    def sort_key(claim: Claim) -> tuple[int, int, float]:
        no_code = 1 if claim.value == claim.normalized else 0
        return (no_code, len(claim.normalized), claim.confidence)

    return max(cluster, key=sort_key)


def _plan_label(plan: SourcePlan) -> str:
    """来源计划的可读标签（失败登记用）。"""
    if plan.tool == "structured_source":
        return f"结构化来源·{plan.args.get('kind', '')}"
    return f"{plan.args.get('doc_type', '')}·{plan.args.get('field_name', '')}"


def _source_name_of(candidate: FieldCandidate, plan: SourcePlan) -> str:
    """来源实例名：优先用出处的文档标识，其次用来源计划标签。"""
    if candidate.evidence is not None and candidate.evidence.doc_id:
        return candidate.evidence.doc_id
    return _plan_label(plan)


def _evidence_of(findings: ConsistencyFindings, item: dict[str, Any]) -> Optional[Evidence]:
    """从比对结论里取一条出处锚点（合并后的主出处）。"""
    for claim in findings.claims:
        if claim.normalized == item["normalized"] and claim.evidence is not None:
            return claim.evidence
    return None


def _instances_text(cluster: list[Claim]) -> str:
    """一组来源的可读描述。"""
    return "、".join(sorted({f"{claim.source_class}·{claim.source_name}" for claim in cluster}))


def _display_value(claim: Claim) -> str:
    """给人看的取值：剥掉尾部 ICD 编码（编码归「诊断代码」栏，不进名称栏）。"""
    return CODE_SUFFIX_RE.sub("", cell_text(claim.value)).strip()


def _matching_sibling(report: Claim, sibling_claims: list[Claim]) -> Optional[Claim]:
    """最终报告结论支持的是哪条兄弟诊断（取第一条同结论的）。

    同一条出院诊断往往同时出现在结构化来源与出院记录里 —— 那是**同一个
    事实的两处落法**，不是两条兄弟诊断，因此只记一次冲突。
    """
    for sibling in sibling_claims:
        if relate_values(report.normalized, sibling.normalized) != "different":
            return sibling
    return None


def _slot_values_conflict(slot_claims: list[Claim], report: Claim) -> bool:
    """最终报告与本栏位取值是否真的矛盾（细化关系不算矛盾）。"""
    for claim in slot_claims:
        if relate_values(claim.normalized, report.normalized) != "different":
            return False
    return bool(slot_claims)


def _conflict_entry(
    field_name: str,
    *,
    kind: str,
    left: list[Claim],
    right: list[Claim],
    reason: str,
) -> dict[str, Any]:
    """一条冲突记录：两份取值、各自出处、依据与处置口径。"""
    return {
        "field_name": field_name,
        "kind": kind,
        "values": [
            {
                "value": _display_value(claim),
                "source_class": claim.source_class,
                "source_name": claim.source_name,
                "locator": claim.evidence.locator() if claim.evidence else "",
                "quote": claim.evidence.quote if claim.evidence else "",
            }
            for claim in left + right
        ],
        "basis": BASIS_CONSISTENCY,
        "resolution": "两份取值并列，交人工裁定（本工具不自动择一、不改任何一边的取值）",
        "reason": reason,
        "needs_adjudication": True,
    }


def _shared_site(left: str, right: str) -> Optional[str]:
    """两条取值共同的部位词根（限定词互斥须同部位才成立）。"""
    for root in SITE_ROOTS:
        if root in left and root in right:
            return root
    return None


__all__ = [
    "BASIS_CONSISTENCY",
    "CONFIDENCE_STEP",
    "CORROBORATED_CONFIDENCE_CAP",
    "EXCLUSIVE_QUALIFIERS",
    "GROUPS",
    "SINGLE_SOURCE_CONFIDENCE_CAP",
    "SITE_ROOTS",
    "SOURCE_CLASS_DOCUMENT",
    "SOURCE_CLASS_REPORT",
    "SOURCE_CLASS_STRUCTURED",
    "STATE_CONFLICT",
    "STATE_CONSISTENT",
    "STATE_NOT_APPLICABLE",
    "STATE_SINGLE_SOURCE",
    "Claim",
    "ConsistencyFindings",
    "ConsistencyGroup",
    "ConsistencyQuery",
    "ConsistencyTool",
    "SourcePlan",
    "build_payload",
    "mark_consistency",
    "normalize_claim",
    "qualify_conflict",
    "relate_values",
]
