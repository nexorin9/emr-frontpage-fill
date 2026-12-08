#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出处回放实测截图。

与 ``scripts/capture_skeleton.py`` 同一路子：走产品界面完全相同的注入路径
（``create_application`` → ``apply_theme`` → 真实控件渲染 → ``grab()``），
截出来的是**真实渲染结果**，不是设计稿。

数据取自真实形态样例病历包（``tests/fixtures/case_pack_demo``）跑出来的
**真实候选**，不是手写的样例行。

产出（docs/screenshots/）：

* ``anchor-01-panel-replay-path-1280x800.png`` 选中「主要诊断」后的出处面板：
  出处文书 / 行号 / 字符区间 / 原文句 + 「字段 → 出处 → 原文句」两步回放路径
* ``anchor-02-source-viewer-highlight.png`` 点「回跳原文」后的原文窗口：
  锚定句高亮
* ``anchor-03-anchor-drift-notice.png`` 原文被改写后的原文窗口：
  顶部明说「锚点校验失败」，区间保持原样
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
from frontpage_fill.models import Document, Evidence  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402
from frontpage_fill.ui.source_viewer import SourceViewerDialog  # noqa: E402

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"
FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"


def capture(widget, path: Path) -> None:
    app = QApplication.instance()
    app.processEvents()
    widget.repaint()
    app.processEvents()
    path.parent.mkdir(parents=True, exist_ok=True)
    pixmap = widget.grab()
    pixmap.save(str(path))
    print(f"已保存：{path.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")


def main() -> int:
    app = create_application([])

    package = load_case_pack(FIXTURE)
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    candidates = orchestrator.run(package).candidates
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None

    # 1) 主屏：选中「主要诊断」，右栏给出处与两步回放路径
    window = build_window()
    window.resize(1280, 800)
    window.set_cases([f"住院号 {package.inpatient_no} · 待编码"])
    window.load_candidates(candidates, package=package)
    window.set_coverage(4, 44)
    window.set_stage(
        "candidates_ready",
        f"住院号 {package.inpatient_no} · 病案号 {package.case_no} · 提交版本 v1",
    )
    window.show()
    model = window.field_table.model()
    row_index = next(
        index for index, row in enumerate(model.field_rows()) if row.candidate is not None
    )
    window.field_table.setCurrentIndex(model.index(row_index, 0))
    window.field_table.selectRow(row_index)
    app.processEvents()
    capture(window, OUT_DIR / "anchor-01-panel-replay-path-1280x800.png")

    # 2) 回跳原文：原文窗口高亮锚定句
    panel = window.evidence_panel
    panel._jump_button.click()
    viewer = panel.viewer
    assert viewer is not None
    viewer.show()
    app.processEvents()
    capture(viewer, OUT_DIR / "anchor-02-source-viewer-highlight.png")
    viewer.close()
    window.close()

    # 3) 锚点漂移：原文被改写后，窗口顶部明说校验失败，区间保持原样
    document = package.document_by_type(evidence.doc_type)
    assert document is not None
    tampered = Document(
        doc_type=document.doc_type,
        doc_id=document.doc_id,
        text=document.text.replace(evidence.quote, "急性化脓性阑尾炎（未穿孔）"),
        encoding=document.encoding,
    )
    drift_viewer = SourceViewerDialog(tampered, evidence)
    drift_viewer.show()
    app.processEvents()
    capture(drift_viewer, OUT_DIR / "anchor-03-anchor-drift-notice.png")
    drift_viewer.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
