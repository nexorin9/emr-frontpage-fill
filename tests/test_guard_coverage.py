"""守门 R5：必填栏覆盖（必填集合取自外置院内首页模板表）。

本文件守住三件事：

1. **模板表读不动就显式报错**，绝不静默放行（必填集合为空时的「通过」是假的）；
2. **必填栏无内容 → 按 ``-`` 填并留说明**；非必填栏缺内容 → 一条提示都不出；
3. **同一套逻辑由表驱动** —— 换一份模板表，必填集合与结论跟着变。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.guard.coverage import (
    DEFAULT_TEMPLATE_PATH,
    ENV_FRONTPAGE_TEMPLATE,
    OPERATOR,
    RequiredCoverageRule,
    coverage_fill_plan,
    coverage_findings,
    load_template,
    template_from_env,
)
from frontpage_fill.guard.rules import (
    FieldSnapshot,
    GuardEngine,
    RuleStatus,
    default_rules,
)
from frontpage_fill.models import FieldCandidate, FieldStatus

# —— 造数辅助 ——


def cand(field_name: str, value, *, status: FieldStatus = FieldStatus.FILLED) -> FieldCandidate:
    return FieldCandidate(field_name=field_name, value=value, status=status)


def snapshot(*candidates: FieldCandidate) -> FieldSnapshot:
    return FieldSnapshot.from_candidates(candidates)


CSV_TEMPLATE = """栏位名称,是否必填,备注,别名
主要诊断,是,首页口径,
离院方式,是,1 医嘱离院 / 2 转院,
血型,否,本工具不取材,
"""


@pytest.fixture()
def csv_template(tmp_path: Path) -> Path:
    path = tmp_path / "frontpage_template.csv"
    path.write_text(CSV_TEMPLATE, encoding="utf-8")
    return path


@pytest.fixture()
def other_csv_template(tmp_path: Path) -> Path:
    """同一套逻辑的第二份模板：必填集合不同（血型变必填、离院方式变非必填）。"""
    path = tmp_path / "frontpage_template_other.csv"
    path.write_text(
        "栏位名称,是否必填,备注,别名\n"
        "主要诊断,是,首页口径,\n"
        "离院方式,否,本院不要求,\n"
        "血型,是,本院列为必填,\n",
        encoding="utf-8",
    )
    return path


# —— 模板表读取 ——


class TestTemplateLoading:
    def test_csv_template_is_loaded(self, csv_template: Path):
        template = load_template(csv_template)
        assert template.required_names == ["主要诊断", "离院方式"]
        assert [item.name for item in template.optional_fields()] == ["血型"]
        assert template.source == str(csv_template)

    def test_aliases_are_kept(self, tmp_path: Path):
        path = tmp_path / "t.csv"
        path.write_text(
            "栏位名称,是否必填,备注,别名\n主要手术,是,备注,主要手术操作;其他手术\n",
            encoding="utf-8",
        )
        template = load_template(path)
        assert template.field("主要手术").aliases == ("主要手术操作", "其他手术")

    def test_json_template_is_loaded(self, tmp_path: Path):
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps(
                {
                    "meta": {"table_version": "2026-12"},
                    "fields": [
                        {"name": "主要诊断", "required": True, "note": "首页口径"},
                        {"name": "血型", "required": False},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        template = load_template(path)
        assert template.required_names == ["主要诊断"]
        assert template.version == "2026-12"

    def test_missing_template_raises_instead_of_passing(self, tmp_path: Path):
        """模板缺失必须显式报错，不静默放行。"""
        missing = tmp_path / "not_exist.csv"
        with pytest.raises(ExtractionError) as excinfo:
            load_template(missing)
        assert excinfo.value.code is ErrorCode.FRONTPAGE_TEMPLATE_INVALID
        assert str(missing) in str(excinfo.value)

    def test_missing_template_from_env_raises(self, tmp_path: Path):
        with pytest.raises(ExtractionError) as excinfo:
            template_from_env({ENV_FRONTPAGE_TEMPLATE: str(tmp_path / "nope.csv")})
        assert excinfo.value.code is ErrorCode.FRONTPAGE_TEMPLATE_INVALID

    def test_unreadable_encoding_raises(self, tmp_path: Path):
        path = tmp_path / "t.csv"
        path.write_bytes(b"\xff\xfe\x00\x00\x01\x02")
        with pytest.raises(ExtractionError) as excinfo:
            load_template(path)
        assert excinfo.value.code is ErrorCode.FRONTPAGE_TEMPLATE_INVALID

    def test_unknown_header_raises(self, tmp_path: Path):
        """列名不识别 → 显式报错，不静默放行。"""
        path = tmp_path / "t.csv"
        path.write_text("字段,值\n主要诊断,1\n", encoding="utf-8")
        with pytest.raises(ExtractionError) as excinfo:
            load_template(path)
        assert excinfo.value.code is ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN
        assert "栏位名称" in excinfo.value.message

    def test_invalid_required_value_raises(self, tmp_path: Path):
        path = tmp_path / "t.csv"
        path.write_text("栏位名称,是否必填\n主要诊断,可能\n", encoding="utf-8")
        with pytest.raises(ExtractionError) as excinfo:
            load_template(path)
        assert excinfo.value.code is ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN

    def test_header_candidates_are_auto_detected(self, tmp_path: Path):
        """各院表头叫法不一：候选表头名自动匹配。"""
        path = tmp_path / "t.csv"
        path.write_text("栏目,必填,说明\n主要诊断,是,首页口径\n", encoding="utf-8")
        template = load_template(path)
        assert template.required_names == ["主要诊断"]
        assert template.field("主要诊断").note == "首页口径"

    def test_header_names_are_configurable(self, tmp_path: Path):
        """表头完全认不出时用 columns= 显式指定（认不出仍显式报错，不静默放行）。"""
        path = tmp_path / "t.csv"
        path.write_text("甲列,乙列\n主要诊断,是\n", encoding="utf-8")
        with pytest.raises(ExtractionError) as excinfo:
            load_template(path)
        assert excinfo.value.code is ErrorCode.FRONTPAGE_TEMPLATE_COLUMN_UNKNOWN
        template = load_template(path, columns={"name": "甲列", "required": "乙列"})
        assert template.required_names == ["主要诊断"]

    def test_gb18030_template_is_readable(self, tmp_path: Path):
        """Excel 导出的 GBK 表也要能读（与院内其它表同一现实）。"""
        path = tmp_path / "t.csv"
        path.write_bytes(
            "栏位名称,是否必填,备注\n主要诊断,是,首页口径\n".encode("gb18030")
        )
        template = load_template(path)
        assert template.required_names == ["主要诊断"]

    def test_bundled_default_template_loads(self):
        """随包默认表必须可用（不设环境变量时的兜底）。"""
        template = load_template(DEFAULT_TEMPLATE_PATH)
        assert template.required_names
        assert "主要诊断" in template.required_names
        assert "离院方式" in template.required_names
        # 默认表只把本工具承诺取材覆盖的栏位列为必填，不制造满屏提示
        assert template.field("血型").required is False

    def test_default_template_is_used_when_env_not_set(self):
        template = template_from_env({})
        assert template.source == str(DEFAULT_TEMPLATE_PATH)


# —— 覆盖判定 ——


class TestCoverageFindings:
    def test_required_field_without_content_gets_dash(self, csv_template: Path):
        """必填栏无内容 → 建议按 `-` 填并留说明。"""
        template = load_template(csv_template)
        findings = coverage_findings(snapshot(cand("主要诊断", "急性化脓性阑尾炎")), template)
        by_name = {item.field_name: item for item in findings}
        assert by_name["主要诊断"].kind == "filled"
        assert by_name["离院方式"].kind == "empty"
        assert by_name["离院方式"].recommended_value == "-"
        assert "说明" in by_name["离院方式"].reason

    def test_optional_field_without_content_is_not_reported(self, csv_template: Path):
        """非必填栏缺内容 → 不拦，一条提示都不出。"""
        template = load_template(csv_template)
        findings = coverage_findings(snapshot(), template)
        optional = [item for item in findings if item.field_name == "血型"]
        assert optional and optional[0].kind == "empty"
        # 空但非必填：不进补齐清单
        fills = coverage_fill_plan(snapshot(), template)
        assert "血型" not in [item.field_name for item in fills]

    def test_fill_plan_lists_only_required_empty_fields(self, csv_template: Path):
        template = load_template(csv_template)
        fills = coverage_fill_plan(
            snapshot(cand("主要诊断", "急性化脓性阑尾炎")), template
        )
        assert [item.field_name for item in fills] == ["离院方式"]
        assert fills[0].value == "-"
        assert fills[0].reason

    def test_failed_field_is_indeterminate_not_empty(self, csv_template: Path):
        """取材失败 → 判不了，不当空值，也不给填 `-` 的建议。"""
        template = load_template(csv_template)
        snap = snapshot(
            cand("主要诊断", "急性化脓性阑尾炎"),
            cand("离院方式", None, status=FieldStatus.FAILED),
        )
        findings = {item.field_name: item for item in coverage_findings(snap, template)}
        assert findings["离院方式"].kind == "failed"
        assert findings["离院方式"].recommended_value == ""
        assert "离院方式" not in [item.field_name for item in coverage_fill_plan(snap, template)]

    def test_placeholder_value_counts_as_handled(self, csv_template: Path):
        """已按 `-` 填过的栏位不再提示。"""
        template = load_template(csv_template)
        snap = snapshot(
            cand("主要诊断", "急性化脓性阑尾炎"),
            cand("离院方式", "-"),
        )
        findings = {item.field_name: item for item in coverage_findings(snap, template)}
        assert findings["离院方式"].kind == "placeholder"

    def test_alias_satisfies_template_field(self, tmp_path: Path):
        """别名并集认：院内叫「主要手术操作」，产品叫「主要手术」，同一栏。"""
        path = tmp_path / "t.csv"
        path.write_text(
            "栏位名称,是否必填,别名\n主要手术,是,主要手术操作\n", encoding="utf-8"
        )
        template = load_template(path)
        findings = coverage_findings(snapshot(cand("主要手术操作", "阑尾切除术")), template)
        assert findings[0].kind == "filled"


# —— 规则对外行为 ——


class TestRequiredCoverageRule:
    def test_rule_is_in_default_rule_set(self):
        rule_ids = [rule.rule_id for rule in default_rules()]
        assert "R5" in rule_ids
        assert rule_ids == ["R2", "R3", "R4", "R8", "R12", "R13", "R5"]

    def test_operator_matches_spec(self):
        """判定算子与 spec.md 规则表逐字一致。"""
        assert RequiredCoverageRule().operator == OPERATOR
        assert OPERATOR == (
            "必填栏集合取自院内首页模板表（外置可更新） → 必填栏无内容时按 `-` 填并留说明；"
            "非必填栏缺内容不拦"
        )

    def test_basis_points_to_2016_spec_with_quote_kind(self):
        rule = RequiredCoverageRule()
        assert rule.basis.source_file == "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
        assert "附件1" in rule.basis.clause
        assert rule.basis.quote_kind == "要点转述"
        # 依据未逐字核对 → 经验推断 → 只提示不拦提交
        assert rule.basis_kind == "经验推断"
        assert "原文摘录" in [
            item.quote_kind for item in rule.corroborating
        ]

    def test_empty_required_field_goes_to_advisories_not_violations(self, csv_template: Path):
        """经验推断结论只进待确认清单，不拦提交。"""
        rule = RequiredCoverageRule(load_template(csv_template))
        report = GuardEngine([rule]).evaluate_candidates(
            [cand("主要诊断", "急性化脓性阑尾炎")]
        )
        assert report.violations == []
        assert [item.rule_id for item in report.advisories] == ["R5"]
        advisory = report.advisories[0]
        assert advisory.context["field"] == "离院方式"
        assert advisory.context["recommended_value"] == "-"
        assert "说明" in advisory.message

    def test_missing_required_field_is_reported(self, csv_template: Path):
        rule = RequiredCoverageRule(load_template(csv_template))
        report = GuardEngine([rule]).evaluate_candidates([])
        assert report.outcome_of("R5").status is RuleStatus.VIOLATION
        assert report.outcome_of("R5").context["empty_fields"] == ["主要诊断", "离院方式"]

    def test_failed_required_field_is_indeterminate(self, csv_template: Path):
        rule = RequiredCoverageRule(load_template(csv_template))
        report = GuardEngine([rule]).evaluate_candidates(
            [
                cand("主要诊断", "急性化脓性阑尾炎"),
                cand("离院方式", None, status=FieldStatus.FAILED),
            ]
        )
        outcome = report.outcome_of("R5")
        assert outcome.status is RuleStatus.INDETERMINATE
        assert outcome.context["failed_fields"] == ["离院方式"]

    def test_all_required_filled_passes(self, csv_template: Path):
        rule = RequiredCoverageRule(load_template(csv_template))
        report = GuardEngine([rule]).evaluate_candidates(
            [
                cand("主要诊断", "急性化脓性阑尾炎"),
                cand("离院方式", "1"),
            ]
        )
        assert report.outcome_of("R5").status is RuleStatus.PASS
        assert report.ok is True


# —— 模板表变更后回归 ——


class TestTemplateDrivenBehaviour:
    def test_two_templates_drive_different_required_sets(self, csv_template: Path, other_csv_template: Path):
        """同一套逻辑、两份模板 → 必填集合与结论都跟着变。"""
        first = load_template(csv_template)
        second = load_template(other_csv_template)
        assert first.required_names == ["主要诊断", "离院方式"]
        assert second.required_names == ["主要诊断", "血型"]

        snap = snapshot(cand("主要诊断", "急性化脓性阑尾炎"))
        first_report = GuardEngine([RequiredCoverageRule(first)]).evaluate(snap)
        second_report = GuardEngine([RequiredCoverageRule(second)]).evaluate(snap)

        assert first_report.outcome_of("R5").context["empty_fields"] == ["离院方式"]
        assert second_report.outcome_of("R5").context["empty_fields"] == ["血型"]

    def test_same_rule_class_two_templates(self, csv_template: Path, other_csv_template: Path):
        """换表不用换代码：同一个规则类，两份模板表。"""
        for path in (csv_template, other_csv_template):
            rule = RequiredCoverageRule(load_template(path))
            outcome = rule.evaluate(snapshot(cand("主要诊断", "急性化脓性阑尾炎")))
            assert outcome.rule_id == "R5"
            assert outcome.status is RuleStatus.VIOLATION


# —— 真实病历包回放 ——


class TestRealCasePackReplay:
    """真实形态病历包走产品主路径 → R5 结论。"""

    def test_demo_case_pack_replay(self):
        """adapters/file_drop → 编排器 → 守门 R5：整链跑通。"""
        from frontpage_fill.adapters.file_drop import load_case_pack
        from frontpage_fill.agent.orchestrator import ExtractionOrchestrator
        from frontpage_fill.cli import build_registry

        fixture = Path(__file__).parent / "fixtures" / "case_pack_demo"
        package = load_case_pack(fixture)
        orchestrator = ExtractionOrchestrator(
            registry=build_registry(),
            required_fields=["主要诊断", "主要手术", "离院方式"],
        )
        state = orchestrator.run(package)

        template = load_template(DEFAULT_TEMPLATE_PATH)
        report = GuardEngine([RequiredCoverageRule(template)]).evaluate(
            FieldSnapshot.from_candidates(state.candidates)
        )
        outcome = report.outcome_of("R5")
        assert outcome is not None
        assert outcome.status is RuleStatus.VIOLATION

        empty = set(outcome.context["empty_fields"])
        # 这一轮取材真取到的栏位不该被列为空
        assert "主要诊断" not in empty
        assert "主要手术" not in empty
        assert "离院方式" not in empty
        # 取不到的必填栏要落成「按 - 填并说明」的建议
        assert "住院号" in empty
        assert report.violations == []  # 经验推断 → 只进待确认清单
        assert {item.rule_id for item in report.advisories} == {"R5"}
        assert len(report.advisories) == len(empty)
        assert all(
            item.context["recommended_value"] == "-" for item in report.advisories
        )
