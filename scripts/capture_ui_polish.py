#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 44 的实测截图（真实渲染，不是设计稿）。

与 ``scripts/capture_ui_states.py`` 同一路子：走产品界面完全相同的注入路径
（``apply_theme(app)`` → ``setStyleSheet`` → 真实控件渲染 → ``grab()``）。

产出（docs/screenshots/）：

* ``polish-01-empty-action.png`` 空态：图标 + 说明 + 可点的「导入病历包…」
* ``polish-02-loading-progress.png`` 加载态：阶段进度条 + 阶段文案
* ``polish-03-error-recovery.png`` 错态：错误码 + 三条可点的恢复路径
* ``polish-04-ready-table.png`` 满数据：真实候选入表 + 粘性表头 + 行悬停
* ``polish-05-pagination.png`` 分页：候选超过 200 行时的分页条

分页那张是真的塞了 205 行候选进去（不是画一个假的分页条）。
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

    # 1) 空态：图标 + 说明 + 可点的下一步动作
    empty = build_window()
    empty.resize(1280, 800)
    empty.show()
    capture(empty, OUT_DIR / "polish-01-empty-action.png")
    empty.close()

    # 2) 加载态：阶段进度条
    loading = build_window()
    loading.resize(1280, 800)
    loading.show()
    loading.set_loading("extracting", "开始取材编排：结构化来源、文书抽取、ICD 字典映射")
    capture(loading, OUT_DIR / "polish-02-loading-progress.png")
    loading.close()

    # 3) 错态：错误码 + 三条可点的恢复路径
    error = build_window()
    error.resize(1280, 800)
    error.show()
    error.set_error("E5002", "模型端点读超时：主要诊断候选未产出，已取到的候选不受影响")
    capture(error, OUT_DIR / "polish-03-error-recovery.png")
    error.close()

    # 4) 满数据：真实候选入表
    outcome = run_extraction(package)
    print(f"真实候选 {len(outcome.candidates)} 条，来自 {FIXTURE_DIR.name}")
    ready = build_window()
    ready.resize(1280, 800)
    ready.load_candidates(outcome.candidates, package=package, trace=outcome.trace)
    ready.set_stage("candidates_ready", f"住院号 {package.inpatient_no} · 病案号 {package.case_no}")
    ready.show()
    capture(ready, OUT_DIR / "polish-04-ready-table.png")
    ready.close()

    # 5) 分页：塞 205 行候选，分页条露出来
    paged = build_window()
    paged.resize(1280, 800)
    rows = [
        [f"字段{index:03d}", "取值", "待确认", "出院记录", "0.90", ""]
        for index in range(205)
    ]
    paged.set_field_rows(rows)
    paged.show()
    print(
        f"分页：总行数 {paged.field_table.total_rows()} · "
        f"页数 {paged.field_table.page_count()} · "
        f"分页条可见 {paged.pager.isVisible()}"
    )
    capture(paged, OUT_DIR / "polish-05-pagination.png")
    paged.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
