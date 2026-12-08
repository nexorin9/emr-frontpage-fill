"""守门规则 R8：入出院时间格式与住院天数勾稽的验收用例。

本任务锁住六条不变量：

1. **四类违规各有明确说明**：格式错 / 顺序错 / 天数不符 / 跨月跨年边界，
   每条都说清「错在哪一栏、该怎么改」，不是一句「格式不对」。
2. **依据可查**：违规返回带文件 + 文号（国卫办医发〔2016〕24号）+ 条款号
   （第八条）+ 摘录；并如实标出该摘录是**要点转述**而非原文。
3. **跨年按日历差**：2025-12-30 入院、2026-01-02 出院是 3 天，不是 365 天。
4. **失败不等于空值**：取材失败 → 判不了；来源中确无 → 规则不触发；
   多值歧义 → 判不了，不自动择一。
5. **判定可复现**：纯确定性算子，同一份候选集每次结论一样。
6. **口径与 spec.md 逐字一致**：判定算子字符串与规则表那一行相同。
"""

from __future__ import annotations

import json
from typing import Optional

import pytest

from frontpage_fill.guard.rules import (
    FieldSnapshot,
    GuardEngine,
    RuleStatus,
    default_rules,
)
from frontpage_fill.guard.time_los import (
    KIND_BOUNDARY,
    KIND_DAYS,
    KIND_FORMAT,
    KIND_ORDER,
    OPERATOR,
    TimeLosConsistencyRule,
    calendar_days_between,
    crosses_month,
    crosses_year,
    parse_los_days,
    parse_timestamp,
)
from frontpage_fill.models import FieldCandidate, FieldStatus


# —— 构造候选 ——


def cand(
    field_name: str,
    value: Optional[str],
    *,
    status: FieldStatus = FieldStatus.FILLED,
    source_tool: str = "structured_source",
) -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=value,
        status=status,
        basis="测试夹具",
        source_tool=source_tool,
    )


def evaluate(*candidates: FieldCandidate):
    rule = TimeLosConsistencyRule()
    return rule.evaluate(FieldSnapshot.from_candidates(candidates))


def kinds(outcome) -> list[str]:
    return list(outcome.context.get("violation_kinds") or [])


def findings(outcome) -> list[dict]:
    return list(outcome.context.get("findings") or [])


# —— 一、时间格式 ——


class TestTimeFormatViolation:
    rule = TimeLosConsistencyRule()

    def test_violation_when_time_only_to_date(self):
        """格式错①：只填到日期，缺 HH:MM。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_FORMAT]
        finding = findings(outcome)[0]
        assert finding["field"] == "入院时间"
        assert finding["reason"] == "missing_time"
        assert "YYYY-MM-DD HH:MM" in finding["expected"]
        assert "缺 HH:MM" in finding["message"]
        assert "入院时间" in outcome.message

    def test_violation_when_slash_separator(self):
        """格式错②：斜杠分隔。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026/03/11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_FORMAT]
        finding = findings(outcome)[0]
        assert finding["field"] == "出院时间"
        assert finding["reason"] == "separator"
        assert "短横线" in finding["message"]

    def test_violation_when_date_does_not_exist(self):
        """格式错③：日期不存在（2026 年 2 月没有 30 日）。"""
        outcome = evaluate(
            cand("入院时间", "2026-02-30 08:00"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_FORMAT]
        finding = findings(outcome)[0]
        assert finding["reason"] == "invalid_date"
        assert "不是合法日期" in finding["message"]

    def test_violation_when_value_not_parsable(self):
        """格式错④：压根解析不出来。"""
        outcome = evaluate(
            cand("入院时间", "昨天下午"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_FORMAT]
        finding = findings(outcome)[0]
        assert finding["reason"] == "unparsable"
        assert "无法解析" in finding["message"]

    def test_seconds_precision_is_accepted(self):
        """秒级精度高于要求，不算格式错。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20:33"),
            cand("出院时间", "2026-03-11 11:05:00"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.PASS

    def test_both_times_reported_in_one_pass(self):
        """两栏都格式错时一次列全，不是一个一个报。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02"),
            cand("出院时间", "2026/03/11"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_FORMAT, KIND_FORMAT]
        assert {item["field"] for item in findings(outcome)} == {"入院时间", "出院时间"}


# —— 二、入院早于出院 ——


class TestTimeOrderViolation:
    def test_violation_when_discharge_before_admission(self):
        """顺序错①：出院早于入院。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-11 11:05"),
            cand("出院时间", "2026-03-02 09:20"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_ORDER]
        finding = findings(outcome)[0]
        assert finding["field"] == "出院时间"
        assert "不晚于入院时间" in finding["message"]
        assert "写反" in finding["message"]

    def test_violation_when_equal(self):
        """顺序错②：入院时间与出院时间相同。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-02 09:20"),
            cand("实际住院天数", "0 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_ORDER]

    def test_order_checked_before_days_check(self):
        """顺序错时不再报天数错 —— 天数在顺序不成立时没有意义。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-11 11:05"),
            cand("出院时间", "2026-03-02 09:20"),
            cand("实际住院天数", "365 天"),
        )
        assert kinds(outcome) == [KIND_ORDER]


# —— 三、实际住院天数勾稽 ——


class TestLosDaysReconciliation:
    def test_pass_when_days_match_calendar_difference(self):
        """正例：2026-03-02 入院、2026-03-11 出院 = 9 天。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["los_days"] == 9
        assert outcome.context["expected_days"] == 9
        assert outcome.context["los_days_checked"] is True

    def test_violation_when_days_mismatch(self):
        """天数不符：填 8 天，应为 9 天。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "8 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_DAYS]
        finding = findings(outcome)[0]
        assert finding["expected_days"] == 9
        assert finding["actual_days"] == 8
        assert "应为 9 天" in finding["message"]

    def test_violation_when_days_value_not_parsable(self):
        """天数栏填了非整数 —— 不猜、不四舍五入，直接报。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9.5 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_DAYS]
        finding = findings(outcome)[0]
        assert finding["reason"] == "unparsable"
        assert "整数天数" in finding["message"]

    def test_days_missing_is_not_a_violation(self):
        """实际住院天数来源中确无 → 规则不触发（必填与否是另一条规则的事）。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", None, status=FieldStatus.ABSENT),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["los_days_checked"] is False


# —— 四、跨月跨年边界 ——


class TestMonthAndYearBoundary:
    def test_pass_when_cross_year_days_use_calendar_difference(self):
        """跨年正例：2025-12-30 → 2026-01-02 是 3 天，不是 365 天。"""
        outcome = evaluate(
            cand("入院时间", "2025-12-30 08:00"),
            cand("出院时间", "2026-01-02 10:00"),
            cand("实际住院天数", "3 天"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["expected_days"] == 3
        assert outcome.context["crosses_year"] is True
        assert outcome.context["crosses_month"] is True

    def test_violation_when_cross_year_days_computed_by_year_subtraction(self):
        """跨年边界错例：把跨年天数按年份相减算成 365 天。"""
        outcome = evaluate(
            cand("入院时间", "2025-12-30 08:00"),
            cand("出院时间", "2026-01-02 10:00"),
            cand("实际住院天数", "365 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_BOUNDARY]
        finding = findings(outcome)[0]
        assert finding["crosses_year"] is True
        assert finding["expected_days"] == 3
        assert "跨年" in finding["message"]
        assert "日历日差" in finding["message"]
        assert "365 / 366" in finding["message"]

    def test_violation_when_cross_month_days_counted_by_30(self):
        """跨月边界错例：2026-01-30 → 2026-02-03 是 4 天，不是按 30 天进位算。"""
        outcome = evaluate(
            cand("入院时间", "2026-01-30 09:00"),
            cand("出院时间", "2026-02-03 11:00"),
            cand("实际住院天数", "1 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION
        assert kinds(outcome) == [KIND_BOUNDARY]
        finding = findings(outcome)[0]
        assert finding["expected_days"] == 4
        assert finding["crosses_year"] is False
        assert "跨月" in finding["message"]

    def test_pass_when_cross_month_days_correct(self):
        outcome = evaluate(
            cand("入院时间", "2026-01-30 09:00"),
            cand("出院时间", "2026-02-03 11:00"),
            cand("实际住院天数", "4 天"),
        )
        assert outcome.status is RuleStatus.PASS
        assert outcome.context["crosses_month"] is True
        assert outcome.context["crosses_year"] is False

    def test_calendar_helpers(self):
        """日历差与跨月跨年判定本身也钉死。"""
        admission = parse_timestamp("2025-12-30 08:00").moment
        discharge = parse_timestamp("2026-01-02 10:00").moment
        assert calendar_days_between(admission, discharge) == 3
        assert crosses_month(admission, discharge) is True
        assert crosses_year(admission, discharge) is True

        same_month_admission = parse_timestamp("2026-03-02 09:20").moment
        same_month_discharge = parse_timestamp("2026-03-11 11:05").moment
        assert calendar_days_between(same_month_admission, same_month_discharge) == 9
        assert crosses_month(same_month_admission, same_month_discharge) is False
        assert crosses_year(same_month_admission, same_month_discharge) is False


# —— 五、依据 ——


class TestR8Basis:
    def test_violation_carries_doc_number_and_clause(self):
        """违规返回带依据文件 + 文号 + 条款号。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "8 天"),
        )
        assert outcome.status is RuleStatus.VIOLATION

        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [
                cand("主要诊断", "急性化脓性阑尾炎"),
                cand("入院时间", "2026-03-02 09:20"),
                cand("出院时间", "2026-03-11 11:05"),
                cand("实际住院天数", "8 天"),
            ]
        )
        violation = next(item for item in report.violations if item.rule_id == "R8")
        assert "国卫办医发〔2016〕24号" in violation.basis_text()
        assert "第八条" in violation.basis_text()
        assert "住院病案首页数据填写质量规范" in violation.basis_text()
        # 旁证来自语料里的结算清单字段规范（原文可查）。
        assert "医保结算清单字段规范.md" in violation.basis_text()

    def test_basis_quote_kind_is_honest(self):
        """主依据是**要点转述**（语料未收录该规范原文），不得冒充原文摘录。"""
        rule = TimeLosConsistencyRule()
        assert rule.basis.quote_kind == "要点转述"
        assert "要点转述" in rule.basis.quote
        assert rule.basis.source_file.endswith("国卫办医发〔2016〕24号")
        assert rule.basis.clause == "第八条"
        assert rule.basis.doc_number == "国卫办医发〔2016〕24号"
        # 旁证是原文摘录。
        assert rule.corroborating[0].quote_kind == "原文摘录"
        assert rule.corroborating[0].source_file == "domain/dictionaries/医保结算清单字段规范.md"

    def test_operator_matches_spec(self):
        """判定算子与 spec.md 规则表逐字一致。"""
        assert TimeLosConsistencyRule().operator == (
            "格式 YYYY-MM-DD HH:MM + 入院 < 出院 + 实际住院天数 = 出院日 - 入院日"
        )
        assert OPERATOR == (
            "格式 YYYY-MM-DD HH:MM + 入院 < 出院 + 实际住院天数 = 出院日 - 入院日"
        )

    def test_rule_is_in_default_rule_set(self):
        """R8 接进默认规则集，引擎按序执行到它。"""
        assert "R8" in [rule.rule_id for rule in default_rules()]
        engine = GuardEngine()
        # 规则集按落地的先后排：R12 / R13（编码三层校验，任务 33）接在 R8 之后，
        # R5（必填栏覆盖，任务 34）排在最后。
        assert engine.rule_ids() == ["R2", "R3", "R4", "R8", "R12", "R13", "R5"]
        report = engine.evaluate_candidates(
            [
                cand("主要诊断", "急性化脓性阑尾炎"),
                cand("入院时间", "2026-03-02 09:20"),
                cand("出院时间", "2026-03-11 11:05"),
                cand("实际住院天数", "8 天"),
            ]
        )
        assert not report.ok
        assert {item.rule_id for item in report.violations} == {"R8"}
        payload = json.dumps(report.to_dict(), ensure_ascii=False)
        assert "国卫办医发〔2016〕24号" in payload
        assert "第八条" in payload

    def test_report_is_serialisable_with_findings(self):
        engine = GuardEngine()
        report = engine.evaluate_candidates(
            [
                cand("入院时间", "2026-03-02"),
                cand("出院时间", "2026-03-11 11:05"),
                cand("实际住院天数", "9 天"),
            ]
        )
        payload = json.loads(json.dumps(report.to_dict(), ensure_ascii=False))
        violation = next(item for item in payload["violations"] if item["rule_id"] == "R8")
        assert violation["context"]["violation_kinds"] == ["format"]
        assert violation["context"]["findings"][0]["field"] == "入院时间"


# —— 六、三态纪律 ——


class TestR8Tristate:
    def test_failed_field_is_indeterminate_not_empty(self):
        """取材失败 → 判不了，不当成「没填」。"""
        outcome = evaluate(
            cand("入院时间", None, status=FieldStatus.FAILED),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.INDETERMINATE
        assert outcome.context["failed_fields"] == ["入院时间"]
        assert "失败不按空值处理" in outcome.message

    def test_absent_field_makes_rule_not_applicable(self):
        """来源中确无 → 规则不触发，不是违规。"""
        outcome = evaluate(
            cand("入院时间", None, status=FieldStatus.ABSENT),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.NOT_APPLICABLE
        assert outcome.context["missing_fields"] == ["入院时间"]

    def test_ambiguous_values_are_indeterminate(self):
        """同一栏两个不同取值 → 判不了，不自动择一。"""
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("入院时间", "2026-03-03 09:20", source_tool="doc_extract"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", "9 天"),
        )
        assert outcome.status is RuleStatus.INDETERMINATE
        assert outcome.context["ambiguous_fields"] == ["入院时间"]
        assert "不自动择一" in outcome.message

    def test_failed_days_field_is_indeterminate(self):
        outcome = evaluate(
            cand("入院时间", "2026-03-02 09:20"),
            cand("出院时间", "2026-03-11 11:05"),
            cand("实际住院天数", None, status=FieldStatus.FAILED),
        )
        assert outcome.status is RuleStatus.INDETERMINATE
        assert outcome.context["failed_fields"] == ["实际住院天数"]


# —— 七、解析器单元 ——


class TestParsers:
    @pytest.mark.parametrize(
        "raw,expected_days",
        [
            ("9", 9),
            ("9 天", 9),
            ("9天", 9),
            ("9日", 9),
            (" 9 ", 9),
        ],
    )
    def test_parse_los_days_accepts_common_forms(self, raw, expected_days):
        parsed = parse_los_days(raw)
        assert parsed.ok is True
        assert parsed.days == expected_days

    @pytest.mark.parametrize("raw", ["", "   ", "9.5", "九", "9天半", "-3"])
    def test_parse_los_days_rejects_bad_forms(self, raw):
        parsed = parse_los_days(raw)
        assert parsed.ok is False
        assert parsed.days is None
        assert parsed.reason

    @pytest.mark.parametrize(
        "raw,reason",
        [
            ("", "empty"),
            ("2026-03-02", "missing_time"),
            ("2026/03/02 09:20", "separator"),
            ("2026-03-02T09:20", "separator"),
            ("2026-13-02 09:20", "invalid_date"),
            ("2026-02-30 09:20", "invalid_date"),
            ("2026-03-02 25:20", "invalid_clock"),
            ("昨天", "unparsable"),
        ],
    )
    def test_parse_timestamp_rejects_bad_forms(self, raw, reason):
        parsed = parse_timestamp(raw)
        assert parsed.ok is False
        assert parsed.reason == reason
        assert parsed.hint

    def test_parse_timestamp_accepts_canonical_and_seconds(self):
        assert parse_timestamp("2026-03-02 09:20").ok is True
        assert parse_timestamp("2026-03-02 09:20:45").ok is True
        assert parse_timestamp("2026-03-02 09:20").moment.hour == 9
