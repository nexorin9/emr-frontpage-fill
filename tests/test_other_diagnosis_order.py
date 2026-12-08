"""其他诊断的排序（国卫办医发〔2016〕24号 第十九条）。

第十九条规范的是**顺序**（并发症先于合并症），没有规范**归类算子**与**同层相对
顺序**。本轮把两件事分开，因此本测试锁住的是「哪一条依据标什么类型」：

1. **并发症先于合并症**：来源顺序是「合并症在前」时，排序后并发症条目排到前面，
   规则 R-C 判定「满足」并给出依据条款号；
2. **每条带出处**：每条诊断都带锚点（文书 + 行号 + 字符区间 + 原文句，或表行锚点），
   锚点可回放（``doc.text[char_start:char_end] == quote``）；
3. **缺诊断编码的条目落 ``failed``** 并带原因，不静默通过；条目本身仍留在排序
   清单里（排序只改顺序，不删条目）；
4. **排序只改顺序不改内容**：诊断名称、诊断代码、条目数量一概不动；
5. **同层内相对顺序标「经验推断」**：同层两条以上时，元数据里写明「沿用来源顺序、
   须编码员核对」，不假装第十九条管过同层顺序；
6. **三态不混淆**：没有其他诊断 → ``absent``；来源读不动 → ``failed``（沿用原码）；
   正常 → ``filled``；
7. **不自动选定**：工具只给顺序建议，不填字段、不提交。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.registry import build_default_registry
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import (
    CasePackage,
    Document,
    FieldStatus,
    SourceOutcome,
    SourceResult,
    StructuredTable,
)
from frontpage_fill.tools.other_diagnosis_order import (
    BASIS_CODE,
    BASIS_ORDER,
    TIER_COMORBIDITY,
    TIER_COMPLICATION,
    TIER_UNKNOWN,
    VERDICT_OK,
    VERDICT_UNKNOWN,
    OtherDiagnosisOrderTool,
    classify_tier,
    load_tier_overrides,
    parse_hint_overrides,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"


# —— 构造工具 ——


def make_table(
    name: str,
    columns: list[str],
    rows: list[dict],
    *,
    doc_id: str = "来源导出.xlsx",
    status: str = "filled",
    missing_columns: list[str] | None = None,
) -> StructuredTable:
    """造一张结构化来源表（行号写进 ``__meta__``，与文件投递适配器同形）。"""
    table = StructuredTable(
        name=name,
        doc_id=doc_id,
        columns=list(columns),
        rows=[dict(row) for row in rows],
        status=status,
        missing_columns=list(missing_columns or []),
    )
    for index, row in enumerate(table.rows):
        row.setdefault("__meta__", {"table_name": name, "doc_id": doc_id, "row_no": index + 1})
    return table


def make_package(*tables: StructuredTable, documents: list[Document] | None = None) -> CasePackage:
    package = CasePackage(source_kind="file_drop")
    package.tables.extend(tables)
    package.documents.extend(documents or [])
    for table in tables:
        if table.status == "filled":
            package.source_results.append(
                SourceResult(
                    source_name=table.name,
                    status=SourceOutcome.FILLED,
                    row_count=len(table.rows),
                )
            )
        else:
            package.source_results.append(
                SourceResult(
                    source_name=table.name,
                    status=SourceOutcome.FAILED,
                    error_code=ErrorCode.COLUMN_MISSING.value,
                    message=f"缺列：{'、'.join(table.missing_columns)}",
                )
            )
    return package


def diagnosis_table(rows: list[dict], *, name: str = "出院诊断") -> StructuredTable:
    """出院诊断表（结构化来源形态）。"""
    return make_table(
        name,
        ["诊断类型", "诊断名称", "诊断代码", "入院病情"],
        rows,
    )


def discharge_document(lines: list[str]) -> Document:
    """出院记录文书（正文按行拼，行号从 1 起）。"""
    text = "\n".join(lines)
    return Document(doc_type="出院记录", doc_id="出院记录.txt", text=text, encoding="utf-8")


# —— 归类 ——


def test_classify_tier_uses_admission_flag_first():
    """入院病情「入院前已有」→ 合并症；「非本次入院」→ 并发症。"""
    assert classify_tier("原发性高血压 3 级", "入院前已有")[0] == TIER_COMORBIDITY
    assert classify_tier("坠积性肺炎", "非本次入院")[0] == TIER_COMPLICATION


def test_classify_tier_falls_back_to_word_list_then_unknown():
    """没命中入院病情标志时按经验词表；都没命中就「未分类」，不硬塞。"""
    assert classify_tier("急性化脓性腹膜炎", "")[0] == TIER_COMPLICATION
    assert classify_tier("高血压 3 级（极高危）", "")[0] == TIER_COMORBIDITY
    tier, reason = classify_tier("某某不明确诊断", "")
    assert tier == TIER_UNKNOWN
    assert "不硬塞" in reason


def test_classify_tier_override_wins_over_everything():
    """院内对照表 / 编码员指定的归类优先级最高。"""
    tier, reason = classify_tier(
        "高血压 3 级（极高危）", "非本次入院", {"高血压 3 级（极高危）": TIER_COMPLICATION}
    )
    assert tier == TIER_COMPLICATION
    assert "院内口径指定" in reason


def test_parse_hint_overrides_reads_coder_specification():
    """编码员提示可指定归类；写错的不当指令（只是少一条人工指定）。"""
    parsed = parse_hint_overrides("肠梗阻=并发症；高血压=合并症")
    assert parsed["肠梗阻"] == TIER_COMPLICATION
    assert parsed["高血压"] == TIER_COMORBIDITY
    assert parse_hint_overrides("高血压=不存在的层") == {}
    assert parse_hint_overrides("没有等号") == {}


def test_tier_overrides_table_is_external_and_fails_loudly(tmp_path, monkeypatch):
    """归类对照表外置可更新；表坏了显式报错，不静默退回默认表。"""
    table = tmp_path / "tiers.json"
    table.write_text(json.dumps({"肠梗阻": "并发症"}), encoding="utf-8")
    monkeypatch.setenv("CF_OTHER_DIAGNOSIS_TIERS", str(table))
    assert load_tier_overrides()["肠梗阻"] == TIER_COMPLICATION

    broken = tmp_path / "broken.json"
    broken.write_text("{不是合法 JSON", encoding="utf-8")
    monkeypatch.setenv("CF_OTHER_DIAGNOSIS_TIERS", str(broken))
    with pytest.raises(ExtractionError) as err:
        load_tier_overrides()
    assert err.value.code is ErrorCode.OTHER_DIAGNOSIS_TIER_TABLE_INVALID

    wrong_shape = tmp_path / "wrong.json"
    wrong_shape.write_text(json.dumps(["并发症"]), encoding="utf-8")
    monkeypatch.setenv("CF_OTHER_DIAGNOSIS_TIERS", str(wrong_shape))
    with pytest.raises(ExtractionError) as err:
        load_tier_overrides()
    assert err.value.code is ErrorCode.OTHER_DIAGNOSIS_TIER_TABLE_INVALID


# —— 排序 ——


def test_complication_is_ordered_before_comorbidity():
    """来源顺序是「合并症在前」时，排序后并发症条目排到前面，R-C 判定满足。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎（穿孔性）", "诊断代码": "K35.9", "入院病情": "有"},
                {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.FILLED

    ordered = result.metadata["ordered"]
    assert [entry["name"] for entry in ordered] == ["急性化脓性腹膜炎", "高血压 3 级（极高危）"]
    assert [entry["tier"] for entry in ordered] == [TIER_COMPLICATION, TIER_COMORBIDITY]

    check = result.metadata["rule_checks"][0]
    assert check["verdict"] == VERDICT_OK
    assert check["basis"] == BASIS_ORDER
    assert "第十九条" in check["basis"]


def test_order_only_changes_order_never_content():
    """排序只改顺序：诊断名称、诊断代码、条目数量一概不动。"""
    rows = [
        {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
        {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
    ]
    package = make_package(diagnosis_table(rows))
    result = OtherDiagnosisOrderTool().invoke({}, package)

    ordered = result.metadata["ordered"]
    assert len(ordered) == len(rows)
    assert sorted(entry["name"] for entry in ordered) == sorted(
        row["诊断名称"] for row in rows
    )
    codes = {entry["name"]: entry["code"] for entry in ordered}
    assert codes["高血压 3 级（极高危）"] == "I10.05"
    assert codes["急性化脓性腹膜炎"] == "K35.9"
    # 候选取值 = 来源的名称（+ 代码），没有改写
    values = [candidate.value for candidate in result.payload]
    assert values == ["急性化脓性腹膜炎（K35.9）", "高血压 3 级（极高危）（I10.05）"]


def test_moved_entry_carries_article_nineteen_basis():
    """被第十九条推动位置的那条，依据标「明文」并写明条款。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    ordered = result.metadata["ordered"]
    complication = ordered[0]
    assert complication["order_basis_kind"] == "明文"
    assert complication["order_basis"] == BASIS_ORDER
    assert "第十九条" in complication["order_reason"]


def test_intra_tier_order_is_marked_as_inferred():
    """同层两条以上时，明写「沿用来源顺序、须编码员核对」（第十九条未规范同层顺序）。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
                {"诊断类型": "其他诊断", "诊断名称": "切口感染", "诊断代码": "T81.4", "入院病情": "有"},
                {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    intra = result.metadata["intra_tier"]
    assert intra["basis_kind"] == "经验推断"
    assert "未规范同层内多条诊断的相对顺序" in intra["basis"]
    assert set(intra["tiers"]) == {TIER_COMPLICATION}
    assert len(intra["tiers"][TIER_COMPLICATION]) == 2
    assert "沿用来源顺序" in intra["note"]

    # 同层内相对顺序 = 来源顺序（未调整）
    ordered = result.metadata["ordered"]
    assert [entry["name"] for entry in ordered][:2] == ["急性化脓性腹膜炎", "切口感染"]


def test_classification_basis_is_marked_as_inferred():
    """归类没有明文算子 → 归类依据标「经验推断」，并写明第十九条只管排序。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    entry = result.metadata["ordered"][0]
    assert entry["tier_basis_kind"] == "经验推断"
    assert "未给出并发症 / 合并症的判定算子" in result.metadata["classify_basis"]
    # 跨层排序的依据本身是明文
    assert result.metadata["basis"] == BASIS_ORDER


# —— 出处 ——


def test_every_entry_carries_a_replayable_anchor():
    """每条诊断都带出处：文书锚点可回放（字符区间切片 == 原文句）。"""
    package = load_case_pack(FIXTURE_DIR)
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.FILLED

    document = package.document_by_type("出院记录")
    assert document is not None
    assert len(result.metadata["ordered"]) == 2
    for candidate in result.payload:
        evidence = candidate.evidence
        assert evidence is not None
        assert evidence.doc_type == "出院记录"
        assert evidence.line_no > 0
        assert document.text[evidence.char_start : evidence.char_end] == evidence.quote
        assert evidence.quote in document.text


def test_structured_only_entry_falls_back_to_table_row_anchor():
    """只有结构化来源的条目用表行锚点（表名 + 行号 + 单元格内字符区间）。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    evidence = result.payload[0].evidence
    assert evidence is not None
    assert evidence.doc_type == "出院诊断"
    assert evidence.line_no == 1
    assert evidence.quote == "急性化脓性腹膜炎"


def test_document_evidence_wins_over_table_anchor():
    """同一条诊断在文书与结构化来源都有时，出处取文书（带原文句与字符区间）。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        ),
        documents=[
            discharge_document(
                [
                    "住院病案首页",
                    "",
                    "四、出院诊断",
                    "1. 急性化脓性阑尾炎（穿孔性）",
                    "2. 急性化脓性腹膜炎",
                ]
            )
        ],
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert len(result.metadata["ordered"]) == 1
    evidence = result.payload[0].evidence
    assert evidence is not None
    assert evidence.doc_type == "出院记录"
    assert evidence.quote == "急性化脓性腹膜炎"
    assert evidence.line_no == 5
    document = package.document_by_type("出院记录")
    assert document.text[evidence.char_start : evidence.char_end] == "急性化脓性腹膜炎"


# —— 缺编码 ——


def test_entry_without_code_falls_to_failed_with_reason():
    """缺诊断编码的条目落 failed 并带原因，不静默通过；条目仍留在排序清单里。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.FILLED

    failed = [c for c in result.payload if c.status is FieldStatus.FAILED]
    assert len(failed) == 1
    assert failed[0].value is None
    assert failed[0].basis == BASIS_CODE
    assert "缺诊断编码" in failed[0].note
    assert "不静默通过" in failed[0].note
    assert failed[0].needs_adjudication is True
    # 条目本身仍在排序清单里（排序只改顺序，不删条目）
    assert "急性化脓性腹膜炎" in result.metadata["missing_code_entries"]
    assert len(result.metadata["ordered"]) == 2


def test_all_entries_without_code_fail_the_whole_column():
    """每条都缺诊断编码 → 本栏落 failed（无可用条目），不静默留空。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.OTHER_DIAGNOSIS_CODE_MISSING.value
    assert "名称与代码须同时填报" in result.metadata["reason"]
    assert result.metadata["missing_code_entries"] == ["急性化脓性腹膜炎"]


def test_placeholder_code_is_treated_as_missing():
    """占位垃圾值（NULL 等）不算诊断编码。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "NULL", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.OTHER_DIAGNOSIS_CODE_MISSING.value


# —— 三态 ——


def test_no_other_diagnosis_is_absent_not_failed():
    """包里没有其他诊断 → absent（来源中确无），不是失败。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎（穿孔性）", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.ABSENT
    assert "没有其他诊断" in result.metadata["reason"]


def test_broken_source_is_failed_with_original_code():
    """来源读不动 → failed，沿用原错误码（不换成「确无」）。"""
    broken = diagnosis_table([], name="出院诊断")
    broken.status = "failed"
    broken.missing_columns = ["诊断名称"]
    package = make_package(broken)
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.COLUMN_MISSING.value
    assert "读不动的来源不是「没有其他诊断」" in result.metadata["reason"]
    assert result.metadata["source_failures"][0]["error_code"] == ErrorCode.COLUMN_MISSING.value


def test_rule_is_undecidable_when_only_one_tier_present():
    """只有一类条目时，第十九条无从违反 → 判「判不了」，不假装核对过。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    check = result.metadata["rule_checks"][0]
    assert check["verdict"] == VERDICT_UNKNOWN
    assert "判不了" in check["reason"]


# —— 不自动选定 ——


def test_tool_does_not_auto_select():
    """工具只给顺序建议：不自动选定、不填字段、不提交。"""
    package = make_package(
        diagnosis_table(
            [
                {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05", "入院病情": "入院前已有"},
                {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
            ]
        )
    )
    result = OtherDiagnosisOrderTool().invoke({}, package)
    assert result.metadata["auto_selected"] is False
    # 候选状态止于候选层（没有 confirmed / submitted 之类）
    for candidate in result.payload:
        assert candidate.status in (FieldStatus.FILLED, FieldStatus.FAILED)


def test_tool_is_registered_by_name_key():
    """工具按名字键登记在默认注册表里（惰性，取用时才实例化）。"""
    registry = build_default_registry()
    assert "other_diagnosis_order" in registry.visible_names()
    assert registry.instantiated_count == 0
    tool = registry.get("other_diagnosis_order")
    assert tool.name == "other_diagnosis_order"


# —— CLI 端到端 ——


def test_cli_other_diagnosis_writes_sort_list_and_rule_json(tmp_path):
    """CLI 跑通：排序清单 CSV + 规则判定 JSON 落盘，且不自动选定。"""
    from frontpage_fill.cli import main

    out_dir = tmp_path / "out"
    code = main(
        [
            "other-diagnosis",
            "--case",
            str(FIXTURE_DIR),
            "--out",
            str(out_dir),
        ]
    )
    assert code == 0
    csv_path = out_dir / "other-diagnosis-order.csv"
    json_path = out_dir / "other-diagnosis-order.json"
    assert csv_path.exists()
    assert json_path.exists()

    content = csv_path.read_text(encoding="utf-8-sig")
    assert "急性化脓性腹膜炎" in content
    assert "高血压 3 级（极高危）" in content
    assert "并发症" in content
    assert "合并症" in content

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["auto_selected"] is False
    assert payload["rule_checks"][0]["verdict"] == VERDICT_OK
    assert len(payload["ordered"]) == 2
