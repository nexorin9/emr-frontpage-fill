#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 31 的实测截图：字段三态在编排 / 界面 / 审计 / 提交体四处一致。

走产品界面完全相同的注入路径（``create_application`` → ``apply_theme`` →
真实控件渲染 → ``grab()``），数据来自**真实形态住院病历包**
（``tests/fixtures/case_pack_demo``）跑真实取材工具得到的三态：

* **取到值 filled** —— 出院记录 / 结构化导出表两路都取到的真实候选；
* **来源中确无 absent** —— 对同一份病历包跑真实 ``doc_extract`` 工具，
  取包里根本没有的「手术记录」文书里的「手术日期」要素
  （本包的手术信息写在出院记录里，没有独立的手术记录文书，工具如实报 absent）；
* **取材失败 failed** —— 对同一份病历包跑真实 ``structured_source`` 工具取
  住院登记：本包的结构化导出表**真的**没有「入院时间 / 出院时间」两列
  （住院登记分组只给了住院号与病案号），工具如实报 E1003 整源失败。

产出（docs/screenshots/）：

* ``tristate-01-three-states-1280x800.png`` 主屏：三态同屏 + 失败栏选中，
  右侧出处面板给出「取材失败」与下一步动作，状态栏给出统一口径的统计
* ``tristate-02-three-states-1024x768.png`` 1024 宽一档：三栏不塌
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
from frontpage_fill.agent.orchestrator import (  # noqa: E402
    DeterministicPlanner,
    ExtractionOrchestrator,
)
from frontpage_fill.agent.registry import build_default_registry  # noqa: E402
from frontpage_fill.confirm import ConfirmationChoice  # noqa: E402
from frontpage_fill.ui.app import build_window, create_application  # noqa: E402

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"


def real_candidates():
    """跑真实工具，凑出 filled / absent / failed 三态（都是真跑出来的）。"""
    package = load_case_pack(FIXTURE_DIR)

    # 1) filled：出院记录 + 结构化导出表两路取到的真实候选
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    candidates = list(orchestrator.run(package).candidates)

    # 2) absent：本包没有独立的「手术记录」文书（手术信息写在出院记录里），
    #    工具如实报「来源中确无」，编排层把该栏落成 absent
    absent_orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["手术日期"],
        planner=DeterministicPlanner(
            {"手术日期": [("doc_extract", {"doc_type": "手术记录", "field_name": "手术日期"})]}
        ),
    )
    candidates.extend(absent_orchestrator.run(package).candidates)

    # 3) failed：本包的结构化导出表真的没有「入院时间 / 出院时间」两列，
    #    住院登记来源整源失败（E1003），该栏落 failed（不是 absent）
    failed_orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["入院时间"],
        planner=DeterministicPlanner(
            {"入院时间": [("structured_source", {"kind": "registration"})]}
        ),
    )
    candidates.extend(failed_orchestrator.run(package, strict=False).candidates)

    return package, candidates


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

    # 1) 主屏：三态同屏；确认一栏（覆盖率按取到值计），选中失败栏看下一步动作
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
    window.confirmation_gate.confirm("主要诊断", ConfirmationChoice.ADOPT, confirmed_by="李编码员")
    window.field_table.update_confirmation("主要诊断", "采纳", "李编码员", "2026-12-08 10:20:00")
    window._refresh_stats()

    failed_row = next(
        (index for index, row in enumerate(model.field_rows()) if row.status == "failed"), None
    )
    if failed_row is not None:
        window.field_table.setCurrentIndex(model.index(failed_row, 0))
        window.field_table.selectRow(failed_row)
    app.processEvents()
    window.show()
    capture(window, OUT_DIR / "tristate-01-three-states-1280x800.png")
    window.close()

    # 2) 1024 宽一档：三栏不塌
    narrow = build_window()
    narrow.resize(1024, 768)
    narrow.load_candidates(candidates, package=package)
    narrow.set_stage("candidates_ready", f"住院号 {package.inpatient_no} · 病案号 {package.case_no}")
    narrow_model = narrow.field_table.model()
    narrow_failed = next(
        (index for index, row in enumerate(narrow_model.field_rows()) if row.status == "failed"), None
    )
    if narrow_failed is not None:
        narrow.field_table.setCurrentIndex(narrow_model.index(narrow_failed, 0))
        narrow.field_table.selectRow(narrow_failed)
    narrow.show()
    capture(narrow, OUT_DIR / "tristate-02-three-states-1024x768.png")
    narrow.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
