"""令牌层自检：令牌内容、模板渲染、缺失即报错、七态与控件覆盖。"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOKENS_JSON = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
TEMPLATE_QSS = PROJECT_ROOT / "theme.qss"

_spec = importlib.util.spec_from_file_location("frontpage_fill_theme", PROJECT_ROOT / "theme.py")
theme = importlib.util.module_from_spec(_spec)
sys.modules["frontpage_fill_theme"] = theme
_spec.loader.exec_module(theme)


@pytest.fixture(scope="module")
def tokens() -> dict:
    return theme.load_tokens()


@pytest.fixture(scope="module")
def raw_tokens() -> dict:
    return json.loads(TOKENS_JSON.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 令牌内容

def test_tokens_json_exists_and_is_parsable():
    assert TOKENS_JSON.is_file()
    json.loads(TOKENS_JSON.read_text(encoding="utf-8"))


def test_primary_colour_follows_baseline(tokens):
    # 主色按 uis/UI_BASELINE.md 取深青，主色只用于主按钮、选中态与关键数据
    assert tokens["color.primary"].lower() == "#0e7490"
    assert tokens["color.on-primary"].lower() == "#ffffff"


def test_semantic_colours_present_and_distinct(tokens):
    semantic = ["danger", "warning", "success", "info"]
    values = [tokens[f"color.{name}"].lower() for name in semantic]
    assert all(values), "语义四色缺项"
    assert len(set(values)) == 4, "语义四色不得复用同一色值"


def test_neutral_layer_built_before_primary(tokens):
    for name in ["background", "surface", "border", "text", "text-secondary", "text-placeholder"]:
        assert f"color.{name}" in tokens


def test_font_ladder_and_weight_scale(tokens):
    ladder = ["2xs", "xs", "sm", "base", "lg", "xl", "2xl", "3xl"]
    for name in ladder:
        assert re.fullmatch(r"\d+px", tokens[f"font.size.{name}"])
    for name in ["regular", "medium", "semibold"]:
        assert tokens[f"font.weight.{name}"] in {"400", "500", "600"}


def test_font_family_is_chinese_system_stack(tokens):
    stack = tokens["font.family.sans"]
    for family in ["PingFang SC", "Microsoft YaHei", "Source Han Sans SC"]:
        assert family in stack


def test_spacing_grid_and_radius(tokens):
    for name in ["1", "2", "3", "4", "5", "6", "8", "10"]:
        assert re.fullmatch(r"\d+px", tokens[f"space.{name}"])
    assert tokens["radius.md"] == "6px"


def test_shadow_layers_present(tokens):
    for name in ["sm", "md", "lg"]:
        assert tokens[f"shadow.{name}"].strip()


def test_motion_has_four_durations(tokens):
    assert [tokens[f"duration.{n}"] for n in ["1", "2", "3", "4"]] == [
        "120ms",
        "180ms",
        "240ms",
        "320ms",
    ]


def test_dark_theme_is_independent_token_set(raw_tokens, tokens):
    dark = raw_tokens["themes"]["dark"]
    assert set(dark) >= {"color.background", "color.text", "color.primary"}
    # 深色不是反相：背景更暗、正文更亮，两者都与浅色不同
    assert dark["color.background"].lower() != tokens["color.background"].lower()
    assert dark["color.text"].lower() != tokens["color.text"].lower()


# ------------------------------------------------------------------ 模板渲染

def test_template_covers_at_least_fourteen_widget_classes():
    covered = theme.covered_widgets()
    assert len(covered) >= 14, f"控件覆盖不足：{covered}"
    for expected in [
        "QMainWindow",
        "QTableView",
        "QHeaderView",
        "QPushButton",
        "QLineEdit",
        "QComboBox",
        "QTabWidget",
        "QTreeView",
        "QStatusBar",
        "QToolTip",
        "QMenu",
        "QSplitter",
        "QSystemTrayIcon",
    ]:
        assert expected in covered


def test_template_has_no_hardcoded_colour_or_font_size():
    text = TEMPLATE_QSS.read_text(encoding="utf-8")
    body = "\n".join(
        line for line in text.splitlines() if not line.strip().startswith(("/*", "*"))
    )
    assert not re.search(r"#[0-9a-fA-F]{6}\b", body), "模板里出现裸色值"
    assert not re.search(r"font-size\s*:\s*\d+px", body), "模板里出现裸字号"


def test_render_resolves_every_placeholder(tokens):
    rendered = theme.render_qss(tokens)
    assert "${" not in rendered
    assert len(rendered) > 4000


def test_render_uses_tokens_not_template_placeholders(tokens):
    rendered = theme.render_qss(tokens)
    assert tokens["color.primary"] in rendered
    assert tokens["font.size.base"] in rendered


def test_missing_token_raises_with_name():
    partial = {"color.primary": "#0E7490"}
    with pytest.raises(theme.ThemeError) as excinfo:
        theme.render_qss(partial)
    assert "令牌缺失" in str(excinfo.value)
    assert "color.primary" in str(excinfo.value)


def test_missing_tokens_file_raises():
    with pytest.raises(theme.ThemeError):
        theme.load_tokens(PROJECT_ROOT / "design-system" / "default" / "不存在.json")


def test_unknown_theme_raises_with_available_names():
    with pytest.raises(theme.ThemeError) as excinfo:
        theme.load_tokens(theme="mytheme")
    assert "light" in str(excinfo.value) and "dark" in str(excinfo.value)


def test_reduce_motion_zeroes_all_durations(tokens):
    rendered = theme.render_qss(tokens, reduce_motion=True)
    assert "120ms" not in rendered and "320ms" not in rendered
    assert "0ms" in rendered


def test_dark_theme_renders_distinct_palette():
    dark = theme.load_tokens(theme="dark")
    rendered = theme.render_qss(dark)
    assert dark["color.background"] in rendered
    assert "assets/icons/dark/" in rendered, "深色配色下 SVG 图标应切换到深色变体"


# ------------------------------------------------------------------ 七态覆盖

def test_seven_states_are_reachable_in_template():
    text = TEMPLATE_QSS.read_text(encoding="utf-8")
    for state in [":hover", ":pressed", ":focus", ":disabled"]:
        assert state in text, f"缺少交互态 {state}"
    for state in ['state="empty"', 'state="error"', 'state="loading"']:
        assert state in text, f"缺少状态容器 {state}"


def test_reduced_motion_documented_in_template():
    text = TEMPLATE_QSS.read_text(encoding="utf-8")
    assert "prefers-reduced-motion" in text
    assert "CF_UI_REDUCE_MOTION" in text


def test_numeric_alignment_note_present():
    text = TEMPLATE_QSS.read_text(encoding="utf-8")
    assert "tabular-nums" in text
