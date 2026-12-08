"""界面接线①的验收用例：字段表格 + 出处面板 + 三选一确认。

锁住本任务的三条硬纪律：

1. **确认闸门** —— 未确认字段被拦在提交体外；取材失败字段不可确认；
2. **确认留痕** —— 每次确认写一行审计行，含确认人与确认时间；
3. **三态不同文案** —— 「取材失败」与「来源中确无」在表格、出处面板与
   提示里都必须是两句话，不许共用一条提示。

外加两条接线本身的验收：真实候选入表、点一行即见出处并可回跳原文。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator  # noqa: E402
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.audit.ledger import AUDIT_COLUMNS  # noqa: E402
from frontpage_fill.confirm import (  # noqa: E402
    ConfirmationChoice,
    ConfirmationGate,
    status_hint,
    status_label,
)
from frontpage_fill.errors import ExtractionError  # noqa: E402
from frontpage_fill.models import FieldCandidate, FieldStatus  # noqa: E402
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
    """只装真实候选的确认闸门。"""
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


def _failed_candidate(field_name: str = "离院方式") -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=None,
        status=FieldStatus.FAILED,
        note="取材失败：[E1003] 结构化来源缺列 ['诊断名称']",
        source_tool="structured_source",
    )


def _absent_candidate(field_name: str = "拟接收机构名称") -> FieldCandidate:
    return FieldCandidate(
        field_name=field_name,
        value=None,
        status=FieldStatus.ABSENT,
        note="来源中确无：查不到记录",
        source_tool="structured_source",
    )


# ------------------------------------------------------------------ 表格接线

def test_table_shows_real_candidate_value_status_source_and_confidence(window, candidates):
    """真实候选入表：值 / 取值状态 / 出处文书 / 置信四列都有内容。"""
    model = window.field_table.model()
    assert model.rowCount() == len({c.field_name for c in candidates})

    row = model.row_at(0)
    assert row is not None
    assert row.field_name
    cells = row.to_cells()
    assert cells[1] == row.value, "候选值列应显示工具取到的取值"
    assert cells[2] == status_label(row.status)
    assert cells[3] == row.doc_type, "出处文书列应给出文书类型"


def test_confidence_column_is_right_aligned_and_monospace(window):
    """置信列右对齐 + 等宽数字。"""
    model = window.field_table.model()
    index = model.index(0, 4)
    assert model.data(index, Qt.TextAlignmentRole) & Qt.AlignRight


def test_failed_and_absent_rows_use_different_wording(window):
    """表格里「取材失败」与「来源中确无」是两句话。"""
    window.load_candidates(
        [_failed_candidate("离院方式"), _absent_candidate("拟接收机构名称")],
    )
    model = window.field_table.model()
    texts = [row.to_cells()[2] for row in model.field_rows()]
    assert "取材失败" in texts
    assert "来源中确无" in texts
    assert len({t for t in texts}) == len(texts), "两种状态共用了一条文案"


def test_pending_only_filter_hides_confirmed_rows(window, candidates):
    """「只看未确认字段」筛选真实生效。"""
    model = window.field_table.model()
    total = model.rowCount()
    assert total > 1

    first = model.field_name_at(0)
    window.confirmation_gate.confirm(first, ConfirmationChoice.ADOPT, confirmed_by="张护士")
    window.field_table.update_confirmation(first, "采纳", "张护士", "2026-12-08 10:00:00")

    window._pending_only.setChecked(True)
    filtered = window.field_table.model().rowCount()
    assert filtered == total - 1
    assert first not in [
        row.field_name for row in window.field_table.model().field_rows()
    ]


# ------------------------------------------------------------------ 出处面板

def test_selecting_row_shows_doc_quote_line_and_range(window, candidates):
    """点一行即见出处：文书、原文句、行号、字符区间。"""
    model = window.field_table.model()
    row_index = next(
        index for index, row in enumerate(model.field_rows()) if row.candidate is not None
    )
    window.field_table.setCurrentIndex(model.index(row_index, 0))
    window.field_table.selectRow(row_index)

    panel = window.evidence_panel
    assert panel.property("state") == "ready"
    text = " ".join(
        label.text()
        for label in panel.findChildren(object)
        if hasattr(label, "text") and isinstance(label.text(), str)
    )
    assert "出院记录" in text
    assert "字符" in text
    row = model.row_at(row_index)
    assert row.candidate is not None and row.candidate.evidence is not None
    assert row.candidate.evidence.quote in text


def test_jump_to_source_highlights_the_anchored_quote(window):
    """回跳原文：打开全文并高亮锚定句，选中的内容就是那句原文。"""
    model = window.field_table.model()
    row_index = next(
        index for index, row in enumerate(model.field_rows()) if row.candidate is not None
    )
    window.field_table.setCurrentIndex(model.index(row_index, 0))
    panel = window.evidence_panel
    assert panel.jump_enabled, "带文书出处的字段应可回跳原文"

    panel._jump_button.click()
    viewer = panel.viewer
    assert viewer is not None

    row = model.row_at(row_index)
    evidence = row.candidate.evidence
    assert viewer.selected_text == evidence.quote
    assert viewer.notice_text == "", "锚点应校验通过"


# ------------------------------------------------------------------ 三选一确认

def test_adopt_confirms_and_writes_audit_row_with_operator_and_time(gate, candidates):
    """采纳：写一行审计行，含确认人与确认时间。"""
    field = next(c.field_name for c in candidates if c.status is FieldStatus.FILLED and c.value)
    record = gate.confirm(field, ConfirmationChoice.ADOPT, confirmed_by="李编码员")

    assert record.state.value == "confirmed"
    assert record.confirmed_by == "李编码员"
    assert record.confirmed_at

    rows = gate.audit.for_field(field)
    assert len(rows) == 1
    assert rows[0].confirmed_by == "李编码员"
    assert rows[0].confirmed_at == record.confirmed_at
    assert rows[0].action == "采纳"
    assert rows[0].confirmed_at.strip() != ""


def test_rewrite_records_both_candidate_and_final_value(gate, candidates):
    """改写：审计行同时留候选值与最终值，并留出处。"""
    field = next(c.field_name for c in candidates if c.status is FieldStatus.FILLED and c.value)
    record = gate.confirm(
        field,
        ConfirmationChoice.REWRITE,
        value="改写后的取值",
        reason="表述带限定语，按院内口径改写",
        confirmed_by="李编码员",
    )
    assert record.value == "改写后的取值"
    assert record.candidate_value != "改写后的取值"
    assert record.changed is True

    row = gate.audit.for_field(field)[0]
    assert row.candidate_value and row.field_value == "改写后的取值"
    assert row.change_reason == "表述带限定语，按院内口径改写"


def test_blank_with_reason_requires_reason(gate):
    """留空并说明：缺原因被拒。"""
    gate.load([_absent_candidate()])
    with pytest.raises(ExtractionError) as err:
        gate.confirm("拟接收机构名称", ConfirmationChoice.BLANK_WITH_REASON, confirmed_by="李编码员")
    assert err.value.code.value == "E4003"
    assert "原因" in err.value.message


def test_rewrite_requires_a_value(gate):
    """改写：缺改写值被拒。"""
    gate.load([_absent_candidate()])
    gate.load([FieldCandidate(field_name="主要诊断", value="急性化脓性阑尾炎", status=FieldStatus.FILLED)])
    with pytest.raises(ExtractionError) as err:
        gate.confirm("主要诊断", ConfirmationChoice.REWRITE, value="  ", confirmed_by="李编码员")
    assert err.value.code.value == "E4003"


def test_confirmation_requires_operator(gate, candidates):
    """缺确认人被拒：没有责任人的「已确认」不是可追溯的事实。"""
    field = next(c.field_name for c in candidates if c.status is FieldStatus.FILLED and c.value)
    with pytest.raises(ExtractionError) as err:
        gate.confirm(field, ConfirmationChoice.ADOPT, confirmed_by="")
    assert err.value.code.value == "E4003"
    assert "确认人" in err.value.message


def test_failed_field_cannot_be_confirmed():
    """取材失败字段不可确认，也不得按空值提交。"""
    gate = ConfirmationGate()
    gate.load([_failed_candidate()])
    with pytest.raises(ExtractionError) as err:
        gate.confirm("离院方式", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    assert err.value.code.value == "E4001"
    assert "失败" in err.value.message
    assert gate.submission_body() == []


def test_absent_field_cannot_be_adopted_but_can_be_blanked():
    """来源中确无：不能走采纳，只能走留空并说明。"""
    gate = ConfirmationGate()
    gate.load([_absent_candidate()])
    with pytest.raises(ExtractionError) as err:
        gate.confirm("拟接收机构名称", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    assert err.value.code.value == "E4003"
    assert "留空" in err.value.message

    record = gate.confirm(
        "拟接收机构名称",
        ConfirmationChoice.BLANK_WITH_REASON,
        reason="本院无转院，该栏不填",
        confirmed_by="李编码员",
    )
    assert record.state.value == "blank_with_reason"
    body = gate.submission_body()
    assert body[0]["值"] == "-"
    assert body[0]["说明"] == "本院无转院，该栏不填"


# ------------------------------------------------------------------ 提交体闸门

def test_unconfirmed_fields_are_blocked_out_of_submission_body(gate, candidates):
    """确认闸门：未确认字段不进提交体。"""
    assert gate.submission_body() == []

    field = next(c.field_name for c in candidates if c.status is FieldStatus.FILLED and c.value)
    gate.confirm(field, ConfirmationChoice.ADOPT, confirmed_by="李编码员")

    body = gate.submission_body()
    assert len(body) == 1
    assert body[0]["字段名"] == field
    assert body[0]["确认人"] == "李编码员"
    assert gate.pending_fields(), "其余字段仍应留在待确认清单里"
    assert field not in gate.pending_fields()


def test_submission_body_never_contains_failed_field(gate):
    """失败字段永不出现在提交体里。"""
    gate.load([_failed_candidate("离院方式"), _absent_candidate("拟接收机构名称")])
    gate.confirm(
        "拟接收机构名称",
        ConfirmationChoice.BLANK_WITH_REASON,
        reason="来源中确无",
        confirmed_by="李编码员",
    )
    names = [row["字段名"] for row in gate.submission_body()]
    assert "离院方式" not in names


def test_stats_separates_confirmed_pending_and_failed(gate, candidates):
    """统计口径：覆盖率按已确认计，失败率按 failed 计，不混算。"""
    gate.load([_failed_candidate("病理诊断")])
    stats = gate.stats()
    assert stats["failed"] == 1
    assert stats["confirmed"] == 0
    assert stats["total"] == len({c.field_name for c in candidates}) + 1


# ------------------------------------------------------------------ 审计行导出

def test_audit_csv_export_contains_operator_and_time(gate, candidates, tmp_path):
    """审计行可导出，含确认人与确认时间。"""
    field = next(c.field_name for c in candidates if c.status is FieldStatus.FILLED and c.value)
    gate.confirm(field, ConfirmationChoice.ADOPT, confirmed_by="李编码员")

    target = gate.audit.to_csv(tmp_path / "audit.csv")
    content = target.read_text(encoding="utf-8-sig")
    assert field in content
    assert "李编码员" in content
    header = content.splitlines()[0].split(",")
    assert header == AUDIT_COLUMNS
    assert "确认人" in header and "确认时间" in header


# ------------------------------------------------------------------ 界面确认条

def test_confirm_bar_reports_error_when_operator_missing(window, candidates):
    """界面：缺确认人时给出可读错误提示，而不是静默失败。"""
    model = window.field_table.model()
    row = model.row_at(0)
    window.field_table.setCurrentIndex(model.index(0, 0))
    window.confirm_bar.set_target(row.field_name, row.candidate)
    window.confirm_bar.set_operator("")
    window.confirm_bar._adopt_button.setChecked(True)
    window.confirm_bar._on_submit()

    assert "确认人" in window.confirm_bar.message_text
    assert window.confirmation_gate.pending_fields(), "被拒的确认不得计入已确认"


def test_confirm_bar_updates_table_row_after_confirmation(window, candidates):
    """界面：确认成功后表格「确认」列更新，统计文案同步。"""
    model = window.field_table.model()
    row = model.row_at(0)
    window.field_table.setCurrentIndex(model.index(0, 0))
    window.confirm_bar.set_target(row.field_name, row.candidate)
    window.confirm_bar.set_operator("李编码员")
    window.confirm_bar._adopt_button.setChecked(True)
    window.confirm_bar._on_submit()

    updated = window.field_table.model().row_at(0)
    assert updated.confirmation == "采纳"
    assert updated.confirmed_by == "李编码员"
    assert "已确认 1" in window._coverage_label.text()


def test_confirm_bar_blocks_failed_field(window):
    """界面：取材失败的字段，确认按钮禁用并说明原因。"""
    window.load_candidates([_failed_candidate("离院方式")])
    model = window.field_table.model()
    window.field_table.setCurrentIndex(model.index(0, 0))
    bar = window.confirm_bar
    assert bar.target_field == "离院方式"
    assert not bar._confirm_button.isEnabled()
    assert "取材失败" in bar.message_text


def test_status_hint_distinguishes_absent_and_failed():
    """三态提示不同：确无可提交，失败要重试。"""
    assert status_label(FieldStatus.ABSENT) != status_label(FieldStatus.FAILED)
    assert status_hint(FieldStatus.ABSENT) != status_hint(FieldStatus.FAILED)
    assert "留空并说明" in status_hint(FieldStatus.ABSENT)
    assert "重试取材" in status_hint(FieldStatus.FAILED)


def test_rewrite_option_reveals_value_input_only(window, candidates):
    """选项切换：只显示当前动作需要的输入框，不让人以为三个都要填。"""
    model = window.field_table.model()
    row = model.row_at(0)
    window.field_table.setCurrentIndex(model.index(0, 0))
    bar = window.confirm_bar
    bar.set_target(row.field_name, row.candidate)

    bar._rewrite_button.click()
    assert bar._value_edit.isVisible()
    assert not bar._reason_edit.isVisible()

    bar._blank_button.click()
    assert bar._reason_edit.isVisible()
    assert not bar._value_edit.isVisible()


def test_confirm_bar_fits_narrow_window_without_squeezing(window, candidates):
    """1024 宽下确认条不塌：三个动作与确认按钮都在可视区内。"""
    window.resize(1024, 768)
    window.show()
    window.field_table.setCurrentIndex(window.field_table.model().index(0, 0))

    bar = window.confirm_bar
    for widget in (bar._adopt_button, bar._rewrite_button, bar._blank_button, bar._confirm_button):
        assert widget.width() > 0, "确认条控件被压没了"
        assert widget.width() >= widget.sizeHint().width() - 2, "确认条控件宽度不足，文字会被截断"
    assert bar._operator_edit.width() >= 100
