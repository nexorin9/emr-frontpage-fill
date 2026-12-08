#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 47：发布态实测截图（真实渲染，不是设计稿）。

与 ``scripts/capture_ui_states.py`` / ``capture_ui_polish.py`` 同一路子：走产品
界面**完全相同**的注入路径（``create_application`` → ``apply_theme`` →
``setStyleSheet`` → 真实控件渲染 → ``grab()``），数据来自**真实形态住院病历包**
（``tests/fixtures/case_pack_demo``）跑真实取材编排得到的候选值，
不是手写的样例行、也不是设计稿。

产出（docs/screenshots/）：

* ``release-01-ready-candidates-1280x800.png``  满数据：真实候选入表
* ``release-02-empty-no-case-pack.png``      空态：未导入病历包 + 下一步动作
* ``release-03-loading-extracting.png``      加载态：取材在后台线程池里真跑着
* ``release-04-error-model-unreachable.png``  错态：模型端点真不可达
* ``release-05-ready-candidates-1024x768.png`` 1024 宽一档：三栏不塌
* ``release-06-submit-ready-confirmed.png``  提交就绪：逐栏确认后「提交首页」可用

两处「怎么保证它是真的」：

1. **加载态**：截图前断言 ``window.controller.busy is True`` —— 取材线程**当时
   还在跑**。为了让镜头对得上「取材中」这一瞬，给真实工具加了 1.2 秒延迟
   （工具逻辑一行没改，延迟只让这一趟跑得久一点），窗口因此真的停在加载态，
   而不是画一根假的进度条。
2. **错态**：错误码与原因**取自真实降级事件** —— 把模型端点指向一个没人监听的
   端口（真连接被拒），真跑一次模型取材，拿到真实的 ``E5002`` 与真实原因，
   再喂给界面的错态横幅（界面自己也是这么被驱动的：``_on_extraction_err`` →
   ``set_error(code, message)``）。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.confirm import ConfirmationChoice  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402
from frontpage_fill.ui.confirm_bar import ConfirmRequest  # noqa: E402

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"

#: 加载态那张给真实工具加的延迟（秒）—— 只为让镜头对得上「取材中」。
SLOW_TOOL_SECONDS = 1.2


def capture(widget, path: Path) -> None:
    """抓一张真实渲染的界面图。"""
    QApplication.processEvents()
    widget.repaint()
    QApplication.processEvents()
    path.parent.mkdir(parents=True, exist_ok=True)
    pixmap = widget.grab()
    pixmap.save(str(path))
    print(f"已保存：{path.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")


def pump_until(predicate, timeout: float = 30.0) -> bool:
    """泵事件循环直到 ``predicate`` 为真（超时返回 False）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return False


def slow_down_real_tool() -> None:
    """给默认取材计划里的一个**真实**工具加延迟，让加载态能被拍到。

    做法是替换 ``ui.worker`` 里那个 ``build_default_registry`` 的返回值，
    在返回前把 ``structured_source`` 这个真实工具的 ``run`` 包一层 sleep ——
    工具逻辑一行没改，只是这一趟跑得久一点。界面因此真的停在「取材中」。
    """
    from frontpage_fill.agent import registry as registry_module
    from frontpage_fill.ui import worker as worker_module

    original = worker_module.build_default_registry

    def patched(*args, **kwargs):
        reg = original(*args, **kwargs)
        tool = reg.get("structured_source")
        real_run = tool.run

        def slow_run(args_obj, case):
            time.sleep(SLOW_TOOL_SECONDS)
            return real_run(args_obj, case)

        tool.run = slow_run
        return reg

    worker_module.build_default_registry = patched
    # 编排层自己也可能直接建注册表，两处都换掉，免得慢不住。
    registry_module.build_default_registry = patched


def capture_ready(width: int, height: int, path: Path) -> None:
    """满数据：走真实路径导入病历包 → 后台取材 → 候选入表。"""
    window = build_window()
    window.resize(width, height)
    window.show()
    opened = window.open_case_pack(FIXTURE_DIR)
    if not opened:
        raise SystemExit(f"病历包导入失败：{FIXTURE_DIR}")
    finished = pump_until(lambda: not window.controller.busy)
    if not finished:
        raise SystemExit("取材超时，未能等到候选入表")
    pump_until(lambda: window.body_state == "ready", timeout=10.0)
    candidates = window.field_table.total_rows()
    print(
        f"满数据：body_state={window.body_state} 入表 {candidates} 行 · "
        f"阶段={window.status_text()}"
    )
    capture(window, path)
    window.close()


def capture_empty(path: Path) -> None:
    """空态：还没导入病历包，给下一步动作。"""
    window = build_window()
    window.resize(1280, 800)
    window.show()
    print(f"空态：body_state={window.body_state} 导入按钮可用={window.import_button.isEnabled()}")
    capture(window, path)
    window.close()


def capture_loading(path: Path) -> None:
    """加载态：取材在后台线程池里真跑着（截图前断言 busy）。"""
    window = build_window()
    window.resize(1280, 800)
    window.show()
    window.open_case_pack(FIXTURE_DIR)
    if not pump_until(lambda: window.body_state == "loading", timeout=5.0):
        raise SystemExit("没能进入加载态")
    # 让编排推进到 extracting 阶段再拍：横幅、状态栏、托盘三处同一口径。
    pump_until(lambda: "extracting" in window.loading_banner.stage_label.text(), timeout=5.0)
    busy = window.controller.busy
    print(
        f"加载态：busy={busy} · 阶段文案={window.loading_banner.stage_label.text()} · "
        f"状态栏={window.status_text()}"
    )
    if not busy:
        raise SystemExit("取材线程已结束，抓到的不是加载态")
    capture(window, path)
    window.close()
    # 等这一趟真的跑完，避免后台线程在退出时还活着。
    window.controller.wait(10000)


def capture_error(path: Path) -> None:
    """错态：模型端点真不可达 —— 错误码与原因取自真实降级事件。"""
    # 指一个没人监听的端口：真连接被拒（不是把错误码写死）。
    os.environ["CF_MODEL_BASE_URL"] = "http://127.0.0.1:9/v1"
    os.environ["CF_MODEL_API_KEY"] = "release-screenshot-local"
    os.environ["CF_MODEL_NAME"] = "release-screenshot-unreachable"

    from frontpage_fill.cli import _resolve_model_gateway
    from frontpage_fill.degrade import ModelBackedExtraction, build_model_jobs

    package = load_case_pack(FIXTURE_DIR)
    gateway = _resolve_model_gateway()
    jobs = build_model_jobs(gateway=gateway, pending=None)
    outcome = ModelBackedExtraction(gateway=gateway).run(package, jobs=jobs)
    if not outcome.degraded or not outcome.events:
        raise SystemExit("模型不可达没有产生降级事件，截图会变成假错态")
    event = outcome.events[0]
    print(
        f"真实降级事件：{event.field_name} · {event.error_code} · {event.reason[:60]} · "
        f"下一步={event.next_action}"
    )

    window = build_window()
    window.resize(1280, 800)
    window.show()
    # 界面自己也是这么被驱动的：_on_extraction_err → set_error(code, message)
    window.set_error(
        event.error_code,
        f"{event.field_name}：{event.reason}",
        detail=f"下一步：{event.next_action}（本单状态未推进）",
    )
    print(
        f"错态：body_state={window.body_state} 错误码={event.error_code} "
        f"恢复路径按钮={[b.text() for b in window.error_banner.action_buttons()]}"
    )
    capture(window, path)
    window.close()


def capture_submit_ready(path: Path) -> None:
    """提交就绪态：四栏都逐条确认过，「提交首页」按钮可用。

    走的是界面自己的确认入口（``_on_confirm_request``），不是直接改台账 ——
    因此这张图拍到的就是编码员真的点完四栏之后的样子。截图前**断言按钮已可用**，
    否则这张图会是一张「按钮还是灰的」假证据。
    """
    window = build_window()
    window.resize(1280, 800)
    window.show()
    if not window.open_case_pack(FIXTURE_DIR):
        raise SystemExit(f"病历包导入失败：{FIXTURE_DIR}")
    if not pump_until(lambda: not window.controller.busy):
        raise SystemExit("取材超时，未能等到候选入表")
    pump_until(lambda: window.body_state == "ready", timeout=10.0)

    window._confirm_bar.set_operator("李编码员")
    for name in ("主要诊断", "其他诊断", "主要手术", "离院方式"):
        window._on_confirm_request(
            ConfirmRequest(
                field_name=name,
                choice=ConfirmationChoice.ADOPT,
                confirmed_by="李编码员",
            )
        )
    QApplication.processEvents()
    if not window.submit_button.isEnabled():
        raise SystemExit(f"确认齐备后「提交首页」仍不可用：{window.submit_button.toolTip()}")
    print(
        f"提交就绪：按钮可用={window.submit_button.isEnabled()} · "
        f"提示={window.submit_button.toolTip()}"
    )
    capture(window, path)
    window.close()


def main() -> int:
    create_application([])
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    slow_down_real_tool()

    capture_empty(OUT_DIR / "release-02-empty-no-case-pack.png")
    capture_loading(OUT_DIR / "release-03-loading-extracting.png")
    capture_ready(1280, 800, OUT_DIR / "release-01-ready-candidates-1280x800.png")
    capture_ready(1024, 768, OUT_DIR / "release-05-ready-candidates-1024x768.png")
    capture_submit_ready(OUT_DIR / "release-06-submit-ready-confirmed.png")
    capture_error(OUT_DIR / "release-04-error-model-unreachable.png")

    print("发布态截图采集完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
