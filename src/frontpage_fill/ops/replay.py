"""从轨迹 JSON 重建字段候选与出处，输出可读复盘文本。

复盘是**事后**动作：编码员填完了、质控岗追问了「这一栏为什么填成这个」，
这时病历包可能已经不在手边，但轨迹还在。复盘要做的正是把轨迹里的候选与
出处**重建出来**，让人不重跑取材也能把话讲清楚。

支持两种轨迹形状（现场两种都会遇到）：

1. **取材轨迹**（``extraction-trace.json`` / ``frontpage-run.json``）——
   里面有 ``case``（整份病历包）与 ``candidates``（字段级候选与出处）；
2. **可审计轨迹批次**（``trace-{住院号}-v{版本}.json``）—— 里面有工具调用、
   模型调用，以及同批落盘的审计行 CSV 路径。

两种形状给的是**同一件事的两面**：前者答「这一栏取到了什么、出自哪句」，
后者答「这一栏最后填成了什么、谁确认的、什么时候」。所以复盘把两者合到
一份输出里：候选栏 + 出处 + 回放路径 + 审计留痕。

**锚点校验也在这里做**：轨迹里记的原文句，事后未必还成立（文书被改写、
版本换了）。复盘会拿轨迹里的病历包重新校验一遍区间，报「通过 / 漂移 /
越界 / 来源缺失」—— 不静默改区间。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from ..audit.ledger import AuditRow
from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, FieldCandidate
from ..tristate import resolve_outcomes

#: 复盘来源的两种形状。
KIND_CANDIDATES = "candidates"   # 取材轨迹：有 case + candidates
KIND_AUDIT = "audit"             # 可审计轨迹批次：有 tool_calls + 审计行 CSV


@dataclass
class ReplaySource:
    """从轨迹重建出来的复盘素材。"""

    kind: str
    path: Path
    inpatient_no: str = ""
    case_no: str = ""
    submit_version: int = 1
    candidates: list[FieldCandidate] = field(default_factory=list)
    audit_rows: list[AuditRow] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model_calls: list[dict[str, Any]] = field(default_factory=list)
    converged: Optional[bool] = None
    order_state: str = ""
    package: Optional[CasePackage] = None
    notes: list[str] = field(default_factory=list)

    @property
    def field_count(self) -> int:
        return len(self.candidates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source": str(self.path),
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "submit_version": int(self.submit_version),
            "field_count": self.field_count,
            "converged": self.converged,
            "order_state": self.order_state,
            "candidates": [item.to_dict() for item in self.candidates],
            "audit_rows": [row.to_dict() for row in self.audit_rows],
            "tool_calls": list(self.tool_calls),
            "model_calls": list(self.model_calls),
            "notes": list(self.notes),
        }


def load_replay_source(path: "str | Path") -> ReplaySource:
    """读轨迹文件，重建复盘素材。

    读不动 / 结构不认得都**显式报错**（``E3102``），不静默返回空复盘 ——
    「什么都没查到」的复盘比报错更坏：它看起来像「这一单没问题」。
    """
    target = Path(path)
    if not target.exists():
        raise ExtractionError(
            ErrorCode.FILE_NOT_FOUND,
            f"轨迹文件不存在：{target}",
            path=str(target),
        )
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ExtractionError(
            ErrorCode.TRACE_REPLAY_INVALID,
            f"轨迹文件读不动：{target}（{type(err).__name__}）",
            path=str(target),
            reason=type(err).__name__,
        ) from None
    if not isinstance(data, Mapping):
        raise ExtractionError(
            ErrorCode.TRACE_REPLAY_INVALID,
            f"轨迹文件不是 JSON 对象：{target}",
            path=str(target),
        )

    source = ReplaySource(kind="", path=target)
    source.inpatient_no = str(data.get("inpatient_no", "") or "")
    source.case_no = str(data.get("case_no", "") or "")
    source.submit_version = int(data.get("submit_version", 1) or 1)
    source.tool_calls = [dict(item) for item in data.get("tool_calls", []) or []]
    source.model_calls = [dict(item) for item in data.get("model_calls", []) or []]

    if "candidates" in data:
        source.kind = KIND_CANDIDATES
        source.candidates = [
            FieldCandidate.from_dict(item) for item in data.get("candidates", []) or []
        ]
        raw_case = data.get("case")
        if isinstance(raw_case, Mapping) and raw_case:
            source.package = CasePackage.from_dict(dict(raw_case))
            source.inpatient_no = source.inpatient_no or source.package.inpatient_no
            source.case_no = source.case_no or source.package.case_no
        if "converged" in data:
            source.converged = bool(data.get("converged"))
        source.order_state = str(data.get("order_state", "") or "")
        audit_file = str((data.get("audit") or {}).get("file", "") or "")
        if audit_file:
            source.audit_rows = _read_audit_rows(target.parent / audit_file, source)
        return source

    if source.tool_calls or source.model_calls:
        source.kind = KIND_AUDIT
        audit_file = str((data.get("audit") or {}).get("file", "") or "")
        if audit_file:
            source.audit_rows = _read_audit_rows(target.parent / audit_file, source)
        else:
            source.notes.append("该轨迹批次未带审计行文件，复盘只能给到工具与模型调用层")
        return source

    raise ExtractionError(
        ErrorCode.TRACE_REPLAY_INVALID,
        f"轨迹文件结构不认得：{target}（既没有 candidates，也没有工具调用留痕）",
        path=str(target),
        keys=sorted(str(key) for key in data.keys()),
    )


def _read_audit_rows(path: Path, source: ReplaySource) -> list[AuditRow]:
    """读审计行 CSV（读不动就留空并记一笔，不静默当「没有审计行」）。"""
    if not path.exists():
        source.notes.append(f"审计行文件不在原处（{path.name}），复盘未含确认留痕")
        return []
    from ..export import audit_rows_from_csv

    try:
        return audit_rows_from_csv(path)
    except OSError as err:
        source.notes.append(f"审计行文件读不动（{type(err).__name__}），复盘未含确认留痕")
        return []


def anchor_statuses(source: ReplaySource) -> dict[str, str]:
    """逐栏的锚点校验结果（用轨迹里的病历包重新校验区间）。

    没有病历包就不校验 —— 此时返回空字典，调用方据此说「未校验」，
    而不是假装「通过」。
    """
    if source.package is None or not source.candidates:
        return {}
    from ..tools.evidence_anchor import replay_all_anchors

    results = replay_all_anchors(source.candidates, source.package)
    return {item.field_name: item.status.value for item in results}


def render_replay(source: ReplaySource) -> str:
    """人可读的复盘文本（终端里直接看的那份）。"""
    lines: list[str] = []
    lines.append(
        f"复盘：住院号 {source.inpatient_no or '（未记录）'}"
        f"　病案号 {source.case_no or '（未记录）'}"
        f"　提交版本 v{source.submit_version}"
    )
    lines.append(f"轨迹来源：{source.path}")
    if source.converged is not None:
        lines.append(
            f"取材收敛：{'是' if source.converged else '否'}"
            + (f"　整单态：{source.order_state}" if source.order_state else "")
        )

    anchors = anchor_statuses(source)
    if source.candidates:
        document_ids = (
            {doc.doc_id for doc in source.package.documents} if source.package else None
        )
        outcomes = resolve_outcomes(source.candidates, document_ids=document_ids)
        counts = {"filled": 0, "absent": 0, "failed": 0}
        for outcome in outcomes.values():
            counts[outcome.status.value] = counts.get(outcome.status.value, 0) + 1
        lines.append(
            f"字段 {len(outcomes)} 栏（候选 {len(source.candidates)} 条）："
            f"取到值 {counts.get('filled', 0)}　来源中确无 {counts.get('absent', 0)}"
            f"　取材失败 {counts.get('failed', 0)}"
        )
        grouped: dict[str, list[FieldCandidate]] = {}
        for candidate in source.candidates:
            grouped.setdefault(candidate.field_name, []).append(candidate)
        for field_name, bucket in grouped.items():
            outcome = outcomes.get(field_name)
            status = outcome.status.value if outcome is not None else ""
            lines.append(
                f"  · {field_name}：{outcome.value if outcome is not None else '（无值）'}"
                f"　（取值状态 {status}"
                + (f"，{len(bucket)} 条候选）" if len(bucket) > 1 else "）")
            )
            for candidate in bucket:
                if candidate.evidence is not None:
                    lines.append(
                        f"    候选（{candidate.source_tool or '未记来源'}）：{candidate.value or '（无值）'}"
                    )
                    lines.append(f"      出处：{candidate.evidence.locator()}")
                    lines.append(f"      原文句：{candidate.evidence.quote}")
                else:
                    lines.append(
                        f"    候选（{candidate.source_tool or '未记来源'}）："
                        f"{candidate.value or '（无值）'}　{candidate.note or ''}".rstrip()
                    )
                if candidate.basis:
                    lines.append(f"      依据：{candidate.basis}（{candidate.basis_kind}）")
                if candidate.needs_adjudication:
                    lines.append("      待人工裁定：两值并列，工具不自动择一")
            if field_name in anchors:
                lines.append(f"    锚点校验：{anchors[field_name]}")

    if source.audit_rows:
        lines.append(f"确认留痕：{len(source.audit_rows)} 行")
        for row in source.audit_rows:
            lines.append(
                f"  · {row.field_name}：{row.action}　最终值 {row.field_value or '（空）'}"
                f"　确认人 {row.confirmed_by or '（未确认）'}"
                f"　确认时间 {row.confirmed_at or '（未确认）'}"
            )
            if row.source_locator:
                lines.append(f"    出处：{row.source_locator}")
            if row.quote:
                lines.append(f"    原文句：{row.quote}")
            if row.change_reason:
                lines.append(f"    变更原因：{row.change_reason}")

    if source.tool_calls:
        lines.append(f"工具调用：{len(source.tool_calls)} 次")
        for item in source.tool_calls:
            lines.append(
                f"  · {item.get('tool', '')}　字段 {item.get('field', '') or '—'}"
                f"　状态 {item.get('status', '') or '—'}"
                + (f"　错误码 {item.get('error_code')}" if item.get("error_code") else "")
            )
    if source.model_calls:
        lines.append(f"模型调用：{len(source.model_calls)} 次")
        for item in source.model_calls:
            lines.append(
                f"  · {item.get('tool', '')}　字段 {item.get('field', '') or '—'}"
                f"　耗时 {item.get('elapsed_ms', 0)} ms"
                f"　token {item.get('total_tokens', 0)}"
                + ("　降级" if item.get("is_degraded") else "")
            )

    for note in source.notes:
        lines.append(f"提示：{note}")
    return "\n".join(lines)


__all__ = [
    "KIND_AUDIT",
    "KIND_CANDIDATES",
    "ReplaySource",
    "anchor_statuses",
    "load_replay_source",
    "render_replay",
]
