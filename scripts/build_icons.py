#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图标库打包：把图标清单一次性生成成浅色 / 深色两套 SVG。

**为什么要有这个脚本**：图标散落在十几个文件里时，「这个图标到底存不存在、
颜色对不对、深浅两套是否一致」就只能靠人眼核对。这里把清单写成一份数据，
生成是幂等的 —— 同一份清单跑两遍，产物逐字节相同。

**图标来源**：Lucide（ISC 许可，https://lucide.dev）。只取路径数据，线宽、
圆角与 viewBox 沿用 Lucide 的 24×24 / 2px 规格，样式与本项目令牌一致
（描边色取自 ``design-system/default/tokens.json`` 的语义色）。

**许可**：Lucide 采用 ISC 许可，允许在自有产品中再分发与修改，只需保留许可
声明。声明写在 ``docs/DESIGN.md`` 的「图标库」一节。

产物：

* ``assets/icons/<name>.svg``       浅色配色
* ``assets/icons/dark/<name>.svg``  深色配色

用法::

    python3 scripts/build_icons.py            # 生成
    python3 scripts/build_icons.py --check    # 只校验清单与产物是否一致
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ICON_DIR = PROJECT_ROOT / "assets" / "icons"
DARK_ICON_DIR = ICON_DIR / "dark"
TOKENS_PATH = PROJECT_ROOT / "design-system" / "default" / "tokens.json"

#: 描边色按「语气」分组：**色值一律从令牌取**，本文件不写死颜色。
#: 语气 → 令牌键（``<组>.<名>``）；深浅两套由 tokens.json 的配色覆盖给出。
TONES: Dict[str, str] = {
    "neutral": "color.text-secondary",
    "brand": "color.primary",
    "danger": "color.danger",
    "success": "color.success",
    "info": "color.info",
    "warning": "color.warning",
}

#: 图标清单：名称 → (语气, Lucide 路径数据)。
#: 路径数据之间用 ``;`` 分隔，一段对应一个 ``<path>``。
ICONS: Dict[str, Tuple[str, str]] = {
    # —— 动作 ——
    "folder-open": (
        "brand",
        "m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2",
    ),
    "refresh-cw": (
        "brand",
        "M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8;M21 3v5h-5;M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16;M8 16H3v5",
    ),
    "download": (
        "neutral",
        "M12 15V3;M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4;m7 10 5 5 5-5",
    ),
    "send": (
        "brand",
        "M14.536 21.686a.5.5 0 0 0 .937-.024l6.5-19a.496.496 0 0 0-.635-.635l-19 6.5a.5.5 0 0 0-.024.937l7.93 3.18a2 2 0 0 1 1.112 1.11z;m21.854 2.147-10.94 10.939",
    ),
    "search": (
        "neutral",
        "M21 21l-4.3-4.3",
    ),
    # —— 状态 ——
    "inbox": (
        "neutral",
        "M22 12h-6l-2 3h-4l-2-3H2;M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z",
    ),
    "loader": (
        "info",
        "M21 12a9 9 0 1 1-6.219-8.56",
    ),
    "alert-triangle": (
        "danger",
        "m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3;M12 9v4;M12 17h.01",
    ),
    "info": (
        "info",
        "M12 16v-4;M12 8h.01",
    ),
    "check-circle": (
        "success",
        "M21.801 10A10 10 0 1 1 17 3.335;m9 11 3 3L22 4",
    ),
    "check": ("success", "M20 6 9 17l-5-5"),
    "tray": (
        "brand",
        "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z;M14 2v6h6;M9 13h6;M9 17h4",
    ),
    # —— 载体与方向 ——
    "file-text": (
        "neutral",
        "M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z;M14 2v4a2 2 0 0 0 2 2h4;M10 9H8;M16 13H8;M16 17H8",
    ),
    "clipboard-list": (
        "neutral",
        "M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2;M12 11h4;M12 16h4;M8 11h.01;M8 16h.01",
    ),
    "chevron-left": ("neutral", "m15 18-6-6 6-6"),
    "chevron-right": ("neutral", "m9 18 6-6-6-6"),
    "chevron-down": ("neutral", "m6 9 6 6 6-6"),
}

#: 需要额外画圆形的图标：名称 → [(cx, cy, r)]
EXTRA_CIRCLES: Dict[str, List[Tuple[float, float, float]]] = {
    "search": [(11, 11, 8)],
    "info": [(12, 12, 10)],
}

#: clipboard-list 的顶部夹子用 <rect> 画。
RECTS: Dict[str, List[Tuple[float, float, float, float]]] = {
    "clipboard-list": [(8, 2, 8, 4)],
}


def _token_value(raw: Dict[str, object], key: str, theme: str) -> str:
    """按配色取令牌值（深色配色用覆盖值覆盖同名键）。"""
    group, _, name = key.partition(".")
    base_group = raw.get(group)
    value = base_group.get(name) if isinstance(base_group, dict) else None
    themes = raw.get("themes")
    overrides = themes.get(theme) if isinstance(themes, dict) else None
    if isinstance(overrides, dict) and key in overrides:
        value = overrides[key]
    if value is None:
        raise SystemExit(f"令牌缺失：{key}（配色 {theme}）")
    return str(value)


def render_svg(name: str, tone: str, dark: bool, raw: Dict[str, object]) -> str:
    """把一条清单渲染成 SVG 文本。"""
    stroke = _token_value(raw, TONES[tone], "dark" if dark else "light")
    paths = [segment for segment in ICONS[name][1].split(";") if segment]
    body: List[str] = []
    for cx, cy, r in EXTRA_CIRCLES.get(name, []):
        body.append(f'<circle cx="{cx}" cy="{cy}" r="{r}"/>')
    for x, y, w, h in RECTS.get(name, []):
        body.append(f'<rect width="{w}" height="{h}" x="{x}" y="{y}" rx="1" ry="1"/>')
    for path in paths:
        body.append(f'<path d="{path}"/>')
    inner = "".join(body)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
        f'fill="none" stroke="{stroke}" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round">{inner}</svg>'
    )


def targets() -> List[Tuple[Path, str, str]]:
    """全部产物：路径 + 图标名 + 语气。"""
    out: List[Tuple[Path, str, str]] = []
    for name, (tone, _paths) in ICONS.items():
        out.append((ICON_DIR / f"{name}.svg", name, tone))
        out.append((DARK_ICON_DIR / f"{name}.svg", name, tone))
    return out


def build() -> int:
    raw = json.loads(TOKENS_PATH.read_text(encoding="utf-8"))
    written = 0
    for path, name, tone in targets():
        dark = path.parent.name == "dark"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = render_svg(name, tone, dark, raw)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            written += 1
    print(f"图标库：{len(ICONS)} 个图标 × 浅色/深色 = {len(ICONS) * 2} 个文件，本次更新 {written} 个")
    return 0


def check() -> int:
    """校验：清单里的每个图标两套文件都在，且内容与清单一致。"""
    raw = json.loads(TOKENS_PATH.read_text(encoding="utf-8"))
    problems: List[str] = []
    for path, name, tone in targets():
        if not path.is_file():
            problems.append(f"缺文件：{path.relative_to(PROJECT_ROOT)}")
            continue
        expected = render_svg(name, tone, path.parent.name == "dark", raw)
        if path.read_text(encoding="utf-8") != expected:
            problems.append(f"内容与清单不一致：{path.relative_to(PROJECT_ROOT)}")
    # 反向检查：目录里不能有清单外的野文件（野文件多半是手画的，与清单不同步）
    known = {path.name for path, _n, _t in targets()}
    for extra in sorted(ICON_DIR.glob("*.svg")):
        if extra.name not in known:
            problems.append(f"清单外的野文件：{extra.relative_to(PROJECT_ROOT)}")
    for extra in sorted(DARK_ICON_DIR.glob("*.svg")):
        if extra.name not in known:
            problems.append(f"清单外的野文件：{extra.relative_to(PROJECT_ROOT)}")
    if problems:
        print("图标库校验未通过：")
        for item in problems:
            print(f"  · {item}")
        return 1
    print(f"图标库校验通过：{len(ICONS)} 个图标，浅色/深色共 {len(ICONS) * 2} 个文件，与清单逐字节一致")
    return 0


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="图标库打包")
    parser.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    return build()


if __name__ == "__main__":
    raise SystemExit(main())
