"""出处面板：出处文书 / 原文句 / 行号 / 字符区间 / 取值状态。

面板要回答的问题是编码员最关心的一句：「这一栏你是从哪句原文抄的」。
所以位置一律给到「文书 + 行号 + 字符区间」，而不是只给文书名。

三处接线的分量：

* **取值状态** —— 「来源中确无」与「取材失败」在面板里也必须是两句话，
  并各自给下一步动作（前者可按「-」提交，后者要重试取材）；
* **回跳原文** —— 点开即看文书全文并高亮锚定句，2 步内从字段走到原句；
* **依据** —— 该候选值依据哪条规范（无明文条文的标「经验推断」）。
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..confirm import status_hint, status_label
from ..models import Document, Evidence
from .source_viewer import SourceViewerDialog


class EvidencePanel(QFrame):
    """右侧出处面板。"""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("EvidencePanel")
        self.setProperty("state", "empty")

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(12)

        title = QLabel("出处")
        title.setProperty("role", "section")
        root.addWidget(title)

        # 空态：给出下一步动作，不留一张空白页
        self._empty_frame = QFrame()
        self._empty_frame.setProperty("state", "empty")
        empty_layout = QVBoxLayout(self._empty_frame)
        empty_layout.setContentsMargins(16, 16, 16, 16)
        empty_layout.setSpacing(8)
        empty_title = QLabel("尚未选中字段")
        empty_title.setProperty("role", "section")
        empty_hint = QLabel("在中间的字段表格里点一行，这里显示它出自哪份文书、哪一句。")
        empty_hint.setProperty("role", "hint")
        empty_hint.setWordWrap(True)
        empty_layout.addWidget(empty_title)
        empty_layout.addWidget(empty_hint)
        root.addWidget(self._empty_frame)

        # 有值态
        self._detail = QWidget()
        detail_layout = QVBoxLayout(self._detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(12)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)

        doc_caption = QLabel("出处文书")
        doc_caption.setProperty("role", "hint")
        self._doc_value = QLabel("-")
        self._doc_value.setWordWrap(True)
        grid.addWidget(doc_caption, 0, 0)
        grid.addWidget(self._doc_value, 0, 1)

        loc_caption = QLabel("位置")
        loc_caption.setProperty("role", "hint")
        self._location_value = QLabel("-")
        self._location_value.setWordWrap(True)
        grid.addWidget(loc_caption, 1, 0)
        grid.addWidget(self._location_value, 1, 1)

        status_caption = QLabel("取值状态")
        status_caption.setProperty("role", "hint")
        self._status_value = QLabel("-")
        self._status_value.setWordWrap(True)
        grid.addWidget(status_caption, 2, 0)
        grid.addWidget(self._status_value, 2, 1)

        quote_caption = QLabel("原文句")
        quote_caption.setProperty("role", "hint")
        grid.addWidget(quote_caption, 3, 0)

        self._quote_value = QLabel("-")
        self._quote_value.setProperty("role", "quote")
        self._quote_value.setWordWrap(True)
        self._quote_value.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self._quote_value.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        grid.addWidget(self._quote_value, 3, 1)

        basis_caption = QLabel("依据")
        basis_caption.setProperty("role", "hint")
        self._basis_value = QLabel("-")
        self._basis_value.setWordWrap(True)
        grid.addWidget(basis_caption, 4, 0)
        grid.addWidget(self._basis_value, 4, 1)

        # 回放路径：把「字段 → 出处 → 原文句」这两步显式摆出来，
        # 编码员一眼看见自己点了几下能到原句，而不是只在脑子里数步骤。
        path_caption = QLabel("回放路径")
        path_caption.setProperty("role", "hint")
        self._path_value = QLabel("-")
        self._path_value.setProperty("role", "quote")
        self._path_value.setWordWrap(True)
        grid.addWidget(path_caption, 5, 0)
        grid.addWidget(self._path_value, 5, 1)

        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        detail_layout.addLayout(grid)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.setContentsMargins(0, 0, 0, 0)
        self._jump_button = QPushButton("回跳原文")
        self._jump_button.setProperty("variant", "ghost")
        self._jump_button.setEnabled(False)
        self._basis_button = QPushButton("查看依据")
        self._basis_button.setProperty("variant", "ghost")
        self._basis_button.setEnabled(False)
        buttons.addWidget(self._jump_button)
        buttons.addWidget(self._basis_button)
        buttons.addStretch(1)
        detail_layout.addLayout(buttons)

        root.addWidget(self._detail)
        root.addStretch(1)

        self._detail.setVisible(False)
        self._jump_button.clicked.connect(self._on_jump)
        self._basis_button.clicked.connect(self._on_basis)

        self._document: Optional[Document] = None
        self._evidence: Optional[Evidence] = None
        self._basis_text = ""
        self._basis_kind = "明文"
        self._field_name = ""
        self._failure_cause = ""
        self._viewer: Optional[SourceViewerDialog] = None

    # -------------------------------------------------------------- 渲染
    def set_evidence(
        self,
        evidence: Optional[Evidence],
        document: Optional[Document] = None,
        *,
        status: str = "",
        failure_cause: str = "",
        basis: str = "",
        basis_kind: str = "明文",
        field_name: str = "",
    ) -> None:
        """按出处渲染面板；传 ``None`` 回到空态。

        ``document`` 给到才能「回跳原文」；结构化来源的候选没有文书正文，
        此时跳转按钮置灰并在提示里说明去哪儿看。

        ``failure_cause`` 在失败态下区分「取材失败」与「出处失效」——
        两者的下一步动作不同（重试取材 vs 人工核对原文），提示不能合成一句。

        ``field_name`` 给了就把「回放路径」摆成
        「字段 X → 出处 Y → 原文句」两步，与 ``tools/evidence_anchor`` 的
        2 步回放口径一致。
        """
        self._evidence = evidence
        self._document = document
        self._basis_text = basis
        self._basis_kind = basis_kind
        self._field_name = field_name
        self._failure_cause = failure_cause

        if evidence is None:
            if status:
                # 没有出处但**有取值状态**（来源中确无 / 取材失败）：
                # 面板仍要把状态与下一步动作摆出来 —— 失败与确无不是一句提示，
                # 前者要重试取材，后者可按「-」提交，两句话不能合成一句。
                self.setProperty("state", "ready")
                self._empty_frame.setVisible(False)
                self._detail.setVisible(True)
                self._doc_value.setText("（该栏无出处）")
                self._location_value.setText("-")
                self._status_value.setText(self._status_text(status))
                self._quote_value.setText("-")
                self._basis_value.setText("-")
                self._path_value.setText("-")
                self._jump_button.setEnabled(False)
                self._basis_button.setEnabled(False)
                self._jump_button.setToolTip("该栏没有出处可回跳")
                self._restyle()
                return
            self.setProperty("state", "empty")
            self._empty_frame.setVisible(True)
            self._detail.setVisible(False)
            self._doc_value.setText("-")
            self._location_value.setText("-")
            self._status_value.setText("-")
            self._quote_value.setText("-")
            self._basis_value.setText("-")
            self._path_value.setText("-")
            self._jump_button.setEnabled(False)
            self._basis_button.setEnabled(False)
            self._jump_button.setToolTip("选中带出处的字段后可回跳原文")
            self._restyle()
            return

        self.setProperty("state", "ready")
        self._empty_frame.setVisible(False)
        self._detail.setVisible(True)
        self._doc_value.setText(f"{evidence.doc_type}（{evidence.doc_id}）")
        self._location_value.setText(
            f"第 {evidence.line_no} 行 · 字符 {evidence.char_start}-{evidence.char_end}"
        )
        self._status_value.setText(self._status_text(status))
        self._quote_value.setText(evidence.quote)
        self._basis_value.setText(self._basis_text_line(basis, basis_kind))
        self._path_value.setText(self._replay_path(evidence))

        self._basis_button.setEnabled(bool(basis))
        if document is not None:
            self._jump_button.setEnabled(True)
            self._jump_button.setToolTip("打开原文并高亮该句")
        else:
            self._jump_button.setEnabled(False)
            self._jump_button.setToolTip("该字段取自结构化来源，无文书正文；请按上方定位到来源表核对")
        self._restyle()

    def _status_text(self, status: str) -> str:
        """取值状态文案：状态与下一步动作一句话说清，两种状态不共用一条提示。"""
        if not status:
            return "-"
        label = status_label(status, self._failure_cause)
        hint = status_hint(status, self._failure_cause)
        return f"{label} · {hint}" if hint else label

    def _basis_text_line(self, basis: str, basis_kind: str) -> str:
        if not basis:
            return "-"
        if basis_kind and basis_kind != "明文":
            return f"{basis}（{basis_kind}）"
        return basis

    def _replay_path(self, evidence: Evidence) -> str:
        """回放路径：字段 → 出处 → 原文句（两步）。"""
        source = f"第 {evidence.line_no} 行 字符 {evidence.char_start}-{evidence.char_end}"
        first = f"字段 {self._field_name}" if self._field_name else "字段"
        return f"第 1 步 {first} → 出处　第 2 步 出处 → 原文句（{source}）"

    def _restyle(self) -> None:
        """动态属性改动后让样式重新生效（``state`` 切换靠这个）。"""
        style = self.style()
        style.unpolish(self)
        style.polish(self)

    # -------------------------------------------------------------- 动作
    def _on_jump(self) -> None:
        """回跳原文：打开文书全文并高亮锚定句。"""
        if self._evidence is None or self._document is None:
            return
        self._viewer = SourceViewerDialog(self._document, self._evidence, self)
        self._viewer.show()

    def _on_basis(self) -> None:
        """查看依据：依据行已经在面板里直接显示，此处只做一次聚焦提示。"""
        self._basis_value.setText(self._basis_text_line(self._basis_text, self._basis_kind))

    # -------------------------------------------------------------- 读取
    @property
    def status_text(self) -> str:
        """取值状态文案（供测试断言两种状态文案不同）。"""
        return self._status_value.text()

    @property
    def quote_text(self) -> str:
        return self._quote_value.text()

    @property
    def replay_path_text(self) -> str:
        """回放路径文案（供测试断言「2 步可达」）。"""
        return self._path_value.text()

    @property
    def basis_text(self) -> str:
        return self._basis_value.text()

    @property
    def jump_enabled(self) -> bool:
        return self._jump_button.isEnabled()

    @property
    def viewer(self) -> Optional[SourceViewerDialog]:
        """最近一次打开的原文回看窗口（测试用）。"""
        return self._viewer


__all__ = ["EvidencePanel"]
