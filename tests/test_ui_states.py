"""界面接线②的验收用例：托盘常驻 + 阶段进度 + 主屏四态 + 三件套导出。

锁住本任务的三条硬纪律：

1. **主屏四态各自可复现** —— 满数据 / 空 / 错 / 加载，四态互斥，
   同一时刻只亮一个横幅（两个横幅同时亮等于没告诉人发生什么）；
2. **导出三件套与审计表逐条一致** —— 导出的审计行就是确认闸门的台账原样，
   确认人 / 确认时间 / 出处 / 原文句一个字段都不能差；
3. **后台取材不推进状态机之外的东西** —— 取材未收敛时候选照常给，缺口说清楚；
   取材失败时落错态并带错误码，**不静默**。

另外锁住托盘的两件事：阶段进度可见、``pending_ack`` 亮起提醒
（超时待重投与平台拒收是两回事，混起来会让人以为这份首页被拒了）。
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.audit.ledger import AUDIT_COLUMNS  # noqa: E402
from frontpage_fill.confirm import ConfirmationChoice  # noqa: E402
from frontpage_fill.export import audit_rows_from_csv  # noqa: E402
from frontpage_fill.state.order_state import STAGE_CHAIN  # noqa: E402
from frontpage_fill.ui.app import build_window  # noqa: E402
from frontpage_fill.ui.theming import apply_theme  # noqa: E402
from frontpage_fill.ui.worker import run_extraction  # noqa: E402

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


@pytest.fixture()
def window(qapp: QApplication):
    win = build_window()
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _visible_labels(window) -> str:
    """窗口里当前可见的文字（用来断言横幅内容）。"""
    chunks = []
    for label in window.findChildren(object):
        if not hasattr(label, "text") or not hasattr(label, "isVisible"):
            continue
        try:
            if label.isVisible():
                chunks.append(str(label.text()))
        except RuntimeError:  # pragma: no cover - 控件已销毁
            continue
    return " | ".join(chunks)


# ------------------------------------------------------------------ 四态

def test_empty_state_is_the_default_and_offers_the_next_action(window):
    """空态：还没导入病历包，给下一步动作，不留一张空白表。"""
    assert window.body_state == "empty"
    assert window._empty_frame.isVisible()
    assert not window._loading_frame.isVisible()
    assert not window._error_frame.isVisible()
    assert "导入病历包" in _visible_labels(window)
    assert not window._export_button.isEnabled(), "没有候选时不该能导出"


def test_loading_state_shows_stage_progress(window):
    """加载态：取材在后台跑，给阶段进度。"""
    window.set_loading("extracting", "开始取材编排")
    assert window.body_state == "loading"
    assert window._loading_frame.isVisible()
    assert not window._empty_frame.isVisible()
    assert not window._error_frame.isVisible()
    assert "extracting" in window._loading_stage_label.text()


def test_error_state_shows_error_code_and_recovery_paths(window):
    """错态：给错误码 + 三条恢复路径（不只说「失败了」）。"""
    window.set_error("E5002", "模型端点读超时：未取到候选值")
    assert window.body_state == "error"
    assert window._error_frame.isVisible()
    assert not window._loading_frame.isVisible()
    assert not window._empty_frame.isVisible()

    title = window._error_title.text()
    assert "E5002" in title
    text = _visible_labels(window)
    assert "模型端点读超时" in text
    for hint in ("重试取材", "切确定性方案", "人工处理"):
        assert hint in text, f"错态缺恢复路径：{hint}"


def test_ready_state_shows_candidates(window, case_pack, qapp):
    """满数据：真实候选入表，空/加载/错三横幅都收起。"""
    outcome = run_extraction(case_pack)
    window.load_candidates(outcome.candidates, package=outcome.package, trace=outcome.trace)
    qapp.processEvents()

    assert window.body_state == "ready"
    assert not window._empty_frame.isVisible()
    assert not window._loading_frame.isVisible()
    assert not window._error_frame.isVisible()
    assert window.field_table.model().rowCount() > 0
    assert window._export_button.isEnabled()


def test_only_one_banner_is_visible_at_a_time(window):
    """四态互斥：同一时刻只亮一个横幅。"""
    for setter in (
        lambda: window.set_loading("extracting"),
        lambda: window.set_error("E2002", "取材线程异常终止"),
        lambda: window.set_body_state("empty"),
    ):
        setter()
        visible = [
            frame
            for frame in (window._empty_frame, window._loading_frame, window._error_frame)
            if frame.isVisible()
        ]
        assert len(visible) == 1, f"同时亮了 {len(visible)} 个横幅"


# ------------------------------------------------------------------ 后台取材

def test_background_extraction_fills_the_table_and_reports_stage(window, case_pack, qapp):
    """后台取材：线程池里跑完，候选进表，阶段一路推进到「候选已就绪」。"""
    stages: list[str] = []
    window.controller.stage_changed.connect(lambda stage, detail: stages.append(stage))

    window.start_extraction(case_pack)
    assert window.body_state == "loading", "取材一开始就该是加载态"
    assert window.controller.wait(60000)
    qapp.processEvents()

    assert window.controller.busy is False
    assert window.outcome is not None
    assert window.outcome.converged is True
    assert window.field_table.model().rowCount() > 0
    assert window.body_state == "ready"
    assert stages[-1] == "candidates_ready"
    for stage in ("received", "extracting", "candidates_ready"):
        assert stage in stages, f"阶段没推进到 {stage}：{stages}"


def test_stage_chain_is_the_shared_one(window):
    """阶段链取自状态机（托盘与状态栏同一份口径）。"""
    assert STAGE_CHAIN == (
        "received",
        "extracting",
        "candidates_ready",
        "confirming",
        "submitting",
        "submitted",
    )
    window.set_stage("confirming", "逐条确认")
    assert "confirming" in window._stage_label.text()
    assert window.tray.stage == "confirming"


# ------------------------------------------------------------------ 托盘

def test_tray_shows_stage_progress(window):
    """托盘：阶段进度可见（窗口最小化时也看得见）。"""
    window.set_stage("extracting", "开始取材编排")
    assert window.tray.stage == "extracting"
    assert "取材中" in window.tray.toolTip()
    assert "开始取材编排" in window.tray.toolTip()


def test_tray_lights_up_on_pending_ack(window):
    """待重投：托盘亮起，提醒语说的是「待重投」而不是「提交失败」。"""
    window.notify_pending_ack("住院号示例-001", "提交超时，平台回执未到")
    assert window.tray.alert is True
    assert window.tray.stage == "pending_ack"
    assert "待重投" in window.tray.toolTip()

    window.tray.clear_alert()
    assert window.tray.alert is False
    assert "待重投" not in window.tray.toolTip(), "提醒撤了，气泡里不该还写着待重投"


# ------------------------------------------------------------------ 三件套导出

def test_export_bundle_lands_three_files(window, case_pack, tmp_path, qapp):
    """导出三件套：填报表 xlsx + 审计行 csv + 轨迹 JSON，同批落盘。"""
    outcome = run_extraction(case_pack)
    window.load_candidates(outcome.candidates, package=outcome.package, trace=outcome.trace)
    qapp.processEvents()

    artifacts = window.export_bundle_to(tmp_path)
    assert artifacts is not None
    assert artifacts.xlsx_path.exists()
    assert artifacts.audit_path.exists()
    assert artifacts.trace_path.exists()
    assert artifacts.field_count > 0


def test_exported_audit_rows_match_the_confirmation_ledger(window, case_pack, tmp_path, qapp):
    """导出的审计行与确认闸门的台账**逐条一致**（不是另抄一份）。"""
    outcome = run_extraction(case_pack)
    window.load_candidates(outcome.candidates, package=outcome.package, trace=outcome.trace)
    qapp.processEvents()

    window.confirmation_gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    ledger_rows = window.confirmation_gate.audit.rows()

    artifacts = window.export_bundle_to(tmp_path)
    assert artifacts is not None
    assert artifacts.confirmed is True

    exported = audit_rows_from_csv(artifacts.audit_path)
    assert len(exported) == len(ledger_rows)
    for exported_row, ledger_row in zip(exported, ledger_rows):
        assert exported_row.field_name == ledger_row.field_name
        assert exported_row.field_value == ledger_row.field_value
        assert exported_row.candidate_value == ledger_row.candidate_value
        assert exported_row.action == ledger_row.action
        assert exported_row.status == ledger_row.status
        assert exported_row.source_doc == ledger_row.source_doc
        assert exported_row.source_locator == ledger_row.source_locator
        assert exported_row.quote == ledger_row.quote
        assert exported_row.confirmed_by == ledger_row.confirmed_by
        assert exported_row.confirmed_at == ledger_row.confirmed_at

    # 审计行 CSV 的列序就是台账的列序（导出与界面同一份真源）
    with artifacts.audit_path.open("r", encoding="utf-8-sig", newline="") as handle:
        header = next(csv.reader(handle))
    assert header == AUDIT_COLUMNS
    assert "李编码员" in artifacts.audit_path.read_text(encoding="utf-8-sig")


def test_exported_trace_carries_case_and_candidates(window, case_pack, tmp_path, qapp):
    """轨迹 JSON 带病历包与候选（复盘靠这两样重建，不重跑取材）。"""
    outcome = run_extraction(case_pack)
    window.load_candidates(outcome.candidates, package=outcome.package, trace=outcome.trace)
    qapp.processEvents()

    artifacts = window.export_bundle_to(tmp_path)
    assert artifacts is not None
    trace = json.loads(artifacts.trace_path.read_text(encoding="utf-8"))
    assert trace["case"]["inpatient_no"] == case_pack.inpatient_no
    assert trace["converged"] is True
    assert trace["candidates"], "轨迹里没有候选，复盘无从重建"
    assert trace["order_state"] == "candidates_ready"


def test_export_without_candidates_does_not_write_empty_files(window, tmp_path):
    """没有候选时导出会说清楚，**不**产出一堆空行文件。"""
    artifacts = window.export_bundle_to(tmp_path)
    assert artifacts is None
    assert "请先导入病历包" in window._status_left.text()
    assert not list(tmp_path.glob("*.xlsx"))


def test_export_candidate_state_rows_are_not_marked_confirmed(window, case_pack, tmp_path, qapp):
    """没确认过的字段按**候选态**导出：动作列写「未确认（候选态）」，确认人留空。"""
    outcome = run_extraction(case_pack)
    window.load_candidates(outcome.candidates, package=outcome.package, trace=outcome.trace)
    qapp.processEvents()

    artifacts = window.export_bundle_to(tmp_path)
    assert artifacts is not None
    assert artifacts.confirmed is False
    rows = audit_rows_from_csv(artifacts.audit_path)
    assert rows
    for row in rows:
        assert row.action == "未确认（候选态）"
        assert row.confirmed_by == ""
        assert row.confirmed_at == ""
