"""守门 R8：入出院时间格式与住院天数勾稽。

**这一栏是首页最容易「看着对、其实错」的地方**：入院时间抄成出院时间、
住院天数按年份相减跨年算成 365 天、日期只填到天没填时分 —— 病案首页在
结算清单里是必填项，天数一错，后面对账、DRG 分组、医保审核全跟着错，
而编码员在纸质首页上**根本看不出来**。守门要做的不是提醒，是把这类错挡在
提交之前，并说清错在哪一栏、该改成什么。

判定算子（与 ``spec.md`` 规则表「入出院时间与住院天数勾稽」一行逐字一致）::

    格式 YYYY-MM-DD HH:MM + 入院 < 出院 + 实际住院天数 = 出院日 - 入院日

三段拆开看：

1. **格式** —— 入院时间、出院时间都得写成 ``YYYY-MM-DD HH:MM``。
   ``YYYY-MM-DD HH:MM:SS`` 算合规（精度高于要求，不算错）；只到日期、
   斜杠分隔、用 ``T`` 连接、非法日期（2026-02-30）、压根解析不出来，
   都是**格式错**，各自给不同的改法提示。
2. **顺序** —— 入院时间必须**早于**出院时间；相等也算违规（住了一分钟
   也要占一个住院日，出院时间不晚于入院时间说得过去吗？说不通）。
3. **天数勾稽** —— 实际住院天数 = 出院日 − 入院日，按**日历日差**算。
   跨月跨年同此口径：2025-12-30 入院、2026-01-02 出院，是 **3 天**，
   不是 365 天、也不是 366 天。跨月跨年还专门单列一类说明（``boundary``），
   因为把跨年天数算错的人，多半是按年份相减或按 30 天进位算的 ——
   说明写清楚，编码员才知道要查的是年份写错还是天数抄错。

**天数口径的坑**：本项目按 ``spec.md`` 与样例病历包的口径取
``出院日 − 入院日``（**不加 1**）—— 2026-03-02 入院、2026-03-11 出院，
实际住院天数就是 9 天，与样例出院记录写的「9 天」一致。业内另有
「入院次日为第 1 天、含出院日」的加 1 口径，两种口径差 1 天；换院区复核时
以该院首页模板与结算清单口径为准，本项目口径写在 ``docs/integration/guard-time-los.md``。

**依据（文件 + 文号 + 条款）**：

- 主依据：``《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号 第八条``。
  **语料说明**：`domain/corpus/` 未收录该规范原文，本条依据取自项目
  ``spec.md`` 规则表「入出院时间与住院天数勾稽」一行；因此
  ``RuleBasis.quote_kind`` 标为 **要点转述**（不是原文逐字摘录），
  界面与报告都如实显示这个标记。院内复核时请以规范原文第八条为准。
- 旁证（**原文可查**）：``domain/dictionaries/医保结算清单字段规范.md`` §2 ——
  「入院/出院时间、科别、转科科别、实际住院天数。」这一行确认了
  **结算清单口径同样要这几个栏位**，是首页与清单对得上的那几栏。

**三态纪律**：取材失败（``failed``）→ 判不了，不当成「没填」；
来源中确无（``absent``）→ 规则不触发（必填与否由必填栏集合规则管，
那是另一条规则，不在这里重复拦）；同一栏多个不同取值 → 判不了，
不自动择一。三者与 R2 / R3 / R4 完全一致。

**为什么不做成四条规则**：格式错会让顺序与天数算不出来，顺序错会让天数
失去意义 —— 三段有先后依赖，拆成三条规则只会得到「格式错 + 顺序判不了 +
天数判不了」三条噪音。合成一条规则、按依赖顺序检查，编码员一次看到
**能确定的那几条**，而不是三条互相盖住的提示。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

from ..models import FieldStatus
from .rules import BaseRule, FieldSnapshot, RuleBasis, RuleOutcome, RuleStatus

# —— 依据（文件 + 文号 + 条款）——

#: 2016 规范：入出院时间与住院天数的填写要求在第八条。
SOURCE_SPEC_2016 = "《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号"
DOC_NUMBER_2016 = "国卫办医发〔2016〕24号"
CLAUSE_2016_ARTICLE_8 = "第八条"

#: 结算清单字段规范（旁证：这四栏在清单里同样是必填项）。
SOURCE_SETTLEMENT_FIELDS = "domain/dictionaries/医保结算清单字段规范.md"
DOC_NUMBER_SETTLEMENT = "无独立文号（国家医保局《医疗保障基金结算清单填写规范》字段摘录）"

#: 主依据 —— **要点转述**，不是原文逐字摘录（语料未收录该规范原文）。
R8_BASIS = RuleBasis(
    source_file=SOURCE_SPEC_2016,
    clause=CLAUSE_2016_ARTICLE_8,
    quote=(
        "（规范要点转述，非原文逐字摘录；语料未收录该规范原文，"
        "院内复核请以规范原文第八条为准）"
        "入院时间、出院时间按 YYYY-MM-DD HH:MM 格式填写；"
        "出院时间应晚于入院时间；"
        "实际住院天数按出院日与入院日的日历日差计算，跨月跨年同此口径。"
    ),
    doc_number=DOC_NUMBER_2016,
    quote_kind="要点转述",
)

#: 旁证 —— **原文摘录**（结算清单字段规范 §2 原文可查）。
R8_CORROBORATING = (
    RuleBasis(
        source_file=SOURCE_SETTLEMENT_FIELDS,
        clause="§2 住院诊疗信息关键字段",
        quote="入院/出院时间、科别、转科科别、实际住院天数。",
        doc_number=DOC_NUMBER_SETTLEMENT,
    ),
)

# —— 判定算子（与 spec.md 规则表逐字一致）——

OPERATOR = "格式 YYYY-MM-DD HH:MM + 入院 < 出院 + 实际住院天数 = 出院日 - 入院日"

# —— 栏位名（取并集：院内导出表列名不完全一致）——

ADMISSION_TIME_FIELDS = ("入院时间", "入院日期")
DISCHARGE_TIME_FIELDS = ("出院时间", "出院日期")
LOS_DAYS_FIELDS = ("实际住院天数", "住院天数")

# —— 时间格式 ——

#: 合规格式：``YYYY-MM-DD HH:MM``，允许带秒（``HH:MM:SS``）。
_TIMESTAMP_PATTERN = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})(?::(\d{2}))?$")
#: 只到日期 —— 缺 HH:MM。
_DATE_ONLY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
#: 斜杠分隔 —— 常见于旧导出。
_SLASH_PATTERN = re.compile(r"^\d{4}/\d{1,2}/\d{1,2}")
#: ISO 的 T 连接 —— 机器导出常见，人工填报不合规。
_T_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T")
#: 天数：整数，可带「天 / 日 / day」后缀。
_DAYS_PATTERN = re.compile(r"^(\d+)\s*(?:天|日|days?)?$", re.IGNORECASE)

# —— 违规分类 ——

#: 时间格式错（含日期非法、无法解析）。
KIND_FORMAT = "format"
#: 入院时间不早于出院时间。
KIND_ORDER = "order"
#: 实际住院天数与日历差不符（未跨月跨年）。
KIND_DAYS = "days"
#: 实际住院天数与日历差不符，且本次住院跨月 / 跨年 —— 边界算例。
KIND_BOUNDARY = "boundary"


@dataclass(frozen=True)
class TimeParse:
    """时间解析结果。``ok`` 为假时 ``reason`` 是机器可读原因码，``hint`` 是改法。"""

    ok: bool
    moment: Optional[datetime] = None
    reason: str = ""
    hint: str = ""


@dataclass(frozen=True)
class DaysParse:
    """天数解析结果。"""

    ok: bool
    days: Optional[int] = None
    reason: str = ""
    hint: str = ""


def _format_hint(text: str) -> tuple[str, str]:
    """不合规格式的原因码与改法提示（按最贴近的一种归类）。"""
    if _DATE_ONLY_PATTERN.match(text):
        return "missing_time", "只填到日期，缺 HH:MM"
    if _SLASH_PATTERN.match(text):
        return "separator", "日期分隔符须用短横线"
    if _T_PATTERN.match(text):
        return "separator", "日期与时刻之间须用空格，不用 T"
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return "missing_time", "只填到日期，缺 HH:MM"
    return "unparsable", "无法解析为 YYYY-MM-DD HH:MM"


def parse_timestamp(raw: str) -> TimeParse:
    """把入院 / 出院时间解析成时刻。

    合规只有一种形状：``YYYY-MM-DD HH:MM``（带秒也认）。其余一律解析失败，
    并给出**为什么不合规**与**怎么改** —— 格式错若只回一句「格式不对」，
    编码员还得自己猜规范长什么样。
    """
    text = (raw or "").strip()
    if not text:
        return TimeParse(False, None, "empty", "取值为空")

    matched = _TIMESTAMP_PATTERN.match(text)
    if not matched:
        reason, hint = _format_hint(text)
        return TimeParse(False, None, reason, hint)

    year, month, day, hour, minute = (int(item) for item in matched.group(1, 2, 3, 4, 5))
    second = int(matched.group(6)) if matched.group(6) else 0
    try:
        day_value = date(year, month, day)
    except ValueError:
        return TimeParse(
            False, None, "invalid_date", f"{year}-{month:02d}-{day:02d} 不是合法日期"
        )
    try:
        moment = datetime(
            day_value.year, day_value.month, day_value.day, hour, minute, second
        )
    except ValueError:
        return TimeParse(False, None, "invalid_clock", f"{hour:02d}:{minute:02d} 不是合法时刻")
    return TimeParse(True, moment)


def parse_los_days(raw: str) -> DaysParse:
    """把实际住院天数取值解析成整数天数。

    ``9`` / ``9 天`` / ``9天`` / ``9日`` 都认；小数与非数字不认 ——
    住院天数按整日计，填 ``9.5`` 说明抄错了来源，不会去四舍五入猜一个。
    """
    text = (raw or "").strip()
    if not text:
        return DaysParse(False, None, "empty", "取值为空")
    matched = _DAYS_PATTERN.match(text)
    if not matched:
        return DaysParse(False, None, "unparsable", "应为整数天数")
    return DaysParse(True, int(matched.group(1)))


def calendar_days_between(admission: datetime, discharge: datetime) -> int:
    """出院日 − 入院日的日历日差（**不加 1**）。

    跨月跨年一律按真实日历差算：2025-12-30 → 2026-01-02 是 3 天。
    这是本条规则最容易出错的地方，因此单独成函数并在测试里钉死。
    """
    return (discharge.date() - admission.date()).days


def crosses_month(admission: datetime, discharge: datetime) -> bool:
    """是否跨月（跨年必然跨月）。"""
    return (admission.year, admission.month) != (discharge.year, discharge.month)


def crosses_year(admission: datetime, discharge: datetime) -> bool:
    """是否跨年。"""
    return admission.year != discharge.year


class TimeLosConsistencyRule(BaseRule):
    """R8：入出院时间格式、入院早于出院、实际住院天数勾稽。

    三段检查**有先后依赖**：格式不过，顺序与天数都算不出来；顺序不过，
    天数没有意义。因此本规则按依赖顺序检查，把**能确定的那几条**一次讲清，
    而不是把「格式错 + 顺序判不了 + 天数判不了」三条噪音一起丢给人。

    违规分类（``context["violation_kinds"]`` 与 ``context["findings"]``）：

    - ``format`` —— 时间格式错（含日期非法、无法解析）；
    - ``order`` —— 入院时间不早于出院时间；
    - ``days`` —— 实际住院天数与日历差不符（未跨月跨年）；
    - ``boundary`` —— 实际住院天数与日历差不符，且本次住院跨月 / 跨年。
    """

    rule_id = "R8"
    title = "入出院时间与住院天数勾稽"
    operator = OPERATOR
    basis = R8_BASIS
    corroborating = R8_CORROBORATING

    # —— 取值解析辅助 ——

    @staticmethod
    def _resolve(
        snapshot: FieldSnapshot, names: tuple[str, ...], label: str
    ) -> tuple[str, str]:
        """取某一栏的取值与状态，返回 ``(取值, 状态)``。

        状态取值：``ok`` / ``missing``（来源中确无）/ ``failed``（取材失败）/
        ``ambiguous``（多个不同取值）。三态纪律与 R2 / R3 / R4 一致：
        失败不是空值，歧义不自动择一。
        """
        status = snapshot.status_of(*names)
        if status is FieldStatus.FAILED:
            return "", "failed"
        values = snapshot.values_of(*names)
        if not values:
            return "", "missing"
        if len(values) > 1:
            return values[0], "ambiguous"
        return values[0], "ok"

    # —— 判定 ——

    def evaluate(self, snapshot: FieldSnapshot) -> RuleOutcome:
        admission_raw, admission_state = self._resolve(
            snapshot, ADMISSION_TIME_FIELDS, "入院时间"
        )
        discharge_raw, discharge_state = self._resolve(
            snapshot, DISCHARGE_TIME_FIELDS, "出院时间"
        )

        # —— 前置：取材失败 → 判不了（不按空值处理）——
        failed = [
            label
            for label, state in (
                ("入院时间", admission_state),
                ("出院时间", discharge_state),
            )
            if state == "failed"
        ]
        if failed:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                f"{'、'.join(failed)}取材失败，无法判定时间与住院天数勾稽；"
                "失败不按空值处理，须先修取材。",
                failed_fields=failed,
            )

        # —— 前置：多值歧义 → 判不了（不自动择一）——
        ambiguous = [
            label
            for label, state, raw in (
                ("入院时间", admission_state, admission_raw),
                ("出院时间", discharge_state, discharge_raw),
            )
            if state == "ambiguous"
        ]
        if ambiguous:
            return self._outcome(
                RuleStatus.INDETERMINATE,
                f"{'、'.join(ambiguous)}存在多个不同取值，无法判定时间与住院天数勾稽；"
                "不自动择一，须由编码员裁定。",
                ambiguous_fields=ambiguous,
            )

        # —— 前置：来源中确无 → 规则不触发（必填与否由必填栏集合规则判定）——
        missing = [
            label
            for label, state in (
                ("入院时间", admission_state),
                ("出院时间", discharge_state),
            )
            if state == "missing"
        ]
        if missing:
            return self._outcome(
                RuleStatus.NOT_APPLICABLE,
                f"{'、'.join(missing)}在来源中确无，规则条件不成立"
                "（是否必填由必填栏集合规则判定）。",
                missing_fields=missing,
            )

        # —— 第 1 段：格式 ——
        admission = parse_timestamp(admission_raw)
        discharge = parse_timestamp(discharge_raw)
        findings: list[dict[str, Any]] = []
        for label, raw, parsed in (
            ("入院时间", admission_raw, admission),
            ("出院时间", discharge_raw, discharge),
        ):
            if parsed.ok:
                continue
            findings.append(
                {
                    "kind": KIND_FORMAT,
                    "field": label,
                    "value": raw,
                    "reason": parsed.reason,
                    "expected": "YYYY-MM-DD HH:MM",
                    "message": (
                        f"{label}「{raw}」不符合规范要求的 YYYY-MM-DD HH:MM 格式"
                        f"（{parsed.hint}）；请从住院登记补齐后重新提交。"
                    ),
                }
            )
        if findings:
            return self._violation_outcome(findings, admission_raw, discharge_raw)

        assert admission.moment is not None and discharge.moment is not None

        # —— 第 2 段：顺序（入院 < 出院）——
        if admission.moment >= discharge.moment:
            findings.append(
                {
                    "kind": KIND_ORDER,
                    "field": "出院时间",
                    "value": discharge_raw,
                    "admission_value": admission_raw,
                    "expected": "出院时间晚于入院时间",
                    "message": (
                        f"出院时间「{discharge_raw}」不晚于入院时间「{admission_raw}」；"
                        "规范要求出院时间晚于入院时间，请核对两栏是否写反或抄错。"
                    ),
                }
            )
            return self._violation_outcome(findings, admission_raw, discharge_raw)

        # —— 第 3 段：实际住院天数勾稽 ——
        days_raw, days_state = self._resolve(snapshot, LOS_DAYS_FIELDS, "实际住院天数")
        if days_state == "failed":
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "实际住院天数取材失败，无法做天数勾稽；失败不按空值处理。",
                failed_fields=["实际住院天数"],
            )
        if days_state == "ambiguous":
            return self._outcome(
                RuleStatus.INDETERMINATE,
                "实际住院天数存在多个不同取值，无法做天数勾稽；不自动择一。",
                ambiguous_fields=["实际住院天数"],
            )
        if days_state == "missing":
            return self._outcome(
                RuleStatus.PASS,
                "入院时间、出院时间格式与顺序均合规；实际住院天数在来源中确无，"
                "天数勾稽未执行（是否必填由必填栏集合规则判定）。",
                admission_time=admission_raw,
                discharge_time=discharge_raw,
                los_days_checked=False,
            )

        days = parse_los_days(days_raw)
        expected_days = calendar_days_between(admission.moment, discharge.moment)
        if not days.ok:
            findings.append(
                {
                    "kind": KIND_DAYS,
                    "field": "实际住院天数",
                    "value": days_raw,
                    "reason": days.reason,
                    "expected_days": expected_days,
                    "message": (
                        f"实际住院天数「{days_raw}」无法解析为天数（{days.hint}）；"
                        f"本次住院按出院日减入院日应为 {expected_days} 天，请按日历差填写。"
                    ),
                }
            )
            return self._violation_outcome(findings, admission_raw, discharge_raw)

        if days.days != expected_days:
            cross_month = crosses_month(admission.moment, discharge.moment)
            cross_year = crosses_year(admission.moment, discharge.moment)
            if cross_year:
                scope = "跨年"
                formula = (
                    "跨年须按日历日差计算（出院日 − 入院日），"
                    "不得按年份相减取 365 / 366 天"
                )
            elif cross_month:
                scope = "跨月"
                formula = "跨月须按日历日差计算，不得按每月 30 天进位"
            else:
                scope = ""
                formula = ""
            message = (
                f"实际住院天数填 {days.days} 天，按出院日 {discharge_raw[:10]} 减入院日 "
                f"{admission_raw[:10]} 应为 {expected_days} 天"
            )
            if scope:
                message += f"；本次住院{scope}，{formula}"
            message += "，请按日历差改正。"
            findings.append(
                {
                    "kind": KIND_BOUNDARY if scope else KIND_DAYS,
                    "field": "实际住院天数",
                    "value": days_raw,
                    "expected_days": expected_days,
                    "actual_days": days.days,
                    "crosses_month": cross_month,
                    "crosses_year": cross_year,
                    "message": message,
                }
            )
            return self._violation_outcome(findings, admission_raw, discharge_raw)

        return self._outcome(
            RuleStatus.PASS,
            f"入出院时间格式与顺序合规，实际住院天数 {days.days} 天与日历差一致。",
            admission_time=admission_raw,
            discharge_time=discharge_raw,
            los_days=days.days,
            expected_days=expected_days,
            crosses_month=crosses_month(admission.moment, discharge.moment),
            crosses_year=crosses_year(admission.moment, discharge.moment),
            los_days_checked=True,
        )

    # —— 违规汇总 ——

    def _violation_outcome(
        self,
        findings: list[dict[str, Any]],
        admission_raw: str,
        discharge_raw: str,
    ) -> RuleOutcome:
        """把若干条发现合成一条违规结论（依据与条款号随违规一起带出）。"""
        return self._outcome(
            RuleStatus.VIOLATION,
            "；".join(item["message"] for item in findings),
            findings=findings,
            violation_kinds=[item["kind"] for item in findings],
            admission_time=admission_raw,
            discharge_time=discharge_raw,
        )


def default_time_los_rule() -> TimeLosConsistencyRule:
    """本模块单独出一条规则时用（与 ``guard.rules.default_rules`` 同契约）。"""
    return TimeLosConsistencyRule()
