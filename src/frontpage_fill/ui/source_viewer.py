"""原文回看：把锚定的那一句放回文书原文里看。

病案首页没有像素坐标系，锚点空间是「文书 + 行号 + 字符区间」。
因此「回跳原文」不是滚动到某个页码，而是：

1. 打开该份文书的全文；
2. 高亮锚定区间（``char_start``–``char_end``）；
3. 标出该句所在的行。

三条纪律：

* **高亮用调色板角色，不用裸色值** —— 颜色一律走令牌 / 系统色板，
  界面层不出现硬编码色值（uis/UI_BASELINE.md）。
* **锚点漂移要显式失败** —— 原文被改写、区间越界时不静默改区间，
  而是在窗口顶部给出「锚点校验失败」并把原文句一并显示，供人工核对。
* **不替人改原文** —— 本窗口只读。
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette, QTextCursor
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QTextEdit,
    QVBoxLayout,
)

from ..models import Document, Evidence
from ..tools.evidence_anchor import AnchorStatus, verify_anchor_in_document


def line_span(text: str, line_no: int) -> tuple[int, int]:
    """取第 ``line_no`` 行（1 起）的字符区间 ``[start, end)``。

    越界行号返回 ``(0, 0)``，由调用方决定怎么提示，不静默改写。
    """
    if line_no < 1:
        return (0, 0)
    start = 0
    for index, line in enumerate(text.split("\n"), start=1):
        end = start + len(line)
        if index == line_no:
            return (start, end)
        start = end + 1  # 换行符占一位
    return (0, 0)


class SourceViewerDialog(QDialog):
    """原文回看窗口。"""

    def __init__(
        self,
        document: Document,
        evidence: Evidence,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SourceViewer")
        self.setWindowTitle(f"原文回看 · {evidence.doc_type}")
        self.resize(860, 620)

        self._document = document
        self._evidence = evidence

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(16)
        title = QLabel(f"{evidence.doc_type}（{evidence.doc_id}）")
        title.setProperty("role", "section")
        header.addWidget(title)
        location = QLabel(
            f"第 {evidence.line_no} 行 · 字符 {evidence.char_start}-{evidence.char_end}"
        )
        location.setProperty("role", "hint")
        header.addWidget(location)
        header.addStretch(1)
        root.addLayout(header)

        # 锚点校验结果：不一致时明说，不静默改区间
        self._notice = QLabel("")
        self._notice.setProperty("role", "warning")
        self._notice.setWordWrap(True)
        self._notice.setVisible(False)
        root.addWidget(self._notice)

        self._text = QTextEdit()
        self._text.setObjectName("SourceText")
        self._text.setReadOnly(True)
        self._text.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self._text.setPlainText(document.text)
        root.addWidget(self._text, 1)

        self._quote = QLabel(f"锚定原文句：{evidence.quote}")
        self._quote.setProperty("role", "quote")
        self._quote.setWordWrap(True)
        root.addWidget(self._quote)

        self._highlight(evidence)

    # —— 高亮 ——

    def _highlight(self, evidence: Evidence) -> None:
        """高亮锚定区间与其所在行；区间越界或原文对不上时显式提示。

        锚点校验走 ``tools/evidence_anchor.verify_anchor_in_document`` ——
        与取材工具、CLI 回放共用**同一处**判定，界面不另写一套。
        """
        text = self._document.text
        start = evidence.char_start
        end = evidence.char_end

        check = verify_anchor_in_document(evidence, self._document)
        if check.status is AnchorStatus.OUT_OF_RANGE:
            self._notice.setText(
                f"锚点校验失败：字符区间 {start}-{end} 超出原文长度 {len(text)}，"
                "原文可能被改写。请人工核对该句。"
            )
            self._notice.setVisible(True)
            return

        if check.status is AnchorStatus.DRIFTED:
            self._notice.setText(
                "锚点校验失败：当前原文在该区间的内容与锚定原文句不一致，"
                "原文可能被改写。请人工核对该句。"
            )
            self._notice.setVisible(True)

        if start < 0 or end > len(text) or start >= end:
            return

        selection = QTextEdit.ExtraSelection()
        cursor = self._text.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        selection.cursor = cursor
        palette = self._text.palette()
        selection.format.setBackground(palette.brush(QPalette.ColorRole.Highlight))
        selection.format.setForeground(palette.brush(QPalette.ColorRole.HighlightedText))
        self._text.setExtraSelections([selection])

        # 光标本身也落在锚定区间上：既让区间处于选中态，又把视口带到该句
        self._text.setTextCursor(cursor)
        self._text.ensureCursorVisible()

    # —— 供测试与外部读取 ——

    @property
    def selected_text(self) -> str:
        """当前高亮选中的原文（应当等于锚定原文句）。"""
        return self._text.textCursor().selectedText().replace(" ", "\n")

    @property
    def notice_text(self) -> str:
        return self._notice.text()


__all__ = ["SourceViewerDialog", "line_span"]
