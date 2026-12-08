"""守门层：确定性规则引擎。

守门规则只做两件事 —— 拦住不合规的提交、把不合规的原因连同依据原文讲清楚。
模型给候选、编码员做决定，守门只回答「这份首页按规则能不能过」。

对外入口：

- :class:`GuardEngine` —— 规则按序执行，输出违规列表；
- :func:`default_rules` —— 本轮落地的 R2 / R3 / R4 / R8 / R12 / R13 / R5 七条规则。

依据一律来自 ``domain/`` 下的官方文件与案例集，规则里带**文件 + 文号 + 条款 +
原文摘录**；没有依据的判断不进硬规则，标「经验推断」进待确认清单。
摘录性质由 ``RuleBasis.quote_kind`` 如实标出（``原文摘录`` / ``要点转述``），
**要点转述不得冒充原文**。
"""

from .rules import (
    RuleBasis,
    RuleOutcome,
    RuleStatus,
    GuardEngine,
    GuardReport,
    Violation,
    FieldSnapshot,
    BaseRule,
    MainDiagnosisUniqueRule,
    MainOperationUniqueRule,
    DischargeMethodLinkRule,
    default_rules,
)
from .icd_layers import (
    AgeParse,
    BusinessLayer,
    BusinessRuleTable,
    CodeCheck,
    CodeEntry,
    DiagnosisIcdLayerRule,
    IcdLayerChecker,
    IcdLayerRule,
    LayerFinding,
    LayerReport,
    LayerResult,
    MappingLayer,
    OperationIcdLayerRule,
    StructureLayer,
    business_rules_from_env,
    build_case_context,
    collect_code_entries,
    default_icd_layer_rules,
    load_business_rules,
    parse_age,
    split_name_code,
)
from .time_los import (
    DaysParse,
    TimeLosConsistencyRule,
    TimeParse,
    calendar_days_between,
    crosses_month,
    crosses_year,
    parse_los_days,
    parse_timestamp,
)
from .coverage import (
    CoverageFill,
    CoverageFinding,
    FrontpageTemplate,
    RequiredCoverageRule,
    TemplateField,
    coverage_fill_plan,
    coverage_findings,
    load_template,
    template_from_env,
)

__all__ = [
    "RuleBasis",
    "RuleOutcome",
    "RuleStatus",
    "GuardEngine",
    "GuardReport",
    "Violation",
    "FieldSnapshot",
    "BaseRule",
    "MainDiagnosisUniqueRule",
    "MainOperationUniqueRule",
    "DischargeMethodLinkRule",
    "DaysParse",
    "TimeLosConsistencyRule",
    "TimeParse",
    "AgeParse",
    "BusinessLayer",
    "BusinessRuleTable",
    "CodeCheck",
    "CodeEntry",
    "DiagnosisIcdLayerRule",
    "IcdLayerChecker",
    "IcdLayerRule",
    "LayerFinding",
    "LayerReport",
    "LayerResult",
    "MappingLayer",
    "OperationIcdLayerRule",
    "StructureLayer",
    "business_rules_from_env",
    "build_case_context",
    "collect_code_entries",
    "calendar_days_between",
    "crosses_month",
    "crosses_year",
    "default_icd_layer_rules",
    "load_business_rules",
    "parse_age",
    "parse_los_days",
    "parse_timestamp",
    "split_name_code",
    "CoverageFill",
    "CoverageFinding",
    "FrontpageTemplate",
    "RequiredCoverageRule",
    "TemplateField",
    "coverage_fill_plan",
    "coverage_findings",
    "load_template",
    "template_from_env",
    "default_rules",
]
