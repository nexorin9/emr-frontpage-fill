"""金标准回归评测的运维入口（eval 子命令的底座）。

评测脚本本身在 ``scripts/eval_gold.py``（它要能在 CI 里被单独调）。运维通道
这一层只做两件事：

1. **把那条脚本调起来**（同一份实现、同一套判定路径 —— 不在 CLI 里另写一份
   评测逻辑，两份口径迟早会分叉）；
2. **把门槛结论讲清楚**：precision / recall / 拒判率三个数各是多少、
   门槛是多少、达没达标。

跑评测**只读**人工标注的 ``tests/gold/``；``tests/stress/`` 是生成集，
不参与任何指标 —— 生成器造的样例自己给自己判卷，那种分不能信。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Optional

from ..errors import ErrorCode, ExtractionError

#: 门槛（与 ``scripts/eval_gold.py`` 的 ``THRESHOLDS`` 同源，评测时以脚本里的为准）。
DEFAULT_THRESHOLDS: dict[str, float] = {
    "precision": 0.90,
    "recall": 0.85,
    "abstain_rate": 0.10,
}


def project_root() -> Path:
    """项目根目录（``src/frontpage_fill/ops/gold_eval.py`` → 上溯三级）。"""
    return Path(__file__).resolve().parents[3]


def _load_eval_module():
    """按路径加载 ``scripts/eval_gold.py``。

    刻意**不**把它挪进包内：评测脚本要能脱离产品包单独跑（CI 里就调它），
    两边共用一份实现的办法是「CLI 去调脚本」，而不是「把脚本搬进包里再抄一份」。
    """
    scripts_dir = project_root() / "scripts"
    script = scripts_dir / "eval_gold.py"
    if not script.exists():
        raise ExtractionError(
            ErrorCode.FILE_NOT_FOUND,
            f"金标准评测脚本不存在：{script}",
            path=str(script),
        )
    scripts_path = str(scripts_dir)
    if scripts_path not in sys.path:
        sys.path.insert(0, scripts_path)
    spec = importlib.util.spec_from_file_location("frontpage_fill_gold_eval", script)
    if spec is None or spec.loader is None:
        raise ExtractionError(
            ErrorCode.FILE_NOT_FOUND,
            f"金标准评测脚本加载失败：{script}",
            path=str(script),
        )
    module = importlib.util.module_from_spec(spec)
    # 必须先登记进 ``sys.modules``：脚本里用了 ``@dataclass``，而 dataclass 在
    # 处理字段类型时要回 ``sys.modules[cls.__module__]`` 找模块 —— 没登记的话
    # 会在导入期炸 ``AttributeError: 'NoneType' object has no attribute
    # '__dict__'``。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_gold_eval(out_dir: "str | Path") -> dict[str, Any]:
    """跑一遍金标准回归，返回评测报告（与 ``scripts/eval_gold.py`` 同形状）。"""
    module = _load_eval_module()
    return module.run(Path(out_dir))


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    """把评测报告压成「三个数 + 门槛结论」，供终端与退出码使用。"""
    thresholds = dict(report.get("thresholds") or DEFAULT_THRESHOLDS)
    tool = dict(report.get("tool_level") or {})
    coverage = dict(report.get("coverage") or {})

    precision = float(tool.get("precision", 0.0) or 0.0)
    recall = float(tool.get("recall", 0.0) or 0.0)
    abstain_rate = float(tool.get("abstain_rate", 0.0) or 0.0)
    purity = float(tool.get("abstain_purity", 0.0) or 0.0)

    checks = {
        "precision": precision >= float(thresholds.get("precision", 0.90)),
        "recall": recall >= float(thresholds.get("recall", 0.85)),
        "abstain_rate": abstain_rate >= float(thresholds.get("abstain_rate", 0.10)),
    }
    return {
        "thresholds": thresholds,
        "precision": precision,
        "recall": recall,
        "abstain_rate": abstain_rate,
        "abstain_purity": purity,
        "checks": checks,
        "passed": all(checks.values()),
        "coverage": coverage,
        "tool_level": tool,
        "model_assisted": dict(report.get("model_assisted") or {}),
    }


def render_summary(summary: dict[str, Any], report_dir: "str | Path") -> str:
    """人可读的评测结论。"""
    coverage = summary.get("coverage") or {}
    checks = summary.get("checks") or {}
    thresholds = summary.get("thresholds") or {}

    def mark(key: str) -> str:
        return "通过" if checks.get(key) else "未达标"

    lines = [
        (
            f"金标准回归：评测 {coverage.get('evaluated', 0)}/{coverage.get('gold_total', 0)} 条"
            f"（工具级 {coverage.get('tool_level', 0)}　模型辅助 {coverage.get('model_assisted', 0)}"
            f"　未覆盖 {coverage.get('uncovered', 0)}）"
        ),
        (
            f"工具级 precision={summary['precision']:.4f}（门槛 ≥{thresholds.get('precision', 0.9)}，{mark('precision')}）"
            f"　recall={summary['recall']:.4f}（门槛 ≥{thresholds.get('recall', 0.85)}，{mark('recall')}）"
            f"　拒判率={summary['abstain_rate'] * 100:.2f}%"
            f"（门槛 ≥{float(thresholds.get('abstain_rate', 0.1)) * 100:.0f}%，{mark('abstain_rate')}）"
        ),
        f"拒判集纯度={summary['abstain_purity'] * 100:.2f}%（同态拒判占比，不设门槛）",
        f"报告：{Path(report_dir) / 'gold-matrix.md'}　{Path(report_dir) / 'gold-matrix.json'}",
    ]
    if not summary["passed"]:
        lines.append("未达门槛：按误判明细逐条改规则后再跑（本轮不掩盖未达标）")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_THRESHOLDS",
    "project_root",
    "render_summary",
    "run_gold_eval",
    "summarize",
]
