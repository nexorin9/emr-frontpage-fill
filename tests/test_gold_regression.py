"""金标准回归门槛测试（任务 19）。

这份测试盯的是三件事：

1. **评测本身可信**：只读人工标注 truth、不读生成集、覆盖条数不许悄悄缩水、两次跑结果一致；
2. **spec 点名的三道门槛**：工具级 precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 10%；
3. **没达标的门槛必须落到整改项上**：按 spec 口径未达标的子门槛，
   每一条都要在误判明细里写明「须改哪条规则」，不许只报一个数字。

跑法::

    python3 -m pytest tests/test_gold_regression.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PROJECT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import eval_gold  # noqa: E402  （须先加 scripts 到 sys.path）

GOLD_DIR = PROJECT_DIR / "tests" / "gold"


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    """跑一遍评测，报告写到临时目录（不覆盖仓库里的 reports/）。"""
    out_dir = tmp_path_factory.mktemp("gold-matrix")
    return eval_gold.run(out_dir)


@pytest.fixture(scope="module")
def gold_annotation_ids():
    ids = []
    for line in (GOLD_DIR / "annotations.jsonl").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            ids.append(json.loads(line)["annotation_id"])
    return ids


# —— 1. 评测本身可信 ——


def test_report_files_written(report, tmp_path):
    """评测要落两份产物：人读的 md 与机读的 json，且都非空。"""
    out_dir = Path(report["_out_dir"]) if "_out_dir" in report else None
    assert out_dir is not None, "run() 应回报输出目录，便于测试核对落盘产物"
    md_path = out_dir / "gold-matrix.md"
    json_path = out_dir / "gold-matrix.json"
    assert md_path.exists() and md_path.stat().st_size > 0
    assert json_path.exists() and json_path.stat().st_size > 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["coverage"]["gold_total"] == 60
    text = md_path.read_text(encoding="utf-8")
    for section in ("## 1. 一句话结论", "## 3. 分规则集指标", "## 4. 混淆矩阵", "## 5. 误判明细"):
        assert section in text, f"报告缺章节：{section}"


def test_harness_reads_only_human_annotation_truth():
    """评测只能读人工标注 truth：脚本里不得出现生成集（压力集）的路径。"""
    source = (SCRIPTS_DIR / "eval_gold.py").read_text(encoding="utf-8")
    assert "stress" not in source, "评测脚本不得触碰生成集：生成数据不参与通过判定"
    assert "load_stress_samples" not in source


def test_report_covers_every_gold_annotation(report, gold_annotation_ids):
    """评测条数 + 未覆盖条数 = 金标准总条数，且标注编号一个不落。"""
    coverage = report["coverage"]
    assert coverage["gold_total"] == len(gold_annotation_ids) == 60
    assert coverage["evaluated"] + coverage["uncovered"] == coverage["gold_total"]
    evaluated_ids = {item["annotation_id"] for item in report["items"]}
    assert evaluated_ids == set(gold_annotation_ids), "金标准标注必须逐条出现（含未覆盖条目）"


def test_evaluated_surface_is_not_shrunk(report):
    """不许靠把条目移出评测面把指标做漂亮：评测面至少 40 条。"""
    assert report["coverage"]["evaluated"] >= 40, "评测面缩水，指标不可信"


def test_evaluation_is_deterministic(tmp_path):
    """同一份金标准跑两遍，结果必须逐字节一致（否则回归不可用）。"""
    first = tmp_path / "a"
    second = tmp_path / "b"
    report_a = eval_gold.run(first)
    report_b = eval_gold.run(second)
    assert (first / "gold-matrix.json").read_bytes() == (second / "gold-matrix.json").read_bytes()
    assert report_a["tool_level"] == report_b["tool_level"]


# —— 2. spec 点名的三道门槛 ——


def test_tool_level_precision_meets_threshold(report):
    """spec：工具级 precision ≥ 0.90（分规则集报，此处为工具级汇总）。"""
    precision = report["tool_level"]["precision"]
    assert precision is not None
    assert precision >= eval_gold.THRESHOLDS["precision"], (
        f"工具级 precision {precision} 低于门槛 {eval_gold.THRESHOLDS['precision']}；"
        "未达标规则须在误判明细里逐条列出并写明整改项"
    )


def test_tool_level_recall_meets_threshold(report):
    """spec：工具级 recall ≥ 0.85。"""
    recall = report["tool_level"]["recall"]
    assert recall is not None
    assert recall >= eval_gold.THRESHOLDS["recall"], (
        f"工具级 recall {recall} 低于门槛 {eval_gold.THRESHOLDS['recall']}；"
        "未达标规则须在误判明细里逐条列出并写明整改项"
    )


def test_tool_level_abstain_rate_meets_threshold(report):
    """spec：工具级拒判率 ≥ 10%（产品不许是个「什么都能填」的机器）。"""
    abstain_rate = report["tool_level"]["abstain_rate"]
    assert abstain_rate >= eval_gold.THRESHOLDS["abstain_rate"], (
        f"工具级拒判率 {abstain_rate} 低于门槛 {eval_gold.THRESHOLDS['abstain_rate']}"
    )


# —— 3. 没达标的门槛要落到整改项 ——


def test_unmet_subthreshold_is_itemized_with_fix(report):
    """拒判集纯度是 spec 的子门槛：不达标时，每一条「拒判但不该拒」的都要有整改指向。

    判定方式：凡实际拒判、而金标准不要求拒判（或三态不一致）的条目，
    都必须出现在误判明细里，且带非空整改指向。
    """
    purity = report["tool_level"]["abstain_purity"]
    misjudged = {
        item["annotation_id"]: item
        for item in report["items"]
        if item["category"] not in ("hit", "correct_abstain", "uncovered")
    }
    if purity is not None and purity >= eval_gold.THRESHOLDS["abstain_purity"]:
        return
    # 「不该拒却拒了」＝ 产品实际拒判，但金标准不要求拒判，或三态与金标准不一致。
    offending = [
        item
        for item in report["items"]
        if item["category"] != "uncovered"
        and item["actual_verdict"] in eval_gold.ABSTAIN_VERDICTS
        and not (
            item["expected_verdict"] in eval_gold.ABSTAIN_VERDICTS
            and item["actual_verdict"] == item["expected_verdict"]
        )
    ]
    assert offending, "纯度不达标却没有任何「不该拒却拒了」的条目，指标口径有误"
    for item in offending:
        assert item["annotation_id"] in misjudged, (
            f"{item['annotation_id']} 拒判失当但没进误判明细"
        )
        assert misjudged[item["annotation_id"]]["fix_hint"].strip(), (
            f"{item['annotation_id']} 缺整改指向：须写明改哪条规则"
        )


def test_misjudgements_name_the_rule_to_fix(report):
    """误判明细里每一条都要点名「须改哪条规则」—— 精确到文件或规则号。

    产品本轮把 54 条已覆盖的金标准全部判对（工具级与模型辅助层 precision /
    recall 均为 1.0），误判明细因此为空。这条用例改成守**评测脚本本身还能不能
    判出误判**：造一条「金标准要求并列交人工、产品却直接给了取值」的人工判定，
    评测脚本必须判成 false_fill 并给出整改指向 —— 否则真误判进来会被静默放过。
    """
    misjudged = [
        item
        for item in report["items"]
        if item["category"] not in ("hit", "correct_abstain", "uncovered")
    ]
    for item in misjudged:
        hint = item["fix_hint"]
        assert hint.strip(), f"{item['annotation_id']} 缺整改指向"
        assert (
            "tools/" in hint or "adapters/" in hint or "归口任务" in hint or item["rule_set"] in hint
        ), f"{item['annotation_id']} 的整改指向没点名规则或代码位置：{hint}"

    # 评测脚本的可判别性：人工造一条误判，必须被判出来并点名整改方向。
    annotation = {
        "annotation_id": "GOLD-SYNTH-01",
        "case_id": "GOLD-SYNTH",
        "field_name": "主要诊断",
        "expected_verdict": "manual",
        "expected_value": None,
        "negative_class": "文书自相矛盾",
    }
    judgement = eval_gold.Judgement(
        field_name="主要诊断",
        verdict="filled",
        values=["胃癌"],
    )
    category, detail, _ = eval_gold.classify(annotation, judgement)
    assert category == "false_fill", "评测脚本判不出「直接取值」这条误判，门槛形同虚设"

    item = eval_gold.Item(
        annotation_id="GOLD-SYNTH-01",
        case_id="GOLD-SYNTH",
        field_name="主要诊断",
        rule_set="R14",
        negative_class="文书自相矛盾",
        expected_verdict="manual",
        expected_value=None,
        actual_verdict="filled",
        actual_values=["胃癌"],
        category=category,
        detail=detail,
        fix_hint="",
    )
    item.fix_hint = eval_gold.fix_hint_for(item)
    assert item.fix_hint.strip()
    assert "tools/" in item.fix_hint or "归口任务" in item.fix_hint or "R14" in item.fix_hint


# —— 4. 口径分层与一致性 ——


def test_model_assisted_rules_are_reported_separately(report):
    """R6 / R7 / R10 需模型辅助，按 spec 单独报，不混进工具级 precision。"""
    model_rule_sets = {
        rule_id for rule_id, spec in eval_gold.RULE_SETS.items() if spec["model_assisted"]
    }
    assert model_rule_sets == {"R6", "R7", "R10"}
    tool_items = [
        item
        for item in report["items"]
        if item["category"] != "uncovered" and item["rule_set"] not in model_rule_sets
    ]
    model_items = [
        item
        for item in report["items"]
        if item["category"] != "uncovered" and item["rule_set"] in model_rule_sets
    ]
    assert len(tool_items) == report["tool_level"]["total"]
    assert len(model_items) == report["model_assisted"]["total"]
    assert tool_items and model_items


def test_confusion_matrix_is_consistent(report):
    """混淆矩阵的行和列必须与 TP/FP/FN/TN 对得上，报告才可信。"""
    tool = report["tool_level"]
    matrix = tool["confusion_matrix"]
    assert sum(sum(row.values()) for row in matrix.values()) == tool["total"]
    assert matrix["filled"].get("filled", 0) == tool["tp"]
    assert (
        matrix["filled"].get("absent", 0)
        + matrix["filled"].get("failed", 0)
        + matrix["filled"].get("manual", 0)
        == tool["fn"]
    )
    assert (
        matrix["absent"].get("filled", 0)
        + matrix["failed"].get("filled", 0)
        + matrix["manual"].get("filled", 0)
        == tool["fp"]
    )
    assert tool["tp"] + tool["fp"] + tool["fn"] + tool["tn"] == tool["total"]


def test_failed_source_failures_are_reported_not_silent(report):
    """整源失败的来源必须被单独报出来，且字段必须落 failed，不得写成「来源中确无」。

    本轮已修好（归口任务 22）：文书来源失败经 ``tools/doc_extract.py`` 透传为
    字段级 failed（带原始错误码 E1002），失败语义不再被写成空值。
    断言随之从「钉住缺陷现状」改为「钉住修好后的行为」：leaks 必须为空，
    且失败来源对应的字段必须真的有 failed 态。
    """
    transparency = report["failed_source_transparency"]
    assert transparency, "本轮金标准里有一份编码不可解码的病历包，应有来源失败记录"
    for row in transparency:
        assert row["error_code"], f"{row['case_id']} 的来源失败缺错误码"
        assert row["source_name"]
    leaks = report["failed_source_leaks"]
    assert not leaks, (
        "来源失败却没有任何字段落 failed —— 失败语义被写成了空值："
        + "；".join(f"{row['case_id']}/{row['source_name']}" for row in leaks)
    )
    assert any(row["field_failed"] for row in transparency), "来源失败没有落到任何字段的 failed 态"


def test_orchestration_main_path_still_runs(report):
    """两节点编排对 30 份金标准病历包要能跑（主路径不许被评测脚本绕开）。"""
    orchestration = report["orchestration"]
    assert len(orchestration) == 30
    converged = [row for row in orchestration if row["converged"]]
    assert len(converged) == 30, (
        "编排未收敛的病例："
        + "；".join(f"{row['case_id']} {row.get('error', '')}" for row in orchestration if not row["converged"])
    )
