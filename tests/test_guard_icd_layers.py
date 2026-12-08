"""守门 R12 / R13：ICD 编码三层校验（结构 → 字典映射 → 业务）。

本文件钉死四件事：

1. **层序**：前层不过，后层**不被调用** —— 用调用次数与调用序列断言，
   不是只看最终结果（结果一样、层序反了，结论就不可信）。
2. **三层各自的正负例**：结构层（位数 / 字符集 / 章节归属）、字典映射层
   （命中 / 未覆盖 / 字典不可用）、业务层（性别 / 年龄 / 诊断与操作匹配）。
3. **依据可查**：每条违规都带文件 + 文号 + 条款；官方案例集里的正负例
   （qc-005 / qc-007）逐条复现。
4. **三态纪律**：失败不按空值处理；经验推断只进待确认清单，不拦提交。
"""

from __future__ import annotations

import json

import pytest

from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.guard import (
    BusinessLayer,
    BusinessRuleTable,
    CodeEntry,
    DiagnosisIcdLayerRule,
    GuardEngine,
    IcdLayerChecker,
    OperationIcdLayerRule,
    RuleStatus,
    StructureLayer,
    build_case_context,
    collect_code_entries,
    default_rules,
    load_business_rules,
    parse_age,
    split_name_code,
)
from frontpage_fill.guard.icd_layers import (
    DEFAULT_BUSINESS_RULES_PATH,
    ENV_ICD_BUSINESS_RULES,
    LAYER_BUSINESS,
    LAYER_MAPPING,
    LAYER_STRUCTURE,
    MappingLayer,
)
from frontpage_fill.guard.rules import FieldSnapshot
from frontpage_fill.models import FieldCandidate, FieldStatus
from frontpage_fill.tools.icd_mapping import default_icd_dictionary


# —— 造候选 ——


@pytest.fixture()
def hospital_dictionary(tmp_path, monkeypatch):
    """一张含 D25.9 的院内字典表（临床版），走环境变量位。

    随包样例字典表只收录本项目脱敏样例病历包里的 3 个编码，正式用必须指向
    本院字典表 —— 这里用临时表把「凭据位 / 口径位走环境变量」这条链路也验掉。
    """
    target = tmp_path / "icd.json"
    target.write_text(
        json.dumps(
            {
                "icd_version": "临床版 2026",
                "edition": "临床版",
                "valid_from": "2026-01-01",
                "valid_until": "2027-12-31",
                "icd10": {"D25.9": "子宫肌瘤", "K35.9": "急性化脓性阑尾炎（穿孔性）"},
                "icd9cm3": {"47.07": "腹腔镜下阑尾切除术"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CF_ICD_DICTIONARY", str(target))
    return target


def cand(
    field_name: str,
    value: str | None,
    *,
    status: FieldStatus = FieldStatus.FILLED,
    note: str = "",
    source_tool: str = "test",
) -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=value,
        status=status,
        evidence=None,
        basis="test",
        basis_kind="明文",
        confidence=0.9,
        source_tool=source_tool,
        note=note,
    )


def snapshot(*candidates: FieldCandidate) -> FieldSnapshot:
    return FieldSnapshot.from_candidates(candidates)


def diag_code(code: str, name: str = "") -> FieldCandidate:
    """诊断编码栏候选（字典映射工具产出）。"""
    return cand("诊断代码", code, note=name)


def main_diagnosis(name: str) -> FieldCandidate:
    """主要诊断名称栏候选（名称尾部带编码）。

    来源工具标成 ``structured_source``：真实流水线里「名称 + 编码」的拼接
    就是这个工具做的，括号里那一段是来源表的编码单元格 —— 哪怕写错了
    （位数不对）也要提取出来交给结构层判。
    """
    return cand("主要诊断", name, source_tool="structured_source")


def main_operation(name: str) -> FieldCandidate:
    return cand("主要手术", name, source_tool="structured_source")


# —— 第一层：结构校验 ——


class TestStructureLayer:
    """结构层：位数 + 字符集 + 章节归属（依据 §1 / §2）。"""

    def check(self, code: str, code_type: str = "diagnosis", system: str = "clinical"):
        entry = CodeEntry(code=code, code_type=code_type)
        return StructureLayer(system).check(entry)

    # —— 正例 ——

    def test_icd10_clinical_code_passes(self):
        """临床版诊断码（K35.9）结构合规。"""
        result = self.check("K35.9")
        assert result.ok is True
        assert result.status == "pass"
        assert result.detail["profile"] == "临床版"

    def test_icd10_clinical_code_with_four_digits_passes(self):
        """I10.05 这类 4 位延拓码同样合规。"""
        assert self.check("I10.05").ok is True

    def test_official_case_qc005_structure_passes(self):
        """官方案例 qc-005：A09.9 判「ICD-10 医保版结构」合规。

        该案例集条目是结构层的正例，必须原样复现 —— 否则结构层就成了
        「自己造口径、自己判自己过」。
        """
        result = self.check("A09.9")
        assert result.ok is True

    def test_icd9cm3_clinical_code_passes(self):
        """临床版手术码（47.07）结构合规。"""
        result = self.check("47.07", code_type="operation")
        assert result.ok is True
        assert result.detail["profile"] == "临床版"

    def test_insurance_profile_accepts_six_digit_codes(self):
        """字典表声明医保版时，6 位编码结构合规（§1 / §2 的骨架）。"""
        assert self.check("K35900", system="insurance").ok is True
        assert self.check("470700", code_type="operation", system="insurance").ok is True

    # —— 负例：字符集 ——

    def test_diagnosis_without_letter_fails_charset(self):
        """诊断码不含字母 → 字符集不合格。"""
        result = self.check("35900")
        assert result.ok is False
        assert result.kind == "structure_charset"
        assert "字母" in result.message

    def test_diagnosis_with_lowercase_letter_fails_chapter(self):
        """首位字母非 A–Z → 章节归属不合格（§1：22 个章节 A00-Z99 + U 章）。"""
        result = self.check("k35.9")
        assert result.ok is False
        assert result.kind == "structure_chapter"
        assert "章节归属" in result.message

    def test_operation_with_letter_fails_charset(self):
        """手术码含字母 → 字符集不合格（§2：全部由阿拉伯数字组成）。"""
        result = self.check("47A07", code_type="operation")
        assert result.ok is False
        assert result.kind == "structure_charset"
        assert "阿拉伯数字" in result.message

    def test_code_with_illegal_character_fails(self):
        result = self.check("K35#9")
        assert result.ok is False
        assert result.kind == "structure_charset"

    # —— 负例：位数 ——

    def test_diagnosis_with_too_few_digits_fails_length(self):
        result = self.check("K35")
        assert result.ok is False
        assert result.kind == "structure_length"
        assert "位数" in result.message

    def test_operation_with_too_few_digits_fails(self):
        result = self.check("4707", code_type="operation")
        assert result.ok is False
        assert result.kind in {"structure_length", "structure_charset"}

    def test_code_missing_dot_under_clinical_profile_fails(self):
        """临床版字典下，缺小数点的码不合格。"""
        result = self.check("4707", code_type="operation")
        assert result.ok is False
        assert "小数点" in result.message

    # —— 版本口径 ——

    def test_unknown_system_accepts_both_profiles(self):
        """字典表没声明版本时两套都认（与取材工具口径一致）。"""
        assert self.check("K35.9", system="unknown").ok is True
        assert self.check("K35900", system="unknown").ok is True
        assert self.check("47.07", code_type="operation", system="unknown").ok is True
        assert self.check("470700", code_type="operation", system="unknown").ok is True

    def test_clinical_system_rejects_insurance_form(self):
        """字典表声明临床版时，6 位医保版写法不合规（两套不混用）。"""
        result = self.check("K35900", system="clinical")
        assert result.ok is False


# —— 第二层：字典映射 ——


class TestMappingLayer:
    """字典映射层：编码须存在于字典库（§5）。"""

    def test_hit_in_dictionary_passes(self):
        layer = MappingLayer(default_icd_dictionary())
        result = layer.check(CodeEntry(code="K35.9", code_type="diagnosis"))
        assert result.ok is True
        assert result.status == "pass"
        assert "急性化脓性阑尾炎" in result.message

    def test_not_covered_is_not_reported_as_wrong_code(self):
        """查不到 → 字典未覆盖（≠ 编码错误），改法是核对 / 更新字典表。"""
        layer = MappingLayer(default_icd_dictionary())
        result = layer.check(CodeEntry(code="X99.99", code_type="diagnosis"))
        assert result.ok is False
        assert result.status == "not_covered"
        assert result.kind == "mapping_not_covered"
        assert "字典未覆盖" in result.message
        assert "≠ 编码错误" in result.message

    def test_dictionary_unavailable_is_indeterminate(self):
        """字典表读不动 → 判不了，不是「校验通过」。"""
        layer = MappingLayer(None)
        result = layer.check(CodeEntry(code="K35.9", code_type="diagnosis"))
        assert result.ok is False
        assert result.status == "indeterminate"
        assert result.kind == "dictionary_unavailable"


# —— 第三层：业务校验 ——


class TestBusinessLayer:
    """业务层：性别与诊断匹配 / 年龄限定 / 诊断与操作匹配（§5）。"""

    @pytest.fixture()
    def table(self) -> BusinessRuleTable:
        return load_business_rules(DEFAULT_BUSINESS_RULES_PATH)

    def test_sex_mismatch_is_violation(self, table: BusinessRuleTable):
        """官方负例 qc-007：男 + 子宫肌瘤 → 违规，带条款号。"""
        layer = BusinessLayer(table)
        entry = CodeEntry(code="D25.9", code_type="diagnosis", name="子宫肌瘤")
        context = build_case_context(snapshot(cand("性别", "男")))
        result, findings = layer.check(entry, context)
        assert result.ok is False
        assert len(findings) == 1
        finding = findings[0]
        assert finding.kind == "business_sex_mismatch"
        assert finding.basis_kind == "明文"
        assert "qc-007" in finding.basis.clause
        assert "男" in finding.message

    def test_sex_match_passes(self, table: BusinessRuleTable):
        layer = BusinessLayer(table)
        entry = CodeEntry(code="D25.9", code_type="diagnosis", name="子宫肌瘤")
        context = build_case_context(snapshot(cand("性别", "女")))
        result, findings = layer.check(entry, context)
        assert result.ok is True
        assert findings == []

    def test_sex_unavailable_is_indeterminate_not_violation(self, table: BusinessRuleTable):
        """性别取不到 → 判不了，不当成「性别相符」。"""
        layer = BusinessLayer(table)
        entry = CodeEntry(code="D25.9", code_type="diagnosis", name="子宫肌瘤")
        context = build_case_context(snapshot())
        result, findings = layer.check(entry, context)
        assert result.ok is False
        assert result.status == "indeterminate"
        assert findings == []

    def test_age_limit_violation(self, table: BusinessRuleTable):
        """新生儿诊断配 47 岁 → 年龄限定不符（CHS-DRG §2：年龄 < 29 天 → MDCP）。"""
        layer = BusinessLayer(table)
        entry = CodeEntry(code="P28.3", code_type="diagnosis", name="新生儿肺炎")
        context = build_case_context(snapshot(cand("年龄", "47岁")))
        result, findings = layer.check(entry, context)
        assert result.ok is False
        assert findings[0].kind == "business_age_limit"
        assert findings[0].context["max_age_days"] == 29
        assert "29 天" in findings[0].basis.quote

    def test_age_limit_pass_within_range(self, table: BusinessRuleTable):
        layer = BusinessLayer(table)
        entry = CodeEntry(code="P28.3", code_type="diagnosis", name="新生儿肺炎")
        context = build_case_context(snapshot(cand("年龄", "12天")))
        result, findings = layer.check(entry, context)
        assert result.ok is True
        assert findings == []

    def test_operation_pair_mismatch(self, table: BusinessRuleTable):
        """主诊断阑尾炎 + 主手术不是阑尾切除 → 诊断与操作不匹配。"""
        layer = BusinessLayer(table)
        context = build_case_context(
            snapshot(
                main_diagnosis("急性化脓性阑尾炎（穿孔性）（K35.9）"),
                main_operation("腹腔镜下胆囊切除术（51.23）"),
            )
        )
        entry = CodeEntry(
            code="51.23",
            code_type="operation",
            name="腹腔镜下胆囊切除术",
            is_main=True,
        )
        result, findings = layer.check(entry, context)
        assert result.ok is False
        assert findings[0].kind == "business_operation_mismatch"
        assert "drg_mdc_cases" in findings[0].basis.source_file

    def test_operation_pair_match(self, table: BusinessRuleTable):
        """官方案例口径：急性阑尾炎 + 腹腔镜下阑尾切除术 → 匹配。"""
        layer = BusinessLayer(table)
        context = build_case_context(
            snapshot(
                main_diagnosis("急性化脓性阑尾炎（穿孔性）（K35.9）"),
                main_operation("腹腔镜下阑尾切除术（47.07）"),
            )
        )
        entry = CodeEntry(
            code="47.07",
            code_type="operation",
            name="腹腔镜下阑尾切除术",
            is_main=True,
        )
        result, findings = layer.check(entry, context)
        assert result.ok is True
        assert findings == []

    def test_no_applicable_business_rule_passes(self, table: BusinessRuleTable):
        """诊断不落在任何业务条目上 → 本层无事可判，记通过。"""
        layer = BusinessLayer(table)
        entry = CodeEntry(code="K35.9", code_type="diagnosis", name="急性化脓性阑尾炎")
        context = build_case_context(snapshot())
        result, findings = layer.check(entry, context)
        assert result.ok is True
        assert findings == []


# —— 层序（核心断言）——


class TestLayerOrder:
    """层序：前层不过，后层不被调用。"""

    @pytest.fixture()
    def dictionary(self):
        return default_icd_dictionary()

    @pytest.fixture()
    def table(self) -> BusinessRuleTable:
        return load_business_rules(DEFAULT_BUSINESS_RULES_PATH)

    def test_structure_failure_blocks_later_layers(self, dictionary, table):
        """结构层失败时，字典层与业务层调用次数为 0。"""
        checker = IcdLayerChecker(dictionary=dictionary, business_rules=table)
        entries = [CodeEntry(code="K35", code_type="diagnosis", name="急性阑尾炎")]
        report = checker.check(entries, build_case_context(snapshot()))
        assert report.layer_calls[LAYER_STRUCTURE] == 1
        assert report.layer_calls.get(LAYER_MAPPING, 0) == 0
        assert report.layer_calls.get(LAYER_BUSINESS, 0) == 0
        assert report.call_sequence == [[LAYER_STRUCTURE, "K35"]]

    def test_mapping_not_covered_does_not_block_business_layer(self, dictionary, table):
        """字典未覆盖**不**阻断业务层（业务校验看的是诊断名称，与字典收录无关）。

        但未覆盖本身照样报出来 —— 要人工核对或更新院内字典表。
        """
        checker = IcdLayerChecker(dictionary=dictionary, business_rules=table)
        entries = [CodeEntry(code="X99.99", code_type="diagnosis", name="未知诊断")]
        report = checker.check(entries, build_case_context(snapshot()))
        assert report.layer_calls[LAYER_STRUCTURE] == 1
        assert report.layer_calls[LAYER_MAPPING] == 1
        assert report.layer_calls[LAYER_BUSINESS] == 1
        assert [item.kind for item in report.findings] == ["mapping_not_covered"]

    def test_dictionary_unavailable_blocks_business_layer(self, table):
        """字典表读不动 → 判不了，后层不被调用（后层结论依赖字典状态）。"""
        checker = IcdLayerChecker(dictionary=None, business_rules=table)
        entries = [CodeEntry(code="K35.9", code_type="diagnosis", name="急性化脓性阑尾炎")]
        report = checker.check(entries, build_case_context(snapshot()))
        assert report.layer_calls[LAYER_STRUCTURE] == 1
        assert report.layer_calls[LAYER_MAPPING] == 1
        assert report.layer_calls.get(LAYER_BUSINESS, 0) == 0
        assert report.findings == []

    def test_all_layers_called_when_each_passes(self, dictionary, table):
        """三层都过 → 三层各被调用一次。"""
        checker = IcdLayerChecker(dictionary=dictionary, business_rules=table)
        entries = [CodeEntry(code="K35.9", code_type="diagnosis", name="急性化脓性阑尾炎")]
        report = checker.check(entries, build_case_context(snapshot()))
        assert report.layer_calls == {LAYER_STRUCTURE: 1, LAYER_MAPPING: 1, LAYER_BUSINESS: 1}
        assert report.ok is True

    def test_layer_order_is_fixed(self, dictionary, table):
        """调用序列固定为 结构 → 字典映射 → 业务。"""
        checker = IcdLayerChecker(dictionary=dictionary, business_rules=table)
        entries = [CodeEntry(code="K35.9", code_type="diagnosis", name="急性化脓性阑尾炎")]
        report = checker.check(entries, build_case_context(snapshot()))
        assert [item[0] for item in report.call_sequence] == [
            LAYER_STRUCTURE,
            LAYER_MAPPING,
            LAYER_BUSINESS,
        ]

    def test_structure_failure_does_not_reach_business_findings(self, dictionary, table):
        """结构不过的码不会产生业务层结论（不是「顺便也看一眼」）。"""
        checker = IcdLayerChecker(dictionary=dictionary, business_rules=table)
        entries = [CodeEntry(code="D25", code_type="diagnosis", name="子宫肌瘤")]
        report = checker.check(entries, build_case_context(snapshot(cand("性别", "男"))))
        assert [item.kind for item in report.findings] == ["structure_length"]
        assert report.layer_calls.get(LAYER_BUSINESS, 0) == 0
        assert report.checks[0].stopped_at == LAYER_STRUCTURE


# —— 规则 R12 / R13 ——


class TestIcdLayerRules:
    """R12（诊断）/ R13（手术）两条规则的对外行为。"""

    def test_rules_are_registered(self):
        """R12 / R13 已接进默认规则集。"""
        rule_ids = [rule.rule_id for rule in default_rules()]
        assert "R12" in rule_ids
        assert "R13" in rule_ids
        assert rule_ids == ["R2", "R3", "R4", "R8", "R12", "R13", "R5"]

    def test_every_rule_has_basis_and_operator(self):
        for rule in default_rules():
            assert rule.rule_id
            assert rule.title
            assert rule.operator
            assert rule.basis.source_file
            assert rule.basis.clause
            assert rule.basis.quote
            # 明文 → 拦提交；经验推断 → 只进待确认清单（R5 必填栏覆盖）
            assert rule.basis_kind in {"明文", "经验推断"}

    def test_r12_basis_points_to_icd_rules(self):
        rule = DiagnosisIcdLayerRule()
        assert "医保编码规则_ICD与药品.md" in rule.basis.source_file
        assert "医保发〔2019〕55号" in rule.basis.doc_number
        assert "§1" in rule.basis.clause
        assert "结构校验" in rule.basis.quote

    def test_r13_basis_points_to_icd_rules(self):
        rule = OperationIcdLayerRule()
        assert "医保编码规则_ICD与药品.md" in rule.basis.source_file
        assert "§2" in rule.basis.clause

    def test_r12_passes_on_valid_codes(self):
        rule = DiagnosisIcdLayerRule()
        outcome = rule.evaluate(
            snapshot(main_diagnosis("急性化脓性阑尾炎（穿孔性）（K35.9）"))
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["layer_calls"] == {
            LAYER_STRUCTURE: 1,
            LAYER_MAPPING: 1,
            LAYER_BUSINESS: 1,
        }

    def test_r12_violation_on_bad_structure(self):
        rule = DiagnosisIcdLayerRule()
        outcome = rule.evaluate(snapshot(main_diagnosis("急性阑尾炎（K35）")))
        assert outcome.status is RuleStatus.VIOLATION
        assert "位数" in outcome.message

    def test_r13_passes_on_valid_operation_code(self):
        rule = OperationIcdLayerRule()
        outcome = rule.evaluate(snapshot(main_operation("腹腔镜下阑尾切除术（47.07）")))
        assert outcome.status is RuleStatus.PASS

    def test_not_applicable_when_no_code_in_sources(self):
        """来源中确无编码 → 规则不触发（不是「校验通过」）。"""
        rule = DiagnosisIcdLayerRule()
        outcome = rule.evaluate(snapshot(main_diagnosis("急性化脓性阑尾炎（穿孔性）")))
        assert outcome.status is RuleStatus.NOT_APPLICABLE

    def test_failed_code_field_is_indeterminate(self):
        """编码栏取材失败 → 判不了，不当成「没有编码」。"""
        rule = DiagnosisIcdLayerRule()
        outcome = rule.evaluate(
            snapshot(cand("诊断代码", None, status=FieldStatus.FAILED))
        )
        assert outcome.status is RuleStatus.INDETERMINATE
        assert "失败" in outcome.message

    def test_guard_engine_reports_violation_with_basis(self, hospital_dictionary):
        """走引擎：违规带依据文件与文号（逐条违规各带自己的依据）。"""
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [main_diagnosis("子宫肌瘤（D25.9）"), cand("性别", "男")]
        )
        violation = next(item for item in report.violations if item.rule_id == "R12")
        assert "settlement_qc_cases.json" in violation.basis_text()
        assert "qc-007" in violation.basis_text()

    def test_guard_engine_collects_findings_in_context(self, hospital_dictionary):
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [main_diagnosis("子宫肌瘤（D25.9）"), cand("性别", "男")]
        )
        outcome = report.outcome_of("R12")
        assert outcome is not None
        assert outcome.context["findings"][0]["kind"] == "business_sex_mismatch"
        assert outcome.context["call_sequence"][0][0] == LAYER_STRUCTURE


# —— 依据与外置口径表 ——


class TestBusinessRuleTable:
    """业务规则表：外置可更新、依据必填、写坏显式报错。"""

    def test_default_table_entries_have_basis(self):
        table = load_business_rules(DEFAULT_BUSINESS_RULES_PATH)
        assert table.sex_restrictions
        assert table.age_restrictions
        assert table.operation_pairs
        for entry in table.sex_restrictions + table.age_restrictions + table.operation_pairs:
            assert entry.basis.source_file
            assert entry.basis.clause
            assert entry.basis.quote
            assert entry.basis_kind in {"明文", "经验推断"}

    def test_default_table_basis_points_to_domain_assets(self):
        table = load_business_rules(DEFAULT_BUSINESS_RULES_PATH)
        sources = {
            entry.basis.source_file
            for entry in table.sex_restrictions + table.age_restrictions + table.operation_pairs
        }
        assert any("settlement_qc_cases.json" in item for item in sources)
        assert any("CHS-DRG分组逻辑.md" in item for item in sources)
        assert any("drg_mdc_cases.json" in item for item in sources)

    def test_missing_table_raises_explicit_error(self, tmp_path):
        with pytest.raises(ExtractionError) as excinfo:
            load_business_rules(tmp_path / "nope.json")
        assert excinfo.value.code is ErrorCode.ICD_BUSINESS_RULES_INVALID

    def test_broken_json_raises_explicit_error(self, tmp_path):
        target = tmp_path / "rules.json"
        target.write_text("{不是 JSON", encoding="utf-8")
        with pytest.raises(ExtractionError) as excinfo:
            load_business_rules(target)
        assert excinfo.value.code is ErrorCode.ICD_BUSINESS_RULES_INVALID

    def test_entry_without_basis_raises_explicit_error(self, tmp_path):
        target = tmp_path / "rules.json"
        target.write_text(
            json.dumps(
                {
                    "sex_restricted": [
                        {"id": "x", "name_includes": "子宫肌瘤", "required_sex": "女"}
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with pytest.raises(ExtractionError) as excinfo:
            load_business_rules(target)
        assert excinfo.value.code is ErrorCode.ICD_BUSINESS_RULES_INVALID

    def test_entry_with_bad_basis_kind_raises(self, tmp_path):
        target = tmp_path / "rules.json"
        target.write_text(
            json.dumps(
                {
                    "sex_restricted": [
                        {
                            "id": "x",
                            "name_includes": "子宫肌瘤",
                            "required_sex": "女",
                            "basis_kind": "瞎写的",
                            "basis": {
                                "source_file": "a.md",
                                "clause": "§1",
                                "quote": "x",
                            },
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with pytest.raises(ExtractionError) as excinfo:
            load_business_rules(target)
        assert excinfo.value.code is ErrorCode.ICD_BUSINESS_RULES_INVALID

    def test_env_var_points_to_another_table(self, tmp_path, monkeypatch):
        """外置可换：换一张表 → 规则集随之改变。"""
        target = tmp_path / "rules.json"
        target.write_text(
            json.dumps(
                {
                    "meta": {"table_version": "院区自定义"},
                    "sex_restricted": [
                        {
                            "id": "sx-1",
                            "name_includes": "子宫肌瘤",
                            "required_sex": "女",
                            "basis": {
                                "source_file": "domain/cases/settlement_qc_cases.json",
                                "clause": "qc-007",
                                "quote": "男性出现女性专属诊断不符",
                            },
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv(ENV_ICD_BUSINESS_RULES, str(target))
        from frontpage_fill.guard.icd_layers import business_rules_from_env

        table = business_rules_from_env()
        assert table.source == str(target)
        assert len(table.sex_restrictions) == 1

    def test_inferred_basis_goes_to_advisories_only(
        self, tmp_path, monkeypatch, hospital_dictionary
    ):
        """经验推断条目命中 → 只进待确认清单，不拦提交。"""
        target = tmp_path / "rules.json"
        target.write_text(
            json.dumps(
                {
                    "sex_restricted": [
                        {
                            "id": "sx-1",
                            "name_includes": "子宫肌瘤",
                            "required_sex": "女",
                            "basis_kind": "经验推断",
                            "basis": {
                                "source_file": "domain/cases/settlement_qc_cases.json",
                                "clause": "qc-007",
                                "quote": "男性出现女性专属诊断不符",
                            },
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv(ENV_ICD_BUSINESS_RULES, str(target))
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [main_diagnosis("子宫肌瘤（D25.9）"), cand("性别", "男")]
        )
        assert not [item for item in report.violations if item.rule_id == "R12"]
        advisory = next(item for item in report.advisories if item.rule_id == "R12")
        assert "经验推断" in advisory.title


# —— 取值解析辅助 ——


class TestHelpers:
    """名称 / 编码拆分与年龄解析。"""

    def test_split_name_code_keeps_nested_parentheses(self):
        name, code = split_name_code("急性化脓性阑尾炎（穿孔性）（K35.9）")
        assert name == "急性化脓性阑尾炎（穿孔性）"
        assert code == "K35.9"

    def test_split_name_code_without_code(self):
        name, code = split_name_code("急性化脓性阑尾炎（穿孔性）")
        assert name == "急性化脓性阑尾炎（穿孔性）"
        assert code == ""

    def test_split_name_code_ignores_non_code_tail(self):
        name, code = split_name_code("高血压 3 级（极高危）")
        assert code == ""

    def test_split_name_code_ignores_year_in_doc_extracted_name(self):
        """文书抽取出来的名称里的年份不当编码（宽松匹配只认结构化来源）。"""
        name, code = split_name_code("术后随访（2026）", "doc_extract")
        assert code == ""

    def test_split_name_code_accepts_malformed_code_from_structured_source(self):
        """结构化来源里写错的编码照样提取，交给结构层判不合格。"""
        name, code = split_name_code("急性阑尾炎（K35）", "structured_source")
        assert code == "K35"

    def test_parse_age_units(self):
        assert parse_age("47岁").days == 47 * 365
        assert parse_age("12天").days == 12
        assert parse_age("0天").days == 0
        assert parse_age("1个月").days == 30
        assert parse_age("47").unit == "岁"

    def test_parse_age_broken_value(self):
        assert parse_age("不详").ok is False
        assert parse_age("").ok is False

    def test_collect_code_entries_merges_two_sources(self):
        """编码栏与名称栏是同一编码的两条证据，不该算成两条编码。"""
        entries = collect_code_entries(
            snapshot(diag_code("K35.9"), main_diagnosis("急性化脓性阑尾炎（K35.9）")),
            "diagnosis",
        )
        assert len(entries) == 1
        assert entries[0].code == "K35.9"
        assert entries[0].name == "急性化脓性阑尾炎"
        assert entries[0].is_main is True

    def test_collect_code_entries_skips_failed(self):
        entries = collect_code_entries(
            snapshot(cand("诊断代码", None, status=FieldStatus.FAILED)), "diagnosis"
        )
        assert entries == []
