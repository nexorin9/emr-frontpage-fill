"""主屏三态组件：空态 / 加载态 / 错态。

任务 43 把三态的**文案**接线上了，任务 44 把它升级成**看得懂、能动手**的
组件。三态各有硬性要求（uis/UI_BASELINE.md）：

============  =====================================================
状态          必须给什么
============  =====================================================
空态          图标 + 一句说明 + **下一步动作按钮**（不能只留一张空白表）
加载态        **阶段进度**（不是「加载中…」三个字），且与托盘同源
错态          **错误码 + 原因 + 可点的恢复路径**（重试 / 切确定性方案 / 人工处理）
============  =====================================================

三条纪律：

1. **一屏一个主角** —— 状态条里的动作按钮一律是 ghost 变体，
   唯一的主按钮仍是头部那个「导入病历包」；
2. **图标走图标库** —— 不用 emoji（``ui/icons.py``），缺图标当场报错；
3. **样式全走令牌** —— 本文件不出现裸色值与裸字号。
"""

from __future__ import annotations

from typing import Callable, Optional, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .icons import icon

#: 状态图标边长（像素）。图标本身是 24×24 的 SVG，按需缩放。
ICON_SIZE = 20

#: 错态的三条恢复路径：动作号 → 按钮文案。
#: 动作号是给主窗口用的稳定标识（``recovery_requested`` 的载荷），文案给人看。
RECOVERY_ACTIONS: tuple[tuple[str, str], ...] = (
    ("retry", "重试取材"),
    ("deterministic", "切确定性方案"),
    ("manual", "人工处理"),
)


class StateBanner(QFrame):
    """状态条基类：图标 + 标题 + 说明 + 动作区。"""

    def __init__(
        self,
        state: str,
        icon_name: str,
        title: str,
        detail: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("StateBanner")
        self.setProperty("state", state)
        self._state = state
        self._icon_name = icon_name

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(12)

        self._icon_label = QLabel()
        self._icon_label.setObjectName("StateBannerIcon")
        self._icon_label.setFixedSize(ICON_SIZE, ICON_SIZE)
        self._icon_label.setAlignment(Qt.AlignCenter)
        self._icon_label.setPixmap(icon(icon_name).pixmap(ICON_SIZE, ICON_SIZE))
        layout.addWidget(self._icon_label, 0, Qt.AlignTop)

        text_box = QVBoxLayout()
        text_box.setSpacing(4)
        self._title_label = QLabel(title)
        self._title_label.setProperty("role", "section")
        self._title_label.setWordWrap(True)
        self._detail_label = QLabel(detail)
        self._detail_label.setProperty("role", "hint")
        self._detail_label.setWordWrap(True)
        text_box.addWidget(self._title_label)
        text_box.addWidget(self._detail_label)
        layout.addLayout(text_box, 1)

        self._action_box = QHBoxLayout()
        self._action_box.setSpacing(8)
        layout.addLayout(self._action_box)
        self._actions: list[QPushButton] = []

    # -------------------------------------------------------------- 对外接口
    @property
    def state(self) -> str:
        """状态名（``empty`` / ``loading`` / ``error``）。"""
        return self._state

    @property
    def icon_name(self) -> str:
        return self._icon_name

    @property
    def icon_label(self) -> QLabel:
        """状态图标标签（测试与截图核验用）。"""
        return self._icon_label

    @property
    def title_label(self) -> QLabel:
        """标题标签。"""
        return self._title_label

    @property
    def detail_label(self) -> QLabel:
        """说明标签。"""
        return self._detail_label

    def set_title(self, text: str) -> None:
        self._title_label.setText(text)

    def set_detail(self, text: str) -> None:
        self._detail_label.setText(text)

    def title(self) -> str:
        return self._title_label.text()

    def detail(self) -> str:
        return self._detail_label.text()

    def _add_action(self, text: str, callback: Callable[[], None]) -> QPushButton:
        """加一个动作按钮（ghost 变体 —— 主按钮留给头部）。

        ``clicked`` 会带一个 ``checked`` 布尔参数，这里显式吞掉它 ——
        否则回调签名不匹配时，PySide 会把「按下」当成业务参数传进去。
        """
        button = QPushButton(text)
        button.setProperty("variant", "ghost")
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda _checked=False, cb=callback: cb())
        self._action_box.addWidget(button)
        self._actions.append(button)
        return button

    def action_buttons(self) -> list[QPushButton]:
        """本状态条上的动作按钮（测试与截图用）。

        按钮挂在**布局**里而不是某个子控件里，``findChildren`` 查不到它们
        （布局不是 QWidget），所以这里按登记顺序回读自己挂上去的按钮。
        """
        return list(self._actions)


class EmptyBanner(StateBanner):
    """空态：还没导入病历包 —— 给下一步动作。"""

    import_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(
            "empty",
            "inbox",
            "尚未导入住院病历包",
            "导入后，这里按《住院病人调查表》逐栏列出候选值与出处。",
            parent,
        )
        self._import_button = self._add_action("导入病历包…", self.import_requested.emit)

    @property
    def import_button(self) -> QPushButton:
        return self._import_button


class LoadingBanner(StateBanner):
    """加载态：取材在后台线程池里跑 —— 给阶段进度。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(
            "loading",
            "loader",
            "取材中",
            "取材在后台线程里跑，窗口不卡；阶段进度同步到托盘。",
            parent,
        )
        self._stage_label = QLabel("")
        self._stage_label.setProperty("role", "hint")
        self._stage_label.setWordWrap(True)

        self._progress = QProgressBar()
        self._progress.setObjectName("StageProgress")
        self._progress.setTextVisible(False)
        # 阶段数不定（按编排轮次推进），用不定长进度条：
        # 宁可表示「在跑」，也不要画一个假装精确的百分比。
        self._progress.setRange(0, 0)

        self._action_box.addWidget(self._stage_label)
        self._action_box.addWidget(self._progress)

    @property
    def progress(self) -> QProgressBar:
        return self._progress

    @property
    def stage_label(self) -> QLabel:
        return self._stage_label

    def set_stage(self, stage: str, detail: str = "") -> None:
        """阶段文案（与托盘、状态栏同源）。"""
        text = f"当前阶段：{stage}" + (f" · {detail}" if detail else "")
        self._stage_label.setText(text)


class ErrorBanner(StateBanner):
    """错态：给错误码 + 原因 + **可点的**恢复路径。"""

    recovery_requested = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__("error", "alert-triangle", "取材未完成", "", parent)
        self._buttons: dict[str, QPushButton] = {}
        for action, label in RECOVERY_ACTIONS:
            button = self._add_action(
                label, lambda a=action: self.recovery_requested.emit(a)
            )
            self._buttons[action] = button

    def set_error(self, error_code: str, message: str, title: str = "") -> None:
        """写错误码与原因（错误码进标题，一眼可见）。

        ``title`` 可覆盖默认标题：默认标题写的是「取材未完成」，
        而提交被平台拒收时该说的是「平台拒收」—— 两件事不能共用一句话。
        """
        if title:
            head = title
        elif error_code:
            head = f"取材未完成 · 错误码 {error_code}"
        else:
            head = "取材未完成"
        self.set_title(head)
        self.set_detail(message or "未取到原因，请重跑一遍并看取材轨迹。")

    def recovery_buttons(self) -> dict[str, QPushButton]:
        """恢复路径按钮（动作号 → 按钮）。"""
        return dict(self._buttons)


__all__ = [
    "EmptyBanner",
    "ErrorBanner",
    "ICON_SIZE",
    "LoadingBanner",
    "RECOVERY_ACTIONS",
    "StateBanner",
]
