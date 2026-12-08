#!/usr/bin/env python3
"""跑一致性 conformance 与失败路径矩阵，把结果写进 ``reports/adapter-conformance.md。

报告里的每个数字都是**这次真跑出来的**：脚本复用测试用的同一批执行器
（``tests/conformance_support.py`` / ``tests/test_failure_matrix.py``），不另写一遍
「看起来应该是这样」的结论。

用法::

    python3 scripts/write_conformance_report.py            # 写 reports/adapter-conformance.md
    python3 scripts/write_conformance_report.py --out 路径  # 写到别处
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
TESTS = ROOT / "tests"
for path in (str(SRC), str(TESTS)):
    if path not in sys.path:
        sys.path.insert(0, path)

from conformance_support import (  # noqa: E402
    STRUCTURED_KEYS,
    collect_three_routes,
    expected_view,
    project,
    structure_signature,
)
from test_failure_matrix import FAILURE_CASES, RUNNERS  # noqa: E402

DEFAULT_OUT = ROOT / "reports" / "adapter-conformance.md"


def _yes(flag: bool) -> str:
    return "通过" if flag else "**未通过**"


def run_conformance(workdir: Path) -> dict[str, Any]:
    """跑一致性检查，返回可写报告的观测结果。"""
    packages = collect_three_routes(workdir / "routes")
    views = {name: project(pkg) for name, pkg in packages.items()}
    signatures = {name: structure_signature(pkg) for name, pkg in packages.items()}

    structured_equal = all(
        views["file_drop"][key] == views["his_view"][key] for key in STRUCTURED_KEYS
    )
    baseline_equal = all(
        views[route] == expected_view(route) for route in ("file_drop", "his_view", "report_api")
    )
    documents_equal = views["file_drop"]["documents"] == views["report_api"]["documents"]
    structure_equal = (
        signatures["file_drop"]["package_fields"]
        == signatures["his_view"]["package_fields"]
        == signatures["report_api"]["package_fields"]
    )
    element_fields_equal = (
        signatures["file_drop"]["table_fields"] == signatures["his_view"]["table_fields"]
        and signatures["file_drop"]["document_fields"]
        == signatures["report_api"]["document_fields"]
        and signatures["file_drop"]["source_result_fields"]
        == signatures["his_view"]["source_result_fields"]
        == signatures["report_api"]["source_result_fields"]
    )
    return {
        "views": views,
        "signatures": signatures,
        "structured_equal": structured_equal,
        "baseline_equal": baseline_equal,
        "documents_equal": documents_equal,
        "structure_equal": structure_equal,
        "element_fields_equal": element_fields_equal,
        "counts": {
            "结构化来源行数": len(views["file_drop"]["diagnoses"])
            + len(views["file_drop"]["operations"])
            + len(views["file_drop"]["orders"]),
            "文书数": len(views["file_drop"]["documents"]),
            "报告数": len(views["report_api"]["reports"]),
        },
    }


def run_failure_matrix(workdir: Path) -> list[dict[str, Any]]:
    """跑八类失败，返回逐条观测结果。"""
    rows: list[dict[str, Any]] = []
    for case in FAILURE_CASES:
        case_id = case["case_id"]
        observation = RUNNERS[case_id](workdir / case_id)
        rows.append({**case, "观测": observation})
    return rows


def render(conformance: dict[str, Any], failures: list[dict[str, Any]]) -> str:
    views = conformance["views"]
    lines: list[str] = []
    add = lines.append

    add("# 取数适配层一致性报告（三形态 conformance + 失败路径矩阵）")
    add("")
    add(
        "> 本报告由 `python3 scripts/write_conformance_report.py` **实跑生成**："
        "一致性部分真取三路数据逐字段比，失败部分真触发八类现场并记录实际错误码。"
    )
    add("")

    add("## 一、取数形态一致性结论")
    add("")
    add("| 检查项 | 结论 | 说明 |")
    add("|------|------|------|")
    add(
        f"| 同一内部结构（顶层字段名） | {_yes(conformance['structure_equal'])} | "
        "三路产出的 `CasePackage` 顶层字段名完全一致 |"
    )
    add(
        f"| 同类元素字段名一致 | {_yes(conformance['element_fields_equal'])} | "
        "结构化来源（文件投递 vs HIS 视图）、自由文书（文件投递 vs 报告接口）、"
        "来源结果（三路）字段名分别一致 |"
    )
    add(
        f"| 结构化内容逐字段相等 | {_yes(conformance['structured_equal'])} | "
        "住院登记 / 出院诊断 / 手术操作 / 医嘱执行四类来源，文件投递与 HIS 只读视图两路相等 |"
    )
    add(
        f"| 报告正文逐字段相等 | {_yes(conformance['documents_equal'])} | "
        "三份报告文书（病理 / 检验 / 影像）逐字相等 |"
    )
    add(
        f"| 与手写基准相等 | {_yes(conformance['baseline_equal'])} | "
        "每路内容与手写基准逐字段相等（基准不是实现自己算出来的） |"
    )
    add("")
    add("### 三路取到的内容")
    add("")
    add("| 取数形态 | 住院登记 | 出院诊断 | 手术操作 | 医嘱执行 | 报告正文 |")
    add("|------|------|------|------|------|------|")
    for route, label in (
        ("file_drop", "EMR 病历包文件投递"),
        ("his_view", "HIS 只读视图"),
        ("report_api", "LIS·PACS 报告接口"),
    ):
        view = views[route]
        filled_registration = sum(1 for value in view["registration"].values() if value)
        add(
            f"| {label} | {filled_registration} 项 | "
            f"{len(view['diagnoses'])} 条 | {len(view['operations'])} 条 | "
            f"{len(view['orders'])} 条 | {len(view['documents'])} 份 |"
        )
    add("")
    add(
        "> **说清楚比的是什么**：HIS 只读视图这一路不承载自由文书，报告接口这一路不承载"
        "结构化来源 —— 这是两种形态的分工，不是缺陷。本报告主张的是"
        "**同一内部结构 + 同一病例的同一份业务内容**，不是「三路内容完全相同」。"
    )
    add("")

    add("## 二、失败路径矩阵（八类现场）")
    add("")
    add("| 编号 | 形态 | 现场 | 期望错误码 | 实测错误码 | 影响面 | 结论 |")
    add("|------|------|------|------|------|------|------|")
    for row in failures:
        observation = row["观测"]
        actual = observation["error_code"] or "（无错误码）"
        if row["case_id"] == "F8":
            passed = observation["others_intact"]
        else:
            passed = (
                observation["error_code"] == row["错误码"]
                and observation["half_rows"] == 0
                and observation["silent"] is False
                and observation["others_intact"] is True
            )
        add(
            f"| {row['case_id']} | {row['形态']} | {row['现场']} | {row['错误码']} | "
            f"{actual} | {observation['scope']} | {_yes(passed)} |"
        )
    add("")
    add("### 逐条断言要点")
    add("")
    for row in failures:
        observation = row["观测"]
        add(f"- **{row['case_id']}（{row['形态']} · {row['现场']}）** —— {row['断言要点']}")
        if observation["detail"]:
            add(f"  - 实测：{observation['detail']}")
    add("")

    add("## 三、「失败不静默」三条底线")
    add("")
    add("| 底线 | 结论 | 怎么验的 |")
    add("|------|------|------|")
    add(
        "| 失败不静默改数据 | "
        f"{_yes(all(row['观测']['half_rows'] == 0 for row in failures))} | "
        "失败来源不产出半截行（缺列来源 `rows == []`、报告条目不产空文书）；"
        "其余来源的数据逐字段未被改写 |"
    )
    add(
        "| 失败不静默留空 | "
        f"{_yes(all(row['观测']['silent'] is False for row in failures))} | "
        "失败来源在 `source_results` 里带错误码登记、在 `warnings` 里留痕；"
        "失败绝不被改写成「来源中确无」（`absent`） |"
    )
    add(
        "| 每类失败有对应错误码 | "
        f"{_yes(all(row['观测']['error_code'] == row['错误码'] for row in failures if row['case_id'] != 'F8'))} | "
        "八类现场落到唯一可查的错误码；错误码表见 `docs/integration/error-codes.md` |"
    )
    add("")

    add("## 四、字段名映射表（换院区只改表，不改代码）")
    add("")
    add("| 项 | 口径 |")
    add("|----|------|")
    add("| 映射表位置 | `src/frontpage_fill/adapters/field_map.default.json`（随包发布） |")
    add("| 院区自改 | 环境变量 `CF_ADAPTER_FIELD_MAP` 指向本院自己的 JSON 表 |")
    add("| 映射三样 | HIS 只读视图名与列名、导出表头列名别名、报告接口字段名 |")
    add("| 硬规矩 | **只有表里声明过的名字才认**；没登记的改名一律报 `E1003`（字段改名） |")
    add("| 表坏了 | 显式报错 `E1109`，不静默退回默认表 |")
    add("")
    add(
        "示范院区 B（视图名、导出表头列名、报告接口字段名全换一套）的验证见 "
        "`tests/test_conformance.py::test_campus_b_reads_the_same_case_through_the_mapping_table`。"
    )
    add("")

    add("## 五、复现")
    add("")
    add("```bash")
    add("# 生成本报告")
    add("python3 scripts/write_conformance_report.py")
    add("")
    add("# 跑一致性 + 失败矩阵的测试")
    add("python3 -m pytest tests/test_conformance.py tests/test_failure_matrix.py -q")
    add("```")
    add("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="写取数适配层一致性报告")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="报告输出路径")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="conformance-") as tmp:
        workdir = Path(tmp)
        conformance = run_conformance(workdir)
        failures = run_failure_matrix(workdir)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render(conformance, failures), encoding="utf-8")

    ok = (
        conformance["structure_equal"]
        and conformance["element_fields_equal"]
        and conformance["structured_equal"]
        and conformance["documents_equal"]
        and conformance["baseline_equal"]
    )
    print(f"报告已写入：{out_path}")
    print(
        "一致性：结构={} 同类元素字段={} 结构化内容={} 报告正文={} 基准={}".format(
            conformance["structure_equal"],
            conformance["element_fields_equal"],
            conformance["structured_equal"],
            conformance["documents_equal"],
            conformance["baseline_equal"],
        )
    )
    for row in failures:
        print(
            "  {} 期望码={} 实测码={} 半截行={} 静默={} 其余来源完好={}".format(
                row["case_id"],
                row["错误码"],
                row["观测"]["error_code"] or "（无）",
                row["观测"]["half_rows"],
                row["观测"]["silent"],
                row["观测"]["others_intact"],
            )
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
