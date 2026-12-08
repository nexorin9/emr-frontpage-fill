"""系统托盘：阶段进度可见 + 待重投提醒。

桌面常驻形态的第二条硬约束：**窗口关掉不等于单子丢掉**。编码员可能把窗口
最小化去忙别的，回来时得知道这一单走到哪一步了；提交超时落 ``pending_ack``
时，得有人提醒「这份首页还没拿到平台回执，要重投」。

托盘承担三件事：

1. **阶段进度** —— ``received → extracting → candidates_ready → confirming →
   submitting → submitted``，当前阶段写在提示气泡与菜单里（阶段链取自
   ``state.order_state.STAGE_CHAIN``，与状态栏同一份口径）；
2. **待重投提醒** —— ``pending_ack`` 时图标亮起：**超时待重投与提交失败是两
   回事**，混起来会让人以为平台拒收了这份首页；
3. **常驻入口** —— 托盘菜单能拉起主窗口、能跳到待重投清单。

**托盘不可用时不停产品**：无头环境与部分 Linux 桌面没有系统托盘，这时
托盘只保留内部状态（阶段、提醒），不调用任何会崩的 API。界面因此仍然
可以在没有托盘的机器上跑完一份首页 —— 常驻形态是加分项，不是前提。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ..state.order_state import STAGE_CHAIN

#: 图标资源目录（项目根 ``assets/icons/``，深色配色下自动切 ``dark/``）。
ASSET_DIR = Path(__file__).resolve().parents[3] / "assets" / "icons"

#: 常驻图标（中性：一份病案首页的轮廓）。
TRAY_ICON = "tray.svg"

#: 待重投提醒图标（警示三角，与 ``assets/icons/alert-triangle.svg`` 同一套描边）。
ALERT_ICON = "alert-triangle.svg"

#: 阶段链的中文说法（给人看的那一份；状态机里的英文值只作内部口径）。
STAGE_LABELS: dict[str, str] = {
    "received": "已接收",
    "extracting": "取材中",
    "candidates_ready": "候选已就绪",
    "confirming": "确认中",
    "submitting": "提交中",
    "submitted": "已提交",
    "accepted": "平台已接收",
    "rejected": "平台拒收",
    "pending_ack": "待重投",
    "replaying": "重投中",
}


def stage_label(stage: str) -> str:
    """阶段的中文说法（认不出来的阶段原样返回，不静默换成别的说法）。"""
    return STAGE_LABELS.get(stage, stage)


def _icon_path(name: str, *, dark: bool = False) -> Optional[Path]:
    """图标文件路径；深色配色下走 ``dark/`` 变体（描边色不同）。"""
    relative = Path("dark") / name if dark else Path(name)
    candidate = ASSET_DIR / relative
    return candidate if candidate.is_file() else None


class StageTray(QSystemTrayIcon):
    """托盘图标：阶段进度 + 待重投提醒。

    对外信号：

    * ``open_requested()`` —— 用户点了「打开主窗口」；
    * ``replay_requested(str)`` —— 用户点了「重投待确认提交」（载荷是住院号）。
    """

    open_requested = Signal()
    replay_requested = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._stage = ""
        self._detail = ""
        self._alert = False
        self._inpatient_no = ""
        self._dark = False

        self._menu = QMenu()
        self._stage_action = QAction("待导入住院病历包", self._menu)
        self._stage_action.setEnabled(False)
        self._menu.addAction(self._stage_action)
        self._menu.addSeparator()

        self._open_action = QAction("打开主窗口", self._menu)
        self._open_action.triggered.connect(self.open_requested.emit)
        self._menu.addAction(self._open_action)

        self._replay_action = QAction("重投待确认提交", self._menu)
        self._replay_action.setVisible(False)
        self._replay_action.triggered.connect(
            lambda: self.replay_requested.emit(self._inpatient_no)
        )
        self._menu.addAction(self._replay_action)

        self._quit_action = QAction("退出", self._menu)
        self._menu.addAction(self._quit_action)

        self.setContextMenu(self._menu)
        self.setIcon(self._build_icon())
        self.setToolTip("病案首页智能填报 · 待导入住院病历包")
        self._refresh()

    # —— 阶段 ——

    @property
    def stage(self) -> str:
        """当前阶段（整单态的值）。"""
        return self._stage

    @property
    def detail(self) -> str:
        return self._detail

    @property
    def alert(self) -> bool:
        """是否处于提醒态（``pending_ack``）。"""
        return self._alert

    def set_stage(self, stage: str, detail: str = "") -> None:
        """更新阶段进度。

        阶段值取自 ``STAGE_CHAIN``；``accepted`` / ``rejected`` /
        ``pending_ack`` / ``replaying`` 是**回执分支**，不在阶段链上，但托盘
        仍然要显示 —— 编码员得知道这一单是办完了还是卡在重投上。
        """
        self._stage = stage
        self._detail = detail
        self._alert = stage == "pending_ack"
        self._refresh()

    def notify_pending_ack(self, inpatient_no: str, detail: str = "") -> None:
        """亮起提醒：提交超时，平台状态未知，待重投。

        超时不是失败 —— 平台侧可能已经落地了（幂等键保证重投不会出第二份）。
        因此提醒语说的是「待重投」，不是「提交失败」。
        """
        self._inpatient_no = inpatient_no
        self._stage = "pending_ack"
        self._detail = detail or "提交超时，平台回执未到，待重投"
        self._alert = True
        self._refresh()
        self.showMessage(
            "病案首页待重投",
            f"住院号 {inpatient_no or '（未记录）'}：提交超时，平台回执未到。"
            "同一份首页可按同一幂等键重投，不会重复提交。",
            QSystemTrayIcon.Warning,
            8000,
        )

    def clear_alert(self, stage: str = "", detail: str = "") -> None:
        """提醒处理完毕（重投拿到回执后）——图标回到常态。

        提醒态是从阶段推出来的（``pending_ack``），因此清提醒时**一并把阶段
        撤下来**：否则图标不亮了，气泡里却还写着「待重投」，人会以为这一单
        还卡在超时上。调用方随后用 ``set_stage()`` 报新的阶段。
        """
        self._alert = False
        self._inpatient_no = ""
        self._stage = stage
        self._detail = detail
        self._refresh()

    # —— 内部 ——

    def _build_icon(self) -> QIcon:
        """托盘图标（SVG 资源；深色配色走 ``dark/`` 变体）。"""
        name = ALERT_ICON if self._alert else TRAY_ICON
        path = _icon_path(name, dark=self._dark)
        if path is None:
            path = _icon_path(name)
        if path is None:
            return QIcon()
        return QIcon(str(path))

    def _refresh(self) -> None:
        """把内部状态刷到图标、提示气泡与菜单上。"""
        self.setIcon(self._build_icon())
        label = stage_label(self._stage) if self._stage else "待导入住院病历包"
        self._stage_action.setText(f"当前阶段：{label}")
        self._replay_action.setVisible(self._alert)
        if self._alert and self._inpatient_no:
            self._replay_action.setText(f"重投住院号 {self._inpatient_no} 的首页提交")
        tooltip = "病案首页智能填报"
        if self._stage:
            tooltip = f"{tooltip} · {label}"
        if self._detail:
            tooltip = f"{tooltip} · {self._detail}"
        self.setToolTip(tooltip)

    def set_dark(self, dark: bool) -> None:
        """切深色配色（图标描边色不同）。"""
        self._dark = dark
        self._refresh()


__all__ = [
    "ALERT_ICON",
    "ASSET_DIR",
    "STAGE_LABELS",
    "STAGE_CHAIN",
    "TRAY_ICON",
    "StageTray",
    "stage_label",
]
