#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 13 接线后的实测截图（真实渲染，不是设计稿）。

与 ``scripts/capture_skeleton.py`` 同一路子：走产品界面完全相同的注入路径
（``apply_theme(app)`` → ``setStyleSheet`` → 真实控件渲染 → ``grab()``），
数据来自**真实形态住院病历包**（``tests/fixtures/case_pack_demo``）跑一遍
取材编排得到的候选值，不是手写的样例行。

产出（docs/screenshots/）：

* ``confirm-01-main-candidates-1280x800.png`` 主屏满数据：真实候选入表，
  选中一行后右侧给出出处，底部是三选一确认条
* ``confirm-02-source-viewer-highlight.png`` 回跳原文：全文里高亮锚定句
* ``confirm-03-main-1024x768.png`` 1024 宽一档：确认条加入后三栏不塌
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
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator  # noqa: E402
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"


def real_candidates():
    """跑一遍真实取材编排，拿到带出处的候选值。"""
    package = load_case_pack(FIXTURE_DIR)
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    state = orchestrator.run(package)
    return package, state.candidates


def capture(window, path: Path) -> None:
    app = QApplication.instance()
    app.processEvents()
    window.repaint()
    app.processEvents()
    path.parent.mkdir(parents=True, exist_ok=True)
    pixmap = window.grab()
    pixmap.save(str(path))
    print(f"已保存：{path.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")


def main() -> int:
    app = create_application([])
    package, candidates = real_candidates()
    print(f"真实候选 {len(candidates)} 条，来自 {FIXTURE_DIR.name}")

    # 1) 主屏满数据（1280 宽）：表格接真候选 + 右侧出处 + 底部确认条
    window = build_window()
    window.resize(1280, 800)
    window.load_candidates(candidates, package=package)
    window.set_cases(
        [
            f"住院号 {package.inpatient_no} · 待确认",
            "住院号 <示例2> · 待编码",
        ]
    )
    window.set_stage("candidates_ready", f"住院号 {package.inpatient_no} · 病案号 {package.case_no}")
    model = window.field_table.model()
    window.field_table.setCurrentIndex(model.index(0, 0))
    window.field_table.selectRow(0)
    app.processEvents()
    window.show()
    capture(window, OUT_DIR / "confirm-01-main-candidates-1280x800.png")

    # 2) 回跳原文：全文 + 锚定句高亮
    panel = window.evidence_panel
    panel._jump_button.click()
    app.processEvents()
    viewer = panel.viewer
    if viewer is not None:
        capture(viewer, OUT_DIR / "confirm-02-source-viewer-highlight.png")
        viewer.close()
    window.close()

    # 3) 1024 宽一档：确认条加入后三栏不塌
    narrow = build_window()
    narrow.resize(1024, 768)
    narrow.load_candidates(candidates, package=package)
    narrow.set_stage("candidates_ready", f"住院号 {package.inpatient_no} · 病案号 {package.case_no}")
    narrow_model = narrow.field_table.model()
    narrow.field_table.setCurrentIndex(narrow_model.index(0, 0))
    narrow.field_table.selectRow(0)
    narrow.show()
    capture(narrow, OUT_DIR / "confirm-03-main-1024x768.png")
    narrow.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
