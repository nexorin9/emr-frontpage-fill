"""三选一确认条：采纳 / 改写 / 留空并说明。

编码员在每一栏上只做三个手势之一，因此确认控件只给三个选项，
不给「确认 / 取消」这种把事情推回给系统的按钮。

* **采纳** —— 原样收下候选值；
* **改写** —— 填一个改写值（输入框随选项启用）；
* **留空并说明** —— 填一条原因（输入框随选项启用）。

三条纪律：

1. **确认人必填** —— 没有责任人的「已确认」不是可追溯的事实，
   因此确认人输入框常驻在确认条上，不藏在设置里；
2. **失败字段不可确认** —— 取材失败的栏位没有可确认的取值，
   确认按钮在此情况下禁用并说明原因，不让编码员点一个必然失败的动作；
3. **提示用面板内提示条** —— 不用浏览器默认 ``alert``，
   错误给可读原因（缺确认人 / 缺留空原因 / 字段已确认），
   成功给一句「已确认：字段名 · 动作」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from ..confirm import CHOICE_LABELS, ConfirmationChoice, status_hint, status_label
from ..models import FieldCandidate, FieldStatus


@dataclass(frozen=True)
class ConfirmRequest:
    """一次确认请求（确认条 → 主窗口 → 确认闸门）。"""

    field_name: str
    choice: ConfirmationChoice
    value: str = ""
    reason: str = ""
    confirmed_by: str = ""


class ConfirmBar(QFrame):
    """字段确认条。"""

    submitted = Signal(object)

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConfirmBar")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # 第一行：确认什么 + 主动作。窄屏（1024）下也不挤。
        head = QHBoxLayout()
        head.setSpacing(12)

        caption = QLabel("确认")
        caption.setProperty("role", "section")
        head.addWidget(caption)

        self._target_label = QLabel("未选中字段")
        self._target_label.setProperty("role", "hint")
        head.addWidget(self._target_label)
        head.addStretch(1)

        self._confirm_button = QPushButton("确认本字段")
        self._confirm_button.setProperty("variant", "primary")
        self._confirm_button.setEnabled(False)
        self._confirm_button.setToolTip("先选中一条字段")
        head.addWidget(self._confirm_button)

        root.addLayout(head)

        # 第二行：三个动作 + 当前动作对应的输入框 + 确认人。
        # 改写值与留空原因**只显示当前动作需要的那一个**，
        # 三个框同时摆出来只会让人以为都要填。
        line = QHBoxLayout()
        line.setSpacing(12)

        self._choice_group = QButtonGroup(self)
        self._choice_group.setExclusive(True)

        self._adopt_button = QRadioButton(CHOICE_LABELS[ConfirmationChoice.ADOPT])
        self._rewrite_button = QRadioButton(CHOICE_LABELS[ConfirmationChoice.REWRITE])
        self._blank_button = QRadioButton(CHOICE_LABELS[ConfirmationChoice.BLANK_WITH_REASON])
        for index, button in enumerate(
            (self._adopt_button, self._rewrite_button, self._blank_button)
        ):
            self._choice_group.addButton(button, index)
            line.addWidget(button)

        self._value_edit = QLineEdit()
        self._value_edit.setPlaceholderText("改写后的取值")
        self._value_edit.setObjectName("RewriteValue")
        self._value_edit.setMinimumWidth(160)
        self._value_edit.setVisible(False)
        line.addWidget(self._value_edit)

        self._reason_edit = QLineEdit()
        self._reason_edit.setPlaceholderText("留空原因（如：本院不填该栏）")
        self._reason_edit.setObjectName("BlankReason")
        self._reason_edit.setMinimumWidth(180)
        self._reason_edit.setVisible(False)
        line.addWidget(self._reason_edit)

        line.addStretch(1)

        operator_caption = QLabel("确认人")
        operator_caption.setProperty("role", "hint")
        line.addWidget(operator_caption)

        self._operator_edit = QLineEdit()
        self._operator_edit.setPlaceholderText("姓名或工号")
        self._operator_edit.setObjectName("ConfirmedBy")
        self._operator_edit.setMinimumWidth(110)
        self._operator_edit.setMaximumWidth(160)
        line.addWidget(self._operator_edit)

        root.addLayout(line)

        self._message = QLabel("")
        self._message.setProperty("role", "hint")
        self._message.setWordWrap(True)
        self._message.setVisible(False)
        root.addWidget(self._message)

        self._target_field = ""
        self._candidate: Optional[FieldCandidate] = None

        self._choice_group.idClicked.connect(self._on_choice_changed)
        self._confirm_button.clicked.connect(self._on_submit)

    # -------------------------------------------------------------- 目标
    def set_target(self, field_name: str, candidate: Optional[FieldCandidate]) -> None:
        """设定当前待确认字段。

        取材失败的字段没有可确认的取值，确认按钮禁用并说明原因 ——
        让编码员点一个必然失败的动作，不如把原因说清楚。
        """
        self._target_field = field_name
        self._candidate = candidate
        self._message.setVisible(False)

        if not field_name:
            self._target_label.setText("未选中字段")
            self._confirm_button.setEnabled(False)
            self._confirm_button.setToolTip("先选中一条字段")
            self._value_edit.clear()
            self._reason_edit.clear()
            self._value_edit.setVisible(False)
            self._reason_edit.setVisible(False)
            return

        self._target_label.setText(field_name)
        status = candidate.status if candidate else None
        blocked = status is FieldStatus.FAILED
        self._confirm_button.setEnabled(not blocked)
        if blocked:
            # 失败的两类成因下一步动作不同（重试取材 vs 人工核对原文），
            # 提示必须按成因说，不能一律写「重试取材」。
            cause = candidate.failure_cause.value if candidate and candidate.failure_cause else ""
            self._confirm_button.setToolTip(status_hint(FieldStatus.FAILED, cause))
            self._show_message(
                f"「{field_name}」{status_label(FieldStatus.FAILED, cause)}："
                f"{status_hint(FieldStatus.FAILED, cause)}",
                role="danger",
            )
        else:
            self._confirm_button.setToolTip("把这一栏定下来：采纳、改写或留空并说明")

        self._value_edit.setText(candidate.value if candidate and candidate.value else "")
        self._reason_edit.clear()
        self._sync_editors()

    # -------------------------------------------------------------- 交互
    def _on_choice_changed(self, index: int) -> None:
        """选项切换：只显示当前动作需要的输入框，避免三个框同时可填。"""
        self._sync_editors()

    def _sync_editors(self) -> None:
        """按当前动作同步两个输入框的显隐。"""
        choice = self.current_choice()
        self._value_edit.setVisible(choice is ConfirmationChoice.REWRITE)
        self._reason_edit.setVisible(choice is ConfirmationChoice.BLANK_WITH_REASON)

    def current_choice(self) -> ConfirmationChoice:
        checked = self._choice_group.checkedId()
        if checked < 0:
            return ConfirmationChoice.ADOPT
        return list(ConfirmationChoice)[checked]

    def _on_submit(self) -> None:
        """发出确认请求；真正能不能确认由确认闸门判定。"""
        if not self._target_field:
            return
        choice = self.current_choice()
        request = ConfirmRequest(
            field_name=self._target_field,
            choice=choice,
            value=self._value_edit.text().strip(),
            reason=self._reason_edit.text().strip(),
            confirmed_by=self._operator_edit.text().strip(),
        )
        self.submitted.emit(request)

    # -------------------------------------------------------------- 反馈
    def show_success(self, message: str) -> None:
        self._show_message(message, role="success")

    def show_error(self, message: str) -> None:
        self._show_message(message, role="danger")

    def _show_message(self, message: str, *, role: str) -> None:
        self._message.setProperty("role", role)
        self._message.setText(message)
        self._message.setVisible(bool(message))
        style = self._message.style()
        style.unpolish(self._message)
        style.polish(self._message)

    # -------------------------------------------------------------- 读取
    @property
    def message_text(self) -> str:
        return self._message.text()

    @property
    def target_field(self) -> str:
        return self._target_field

    @property
    def operator_name(self) -> str:
        return self._operator_edit.text().strip()

    def set_operator(self, name: str) -> None:
        self._operator_edit.setText(name)


__all__ = ["ConfirmBar", "ConfirmRequest"]
