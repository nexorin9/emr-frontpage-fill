"""取材工具④口径护栏的验收用例（首页主诊断 ≠ 医保结算清单主诊断）。

锁住本任务的四条不变量：

1. **清单口径取值不得回填首页**：入站包里带了医保结算清单时，清单里的主诊断
   既不作为首页主诊断候选，也不替换任何首页侧取值（依据
   ``domain/dictionaries/医保结算清单字段规范.md §4``：清单主诊断依据住院诊疗
   过程，首页主诊断依据病情最复杂/资源消耗最多）。
2. **冲突并列、交人工裁定**：两侧取值不同就把两份值并列列出，附各自出处与依据；
   本工具不自动择一、不产出候选值。
3. **护栏不改字段取值逻辑**：首页侧候选原样通过（值 / 出处 / 置信都不动）；
   没有清单来源时护栏不误拦任何东西。
4. **拦截理由写进审计行**：被拦下的取值在逐字段审计行里留一行，写清动作
   （口径拦截）、依据（文件 + 文号 + 条款）与拦截理由。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator
from frontpage_fill.agent.registry import build_default_registry
from frontpage_fill.audit.ledger import AuditLedger
from frontpage_fill.cli import run_extract
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import (
    CasePackage,
    Evidence,
    FieldCandidate,
    FieldStatus,
    SourceOutcome,
    SourceResult,
    StructuredTable,
)
from frontpage_fill.tools.guardrail import (
    BASIS_CALIBER,
    GuardrailTool,
    audit_rows_from_metadata,
    guard_candidates,
    is_settlement_list_source,
    mark_adjudication,
    normalize_caliber_value,
)
from frontpage_fill.tools.structured_source import StructuredSourceTool

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"

# 两套口径给出的**不同**主诊断：清单按住院诊疗过程，首页按病情最复杂 / 资源消耗最多。
SETTLEMENT_DIAGNOSIS = "急性化脓性腹膜炎"
HOMEPAGE_DIAGNOSIS = "急性化脓性阑尾炎（穿孔性）"
HOMEPAGE_CODE = "K35.9"
SETTLEMENT_CODE = "K35.3"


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
    """造一张结构化来源表（行号写进 __meta__，与文件投递适配器同形）。"""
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


def settlement_table(status: str = "filled") -> StructuredTable:
    """医保结算清单导出（清单口径：主诊断按住院诊疗过程）。"""
    return make_table(
        "医保结算清单.csv",
        ["住院号", "诊断类型", "诊断名称", "诊断代码"],
        [
            {
                "住院号": "住院号示例-001",
                "诊断类型": "主要诊断",
                "诊断名称": SETTLEMENT_DIAGNOSIS,
                "诊断代码": SETTLEMENT_CODE,
            }
        ],
        doc_id="医保结算清单.csv",
        status=status,
        missing_columns=[] if status == "filled" else ["诊断名称"],
    )


def homepage_table() -> StructuredTable:
    """住院病案首页导出表（首页口径：主诊断按病情最复杂 / 资源消耗最多）。"""
    return make_table(
        "住院病案首页（结构化导出）",
        ["住院号", "病案号", "诊断类型", "诊断名称", "诊断代码"],
        [
            {
                "住院号": "住院号示例-001",
                "病案号": "病案号示例-001",
                "诊断类型": "主要诊断",
                "诊断名称": HOMEPAGE_DIAGNOSIS,
                "诊断代码": HOMEPAGE_CODE,
            }
        ],
    )


def make_package(*tables: StructuredTable) -> CasePackage:
    package = CasePackage(source_kind="file_drop")
    package.tables.extend(tables)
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
                    row_count=0,
                    missing_columns=list(table.missing_columns),
                    error_code=ErrorCode.COLUMN_MISSING.value,
                    message="缺列：诊断名称；不从残缺文件推断任何值",
                )
            )
    return package


@pytest.fixture()
def mixed_package() -> CasePackage:
    """既有医保结算清单、又有首页导出表的一份病历包。"""
    return make_package(settlement_table(), homepage_table())


@pytest.fixture()
def homepage_only_package() -> CasePackage:
    """只有首页导出表（没有清单来源）。"""
    return make_package(homepage_table())


# —— 1. 清单口径取值被拒用于回填首页 ——


def test_settlement_primary_diagnosis_is_not_used_for_homepage(mixed_package: CasePackage) -> None:
    """清单里的主诊断不得成为首页主诊断候选。"""
    result = StructuredSourceTool().invoke({"kind": "diagnosis", "role": "primary"}, mixed_package)

    assert result.analysis_status is FieldStatus.FILLED
    values = [candidate.value for candidate in result.payload]
    assert values, "首页口径的主要诊断必须照常取到"
    assert all(SETTLEMENT_DIAGNOSIS not in (value or "") for value in values)
    assert any(HOMEPAGE_DIAGNOSIS in (value or "") for value in values)

    notes = result.metadata.get("notes") or []
    assert any("已排除医保结算清单来源" in note for note in notes)


def test_settlement_source_is_not_picked_as_homepage_source(mixed_package: CasePackage) -> None:
    """清单表即使排版与首页表同形，也不被认成首页诊断来源。"""
    from frontpage_fill.tools.structured_source import SOURCE_SPECS

    selected = StructuredSourceTool()._select(mixed_package, SOURCE_SPECS["diagnosis"])

    assert selected.table is not None
    assert selected.table.name == "住院病案首页（结构化导出）"
    assert [table.name for table in selected.excluded] == ["医保结算清单.csv"]


def test_settlement_candidate_is_blocked_by_the_gate() -> None:
    """清单来源的候选进不了首页受护字段，且拦截留痕。"""
    candidate = FieldCandidate(
        field_name="主要诊断",
        value=SETTLEMENT_DIAGNOSIS,
        status=FieldStatus.FILLED,
        evidence=Evidence(
            doc_type="医保结算清单.csv",
            doc_id="医保结算清单.csv",
            line_no=3,
            char_start=0,
            char_end=len(SETTLEMENT_DIAGNOSIS),
            quote=SETTLEMENT_DIAGNOSIS,
        ),
        source_tool="structured_source",
    )

    kept, blocked = guard_candidates([candidate], CasePackage())

    assert kept == []
    assert len(blocked) == 1
    assert blocked[0]["field_name"] == "主要诊断"
    assert blocked[0]["blocked_value"] == SETTLEMENT_DIAGNOSIS
    assert blocked[0]["blocked_source"] == "医保结算清单.csv"
    assert "不得用于回填" in blocked[0]["reason"]
    assert "医保结算清单字段规范.md" in blocked[0]["basis"]


def test_guardrail_refuses_to_produce_a_homepage_candidate(mixed_package: CasePackage) -> None:
    """护栏自己不产出候选值（不改字段取值逻辑）。"""
    result = GuardrailTool().invoke({"field_name": "主要诊断"}, mixed_package)

    assert result.analysis_status is FieldStatus.FILLED
    assert result.payload == []


# —— 2. 冲突并列，交人工裁定 ——


def test_conflict_lists_both_values_side_by_side(mixed_package: CasePackage) -> None:
    """两侧取值不同 → 并列列出，各自带出处；不自动择一。"""
    result = GuardrailTool().invoke({"field_name": "主要诊断"}, mixed_package)

    assert result.metadata["guardrail_state"] == "conflict"
    conflicts = result.metadata["conflicts"]
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["settlement_value"] == SETTLEMENT_DIAGNOSIS
    assert conflict["homepage_value"].startswith(HOMEPAGE_DIAGNOSIS)
    assert conflict["settlement_source"] == "医保结算清单.csv"
    assert conflict["homepage_source"] == "住院病案首页（结构化导出）"
    assert conflict["settlement_locator"] and conflict["homepage_locator"]
    assert conflict["same_value"] is False
    assert "医保结算清单字段规范.md §4" in conflict["basis"]
    assert "医保办发〔2021〕34号" in conflict["basis"]
    assert "不自动择一" in conflict["resolution"]


def test_conflict_is_reported_even_when_homepage_side_is_missing() -> None:
    """只有清单来源、没有首页口径来源时：拦截且并列，首页侧留空待人工补齐。"""
    package = make_package(settlement_table())

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    assert result.metadata["guardrail_state"] == "blocked"
    conflicts = result.metadata["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["settlement_value"] == SETTLEMENT_DIAGNOSIS
    assert conflicts[0]["homepage_value"] == ""
    assert conflicts[0]["homepage_source"] == ""


def test_same_value_on_both_sides_is_not_a_conflict(mixed_package: CasePackage) -> None:
    """两侧取值相同：不算冲突，但仍按来源口径拦截清单取值。"""
    table = homepage_table()
    table.rows[0]["诊断名称"] = SETTLEMENT_DIAGNOSIS
    package = make_package(settlement_table(), table)

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    assert result.metadata["guardrail_state"] == "consistent"
    assert result.metadata["conflicts"] == []
    assert len(result.metadata["blocked"]) == 1
    assert result.metadata["blocked"][0]["blocked_value"] == SETTLEMENT_DIAGNOSIS


# —— 3. 护栏不误拦正常首页候选 ——


def test_guardrail_does_not_block_normal_homepage_candidates(homepage_only_package: CasePackage) -> None:
    """包里没有清单来源 → 护栏无事可拦，且不碰任何首页候选。"""
    result = GuardrailTool().invoke({"field_name": "主要诊断"}, homepage_only_package)

    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["guardrail_state"] == "not_applicable"
    assert result.metadata["conflicts"] == []
    assert result.metadata["blocked"] == []
    assert result.metadata["audit_rows"] == []

    candidates = StructuredSourceTool().invoke(
        {"kind": "diagnosis", "role": "primary"}, homepage_only_package
    ).payload
    kept, blocked = guard_candidates(candidates, homepage_only_package)
    assert blocked == []
    assert [c.value for c in kept] == [c.value for c in candidates]
    assert kept[0] is candidates[0]  # 原样通过：不是复制一份


def test_guardrail_rejects_unsupported_field(homepage_only_package: CasePackage) -> None:
    """护栏只覆盖主要诊断 / 主要手术；别的字段显式报能力缺口（E2007）。"""
    with pytest.raises(ExtractionError) as excinfo:
        GuardrailTool().invoke({"field_name": "离院方式"}, homepage_only_package)

    assert excinfo.value.code is ErrorCode.TOOL_ELEMENT_UNSUPPORTED


# —— 4. 拦截理由写进审计行 ——


def test_interception_reason_is_written_to_audit_row(mixed_package: CasePackage) -> None:
    """被拦下的取值在审计行里留一行：动作、依据、拦截理由齐全。"""
    result = GuardrailTool().invoke({"field_name": "主要诊断"}, mixed_package)

    rows = audit_rows_from_metadata(result.metadata)
    assert len(rows) == 1
    row = rows[0]
    assert row.field_name == "主要诊断"
    assert row.action == "口径拦截"
    assert row.status == "blocked"
    assert row.candidate_value == SETTLEMENT_DIAGNOSIS
    assert row.field_value == ""  # 没被采用 → 最终值空
    assert row.source_doc == "医保结算清单.csv"
    assert "不得用于回填病案首页主要诊断" in row.change_reason
    assert "住院诊疗过程" in row.change_reason
    assert "病情最复杂" in row.change_reason
    assert row.basis == BASIS_CALIBER


def test_audit_rows_can_be_exported(mixed_package: CasePackage, tmp_path: Path) -> None:
    """护栏行能直接进审计台账并导出 CSV（列名与全产品一致）。"""
    result = GuardrailTool().invoke({"field_name": "主要诊断"}, mixed_package)

    ledger = AuditLedger()
    ledger.extend(audit_rows_from_metadata(result.metadata))
    csv_path = ledger.to_csv(tmp_path / "audit.csv")

    text = csv_path.read_text(encoding="utf-8-sig")
    assert "口径拦截" in text
    assert SETTLEMENT_DIAGNOSIS in text
    assert "医保结算清单字段规范.md" in text


# —— 5. 失败不静默 ——


def test_failed_settlement_source_is_not_silently_absent() -> None:
    """清单来源整源失败 → 护栏落 failed（沿用适配层登记的原错误码），不写成 absent。"""
    package = make_package(settlement_table(status="failed"))

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.COLUMN_MISSING.value
    assert "口径无法核对" in result.metadata["reason"]


# —— 6. 编排层落点 ——


def test_orchestrator_keeps_homepage_candidate_and_notes_exclusion(mixed_package: CasePackage) -> None:
    """编排跑完：首页主诊断来自首页来源，清单来源被排除且留痕。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
    )

    state = orchestrator.run(mixed_package)

    values = [c.value for c in state.candidates if c.field_name == "主要诊断"]
    assert values
    assert all(SETTLEMENT_DIAGNOSIS not in (value or "") for value in values)
    notes = [note for call in state.tool_calls for note in (call.get("notes") or [])]
    assert any("已排除医保结算清单来源" in note for note in notes)


# —— 7. 口径归一与来源识别 ——


def test_caliber_values_are_normalised_before_comparison() -> None:
    """两侧取值带不带 ICD 编码括注，归一后仍能判为同值。"""
    assert normalize_caliber_value("急性化脓性阑尾炎（穿孔性）（K35.9）") == HOMEPAGE_DIAGNOSIS
    assert normalize_caliber_value("急性化脓性阑尾炎（穿孔性）") == HOMEPAGE_DIAGNOSIS
    assert normalize_caliber_value(" 急性化脓性阑尾炎 （穿孔性） ") == HOMEPAGE_DIAGNOSIS


def test_settlement_source_recognition() -> None:
    """结算清单来源按表名 / 文件名识别；首页导出表不算。"""
    assert is_settlement_list_source("医保结算清单.csv") is True
    assert is_settlement_list_source("医疗保障基金结算清单（202603）") is True
    assert is_settlement_list_source("V_SETTLEMENT_LIST") is True
    assert is_settlement_list_source("住院病案首页（结构化导出）") is False
    assert is_settlement_list_source("出院诊断.csv") is False


def test_guardrail_is_registered_under_a_name_key() -> None:
    """护栏在默认注册表里有名字键（模型可按名调用）。"""
    registry = build_default_registry()

    assert "guardrail" in registry.visible_names()
    assert registry.get("guardrail").name == "guardrail"


# —— 8. 真实文件投递路径 ——


def _write_pack(pack: Path) -> Path:
    """造一份真实形态的病历包：首页导出表 + 医保结算清单导出表。"""
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "出院诊断.csv").write_text(
        "住院号,诊断类型,诊断名称,诊断代码\n"
        f"住院号示例-001,主要诊断,{HOMEPAGE_DIAGNOSIS},{HOMEPAGE_CODE}\n",
        encoding="utf-8",
    )
    (pack / "医保结算清单.csv").write_text(
        "住院号,诊断类型,诊断名称,诊断代码\n"
        f"住院号示例-001,主要诊断,{SETTLEMENT_DIAGNOSIS},{SETTLEMENT_CODE}\n",
        encoding="utf-8",
    )
    return pack


def test_file_delivery_path_detects_caliber_conflict(tmp_path: Path) -> None:
    """真实文件投递：清单 CSV 进包后，护栏抓得到口径混用且清单取值不回填首页。"""
    pack = _write_pack(tmp_path / "pack")

    package = load_case_pack(pack)

    assert [table.name for table in package.tables] == ["出院诊断.csv", "医保结算清单.csv"]
    assert package.failed_sources() == []  # 清单不是首页导出表，不该被判「缺列」

    candidates = StructuredSourceTool().invoke(
        {"kind": "diagnosis", "role": "primary"}, package
    ).payload
    assert candidates
    assert all(SETTLEMENT_DIAGNOSIS not in (c.value or "") for c in candidates)

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)
    assert result.metadata["guardrail_state"] == "conflict"
    assert result.metadata["conflicts"][0]["settlement_source"] == "医保结算清单.csv"
    assert result.metadata["conflicts"][0]["settlement_locator"]  # 带行号与字符区间


def test_cli_reports_caliber_conflict(tmp_path: Path) -> None:
    """运维通道跑一遍：口径冲突写进产物文件并在终端报出来。"""
    pack = _write_pack(tmp_path / "pack")
    out_dir = tmp_path / "out"

    code = run_extract(pack, out_dir)

    assert code == 0
    guard = json.loads((out_dir / "caliber-guardrail.json").read_text(encoding="utf-8"))
    assert guard["guardrail_state"] == "conflict"
    assert guard["conflicts"][0]["settlement_value"] == SETTLEMENT_DIAGNOSIS
    assert guard["blocked"][0]["blocked_value"] == SETTLEMENT_DIAGNOSIS
    assert guard["audit_rows"][0]["action"] == "口径拦截"

    trace = json.loads((out_dir / "extraction-trace.json").read_text(encoding="utf-8"))
    assert trace["guardrail"]["guardrail_state"] == "conflict"


# —— 9. 清单以文书形态入站（医保办回传的清单节选） ——
#
# 现场最常见的形态不是「医保结算清单.csv」，而是医保办回传的一段清单节选文本。
# 只认表形态的护栏在这种包里会「什么都没查」——等于没有护栏。


SETTLEMENT_DOC_TEXT = "\n".join(
    [
        "医疗保障基金结算清单（住院诊疗信息节选）",
        "住院号：住院号示例-001  清单流水号：清单流水号示例-001",
        f"主要诊断：{SETTLEMENT_DIAGNOSIS}",
        "其他诊断：高血压 3 级（极高危）、2 型糖尿病",
        "离院方式：转院",
    ]
)


def _write_doc_pack(pack: Path) -> Path:
    """造一份真实形态的病历包：首页导出表 + 医保结算清单**节选文书**。"""
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "出院诊断.csv").write_text(
        "住院号,诊断类型,诊断名称,诊断代码\n"
        f"住院号示例-001,主要诊断,{HOMEPAGE_DIAGNOSIS},{HOMEPAGE_CODE}\n",
        encoding="utf-8",
    )
    (pack / "医保结算清单.txt").write_text(SETTLEMENT_DOC_TEXT, encoding="utf-8")
    return pack


def test_settlement_list_in_document_form_is_recognised(tmp_path: Path) -> None:
    """清单以文书形态入站：护栏照样认得，并报出口径冲突。"""
    package = load_case_pack(_write_doc_pack(tmp_path / "pack"))

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["guardrail_state"] == "conflict"
    conflict = result.metadata["conflicts"][0]
    assert conflict["settlement_value"] == SETTLEMENT_DIAGNOSIS
    assert conflict["settlement_source"] == "医保结算清单.txt"
    assert "第 3 行" in conflict["settlement_locator"]


def test_settlement_document_anchor_is_replayable(tmp_path: Path) -> None:
    """文书口径取值的锚点可回放：doc.text[char_start:char_end] == 原文句。"""
    package = load_case_pack(_write_doc_pack(tmp_path / "pack"))

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    conflict = result.metadata["conflicts"][0]
    doc = next(d for d in package.documents if d.doc_id == "医保结算清单.txt")
    start = conflict["settlement_locator"].split("字符 ")[1].split("-")[0]
    end = conflict["settlement_locator"].split("字符 ")[1].split("-")[1]
    assert doc.text[int(start) : int(end)] == conflict["settlement_quote"]
    assert conflict["settlement_quote"] == SETTLEMENT_DIAGNOSIS


def test_settlement_document_other_diagnosis_line_is_not_mistaken(tmp_path: Path) -> None:
    """清单里「其他诊断」那一行不能被当成主要诊断取走。"""
    package = load_case_pack(_write_doc_pack(tmp_path / "pack"))

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    conflict = result.metadata["conflicts"][0]
    assert conflict["settlement_value"] == SETTLEMENT_DIAGNOSIS
    assert "高血压" not in conflict["settlement_value"]
    assert "2 型糖尿病" not in conflict["settlement_value"]


def test_failed_settlement_document_is_not_silently_skipped(tmp_path: Path) -> None:
    """清单节选编码不可解码 → 护栏落 failed，不当成「包里没有清单」。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "出院诊断.csv").write_text(
        "住院号,诊断类型,诊断名称,诊断代码\n"
        f"住院号示例-001,主要诊断,{HOMEPAGE_DIAGNOSIS},{HOMEPAGE_CODE}\n",
        encoding="utf-8",
    )
    (pack / "医保结算清单.txt").write_bytes(b"\x81\x20\xff\xfe")

    package = load_case_pack(pack)

    result = GuardrailTool().invoke({"field_name": "主要诊断"}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"]
    assert "口径无法核对" in result.metadata["reason"]


# —— 10. 口径冲突 → 交人工裁定（不自动择一） ——


def test_conflicted_field_is_marked_for_adjudication(tmp_path: Path) -> None:
    """口径冲突的栏位：候选值不动，但标成「须人工裁定」。"""
    package = load_case_pack(_write_doc_pack(tmp_path / "pack"))

    candidates = StructuredSourceTool().invoke(
        {"kind": "diagnosis", "role": "primary"}, package
    ).payload

    findings = GuardrailTool().findings(package, "主要诊断")
    marked, conflict = mark_adjudication(candidates, findings)

    assert conflict["needs_adjudication"] is True
    assert all(c.needs_adjudication for c in marked if c.field_name == "主要诊断")
    # 值 / 出处 / 置信一个都不动 —— 护栏只加标记，不换值。
    for before, after in zip(candidates, marked):
        assert after.value == before.value
        assert after.confidence == before.confidence
        assert after.evidence == before.evidence
    assert any("两份取值并列" in c.note for c in marked)


def test_orchestrator_marks_conflicted_field_and_records_conflict(tmp_path: Path) -> None:
    """编排跑完：冲突栏被标成须人工裁定，冲突记录进轨迹（只记一次）。"""
    package = load_case_pack(_write_doc_pack(tmp_path / "pack"))

    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
    )
    state = orchestrator.run(package)

    values = [c.value for c in state.candidates if c.field_name == "主要诊断"]
    assert values
    assert all(SETTLEMENT_DIAGNOSIS not in (value or "") for value in values)
    assert all(c.needs_adjudication for c in state.candidates if c.field_name == "主要诊断")
    assert len(state.conflicts) == 1
    assert state.conflicts[0]["field_name"] == "主要诊断"
    assert state.conflicts[0]["settlement_value"] == SETTLEMENT_DIAGNOSIS


def test_homepage_only_package_is_not_marked(tmp_path: Path) -> None:
    """包里没有清单 → 不标裁定（护栏不误拦）。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "出院诊断.csv").write_text(
        "住院号,诊断类型,诊断名称,诊断代码\n"
        f"住院号示例-001,主要诊断,{HOMEPAGE_DIAGNOSIS},{HOMEPAGE_CODE}\n",
        encoding="utf-8",
    )
    package = load_case_pack(pack)

    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
    )
    state = orchestrator.run(package)

    assert state.conflicts == []
    assert all(
        not c.needs_adjudication for c in state.candidates if c.field_name == "主要诊断"
    )


def test_cli_marks_conflicted_candidates_in_csv(tmp_path: Path) -> None:
    """运维通道：候选 CSV 标出哪一栏须人工裁定。"""
    pack = _write_doc_pack(tmp_path / "pack")
    out_dir = tmp_path / "out"

    code = run_extract(pack, out_dir)

    assert code == 0
    text = (out_dir / "frontpage-candidates.csv").read_text(encoding="utf-8-sig")
    assert "口径冲突" in text
    assert "是（须人工裁定）" in text
    trace = json.loads((out_dir / "extraction-trace.json").read_text(encoding="utf-8"))
    assert trace["conflicts"][0]["field_name"] == "主要诊断"
    assert any(c.get("needs_adjudication") for c in trace["candidates"])
