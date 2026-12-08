"""分页条：字段候选表超过 200 行时分页显示。

uis/UI_BASELINE.md 对表格的要求：粘性表头、行悬停、数值右对齐，
**超过 200 行分页或虚拟滚动**。本项目选分页，理由是候选字段是
「一页一屏、逐条确认」的工作面 —— 虚拟滚动会让「我确认到第几条了」
变得需要数滚动条，分页则直接写着「第 2 / 3 页 · 共 512 条」。

分页条本身也守三条：

* 翻页按钮用图标库里的 chevron 图标，**不用箭头字符、更不用 emoji**；
* 页码文案写清「第几页 / 共几页 / 共几条」，不让人猜；
* 按钮禁用态有明确外观（首页 / 末页各自禁用），不点不响应。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from .icons import icon

#: 超过这个行数就分页（uis/UI_BASELINE.md 的门槛）。
PAGE_THRESHOLD = 200

#: 每页行数。200 是门槛值，也正好是一屏能看完的行数上限。
PAGE_SIZE = 200


class Pager(QWidget):
    """分页条：上一页 / 页码 / 下一页。"""

    page_changed = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("Pager")
        self._page_index = 0
        self._page_count = 1
        self._total = 0

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._prev_button = QPushButton()
        self._prev_button.setObjectName("PagerPrev")
        self._prev_button.setProperty("variant", "ghost")
        self._prev_button.setIcon(icon("chevron-left"))
        self._prev_button.setToolTip("上一页")
        self._prev_button.setCursor(Qt.PointingHandCursor)
        self._prev_button.clicked.connect(self._go_prev)

        self._label = QLabel("第 1 / 1 页 · 共 0 条")
        self._label.setProperty("role", "hint")
        self._label.setAlignment(Qt.AlignCenter)

        self._next_button = QPushButton()
        self._next_button.setObjectName("PagerNext")
        self._next_button.setProperty("variant", "ghost")
        self._next_button.setIcon(icon("chevron-right"))
        self._next_button.setToolTip("下一页")
        self._next_button.setCursor(Qt.PointingHandCursor)
        self._next_button.clicked.connect(self._go_next)

        layout.addWidget(self._prev_button)
        layout.addWidget(self._label, 1)
        layout.addWidget(self._next_button)

        self._refresh()

    # -------------------------------------------------------------- 对外接口
    def set_state(self, page_index: int, page_count: int, total: int) -> None:
        """设置当前页与总行数（页数由调用方算好，这里只负责显示与禁用）。"""
        self._page_index = max(0, min(page_index, max(page_count - 1, 0)))
        self._page_count = max(1, page_count)
        self._total = max(0, total)
        self._refresh()

    def set_visible_pages(self, visible: bool) -> None:
        """分页条是否露出（行数不足一页时藏起来，别占一行没用的东西）。"""
        self.setVisible(visible)

    @property
    def page_index(self) -> int:
        """当前页号（从 0 起）。"""
        return self._page_index

    @property
    def page_count(self) -> int:
        return self._page_count

    @property
    def total(self) -> int:
        return self._total

    def label_text(self) -> str:
        """页码文案。"""
        return self._label.text()

    def prev_button(self) -> QPushButton:
        return self._prev_button

    def next_button(self) -> QPushButton:
        return self._next_button

    # -------------------------------------------------------------- 内部
    def _go_prev(self) -> None:
        if self._page_index <= 0:
            return
        self._page_index -= 1
        self._refresh()
        self.page_changed.emit(self._page_index)

    def _go_next(self) -> None:
        if self._page_index >= self._page_count - 1:
            return
        self._page_index += 1
        self._refresh()
        self.page_changed.emit(self._page_index)

    def _refresh(self) -> None:
        self._label.setText(
            f"第 {self._page_index + 1} / {self._page_count} 页 · 共 {self._total} 条"
        )
        self._prev_button.setEnabled(self._page_index > 0)
        self._next_button.setEnabled(self._page_index < self._page_count - 1)


__all__ = ["PAGE_SIZE", "PAGE_THRESHOLD", "Pager"]
