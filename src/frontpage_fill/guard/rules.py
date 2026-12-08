"""守门规则引擎：规则对象 + 按序执行的引擎 + R2 / R3 / R4 三条规则。

为什么守门要用确定性算子，而不是再调一次模型：同一份首页、同一份规则，
答案必须每次一样。模型给的是**候选**，守门判的是**能不能过**，两件事分开，
责任才落得下去 —— 编码员看到「主要诊断有两个不同取值」，就知道要去改哪一栏；
看到「规则不通过」，就知道是填报不合规，不是机器抽风。

本文件落地的三条规则都来自官方填写规范，不含任何经验判断：

===========  ==========================================  ==============================
规则号        规则                                        判定算子
===========  ==========================================  ==============================
R2           主要诊断唯一                                ``count(主要诊断) == 1``
R3           手术操作非空时主手术唯一                    ``count(手术操作)>0 → count(主手术)==1``
R4           离院方式 2/3 联动拟接收机构                ``离院方式 ∈ {2,3} → 拟接收机构名称 ∧ 代码 非空``
===========  ==========================================  ==============================

依据出处（**不凭印象写**，逐条落在文件 + 文号 + 条款 + 原文摘录上）：

- 主依据：``domain/dictionaries/医保结算清单字段规范.md`` §3 填报硬规则第 4 条 ——
  「质控硬校验（DIP 试点通用）：主诊断有且只有一个，否则校验不通过；手术操作不为空时
  主手术操作有且只有一个；离院方式为 2 或 3 时拟接收机构名称、代码必有值。」
- 旁证（带文号）：``domain/groupers/CHS-DRG分组逻辑.md`` 医保办发〔2019〕36号 ——
  同一条硬校验的复述，并给出「2 或 3（转院 / 转社区）」的代码含义。
- 案例旁证：``domain/cases/settlement_qc_cases.json`` 的 qc-001 / qc-002 / qc-003，
  三条正是本轮三条规则的官方负例。

**没有依据的判断不进硬规则**：``Rule.basis_kind`` 为「经验推断」的规则，其结论
进报告的 ``advisories``（待确认清单），只提示、不拦提交。

**失败不等于空值**：字段态为 ``failed``（取材失败）时，规则结论是
``indeterminate``（判不了），而不是「这条填了空的」。把一次可见的故障写成
「来源中本来就没有」，等于把故障从台账里抹掉 —— 这条纪律与
``models.FieldStatus`` 的三态守卫是同一条。
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Optional, Sequence

from ..models import FieldCandidate, FieldStatus, normalize_conclusion

# —— 依据来源（文件路径与本项目 domain/ 资产一一对应）——

SOURCE_SETTLEMENT_FIELDS = "domain/dictionaries/医保结算清单字段规范.md"
SOURCE_CHS_DRG = "domain/groupers/CHS-DRG分组逻辑.md"
SOURCE_QC_CASES = "domain/cases/settlement_qc_cases.json"

# 结算清单字段规范本身没有独立文号（它是《医疗保障基金结算清单填写规范》的
# 字段摘录），因此主依据的文号栏如实写「无独立文号」并注明出处，
# 不编一个文号上去。文号可查的那条放在旁证里。
DOC_NUMBER_SETTLEMENT = "无独立文号（国家医保局《医疗保障基金结算清单填写规范》字段摘录）"
DOC_NUMBER_CHS_DRG = "医保办发〔2019〕36号"


# —— 字段名（首页栏目名）——

FIELD_MAIN_DIAGNOSIS = "主要诊断"
FIELD_MAIN_OPERATION = "主要手术"
FIELD_OTHER_OPERATION = "其他手术"
FIELD_OPERATION = "手术及操作"
FIELD_DISCHARGE_METHOD = "离院方式"

# 手术栏目在院内导出表与官方案例集里叫法不一：病案首页叫「主要手术」，
# 结算清单与案例集叫「主要手术操作」。守门按并集认，取到哪一列都算。
MAIN_OPERATION_FIELDS = ("主要手术", "主要手术操作")
OTHER_OPERATION_FIELDS = ("其他手术", "其他手术操作")

# 拟接收机构：院内首页模板表列名不完全一致，取别名并集。
RECEIVING_ORG_NAME_FIELDS = ("拟接收机构名称", "拟接收医疗机构名称", "接收机构名称")
RECEIVING_ORG_CODE_FIELDS = ("拟接收机构代码", "拟接收医疗机构代码", "接收机构代码")

# 离院方式代码 → 文本。仅收录有依据的两条（医保办发〔2019〕36号：2 转院 / 3 转社区），
# 其余代码（1 医嘱离院 / 5 死亡 等）只按数字处理，不做文本反推。
DISCHARGE_CODE_LABELS = {
    "2": "转院",
    "3": "转社区",
}
DISCHARGE_TEXT_TO_CODE = {
    "转院": "2",
    "转入其他医疗机构": "2",
    "转社区": "3",
}


class RuleStatus(str, Enum):
    """一条规则的结论。

    四态而不是两态，是因为「判不了」与「没违反」必须分开：把判不了的规则
    记成通过，等于把不确定当成确定。
    """

    PASS = "pass"  # 规则满足
    VIOLATION = "violation"  # 违规（带依据与违规说明）
    INDETERMINATE = "indeterminate"  # 判不了（字段取材失败 / 取值有歧义）
    NOT_APPLICABLE = "not_applicable"  # 条件不成立，规则不触发

    def __str__(self) -> str:  # pragma: no cover - 展示用
        return self.value


@dataclass(frozen=True)
class RuleBasis:
    """规则依据：文件 + 文号 + 条款 + 原文摘录。

    ``location()`` 给出人可读的定位串，界面上「依据」一栏直接用它；
    测试断言条款号出现在其中，防止依据被改成一句空话。

    ``quote_kind`` 如实标出摘录性质，两种取值：

    - ``原文摘录`` —— 逐字引自规范原文，可直接当作出处引用；
    - ``要点转述`` —— 语料未收录该规范原文时，按条款把要点转述一遍，
      **不是**原文。此时界面与报告必须显示这一标记，不能让人误以为是原文。

    两者混同就是编造依据，因此这个字段是显式的、可机检的。
    """

    source_file: str
    clause: str
    quote: str
    doc_number: str = ""
    #: 摘录性质：``原文摘录`` | ``要点转述``。
    quote_kind: str = "原文摘录"

    def location(self) -> str:
        parts = [self.source_file]
        if self.doc_number:
            parts.append(f"（{self.doc_number}）")
        parts.append(self.clause)
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "doc_number": self.doc_number,
            "clause": self.clause,
            "quote": self.quote,
            "quote_kind": self.quote_kind,
            "location": self.location(),
        }


@dataclass(frozen=True)
class RuleOutcome:
    """单条规则的结论。"""

    rule_id: str
    status: RuleStatus
    message: str
    context: dict[str, Any] = field(default_factory=dict)
    #: 本条规则产出的**逐条违规**（每条带自己的依据原文）。
    #: 为空时由引擎按规则级依据合成一条违规；非空时引擎直接采用这些违规 ——
    #: 一条规则里不同的发现依据不同（例如编码三层校验：结构层依据 §1/§2，
    #: 业务层依据具体案例条目），合成一条就丢了「哪条发现靠哪条依据」。
    violations: tuple[Violation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "status": self.status.value,
            "message": self.message,
            "context": dict(self.context),
            "violations": [item.to_dict() for item in self.violations],
        }


@dataclass(frozen=True)
class Violation:
    """一条违规：说了哪里不对、依据哪一条、依据原文是什么。"""

    rule_id: str
    title: str
    message: str
    basis: RuleBasis
    corroborating: tuple[RuleBasis, ...] = ()
    context: dict[str, Any] = field(default_factory=dict)

    def basis_text(self) -> str:
        """人可读依据串：主依据 + 旁证。"""
        text = self.basis.location()
        if self.corroborating:
            text += "；旁证：" + "；".join(item.location() for item in self.corroborating)
        return text

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "message": self.message,
            "basis": self.basis.to_dict(),
            "corroborating": [item.to_dict() for item in self.corroborating],
            "basis_text": self.basis_text(),
            "context": dict(self.context),
        }


@dataclass
class GuardReport:
    """守门报告：违规列表 + 逐条规则结论。

    ``violations`` 是**会拦下提交**的硬违规；``advisories`` 是经验推断规则的结论
    （待确认清单），只提示不拦；``outcomes`` 保留每条规则的原始结论，
    包括判不了的那些。
    """

    outcomes: list[RuleOutcome] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)
    advisories: list[Violation] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """无硬违规即通过。判不了不算通过也不算违规，单独看 ``outcomes``。"""
        return not self.violations

    @property
    def indeterminate(self) -> list[RuleOutcome]:
        return [item for item in self.outcomes if item.status is RuleStatus.INDETERMINATE]

    def outcome_of(self, rule_id: str) -> Optional[RuleOutcome]:
        for item in self.outcomes:
            if item.rule_id == rule_id:
                return item
        return None

    def violations_of(self, rule_id: str) -> list[Violation]:
        return [item for item in self.violations if item.rule_id == rule_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "violations": [item.to_dict() for item in self.violations],
            "advisories": [item.to_dict() for item in self.advisories],
            "outcomes": [item.to_dict() for item in self.outcomes],
            "indeterminate_rule_ids": [item.rule_id for item in self.indeterminate],
        }


@dataclass
class FieldSnapshot:
    """守门输入：字段名 → 该字段的候选列表。

    守门看的不是「最终值表」，而是**候选集**：同一栏可能从结构化来源和文书
    各拿到一个值，两个值不一致时规则判不了 —— 不自动择一，也不静默取其一。

    字段终态按失败优先解：任一候选 failed → 该字段 failed；否则有 filled →
    filled；否则 absent。三态的优先级与 ``models.FieldStatus`` 的守卫一致。
    """

    fields: dict[str, list[FieldCandidate]] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_candidates(
        cls,
        candidates: Iterable[FieldCandidate],
        *,
        context: Optional[dict[str, Any]] = None,
    ) -> "FieldSnapshot":
        snapshot = cls(context=dict(context or {}))
        for candidate in candidates:
            snapshot.fields.setdefault(candidate.field_name, []).append(candidate)
        return snapshot

    def candidates(self, field_name: str) -> list[FieldCandidate]:
        return list(self.fields.get(field_name, []))

    def values(self, field_name: str) -> list[str]:
        """该字段 filled 且非空的不同取值（保持出现顺序）。"""
        seen: list[str] = []
        for candidate in self.candidates(field_name):
            if candidate.status is not FieldStatus.FILLED:
                continue
            value = (candidate.value or "").strip()
            if not value or value in seen:
                continue
            seen.append(value)
        return seen

    def status(self, field_name: str) -> Optional[FieldStatus]:
        """字段终态：失败优先，其次 filled，最后 absent。"""
        candidates = self.candidates(field_name)
        if not candidates:
            return None
        statuses = {candidate.status for candidate in candidates}
        if FieldStatus.FAILED in statuses:
            return FieldStatus.FAILED
        if FieldStatus.FILLED in statuses:
            return FieldStatus.FILLED
        return FieldStatus.ABSENT

    def failed(self, field_name: str) -> bool:
        return self.status(field_name) is FieldStatus.FAILED

    def absent(self, field_name: str) -> bool:
        return self.status(field_name) is FieldStatus.ABSENT

    def first_value(self, *field_names: str) -> tuple[str, str]:
        """按字段名顺序取第一个非空取值，返回 ``(值, 命中的字段名)``。"""
        for name in field_names:
            values = self.values(name)
            if values:
                return values[0], name
        return "", ""

    def values_of(self, *field_names: str) -> list[str]:
        """多个字段名合起来取不同取值（保持字段顺序与出现顺序）。"""
        seen: list[str] = []
        for name in field_names:
            for value in self.values(name):
                if value not in seen:
                    seen.append(value)
        return seen

    def status_of(self, *field_names: str) -> Optional[FieldStatus]:
        """多个字段名合并后的终态：失败优先，其次 filled，最后 absent。"""
        present = [status for status in (self.status(name) for name in field_names) if status]
        if not present:
            return None
        if FieldStatus.FAILED in present:
            return FieldStatus.FAILED
        if FieldStatus.FILLED in present:
            return FieldStatus.FILLED
        return FieldStatus.ABSENT

    def conclusions_of(self, *field_names: str) -> list[str]:
        """多个字段名合起来取**互不相同的结论**（按归一口径去重）。

        与 ``values_of`` 的差别只有一处，但这一处很要紧：结构化来源常把编码
        挂在结论后面（「急性化脓性阑尾炎（穿孔性）（K35.9）」），文书只给结论
        （「急性化脓性阑尾炎（穿孔性）」）—— 两者是**同一个结论的两种写法**。
        按原文去重会把它们当成两个取值，「主要诊断唯一」这类规则便会把一份
        填得对的首页误判成「有两个主要诊断」。

        归一口径与跨来源一致性比对（``tools/consistency.py``）共用
        ``models.normalize_conclusion`` —— 两处必须一致。
        """
        seen: set[str] = set()
        values: list[str] = []
        for name in field_names:
            for candidate in self.candidates(name):
                if candidate.status is not FieldStatus.FILLED:
                    continue
                raw = (candidate.value or "").strip()
                if not raw:
                    continue
                key = normalize_conclusion(raw)
                if key in seen:
                    continue
                seen.add(key)
                values.append(raw)
        return values


class BaseRule(abc.ABC):
    """守门规则基类。

    子类给出规则号、标题、依据、判定算子，并实现 ``evaluate``。
    ``basis_kind`` 决定结论去向：「明文」进硬违规，「经验推断」进待确认清单。
    """

    rule_id: str = ""
    title: str = ""
    basis: RuleBasis
    corroborating: tuple[RuleBasis, ...] = ()
    operator: str = ""
    basis_kind: str = "明文"  # 明文 | 经验推断
    needs_model: bool = False  # 是否需模型辅助（R6 / R7 / R10 一类）

    @abc.abstractmethod
    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        """判定一条规则，返回结论。"""

    def evaluate_with_advisories(
        self, snapshot: FieldSnapshot
    ) -> tuple[RuleOutcome, list[Violation]]:
        """判定一条规则，额外返回**待确认清单**（advisories）。

        默认没有待确认项。规则级 ``basis_kind`` 为「经验推断」时，引擎把违规
        挪进待确认清单；但有些规则是**部分**结论有依据、部分没有（例如业务
        校验规则表里 ``basis_kind=经验推断`` 的条目）—— 这类规则需要自己把
        「有依据的结论」与「没依据的结论」分开返回：有依据的照常拦提交，
        没依据的只提示。

        返回的 ``advisories`` 由引擎统一并进 ``GuardReport.advisories``。
        """
        return self.evaluate(snapshot), []

    # —— 构造辅助 ——

    def _outcome(
        self,
        status: RuleStatus,
        message: str,
        **context: Any,
    ) -> RuleOutcome:
        return RuleOutcome(rule_id=self.rule_id, status=status, message=message, context=context)

    def _violation(self, message: str, **context: Any) -> Violation:
        return Violation(
            rule_id=self.rule_id,
            title=self.title,
            message=message,
            basis=self.basis,
            corroborating=self.corroborating,
            context=context,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "operator": self.operator,
            "basis_kind": self.basis_kind,
            "needs_model": self.needs_model,
            "basis": self.basis.to_dict(),
            "corroborating": [item.to_dict() for item in self.corroborating],
        }


class GuardEngine:
    """规则引擎：规则按序执行，输出违规列表。

    顺序即优先级：先查唯一性（R2 / R3），再查联动（R4）。一条违规也不代表
    后面不查 —— 编码员一次看到全部不合规点，比修一个报一次省事。
    """

    def __init__(self, rules: Optional[Sequence[BaseRule]] = None) -> None:
        self.rules: list[BaseRule] = list(rules) if rules is not None else default_rules()

    def evaluate(self, snapshot: FieldSnapshot) -> GuardReport:
        """按序执行全部规则，返回报告。"""
        report = GuardReport()
        for rule in self.rules:
            outcome, advisories = rule.evaluate_with_advisories(snapshot)
            report.outcomes.append(outcome)
            if outcome.status is RuleStatus.VIOLATION:
                if outcome.violations:
                    # 规则自带逐条违规（每条带自己的依据原文）。
                    if rule.basis_kind == "明文":
                        report.violations.extend(outcome.violations)
                    else:
                        report.advisories.extend(outcome.violations)
                else:
                    violation = rule._violation(outcome.message, **outcome.context)
                    if rule.basis_kind == "明文":
                        report.violations.append(violation)
                    else:
                        # 经验推断：只进待确认清单，不拦提交。
                        report.advisories.append(violation)
            report.advisories.extend(advisories)
        return report

    def evaluate_candidates(
        self,
        candidates: Iterable[FieldCandidate],
        *,
        context: Optional[dict[str, Any]] = None,
    ) -> GuardReport:
        """便捷入口：直接给候选列表。"""
        return self.evaluate(FieldSnapshot.from_candidates(candidates, context=context))

    def rule_ids(self) -> list[str]:
        return [rule.rule_id for rule in self.rules]


# —— R2：主要诊断唯一 ——

R2_BASIS = RuleBasis(
    source_file=SOURCE_SETTLEMENT_FIELDS,
    clause="§3 填报硬规则第 4 条",
    quote=(
        "质控硬校验（DIP 试点通用）：主诊断有且只有一个，否则校验不通过；"
        "手术操作不为空时主手术操作有且只有一个；"
        "离院方式为 2 或 3 时拟接收机构名称、代码必有值。"
    ),
    doc_number=DOC_NUMBER_SETTLEMENT,
)

R2_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_CHS_DRG,
        clause="结算清单质控硬校验条目",
        quote="主诊断有且只有一个；手术操作不为空时主手术操作有且只有一个。",
        doc_number=DOC_NUMBER_CHS_DRG,
    ),
    RuleBasis(
        source_file=SOURCE_QC_CASES,
        clause="qc-001",
        quote="主诊断有且只有一个，否则校验不通过。",
        doc_number="—（案例集依据栏：结算清单质控硬校验 §4）",
    ),
)


class MainDiagnosisUniqueRule(BaseRule):
    """R2：主要诊断有且只有一个。

    判定算子 ``count(主要诊断) == 1``。计数按**不同取值**算，不按候选条数算：
    结构化来源与出院记录给出同一个诊断名时，是两条证据、一个取值，不算两条
    主要诊断。取值不同则是真冲突，规则拦下，冲突交人工（不自动择一）。
    """

    rule_id = "R2"
    title = "主要诊断唯一"
    operator = "count(主要诊断) == 1"
    basis = R2_BASIS
    corroborating = R2_CORROBORATING

    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        status = snapshot.status(FIELD_MAIN_DIAGNOSIS)
        if status is FieldStatus.FAILED:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "主要诊断取材失败，无法判定唯一性；失败不按空值处理，须先修取材。",
                field=FIELD_MAIN_DIAGNOSIS,
                field_status=status.value,
            )

        values = snapshot.conclusions_of(FIELD_MAIN_DIAGNOSIS)
        count = len(values)
        if count == 1:
            return self._outcome(
                RuleStatus.PASS,
                f"主要诊断唯一：{values[0]}",
                field=FIELD_MAIN_DIAGNOSIS,
                count=count,
                values=values,
            )
        if count == 0:
            reason = (
                "来源中确无主要诊断"
                if status is FieldStatus.ABSENT
                else "主要诊断为空"
            )
            return self._outcome(
                RuleStatus.VIOLATION,
                f"主要诊断为空（{reason}）：规则要求主要诊断有且只有一个，当前 0 个。",
                field=FIELD_MAIN_DIAGNOSIS,
                count=count,
                field_status=(status.value if status else "missing"),
            )
        return self._outcome(
            RuleStatus.VIOLATION,
            f"存在 {count} 个不同的主要诊断取值：{'、'.join(values)}；"
            "规则要求有且只有一个，须由编码员裁定后保留一个。",
            field=FIELD_MAIN_DIAGNOSIS,
            count=count,
            values=values,
        )


# —— R3：手术操作非空时主手术唯一 ——

R3_BASIS = RuleBasis(
    source_file=SOURCE_SETTLEMENT_FIELDS,
    clause="§3 填报硬规则第 4 条",
    quote=(
        "质控硬校验（DIP 试点通用）：……手术操作不为空时主手术操作有且只有一个；……"
    ),
    doc_number=DOC_NUMBER_SETTLEMENT,
)

R3_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_CHS_DRG,
        clause="结算清单质控硬校验条目",
        quote="手术操作不为空时主手术操作有且只有一个。",
        doc_number=DOC_NUMBER_CHS_DRG,
    ),
    RuleBasis(
        source_file=SOURCE_QC_CASES,
        clause="qc-002",
        quote="手术操作不为空时主手术操作有且只有一个。",
        doc_number="—（案例集依据栏：结算清单质控硬校验 §4）",
    ),
)


class MainOperationUniqueRule(BaseRule):
    """R3：手术操作不为空时，主手术操作有且只有一个。

    判定算子 ``count(手术操作)>0 → count(主手术)==1``。前件不成立（本次住院
    没有手术操作）时规则不触发，记 ``not_applicable`` 而不是「通过」——
    「没做手术」和「做了手术但填对了」不是一回事。

    前件只靠「有主手术」就能成立：主手术存在 ⟹ 手术操作存在。因此只要主手术
    取到值，就不必依赖其他手术来源是否取材成功就能判 R3。
    """

    rule_id = "R3"
    title = "手术操作非空时主手术唯一"
    operator = "count(手术操作)>0 → count(主手术)==1"
    basis = R3_BASIS
    corroborating = R3_CORROBORATING

    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        main_status = snapshot.status_of(*MAIN_OPERATION_FIELDS)
        if main_status is FieldStatus.FAILED:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "主要手术取材失败，无法判定主手术唯一性；失败不按空值处理。",
                field=FIELD_MAIN_OPERATION,
                field_status=main_status.value,
            )

        main_values = snapshot.conclusions_of(*MAIN_OPERATION_FIELDS)
        if main_values:
            count = len(main_values)
            if count == 1:
                return self._outcome(
                    RuleStatus.PASS,
                    f"有手术操作，主手术唯一：{main_values[0]}",
                    field=FIELD_MAIN_OPERATION,
                    count=count,
                    values=main_values,
                )
            return self._outcome(
                RuleStatus.VIOLATION,
                f"存在 {count} 个不同的主要手术取值：{'、'.join(main_values)}；"
                "规则要求有且只有一个。",
                field=FIELD_MAIN_OPERATION,
                count=count,
                values=main_values,
            )

        # 主手术为空：看是否存在其他手术操作，前件是否成立。
        other_values: list[str] = []
        other_failed = False
        for name in (*OTHER_OPERATION_FIELDS, FIELD_OPERATION):
            if snapshot.failed(name):
                other_failed = True
                continue
            for value in snapshot.values(name):
                if value not in other_values:
                    other_values.append(value)

        if other_failed:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "手术操作来源取材失败，无法确定「手术操作不为空」这一前件是否成立。",
                fields=list((*OTHER_OPERATION_FIELDS, FIELD_OPERATION)),
            )

        if not other_values:
            return self._outcome(
                RuleStatus.NOT_APPLICABLE,
                "本次住院无手术操作，规则前件不成立。",
                count=0,
            )

        return self._outcome(
            RuleStatus.VIOLATION,
            f"有 {len(other_values)} 项手术操作但未指定主要手术；"
            "规则要求手术操作不为空时主手术操作有且只有一个。",
            field=FIELD_MAIN_OPERATION,
            count=0,
            operation_count=len(other_values),
            operations=other_values,
        )


# —— R4：离院方式 2/3 联动拟接收机构 ——

R4_BASIS = RuleBasis(
    source_file=SOURCE_SETTLEMENT_FIELDS,
    clause="§3 填报硬规则第 4 条 + §2 住院诊疗信息关键字段",
    quote=(
        "质控硬校验（DIP 试点通用）：……离院方式为 2 或 3 时拟接收机构名称、代码必有值。／"
        "离院方式（2/3 时须填拟接收机构名称与代码）。"
    ),
    doc_number=DOC_NUMBER_SETTLEMENT,
)

R4_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_CHS_DRG,
        clause="结算清单质控硬校验条目",
        quote="离院方式为 2 或 3（转院/转社区）时拟接收机构名称与代码必有值。",
        doc_number=DOC_NUMBER_CHS_DRG,
    ),
    RuleBasis(
        source_file=SOURCE_QC_CASES,
        clause="qc-003",
        quote="离院方式为 2（转院）时拟接收机构名称与代码必有值。",
        doc_number="—（案例集依据栏：结算清单质控硬校验 §4）",
    ),
)


def resolve_discharge_code(value: str) -> tuple[str, bool]:
    """把离院方式取值解析成 2/3 代码，返回 ``(代码, 是否解析成功)``。

    解析口径只认有依据的两条：值以数字开头直接取该数字；否则按
    医保办发〔2019〕36号 的「转院 = 2、转社区 = 3」映射文本。解析不出来就
    返回未解析，由规则判「判不了」——不猜，也不静默按「不触发」处理。
    """
    text = (value or "").strip()
    if not text:
        return "", False
    head = text.split()[0] if text.split() else ""
    if head and head[0].isdigit():
        return head[0], True
    for label, code in DISCHARGE_TEXT_TO_CODE.items():
        if label in text:
            return code, True
    return "", False


class DischargeMethodLinkRule(BaseRule):
    """R4：离院方式为 2 或 3 时，拟接收机构名称与代码必有值。

    判定算子 ``离院方式 ∈ {2,3} → 拟接收机构名称 ∧ 拟接收机构代码 非空``。

    三态纪律在这里最容易出错，因此分开处理：

    - 离院方式取到 2 / 3 —— 查两个拟接收机构字段，缺一即违规；
    - 离院方式取到别的代码 —— 条件不成立，记通过；
    - 离院方式取材失败 —— 判不了，不当成「没转院」；
    - 离院方式有多个不同取值 —— 判不了，不自动择一。
    """

    rule_id = "R4"
    title = "离院方式 2/3 联动拟接收机构"
    operator = "离院方式 ∈ {2,3} → 拟接收机构名称 ∧ 拟接收机构代码 非空"
    basis = R4_BASIS
    corroborating = R4_CORROBORATING

    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        status = snapshot.status(FIELD_DISCHARGE_METHOD)
        if status is FieldStatus.FAILED:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "离院方式取材失败，无法判断是否触发 2/3 联动；失败不按空值处理。",
                field=FIELD_DISCHARGE_METHOD,
                field_status=status.value,
            )

        values = snapshot.values(FIELD_DISCHARGE_METHOD)
        if not values:
            return self._outcome(
                RuleStatus.NOT_APPLICABLE,
                "离院方式为空，2/3 联动条件不成立（是否必填由必填栏集合规则判定）。",
                field=FIELD_DISCHARGE_METHOD,
                count=0,
            )
        if len(values) > 1:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                f"离院方式存在 {len(values)} 个不同取值：{'、'.join(values)}；"
                "无法判定 2/3 联动条件，不自动择一。",
                field=FIELD_DISCHARGE_METHOD,
                values=values,
            )

        raw = values[0]
        code, resolved = resolve_discharge_code(raw)
        if not resolved:
            if "转" in raw:
                return self._outcome(
                    RuleStatus.INDETERMINATE,
                    f"离院方式为文本值「{raw}」，未取到 2/3 代码，无法判定拟接收机构联动。",
                    field=FIELD_DISCHARGE_METHOD,
                    value=raw,
                )
            return self._outcome(
                RuleStatus.PASS,
                f"离院方式「{raw}」非 2/3 转出情形，联动条件不成立。",
                field=FIELD_DISCHARGE_METHOD,
                value=raw,
            )

        if code not in ("2", "3"):
            return self._outcome(
                RuleStatus.PASS,
                f"离院方式代码 {code}，非 2/3 转出情形，联动条件不成立。",
                field=FIELD_DISCHARGE_METHOD,
                value=raw,
                code=code,
            )

        label = DISCHARGE_CODE_LABELS.get(code, "")
        missing: list[str] = []
        failed: list[str] = []
        for names, label_text in (
            (RECEIVING_ORG_NAME_FIELDS, "拟接收机构名称"),
            (RECEIVING_ORG_CODE_FIELDS, "拟接收机构代码"),
        ):
            hit_name, hit_value = snapshot.first_value(*names)
            if hit_value:
                continue
            if any(snapshot.failed(name) for name in names):
                failed.append(label_text)
            else:
                missing.append(label_text)

        if failed:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                f"离院方式代码 {code}（{label}）应填拟接收机构，但 "
                f"{'、'.join(failed)}取材失败，无法判定是否缺失。",
                field=FIELD_DISCHARGE_METHOD,
                value=raw,
                code=code,
                failed_fields=failed,
            )

        if missing:
            return self._outcome(
                RuleStatus.VIOLATION,
                f"离院方式代码 {code}（{label}）时 {'、'.join(missing)} 必有值，当前为空。",
                field=FIELD_DISCHARGE_METHOD,
                value=raw,
                code=code,
                missing_fields=missing,
            )

        return self._outcome(
            RuleStatus.PASS,
            f"离院方式代码 {code}（{label}），拟接收机构名称与代码均已填写。",
            field=FIELD_DISCHARGE_METHOD,
            value=raw,
            code=code,
        )


def default_rules() -> list[BaseRule]:
    """本轮落地的默认规则集（R2 / R3 / R4 / R8 / R12 / R13 / R5）。

    顺序即优先级：先唯一性（R2 / R3），后联动（R4），再时间与天数勾稽（R8），
    接着编码三层校验（R12 诊断 / R13 手术）—— 编码层的结论要靠前几层的取值
    与唯一性成立才有意义；最后是必填栏覆盖（R5）—— 它只提示「哪几栏还空着、
    该按 ``-`` 填并说明」，不改前面任何一条规则的结论，因此排在末尾。

    R8 住在 ``guard.time_los``、R12 / R13 住在 ``guard.icd_layers``、R5 住在
    ``guard.coverage``（这三个模块反向依赖本文件的 ``BaseRule`` 契约），因此
    这里**在函数体内**延迟导入，避免模块级循环导入；引擎与调用方都不必改。

    **R5 的模板表读不动时会显式报错**（E2501 / E2502）：必填集合是什么都不知道
    时给出的「通过」是假的，宁可让引擎起不来。
    """
    from .coverage import RequiredCoverageRule
    from .icd_layers import DiagnosisIcdLayerRule, OperationIcdLayerRule
    from .time_los import TimeLosConsistencyRule

    return [
        MainDiagnosisUniqueRule(),
        MainOperationUniqueRule(),
        DischargeMethodLinkRule(),
        TimeLosConsistencyRule(),
        DiagnosisIcdLayerRule(),
        OperationIcdLayerRule(),
        RequiredCoverageRule(),
    ]
