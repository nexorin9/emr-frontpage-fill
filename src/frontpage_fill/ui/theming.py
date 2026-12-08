"""主题注入桥：把项目根目录的 ``theme.py`` 装进包内供界面层调用。

令牌渲染只有一份实现，放在项目根的 ``theme.py``（可脱离包独立运行：
``python theme.py --check``）。本模块只按路径加载它并转发调用，
避免出现第二份实现导致令牌与样式表走偏。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

PROJECT_ROOT = Path(__file__).resolve().parents[3]
THEME_PATH = PROJECT_ROOT / "theme.py"
_MODULE_NAME = "frontpage_fill_ui_theme"


def _load_theme_module() -> ModuleType:
    cached = sys.modules.get(_MODULE_NAME)
    if cached is not None:
        return cached
    if not THEME_PATH.is_file():
        raise FileNotFoundError(f"主题实现文件不存在：{THEME_PATH}")
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, THEME_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - 仅在环境异常时触发
        raise ImportError(f"主题实现文件无法加载：{THEME_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


theme = _load_theme_module()

apply_theme = theme.apply_theme
load_tokens = theme.load_tokens
render_qss = theme.render_qss
numeric_font = theme.numeric_font
reduce_motion_enabled = theme.reduce_motion_enabled
apply_reduce_motion = theme.apply_reduce_motion
ThemeError = theme.ThemeError

__all__ = [
    "ThemeError",
    "apply_reduce_motion",
    "apply_theme",
    "load_tokens",
    "numeric_font",
    "reduce_motion_enabled",
    "render_qss",
    "theme",
]
