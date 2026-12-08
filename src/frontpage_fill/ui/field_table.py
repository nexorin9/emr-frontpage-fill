"""字段表格：``QTableView`` + ``QAbstractTableModel``。

任务 13 起本表承载**真实候选值**：值 / 取值状态 / 出处文书 / 置信 / 确认动作。
任务 44 起本表**超过 200 行分页**（uis/UI_BASELINE.md 的表格硬约束）。

一列一列地说清楚为什么这样切：

* **候选值** —— 工具取到的原文表述，不是加工后的结论；
* **取值状态** —— 字段三态（取到值 / 来源中确无 / 取材失败），
  失败与确无**必须是两句话**：前者要重试取材，后者可按「-」提交，
  合成一句话就等于把故障写成了「没有」；
* **出处文书** —— 候选值抄自哪份文书（详细定位在右侧出处面板）；
* **置信** —— 数值列，右对齐 + 等宽数字；
* **确认** —— 这一栏走到哪一步了：待确认 / 采纳 / 改写 / 留空并说明。

三条硬约束（uis/UI_BASELINE.md）：

* 表格用 ``QTableView`` + ``QAbstractTableModel``，不用 ``QTableWidget`` 逐格塞数据。
* 数值列右对齐 + 等宽字体（QSS 无 ``tabular-nums``，等宽字体是其等价实现）。
* 颜色、字号、间距一律走令牌，本文件不出现裸色值与裸字号。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableView

from ..confirm import (
    CHOICE_LABELS,
    ConfirmationChoice,
    status_hint,
    status_label,
)
from ..models import HIGH_RISK_FIELDS, RISK_LABEL, FieldCandidate, FieldStatus
from ..tristate import resolve_outcomes
from .pagination import PAGE_SIZE, PAGE_THRESHOLD
from .theming import numeric_font

#: 字段表格列序（与《住院病人调查表》首页字段对应）
COLUMN_LABELS = ["首页字段", "候选值", "取值状态", "出处文书", "置信", "确认"]

#: 数值列（置信度）：右对齐 + 等宽字体
NUMERIC_COLUMN = 4

#: 确认列（人工确认动作）
CONFIRM_COLUMN = 5

#: 未确认时该列的文案
PENDING_LABEL = "待确认"


@lru_cache(maxsize=1)
def _numeric_font() -> QFont:
    """数值列字体。令牌读一次即可，避免每格都去读文件。"""
    return numeric_font()


@dataclass
class FieldRow:
    """表格的一行：候选值 + 取值状态 + 出处 + 确认动作。"""

    field_name: str
    value: str = ""
    status: str = ""
    doc_type: str = ""
    confidence: float = 0.0
    confirmation: str = ""
    confirmed_by: str = ""
    confirmed_at: str = ""
    candidate: Optional[FieldCandidate] = None
    #: 高风险标记（非空即表示该栏被单列标记，见 ``models.HIGH_RISK_FIELDS``）。
    risk: str = ""
    #: 这一栏取到值，但另有来源取材失败（失败留痕，不改判本栏终态）。
    degraded_sources: tuple[str, ...] = ()
    #: 失败支的成因（``extraction`` 取材失败 / ``provenance`` 出处失效）。
    #: 空串表示不是失败态 —— 表格据此把两种失败说成两句话。
    failure_cause: str = ""

    def to_cells(self) -> list[str]:
        return [
            f"{self.field_name}（{self.risk}）" if self.risk else self.field_name,
            self.value,
            status_label(self.status, self.failure_cause) if self.status else "",
            self.doc_type,
            f"{self.confidence:.2f}" if self.confidence else "",
            self.confirmation or PENDING_LABEL,
        ]


class FieldTableModel(QAbstractTableModel):
    """字段候选表模型。

    三层行集合，别混：

    * ``_source_rows`` —— 装进来的全部行（未筛选）；
    * ``_all_rows`` —— 筛选后的行（「只看未确认字段」作用在这一层）；
    * ``_rows`` —— **当前页**的行，视图真正看到的就是这一层。

    分层的原因是两个真实需求：筛选要能来回开关（只看未确认 → 全部），
    行数超过门槛时要分页；两层行就够不清了。
    """

    def __init__(self, rows: Optional[Sequence[Sequence[str]]] = None, parent: Any = None) -> None:
        super().__init__(parent)
        self._source_rows: list[FieldRow] = []
        self._all_rows: list[FieldRow] = []
        self._rows: list[FieldRow] = []
        self._pending_only = False
        self._page_index = 0
        self._page_size = PAGE_SIZE
        if rows:
            self.set_rows(rows)

    # -------------------------------------------------------------- Qt 接口
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(COLUMN_LABELS)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        column = index.column()

        if role == Qt.DisplayRole:
            cells = row.to_cells()
            return cells[column] if column < len(cells) else ""

        if role == Qt.ToolTipRole:
            if column == 2 and row.status:
                # 取值状态列的提示必须区分「来源中确无」「取材失败」「出处失效」
                # 三种说法 —— 失败的两类下一步动作不同，不能合成一句。
                tip = f"{status_label(row.status, row.failure_cause)}：{status_hint(row.status, row.failure_cause)}"
                if row.degraded_sources:
                    # 这一栏取到值，但另有来源没读动 —— 留痕，不改判本栏终态。
                    tip += f"\n另有来源取材失败（不影响本栏取值）：{'、'.join(row.degraded_sources)}"
                return tip
            if column == CONFIRM_COLUMN:
                if row.confirmation:
                    return f"{row.confirmation}（{row.confirmed_by} {row.confirmed_at}）"
                return PENDING_LABEL
            cells = row.to_cells()
            return cells[column] if column < len(cells) else ""

        if role == Qt.TextAlignmentRole:
            if column == NUMERIC_COLUMN:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)

        if role == Qt.FontRole and column == NUMERIC_COLUMN:
            return _numeric_font()

        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole) -> Any:
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal and 0 <= section < len(COLUMN_LABELS):
            return COLUMN_LABELS[section]
        return None

    # -------------------------------------------------------------- 数据装载
    def set_rows(self, rows: Sequence[Sequence[str]]) -> None:
        """整表替换（骨架与截图用：按列位置塞字符串）。"""
        parsed: list[FieldRow] = []
        for raw in rows:
            cells = list(raw)
            parsed.append(
                FieldRow(
                    field_name=cells[0] if len(cells) > 0 else "",
                    value=cells[1] if len(cells) > 1 else "",
                    status=cells[2] if len(cells) > 2 else "",
                    doc_type=cells[3] if len(cells) > 3 else "",
                    confidence=_parse_confidence(cells[4]) if len(cells) > 4 else 0.0,
                    confirmation=cells[5] if len(cells) > 5 else "",
                )
            )
        self.beginResetModel()
        self._source_rows = parsed
        self._page_index = 0
        self._apply_filter()
        self.endResetModel()

    def set_candidates(
        self,
        candidates: Sequence[FieldCandidate],
        confirmations: Optional[dict[str, Any]] = None,
        document_ids: Optional[set[str]] = None,
    ) -> None:
        """按真实候选装载表格。

        同一字段可能有多条候选（文书抽取 + 结构化来源），这里取一条主候选。
        主候选的取法与确认闸门、编排层**共用同一套口径**
        （``tristate.resolve_outcomes``）：表格显示的那条、确认时采用的那条、
        审计行里记的那条、提交体里送出的那条必须是同一条，否则人看到的和
        确认的不是一回事。

        行的「取值状态」列显示的是**终态**（每栏一种），不是某一条候选的原始
        状态；取值状态取自终态，与 ``degraded_sources`` 里留痕的来源失败分开。
        """
        outcomes = resolve_outcomes(candidates, document_ids=document_ids)

        rows: list[FieldRow] = []
        for field_name, outcome in outcomes.items():
            candidate = outcome.candidate
            evidence = outcome.evidence
            confirmation = (confirmations or {}).get(field_name)
            rows.append(
                FieldRow(
                    field_name=field_name,
                    value=outcome.value or "",
                    status=outcome.status.value,
                    doc_type=evidence.doc_type if evidence else "",
                    confidence=outcome.confidence,
                    confirmation=(
                        CHOICE_LABELS[confirmation.choice] if confirmation is not None else ""
                    ),
                    confirmed_by=confirmation.confirmed_by if confirmation is not None else "",
                    confirmed_at=confirmation.confirmed_at if confirmation is not None else "",
                    candidate=candidate,
                    risk=RISK_LABEL if field_name in HIGH_RISK_FIELDS else "",
                    degraded_sources=outcome.degraded_sources,
                    failure_cause=(
                        outcome.failure_cause.value if outcome.failure_cause else ""
                    ),
                )
            )
        # 高风险栏位置顶（稳定排序：其余行的相对次序不变）。
        # 置顶只是让人先看到它 —— 确认动作仍要编码员自己点，不自动确认。
        rows.sort(key=lambda row: 0 if row.risk else 1)
        self.beginResetModel()
        self._source_rows = rows
        self._page_index = 0
        self._apply_filter()
        self.endResetModel()

    def update_confirmation(self, field_name: str, label: str, confirmed_by: str, confirmed_at: str) -> None:
        """就地更新某一行的确认列（不整表重置，避免滚动位置与选中态丢失）。

        行可能在别的页上（分页时）：此时只更新数据，不发 ``dataChanged``
        —— 视图上看不见的行本来就没有可刷新的单元格。
        """
        for row in self._source_rows:
            if row.field_name != field_name:
                continue
            row.confirmation = label
            row.confirmed_by = confirmed_by
            row.confirmed_at = confirmed_at
            break
        for index, row in enumerate(self._rows):
            if row.field_name != field_name:
                continue
            model_index = self.index(index, CONFIRM_COLUMN)
            self.dataChanged.emit(model_index, model_index)
            return

    # -------------------------------------------------------------- 筛选与读取
    def set_pending_only(self, pending_only: bool) -> None:
        """只看未确认字段（可来回开关）。"""
        if self._pending_only == pending_only:
            return
        self._pending_only = pending_only
        self.beginResetModel()
        self._page_index = 0
        self._apply_filter()
        self.endResetModel()

    def _apply_filter(self) -> None:
        """按筛选条件裁剪行，再切到当前页（在 reset 事务内调用）。"""
        if self._pending_only:
            self._all_rows = [row for row in self._source_rows if not row.confirmation]
        else:
            self._all_rows = list(self._source_rows)
        self._refresh_page()

    def _refresh_page(self) -> None:
        """按当前页号与每页行数切出视图要显示的行。"""
        start = self._page_index * self._page_size
        self._rows = self._all_rows[start : start + self._page_size]
        if self._page_index >= self.page_count():
            self._page_index = max(0, self.page_count() - 1)
            start = self._page_index * self._page_size
            self._rows = self._all_rows[start : start + self._page_size]

    # -------------------------------------------------------------- 分页
    def page_count(self) -> int:
        """总页数（至少一页）。"""
        if not self._all_rows:
            return 1
        return (len(self._all_rows) + self._page_size - 1) // self._page_size

    def page_index(self) -> int:
        """当前页号（从 0 起）。"""
        return self._page_index

    def total_rows(self) -> int:
        """筛选后的总行数（跨页）。"""
        return len(self._all_rows)

    def source_rows(self) -> list[FieldRow]:
        """筛选前的全部行。"""
        return list(self._source_rows)

    def set_page(self, page_index: int) -> int:
        """切页；返回实际落到的页号（越界时夹到边界）。"""
        target = max(0, min(page_index, self.page_count() - 1))
        if target == self._page_index:
            return target
        self.beginResetModel()
        self._page_index = target
        self._refresh_page()
        self.endResetModel()
        return target

    def set_page_size(self, page_size: int) -> None:
        """改每页行数（回到第一页）。"""
        if page_size <= 0 or page_size == self._page_size:
            return
        self.beginResetModel()
        self._page_size = page_size
        self._page_index = 0
        self._refresh_page()
        self.endResetModel()

    def field_rows(self) -> list[FieldRow]:
        """当前页的行（视图看到的那些）。"""
        return list(self._rows)

    def row_at(self, row_index: int) -> Optional[FieldRow]:
        if 0 <= row_index < len(self._rows):
            return self._rows[row_index]
        return None

    def field_name_at(self, row_index: int) -> str:
        row = self.row_at(row_index)
        return row.field_name if row else ""

    def rows(self) -> list[list[str]]:
        """表格内容（按列顺序的字符串矩阵）。"""
        return [row.to_cells() for row in self._rows]


def _parse_confidence(raw: Any) -> float:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return 0.0


class FieldTable(QTableView):
    """字段表格视图。

    * 粘性表头：表头固定在表格顶部，滚动正文时保持在视野内（垂直滚动条在视图内部）。
    * 行悬停：样式表 ``QTableView::item:hover`` 给出高亮，交错底色由 ``setAlternatingRowColors`` 提供。
    * 数值列：右对齐 + 等宽字体。
    * 超长表格分页：行数超过 ``PAGE_THRESHOLD`` 时由分页条翻页（见 ``ui/pagination.py``）。
    * 选中一行即发出 ``field_selected``，主窗口据此把出处送到右侧面板。
    """

    field_selected = Signal(str)
    page_changed = Signal(int)
    rows_changed = Signal()

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("FieldTable")
        self._model = FieldTableModel(parent=self)
        self.setModel(self._model)

        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.ElideRight)
        self.setShowGrid(True)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)

        # 行高固定，数字列换行时整表不跳
        vertical = self.verticalHeader()
        vertical.setVisible(False)
        vertical.setSectionResizeMode(QHeaderView.Fixed)
        vertical.setDefaultSectionSize(36)

        # 水平表头：表头文字不随选中变色，固定高度保证粘性
        horizontal = self.horizontalHeader()
        horizontal.setHighlightSections(False)
        horizontal.setStretchLastSection(False)
        horizontal.setFixedHeight(40)

        # 列宽策略：候选值列吃掉剩余宽度，其余列给固定宽度。
        # 这样窄屏（1024 宽）下置信列仍在可视区内，不必靠横向滚动条找数据。
        horizontal.setSectionResizeMode(0, QHeaderView.Interactive)
        horizontal.setSectionResizeMode(1, QHeaderView.Stretch)
        horizontal.setSectionResizeMode(2, QHeaderView.Interactive)
        horizontal.setSectionResizeMode(3, QHeaderView.Interactive)
        horizontal.setSectionResizeMode(4, QHeaderView.Interactive)
        horizontal.setSectionResizeMode(5, QHeaderView.Interactive)

        self.setColumnWidth(0, 110)   # 首页字段
        self.setColumnWidth(2, 96)    # 取值状态
        self.setColumnWidth(3, 110)   # 出处文书
        self.setColumnWidth(4, 64)    # 置信
        self.setColumnWidth(5, 96)    # 确认

        self.selectionModel().currentChanged.connect(self._on_current_changed)

    # -------------------------------------------------------------- 接口
    @property
    def field_model(self) -> FieldTableModel:
        return self._model

    def set_rows(self, rows: Sequence[Sequence[str]]) -> None:
        self._model.set_rows(rows)
        self.rows_changed.emit()

    def set_candidates(
        self,
        candidates: Sequence[FieldCandidate],
        confirmations: Optional[dict[str, Any]] = None,
        document_ids: Optional[set[str]] = None,
    ) -> None:
        self._model.set_candidates(candidates, confirmations, document_ids)
        self.rows_changed.emit()

    def update_confirmation(self, field_name: str, label: str, confirmed_by: str, confirmed_at: str) -> None:
        self._model.update_confirmation(field_name, label, confirmed_by, confirmed_at)

    def set_pending_only(self, pending_only: bool) -> None:
        self._model.set_pending_only(pending_only)
        self.rows_changed.emit()

    def field_name_at(self, row_index: int) -> str:
        return self._model.field_name_at(row_index)

    def select_field(self, field_name: str) -> bool:
        """按字段名选中行（供「下一条未确认」之类的跳转使用）。"""
        for index, row in enumerate(self._model.field_rows()):
            if row.field_name == field_name:
                self.selectRow(index)
                return True
        return False

    # -------------------------------------------------------------- 分页
    def set_page(self, page_index: int) -> int:
        """切页；切页后清掉选中态（选中的是旧页的行号，留着会指错行）。"""
        landed = self._model.set_page(page_index)
        self.clearSelection()
        self.setCurrentIndex(QModelIndex())
        self.page_changed.emit(landed)
        return landed

    def page_index(self) -> int:
        return self._model.page_index()

    def page_count(self) -> int:
        return self._model.page_count()

    def total_rows(self) -> int:
        """筛选后的总行数（跨页）。"""
        return self._model.total_rows()

    def needs_pager(self) -> bool:
        """行数是否超过分页门槛。"""
        return self._model.total_rows() > PAGE_THRESHOLD

    # -------------------------------------------------------------- 内部
    def _on_current_changed(self, current: QModelIndex, previous: QModelIndex) -> None:
        name = self._model.field_name_at(current.row()) if current.isValid() else ""
        self.field_selected.emit(name)


__all__ = [
    "COLUMN_LABELS",
    "CONFIRM_COLUMN",
    "FieldRow",
    "FieldTable",
    "FieldTableModel",
    "NUMERIC_COLUMN",
    "PENDING_LABEL",
]
