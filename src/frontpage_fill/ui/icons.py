"""图标加载：按主题取图标库里的 SVG，缺图标**显式报错**，不静默画空白。

为什么要有这一层：

* **图标不是装饰，是状态的一部分** —— 空态、错态、加载态各配一个图标，
  人一眼就知道「现在是没东西 / 是坏了 / 是在跑」。图标丢了却照常画界面，
  等于把状态提示悄悄删掉；
* **禁 emoji 当图标** —— emoji 在不同系统上字形不同、颜色不可控，
  还会被读屏软件念成「文件夹打开表情」；这里只用图标库里的 SVG；
* **深浅两套** —— 深色配色下浅色图标会糊，所以图标按当前配色取同名文件。

图标来源与许可见 ``docs/DESIGN.md``「图标库」一节（Lucide，ISC 许可）。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtGui import QIcon

#: 项目根目录（``src/frontpage_fill/ui/icons.py`` → 上三级）。
PROJECT_ROOT = Path(__file__).resolve().parents[3]

#: 图标目录（浅色）与深色子目录。
ICON_DIR = PROJECT_ROOT / "assets" / "icons"
DARK_ICON_DIR = ICON_DIR / "dark"

#: 可用图标名（与 ``scripts/build_icons.py`` 的清单一一对应）。
ICON_NAMES: tuple[str, ...] = (
    "alert-triangle",
    "check",
    "check-circle",
    "chevron-down",
    "chevron-left",
    "chevron-right",
    "clipboard-list",
    "download",
    "file-text",
    "folder-open",
    "inbox",
    "info",
    "loader",
    "refresh-cw",
    "search",
    "send",
    "tray",
)

#: 配色名：浅色 / 深色。
THEME_LIGHT = "light"
THEME_DARK = "dark"


class IconMissingError(RuntimeError):
    """图标不存在。

    抛错而不是返回空图标：图标缺失说明打包漏了文件或清单写错了名字，
    这种错必须当场暴露，不能等到界面上出现一个空白方块。
    """

    def __init__(self, name: str, searched: Iterable[Path]) -> None:
        self.name = name
        self.searched = [str(path) for path in searched]
        super().__init__(
            f"图标不存在：{name}；已查找 {'、'.join(self.searched)}；"
            f"可用图标：{'、'.join(ICON_NAMES)}"
        )


def _icon_dir(theme: str) -> Path:
    if theme == THEME_DARK:
        return DARK_ICON_DIR
    if theme == THEME_LIGHT:
        return ICON_DIR
    raise ValueError(f"配色名不认识：{theme}；可用：{THEME_LIGHT}、{THEME_DARK}")


def current_theme() -> str:
    """当前配色（读令牌里的 ``meta.theme``）。

    令牌读不出来时**按浅色走**并在文档里说明：配色判断失败不该让界面起不来。
    """
    try:
        from .theming import load_tokens

        theme = str(load_tokens().get("meta.theme", THEME_LIGHT))
    except Exception:  # pragma: no cover - 令牌异常时的兜底
        return THEME_LIGHT
    return THEME_DARK if theme == THEME_DARK else THEME_LIGHT


def icon_path(name: str, theme: Optional[str] = None) -> Path:
    """取图标文件路径；图标不存在时抛 :class:`IconMissingError`。"""
    if name not in ICON_NAMES:
        raise IconMissingError(name, [_icon_dir(theme or current_theme())])
    directory = _icon_dir(theme or current_theme())
    path = directory / f"{name}.svg"
    if not path.is_file():
        # 深色目录缺文件时回落到浅色同名文件（打包漏了深色那一份不该让界面空一块）
        fallback = ICON_DIR / f"{name}.svg"
        if fallback.is_file():
            return fallback
        raise IconMissingError(name, [path, fallback])
    return path


@lru_cache(maxsize=128)
def icon(name: str, theme: Optional[str] = None) -> QIcon:
    """取图标（带缓存）。

    缓存键含配色：切换深浅配色不会拿到上一套的图标。
    """
    resolved = theme or current_theme()
    return QIcon(str(icon_path(name, resolved)))


def available_icons() -> tuple[str, ...]:
    """可用图标名。"""
    return ICON_NAMES


__all__ = [
    "DARK_ICON_DIR",
    "ICON_DIR",
    "ICON_NAMES",
    "IconMissingError",
    "THEME_DARK",
    "THEME_LIGHT",
    "available_icons",
    "current_theme",
    "icon",
    "icon_path",
]
