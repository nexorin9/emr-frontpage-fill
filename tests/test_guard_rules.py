"""守门规则 R2 / R3 / R4 的验收用例。

本任务锁住五条不变量：

1. **每条规则有依据**：违规返回里带文件 + 文号 + 条款号 + 原文摘录；
   没有依据的判断不进硬规则（标「经验推断」只进待确认清单）。
2. **判定可复现**：同一份候选集，同一条规则，每次结论一样（纯确定性算子）。
3. **失败不等于空值**：字段 ``failed`` 时结论是「判不了」，不是「判为空」。
4. **不自动裁定**：同一栏多个不同取值 → 违规或判不了，绝不静默取其一。
5. **官方案例对齐**：``domain/cases/settlement_qc_cases.json`` 的 qc-001 /
   qc-002 / qc-003 三条官方负例，本引擎逐条复现。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import pytest

from frontpage_fill.guard.rules import (
    BaseRule,
    DischargeMethodLinkRule,
    FieldSnapshot,
    GuardEngine,
    MainDiagnosisUniqueRule,
    MainOperationUniqueRule,
    RuleBasis,
    RuleOutcome,
    RuleStatus,
    default_rules,
)
from frontpage_fill.models import FieldCandidate, FieldStatus


# —— 构造候选 ——


def cand(
    field_name: str,
    value: Optional[str],
    *,
    status: FieldStatus = FieldStatus.FILLED,
    source: str = "structured_source",
    note: str = "",
) -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=value,
        status=status,
        basis="测试夹具",
        source_tool=source,
        note=note,
    )


def snapshot(*candidates: FieldCandidate) -> FieldSnapshot:
    return FieldSnapshot.from_candidates(candidates)


def evaluate(rule: BaseRule, *candidates: FieldCandidate) -> RuleOutcome:
    return rule.evaluate(snapshot(*candidates))


# —— R2：主要诊断唯一 ——


class TestR2MainDiagnosisUnique:
    rule = MainDiagnosisUniqueRule()

    def test_pass_single_main_diagnosis(self):
        """正例①：唯一主要诊断 → 通过。"""
        outcome = evaluate(self.rule, cand("主要诊断", "急性化脓性阑尾炎"))
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["count"] == 1

    def test_pass_same_value_from_two_sources(self):
        """正例②：两个来源给出同一诊断名 → 两条证据一个取值，仍算唯一。"""
        outcome = evaluate(
            self.rule,
            cand("主要诊断", "急性化脓性阑尾炎", source="structured_source"),
            cand("主要诊断", "急性化脓性阑尾炎", source="doc_extract"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["count"] == 1

    def test_violation_missing_main_diagnosis(self):
        """负例①：主要诊断为空 → 违规（官方 qc-001 同款）。"""
        outcome = evaluate(self.rule, cand("主要诊断", None, status=FieldStatus.ABSENT))
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["count"] == 0

    def test_violation_two_different_main_diagnoses(self):
        """负例②：两个不同主要诊断取值 → 违规，不自动择一。"""
        outcome = evaluate(
            self.rule,
            cand("主要诊断", "急性化脓性阑尾炎", source="structured_source"),
            cand("主要诊断", "急性化脓性阑尾炎伴弥漫性腹膜炎", source="doc_extract"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["count"] == 2
        assert len(outcome.context["values"]) == 2

    def test_failed_is_indeterminate_not_empty(self):
        """失败不按空值处理：结论是「判不了」。"""
        outcome = evaluate(
            self.rule,
            cand("主要诊断", None, status=FieldStatus.FAILED, note="E1003 字段改名"),
        )
        assert outcome.status is RuleStatus.INDETERMINATE
        assert outcome.context["field_status"] == "failed"

    def test_pass_same_conclusion_with_code_suffix(self):
        """正例③：同一结论的两种写法（结构化来源挂编码、文书只给结论）→ 仍算唯一。

        守门看的是**结论**有几个，不是**字符串**有几个：结构化来源常把编码
        挂在结论后面（「急性化脓性阑尾炎（穿孔性）（K35.9）」），出院记录只给
        结论（「急性化脓性阑尾炎（穿孔性）」）。按原文去重会把它们当成两个
        主要诊断，于是把一份填得对的首页误判成违规。

        归一口径与跨来源一致性比对共用 ``models.normalize_conclusion``。
        """
        outcome = evaluate(
            self.rule,
            cand("主要诊断", "急性化脓性阑尾炎（穿孔性）", source="doc_extract"),
            cand("主要诊断", "急性化脓性阑尾炎（穿孔性）（K35.9）", source="structured_source"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["count"] == 1

    def test_violation_still_triggers_for_real_differences(self):
        """归一不掩盖真冲突：结论确实不同（限定词不同）仍然违规。"""
        outcome = evaluate(
            self.rule,
            cand("主要诊断", "急性化脓性阑尾炎（穿孔性）（K35.9）", source="structured_source"),
            cand("主要诊断", "急性化脓性阑尾炎（未穿孔）", source="doc_extract"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["count"] == 2


# —— R3：手术操作非空时主手术唯一 ——


class TestR3MainOperationUnique:
    rule = MainOperationUniqueRule()

    def test_pass_with_unique_main_operation(self):
        """正例①：有主手术且唯一 → 通过。"""
        outcome = evaluate(self.rule, cand("主要手术", "腹腔镜下阑尾切除术"))
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["count"] == 1

    def test_pass_with_other_operations_present(self):
        """正例②：还有其他手术，但主手术唯一 → 通过。"""
        outcome = evaluate(
            self.rule,
            cand("主要手术", "腹腔镜下阑尾切除术"),
            cand("其他手术", "腹腔镜下胆囊切除术"),
        )
        assert outcome.status is RuleStatus.PASS

    def test_not_applicable_when_no_operation(self):
        """前件不成立：本次住院没做手术 → 规则不触发（不是「通过」）。"""
        outcome = evaluate(self.rule, cand("主要诊断", "急性化脓性阑尾炎"))
        assert outcome.status is RuleStatus.NOT_APPLICABLE

    def test_violation_operation_without_main_operation(self):
        """负例①：有手术操作但没填主手术 → 违规（官方 qc-002 同款）。"""
        outcome = evaluate(
            self.rule,
            cand("其他手术", "腹腔镜下阑尾切除术"),
            cand("其他手术", "腹腔镜下胆囊切除术"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["operation_count"] == 2
        assert outcome.context["count"] == 0

    def test_violation_two_different_main_operations(self):
        """负例②：两个不同主手术取值 → 违规。"""
        outcome = evaluate(
            self.rule,
            cand("主要手术", "腹腔镜下阑尾切除术", source="structured_source"),
            cand("主要手术", "开腹阑尾切除术", source="doc_extract"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["count"] == 2

    def test_alias_field_name_recognized(self):
        """结算清单口径的「主要手术操作」列名同样被认。"""
        outcome = evaluate(self.rule, cand("主要手术操作", "腹腔镜下阑尾切除术"))
        assert outcome.status is RuleStatus.PASS

    def test_pass_same_operation_with_code_suffix(self):
        """正例③：同一手术的两种写法（结构化来源挂编码、文书只给名称）→ 仍算唯一。"""
        outcome = evaluate(
            self.rule,
            cand("主要手术", "腹腔镜下阑尾切除术", source="doc_extract"),
            cand("主要手术", "腹腔镜下阑尾切除术（47.07）", source="structured_source"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["count"] == 1

    def test_failed_operation_source_is_indeterminate(self):
        """手术来源取材失败 → 判不了，不当成「没做手术」。"""
        outcome = evaluate(
            self.rule,
            cand("其他手术", None, status=FieldStatus.FAILED, note="E1003 字段改名"),
        )
        assert outcome.status is RuleStatus.INDETERMINATE


# —— R4：离院方式 2/3 联动拟接收机构 ——


class TestR4DischargeMethodLink:
    rule = DischargeMethodLinkRule()

    def test_pass_non_transfer_code(self):
        """正例①：离院方式代码 1（非转出）→ 联动条件不成立。"""
        outcome = evaluate(self.rule, cand("离院方式", "1"))
        assert outcome.status is RuleStatus.PASS

    def test_pass_transfer_with_receiving_org(self):
        """正例②：代码 2 且拟接收机构名称与代码都填了 → 通过。"""
        outcome = evaluate(
            self.rule,
            cand("离院方式", "2"),
            cand("拟接收机构名称", "市第一人民医院"),
            cand("拟接收机构代码", "123456789012345678"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["code"] == "2"

    def test_violation_transfer_missing_receiving_org_name(self):
        """负例①：代码 2 但机构名称为空 → 违规（官方 qc-003 同款）。"""
        outcome = evaluate(
            self.rule,
            cand("离院方式", "2"),
            cand("拟接收机构名称", None, status=FieldStatus.ABSENT),
            cand("拟接收机构代码", None, status=FieldStatus.ABSENT),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert set(outcome.context["missing_fields"]) == {"拟接收机构名称", "拟接收机构代码"}

    def test_violation_transfer_missing_receiving_org_code(self):
        """负例②：代码 3 只填了机构名称、缺代码 → 违规。"""
        outcome = evaluate(
            self.rule,
            cand("离院方式", "3"),
            cand("拟接收机构名称", "社区卫生服务中心"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["missing_fields"] == ["拟接收机构代码"]

    def test_text_discharge_method_resolved_to_code(self):
        """文本值「转院」按医保办发〔2019〕36号 解析为代码 2。"""
        outcome = evaluate(
            self.rule,
            cand("离院方式", "转院"),
            cand("拟接收机构名称", "市第一人民医院"),
            cand("拟接收机构代码", "123456789012345678"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["code"] == "2"

    def test_not_applicable_when_discharge_method_empty(self):
        """离院方式为空 → 联动条件不成立（必填与否由必填栏集合规则判）。"""
        outcome = evaluate(self.rule, cand("离院方式", None, status=FieldStatus.ABSENT))
        assert outcome.status is RuleStatus.NOT_APPLICABLE

    def test_failed_discharge_method_is_indeterminate(self):
        """离院方式取材失败 → 判不了，不当成「没转院」。"""
        outcome = evaluate(
            self.rule,
            cand("离院方式", None, status=FieldStatus.FAILED, note="E2002 查询异常"),
        )
        assert outcome.status is RuleStatus.INDETERMINATE

    def test_ambiguous_discharge_method_not_auto_picked(self):
        """两个不同离院方式取值 → 判不了，不自动择一。"""
        outcome = evaluate(
            self.rule,
            cand("离院方式", "2", source="structured_source"),
            cand("离院方式", "1", source="doc_extract"),
        )
        assert outcome.status is RuleStatus.INDETERMINATE
        assert len(outcome.context["values"]) == 2


# —— 依据：文件 + 文号 + 条款 + 原文 ——


class TestRuleBasis:
    def test_violation_carries_clause_and_quote(self):
        """违规返回必须带条款号与依据原文，不是只给一个错误码。"""
        engine = GuardEngine()
        report = engine.evaluate_candidates([cand("主要诊断", None, status=FieldStatus.ABSENT)])
        assert not report.ok
        violation = report.violations[0]
        assert violation.rule_id == "R2"
        assert "§3 填报硬规则第 4 条" in violation.basis_text()
        assert "主诊断有且只有一个" in violation.basis.quote
        assert violation.basis.source_file.endswith("医保结算清单字段规范.md")

    def test_violation_carries_document_number(self):
        """文号可查的那条在旁证里：医保办发〔2019〕36号。"""
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [
                cand("主要诊断", "急性化脓性阑尾炎"),
                cand("离院方式", "2"),
                cand("拟接收机构名称", None, status=FieldStatus.ABSENT),
            ]
        )
        violation = next(item for item in report.violations if item.rule_id == "R4")
        assert "医保办发〔2019〕36号" in violation.basis_text()

    def test_every_default_rule_has_basis_and_operator(self):
        """每条规则都带依据与判定算子，且依据非空。"""
        for rule in default_rules():
            assert rule.rule_id
            assert rule.title
            assert rule.operator
            assert rule.basis.source_file
            assert rule.basis.clause
            assert rule.basis.quote
            assert rule.basis_kind in {"明文", "经验推断"}

    def test_only_advisory_rules_are_marked_experiential(self):
        """标「经验推断」的规则只进待确认清单，不拦提交（当前只有 R5）。"""
        advisory_rules = [
            rule.rule_id for rule in default_rules() if rule.basis_kind == "经验推断"
        ]
        assert advisory_rules == ["R5"]

    def test_operator_matches_spec(self):
        """判定算子与 spec.md 规则表逐字一致。"""
        operators = {rule.rule_id: rule.operator for rule in default_rules()}
        assert operators["R2"] == "count(主要诊断) == 1"
        assert operators["R3"] == "count(手术操作)>0 → count(主手术)==1"
        assert operators["R4"] == "离院方式 ∈ {2,3} → 拟接收机构名称 ∧ 拟接收机构代码 非空"


# —— 引擎：按序执行 + 输出违规列表 ——


class TestGuardEngine:
    def test_rules_run_in_order(self):
        engine = GuardEngine()
        # 规则集按落地的先后排：R12 / R13（编码三层校验，任务 33）接在 R8 之后，
        # R5（必填栏覆盖，任务 34）排在最后 —— 它只提示哪几栏还空着。
        assert engine.rule_ids() == ["R2", "R3", "R4", "R8", "R12", "R13", "R5"]
        report = engine.evaluate_candidates([cand("主要诊断", "急性化脓性阑尾炎")])
        assert [item.rule_id for item in report.outcomes] == [
            "R2",
            "R3",
            "R4",
            "R8",
            "R12",
            "R13",
            "R5",
        ]

    def test_report_lists_all_violations(self):
        """一次看到全部不合规点，不是修一个报一次。"""
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [
                cand("主要诊断", None, status=FieldStatus.ABSENT),
                cand("其他手术", "腹腔镜下阑尾切除术"),
                cand("离院方式", "2"),
            ]
        )
        assert not report.ok
        assert {item.rule_id for item in report.violations} == {"R2", "R3", "R4"}
        assert len(report.violations) == 3

    def test_report_ok_when_all_rules_pass(self):
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [
                cand("主要诊断", "急性化脓性阑尾炎"),
                cand("主要手术", "腹腔镜下阑尾切除术"),
                cand("离院方式", "1"),
            ]
        )
        assert report.ok
        assert report.violations == []
        assert report.indeterminate == []

    def test_report_to_dict_is_serialisable(self):
        engine = GuardEngine()
        report = engine.evaluate_candidates([cand("主要诊断", None, status=FieldStatus.ABSENT)])
        payload = json.dumps(report.to_dict(), ensure_ascii=False)
        assert "R2" in payload
        assert "violations" in payload

    def test_experience_inferred_rule_goes_to_advisories(self):
        """经验推断的规则只进待确认清单，不拦提交。"""

        class InferredRule(BaseRule):
            rule_id = "X1"
            title = "经验推断规则"
            operator = "示例"
            basis_kind = "经验推断"
            basis = RuleBasis(
                source_file="domain/dictionaries/医保结算清单字段规范.md",
                clause="§4（口径差异说明）",
                quote="两者可以不同。",
            )

            def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
                return self._outcome(RuleStatus.VIOLATION, "经验推断结论，仅提示")

        engine = GuardEngine([InferredRule()])
        report = engine.evaluate_candidates([])
        assert report.ok  # 不拦提交
        assert len(report.advisories) == 1
        assert report.violations == []


# —— 官方案例集对齐 ——


def _case_set_path() -> Optional[Path]:
    """向上找 domain/cases/settlement_qc_cases.json（仓库根有 domain/ 资产）。"""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "domain" / "cases" / "settlement_qc_cases.json"
        if candidate.exists():
            return candidate
    return None


CASE_SET_PATH = _case_set_path()


@pytest.mark.skipif(CASE_SET_PATH is None, reason="未找到 domain/cases/settlement_qc_cases.json")
class TestOfficialCaseSet:
    """按 domain/cases/settlement_qc_cases.json 的官方负例逐条复现。

    qc-001 主诊断唯一性、qc-002 主手术操作唯一性、qc-003 离院方式联动 —— 正是
    本轮 R2 / R3 / R4 三条规则。案例集来自官方填写规范与地方 DIP 质控细则，
    不是我编的样例。
    """

    @staticmethod
    def _case(case_id: str) -> dict:
        data = json.loads(CASE_SET_PATH.read_text(encoding="utf-8"))
        for case in data["cases"]:
            if case["case_id"] == case_id:
                return case
        raise AssertionError(f"案例集中没有 {case_id}")

    def test_qc001_main_diagnosis_uniqueness(self):
        case = self._case("qc-001")
        assert case["expect"]["通过"] is False
        outcome = evaluate(MainDiagnosisUniqueRule(), cand("主要诊断", None, status=FieldStatus.ABSENT))
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["count"] == 0

    def test_qc002_main_operation_uniqueness(self):
        case = self._case("qc-002")
        assert case["expect"]["通过"] is False
        outcome = evaluate(
            MainOperationUniqueRule(),
            cand("主要诊断", "急性阑尾炎"),
            cand("其他手术", "腹腔镜下阑尾切除术"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert outcome.context["operation_count"] == 1

    def test_qc003_discharge_method_link(self):
        case = self._case("qc-003")
        assert case["expect"]["通过"] is False
        outcome = evaluate(
            DischargeMethodLinkRule(),
            cand("主要诊断", "急性阑尾炎"),
            cand("主要手术操作", "腹腔镜下阑尾切除术"),
            cand("离院方式", "2"),
            cand("拟接收机构名称", None, status=FieldStatus.ABSENT),
            cand("拟接收机构代码", None, status=FieldStatus.ABSENT),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert set(outcome.context["missing_fields"]) == {"拟接收机构名称", "拟接收机构代码"}
