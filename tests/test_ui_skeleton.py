"""主屏骨架自检：三栏版面、七态、令牌纪律、动效降级。

任务 3 的验收口径（见 task.json）：
起界面无默认样式残留 · 七态齐备 · 1024×768 下三栏不溢出。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
UI_DIR = PROJECT_ROOT / "src" / "frontpage_fill" / "ui"
TEMPLATE_QSS = PROJECT_ROOT / "theme.qss"

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.models import Evidence  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402
from frontpage_fill.ui.motion import duration_ms  # noqa: E402
from frontpage_fill.ui.theming import apply_theme  # noqa: E402


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    return app


@pytest.fixture()
def window(qapp: QApplication):
    win = build_window()
    win.resize(1024, 768)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


# ------------------------------------------------------------------ 版面

def test_window_has_three_columns(window):
    assert window.findChild(object, "CaseListPanel") is not None
    assert window.findChild(object, "FieldTablePanel") is not None
    assert window.findChild(object, "EvidencePanel") is not None
    assert window.splitter.count() == 3


def test_three_columns_do_not_overflow_at_1024x768(window):
    """1024×768 下三栏都在可视宽度内，字段表格不被挤没。"""
    panels = [
        window.findChild(object, "CaseListPanel"),
        window.findChild(object, "FieldTablePanel"),
        window.findChild(object, "EvidencePanel"),
    ]
    widths = [panel.width() for panel in panels]
    assert all(width > 0 for width in widths), f"存在零宽栏：{widths}"
    assert sum(widths) <= window.width(), f"三栏总宽 {sum(widths)} 超出窗口 {window.width()}"
    assert window.field_table.viewport().width() >= 400, "字段表格被挤得过窄"


def test_window_minimum_size_keeps_three_columns(qapp):
    win = build_window()
    assert win.minimumWidth() <= 1024
    assert win.minimumHeight() <= 768


# ------------------------------------------------------------------ 字段表格

def test_field_table_uses_model_view_not_item_widget(window):
    from PySide6.QtWidgets import QTableView

    table = window.field_table
    assert isinstance(table, QTableView)
    assert table.model() is not None
    assert table.model().rowCount() == 0, "骨架阶段不应自带假数据"


def test_field_table_has_sticky_header(window):
    table = window.field_table
    assert table.verticalHeader().isVisible() is False, "行号列应隐藏"
    assert table.horizontalHeader().isVisible() is True
    assert table.horizontalHeader().height() > 0


def test_numeric_column_is_right_aligned_and_monospace(window):
    table = window.field_table
    table.set_rows([["主要诊断", "急性化脓性阑尾炎（穿孔性）", "待确认", "出院记录", "0.94"]])
    model = table.model()
    numeric = model.index(0, 4)

    alignment = model.data(numeric, Qt.TextAlignmentRole)
    assert alignment & Qt.AlignRight, "置信列必须右对齐"

    font = model.data(numeric, Qt.FontRole)
    assert isinstance(font, QFont)
    assert any("mono" in family.lower() or "courier" in family.lower() or "menlo" in family.lower()
               for family in font.families()), f"置信列不是等宽字体：{font.families()}"


def test_field_table_rows_are_editable_free(window):
    from PySide6.QtWidgets import QAbstractItemView

    assert window.field_table.editTriggers() == QAbstractItemView.NoEditTriggers


# ------------------------------------------------------------------ 出处面板

def test_evidence_panel_starts_in_empty_state(window):
    panel = window.evidence_panel
    assert panel.objectName() == "EvidencePanel"
    assert panel.property("state") == "empty"


def test_evidence_panel_renders_doc_quote_and_position(window):
    panel = window.evidence_panel
    evidence = Evidence(
        doc_type="出院记录",
        doc_id="DOC-0001",
        line_no=25,
        char_start=472,
        char_end=485,
        quote="急性化脓性阑尾炎（穿孔性）",
    )
    panel.set_evidence(evidence)

    labels = [label.text() for label in panel.findChildren(object) if hasattr(label, "text")]
    joined = " | ".join(str(item) for item in labels)
    assert "出院记录" in joined
    assert "急性化脓性阑尾炎（穿孔性）" in joined
    assert "25" in joined and "472" in joined and "485" in joined


# ------------------------------------------------------------------ 七态

def test_seven_states_are_covered_by_stylesheet():
    text = TEMPLATE_QSS.read_text(encoding="utf-8")
    for state in [":hover", ":pressed", ":focus", ":disabled"]:
        assert state in text, f"缺少交互态 {state}"
    for state in ['state="empty"', 'state="error"', 'state="loading"']:
        assert state in text, f"缺少状态容器 {state}"
    # 面板级三态：空 / 错 / 加载在三栏面板上都要有对应规则
    for panel in ["#CaseListPanel", "#FieldTablePanel", "#EvidencePanel"]:
        assert f'{panel}[state="empty"]' in text, f"{panel} 缺少空态规则"
        assert f'{panel}[state="error"]' in text, f"{panel} 缺少错态规则"
        assert f'{panel}[state="loading"]' in text, f"{panel} 缺少加载态规则"


def test_theme_is_applied_no_default_stylesheet_left(qapp):
    sheet = qapp.styleSheet()
    assert sheet, "样式表为空，说明没有注入主题"
    for widget_class in ["QMainWindow", "QTableView", "QPushButton", "QHeaderView", "QStatusBar"]:
        assert widget_class in sheet, f"样式表未覆盖 {widget_class}"


# ------------------------------------------------------------------ 动效降级

def test_panel_duration_comes_from_tokens():
    assert duration_ms("duration.3") == 240
    assert duration_ms("duration.4") == 320


def test_reduce_motion_zeroes_panel_duration(monkeypatch):
    monkeypatch.setenv("CF_UI_REDUCE_MOTION", "1")
    assert duration_ms("duration.3") == 0
    assert duration_ms("duration.4") == 0


def test_reduce_motion_zeroes_press_offset():
    """降级后按钮按下不再位移：内边距回到基础值。"""
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("frontpage_fill_theme_check", PROJECT_ROOT / "theme.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["frontpage_fill_theme_check"] = module
    spec.loader.exec_module(module)

    flat = module.load_tokens()
    reduced = module.apply_reduce_motion(flat)
    assert reduced["motion.press-pad-top"] == reduced["space.2"]
    assert reduced["motion.press-pad-bottom"] == reduced["space.2"]
    assert reduced["duration.3"] == "0ms"


# ------------------------------------------------------------------ 令牌纪律

def test_ui_sources_have_no_hardcoded_colour_or_font_size():
    pattern = re.compile(r"#[0-9a-fA-F]{6}\b|rgb\(|rgba\(|font-size\s*[:=]\s*\d")
    offenders = []
    for path in sorted(UI_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            if line.lstrip().startswith("#") and '"""' not in line:
                continue
            if pattern.search(line):
                offenders.append(f"{path.name}:{number}")
    assert not offenders, f"界面层出现裸色值/裸字号：{offenders}"


def test_ui_sources_have_no_emoji_icon():
    # 码点写成转义，源码本身不含 emoji 字面量（否则体检脚本会把测试文件也当成图标）
    emoji = re.compile("[\\U0001F300-\\U0001FAFF\\u2600-\\u27BF]")
    offenders = []
    for path in sorted(UI_DIR.glob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if emoji.search(line):
                offenders.append(f"{path.name}:{number}")
    assert not offenders, f"界面层出现 emoji 图标：{offenders}"


def test_every_interactive_widget_has_focus_style():
    """焦点可见：交互控件在样式表里都要有 :focus 规则。"""
    text = TEMPLATE_QSS.read_text(encoding="utf-8")
    for widget_class in ["QPushButton", "QLineEdit", "QComboBox", "QCheckBox", "QRadioButton"]:
        assert f"{widget_class}:focus" in text, f"{widget_class} 缺少焦点态"


def test_application_entrypoint_builds_window(qapp):
    app = create_application([])
    assert isinstance(app, QApplication)
    win = build_window()
    assert win.windowTitle() == "病案首页智能填报"
    win.close()
