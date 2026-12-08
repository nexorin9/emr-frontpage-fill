"""取材工具⑤跨来源一致性比对的验收用例（同一要素在多份来源之间是否自洽）。

锁住本任务的六条不变量：

1. **一致 → 合并来源并提升置信**：结构化来源与文书给出同一取值时，合成一条
   候选，来源清单合并，置信上浮；
2. **冲突 → 两份取值并列交人工**：两个来源给出互斥结论时，冲突清单列出各自
   取值与出处，工具**不产出候选值**（不自动择一）；
3. **单源 → 标「单源」不判冲突**：只有一处来源有值时保留较低置信，
   明确不判为冲突（只有一处有值不等于错）；
4. **限定词互斥**：同一部位上「开放性 / 闭合性」这类互斥限定词报冲突；
5. **最终报告与主栏位矛盾**：病理 / 影像结论支持的是出院诊断里的另一条时，
   主次取舍交人工；
6. **锚点与失败不静默**：每条取值都能回放到原文句；来源取不动时登记失败，
   不静默当成「一致」。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import (
    CasePackage,
    Document,
    Evidence,
    FieldCandidate,
    FieldStatus,
    SourceOutcome,
    SourceResult,
    StructuredTable,
)
from frontpage_fill.tools.consistency import (
    CONSISTENCY_STATE_KEY,
    ConsistencyTool,
    normalize_claim,
    qualify_conflict,
    relate_values,
)

# —— 构造工具 ——


def make_table(
    name: str,
    columns: list[str],
    rows: list[dict],
    *,
    doc_id: str | None = None,
) -> StructuredTable:
    """造一张结构化来源表（行号写进 __meta__，与文件投递适配器同形）。"""
    table = StructuredTable(
        name=name,
        doc_id=doc_id or name,
        columns=list(columns),
        rows=[dict(row) for row in rows],
        status="filled",
    )
    for index, row in enumerate(table.rows):
        row.setdefault("__meta__", {"table_name": name, "doc_id": table.doc_id, "row_no": index + 1})
    return table


def diagnosis_table(rows: list[dict], *, name: str = "出院诊断.csv") -> StructuredTable:
    """出院诊断表（结构化来源）。"""
    return make_table(
        name,
        ["住院号", "诊断类型", "诊断名称", "诊断代码"],
        [{"住院号": "住院号示例-001", **row} for row in rows],
    )


def discharge_record(diagnoses: list[str], *, doc_id: str = "出院记录.txt") -> Document:
    """出院记录（文书来源）——真实形态：分节 + 编号诊断。"""
    lines = [
        "住院病案·出院记录",
        "住院号：住院号示例-001",
        "一、入院情况",
        "患者因腹痛入院。",
        "二、诊疗经过",
        "予对症治疗后好转。",
        "三、出院诊断",
    ]
    lines.extend(f"{index}. {text}" for index, text in enumerate(diagnoses, start=1))
    lines.extend(["四、出院医嘱", "出院带药，随门诊复诊。"])
    return Document(
        doc_type="出院记录",
        doc_id=doc_id,
        text="\n".join(lines) + "\n",
        encoding="utf-8",
    )


def pathology_report(diagnosis: str, *, doc_id: str = "病理报告.txt") -> Document:
    """病理报告（报告接口来源的正文）。"""
    text = "\n".join(
        [
            "病理报告",
            "标本名称：胃根治标本",
            "镜下描述：肿瘤呈梭形细胞，束状排列。",
            f"病理诊断：{diagnosis}",
        ]
    )
    return Document(doc_type="病理报告", doc_id=doc_id, text=text + "\n", encoding="utf-8")


def imaging_report(diagnosis: str, *, doc_id: str = "影像报告.txt") -> Document:
    """影像报告（报告接口来源的正文）。"""
    text = "\n".join(
        [
            "头颅 CT 报告",
            "影像所见：右侧硬膜下新月形高密度影。",
            f"影像诊断：{diagnosis}",
        ]
    )
    return Document(doc_type="影像报告", doc_id=doc_id, text=text + "\n", encoding="utf-8")


def make_package(
    *,
    tables: list[StructuredTable] | None = None,
    documents: list[Document] | None = None,
    failed_sources: list[SourceResult] | None = None,
) -> CasePackage:
    """造一份病历包（内部结构与三路取数适配层产出同形）。"""
    package = CasePackage(source_kind="file_drop")
    package.tables.extend(tables or [])
    package.documents.extend(documents or [])
    for table in package.tables:
        package.source_results.append(
            SourceResult(
                source_name=table.name,
                status=SourceOutcome.FILLED,
                row_count=len(table.rows),
            )
        )
    package.source_results.extend(failed_sources or [])
    return package


@pytest.fixture()
def consistent_package() -> CasePackage:
    """两个来源给出同一主诊断。"""
    return make_package(
        tables=[
            diagnosis_table(
                [
                    {"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎", "诊断代码": "K35.9"},
                    {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.3"},
                ]
            )
        ],
        documents=[discharge_record(["急性化脓性阑尾炎", "急性化脓性腹膜炎"])],
    )


@pytest.fixture()
def conflicting_package() -> CasePackage:
    """两个来源给出互斥的主诊断。"""
    return make_package(
        tables=[
            diagnosis_table(
                [{"诊断类型": "主要诊断", "诊断名称": "胃癌", "诊断代码": "C16000"}]
            )
        ],
        documents=[discharge_record(["急性化脓性腹膜炎"])],
    )


@pytest.fixture()
def single_source_package() -> CasePackage:
    """只有文书一处来源有值（无旁证）。"""
    return make_package(documents=[discharge_record(["急性化脓性阑尾炎"])])


# —— 1. 一致：合并来源并提升置信 ——


def test_same_value_from_two_sources_yields_one_merged_candidate(consistent_package: CasePackage) -> None:
    """同值两源 → 一致候选，来源合并、置信上浮。"""
    findings = ConsistencyTool().findings(consistent_package, "主要诊断")

    assert findings.state == "consistent"
    assert not findings.has_conflict

    merged = [item for item in findings.merged_sources if item["normalized"] == normalize_claim("急性化脓性阑尾炎")]
    assert len(merged) == 1
    item = merged[0]
    assert item["source_count"] == 2
    assert item["corroborated"] is True
    assert {source["source_class"] for source in item["sources"]} == {"结构化来源", "文书"}
    assert item["confidence"] > 0.9  # 高于单源上限 0.65，也高于结构化来源本身的 0.9

    result = ConsistencyTool().invoke({"field_name": "主要诊断"}, consistent_package)
    assert result.analysis_status is FieldStatus.FILLED
    values = [candidate.value for candidate in result.payload]
    assert len(values) == 1
    assert values[0] == "急性化脓性阑尾炎"
    assert "跨来源一致" in result.payload[0].note


def test_consistency_keeps_diagnosis_code_out_of_the_value(consistent_package: CasePackage) -> None:
    """结构化来源的取值带 ICD 编码，合并后首页栏位取名称（编码归诊断代码栏）。"""
    result = ConsistencyTool().invoke({"field_name": "主要诊断"}, consistent_package)

    assert result.payload[0].value == "急性化脓性阑尾炎"
    assert "K35.9" not in result.payload[0].value


# —— 2. 冲突：两份取值并列交人工，不自动取值 ——


def test_different_values_from_two_sources_produce_conflict_without_auto_choice(
    conflicting_package: CasePackage,
) -> None:
    """异值两源 → 冲突清单列出两份取值与各自出处，且不产出候选值。"""
    findings = ConsistencyTool().findings(conflicting_package, "主要诊断")

    assert findings.state == "conflict"
    assert findings.has_conflict
    conflict = findings.conflicts[0]
    assert conflict["kind"] == "跨来源取值互斥"
    assert conflict["field_name"] == "主要诊断"
    values = {item["value"] for item in conflict["values"]}
    assert values == {"胃癌", "急性化脓性腹膜炎"}
    assert conflict["needs_adjudication"] is True
    assert "不自动择一" in conflict["resolution"]
    # 每份取值都带自己的出处
    for item in conflict["values"]:
        assert item["locator"]
        assert item["source_name"]

    result = ConsistencyTool().invoke({"field_name": "主要诊断"}, conflicting_package)
    assert result.analysis_status is FieldStatus.FILLED
    assert result.payload == [], "冲突状态下工具不得产出候选值（不替编码员择一）"
    assert result.metadata["consistency_state"] == "conflict"


def test_conflict_marks_candidates_for_human_adjudication(conflicting_package: CasePackage) -> None:
    """冲突时该栏候选标「须人工裁定」，值与出处都不动。"""
    from frontpage_fill.tools.consistency import mark_consistency

    findings = ConsistencyTool().findings(conflicting_package, "主要诊断")
    candidates = [
        FieldCandidate(
            field_name="主要诊断",
            value="胃癌",
            status=FieldStatus.FILLED,
            evidence=Evidence(
                doc_type="出院诊断.csv",
                doc_id="出院诊断.csv",
                line_no=1,
                char_start=0,
                char_end=2,
                quote="胃癌",
            ),
            confidence=0.9,
            source_tool="structured_source",
        )
    ]

    marked, conflicts = mark_consistency(candidates, findings)

    assert conflicts
    assert marked[0].needs_adjudication is True
    assert marked[0].value == "胃癌", "冲突不得改动取值"
    assert "跨来源冲突待人工裁定" in marked[0].note
    assert marked[0].evidence is not None and marked[0].evidence.quote == "胃癌"


# —— 3. 单源：标「单源」并保留较低置信，不判为冲突 ——


def test_single_source_is_marked_and_kept_at_lower_confidence(single_source_package: CasePackage) -> None:
    """只有一处来源有值 → 标「单源」，置信压低，但不判为冲突。"""
    findings = ConsistencyTool().findings(single_source_package, "主要诊断")

    assert findings.state == "single_source"
    assert not findings.has_conflict
    assert findings.conflicts == []

    result = ConsistencyTool().invoke({"field_name": "主要诊断"}, single_source_package)
    assert result.analysis_status is FieldStatus.FILLED
    candidate = result.payload[0]
    assert candidate.value == "急性化脓性阑尾炎"
    assert "单源" in candidate.note
    assert candidate.confidence <= 0.65


def test_single_source_does_not_block_convergence(single_source_package: CasePackage) -> None:
    """单源不是冲突：编排照常收敛，这一栏仍进候选。"""
    from frontpage_fill.agent.orchestrator import ExtractionOrchestrator
    from frontpage_fill.agent.registry import build_default_registry

    state = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
    ).run(single_source_package)

    assert state.converged is True
    assert state.source_conflicts == []
    assert any(c.field_name == "主要诊断" for c in state.candidates)


# —— 4. 限定词互斥 ——


def test_mutually_exclusive_qualifiers_on_same_site_are_reported() -> None:
    """同一部位上「开放性 / 闭合性」互斥 → 报冲突交人工。"""
    package = make_package(
        tables=[
            diagnosis_table(
                [
                    {"诊断类型": "主要诊断", "诊断名称": "创伤性硬膜下血肿", "诊断代码": "S06000"},
                    {"诊断类型": "其他诊断", "诊断名称": "开放性颅骨骨折", "诊断代码": "S02100"},
                    {"诊断类型": "其他诊断", "诊断名称": "闭合性颅脑损伤", "诊断代码": "S06900"},
                ]
            )
        ],
        documents=[discharge_record(["创伤性硬膜下血肿", "开放性颅骨骨折", "闭合性颅脑损伤"])],
    )

    findings = ConsistencyTool().findings(package, "其他诊断")

    assert findings.state == "conflict"
    kinds = {conflict["kind"] for conflict in findings.conflicts}
    assert "限定词互斥" in kinds
    conflict = next(c for c in findings.conflicts if c["kind"] == "限定词互斥")
    assert "开放性" in conflict["reason"] and "闭合性" in conflict["reason"]


def test_qualifier_contradiction_needs_same_anatomic_site() -> None:
    """限定词互斥但部位不同 → 不判冲突（开放性骨折与闭合性颅骨骨折可以并存）。"""
    assert qualify_conflict("开放性股骨骨折", "闭合性桡骨骨折") is None
    hit = qualify_conflict("开放性颅骨骨折", "闭合性颅脑损伤")
    assert hit is not None
    assert hit[0] == ("开放性", "闭合性")


def test_acute_and_chronic_are_not_exclusive_qualifiers() -> None:
    """急性 / 慢性可以并存（急性胆囊炎 + 慢性胆囊结石），不判互斥。"""
    assert qualify_conflict("急性胆囊炎", "慢性胆囊结石") is None


# —— 5. 最终报告与主栏位矛盾 ——


def test_pathology_contradicting_primary_diagnosis_is_reported() -> None:
    """出院诊断写胃癌、病理回报胃间质瘤 → 主次取舍交人工。"""
    package = make_package(
        tables=[
            diagnosis_table(
                [
                    {"诊断类型": "主要诊断", "诊断名称": "胃癌", "诊断代码": "C16000"},
                    {"诊断类型": "其他诊断", "诊断名称": "胃间质瘤", "诊断代码": "D37600"},
                ]
            )
        ],
        documents=[
            discharge_record(["胃癌", "胃间质瘤"]),
            pathology_report("胃间质瘤（低危）"),
        ],
    )

    findings = ConsistencyTool().findings(package, "主要诊断")

    assert findings.state == "conflict"
    kinds = {conflict["kind"] for conflict in findings.conflicts}
    assert "最终报告与本栏位矛盾" in kinds
    conflict = next(c for c in findings.conflicts if c["kind"] == "最终报告与本栏位矛盾")
    assert "胃间质瘤" in conflict["reason"]


def test_pathology_corroborating_the_primary_diagnosis_is_not_a_conflict() -> None:
    """病理结论与主诊断一致 → 佐证，不是冲突。"""
    package = make_package(
        tables=[
            diagnosis_table(
                [{"诊断类型": "主要诊断", "诊断名称": "肺恶性肿瘤", "诊断代码": "C34.900"}]
            )
        ],
        documents=[discharge_record(["肺恶性肿瘤"]), pathology_report("肺恶性肿瘤")],
    )

    findings = ConsistencyTool().findings(package, "主要诊断")

    assert findings.state == "consistent"
    assert not findings.has_conflict


def test_imaging_report_conclusion_is_used_as_report_source() -> None:
    """影像结论（报告接口来源）参与比对。"""
    package = make_package(
        documents=[
            discharge_record(["创伤性硬膜下血肿", "开放性颅骨骨折", "闭合性颅脑损伤"]),
            imaging_report("右侧硬膜下血肿"),
        ]
    )

    findings = ConsistencyTool().findings(package, "其他诊断")

    report_claims = [c for c in findings.claims if c.slot == "report"]
    assert report_claims, "影像报告结论须进入比对来源"
    assert report_claims[0].value == "右侧硬膜下血肿"
    assert report_claims[0].source_class == "报告接口"


# —— 6. 锚点回放与失败不静默 ——


def test_every_claim_anchors_back_to_its_source_text(consistent_package: CasePackage) -> None:
    """每条取值的出处都能回放到原文句（字符区间切片 == 原文句）。"""
    findings = ConsistencyTool().findings(consistent_package, "主要诊断")

    documents = {doc.doc_id: doc for doc in consistent_package.documents}
    checked = 0
    for claim in findings.claims:
        if claim.evidence is None:
            continue
        if claim.evidence.doc_id not in documents:
            continue  # 结构化来源的行锚点按行号回放，见下一条用例
        text = documents[claim.evidence.doc_id].text
        assert text[claim.evidence.char_start : claim.evidence.char_end] == claim.evidence.quote
        checked += 1
    assert checked >= 1


def test_failed_source_is_recorded_and_not_treated_as_agreement() -> None:
    """一处来源读不动 → 登记失败，不当成「两处一致」。"""
    package = make_package(
        tables=[
            diagnosis_table(
                [{"诊断类型": "主要诊断", "诊断名称": "胃癌", "诊断代码": "C16000"}]
            )
        ],
        documents=[discharge_record(["胃癌"])],
        failed_sources=[
            SourceResult(
                source_name="病理报告.txt",
                status=SourceOutcome.FAILED,
                row_count=0,
                error_code=ErrorCode.ENCODING_UNSUPPORTED.value,
                message="编码不可解码",
            )
        ],
    )

    findings = ConsistencyTool().findings(package, "主要诊断")

    assert findings.state == "consistent"
    assert findings.failed_sources, "读不动的来源必须留痕"
    assert any(item["error_code"] == ErrorCode.ENCODING_UNSUPPORTED.value for item in findings.failed_sources)


# —— 7. 工具契约 ——


def test_unsupported_field_raises_capability_gap_not_absent() -> None:
    """不支持的栏位 → E2007（工具能力缺口），不落 absent。"""
    with pytest.raises(ExtractionError) as excinfo:
        ConsistencyTool().invoke({"field_name": "离院方式"}, make_package())

    assert excinfo.value.code is ErrorCode.TOOL_ELEMENT_UNSUPPORTED


def test_invalid_args_are_rejected_before_running() -> None:
    """入参不合规 → E2004，不进 run。"""
    with pytest.raises(ExtractionError) as excinfo:
        ConsistencyTool().invoke({"wrong_param": "主要诊断"}, make_package())

    assert excinfo.value.code is ErrorCode.TOOL_ARGS_INVALID


def test_no_claimable_source_is_absent_not_failed() -> None:
    """包里没有任何可比对的取值 → absent（来源中确无），不是 failed。"""
    result = ConsistencyTool().invoke({"field_name": "主要诊断"}, make_package())

    assert result.analysis_status is FieldStatus.ABSENT
    assert result.metadata["reason"]


# —— 8. 真实形态病历包（走真实取数适配层） ——


def _write_pack(root: Path, *, diagnoses: list[dict], record: list[str], extra_files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    columns = ["住院号", "诊断类型", "诊断名称", "诊断代码"]
    with (root / "出院诊断.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in diagnoses:
            writer.writerow({"住院号": "住院号示例-001", **row})
    (root / "出院记录.txt").write_text("\n".join(record) + "\n", encoding="utf-8")
    for name, content in extra_files.items():
        (root / name).write_text(content, encoding="utf-8")
    return root


def test_real_case_pack_detects_conflict_end_to_end(tmp_path: Path) -> None:
    """真实形态病历包（文件投递 → 取数适配层 → 比对）走通并报冲突。"""
    pack = _write_pack(
        tmp_path / "pack",
        diagnoses=[
            {"诊断类型": "主要诊断", "诊断名称": "胃癌", "诊断代码": "C16000"},
            {"诊断类型": "其他诊断", "诊断名称": "胃间质瘤", "诊断代码": "D37600"},
        ],
        record=[
            "住院病案·出院记录",
            "住院号：住院号示例-001",
            "三、出院诊断",
            "1. 胃癌",
            "2. 胃间质瘤",
        ],
        extra_files={
            "病理报告.txt": "病理报告\n标本名称：胃根治标本\n病理诊断：胃间质瘤（低危）\n"
        },
    )

    package = load_case_pack(pack)
    findings = ConsistencyTool().findings(package, "主要诊断")

    assert findings.state == "conflict"
    conflict = findings.conflicts[0]
    assert conflict["kind"] == "最终报告与本栏位矛盾"
    # 出处锚点可回放
    documents = {doc.doc_id: doc for doc in package.documents}
    report_claim = next(c for c in findings.claims if c.slot == "report")
    text = documents[report_claim.evidence.doc_id].text
    assert text[report_claim.evidence.char_start : report_claim.evidence.char_end] == report_claim.evidence.quote


def test_cli_surfaces_source_conflict_in_csv_and_trace(tmp_path: Path) -> None:
    """运维通道：跨来源冲突在候选 CSV 与取材轨迹里都看得见。"""
    import json

    from frontpage_fill.cli import run_extract

    pack = _write_pack(
        tmp_path / "pack",
        diagnoses=[
            {"诊断类型": "主要诊断", "诊断名称": "胃癌", "诊断代码": "C16000"},
            {"诊断类型": "其他诊断", "诊断名称": "胃间质瘤", "诊断代码": "D37600"},
        ],
        record=[
            "住院病案·出院记录",
            "住院号：住院号示例-001",
            "三、出院诊断",
            "1. 胃癌",
            "2. 胃间质瘤",
        ],
        extra_files={
            "病理报告.txt": "病理报告\n标本名称：胃根治标本\n病理诊断：胃间质瘤（低危）\n"
        },
    )
    out_dir = tmp_path / "out"

    code = run_extract(pack, out_dir)

    assert code == 0
    text = (out_dir / "frontpage-candidates.csv").read_text(encoding="utf-8-sig")
    assert "来源冲突" in text
    assert "是（须人工裁定）" in text

    trace = json.loads((out_dir / "extraction-trace.json").read_text(encoding="utf-8"))
    assert trace["source_conflicts"], "跨来源冲突必须进取材轨迹"
    assert trace["source_conflicts"][0]["field_name"] == "主要诊断"
    assert trace["consistency_states"]["主要诊断"] == "conflict"
    assert any(c.get("needs_adjudication") for c in trace["candidates"])


def test_orchestrator_records_consistency_state_without_changing_candidate_count(
    consistent_package: CasePackage,
) -> None:
    """一致时置信上浮、备注写明几处来源一致；候选条数不变。"""
    from frontpage_fill.agent.orchestrator import ExtractionOrchestrator
    from frontpage_fill.agent.registry import build_default_registry

    state = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断"],
    ).run(consistent_package)

    assert state.consistency_states["主要诊断"] == "consistent"
    assert state.source_conflicts == []
    candidates = [c for c in state.candidates if c.field_name == "主要诊断"]
    assert candidates
    assert all("跨来源一致" in candidate.note for candidate in candidates)
    assert all(candidate.confidence > 0.65 for candidate in candidates)


# —— 9. 归一与关系判定（模块级口径） ——


def test_normalize_strips_icd_code_but_keeps_clinical_qualifier() -> None:
    """归一只剥 ICD 编码，临床限定（穿孔性）保留 —— 那是结论的一部分。"""
    assert normalize_claim("急性化脓性阑尾炎（K35.9）") == "急性化脓性阑尾炎"
    assert normalize_claim("急性化脓性阑尾炎（穿孔性）") == "急性化脓性阑尾炎（穿孔性）"
    # ICD-9-CM-3 的点分式编码（47.07）同样要剥掉，否则同名手术对不上
    assert normalize_claim("腹腔镜下阑尾切除术（47.07）") == "腹腔镜下阑尾切除术"
    assert normalize_claim("结肠癌根治术（435600）") == "结肠癌根治术"


def test_operation_from_two_sources_is_merged_after_code_stripping() -> None:
    """手术名带 ICD-9-CM-3 编码与不带编码的两处来源，仍判为一致。"""
    package = make_package(
        tables=[
            make_table(
                "手术操作.csv",
                ["住院号", "手术名称", "手术代码", "主要标识"],
                [
                    {
                        "住院号": "住院号示例-001",
                        "手术名称": "腹腔镜下阑尾切除术",
                        "手术代码": "47.07",
                        "主要标识": "1",
                    }
                ],
            )
        ],
        documents=[
            Document(
                doc_type="出院记录",
                doc_id="出院记录.txt",
                text=(
                    "住院病案·出院记录\n"
                    "住院号：住院号示例-001\n"
                    "五、手术操作\n"
                    "腹腔镜下阑尾切除术   2026-03-03\n"
                ),
                encoding="utf-8",
            )
        ],
    )

    findings = ConsistencyTool().findings(package, "主要手术")

    assert findings.state == "consistent"
    merged = findings.merged_sources[0]
    assert merged["value"] == "腹腔镜下阑尾切除术"
    assert merged["source_count"] == 2
    assert merged["corroborated"] is True


def test_relate_values_distinguishes_equality_refinement_and_difference() -> None:
    """同值 / 同结论不同颗粒度 / 互斥，三种关系分得开。"""
    assert relate_values("胃癌", "胃癌") == "equal"
    assert relate_values("胃癌", "胃癌（贲门部）") == "refinement"
    assert relate_values("胃癌", "胃间质瘤") == "different"


def test_consistency_state_key_is_stable() -> None:
    """metadata 里的状态键名固定（CLI 与轨迹都按它读）。"""
    assert CONSISTENCY_STATE_KEY == "consistency_state"
