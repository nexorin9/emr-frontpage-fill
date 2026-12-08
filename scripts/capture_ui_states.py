#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 43 接线后的实测截图（真实渲染，不是设计稿）。

与 ``scripts/capture_confirm_wiring.py`` 同一路子：走产品界面完全相同的注入路径
（``apply_theme(app)`` → ``setStyleSheet`` → 真实控件渲染 → ``grab()``），
数据来自**真实形态住院病历包**（``tests/fixtures/case_pack_demo``）跑真实
取材编排得到的候选值，不是手写的样例行。

产出（docs/screenshots/）：

* ``states-01-empty-no-case-pack.png`` 空态：未导入病历包，给下一步动作
* ``states-02-loading-extracting.png`` 加载态：取材在后台线程池里跑，给阶段进度
* ``states-03-error-model-unreachable.png`` 错态：错误码 + 三条恢复路径
* ``states-04-ready-candidates-1280x800.png`` 满数据：真实候选入表
* ``states-05-tray-pending-ack.png`` 待重投：托盘亮起提醒（托盘内部状态 + 提示气泡文案）
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402
from frontpage_fill.ui.worker import run_extraction  # noqa: E402

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"


def capture(widget, path: Path) -> None:
    QApplication.processEvents()
    widget.repaint()
    QApplication.processEvents()
    path.parent.mkdir(parents=True, exist_ok=True)
    pixmap = widget.grab()
    pixmap.save(str(path))
    print(f"已保存：{path.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")


def main() -> int:
    create_application([])
    package = load_case_pack(FIXTURE_DIR)

    # 1) 空态：还没导入病历包
    empty = build_window()
    empty.resize(1280, 800)
    empty.show()
    capture(empty, OUT_DIR / "states-01-empty-no-case-pack.png")
    empty.close()

    # 2) 加载态：后台取材在跑
    loading = build_window()
    loading.resize(1280, 800)
    loading.show()
    loading.set_loading("extracting", "开始取材编排：结构化来源、文书抽取、ICD 字典映射")
    capture(loading, OUT_DIR / "states-02-loading-extracting.png")
    loading.close()

    # 3) 错态：模型不可达降级提示（错误码 + 恢复路径）
    error = build_window()
    error.resize(1280, 800)
    error.show()
    error.set_error("E5002", "模型端点读超时：主要诊断候选未产出，已取到的候选不受影响")
    capture(error, OUT_DIR / "states-03-error-model-unreachable.png")
    error.close()

    # 4) 满数据：真实候选入表
    outcome = run_extraction(package)
    print(f"真实候选 {len(outcome.candidates)} 条，来自 {FIXTURE_DIR.name}")
    ready = build_window()
    ready.resize(1280, 800)
    ready.load_candidates(outcome.candidates, package=package, trace=outcome.trace)
    ready.set_stage("candidates_ready", f"住院号 {package.inpatient_no} · 病案号 {package.case_no}")
    model = ready.field_table.model()
    ready.field_table.setCurrentIndex(model.index(0, 0))
    ready.field_table.selectRow(0)
    ready.show()
    capture(ready, OUT_DIR / "states-04-ready-candidates-1280x800.png")
    ready.close()

    # 5) 待重投：托盘亮起（托盘图标本身由系统绘制，这里留内部状态与气泡文案）
    tray_window = build_window()
    tray_window.resize(1280, 800)
    tray_window.show()
    tray_window.notify_pending_ack(package.inpatient_no, "提交超时，平台回执未到")
    print(
        "托盘状态："
        f"alert={tray_window.tray.alert} "
        f"stage={tray_window.tray.stage} "
        f"tip={tray_window.tray.toolTip()}"
    )
    capture(tray_window, OUT_DIR / "states-05-tray-pending-ack.png")
    tray_window.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
