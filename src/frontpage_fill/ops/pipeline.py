"""跑单流水线：取材 → 候选 → 守门 → 轨迹（CLI 与提交链路共用一份实现）。

CLI 运维通道（``cli.py`` 的 ``run`` / ``extract`` / ``export``）与端到端提交
链路（``ops/submit_flow.py``）走的是**同一段**取材与守门代码。两处各写一遍，
迟早长得不一样；而长得不一样的守门等于没有守门 —— 提交链路那边以为拦住了，
运维通道那边其实放过去了。

因此本模块只放**两边都要用的东西**：

- :func:`extract_state` —— 跑一遍取材，返回 ``(病历包, 编排状态, 未收敛异常)``；
- :func:`candidate_rows` / :func:`write_candidates_csv` —— 候选 CSV 的行与落盘；
- :func:`caliber_guardrail` —— 口径护栏结论（清单口径 ≠ 首页口径）；
- :func:`build_trace_document` —— 取材轨迹文档（唯一一份形状）；
- :func:`write_guard_report` —— 守门报告落盘。

编排未收敛**不是**「取不到就退出」：已取到的候选对编码员仍然有用，因此把状态
与缺口字段清单带回来，由调用方决定怎么报。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Optional

from ..agent.orchestrator import ExtractionOrchestrator
from ..agent.registry import build_default_registry
from ..agent.trace import build_extraction_trace
from ..errors import NotConvergedError
from ..guard import GuardEngine, GuardReport
from ..models import CasePackage
from ..tools.guardrail import caliber_guardrail_summary

#: 取材的必填栏目（收敛条件）。CLI 运维通道与提交链路同一口径。
REQUIRED_FIELDS: tuple[str, ...] = ("主要诊断", "主要手术", "离院方式")

#: 候选 CSV 的列（``frontpage-candidates.csv`` 的表头）。
CSV_COLUMNS: list[str] = [
    "字段名",
    "候选值",
    "状态",
    "出处文书",
    "出处定位",
    "行号",
    "字符区间",
    "原文句",
    "依据",
    "依据类型",
    "置信",
    "来源工具",
    "备注",
    "口径冲突",
    "来源冲突",
]


def extract_state(
    package: CasePackage,
) -> tuple[CasePackage, Any, Optional[NotConvergedError]]:
    """跑一遍取材，返回 ``(病历包, 编排状态, 未收敛异常)``。

    入参是**已经取好的病历包**而不是路径：三种取数形态取回来的都是同一个
    ``CasePackage``（见 ``ops/inbound.py``），编排这一层与形态无关 ——
    换形态换的是「从哪里取」，不是「怎么编排」。
    """
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=list(REQUIRED_FIELDS),
    )
    try:
        state = orchestrator.run(package)
    except NotConvergedError as err:
        return package, err.state, err
    return package, state, None


def candidate_rows(state: Any) -> list[dict[str, Any]]:
    """候选 → 候选 CSV 的行（口径冲突 / 来源冲突两列一并标上）。"""
    rows: list[dict[str, Any]] = []
    caliber_fields = {str(conflict.get("field_name")) for conflict in state.conflicts}
    source_conflict_fields = {str(conflict.get("field_name")) for conflict in state.source_conflicts}
    for candidate in state.candidates:
        evidence = candidate.evidence
        rows.append(
            {
                "字段名": candidate.field_name,
                "候选值": candidate.value or "",
                "状态": candidate.status.value,
                "出处文书": evidence.doc_type if evidence else "",
                "出处定位": evidence.locator() if evidence else "",
                "行号": evidence.line_no if evidence else "",
                "字符区间": f"{evidence.char_start}-{evidence.char_end}" if evidence else "",
                "原文句": evidence.quote if evidence else "",
                "依据": candidate.basis,
                "依据类型": candidate.basis_kind,
                "置信": candidate.confidence,
                "来源工具": candidate.source_tool,
                "备注": candidate.note,
                "口径冲突": (
                    "是（须人工裁定）"
                    if candidate.needs_adjudication and candidate.field_name in caliber_fields
                    else ""
                ),
                "来源冲突": "是（须人工裁定）" if candidate.field_name in source_conflict_fields else "",
            }
        )
    return rows


def write_candidates_csv(rows: list[dict[str, Any]], path: Path) -> Path:
    """候选 CSV 落盘（UTF-8-BOM：Excel 双击可直接打开，不乱码）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def caliber_guardrail(package: CasePackage) -> dict[str, Any]:
    """口径护栏结论（清单口径 ≠ 首页口径）。"""
    return caliber_guardrail_summary(package)


def build_trace_document(
    package: CasePackage,
    state: Any,
    guardrail: dict[str, Any],
) -> dict[str, Any]:
    """取材轨迹文档（``extract`` / ``run`` / ``export`` / 提交链路共用一份形状）。"""
    return build_extraction_trace(package, state, guardrail)


def evaluate_guard(state: Any) -> GuardReport:
    """按候选集跑守门规则（R2 / R3 / R4 / R8 / R12 / R13 / R5）。"""
    return GuardEngine().evaluate_candidates(state.candidates)


def guard_report_document(
    package: CasePackage,
    guard_report: GuardReport,
    guardrail: dict[str, Any],
    *,
    operator: str = "",
) -> dict[str, Any]:
    """守门报告文档（``run`` 与提交链路落同一份形状）。"""
    return {
        "inpatient_no": package.inpatient_no,
        "case_no": package.case_no,
        "operator": operator,
        "caliber_guardrail": guardrail,
        **guard_report.to_dict(),
    }


def write_guard_report(
    path: Path,
    package: CasePackage,
    guard_report: GuardReport,
    guardrail: dict[str, Any],
    *,
    operator: str = "",
) -> Path:
    """守门报告落盘。"""
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            guard_report_document(
                package,
                guard_report,
                guardrail,
                operator=operator,
            ),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


__all__ = [
    "CSV_COLUMNS",
    "REQUIRED_FIELDS",
    "build_trace_document",
    "caliber_guardrail",
    "candidate_rows",
    "evaluate_guard",
    "extract_state",
    "guard_report_document",
    "write_candidates_csv",
    "write_guard_report",
]
