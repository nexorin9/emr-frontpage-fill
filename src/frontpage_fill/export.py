"""三件套导出：病案首页填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON。

编码员填完一份首页，交出去的不应该只是「填过了」，而是**三样能被人核对的东西**：

1. **病案首页填报表（xlsx）** —— 质控岗打开就能按栏看：这一栏填了什么、
   出自哪份文书第几行第几个字、依据是哪一条、待不需要人工裁定。
2. **逐字段审计行（csv）** —— 「这一栏为什么填成这个」的凭据：候选值、最终值、
   动作、确认人、确认时间、变更原因，一行一栏。
3. **取材轨迹（JSON）** —— 这次取材做了什么：工具调用、模型调用、耗时、
   token、请求 id、是否降级。

三样东西**同批落盘**，文件名带住院号与提交版本 —— 与幂等键同源，因此
「哪一次提交对应哪一份产物」不需要靠时间对齐。

**候选态 vs 已确认态（本模块唯一需要读代码才知道的差别）**：

- 编码员还没逐条确认时，审计行 CSV 里落的是**候选态**行：动作列写
  「未确认（候选态）」，确认人与确认时间留空。它**不是**「谁确认过」的证据，
  谁拿到这份 CSV 都该看得懂这一点 —— 所以那一列不写成「采纳」。
- 确认过之后导出，CSV 里落的是**审计台账**原样（来自 ``AuditLedger``），
  动作、确认人、确认时间都是真的。

绝不做的事：把没确认过的候选写成「已确认」交出去 —— 那正是本产品
整轮都在防的那件事（未确认字段不进提交体），导出环节不能自己破自己的规矩。
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from .audit.ledger import AUDIT_COLUMNS, AuditLedger, AuditRow
from .models import FieldCandidate
from .tristate import resolve_outcomes

#: 病案首页填报表（xlsx）的列序与列宽（Excel 字符宽度）。
#: 列宽按内容长度估：原文句与出处定位最长，给宽些；行号与置信窄些。
FRONTPAGE_SHEET_COLUMNS: tuple[tuple[str, int], ...] = (
    ("字段名", 16),
    ("取值", 34),
    ("取值状态", 12),
    ("确认状态", 12),
    ("出处文书", 18),
    ("出处定位", 40),
    ("行号", 8),
    ("字符区间", 12),
    ("原文句", 46),
    ("依据", 30),
    ("依据类型", 10),
    ("置信", 8),
    ("待人工裁定", 12),
    ("备注", 30),
)

#: 候选态审计行的动作列取值（**不是**「采纳」—— 没人确认过）。
CANDIDATE_ACTION = "未确认（候选态）"

#: 候选态审计行的变更原因说明。
CANDIDATE_REASON = "本批尚未经人工确认，导出为候选态"


@dataclass(frozen=True)
class ExportArtifacts:
    """一批导出产物的落盘位置。"""

    xlsx_path: Path
    audit_path: Path
    trace_path: Path
    field_count: int = 0
    audit_rows: int = 0
    confirmed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "xlsx": str(self.xlsx_path),
            "audit_csv": str(self.audit_path),
            "trace_json": str(self.trace_path),
            "field_count": int(self.field_count),
            "audit_rows": int(self.audit_rows),
            "confirmed": bool(self.confirmed),
        }


def candidate_to_row(
    candidate: FieldCandidate,
    *,
    confirmed_fields: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """一条候选 → 填报表的一行（中文列名，与 xlsx 列序一致）。"""
    evidence = candidate.evidence
    confirmed = set(confirmed_fields or ())
    return {
        "字段名": candidate.field_name,
        "取值": candidate.value or "",
        "取值状态": candidate.status.value,
        "确认状态": "已确认" if candidate.field_name in confirmed else "未确认",
        "出处文书": evidence.doc_type if evidence else "",
        "出处定位": evidence.locator() if evidence else "",
        "行号": evidence.line_no if evidence else "",
        "字符区间": f"{evidence.char_start}-{evidence.char_end}" if evidence else "",
        "原文句": evidence.quote if evidence else "",
        "依据": candidate.basis,
        "依据类型": candidate.basis_kind,
        "置信": candidate.confidence,
        "待人工裁定": "是" if candidate.needs_adjudication else "",
        "备注": candidate.note,
    }


def candidate_audit_rows(candidates: Iterable[FieldCandidate]) -> list[AuditRow]:
    """候选 → **候选态**审计行（每栏一行）。

    这不是「审计行」的真身（真身是 ``AuditLedger`` 里带确认人的那些行），
    而是把候选摊成同一张表的样子，好让「还没确认」这件事在导出的 CSV 里
    **看得见**：动作列写「未确认（候选态）」，确认人与确认时间留空。

    一栏只出一行（取该栏的主候选）：首页是一栏一行，多条候选是同一栏的
    旁证与冲突，并成多行会让「这一栏填了什么」看不明白。
    """
    rows: list[AuditRow] = []
    for candidate in primary_candidates(candidates):
        evidence = candidate.evidence
        rows.append(
            AuditRow(
                field_name=candidate.field_name,
                field_value=candidate.value or "",
                candidate_value=candidate.value or "",
                action=CANDIDATE_ACTION,
                status=candidate.status.value,
                failure_kind=(
                    candidate.failure_cause.value if candidate.failure_cause else ""
                ),
                source_doc=evidence.doc_type if evidence else "",
                source_locator=evidence.locator() if evidence else "",
                quote=evidence.quote if evidence else "",
                basis=candidate.basis,
                model_call_id=candidate.source_tool,
                confirmed_by="",
                confirmed_at="",
                change_reason=CANDIDATE_REASON,
            )
        )
    return rows


def primary_candidates(candidates: Iterable[FieldCandidate]) -> list[FieldCandidate]:
    """每栏取**主候选**（终态所依据的那条）。

    口径与确认闸门、界面、提交体一致（``tristate.resolve_outcomes``）——
    导出的填报表、界面显示的那条、提交体送出的那条，必须永远是同一条。
    """
    items = list(candidates)
    outcomes = resolve_outcomes(items)
    primaries: list[FieldCandidate] = []
    for outcome in outcomes.values():
        if outcome.candidate is not None:
            primaries.append(outcome.candidate)
    return primaries


def export_frontpage_xlsx(
    rows: Sequence[Mapping[str, Any]],
    path: "str | Path",
    *,
    sheet_title: str = "病案首页填报表",
) -> Path:
    """导出病案首页填报表 xlsx。

    表头**冻结**（粘性表头）、列宽按内容估、原文句与备注自动换行 ——
    质控岗往下翻的时候，列名得一直看得见。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title

    headers = [name for name, _ in FRONTPAGE_SHEET_COLUMNS]
    sheet.append(headers)
    header_font = Font(bold=True)
    for index, (_, width) in enumerate(FRONTPAGE_SHEET_COLUMNS, start=1):
        letter = get_column_letter(index)
        sheet.column_dimensions[letter].width = width
        cell = sheet.cell(row=1, column=index)
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")

    for row in rows:
        sheet.append([row.get(name, "") for name in headers])

    # 数值列右对齐 + 置信列用等宽数字（几列小数的对齐才看得出差别）。
    for row_index in range(2, sheet.max_row + 1):
        for name in ("行号", "置信"):
            index = headers.index(name) + 1
            sheet.cell(row=row_index, column=index).alignment = Alignment(
                horizontal="right", vertical="top"
            )
        for name in ("原文句", "备注", "出处定位", "依据"):
            index = headers.index(name) + 1
            sheet.cell(row=row_index, column=index).alignment = Alignment(
                wrap_text=True, vertical="top"
            )

    sheet.freeze_panes = "A2"
    workbook.save(target)
    return target


def export_audit_csv(rows: Sequence[AuditRow], path: "str | Path") -> Path:
    """导出逐字段审计行 csv（UTF-8-BOM，Excel 可直接打开）。"""
    return AuditLedger(list(rows)).to_csv(path)


def export_trace_json(document: Mapping[str, Any], path: "str | Path") -> Path:
    """导出取材轨迹 JSON。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(dict(document), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target


def export_bundle(
    *,
    candidates: Sequence[FieldCandidate],
    trace_document: Mapping[str, Any],
    out_dir: "str | Path",
    inpatient_no: str,
    case_no: str = "",
    submit_version: int = 1,
    audit_rows: Optional[Sequence[AuditRow]] = None,
    filename_stem: str = "",
) -> ExportArtifacts:
    """导出三件套：填报表 xlsx + 审计行 csv + 轨迹 JSON。

    ``audit_rows`` 给了就导**审计台账原样**（带确认人 / 确认时间的那些行）；
    没给就导**候选态**行（动作列写「未确认（候选态）」）。两种情况的差别写在
    ``ExportArtifacts.confirmed`` 里，调用方与界面据此说清这份导出是什么。
    """
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)

    stem = filename_stem or _bundle_stem(inpatient_no, submit_version)
    confirmed = audit_rows is not None and len(audit_rows) > 0
    rows = list(audit_rows) if confirmed else candidate_audit_rows(candidates)
    confirmed_fields = [row.field_name for row in rows if row.confirmed_by]

    sheet_rows = [
        candidate_to_row(candidate, confirmed_fields=confirmed_fields)
        for candidate in primary_candidates(candidates)
    ]

    xlsx_path = export_frontpage_xlsx(sheet_rows, target / f"{stem}-填报表.xlsx")
    audit_path = export_audit_csv(rows, target / f"{stem}-审计行.csv")
    trace_path = export_trace_json(trace_document, target / f"{stem}-轨迹.json")

    return ExportArtifacts(
        xlsx_path=xlsx_path,
        audit_path=audit_path,
        trace_path=trace_path,
        field_count=len(sheet_rows),
        audit_rows=len(rows),
        confirmed=confirmed,
    )


def _bundle_stem(inpatient_no: str, submit_version: int) -> str:
    """产物文件名主干（带住院号与提交版本，与幂等键同源）。"""
    from .agent.trace import safe_name_part

    return f"{safe_name_part(inpatient_no)}-v{int(submit_version)}"


def audit_rows_from_csv(path: "str | Path") -> list[AuditRow]:
    """从审计行 csv 读回审计行（导出 → 再导入，用于事后复盘与归档核对）。"""
    target = Path(path)
    rows: list[AuditRow] = []
    with target.open("r", encoding="utf-8-sig", newline="") as handle:
        for item in csv.DictReader(handle):
            rows.append(
                AuditRow(
                    field_name=str(item.get("字段名", "") or ""),
                    field_value=str(item.get("最终值", "") or ""),
                    candidate_value=str(item.get("候选值", "") or ""),
                    action=str(item.get("动作", "") or ""),
                    status=str(item.get("取值状态", "") or ""),
                    failure_kind=str(item.get("失败类型", "") or ""),
                    source_doc=str(item.get("出处文书", "") or ""),
                    source_locator=str(item.get("出处定位", "") or ""),
                    quote=str(item.get("原文句", "") or ""),
                    basis=str(item.get("依据", "") or ""),
                    model_call_id=str(item.get("模型调用", "") or ""),
                    confirmed_by=str(item.get("确认人", "") or ""),
                    confirmed_at=str(item.get("确认时间", "") or ""),
                    change_reason=str(item.get("变更原因", "") or ""),
                )
            )
    return rows


__all__ = [
    "AUDIT_COLUMNS",
    "CANDIDATE_ACTION",
    "CANDIDATE_REASON",
    "FRONTPAGE_SHEET_COLUMNS",
    "ExportArtifacts",
    "audit_rows_from_csv",
    "candidate_audit_rows",
    "candidate_to_row",
    "export_audit_csv",
    "export_bundle",
    "export_frontpage_xlsx",
    "export_trace_json",
    "primary_candidates",
]
