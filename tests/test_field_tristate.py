"""字段三态贯通的验收用例：编排 / 界面 / 审计 / 提交体四处一致。

锁住本任务的四条硬纪律：

1. **编排侧统一三态出参** —— 一栏只能有一种终态；多来源回报按
   「取到值 > 取材失败 > 来源中确无」收敛，失败的来源留痕但不改判本栏；
2. **界面文案分开** —— 「来源中确无」与「取材失败」是两句话，
   且各自给出下一步动作（前者走留空并说明，后者要重试取材）；
3. **提交体裁剪** —— 未确认字段与失败字段都不进提交体；
   来源中确无的字段按 ``-`` 提交并附说明；
4. **统计口径不混算** —— 覆盖率按取到值计，失败率按 failed 计，
   「来源中确无」既不进失败率也不稀释覆盖率。

最后一节把四处放在一起对账：同一栏在编排、界面、审计、提交体里必须说的是
同一句话 —— 这是「三态贯通」真正的验收口径。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.agent.dispatch import ensure_field_candidates  # noqa: E402
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator  # noqa: E402
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.audit.ledger import AuditLedger, AuditRow  # noqa: E402
from frontpage_fill.confirm import (  # noqa: E402
    BLANK_SUBMISSION_VALUE,
    ConfirmationChoice,
    ConfirmationGate,
    status_hint,
    status_label,
)
from frontpage_fill.errors import ExtractionError  # noqa: E402
from frontpage_fill.tools.base import ToolResult  # noqa: E402
from frontpage_fill.tools.evidence_anchor import EvidenceAnchorTool  # noqa: E402
from frontpage_fill.models import (  # noqa: E402
    Evidence,
    FailureCause,
    FieldCandidate,
    FieldStatus,
)
from frontpage_fill.tristate import (  # noqa: E402
    FINAL_STATE_ORDER,
    build_stats,
    failure_counts,
    resolve_outcomes,
    status_hint,
    status_label,
)
from frontpage_fill.ui.app import build_window  # noqa: E402
from frontpage_fill.ui.theming import apply_theme  # noqa: E402

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"


# ------------------------------------------------------------------ 夹具

@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    return app


@pytest.fixture(scope="module")
def case_pack():
    """真实形态住院病历包（出院记录 txt + 结构化 xlsx）。"""
    return load_case_pack(FIXTURE_DIR)


@pytest.fixture(scope="module")
def candidates(case_pack):
    """编排产出的真实候选（含出处锚点）。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    return orchestrator.run(case_pack).candidates


@pytest.fixture()
def gate(candidates):
    gate = ConfirmationGate()
    gate.load(candidates)
    return gate


@pytest.fixture()
def window(qapp: QApplication, candidates, case_pack):
    win = build_window()
    win.resize(1280, 800)
    win.load_candidates(candidates, package=case_pack)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


# ------------------------------------------------------------------ 造样

def _evidence(doc_id: str = "出院记录.txt") -> Evidence:
    return Evidence(
        doc_type="出院记录",
        doc_id=doc_id,
        line_no=25,
        char_start=472,
        char_end=485,
        quote="急性化脓性阑尾炎（穿孔性）",
    )


def _filled(field_name: str = "主要诊断", *, tool: str = "doc_extract") -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value="急性化脓性阑尾炎（穿孔性）",
        status=FieldStatus.FILLED,
        evidence=_evidence(),
        basis="《住院病案首页数据填写质量规范（暂行）》国卫办医发〔2016〕24号",
        confidence=0.95,
        source_tool=tool,
    )


def _failed(field_name: str = "离院方式", *, tool: str = "structured_source") -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=None,
        status=FieldStatus.FAILED,
        note="取材失败：[E1003] 结构化来源缺列 ['诊断名称']",
        source_tool=tool,
    )


def _absent(field_name: str = "拟接收机构名称", *, tool: str = "structured_source") -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=None,
        status=FieldStatus.ABSENT,
        note="来源中确无：查不到记录",
        source_tool=tool,
    )


def _provenance_failed(
    field_name: str = "主要诊断",
    *,
    tool: str = "evidence_anchor",
) -> FieldCandidate:
    """出处失效：值当时取到了，但原文后来被改写，锚点对不上。"""
    return FieldCandidate(
        field_name=field_name,
        value=None,
        status=FieldStatus.FAILED,
        note="出处失效：[E2302] 原文已被改写：该区间当前内容与锚定原文句不一致",
        source_tool=tool,
        failure_cause=FailureCause.PROVENANCE,
    )


# ================================================================ 1. 编排侧

def test_each_field_has_exactly_one_final_state():
    """同一栏的多来源回报收敛成一个终态，且优先级固定。"""
    assert FINAL_STATE_ORDER == (FieldStatus.FILLED, FieldStatus.FAILED, FieldStatus.ABSENT)

    outcomes = resolve_outcomes([_filled("主要诊断"), _failed("主要诊断")])
    assert outcomes["主要诊断"].status is FieldStatus.FILLED
    assert outcomes["主要诊断"].value == "急性化脓性阑尾炎（穿孔性）"


def test_failed_source_is_recorded_but_does_not_rejudge_the_field():
    """取到值的那一路失败时：终态不变，但失败来源要留痕。"""
    outcomes = resolve_outcomes([_filled("主要诊断"), _failed("主要诊断")])
    outcome = outcomes["主要诊断"]
    assert outcome.status is FieldStatus.FILLED
    assert "structured_source" in outcome.degraded_sources
    assert outcome.degraded_sources == ("structured_source",)


def test_failed_beats_absent_when_no_value_was_found():
    """一条来源失败时，「来源中确无」这个结论不成立 —— 终态取 failed。"""
    outcomes = resolve_outcomes([_absent("离院方式"), _failed("离院方式")])
    assert outcomes["离院方式"].status is FieldStatus.FAILED


def test_absent_only_field_stays_absent():
    """只有「来源中确无」回报的栏位，终态就是 absent。"""
    outcomes = resolve_outcomes([_absent("拟接收机构名称")])
    assert outcomes["拟接收机构名称"].status is FieldStatus.ABSENT
    assert outcomes["拟接收机构名称"].degraded_sources == ()


def test_orchestrator_field_sets_are_mutually_exclusive(case_pack):
    """编排侧的三个集合互不相交：同一栏不会既算取到值又算失败。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    state = orchestrator.run(case_pack)

    filled = state.filled_fields()
    absent = state.absent_fields()
    failed = state.failed_fields()
    assert not (filled & absent)
    assert not (filled & failed)
    assert not (absent & failed)

    outcomes = state.field_outcomes()
    assert filled | absent | failed == set(outcomes)
    for name, outcome in outcomes.items():
        assert outcome.status in FINAL_STATE_ORDER


def test_orchestrator_final_state_matches_outcome_map(case_pack):
    """编排的终态视图与终态结论表逐栏相等。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    state = orchestrator.run(case_pack)
    outcomes = state.field_outcomes()
    assert state.filled_fields() == {n for n, o in outcomes.items() if o.status is FieldStatus.FILLED}
    assert state.failed_fields() == {n for n, o in outcomes.items() if o.status is FieldStatus.FAILED}
    assert state.absent_fields() == {n for n, o in outcomes.items() if o.status is FieldStatus.ABSENT}


# ================================================================ 2. 界面文案

def test_absent_and_failed_have_different_wording_and_next_steps():
    """两种状态两句话，且各自的下一步动作不同。"""
    assert status_label(FieldStatus.ABSENT) == "来源中确无"
    assert status_label(FieldStatus.FAILED) == "取材失败"
    assert status_label(FieldStatus.ABSENT) != status_label(FieldStatus.FAILED)

    assert "留空并说明" in status_hint(FieldStatus.ABSENT)
    assert "重试取材" in status_hint(FieldStatus.FAILED)
    assert status_hint(FieldStatus.ABSENT) != status_hint(FieldStatus.FAILED)


def test_field_table_renders_final_state_not_raw_candidate_state(window):
    """表格的「取值状态」列显示终态：取到值那一栏不会因为另一来源失败而变样。"""
    window.load_candidates([_filled("主要诊断"), _failed("主要诊断")])
    rows = {row.field_name: row for row in window.field_table.model().field_rows()}
    assert rows["主要诊断"].status == FieldStatus.FILLED.value
    assert rows["主要诊断"].to_cells()[2] == "取到值"
    # 失败来源留痕在提示里，不改判本栏终态
    tooltip = window.field_table.model().data(window.field_table.model().index(0, 2), Qt.ToolTipRole)
    assert "structured_source" in tooltip


def test_table_distinguishes_failed_and_absent_rows(window):
    """表格里两种状态是两句话。"""
    window.load_candidates([_failed("离院方式"), _absent("拟接收机构名称")])
    texts = [row.to_cells()[2] for row in window.field_table.model().field_rows()]
    assert "取材失败" in texts
    assert "来源中确无" in texts


def test_evidence_panel_shows_status_and_next_step_even_without_evidence(window):
    """没有出处时，出处面板仍要把状态与下一步动作摆出来。"""
    window.load_candidates([_failed("离院方式")])
    model = window.field_table.model()
    window.field_table.setCurrentIndex(model.index(0, 0))

    panel = window.evidence_panel
    assert panel.property("state") == "ready"
    assert "取材失败" in panel.status_text
    assert "重试取材" in panel.status_text


def test_evidence_panel_absent_text_differs_from_failed(window):
    """面板里「来源中确无」与「取材失败」不是同一句话。"""
    window.load_candidates([_absent("拟接收机构名称")])
    model = window.field_table.model()
    window.field_table.setCurrentIndex(model.index(0, 0))
    absent_text = window.evidence_panel.status_text
    assert "来源中确无" in absent_text
    assert "留空并说明" in absent_text
    assert absent_text != status_label(FieldStatus.FAILED)


# ================================================================ 3. 提交体裁剪

def test_failed_field_never_enters_submission_body():
    """取材失败字段不进提交体 —— 失败不是空值。"""
    gate = ConfirmationGate()
    gate.load([_failed("离院方式")])
    with pytest.raises(ExtractionError):
        gate.confirm("离院方式", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    assert gate.submission_body() == []
    assert "离院方式" in gate.failed_fields()


def test_unconfirmed_field_never_enters_submission_body(gate, candidates):
    """未确认字段不进提交体。"""
    assert gate.submission_body() == []
    field = next(c.field_name for c in candidates if c.status is FieldStatus.FILLED and c.value)
    gate.confirm(field, ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    names = [row["字段名"] for row in gate.submission_body()]
    assert names == [field]
    assert set(gate.pending_fields()) == {c.field_name for c in candidates} - {field}


def test_absent_field_is_submitted_as_dash_with_reason():
    """来源中确无：按 ``-`` 提交并附说明。"""
    gate = ConfirmationGate()
    gate.load([_absent("拟接收机构名称")])
    gate.confirm(
        "拟接收机构名称",
        ConfirmationChoice.BLANK_WITH_REASON,
        reason="本院无转院，该栏不填",
        confirmed_by="李编码员",
    )
    body = gate.submission_body()
    assert len(body) == 1
    assert body[0]["值"] == BLANK_SUBMISSION_VALUE
    assert body[0]["说明"] == "本院无转院，该栏不填"
    assert body[0]["取值状态"] == FieldStatus.ABSENT.value


def test_failed_field_stays_out_of_submission_body_even_after_other_fields_confirmed():
    """一栏失败不拦别的栏：失败栏被拦下，其余确认过的照常进提交体。"""
    gate = ConfirmationGate()
    gate.load([_filled("主要诊断"), _failed("离院方式")])
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    names = [row["字段名"] for row in gate.submission_body()]
    assert names == ["主要诊断"]
    assert "离院方式" in gate.failed_fields()


# ================================================================ 4. 审计与统计口径

def test_coverage_rate_counts_filled_only_and_failure_rate_counts_failed_only():
    """覆盖率按取到值计，失败率按 failed 计，「来源中确无」两边都不进。"""
    outcomes = resolve_outcomes(
        [
            _filled("主要诊断"),
            _filled("主要手术"),
            _absent("拟接收机构名称"),
            _failed("离院方式"),
        ]
    )
    stats = build_stats(outcomes, confirmed_fields=["主要诊断"])

    assert stats["total"] == 4
    assert stats["filled"] == 2
    assert stats["absent"] == 1
    assert stats["failed"] == 1
    # 覆盖率 = 已确认且取到值 ÷ 取到值；确无的栏不进分母
    assert stats["coverage_base"] == 2
    assert stats["coverage_rate"] == 0.5
    # 失败率 = 失败栏 ÷ 全部栏；确无的栏不进分子
    assert stats["failure_base"] == 4
    assert stats["failure_rate"] == 0.25
    # 两者不合并成一个「完成度」
    assert stats["confirmed"] == 1
    assert stats["pending"] == 3


def test_gate_stats_use_the_same_rubric_as_the_orchestrator(gate, candidates):
    """确认闸门的统计与编排的终态结论表同源。"""
    stats = gate.stats()
    outcomes = gate.field_outcomes()
    assert stats["total"] == len(outcomes)
    assert stats["filled"] == sum(1 for o in outcomes.values() if o.filled)
    assert stats["absent"] == sum(1 for o in outcomes.values() if o.absent)
    assert stats["failed"] == sum(1 for o in outcomes.values() if o.failed)


def test_audit_row_carries_the_same_final_state_as_the_field():
    """审计行的取值状态 = 该栏终态。"""
    gate = ConfirmationGate()
    gate.load([_absent("拟接收机构名称")])
    gate.confirm(
        "拟接收机构名称",
        ConfirmationChoice.BLANK_WITH_REASON,
        reason="本院无转院，该栏不填",
        confirmed_by="李编码员",
    )
    row = gate.audit.for_field("拟接收机构名称")[0]
    assert row.status == FieldStatus.ABSENT.value
    # 审计行的最终值与提交体送出的值逐字相同（能复现送出去的那份表）
    assert row.field_value == BLANK_SUBMISSION_VALUE
    assert row.field_value == gate.submission_body()[0]["值"]


def test_audit_status_counts_match_the_confirmed_fields():
    """审计台账按栏位统计，口径与界面一致（同一栏多次留痕只算一栏）。"""
    ledger = AuditLedger()
    ledger.append(
        AuditRow(
            field_name="主要诊断",
            field_value="急性化脓性阑尾炎（穿孔性）",
            action="采纳",
            status=FieldStatus.FILLED.value,
            confirmed_by="李编码员",
            confirmed_at="2026-12-08 10:00:00",
        )
    )
    ledger.append(
        AuditRow(
            field_name="主要诊断",
            field_value="急性化脓性阑尾炎",
            action="改写",
            status=FieldStatus.FILLED.value,
            confirmed_by="李编码员",
            confirmed_at="2026-12-08 10:05:00",
        )
    )
    ledger.append(
        AuditRow(
            field_name="拟接收机构名称",
            field_value=BLANK_SUBMISSION_VALUE,
            action="留空并说明",
            status=FieldStatus.ABSENT.value,
            confirmed_by="李编码员",
            confirmed_at="2026-12-08 10:06:00",
        )
    )

    counts = ledger.status_counts()
    assert counts["total"] == 2, "同一栏多次留痕只算一栏"
    assert counts["filled"] == 1
    assert counts["absent"] == 1
    assert counts["failed"] == 0


def test_a_field_cannot_be_confirmed_twice():
    """同一栏重复确认被拒 —— 台账里一栏一条，统计口径才站得住。"""
    gate = ConfirmationGate()
    gate.load([_filled("主要诊断")])
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    with pytest.raises(ExtractionError) as err:
        gate.confirm(
            "主要诊断",
            ConfirmationChoice.REWRITE,
            value="急性化脓性阑尾炎",
            reason="表述带限定语",
            confirmed_by="李编码员",
        )
    assert err.value.code.value == "E4001"
    assert len(gate.audit.for_field("主要诊断")) == 1


# ================================================================ 5. 四处一致

def test_four_surfaces_agree_on_the_same_field(window, case_pack):
    """同一栏在编排、界面、审计、提交体里说的是同一句话。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    state = orchestrator.run(case_pack)
    outcome = state.field_outcome("主要诊断")
    assert outcome is not None and outcome.status is FieldStatus.FILLED

    # 界面
    window.load_candidates(state.candidates, package=case_pack)
    row = next(r for r in window.field_table.model().field_rows() if r.field_name == "主要诊断")
    assert row.status == outcome.status.value

    # 确认 → 审计行 → 提交体
    gate = window.confirmation_gate
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    audit_row = gate.audit.for_field("主要诊断")[0]
    body = next(item for item in gate.submission_body() if item["字段名"] == "主要诊断")

    assert audit_row.status == outcome.status.value
    assert body["取值状态"] == outcome.status.value
    assert audit_row.field_value == body["值"] == outcome.value


# ================================================================ 6. 失败支分两类

def test_provenance_failure_has_its_own_wording():
    """「出处失效」与「取材失败」是两句话，且下一步动作不同。

    原文被改写时，编码员该做的是**回原文核对该句**，不是重试取材 ——
    写成同一句就等于让他去重试一个根本没坏的东西。
    """
    assert status_label(FieldStatus.FAILED, FailureCause.PROVENANCE) == "出处失效"
    assert status_label(FieldStatus.FAILED, FailureCause.EXTRACTION) == "取材失败"
    assert status_label(FieldStatus.FAILED, FailureCause.PROVENANCE) != status_label(
        FieldStatus.FAILED, FailureCause.EXTRACTION
    )

    provenance_hint = status_hint(FieldStatus.FAILED, FailureCause.PROVENANCE)
    extraction_hint = status_hint(FieldStatus.FAILED, FailureCause.EXTRACTION)
    assert provenance_hint != extraction_hint
    assert "人工" in provenance_hint and "原文" in provenance_hint
    assert "重试取材" in extraction_hint


def test_unknown_failure_cause_falls_back_to_extraction_wording():
    """未知成因不炸，退回「取材失败」—— 未知按最常见的一类处理。"""
    assert status_label(FieldStatus.FAILED, "不存在的成因") == "取材失败"
    assert status_label(FieldStatus.FAILED, None) == "取材失败"
    assert status_label(FieldStatus.FILLED, FailureCause.PROVENANCE) == "取到值"


def test_provenance_failure_is_not_counted_as_extraction_failure():
    """失败率按成因分：出处失效不算「取材失败」。

    把两类合成一个失败率，就看不出该找信息科（重试取材）还是该找编码员
    （回原文核对）—— 数字失去了指认责任人的能力。
    """
    outcomes = resolve_outcomes(
        [
            _filled("主要诊断"),
            _failed("离院方式"),
            _provenance_failed("主要手术"),
            _absent("拟接收机构名称"),
        ]
    )
    causes = failure_counts(outcomes)
    assert causes["extraction"] == 1
    assert causes["provenance"] == 1

    stats = build_stats(outcomes, confirmed_fields=["主要诊断"])
    assert stats["failed"] == 2, "两类失败合起来仍是 failed 栏数"
    assert stats["failure_rate"] == 0.5, "总失败率仍按 failed 计"
    assert stats["failure_rate_extraction"] == 0.25, "取材失败率只计取材失败"
    assert stats["failure_rate_provenance"] == 0.25, "出处失效率只计出处失效"


def test_provenance_failure_never_enters_submission_body():
    """出处失效字段同样不进提交体 —— 它的值没被核过，不能随首页送出去。"""
    gate = ConfirmationGate()
    gate.load([_provenance_failed("主要诊断")])
    with pytest.raises(ExtractionError):
        gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    assert gate.submission_body() == []
    assert "主要诊断" in gate.failed_fields()


def test_table_shows_provenance_failure_as_its_own_label(window):
    """表格「取值状态」列把出处失效说成「出处失效」，不是「取材失败」。"""
    window.load_candidates([_provenance_failed("主要诊断")])
    rows = {row.field_name: row for row in window.field_table.model().field_rows()}
    assert rows["主要诊断"].to_cells()[2] == "出处失效"

    model = window.field_table.model()
    tooltip = model.data(model.index(0, 2), Qt.ToolTipRole)
    assert "出处失效" in tooltip
    assert "人工" in tooltip


def test_evidence_panel_shows_provenance_next_step(window):
    """出处面板给的下一步是「人工核对原文」，不是「重试取材」。"""
    window.load_candidates([_provenance_failed("主要诊断")])
    model = window.field_table.model()
    window.field_table.setCurrentIndex(model.index(0, 0))
    text = window.evidence_panel.status_text
    assert "出处失效" in text
    assert "人工" in text
    assert "重试取材" not in text


def test_audit_ledger_records_failure_kind_like_the_stats():
    """台账按栏位统计失败时，失败类型与失败率统计用同一套分法。"""
    ledger = AuditLedger()
    ledger.append(
        AuditRow(
            field_name="主要诊断",
            field_value="",
            action="取材失败",
            status=FieldStatus.FAILED.value,
            failure_kind=FailureCause.EXTRACTION.value,
            confirmed_by="李编码员",
            confirmed_at="2026-12-08 10:00:00",
        )
    )
    ledger.append(
        AuditRow(
            field_name="主要手术",
            field_value="",
            action="出处失效",
            status=FieldStatus.FAILED.value,
            failure_kind=FailureCause.PROVENANCE.value,
            confirmed_by="李编码员",
            confirmed_at="2026-12-08 10:01:00",
        )
    )
    counts = ledger.status_counts()
    assert counts["failed"] == 2
    assert counts["extraction"] == 1
    assert counts["provenance"] == 1


def test_drifted_anchor_is_classified_as_provenance_end_to_end(case_pack):
    """真实链路：原文被改写 → 出处失效（不是取材失败）。

    走真实适配层 + 真实锚点工具 + 真实派发漏斗，不手工造候选 ——
    这条链路正是「失败率被出处失效撑大」的来源。
    """
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
    )
    state = orchestrator.run(case_pack)
    anchored = next(c for c in state.candidates if c.evidence and c.field_name == "主要诊断")

    # 把原文改掉，制造漂移
    for document in case_pack.documents:
        if document.doc_id == anchored.evidence.doc_id:
            document.text = document.text.replace(
                anchored.evidence.quote, "急性化脓性阑尾炎（未穿孔）"
            )

    result = EvidenceAnchorTool().invoke(
        {
            "field_name": "主要诊断",
            "value": anchored.evidence.quote,
            "expected": anchored.evidence.to_dict(),
        },
        case_pack,
    )
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["anchor_status"] == "drifted"

    payload = ensure_field_candidates("主要诊断", "evidence_anchor", result, list(result.payload))
    outcome = resolve_outcomes(payload)["主要诊断"]
    assert outcome.status is FieldStatus.FAILED
    assert outcome.failure_cause is FailureCause.PROVENANCE
    assert outcome.provenance_failed is True

    # 统计口径：算作出处失效，不算作取材失败
    stats = build_stats({outcome.field_name: outcome})
    assert stats["extraction"] == 0
    assert stats["provenance"] == 1
    assert stats["failure_rate_extraction"] == 0.0
    assert stats["failure_rate_provenance"] == 1.0


def test_orchestrator_tool_exception_is_classified_as_extraction():
    """工具抛异常属取材侧故障，成因固定为取材失败（下一步是重试取材）。"""
    failed = ensure_field_candidates(
        "主要诊断",
        "doc_extract",
        ToolResult.failed("E2002", "出院记录读取失败"),
        [],
    )
    assert failed[0].failure_cause is FailureCause.EXTRACTION
    assert "取材失败" in failed[0].note
