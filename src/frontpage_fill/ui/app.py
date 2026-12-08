"""应用装配：``QApplication`` + 主题注入 + 主窗口。

``python -m frontpage_fill`` 走这里：起应用 → 注入令牌渲染后的样式表 → 起主窗口。

主题注入失败（令牌缺失 / 模板渲染不了）时抛 ``ThemeError`` 并退出，
**绝不**静默退回 Qt 默认皮肤——默认皮肤正是「像半成品」的最大来源。
"""

from __future__ import annotations

import sys
from typing import Optional, Sequence

from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from .main_window import MainWindow
from .theming import ThemeError, apply_theme


def create_application(argv: Optional[Sequence[str]] = None) -> QApplication:
    """建 ``QApplication`` 并注入主题样式表。"""
    app = QApplication.instance()
    if app is None:
        app = QApplication(list(argv if argv is not None else sys.argv))
    app.setApplicationName("病案首页智能填报")
    app.setOrganizationName("病案室")
    app.setApplicationDisplayName("病案首页智能填报")
    apply_theme(app)
    return app


def build_window() -> MainWindow:
    """建主窗口（托盘随窗口一起建，阶段进度由它呈现）。"""
    return MainWindow()


def main(argv: Optional[Sequence[str]] = None) -> int:
    """应用入口。"""
    try:
        app = create_application(argv)
    except ThemeError as exc:
        print(f"主题错误：{exc}", file=sys.stderr)
        return 1
    window = build_window()
    window.show()
    # 托盘只在系统支持时显示；不支持时窗口照常可用（常驻是加分项，不是前提）。
    if QSystemTrayIcon.isSystemTrayAvailable():
        window.tray.show()
    return app.exec()


__all__ = ["build_window", "create_application", "main"]
