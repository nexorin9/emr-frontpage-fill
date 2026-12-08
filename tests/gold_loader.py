"""金标准夹具读取与锚点回放（测试支撑模块，不含任何判定逻辑）。

金标准是「人工标注的判定 truth」。本模块只做三件事：
1. 读 ``tests/gold/`` 下的病历包、字段级标注与样例字典表；
2. 把标注里引用的出处锚点回放到原文（行号 + 字符区间），供夹具自检；
3. 读 ``tests/stress/`` 的生成集，仅用于证明两个目录物理分开。

**本模块刻意不含任何「什么值是对的」的计算逻辑**：一旦这里能推出正确答案，
金标准就退化成规则生成器产出的自证循环，失去意义。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

TESTS_DIR = Path(__file__).parent
GOLD_DIR = TESTS_DIR / "gold"
STRESS_DIR = TESTS_DIR / "stress"

CASE_PACKAGES_FILE = GOLD_DIR / "case_packages.json"
ANNOTATIONS_FILE = GOLD_DIR / "annotations.jsonl"
SAMPLE_DICTIONARY_FILE = GOLD_DIR / "icd_sample_dictionary.json"
STRESS_SAMPLES_FILE = STRESS_DIR / "stress_samples.jsonl"

#: 判定结果取值域。filled=取到值；absent=来源中确无；failed=取材/校验失败；
#: manual=来源有内容但存在冲突或无明文算子，产品不得自动取值（留空并说明）。
VERDICTS = ("filled", "absent", "failed", "manual")

#: 负样本类别。任务书要求的六类必须全部出现，另加三类本轮实际遇到的情形。
REQUIRED_NEGATIVE_CLASSES = (
    "应判不出",
    "应判错",
    "编码员分歧项",
    "字段缺失",
    "口径冲突",
    "文书自相矛盾",
)


def load_case_packages() -> dict[str, dict[str, Any]]:
    """读取 30 份病历包，按 case_id 索引。"""
    raw = json.loads(CASE_PACKAGES_FILE.read_text(encoding="utf-8"))
    return {case["case_id"]: case for case in raw["cases"]}


def load_annotations() -> list[dict[str, Any]]:
    """读取字段级标注（每行一条 JSON）。"""
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(ANNOTATIONS_FILE.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:  # pragma: no cover - 夹具损坏时报清楚
            raise ValueError(f"annotations.jsonl 第 {lineno} 行不是合法 JSON：{exc}") from exc
    return records


def load_sample_dictionary() -> dict[str, Any]:
    """读取样例 ICD 字典表（fixture；真实库在 code.nhsa.gov.cn 动态维护）。"""
    return json.loads(SAMPLE_DICTIONARY_FILE.read_text(encoding="utf-8"))


def load_stress_samples() -> list[dict[str, Any]]:
    """读取压力集样本（生成数据，不参与通过判定）。"""
    if not STRESS_SAMPLES_FILE.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in STRESS_SAMPLES_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def document_text(doc: dict[str, Any]) -> str:
    """把文档的行数组还原为带换行的文本（与产品内 Document.text 一致）。"""
    return "\n".join(doc["lines"])


def line_offsets(doc: dict[str, Any]) -> list[int]:
    """返回每一行在整篇文本中的起始字符偏移（索引 0 对应第 1 行）。"""
    offsets: list[int] = []
    cursor = 0
    for line in doc["lines"]:
        offsets.append(cursor)
        cursor += len(line) + 1
    return offsets


def _row_table_name(row: dict[str, Any]) -> str:
    """按行内字段判断这张行属于哪张结构化表。"""
    if "诊断类型" in row:
        return "出院诊断"
    if "手术名称" in row:
        return "手术操作"
    return "住院登记"


def resolve_evidence(case: dict[str, Any], annotation: dict[str, Any]) -> Optional[dict[str, Any]]:
    """把标注里的出处锚点回放到原文。

    返回 ``None`` 表示该标注未声明出处（absent / failed / manual 类允许）。
    文档型锚点会回算出字符区间；表格型锚点会回找到对应行。
    锚点对不上时抛 ``ValueError`` —— 夹具自己写错了就必须当场炸，不能糊过去。
    """
    evidence = annotation.get("evidence")
    if not evidence:
        return None

    if "doc_id" in evidence:
        doc = next((d for d in case["documents"] if d["doc_id"] == evidence["doc_id"]), None)
        if doc is None:
            raise ValueError(f"{annotation['annotation_id']}: 找不到文书 {evidence['doc_id']}")
        line_no = int(evidence["line_no"])
        if not 1 <= line_no <= len(doc["lines"]):
            raise ValueError(f"{annotation['annotation_id']}: 行号 {line_no} 越界")
        line = doc["lines"][line_no - 1]
        quote = evidence["quote"]
        if quote not in line:
            raise ValueError(
                f"{annotation['annotation_id']}: 原文句不在 {evidence['doc_id']} 第 {line_no} 行 —— {quote!r}"
            )
        char_start = line_offsets(doc)[line_no - 1] + line.index(quote)
        return {
            "doc_id": evidence["doc_id"],
            "doc_type": doc["doc_type"],
            "line_no": line_no,
            "char_start": char_start,
            "char_end": char_start + len(quote),
            "quote": quote,
            "text": document_text(doc),
        }

    if "table" in evidence:
        table = evidence["table"]
        field = evidence["field"]
        for row in case["structured_rows"]:
            if _row_table_name(row) != table:
                continue
            if str(row.get(field, "")) == str(evidence["value"]):
                return {"table": table, "field": field, "value": evidence["value"], "row": row}
        raise ValueError(
            f"{annotation['annotation_id']}: 结构化来源 {table} 中找不到 {field}={evidence['value']!r}"
        )

    raise ValueError(f"{annotation['annotation_id']}: 锚点格式无法识别：{evidence!r}")


def negative_ratio(annotations: list[dict[str, Any]]) -> float:
    """负样本占比。"""
    if not annotations:
        return 0.0
    negatives = sum(1 for a in annotations if a.get("is_negative"))
    return negatives / len(annotations)
