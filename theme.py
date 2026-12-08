#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主题令牌加载与 QSS 渲染（启动期注入器）。

职责边界
--------
* ``design-system/default/tokens.json`` 是唯一真源：颜色、字号、间距、圆角、
  阴影、动效时长都在里面，本文件不持有任何硬编码色值与字号。
* ``theme.qss`` 是**模板**：所有取值写成 ``${a.b.c}`` 占位，由本文件在启动前
  渲染成真正的 QSS 再交给 ``QApplication.setStyleSheet``。
* 令牌缺失、拼错、模板占位符解析不了时抛 :class:`ThemeError` 并列出缺失项，
  **绝不**静默退回 Qt 默认皮肤（默认皮肤正是「像半成品」的最大来源）。

命令行
------
::

    python theme.py --check        # 校验令牌与模板可完整渲染
    python theme.py --print        # 打印渲染后的 QSS
    python theme.py --export-css   # 由令牌导出 Web 版 tokens.css
    python theme.py --theme dark   # 指定配色（light / dark）

环境变量
--------
``CF_UI_TOKENS``  令牌文件路径（默认 ``design-system/default/tokens.json``）
``CF_UI_THEME``   配色名（``light`` / ``dark``，默认取令牌文件的 defaultTheme）
``CF_UI_REDUCE_MOTION=1``  降级开关：四档动效时长整体置 0
（等价于 Web 端的 ``@media (prefers-reduced-motion: reduce)``）
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_TOKENS = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
DEFAULT_TEMPLATE = PROJECT_ROOT / "theme.qss"
DEFAULT_CSS_EXPORT = PROJECT_ROOT / "design-system" / "default" / "tokens.css"

PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_.\-]+)\}")
ASSET_URL_RE = re.compile(r"url\((assets/[A-Za-z0-9_./\-]+)\)")
REDUCED_MOTION_VALUES = {"1", "true", "yes", "on"}


class ThemeError(RuntimeError):
    """令牌或模板不可用时抛出；调用方应让程序带着明确原因退出，而不是继续用默认皮肤。"""


# --------------------------------------------------------------------------- 令牌

def tokens_path(path: Optional[os.PathLike | str] = None) -> Path:
    """定位令牌文件：显式参数 > ``CF_UI_TOKENS`` > 项目内默认路径。"""
    if path:
        return Path(path).expanduser()
    env = os.environ.get("CF_UI_TOKENS")
    if env:
        return Path(env).expanduser()
    return DEFAULT_TOKENS


def _flatten(node: Any, prefix: str = "") -> Dict[str, str]:
    """把嵌套令牌摊平成 ``a.b.c -> 值``；兼容 DTCG 的 ``{"$value": ...}`` 写法。"""
    flat: Dict[str, str] = {}
    if not isinstance(node, Mapping):
        return flat
    for key, value in node.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, Mapping):
            if "$value" in value and len(value) <= 2:
                flat[dotted] = str(value["$value"])
            else:
                flat.update(_flatten(value, dotted))
        elif isinstance(value, (str, int, float)):
            flat[dotted] = str(value)
    return flat


def load_tokens(
    path: Optional[os.PathLike | str] = None,
    theme: Optional[str] = None,
) -> Dict[str, str]:
    """读取令牌文件并套用配色，返回 ``a.b.c -> 值`` 的扁平表。

    失败一律抛 :class:`ThemeError`：文件不存在、JSON 解析失败、配色名不存在。
    """
    src = tokens_path(path)
    if not src.is_file():
        raise ThemeError(f"令牌文件不存在：{src}")
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ThemeError(f"令牌文件不是合法 JSON：{src}（{exc}）") from exc
    if not isinstance(raw, Mapping):
        raise ThemeError(f"令牌文件根节点必须是对象：{src}")

    meta = raw.get("meta") if isinstance(raw.get("meta"), Mapping) else {}
    themes = raw.get("themes") if isinstance(raw.get("themes"), Mapping) else {}
    base_name = str(meta.get("defaultTheme", "light"))
    available = [base_name] + [str(name) for name in themes.keys() if str(name) != base_name]
    wanted = theme or os.environ.get("CF_UI_THEME") or base_name

    base = {
        key: value
        for key, value in raw.items()
        if key not in {"themes", "meta"} and not str(key).startswith("$")
    }
    flat = _flatten(base)

    if wanted not in available:
        raise ThemeError(
            f"配色不存在：{wanted}；可用配色：{', '.join(available) or '（无）'}"
        )
    overrides = themes.get(wanted) or {}
    for key, value in _flatten(overrides).items():
        flat[key] = value
    flat["meta.theme"] = wanted
    return flat


# --------------------------------------------------------------------------- 渲染

def reduce_motion_enabled(explicit: Optional[bool] = None) -> bool:
    """是否启用降级动效（时长归零）。"""
    if explicit is not None:
        return bool(explicit)
    return os.environ.get("CF_UI_REDUCE_MOTION", "").strip().lower() in REDUCED_MOTION_VALUES


def apply_reduce_motion(flat: Mapping[str, str]) -> Dict[str, str]:
    """把四档动效时长整体置 0，其余令牌不动。

    按钮按下的 1px 位移（``motion.press-pad-*``）同样归零：降级后「按下」只保留
    状态色变化，不再位移。基础内边距取 ``space.2``，与未按下一致。
    """
    out = dict(flat)
    for key in [k for k in out if k.startswith("duration.")]:
        out[key] = "0ms"
    base_padding = out.get("space.2", "8px")
    out["motion.press-pad-top"] = base_padding
    out["motion.press-pad-bottom"] = base_padding
    out["motion.panel-shift"] = "0px"
    return out


def resolve(flat: Mapping[str, str], name: str) -> str:
    """按点号路径取令牌；取不到时抛错并指名道姓。"""
    if name in flat:
        return flat[name]
    raise ThemeError(f"令牌缺失：{name}")


def _absolutize_assets(qss: str, root: Path = PROJECT_ROOT, theme: str = "light") -> str:
    """把 ``url(assets/...)`` 改成绝对路径，避免 setStyleSheet 时的相对路径歧义。

    SVG 图标描边色写死在文件里，深色配色下自动切到 ``assets/icons/dark/`` 下的同名变体。
    """
    def _sub(match: "re.Match[str]") -> str:
        rel = match.group(1)
        if theme == "dark" and rel.startswith("assets/icons/"):
            rel = rel.replace("assets/icons/", "assets/icons/dark/", 1)
        return f"url({(root / rel).as_posix()})"

    return ASSET_URL_RE.sub(_sub, qss)


def render_qss(
    tokens: Optional[Mapping[str, str]] = None,
    template_path: Optional[os.PathLike | str] = None,
    reduce_motion: Optional[bool] = None,
) -> str:
    """把模板渲染成可直接交给 Qt 的 QSS。

    任一占位符解析不了就把**全部**缺失项一次列全，避免来回试。
    """
    template_file = Path(template_path).expanduser() if template_path else DEFAULT_TEMPLATE
    if not template_file.is_file():
        raise ThemeError(f"主题模板不存在：{template_file}")
    template = template_file.read_text(encoding="utf-8")

    flat = dict(tokens) if tokens is not None else load_tokens()
    if reduce_motion_enabled(reduce_motion):
        flat = apply_reduce_motion(flat)

    missing = sorted({name for name in PLACEHOLDER_RE.findall(template) if name not in flat})
    if missing:
        raise ThemeError("令牌缺失，无法渲染主题：" + "、".join(missing))

    rendered = PLACEHOLDER_RE.sub(lambda m: flat[m.group(1)], template)
    return _absolutize_assets(rendered, theme=flat.get("meta.theme", "light"))


def apply_theme(
    app: Any,
    tokens: Optional[Mapping[str, str]] = None,
    template_path: Optional[os.PathLike | str] = None,
    theme: Optional[str] = None,
    reduce_motion: Optional[bool] = None,
) -> str:
    """把渲染后的 QSS 装到 ``QApplication`` 上，返回渲染结果供自检。"""
    flat = dict(tokens) if tokens is not None else load_tokens(theme=theme)
    qss = render_qss(flat, template_path=template_path, reduce_motion=reduce_motion)
    app.setStyleSheet(qss)
    return qss


# --------------------------------------------------------------------------- 辅助

def numeric_font(size_token: str = "font.size.sm", family_token: str = "font.family.mono"):
    """数值列专用字体。

    Qt 的 QSS 没有 CSS ``tabular-nums``，等价做法是给数值列套等宽数字字体，
    保证列内小数点与位数对齐（与 Web 端 tabular-nums 语义等价）。
    """
    from PySide6.QtGui import QFont

    flat = load_tokens()
    families = [part.strip().strip('"') for part in flat.get(family_token, "monospace").split(",")]
    font = QFont()
    font.setFamilies(families or ["monospace"])
    pixels = flat.get(size_token, "13px").removesuffix("px").strip()
    try:
        font.setPixelSize(int(float(pixels)))
    except ValueError:
        font.setPixelSize(13)
    return font


def export_css(
    out_path: Optional[os.PathLike | str] = None,
    theme: Optional[str] = None,
) -> Path:
    """由令牌导出 Web 版 CSS 变量文件（字号用 rem，间距用 px）。"""
    flat = load_tokens(theme=theme)
    target = Path(out_path).expanduser() if out_path else DEFAULT_CSS_EXPORT
    target.parent.mkdir(parents=True, exist_ok=True)

    groups: Dict[str, Dict[str, str]] = {}
    for key, value in flat.items():
        if key.startswith("meta."):
            continue
        head, _, tail = key.partition(".")
        groups.setdefault(head, {})[tail] = value

    lines = [
        "/* Design Tokens - 由 design-system/default/tokens.json 导出，请勿手改。",
        " * 生成命令：python theme.py --export-css",
        " * 字号用 rem（尊重浏览器字号偏好），间距与圆角用 px。",
        " */",
        ":root {",
    ]
    for head in sorted(groups):
        for tail in sorted(groups[head]):
            value = groups[head][tail]
            if head == "font" and tail.startswith("size."):
                value = _px_to_rem(value)
            if head == "font" and tail.startswith("family."):
                value = value.replace('"', "'")
            lines.append(f"  --{head}-{tail}: {value};")
    lines.append("}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def _px_to_rem(value: str) -> str:
    match = re.match(r"^(\d+(?:\.\d+)?)px$", value.strip())
    if not match:
        return value
    return f"{float(match.group(1)) / 16:.4f}".rstrip("0").rstrip(".") + "rem"


def used_placeholders(template_path: Optional[os.PathLike | str] = None) -> List[str]:
    """模板里用到的占位符清单（自检与文档用）。"""
    template_file = Path(template_path).expanduser() if template_path else DEFAULT_TEMPLATE
    return sorted(set(PLACEHOLDER_RE.findall(template_file.read_text(encoding="utf-8"))))


def covered_widgets(template_path: Optional[os.PathLike | str] = None) -> List[str]:
    """模板覆盖到的控件类名（自检与文档用）。"""
    template_file = Path(template_path).expanduser() if template_path else DEFAULT_TEMPLATE
    text = template_file.read_text(encoding="utf-8")
    return sorted(set(re.findall(r"\b(Q[A-Za-z]+)\b", text)))


# --------------------------------------------------------------------------- CLI

def main(argv: Optional[Iterable[str]] = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    theme_name = None
    if "--theme" in args:
        index = args.index("--theme")
        if index + 1 >= len(args):
            print("--theme 需要一个配色名", file=sys.stderr)
            return 2
        theme_name = args[index + 1]

    try:
        if "--export-css" in args:
            out = export_css(theme=theme_name)
            print(f"已导出：{out}")
            return 0
        flat = load_tokens(theme=theme_name)
        if "--print" in args:
            print(render_qss(flat))
            return 0
        # 默认：自检
        qss = render_qss(flat)
        widgets = covered_widgets()
        print(f"令牌条目：{len(flat)}")
        print(f"模板控件覆盖：{len(widgets)} 类")
        print(f"渲染长度：{len(qss)} 字符")
        return 0
    except ThemeError as exc:
        print(f"主题错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
