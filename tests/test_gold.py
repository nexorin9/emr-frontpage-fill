"""金标准夹具自检：字段完整性、负样本比例、锚点可回放、两个数据集物理分开。

这组用例守的是「判得对」的前提，不是判定内核本身：
判定内核跑出来的混淆矩阵在任务 19（scripts/eval_gold.py）。

红线：
- 负样本占比 ≥ 50%（只喂正例等于自己给自己判卷）；
- 每条标注都要有人工依据与推理（生成器产出的样例不得进金标准）；
- 出处锚点必须能在病历包原文里回放到同一句；
- ``tests/gold/`` 与 ``tests/stress/`` 物理分开，生成集不得混入金标准。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from gold_loader import (  # noqa: E402
    GOLD_DIR,
    REQUIRED_NEGATIVE_CLASSES,
    STRESS_DIR,
    VERDICTS,
    load_annotations,
    load_case_packages,
    load_sample_dictionary,
    load_stress_samples,
    negative_ratio,
    resolve_evidence,
)

ICD10_RE = re.compile(r"^[A-Z]\d{5}$")  # 医保编码规则 §1：1 字母 + 5 数字
ICD9CM3_RE = re.compile(r"^\d{6}$")  # 医保编码规则 §2：6 位纯数字


@pytest.fixture(scope="module")
def packages():
    return load_case_packages()


@pytest.fixture(scope="module")
def annotations():
    return load_annotations()


# ---------------------------------------------------------------- 规模与完整性


def test_gold_has_60_field_level_annotations(annotations):
    """字段级判定 ≥ 60 条，覆盖 30 份病历包，每包 ≥ 2 个字段。"""
    assert len(annotations) >= 60, f"金标准只有 {len(annotations)} 条字段级标注，不足 60 条"

    case_ids = {a["case_id"] for a in annotations}
    assert len(case_ids) >= 30, f"只覆盖 {len(case_ids)} 份病历包，不足 30 份"

    per_case: dict[str, int] = {}
    for a in annotations:
        per_case[a["case_id"]] = per_case.get(a["case_id"], 0) + 1
    thin = {cid: n for cid, n in per_case.items() if n < 2}
    assert not thin, f"这些病历包不足 2 个字段标注：{thin}"


def test_annotation_ids_are_unique(annotations):
    ids = [a["annotation_id"] for a in annotations]
    assert len(ids) == len(set(ids)), "标注编号有重复"


def test_every_annotation_has_required_fields(annotations):
    """每条标注须含：case_id / input / expected_verdict / expected_basis / expected_source / is_negative / annotator。"""
    required = (
        "case_id",
        "input",
        "expected_verdict",
        "expected_basis",
        "expected_source",
        "is_negative",
        "annotator",
    )
    for a in annotations:
        for field in required:
            assert field in a, f"{a.get('annotation_id')} 缺字段 {field}"
            assert a[field] not in (None, "", []), f"{a.get('annotation_id')} 的 {field} 为空"
        assert isinstance(a["is_negative"], bool), f"{a.get('annotation_id')} 的 is_negative 必须是布尔"
        assert a["dataset"] == "gold", f"{a.get('annotation_id')} 未标记 dataset=gold"


def test_annotation_case_ids_exist_in_packages(annotations, packages):
    for a in annotations:
        assert a["case_id"] in packages, f"{a['annotation_id']} 指向不存在的病历包 {a['case_id']}"


# ---------------------------------------------------------------- 负样本构成


def test_negative_ratio_at_least_half(annotations):
    ratio = negative_ratio(annotations)
    assert ratio >= 0.5, f"负样本占比只有 {ratio:.1%}，低于 50%"


def test_required_negative_classes_all_present(annotations):
    """任务书要求的六类负样本须全部出现。"""
    present = {a.get("negative_class") for a in annotations if a.get("is_negative")}
    missing = [cls for cls in REQUIRED_NEGATIVE_CLASSES if cls not in present]
    assert not missing, f"缺少负样本类别：{missing}"


def test_negative_classes_carry_evidence_or_reason(annotations):
    """每条负样本都要写清「为什么这一条是负样本」。"""
    for a in annotations:
        if not a.get("is_negative"):
            continue
        assert a.get("negative_class"), f"{a['annotation_id']} 是负样本但没写 negative_class"
        assert len(a.get("reasoning", "")) >= 10, f"{a['annotation_id']} 缺负样本说明"


def test_verdict_domain_is_closed(annotations):
    """判定取值域封闭：filled / absent / failed / manual。"""
    for a in annotations:
        assert a["expected_verdict"] in VERDICTS, f"{a['annotation_id']} 的判定取值非法：{a['expected_verdict']}"


def test_value_presence_follows_verdict(annotations):
    """filled 必须有值；absent / failed / manual 不得带值（不得偷偷把值塞进空态）。"""
    for a in annotations:
        verdict = a["expected_verdict"]
        if verdict == "filled":
            assert a.get("expected_value"), f"{a['annotation_id']} 判 filled 却没有期望值"
        else:
            assert a.get("expected_value") is None, f"{a['annotation_id']} 非 filled 态却带了期望值"


def test_failed_verdicts_carry_failure_reason(annotations):
    """failed 必须说明失败原因与错误语义，不得静默留空。"""
    for a in annotations:
        if a["expected_verdict"] != "failed":
            continue
        assert a.get("failure_reason"), f"{a['annotation_id']} 判 failed 但没写 failure_reason"


def test_disagreement_cases_carry_arbitration(annotations):
    """编码员分歧项须留两位编码员的取值与仲裁结论。"""
    seen = 0
    for a in annotations:
        if a.get("negative_class") != "编码员分歧项":
            continue
        seen += 1
        d = a.get("disagreement")
        assert d, f"{a['annotation_id']} 标了分歧但没写 disagreement"
        assert d.get("coder_a") and d.get("coder_b") and d.get("arbitrator"), f"{a['annotation_id']} 分歧记录不完整"
        assert d.get("arbitrated_value"), f"{a['annotation_id']} 分歧没有仲裁结论"
    assert seen >= 1, "金标准里一条编码员分歧项都没有，等于没覆盖这类难例"


# ---------------------------------------------------------------- 出处锚点可回放


def test_evidence_anchors_replay_to_source_text(annotations, packages):
    """任一字段的出处锚点须能在病历包原文里回放到同一句（字符区间切片相等）。"""
    for a in annotations:
        resolved = resolve_evidence(packages[a["case_id"]], a)
        if resolved is None:
            continue
        if "text" in resolved:
            assert (
                resolved["text"][resolved["char_start"] : resolved["char_end"]] == resolved["quote"]
            ), f"{a['annotation_id']} 的锚点回放失败"
        else:
            assert resolved["row"], f"{a['annotation_id']} 的表格锚点没回找到行"


def test_filled_annotations_always_declare_source(annotations):
    """取到值的字段必须给出出处文书与位置 —— 「判得对」要能被复核。"""
    for a in annotations:
        if a["expected_verdict"] != "filled":
            continue
        assert a.get("evidence"), f"{a['annotation_id']} 取到值却没有出处锚点"
        assert "第" in a["expected_source"], f"{a['annotation_id']} 的 expected_source 未指明位置"


def test_evidence_line_numbers_are_plausible(annotations, packages):
    """锚点行号不得越界。"""
    for a in annotations:
        evidence = a.get("evidence")
        if not evidence or "doc_id" not in evidence:
            continue
        case = packages[a["case_id"]]
        doc = next(d for d in case["documents"] if d["doc_id"] == evidence["doc_id"])
        assert 1 <= evidence["line_no"] <= len(doc["lines"]), f"{a['annotation_id']} 行号越界"


# ---------------------------------------------------------------- 编码类判定


def test_icd_structure_follows_official_rule(annotations):
    """ICD-10 医保版 6 位（1 字母 + 5 数字）、ICD-9-CM-3 6 位纯数字。"""
    for a in annotations:
        if a["field_name"] == "诊断代码" and a["expected_verdict"] == "filled":
            assert ICD10_RE.match(a["expected_value"]), f"{a['annotation_id']} 诊断代码结构不合规"
        if a["field_name"] == "手术代码" and a["expected_verdict"] == "filled":
            assert ICD9CM3_RE.match(a["expected_value"]), f"{a['annotation_id']} 手术代码结构不合规"


def test_code_verdicts_are_grounded_in_dictionary(annotations):
    """取到值的编码须在样例字典表内；「字典未覆盖」那一类须确实不在表内。"""
    dictionary = load_sample_dictionary()
    known = set(dictionary["icd10"]) | set(dictionary["icd9cm3"])
    for a in annotations:
        if a["field_name"] not in ("诊断代码", "手术代码"):
            continue
        code = a.get("expected_value")
        if a["expected_verdict"] == "filled":
            assert code in known, f"{a['annotation_id']} 的编码 {code} 不在样例字典表内"
        if a.get("negative_class") == "编码字典未覆盖":
            assert code not in known, f"{a['annotation_id']} 标了字典未覆盖，但 {code} 却在字典表内"


# ---------------------------------------------------------------- 与压力集物理分开


def test_gold_and_stress_are_physically_separate(annotations):
    """生成数据只进 tests/stress/，不得混入金标准；两个目录的数据文件不得有交集。"""
    data_suffixes = {".json", ".jsonl", ".csv", ".xlsx", ".txt"}
    gold_files = {p.name for p in GOLD_DIR.iterdir() if p.is_file() and p.suffix in data_suffixes}
    stress_files = {p.name for p in STRESS_DIR.iterdir() if p.is_file() and p.suffix in data_suffixes}
    assert not (gold_files & stress_files), f"两个目录出现了同名数据文件：{gold_files & stress_files}"

    gold_case_ids = {a["case_id"] for a in annotations}
    stress = load_stress_samples()
    stress_case_ids = {s.get("case_id") for s in stress if s.get("case_id")}
    assert not (gold_case_ids & stress_case_ids), "压力集混进了金标准的 case_id"

    stress_sample_ids = {s.get("sample_id") for s in stress}
    gold_sample_ids = {a.get("sample_id") for a in annotations if a.get("sample_id")}
    assert not (stress_sample_ids & gold_sample_ids), "压力集样本编号与金标准撞号"


def test_stress_samples_are_marked_generated(annotations):
    """压力集每条都要标明是生成数据，并写明不参与通过判定。"""
    stress = load_stress_samples()
    assert stress, "压力集是空的，物理分开的断言就是空的 —— 至少要留几条生成样本"
    for s in stress:
        assert s.get("dataset") == "stress", f"{s.get('sample_id')} 未标记 dataset=stress"
        assert s.get("generated_by"), f"{s.get('sample_id')} 未标记生成来源"
        assert "不参与" in s.get("note", "") or "鲁棒" in s.get("note", ""), f"{s.get('sample_id')} 未声明不参与通过判定"


def test_gold_annotations_are_not_generator_output(annotations):
    """金标准不得是规则生成器产物：每条都要有人工标注人与推理，不带生成来源标记。"""
    for a in annotations:
        assert not a.get("generated_by"), f"{a['annotation_id']} 带生成来源标记，疑似生成器产出"
        assert a.get("annotator"), f"{a['annotation_id']} 没有标注人"
        assert len(a.get("reasoning", "")) >= 10, f"{a['annotation_id']} 缺人工推理说明"
        assert len(a.get("expected_basis", "")) >= 10, f"{a['annotation_id']} 缺依据说明"


def test_basis_cites_a_rule_source(annotations):
    """依据须指向可查的规则出处（文件 / 文号 / 条款），不能只写「按经验」。"""
    markers = ("§", "号", "规范", "清单", "规则", "医保编码规则", "写质量规范")
    for a in annotations:
        basis = a["expected_basis"]
        assert any(m in basis for m in markers), f"{a['annotation_id']} 的依据没指向规则出处：{basis[:40]}"
