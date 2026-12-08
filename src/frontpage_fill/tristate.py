"""字段三态的最终结论：**每栏只有一种终态**。

取材阶段一栏可能同时收到好几种回报：出院记录抽到了主要诊断（``filled``），
结构化诊断表缺列读不动（``failed``），住院登记里查不到这一栏（``absent``）。
三条回报说的是同一栏在不同来源上的不同结果，**不能**直接当成三个状态并存 ——
界面上、审计行里、提交体里必须说的是同一句话。

终态判定优先级（``FINAL_STATE_ORDER``）::

    取到值 filled  >  取材失败 failed  >  来源中确无 absent

三条理由：

1. **取到值优先** —— 有一条来源把值取到了，这一栏就是有值的；另一条来源失败
   是**来源级**的问题，要留痕，但不改判这一栏（失败另记在 ``degraded_sources``）。
2. **失败优先于确无** —— 「某个来源确实没有」与「某个来源没读动」不能混：
   有一条来源失败时，「来源中确无」这个结论**根本不成立**（没读动不等于没有）。
   把 failed 写成 absent，等于让一个查不到的字段以「确实没有」的样子混进提交体。
3. **三者互斥** —— 一栏只能落一个终态，这是编排、界面、审计、提交体
   四处能对齐的前提。

本模块是三态口径的**唯一真源**：界面文案、终态判定、统计口径都在这里，
其余模块（编排 / 确认闸门 / 界面 / 审计 / CLI）都从这里取，不再各写一套。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from .models import Evidence, FailureCause, FieldCandidate, FieldStatus

#: 终态判定优先级：取到值 > 取材失败 > 来源中确无
FINAL_STATE_ORDER: tuple[FieldStatus, ...] = (
    FieldStatus.FILLED,
    FieldStatus.FAILED,
    FieldStatus.ABSENT,
)

#: 字段三态的界面文案。failed 与 absent 必须是两句话，不许共用一条提示 ——
#: 前者要重试取材，后者可按「-」提交，合成一句就等于把故障写成了「没有」。
STATUS_LABELS: dict[FieldStatus, str] = {
    FieldStatus.FILLED: "取到值",
    FieldStatus.ABSENT: "来源中确无",
    FieldStatus.FAILED: "取材失败",
}

#: 字段三态各自的下一步动作（界面提示用）
STATUS_HINTS: dict[FieldStatus, str] = {
    FieldStatus.FILLED: "已取到候选值，请逐条核对出处后确认。",
    FieldStatus.ABSENT: "来源中确无：请走「留空并说明」并写明原因，不要当作已取到值。",
    FieldStatus.FAILED: "取材失败：需重试取材，本栏不得确认、不得按空值提交。",
}

#: **失败支两类成因**的界面文案与下一步动作。
#:
#: 三态只说「值取没取到」；成因说「为什么没取到」，而两者的下一步动作不同：
#:
#: - ``EXTRACTION``（取材失败）：来源读不动 / 查不到 → **重试取材**；
#: - ``PROVENANCE``（出处失效）：值取到了，但出处锚点对不上当前原文
#:   （原文被改写 / 字符区间越界）→ **人工回原文核对该句**。
#:
#: 两类合成一句话的后果很具体：让编码员去重试一个根本没坏的东西，
#: 还把「原文改了」在失败率里误报成「来源挂了」。
FAILURE_CAUSE_LABELS: dict[FailureCause, str] = {
    FailureCause.EXTRACTION: "取材失败",
    FailureCause.PROVENANCE: "出处失效",
}

FAILURE_CAUSE_HINTS: dict[FailureCause, str] = {
    FailureCause.EXTRACTION: (
        "取材失败：来源读不动或查不到，需重试取材；本栏不得确认、不得按空值提交。"
    ),
    FailureCause.PROVENANCE: (
        "出处失效：原文已被改写，出处对不上当前原文；"
        "须人工回原文核对该句后再定值；本栏不得确认、不得按空值提交。"
    ),
}


def status_label(
    status: "FieldStatus | str",
    failure_cause: "FailureCause | str | None" = None,
) -> str:
    """字段三态的界面文案。

    ``failure_cause`` 只在 ``failed`` 态下有意义：给出成因后，
    「取材失败」与「出处失效」说成两句话（下一步动作不同）。
    未给出成因时退回三态的基础文案。
    """
    try:
        resolved = FieldStatus(status)
    except ValueError:
        return str(status)
    if resolved is FieldStatus.FAILED and failure_cause:
        try:
            return FAILURE_CAUSE_LABELS[FailureCause(failure_cause)]
        except ValueError:
            return STATUS_LABELS[resolved]
    return STATUS_LABELS[resolved]


def status_hint(
    status: "FieldStatus | str",
    failure_cause: "FailureCause | str | None" = None,
) -> str:
    """字段三态的下一步动作提示（成因不同 → 下一步动作不同）。"""
    try:
        resolved = FieldStatus(status)
    except ValueError:
        return ""
    if resolved is FieldStatus.FAILED and failure_cause:
        try:
            return FAILURE_CAUSE_HINTS[FailureCause(failure_cause)]
        except ValueError:
            return STATUS_HINTS[resolved]
    return STATUS_HINTS[resolved]


def candidate_rank(
    candidate: FieldCandidate,
    document_ids: Optional[set[str]] = None,
) -> tuple[int, int, float]:
    """候选优先级：带出处的取到值 > 取到值 > 取材失败 > 来源中确无。

    同一字段常有多条候选（出院记录抽取 + 结构化导出表）。排第二位的键是
    **文书锚点优先**：产品最有价值的一下是「指到原文第几行第几个字」，
    因此锚在文书里的候选排在锚在导出表单元格里的候选前面 ——
    哪怕后者置信度略高。置信度是第三位的键，只在前两项打平时起作用。

    第一位的键即 ``FINAL_STATE_ORDER`` 的顺序：取到值 > 取材失败 > 来源中确无。
    「取材失败」排在「来源中确无」前面，是因为失败优先于确无（见模块说明第 2 条）。

    ``document_ids`` 是本份病历包里真实存在的文书标识集合；调用方
    （主窗口 / 确认闸门）从 ``CasePackage.documents`` 取。缺这层信息时退化为
    「有出处即可」，行为不变。
    """
    if candidate.status is FieldStatus.FILLED:
        tier = 0 if candidate.evidence else 1
    elif candidate.status is FieldStatus.FAILED:
        tier = 2
    else:
        tier = 3
    doc_rank = 1
    if candidate.evidence and document_ids and candidate.evidence.doc_id in document_ids:
        doc_rank = 0
    return (tier, doc_rank, -candidate.confidence)


@dataclass(frozen=True)
class FieldOutcome:
    """一栏的最终三态结论（每栏一条）。

    ``status`` 是这一栏**唯一**的终态；``degraded_sources`` 记下那些没能取到值
    的来源 —— 它们不改变本栏终态，但必须留痕，否则「这一栏的值为什么只有一处
    出处」就没人能回答了。

    ``failure_cause`` 在 ``failed`` 态下说明**为什么**没取到（取材失败 vs
    出处失效）—— 两者的下一步动作不同，界面文案与失败率统计都要分开。
    """

    field_name: str
    status: FieldStatus
    value: Optional[str] = None
    evidence: Optional[Evidence] = None
    note: str = ""
    basis: str = ""
    basis_kind: str = "明文"
    confidence: float = 0.0
    source_tool: str = ""
    #: 取到值之前取材失败的其他来源（失败留痕，不改判本栏终态）。
    degraded_sources: tuple[str, ...] = ()
    #: 报「来源中确无」的其他来源。
    absent_sources: tuple[str, ...] = ()
    #: 该栏存在两套口径取值并列，须人工裁定。
    needs_adjudication: bool = False
    #: 终态所依据的那条候选本体（界面展示与确认动作都用它）。
    candidate: Optional[FieldCandidate] = field(default=None, compare=False, repr=False)
    #: 失败支的成因（只在 ``failed`` 态下有意义）：取值失败还是出处失效。
    failure_cause: Optional[FailureCause] = None

    @property
    def filled(self) -> bool:
        return self.status is FieldStatus.FILLED

    @property
    def absent(self) -> bool:
        return self.status is FieldStatus.ABSENT

    @property
    def failed(self) -> bool:
        return self.status is FieldStatus.FAILED

    @property
    def provenance_failed(self) -> bool:
        """是否**出处失效**（值取到了，但出处对不上当前原文）。

        与「取材失败」分开：前者要人工回原文核对，后者要重试取材。
        """
        return self.failed and self.failure_cause is FailureCause.PROVENANCE

    @property
    def confirmable(self) -> bool:
        """这一栏能不能被人工确认。

        只有取到值的栏位可以走「采纳 / 改写」；来源中确无的栏位只能走
        「留空并说明」；取材失败的栏位一概不可确认（守卫在
        ``state/field_state.py``，这里只作界面预判）。
        """
        return self.status is FieldStatus.FILLED

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "status": self.status.value,
            "status_label": status_label(self.status, self.failure_cause),
            "value": self.value,
            "note": self.note,
            "basis": self.basis,
            "basis_kind": self.basis_kind,
            "confidence": self.confidence,
            "source_tool": self.source_tool,
            "degraded_sources": list(self.degraded_sources),
            "absent_sources": list(self.absent_sources),
            "needs_adjudication": self.needs_adjudication,
            "failure_cause": self.failure_cause.value if self.failure_cause else "",
            "evidence": self.evidence.to_dict() if self.evidence else None,
        }


def resolve_outcomes(
    candidates: Iterable[FieldCandidate],
    *,
    document_ids: Optional[set[str]] = None,
) -> dict[str, FieldOutcome]:
    """把一栏的多条候选收敛成**唯一**终态。

    返回 ``{字段名: FieldOutcome}``；每个字段名只出现一次，状态取
    ``FINAL_STATE_ORDER`` 的优先级 —— 这是编排、界面、审计、提交体四处
    能说同一句话的前提。
    """
    grouped: dict[str, list[FieldCandidate]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.field_name, []).append(candidate)

    outcomes: dict[str, FieldOutcome] = {}
    for field_name, group in grouped.items():
        filled = [c for c in group if c.status is FieldStatus.FILLED and c.value]
        failed = [c for c in group if c.status is FieldStatus.FAILED]
        absent = [c for c in group if c.status is FieldStatus.ABSENT]

        if filled:
            status = FieldStatus.FILLED
            pool = filled
        elif failed:
            status = FieldStatus.FAILED
            pool = failed
        elif absent:
            status = FieldStatus.ABSENT
            pool = absent
        else:
            # 只有「声明取到值、但取值是空」的候选：既不是确无也不是失败，
            # 按取到值处理（取值空就是空），不静默改判成「来源中确无」。
            status = FieldStatus.FILLED
            pool = group

        primary = min(pool, key=lambda item: candidate_rank(item, document_ids))
        outcomes[field_name] = FieldOutcome(
            field_name=field_name,
            status=status,
            value=primary.value,
            evidence=primary.evidence,
            note=primary.note,
            basis=primary.basis,
            basis_kind=primary.basis_kind,
            confidence=primary.confidence,
            source_tool=primary.source_tool,
            degraded_sources=_source_names([c for c in failed if c is not primary]),
            absent_sources=_source_names([c for c in absent if c is not primary]),
            needs_adjudication=primary.needs_adjudication
            or any(c.needs_adjudication for c in group),
            candidate=primary,
            failure_cause=primary.failure_cause if status is FieldStatus.FAILED else None,
        )
    return outcomes


def resolve_final_status(
    candidates: Iterable[FieldCandidate],
    field_name: str,
    *,
    document_ids: Optional[set[str]] = None,
) -> Optional[FieldStatus]:
    """单栏的终态；该栏没有候选时返回 ``None``。"""
    outcome = resolve_outcomes(candidates, document_ids=document_ids).get(field_name)
    return outcome.status if outcome else None


def status_counts(outcomes: dict[str, FieldOutcome]) -> dict[str, int]:
    """按终态统计栏位数（口径：每栏只计一次，不按候选条数计）。"""
    counts = {"total": len(outcomes), "filled": 0, "absent": 0, "failed": 0}
    for outcome in outcomes.values():
        counts[outcome.status.value] += 1
    return counts


def failure_counts(outcomes: dict[str, FieldOutcome]) -> dict[str, int]:
    """失败支按**成因**分栏计数（口径：每栏只计一次）。

    两类失败的处置责任不同，分开数才有意义：

    - ``extraction``（取材失败）：来源读不动 / 查不到 → 该找信息科或重试取材；
    - ``provenance``（出处失效）：原文被改写，出处对不上 → 该找编码员人工核对。

    合在一起报一个「失败率」，等于把「来源挂了」与「病历改了」混成同一件事，
    看到数字也不知道该找谁。
    """
    counts = {"extraction": 0, "provenance": 0}
    for outcome in outcomes.values():
        if not outcome.failed:
            continue
        if outcome.failure_cause is FailureCause.PROVENANCE:
            counts["provenance"] += 1
        else:
            counts["extraction"] += 1
    return counts


def build_stats(
    outcomes: dict[str, FieldOutcome],
    *,
    confirmed_fields: Iterable[str] = (),
) -> dict[str, Any]:
    """统计口径：**覆盖率按 filled 计，失败率按 failed 计，不混算**。

    - **覆盖率** = 已确认且取到值的栏数 ÷ 取到值的栏数。
      分母只算取到值的栏 —— 「来源中确无」的栏不是没做完，是这一栏本来就没有，
      把它算进分母等于用填不出来的栏去扣覆盖率。
    - **失败率** = 失败栏数 ÷ 全部栏数。分母是全部栏，分子只算失败，
      「来源中确无」绝不进失败率（确无不是失败）。

    失败率**再按成因拆开**（``failure_rate_extraction`` / ``failure_rate_provenance``）：
    取材失败与出处失效的责任人不同，合成一个数字就看不出该找谁。

    两个比率的分母不同、含义不同，**不合并成一个「完成度」** ——
    合并之后既看不出「查不动」有多少，也看不出「本来就没有」有多少。
    """
    counts = status_counts(outcomes)
    causes = failure_counts(outcomes)
    confirmed = set(confirmed_fields)
    confirmed_filled = sum(
        1
        for name, outcome in outcomes.items()
        if name in confirmed and outcome.status is FieldStatus.FILLED
    )
    coverage_base = counts["filled"]
    failure_base = counts["total"]
    return {
        **counts,
        **causes,
        "confirmed": len(confirmed),
        "confirmed_filled": confirmed_filled,
        "pending": counts["total"] - len(confirmed),
        "coverage_base": coverage_base,
        "failure_base": failure_base,
        "coverage_rate": round(confirmed_filled / coverage_base, 4) if coverage_base else 0.0,
        "failure_rate": round(counts["failed"] / failure_base, 4) if failure_base else 0.0,
        "failure_rate_extraction": (
            round(causes["extraction"] / failure_base, 4) if failure_base else 0.0
        ),
        "failure_rate_provenance": (
            round(causes["provenance"] / failure_base, 4) if failure_base else 0.0
        ),
    }


def format_stats(stats: dict[str, Any]) -> str:
    """统计文案：界面状态栏与 CLI 共用同一套措辞，避免两处口径写法不同。"""
    coverage = f"{stats.get('coverage_rate', 0.0):.0%}" if stats.get("coverage_base") else "—"
    failure = f"{stats.get('failure_rate', 0.0):.1%}" if stats.get("failure_base") else "—"
    return (
        f"已确认 {stats.get('confirmed', 0)} / 候选 {stats.get('total', 0)}"
        f" · 待确认 {stats.get('pending', 0)}"
        f" · 取到值 {stats.get('filled', 0)}"
        f" · 来源中确无 {stats.get('absent', 0)}"
        f" · 取材失败 {stats.get('extraction', 0)}"
        f" · 出处失效 {stats.get('provenance', 0)}"
        f" · 覆盖率 {coverage}（按取到值计）"
        f" · 失败率 {failure}"
    )


def _source_names(candidates: Iterable[FieldCandidate]) -> tuple[str, ...]:
    """来源工具名去重（保持出现顺序）。"""
    names: list[str] = []
    for candidate in candidates:
        name = candidate.source_tool or "未标注来源"
        if name not in names:
            names.append(name)
    return tuple(names)


__all__ = [
    "FINAL_STATE_ORDER",
    "STATUS_HINTS",
    "STATUS_LABELS",
    "FieldOutcome",
    "build_stats",
    "candidate_rank",
    "format_stats",
    "resolve_final_status",
    "resolve_outcomes",
    "status_counts",
    "status_hint",
    "status_label",
]
