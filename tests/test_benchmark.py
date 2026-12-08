"""benchmark 门槛测试（任务 45）。

这份测试盯的是**报告本身可不可信**，不是「跑得通」：

1. **数字必须来自产品真实路径** —— 病历级四项按人工标注逐条核对，
   truth 只取 ``tests/gold/annotations.jsonl``，不许拿病历包自己的结构化行
   当答案（那是产品的输入，拿输入当答案会得到必然为真的分数）；
2. **四个指标都得有** —— MER-TQ-03/04/05/06 一项不缺，分母写明是「有独立
   人工标注的病历份数」；
3. **耗时不能写死** —— 报告里的数字要与本次运行算出来的一致，
   且人工基线一栏必须标成「文档基线（本轮未实测）」，不许与实测混排；
4. **功能缺口对照要真对照** —— 三个缺口（取材 / 出处 / 写回）都在表里，
   对照对象的「不联网 / 不调模型 / 不写盘」三条不许被本产品冒领；
5. **跑两遍结论一致** —— 耗时数字允许变（机器抖动），指标与逐例判定不许变。

跑法::

    python3 -m pytest tests/test_benchmark.py -q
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

import bench_benchmark  # noqa: E402  （须先加 scripts 到 sys.path）

GOLD_DIR = PROJECT_DIR / "tests" / "gold"
METRICS = ("MER-TQ-03", "MER-TQ-04", "MER-TQ-05", "MER-TQ-06")


@pytest.fixture(scope="module")
def report(tmp_path_factory) -> dict:
    """跑一遍 benchmark（小样本 + 全量金标准），返回报告字典。"""
    out_dir = tmp_path_factory.mktemp("bench")
    return bench_benchmark.run(out_dir, corpus_limit=6, gold_limit=0)


# —— 1. 报告结构 ——


def test_report_files_written(report, tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("bench-files")
    bench_benchmark.run(out_dir, corpus_limit=3, gold_limit=3)
    assert (out_dir / "benchmark.md").exists()
    assert (out_dir / "benchmark.json").exists()
    text = (out_dir / "benchmark.md").read_text(encoding="utf-8")
    assert text.startswith("# 病案首页智能填报 · benchmark 报告")
    for heading in (
        "## 1. 口径与证据等级",
        "## 2. 耗时对照",
        "## 3. 病历级四项正确率（MER-TQ-03/04/05/06）",
        "## 4. 与同机制族开源核对器的功能缺口对照",
        "## 5. 结论与局限",
    ):
        assert heading in text, f"报告缺章节：{heading}"


def test_markdown_has_required_tables(report):
    text = bench_benchmark.render_markdown(report)
    # 表格是这类报告的主要体量来源：五张以上
    assert text.count("|---") >= 5
    assert "MER-TQ-03" in text and "MER-TQ-06" in text
    assert "dsh-medrec-qc" in text and "dsh-icd-rule-check" in text


# —— 2. 病历级四项指标 ——


def test_four_metrics_present_with_denominator(report):
    for code in METRICS:
        item = report["mer_tq"][code]
        assert item["denominator"] > 0, f"{code} 没有任何有独立标注的病历，分母为 0"
        assert 0.0 <= item["rate"] <= 1.0
        assert item["correct"] <= item["denominator"]
        assert item["annotations"] > 0


def test_truth_comes_from_human_annotations(report):
    """分母只能来自人工标注过的病历，不是全部病历包。"""
    annotations = [
        json.loads(line)
        for line in (GOLD_DIR / "annotations.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    annotated_cases = {
        item["case_id"]
        for item in annotations
        if item.get("field_name") in ("主要诊断", "诊断代码", "主要手术", "手术代码")
    }
    total_cases = len(json.loads((GOLD_DIR / "case_packages.json").read_text(encoding="utf-8"))["cases"])
    assert total_cases > len(annotated_cases), "本用例要的是「有标注的病历 < 全部病历」这个前提"
    for code in METRICS:
        assert report["mer_tq"][code]["denominator"] <= len(annotated_cases)
        assert report["mer_tq"][code]["denominator"] <= total_cases


def test_name_metrics_are_checked_against_annotation_values(report):
    """-03 / -05 的判定必须与人工标注逐条对得上，且不许靠「拿输入当答案」。"""
    for code in ("MER-TQ-03", "MER-TQ-05"):
        item = report["mer_tq"][code]
        for failed in item["failed"]:
            assert failed["detail"], "判错的条目必须写明差在哪"
        # 判对的条目也要有结论文字（证明真的比对过，不是空过）
        details = [
            a["detail"]
            for row in report["mer_tq"]["per_case"]
            for a in row["annotations"]
            if a["metric"] == code
        ]
        assert details, f"{code} 没有任何逐条核对结论"
        assert all(text.strip() for text in details)


def test_code_metrics_not_silently_passed(report):
    """编码类标注要求产品**显式**报错或显式标「字典未覆盖」，不许静默通过。"""
    detail_text = " ".join(
        a["detail"]
        for row in report["mer_tq"]["per_case"]
        for a in row["annotations"]
        if a["field_name"] in ("诊断代码", "手术代码")
    )
    assert detail_text.strip(), "编码类标注没有逐条核对结论"
    for code in ("MER-TQ-04", "MER-TQ-06"):
        for failed in report["mer_tq"][code]["failed"]:
            assert "显式" in failed["detail"] or "产出" in failed["detail"]


def test_sensitivity_regime_is_reported(report):
    """换一张字典表再测一遍，用来定位编码指标的成因在产品还是在院内口径。"""
    alt = report.get("mer_tq_alt_regime")
    assert alt is not None, "缺口径敏感性对照"
    for code in METRICS:
        assert alt[code]["denominator"] == report["mer_tq"][code]["denominator"]
        assert alt[code]["correct"] <= alt[code]["denominator"]


# —— 3. 耗时口径 ——


def test_timing_block_measured(report):
    timing = report["timing"]
    for phase in ("ingest", "extract", "guard", "confirm"):
        assert timing["phases"][phase]["n"] > 0, f"{phase} 阶段没有样本"
        assert timing["phases"][phase]["median"] > 0
    assert timing["machine_side"]["total"]["n"] == timing["phases"]["ingest"]["n"]
    assert timing["per_field"]["n"] > 0


def test_human_baseline_labelled_as_documented(report):
    """人工基线是文档口径，必须与实测分列，不许混排成伪对照。"""
    assert report["human_baseline_seconds"] == {"low": 2400, "high": 3600}
    text = bench_benchmark.render_markdown(report)
    assert "文档基线（本轮未实测）" in text
    assert "未测**（本轮无人工被试）" in text


def test_report_states_machine_side_is_not_total(report):
    """报告必须说清「机器侧 ≠ 总耗时」，不许把机器时间当总耗时宣传。"""
    text = bench_benchmark.render_markdown(report)
    assert "不含编码员读证据与判断的时间" in text
    assert "省掉的是翻找与誊抄" in text


# —— 4. 功能缺口对照 ——


def test_peer_gap_table_keeps_peer_features_with_peer(report):
    """对照对象的「不联网 / 不调模型 / 不写盘」不许被本产品冒领。"""
    text = bench_benchmark.render_markdown(report)
    assert "① 从多份文书取材；② 字段级出处；③ 写回提交" in text
    for peer_feature in ("不联网", "不调用模型", "不写盘"):
        assert peer_feature in text
    table = {row["dimension"]: row for row in bench_benchmark.PEER_TABLE}
    assert table["联网取数"]["peer_qc"] == "不联网"
    assert table["模型取舍"]["peer_icd"] == "不调用模型"
    assert table["写回业务状态"]["peer_qc"] == "不写盘"
    assert "HIS 只读视图" in table["联网取数"]["ours"]
    assert "ModelGateway" in table["模型取舍"]["ours"]


# —— 5. 可重复性 ——


def test_metrics_stable_across_runs(tmp_path):
    """跑两遍：耗时允许变，指标与逐例判定不许变。"""
    first = bench_benchmark.run(tmp_path / "a", corpus_limit=4, gold_limit=8)
    second = bench_benchmark.run(tmp_path / "b", corpus_limit=4, gold_limit=8)
    for code in METRICS:
        assert first["mer_tq"][code]["correct"] == second["mer_tq"][code]["correct"]
        assert first["mer_tq"][code]["denominator"] == second["mer_tq"][code]["denominator"]
    assert first["mer_tq"]["per_case"] == second["mer_tq"]["per_case"]


def test_split_code_handles_both_code_systems():
    """医保版 6 位与临床版带小数点都要能拆出来。"""
    assert bench_benchmark.split_code("急性化脓性阑尾炎（穿孔性）（K35100）") == (
        "急性化脓性阑尾炎（穿孔性）",
        "K35100",
    )
    assert bench_benchmark.split_code("急性化脓性阑尾炎（穿孔性）（K35.9）") == (
        "急性化脓性阑尾炎（穿孔性）",
        "K35.9",
    )
    assert bench_benchmark.split_code("腹腔镜下阑尾切除术（470700）") == (
        "腹腔镜下阑尾切除术",
        "470700",
    )
    # 病名里的括号不是编码，不能拆
    assert bench_benchmark.split_code("高血压 3 级（极高危）") == ("高血压 3 级（极高危）", "")
