"""动效时长与降级开关。

动效只有三处（uis/UI_BASELINE.md 第六节）：按钮按下位移、面板进出、视图切换。

* 时长一律取自 ``design-system/default/tokens.json`` 的 ``duration.*`` 令牌，不在代码里写毫秒数。
* ``CF_UI_REDUCE_MOTION=1`` 是 Qt 端等价于 Web 端 ``@media (prefers-reduced-motion: reduce)``
  的开关：面板进出的时长归零，其余动效保持静态。
* 按钮按下的 1px 位移由样式表的 ``motion.press-pad-*`` 令牌控制，降级时回到基础内边距，
  也就是「按下不再位移、只留状态色变化」。
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .theming import load_tokens, reduce_motion_enabled

_MS_RE = re.compile(r"^(\d+(?:\.\d+)?)ms$")

#: 三处动效各自对应的令牌键
PANEL_ENTER = "duration.3"   # 面板进出 240ms
PANEL_EXIT = "duration.3"
VIEW_SWITCH = "duration.4"   # 视图切换 320ms
BUTTON_PRESS = "duration.1"  # 按钮按下 120ms


def duration_ms(token: str = PANEL_ENTER, reduce_motion: Optional[bool] = None) -> int:
    """取动效时长（毫秒）。

    降级开关打开时一律返回 0 —— 界面必须立刻到位，不能留半截动画。
    """
    if reduce_motion is None:
        reduce_motion = reduce_motion_enabled()
    if reduce_motion:
        return 0
    raw = str(load_tokens().get(token, "240ms")).strip()
    match = _MS_RE.match(raw)
    return int(float(match.group(1))) if match else 240


def fade_in(widget: Any, token: str = PANEL_ENTER) -> Optional[Any]:
    """面板进场：透明度 0 → 1，时长取令牌。

    降级开关下不做动画，直接置为不透明并返回 ``None``（没有动画对象可等）。
    动画对象挂在 widget 上做子对象，生命周期与面板一致，不会被回收。
    """
    from PySide6.QtCore import QEasingCurve, QPropertyAnimation

    duration = duration_ms(token)
    if duration <= 0:
        widget.setWindowOpacity(1.0)
        return None
    widget.setWindowOpacity(0.0)
    animation = QPropertyAnimation(widget, b"windowOpacity", widget)
    animation.setDuration(duration)
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    # OutCubic 近似 design-system 的 easing.enter = cubic-bezier(.2,.8,.2,1)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.start()
    return animation
