#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主屏骨架实测截图。

与 ``scripts/capture_theme_specimen.py`` 同一路子：走产品界面完全相同的注入路径
（``apply_theme(app)`` → ``setStyleSheet`` → 真实控件渲染 → ``grab()``），
截出来的是**真实渲染结果**，不是设计稿。

产出（docs/screenshots/）：

* ``skeleton-01-main-empty-1024x768.png`` 真实起界面（未导入病历包，空态），1024 宽
* ``skeleton-02-main-table-skeleton.png`` 字段表格骨架样例行（结构核验用）

第二张里的行是**骨架样例**，用于核验粘性表头、行悬停、数值等宽与出处面板版式；
它不是产品数据，正式的主屏满数据截图在任务 47 采集。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.models import Evidence  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"

# 骨架样例行（仅用于结构核验，不是产品数据）
SKELETON_ROWS = [
    ["主要诊断", "急性化脓性阑尾炎（穿孔性）", "待确认", "出院记录", "0.94"],
    ["其他诊断", "低钾血症", "待确认", "出院记录", "0.81"],
    ["手术操作", "阑尾切除术", "待确认", "手术记录", "0.91"],
    ["离院方式", "医嘱离院", "来源中确无", "出院记录", "-"],
    ["入院病情", "入院前已有", "经验推断", "入院记录", "0.72"],
]

SKELETON_EVIDENCE = Evidence(
    doc_type="出院记录",
    doc_id="DOC-0001",
    line_no=25,
    char_start=472,
    char_end=485,
    quote="急性化脓性阑尾炎（穿孔性）",
)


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

    # 1) 真实起界面：未导入病历包，1024 宽（窄屏不塌版核验）
    empty = build_window()
    empty.resize(1024, 768)
    empty.show()
    capture(empty, OUT_DIR / "skeleton-01-main-empty-1024x768.png")
    empty.close()

    # 2) 字段表格骨架样例行：核验粘性表头、行悬停、数值等宽与出处面板版式
    filled = build_window()
    filled.resize(1280, 800)
    filled.set_cases(["住院号 <示例1> · 待编码", "住院号 <示例2> · 待编码", "住院号 <示例3> · 已确认"])
    filled.set_field_rows(SKELETON_ROWS)
    filled.evidence_panel.set_evidence(SKELETON_EVIDENCE)
    filled.set_coverage(len(SKELETON_ROWS), 44)
    filled.set_stage("candidates_ready", "住院号 <示例> · 病案号 <示例> · 提交版本 v1")
    filled.show()
    capture(filled, OUT_DIR / "skeleton-02-main-table-skeleton.png")
    filled.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
