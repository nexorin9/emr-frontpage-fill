"""竖切自检：真实形态病历包 → 带原文锚点的判定 → 可核对产物。

这些用例锁住本轮最窄主路径的三条不变量：
1. 出处锚点可回放：``doc.text[char_start:char_end] == 原文句``
2. 字段三态分开：来源中确无（absent）与取材失败（failed）不混淆
3. 脏行跳过有计数，超长字段截断有留痕
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.cli import run_extract
from frontpage_fill.errors import ExtractionError
from frontpage_fill.models import FieldStatus
from frontpage_fill.tools.structured_source import StructuredSourceTool

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"


def test_gb18030_document_decoded_without_mojibake():
    """出院记录是 GB18030 编码（GBK 解不了），须正确解码。"""
    package = load_case_pack(FIXTURE_DIR)
    document = package.document_by_type("出院记录")
    assert document is not None
    assert document.encoding == "gb18030"
    assert "急性化脓性阑尾炎" in document.text
    assert "阑尾周围脓肿" not in document.text  # 未乱码


def test_structured_source_skips_dirty_rows_and_truncates_long_field():
    """脏行跳过并计数；超长字段截断且留痕（原文长度与截断后长度都记）。"""
    package = load_case_pack(FIXTURE_DIR)
    table = package.tables[0]
    assert table.status == "filled"
    assert table.skipped_rows >= 1  # 内容列全是 NULL 的那一行
    assert len(table.rows) == 4  # 3 条诊断 + 1 条手术
    assert any("超长" in note for note in table.notes)
    for row in table.rows:
        assert len(str(row.get("备注") or "")) <= 2000


def test_candidate_evidence_replays_to_source_text(tmp_path):
    """候选值必须能在 2 步内回放到原文句：字符区间切片等于原文句。"""
    exit_code = run_extract(FIXTURE_DIR, tmp_path)
    assert exit_code == 0

    csv_path = tmp_path / "frontpage-candidates.csv"
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig")))
    assert len(rows) >= 1

    package = load_case_pack(FIXTURE_DIR)
    document = package.document_by_type("出院记录")

    anchored = [r for r in rows if r["原文句"] and r["出处文书"] == "出院记录"]
    assert anchored, "至少一条来自文书的候选须带原文句与字符区间"

    for row in anchored:
        start, end = (int(x) for x in row["字符区间"].split("-"))
        assert document.text[start:end] == row["原文句"]

    primary = [r for r in rows if r["字段名"] == "主要诊断"]
    assert primary, "主要诊断须有候选值"
    assert any(r["状态"] == FieldStatus.FILLED.value for r in primary)
    assert all(r["依据类型"] in {"明文", "经验推断"} for r in primary)


def test_absent_and_failed_are_not_confused(tmp_path):
    """来源中确无 → absent；缺列导致整源失败 → failed。"""
    package = load_case_pack(FIXTURE_DIR)

    # 来源中确无：出院记录里没有「病理报告」这份文书
    tool = StructuredSourceTool()
    assert tool.name == "structured_source"

    from frontpage_fill.models import CasePackage, Document
    from frontpage_fill.tools.doc_extract import DocExtractTool

    empty_case = CasePackage(documents=[Document("出院记录", "出院记录.txt", "", "utf-8")])
    result = DocExtractTool().run(
        DocExtractTool.args_schema(doc_type="出院记录", field_name="主要诊断"), empty_case
    )
    assert result.analysis_status is FieldStatus.ABSENT

    # 缺列 → 整源 failed，缺失列名随错误一起返回
    broken = load_case_pack(FIXTURE_DIR)
    broken.tables[0].columns = ["住院号", "病案号"]
    with pytest.raises(ExtractionError) as excinfo:
        tool.run(tool.args_schema(kind="diagnosis", role="primary"), broken)
    assert excinfo.value.code.value == "E1003"
    assert "诊断类型" in excinfo.value.context["missing"]


def test_trace_json_is_parseable_and_lists_tool_calls(tmp_path):
    """取材轨迹 JSON 可解析，且记录每次工具调用。"""
    run_extract(FIXTURE_DIR, tmp_path)
    trace = json.loads((tmp_path / "extraction-trace.json").read_text(encoding="utf-8"))
    assert trace["converged"] is True
    assert len(trace["tool_calls"]) >= 2
    assert {call["tool"] for call in trace["tool_calls"]} >= {"doc_extract", "structured_source"}
    assert all("round" in call and "status" in call for call in trace["tool_calls"])
