#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""令牌层渲染核验：把 theme.qss 真正装到 Qt 控件上并截图。

这不是设计稿。脚本走的是与产品界面完全相同的注入路径：
``theme.apply_theme(app)`` → ``QApplication.setStyleSheet`` → 真实控件渲染 → ``grab()``。

产出（docs/screenshots/）：

* ``theme-tokens-01-control-states.png`` 按钮七态、输入态、进度与空/错/加载容器
* ``theme-tokens-02-table-and-semantic.png`` 字段表格、语义四色、状态栏

主屏四态（满数据 / 空态 / 错态 / 加载态）的界面截图在任务 47 采集，
本脚本只核验令牌与样式表这一层。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt, QAbstractTableModel, QModelIndex
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QStatusBar,
    QTableView,
    QVBoxLayout,
    QWidget,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"

_spec = importlib.util.spec_from_file_location("frontpage_fill_theme", PROJECT_ROOT / "theme.py")
theme = importlib.util.module_from_spec(_spec)
sys.modules["frontpage_fill_theme"] = theme
_spec.loader.exec_module(theme)

TOKENS = theme.load_tokens()
ICONS = PROJECT_ROOT / "assets" / "icons"


def set_state(widget: QWidget, state: str) -> None:
    """切换动态属性态（empty / error / loading），并让样式重新生效。"""
    widget.setProperty("state", state)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def styled_label(text: str, token: str, foreground_token: str) -> QLabel:
    label = QLabel(text)
    label.setStyleSheet(
        f"background-color: {TOKENS[token]}; color: {TOKENS[foreground_token]};"
        f"border-radius: {TOKENS['radius.md']}; padding: {TOKENS['space.2']} {TOKENS['space.4']};"
        f"font-size: {TOKENS['font.size.sm']};"
    )
    label.setAlignment(Qt.AlignCenter)
    return label


class FieldModel(QAbstractTableModel):
    """字段表格样例：值 / 状态 / 出处 / 置信 —— 均为脱敏占位内容。"""

    HEADERS = ["首页字段", "候选值", "状态", "出处文书", "置信"]
    ROWS = [
        ["主要诊断", "急性化脓性阑尾炎（穿孔性）", "已采纳", "出院记录", "0.94"],
        ["手术操作", "阑尾切除术", "已采纳", "手术记录", "0.91"],
        ["离院方式", "医嘱离院", "来源中确无", "出院记录", "-"],
        ["入院病情", "入院前已有", "待确认", "入院记录", "0.72"],
        ["其他诊断", "低钾血症", "取材失败", "-", "-"],
    ]

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self.ROWS)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.HEADERS)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.DisplayRole:
            return self.ROWS[index.row()][index.column()]
        if role == Qt.TextAlignmentRole and index.column() == 4:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None

    def headerData(self, section: int, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.HEADERS[section]
        return None


def build_control_specimen() -> QWidget:
    window = QWidget()
    window.setWindowTitle("病案首页智能填报 · 令牌渲染核验")
    window.resize(1000, 660)

    root = QVBoxLayout(window)
    root.setContentsMargins(24, 20, 24, 16)
    root.setSpacing(16)

    title = QLabel("令牌渲染核验 · 控件七态")
    title.setProperty("role", "title")
    root.addWidget(title)

    hint = QLabel("全部颜色、字号、间距来自 design-system/default/tokens.json，经 theme.py 渲染注入")
    hint.setProperty("role", "hint")
    root.addWidget(hint)

    buttons = QHBoxLayout()
    buttons.setSpacing(8)

    def make_button(text: str, variant: str = "", enabled: bool = True) -> QPushButton:
        button = QPushButton(text)
        if variant:
            button.setProperty("variant", variant)
        button.setEnabled(enabled)
        buttons.addWidget(button)
        return button

    make_button("主操作（每屏一个）", "primary")
    make_button("次要操作")
    make_button("退回重填", "danger")
    make_button("查看原文", "ghost")
    make_button("已禁用", "", False)
    root.addLayout(buttons)

    states_row = QHBoxLayout()
    states_row.setSpacing(8)
    caption = QLabel("七态：")
    caption.setProperty("role", "hint")
    states_row.addWidget(caption)
    for label, specimen, variant, enabled in [
        ("默认", None, "", True),
        ("悬停", "hover", "", True),
        ("按下", "pressed", "", True),
        ("焦点可见", "focus", "", True),
        ("禁用", None, "", False),
    ]:
        button = QPushButton(label)
        if variant:
            button.setProperty("variant", variant)
        if specimen:
            button.setProperty("specimen", specimen)
        button.setEnabled(enabled)
        states_row.addWidget(button)
    busy = QPushButton("加载中")
    busy.setProperty("busy", "true")
    states_row.addWidget(busy)
    states_row.addStretch(1)
    root.addLayout(states_row)

    fields = QGridLayout()
    fields.setHorizontalSpacing(12)
    fields.setVerticalSpacing(8)

    normal = QLineEdit("急性化脓性阑尾炎（穿孔性）")
    normal.setPlaceholderText("字段候选值")
    fields.addWidget(QLabel("正常输入"), 0, 0)
    fields.addWidget(normal, 0, 1)

    errored = QLineEdit("B4231")
    errored.setProperty("state", "error")
    errored.setToolTip("编码长度不符合 ICD-10 结构校验，请改回 6 位")
    fields.addWidget(QLabel("错误输入"), 1, 0)
    fields.addWidget(errored, 1, 1)

    disabled = QLineEdit("来源中确无")
    disabled.setEnabled(False)
    fields.addWidget(QLabel("禁用输入"), 2, 0)
    fields.addWidget(disabled, 2, 1)

    combo = QComboBox()
    combo.addItems(["采纳", "改写", "留空并说明"])
    fields.addWidget(QLabel("下拉选择"), 3, 0)
    fields.addWidget(combo, 3, 1)

    checkbox = QCheckBox("只看未确认字段")
    checkbox.setChecked(True)
    fields.addWidget(QLabel("勾选"), 4, 0)
    fields.addWidget(checkbox, 4, 1)

    progress = QProgressBar()
    progress.setValue(62)
    progress.setFormat("取材进行中 %p%")
    fields.addWidget(QLabel("加载态"), 5, 0)
    fields.addWidget(progress, 5, 1)

    root.addLayout(fields)

    states = QHBoxLayout()
    states.setSpacing(12)

    empty = QFrame()
    empty.setObjectName("EvidencePanel")
    set_state(empty, "empty")
    empty_layout = QVBoxLayout(empty)
    empty_title = QLabel("尚未导入住院病历包")
    empty_title.setProperty("role", "section")
    empty_hint = QLabel("把病历包拖进窗口，或用「导入病历包」选择目录")
    empty_hint.setProperty("role", "hint")
    empty_layout.addWidget(empty_title)
    empty_layout.addWidget(empty_hint)
    states.addWidget(empty, 1)

    error = QFrame()
    set_state(error, "error")
    error_layout = QVBoxLayout(error)
    error_title = QLabel("取材失败：HIS 只读视图连接超时")
    error_title.setProperty("role", "section")
    error_hint = QLabel("错误码 HIS_TIMEOUT，可重试或改用文件投递")
    error_hint.setProperty("role", "hint")
    error_layout.addWidget(error_title)
    error_layout.addWidget(error_hint)
    states.addWidget(error, 1)

    loading = QFrame()
    set_state(loading, "loading")
    loading_layout = QVBoxLayout(loading)
    loading_title = QLabel("正在从 5 个来源取材")
    loading_title.setProperty("role", "section")
    loading_hint = QLabel("已调用 3 个工具，字段尚未齐备")
    loading_hint.setProperty("role", "hint")
    loading_layout.addWidget(loading_title)
    loading_layout.addWidget(loading_hint)
    states.addWidget(loading, 1)

    root.addLayout(states)

    status = QStatusBar()
    status.showMessage("住院号 <示例> · 病案号 <示例> · 提交版本 v1 · 待确认 3 项")
    root.addWidget(status)

    window._focus_target = normal
    window._hover_target = buttons.itemAt(1).widget()
    window._press_target = buttons.itemAt(2).widget()
    return window


def build_table_specimen() -> QWidget:
    window = QWidget()
    window.setWindowTitle("病案首页智能填报 · 令牌渲染核验（表格）")
    window.resize(1000, 620)

    root = QVBoxLayout(window)
    root.setContentsMargins(24, 20, 24, 16)
    root.setSpacing(16)

    title = QLabel("令牌渲染核验 · 字段表格与语义色")
    title.setProperty("role", "title")
    root.addWidget(title)

    chips = QHBoxLayout()
    chips.setSpacing(8)
    chips.addWidget(styled_label("违规 · 必须处理", "color.danger-subtle", "color.danger"))
    chips.addWidget(styled_label("待确认 · 临界", "color.warning-subtle", "color.warning"))
    chips.addWidget(styled_label("已闭环 · 通过", "color.success-subtle", "color.success"))
    chips.addWidget(styled_label("口径提示", "color.info-subtle", "color.info"))
    chips.addStretch(1)
    root.addLayout(chips)

    table = QTableView()
    table.setModel(FieldModel())
    table.setAlternatingRowColors(True)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setStretchLastSection(True)
    table.setColumnWidth(0, 140)
    table.setColumnWidth(1, 300)
    table.setColumnWidth(2, 140)
    table.setColumnWidth(3, 160)
    table.setSelectionBehavior(QTableView.SelectRows)
    table.setSelectionMode(QTableView.SingleSelection)
    table.setShowGrid(True)
    root.addWidget(table, 1)

    legend = QLabel("表格：粘性表头 · 行悬停高亮 · 数值列右对齐等宽（tabular-nums 等价实现）")
    legend.setProperty("role", "hint")
    root.addWidget(legend)

    status = QStatusBar()
    status.showMessage("覆盖字段 5 / 44 · 已确认 2 · 待确认 2 · 取材失败 1")
    root.addWidget(status)
    return window


def capture(window: QWidget, path: Path) -> None:
    window.show()
    app = QApplication.instance()
    app.processEvents()
    focus_target = getattr(window, "_focus_target", None)
    if focus_target is not None:
        focus_target.setFocus(Qt.OtherFocusReason)
    hover_target = getattr(window, "_hover_target", None)
    if hover_target is not None:
        QTest.mouseMove(hover_target, hover_target.rect().center())
    press_target = getattr(window, "_press_target", None)
    if press_target is not None:
        QTest.mousePress(press_target, Qt.LeftButton, pos=press_target.rect().center())
    app.processEvents()
    window.repaint()
    app.processEvents()
    path.parent.mkdir(parents=True, exist_ok=True)
    pixmap = window.grab()
    pixmap.save(str(path))
    print(f"已保存：{path.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")


def main() -> int:
    app = QApplication(sys.argv)
    theme.apply_theme(app)

    capture(build_control_specimen(), OUT_DIR / "theme-tokens-01-control-states.png")
    capture(build_table_specimen(), OUT_DIR / "theme-tokens-02-table-and-semantic.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
