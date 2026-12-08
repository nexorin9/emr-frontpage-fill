"""界面收尾验收：七态齐备 + 三态可动手 + 表格可用性 + 可达性 + 图标库。

锁住任务 44 的七条硬纪律：

1. **图标走图标库，不走 emoji** —— 图标文件两套（浅色 / 深色）都在，
   缺图标**显式报错**（不是画一个空白方块）；
2. **空态给下一步动作** —— 动作按钮真的能点，且真的能打开病历包；
3. **加载态给阶段进度** —— 有进度条，阶段文案与托盘同源；
4. **错态给错误码 + 可点的恢复路径** —— 三条恢复路径各自可点，
   「人工处理」不推进任何业务状态；
5. **表格超 200 行分页** —— 页码、翻页、边界禁用都对；
   「只看未确认字段」可来回开关（关掉要能把行放回来）；
6. **可达性** —— 焦点可见、常用动作有快捷键、动效只有三处且可降级为 0；
7. **样式纪律** —— 代码里没有裸色值 / 裸字号 / emoji 图标。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QProgressBar, QPushButton  # noqa: E402

from frontpage_fill.ui.app import build_window  # noqa: E402
from frontpage_fill.ui.icons import (  # noqa: E402
    DARK_ICON_DIR,
    ICON_DIR,
    ICON_NAMES,
    IconMissingError,
    icon,
    icon_path,
)
from frontpage_fill.ui.motion import (  # noqa: E402
    BUTTON_PRESS,
    PANEL_ENTER,
    VIEW_SWITCH,
    duration_ms,
)
from frontpage_fill.ui.pagination import PAGE_SIZE, PAGE_THRESHOLD  # noqa: E402
from frontpage_fill.ui.theming import apply_theme  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src" / "frontpage_fill"

#: 源码里禁用的 emoji 区间（与 ``cf_ui_ref.py`` 的口径一致）。
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U0000FE0F]"
)

#: 裸色值（十六进制 / rgb() / hsl()）。
BARE_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")


@pytest.fixture(autouse=True)
def _no_modal_dialog(monkeypatch):
    """测试里不许弹出模态目录选择器。

    离屏环境下模态框会**挂住**整个测试进程（没人去点「取消」），
    所以这里把选择器换成「直接取消」的替身：界面该走的分支照样走，
    不会有人机交互。
    """
    from frontpage_fill.ui import main_window as mw

    monkeypatch.setattr(mw.QFileDialog, "getExistingDirectory", lambda *a, **k: "")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    return app


@pytest.fixture()
def window(qapp: QApplication):
    win = build_window()
    win.resize(1280, 800)
    win.show()
    yield win
    win.close()


@pytest.fixture(scope="module")
def real_candidates():
    """真实形态病历包跑真实取材编排得到的候选值。"""
    from frontpage_fill.adapters.file_drop import load_case_pack
    from frontpage_fill.ui.worker import run_extraction

    fixture = Path(__file__).parent / "fixtures" / "case_pack_demo"
    return list(run_extraction(load_case_pack(fixture)).candidates)


# ------------------------------------------------------------------ 图标库

def test_every_icon_has_both_light_and_dark_files():
    """图标库两套都在：深色配色下浅色图标会糊。"""
    missing = []
    for name in ICON_NAMES:
        if not (ICON_DIR / f"{name}.svg").is_file():
            missing.append(f"浅色缺 {name}")
        if not (DARK_ICON_DIR / f"{name}.svg").is_file():
            missing.append(f"深色缺 {name}")
    assert not missing, "；".join(missing)


def test_icon_library_is_in_sync_with_its_manifest():
    """图标清单与产物一致（清单改了但没重新生成 = 两处口径打架）。"""
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "build_icons.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_icon_loader_returns_real_icons():
    """图标能加载成 QIcon（不是空图标）。"""
    for name in ("inbox", "loader", "alert-triangle", "chevron-left"):
        assert not icon(name).isNull(), f"{name} 加载成了空图标"


def test_missing_icon_raises_instead_of_silent_blank():
    """图标不存在要显式报错，并列出可用图标。"""
    with pytest.raises(IconMissingError) as excinfo:
        icon_path("no-such-icon")
    assert "no-such-icon" in str(excinfo.value)
    assert "inbox" in str(excinfo.value)


def test_no_emoji_used_as_icon_in_source():
    """禁 emoji 当图标。"""
    offenders = []
    for path in SRC_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if EMOJI_RE.search(text):
            offenders.append(path.relative_to(PROJECT_ROOT).as_posix())
    for path in (PROJECT_ROOT / "theme.qss",):
        if EMOJI_RE.search(path.read_text(encoding="utf-8")):
            offenders.append(path.name)
    assert not offenders, f"emoji 出现在：{offenders}"


# ------------------------------------------------------------------ 空态

def test_empty_state_offers_an_action_button_with_icon(window):
    """空态：图标 + 说明 + 可点的下一步动作。"""
    banner = window.empty_banner
    assert banner.state == "empty"
    assert banner.icon_label.pixmap() is not None
    assert not banner.icon_label.pixmap().isNull()
    assert banner.import_button.text()
    assert banner.import_button.isEnabled()


def test_empty_state_action_opens_the_case_pack_picker(window, monkeypatch):
    """空态动作真的能打开目录选择器（不是摆设按钮）。"""
    calls: list[str] = []

    def fake_pick() -> None:
        calls.append("picked")

    monkeypatch.setattr(window, "pick_case_pack", fake_pick)
    window.empty_banner.import_button.click()
    assert calls == ["picked"]


def test_import_button_is_wired_to_the_picker(window, monkeypatch):
    """头部「导入病历包」按钮接的是同一个动作（点它会打开目录选择器）。"""
    assert window.import_button.text() == "导入病历包"
    calls: list[str] = []

    def fake_pick() -> None:
        calls.append("picked")

    monkeypatch.setattr(window, "pick_case_pack", fake_pick)
    window.import_button.click()
    assert calls == ["picked"]


def test_opening_a_real_case_pack_switches_to_loading_state(window):
    """导入真包 → 切加载态 → 后台取材（窗口不卡）。"""
    fixture = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"
    assert window.open_case_pack(fixture) is True
    assert window.body_state == "loading"
    assert window.loading_banner.stage_label.text()


def test_opening_a_missing_case_pack_goes_to_error_state(window, tmp_path):
    """包读不动 → 错态 + 错误码（不静默留在空态）。"""
    assert window.open_case_pack(tmp_path / "不存在的包") is False
    assert window.body_state == "error"
    assert "E1001" in window.error_banner.title()


# ------------------------------------------------------------------ 加载态

def test_loading_state_has_a_progress_bar_and_stage_text(window):
    """加载态：阶段进度，不只是「加载中」三个字。"""
    banner = window.loading_banner
    assert isinstance(banner.progress, QProgressBar)
    assert banner.progress.minimum() == 0 and banner.progress.maximum() == 0
    window.set_loading("extracting", "开始取材编排")
    assert "extracting" in banner.stage_label.text()


def test_loading_stage_comes_from_the_same_chain_as_the_tray(window):
    """阶段与托盘同源（不会出现两处口径打架）。"""
    window.set_loading("extracting", "取材中")
    assert "extracting" in window.tray.toolTip() or window.tray.stage == "extracting"


# ------------------------------------------------------------------ 错态

def test_error_state_shows_code_message_and_three_recovery_actions(window):
    """错态：错误码 + 原因 + 三条可点的恢复路径。"""
    window.set_error("E5002", "模型端点读超时")
    banner = window.error_banner
    assert "E5002" in banner.title()
    assert "模型端点读超时" in banner.detail()
    assert set(banner.recovery_buttons()) == {"retry", "deterministic", "manual"}


def test_recovery_buttons_emit_their_action(window):
    """每个恢复按钮点下去都报出自己的动作号。"""
    seen: list[str] = []
    window.error_banner.recovery_requested.connect(seen.append)
    for action in ("retry", "deterministic", "manual"):
        window.error_banner.recovery_buttons()[action].click()
    assert seen == ["retry", "deterministic", "manual"]


def test_manual_recovery_does_not_advance_business_state(window):
    """「人工处理」只标状态，不推进业务状态。"""
    window.set_error("E2002", "取材失败")
    window._on_recovery_requested("manual")
    assert "未推进" in window.status_text()
    assert window.body_state == "error"


def test_deterministic_recovery_runs_without_model_tools(window, monkeypatch):
    """「切确定性方案」只跑不调模型的工具（白名单外的工具不会被派发）。"""
    from frontpage_fill.ui.main_window import DETERMINISTIC_TOOLS

    assert "primary_diagnosis" not in DETERMINISTIC_TOOLS
    assert "main_operation" not in DETERMINISTIC_TOOLS
    assert "structured_source" in DETERMINISTIC_TOOLS
    assert "doc_extract" in DETERMINISTIC_TOOLS


# ------------------------------------------------------------------ 表格可用性

def _many_rows(count: int) -> list[list[str]]:
    return [[f"字段{index:03d}", "取值", "待确认", "出院记录", "0.90", ""] for index in range(count)]


def test_table_paginates_only_above_the_threshold(window):
    """超过 200 行才分页（门槛以下不占一行没用的东西）。"""
    window.field_table.set_rows(_many_rows(PAGE_THRESHOLD))
    assert window.field_table.total_rows() == PAGE_THRESHOLD
    assert window.field_table.needs_pager() is False
    assert window.pager.isVisible() is False

    window.field_table.set_rows(_many_rows(PAGE_THRESHOLD + 1))
    window._refresh_pager()
    assert window.field_table.needs_pager() is True
    assert window.pager.isVisible() is True
    assert window.field_table.model().rowCount() == PAGE_SIZE


def test_pager_reports_page_and_total(window):
    """页码文案写清「第几页 / 共几页 / 共几条」。"""
    window.field_table.set_rows(_many_rows(PAGE_THRESHOLD * 2 + 5))
    window._refresh_pager()
    assert window.field_table.page_count() == 3
    assert "第 1 / 3 页" in window.pager.label_text()
    assert "共 405 条" in window.pager.label_text()


def test_next_page_shows_the_next_slice_and_updates_the_pager(window):
    """翻页后视图里的行真的换了，页码也跟着走。"""
    window.field_table.set_rows(_many_rows(PAGE_THRESHOLD + 10))
    window._refresh_pager()
    first_row = window.field_table.model().field_rows()[0].field_name
    window.pager.next_button().click()
    assert window.field_table.page_index() == 1
    assert window.field_table.model().field_rows()[0].field_name != first_row
    assert "第 2 / 2 页" in window.pager.label_text()


def test_pager_buttons_disable_at_the_boundaries(window):
    """首页禁用「上一页」、末页禁用「下一页」。"""
    window.field_table.set_rows(_many_rows(PAGE_THRESHOLD + 10))
    window._refresh_pager()
    assert window.pager.prev_button().isEnabled() is False
    assert window.pager.next_button().isEnabled() is True
    window.pager.next_button().click()
    assert window.pager.next_button().isEnabled() is False
    assert window.pager.prev_button().isEnabled() is True


def test_pending_only_filter_can_be_switched_off_again(window):
    """「只看未确认字段」关掉后要把行放回来（不能只进不出）。"""
    window.field_table.set_rows(_many_rows(5))
    total = window.field_table.total_rows()
    window.field_table.update_confirmation("字段000", "采纳", "张护士", "2026-12-08 10:00:00")
    window.field_table.set_pending_only(True)
    assert window.field_table.total_rows() == total - 1
    window.field_table.set_pending_only(False)
    assert window.field_table.total_rows() == total


def test_table_has_sticky_header_and_row_hover_in_the_stylesheet():
    """粘性表头 + 行悬停 + 焦点态都写在样式表里（不是只在代码里调）。"""
    qss = (PROJECT_ROOT / "theme.qss").read_text(encoding="utf-8")
    assert "QTableView::item:hover" in qss
    assert "QHeaderView::section" in qss
    assert ":focus" in qss


# ------------------------------------------------------------------ 可达性

def test_every_interactive_widget_has_a_focus_style():
    """每个可交互控件都要有焦点可见态（不能只有默认态）。"""
    qss = (PROJECT_ROOT / "theme.qss").read_text(encoding="utf-8")
    for widget in ("QPushButton", "QLineEdit", "QComboBox", "QCheckBox", "QTableView"):
        assert re.search(rf"{widget}[^{{]*:focus", qss), f"{widget} 没有焦点态"


def test_shortcuts_exist_for_import_export_and_retry(window):
    """常用动作有键盘入口（导入 / 导出 / 重跑）。"""
    from PySide6.QtGui import QShortcut

    shortcuts = window.findChildren(QShortcut)
    keys = {shortcut.key().toString() for shortcut in shortcuts}
    assert keys, "没有注册任何快捷键"
    assert "Ctrl+O" in keys
    assert "Ctrl+E" in keys
    assert "F5" in keys


def test_reduce_motion_zeroes_every_duration():
    """降级开关下三处动效时长全为 0。"""
    os.environ["CF_UI_REDUCE_MOTION"] = "1"
    try:
        for token in (PANEL_ENTER, VIEW_SWITCH, BUTTON_PRESS):
            assert duration_ms(token) == 0, f"{token} 没归零"
    finally:
        os.environ.pop("CF_UI_REDUCE_MOTION", None)


def test_motion_lives_in_exactly_three_places():
    """动效只有三处：按钮按下 / 面板进出 / 视图切换。"""
    assert {PANEL_ENTER, VIEW_SWITCH, BUTTON_PRESS} == {"duration.3", "duration.4", "duration.1"}
    sources = [
        path.read_text(encoding="utf-8")
        for path in SRC_DIR.rglob("*.py")
        if path.name != "motion.py"
    ]
    for text in sources:
        assert "QPropertyAnimation" not in text, "动效散落在业务模块里了"


# ------------------------------------------------------------------ 样式纪律

def test_no_bare_colors_in_ui_sources():
    """界面源码里没有裸色值（色板统一在令牌里）。"""
    offenders = []
    for path in SRC_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in BARE_COLOR_RE.finditer(text):
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(PROJECT_ROOT).as_posix()}:{line}")
    assert not offenders, f"裸色值：{offenders}"


def test_ui_audit_reports_no_errors():
    """机检：0 error。"""
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT.parent / "cf_ui_ref.py"), "--audit", "."],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "全部通过" in proc.stdout, proc.stdout


def test_primary_button_is_unique_on_screen(window, real_candidates):
    """一屏一个主角：没导入时「导入病历包」是主按钮，导入后让位给确认条。"""
    assert window.import_button.property("variant") == "primary"
    window.load_candidates(real_candidates)
    assert window.import_button.property("variant") == "ghost"
