"""取材工具③ICD 字典映射的验收用例。

锁住本任务的三条不变量：

1. **字典未覆盖 ≠ 编码错误**：查不到的编码**不产出候选**，只进 ``uncovered``
   清单并显式标「字典未覆盖」，同时给最接近候选（仅供参考，不替人取值）。
2. **结构不合格 ≠ 字典未覆盖**：位数 / 字符集不对的码在第一层就被拦住，落
   ``failed``（E2102），不进字典映射层 —— 也不许被说成「字典里没有」。
3. **版本不合规要给提示码**：字典表不是临床版 / 已过期 / 没声明版本与有效期，
   一律给版本提示码，并把命中结果的置信降下来、备注写明「待人工确认」。

外加两条工程纪律：字典表**外置可换**（``CF_ICD_DICTIONARY``），承载编码列的
来源整源失败时**沿用原错误码**、不静默当成「表里没有编码」。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import (
    CasePackage,
    FieldStatus,
    SourceOutcome,
    SourceResult,
    StructuredTable,
)
from frontpage_fill.tools.icd_mapping import (
    ENV_ICD_DICTIONARY,
    MARKER_NOT_COVERED,
    MARKER_STRUCTURE_INVALID,
    IcdMappingTool,
    VersionHint,
    check_dictionary_version,
    load_icd_dictionary,
    name_similarity,
    parse_icd_dictionary,
)

GOLD_DIR = Path(__file__).parent / "gold"
SAMPLE_DICTIONARY = GOLD_DIR / "icd_sample_dictionary.json"

TODAY = date(2026, 12, 8)


# —— 构造 ——


def make_table(
    name: str,
    columns: list[str],
    rows: list[dict],
    *,
    doc_id: str = "来源导出.xlsx",
    status: str = "filled",
    missing_columns: list[str] | None = None,
) -> StructuredTable:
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
                    error_code=ErrorCode.COLUMN_MISSING.value,
                    message="缺列",
                    missing_columns=list(table.missing_columns),
                )
            )
    return package


def write_dictionary(tmp_path: Path, **overrides) -> Path:
    """写一份院内字典表（可覆盖版本元数据与表段）。"""
    payload = {
        "schema": "frontpage-fill/icd-dictionary/1",
        "icd_version": "临床版 2026",
        "edition": "临床版",
        "valid_from": "2026-01-01",
        "valid_until": "2027-12-31",
        "icd10": {"K35.9": "急性化脓性阑尾炎（穿孔性）", "I10.05": "高血压 3 级（极高危）"},
        "icd9cm3": {"47.07": "腹腔镜下阑尾切除术"},
    }
    payload.update(overrides)
    target = tmp_path / "院内ICD字典表.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def tool_for(tmp_path: Path, **overrides) -> IcdMappingTool:
    """构造一个指向指定字典表的工具（默认先写一份标准样例表）。"""
    path = tmp_path / "院内ICD字典表.json"
    if not path.exists():
        write_dictionary(tmp_path, **overrides)
    tool = IcdMappingTool()
    dictionary = load_icd_dictionary(path)
    tool.load_dictionary = lambda: dictionary  # type: ignore[method-assign]
    return tool


# —— 命中 ——


def test_hit_produces_candidate_with_dictionary_name_and_anchor(tmp_path):
    """命中：产出候选，值是编码，备注带字典名称，出处锚点指到字典文件那一行。"""
    tool = tool_for(tmp_path)
    result = tool.invoke({"code_type": "diagnosis", "codes": ["K35.9"]}, CasePackage())

    assert result.analysis_status is FieldStatus.FILLED
    assert len(result.payload) == 1
    candidate = result.payload[0]
    assert candidate.field_name == "诊断代码"
    assert candidate.value == "K35.9"
    assert "急性化脓性阑尾炎（穿孔性）" in candidate.note
    assert "§5" in candidate.basis and "医保发〔2019〕55号" in candidate.basis

    # 出处锚点可回放：字典文件原文的字符区间切片 == 编码
    assert candidate.evidence is not None
    raw = (tmp_path / "院内ICD字典表.json").read_text(encoding="utf-8")
    assert raw[candidate.evidence.char_start : candidate.evidence.char_end] == "K35.9"
    assert candidate.evidence.doc_type == "院内ICD字典表"
    assert candidate.evidence.line_no > 0


def test_operation_code_uses_icd9cm3_section(tmp_path):
    """手术编码走 icd9cm3 表段，字段名为「手术代码」。"""
    tool = tool_for(tmp_path)
    result = tool.invoke({"code_type": "operation", "codes": ["47.07"]}, CasePackage())

    assert result.analysis_status is FieldStatus.FILLED
    assert result.payload[0].field_name == "手术代码"
    assert result.payload[0].value == "47.07"
    assert "腹腔镜下阑尾切除术" in result.payload[0].note


def test_codes_are_normalized_before_lookup(tmp_path):
    """编码归一：去空白、字母转大写；小写与带空格的写法也能查到。"""
    tool = tool_for(tmp_path)
    result = tool.invoke({"code_type": "diagnosis", "codes": ["  k35.9  "]}, CasePackage())
    assert result.analysis_status is FieldStatus.FILLED
    assert result.payload[0].value == "K35.9"


# —— 字典未覆盖 ——


def test_uncovered_code_is_not_mapped_and_is_marked_explicitly(tmp_path):
    """字典未覆盖：不产出候选，显式标「字典未覆盖」，整单落 absent。"""
    tool = tool_for(tmp_path)
    result = tool.invoke({"code_type": "operation", "codes": ["47.99"]}, CasePackage())

    assert result.analysis_status is FieldStatus.ABSENT
    assert result.payload == []  # 未覆盖项不进已映射结果
    uncovered = result.metadata["uncovered"]
    assert len(uncovered) == 1
    assert uncovered[0]["code"] == "47.99"
    assert uncovered[0]["marker"] == MARKER_NOT_COVERED
    assert MARKER_NOT_COVERED in uncovered[0]["reason"]
    assert "不等于编码错误" in uncovered[0]["reason"]
    assert MARKER_NOT_COVERED in result.metadata["reason"]
    # 未覆盖的码不得出现在已映射清单里
    assert result.metadata["mapped"] == []


def test_uncovered_code_never_enters_mapped_results_even_alongside_hits(tmp_path):
    """同一次调用里既有命中又有未覆盖：未覆盖的码不进 payload，也不进 mapped 清单。"""
    tool = tool_for(tmp_path)
    result = tool.invoke(
        {"code_type": "diagnosis", "codes": ["K35.9", "K35.99"]}, CasePackage()
    )

    assert result.analysis_status is FieldStatus.FILLED
    values = [item.value for item in result.payload]
    assert values == ["K35.9"]
    assert "K35.99" not in values
    assert [item["code"] for item in result.metadata["mapped"]] == ["K35.9"]
    assert [item["code"] for item in result.metadata["uncovered"]] == ["K35.99"]


def test_nearest_candidates_are_offered_but_not_chosen(tmp_path):
    """未覆盖的编码给最接近候选，且候选不得被当成取值。"""
    tool = tool_for(tmp_path)
    result = tool.invoke(
        {
            "code_type": "diagnosis",
            "codes": ["K35.01"],
            "name_hints": {"K35.01": "急性化脓性阑尾炎"},
        },
        CasePackage(),
    )

    assert result.analysis_status is FieldStatus.ABSENT
    nearest = result.metadata["uncovered"][0]["nearest_candidates"]
    assert nearest, "同段编码应给出最接近候选"
    assert nearest[0]["code"] == "K35.9"
    assert nearest[0]["match_kind"] == "编码前缀"
    assert nearest[0]["name"] == "急性化脓性阑尾炎（穿孔性）"
    # 候选只是参考：payload 里仍然没有值
    assert result.payload == []


def test_nearest_candidate_by_name_similarity(tmp_path):
    """名称相近也能给出最接近候选（编码前缀完全不同的场景）。"""
    tool = tool_for(tmp_path)
    result = tool.invoke(
        {
            "code_type": "diagnosis",
            "codes": ["K99.99"],
            "name_hints": {"K99.99": "高血压 3 级（极高危）"},
        },
        CasePackage(),
    )

    nearest = result.metadata["uncovered"][0]["nearest_candidates"]
    assert nearest
    assert nearest[0]["code"] == "I10.05"
    assert nearest[0]["match_kind"] == "名称相近"
    assert nearest[0]["score"] >= 0.5


def test_name_similarity_helper_is_deterministic_and_bounded():
    assert name_similarity("高血压 3 级（极高危）", "高血压 3 级（极高危）") == 1.0
    assert name_similarity("", "高血压") == 0.0
    assert 0.0 < name_similarity("急性阑尾炎", "急性化脓性阑尾炎") < 1.0


# —— 结构不合格 ——


def test_structure_invalid_code_fails_and_is_not_called_dictionary_uncovered(tmp_path):
    """结构不合格（位数错）：落 failed（E2102），不得被说成「字典未覆盖」。"""
    tool = tool_for(tmp_path)
    result = tool.invoke({"code_type": "diagnosis", "codes": ["E1101"]}, CasePackage())

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.ICD_CODE_STRUCTURE_INVALID.value
    assert result.payload == []
    invalid = result.metadata["invalid"]
    assert invalid[0]["code"] == "E1101"
    assert invalid[0]["marker"] == MARKER_STRUCTURE_INVALID
    assert result.metadata["uncovered"] == []
    assert MARKER_NOT_COVERED not in result.metadata["reason"]


def test_structure_check_follows_the_declared_code_system(tmp_path):
    """字典表声明医保版时按 6 位无点校验；声明临床版时按带点校验。"""
    tool = tool_for(tmp_path)
    # 临床版字典：6 位无点的码结构不合格
    result = tool.invoke({"code_type": "diagnosis", "codes": ["K35900"]}, CasePackage())
    assert result.analysis_status is FieldStatus.FAILED

    insurance_dir = tmp_path / "ins"
    insurance_dir.mkdir()
    insurance = write_dictionary(
        insurance_dir,
        icd_version="医保版 2026",
        edition="医保版",
        icd10={"K35900": "急性化脓性阑尾炎"},
    )
    assert insurance.exists()
    insurance_tool = IcdMappingTool()
    dictionary = load_icd_dictionary(insurance)
    insurance_tool.load_dictionary = lambda: dictionary  # type: ignore[method-assign]
    result = insurance_tool.invoke({"code_type": "diagnosis", "codes": ["K35900"]}, CasePackage())
    assert result.analysis_status is FieldStatus.FILLED  # 医保版表认 6 位无点的码
    assert result.metadata["invalid"] == []


def test_insurance_style_dictionary_maps_six_digit_codes(tmp_path):
    """医保版字典表：6 位无点的码能查到，出处锚点同样可回放。"""
    insurance_dir = tmp_path / "ins"
    insurance_dir.mkdir()
    insurance = write_dictionary(
        insurance_dir,
        icd_version="医保版 2026",
        edition="医保版",
        icd10={"K35900": "急性化脓性阑尾炎"},
        icd9cm3={"470700": "腹腔镜下阑尾切除术"},
    )
    tool = IcdMappingTool()
    dictionary = load_icd_dictionary(insurance)
    tool.load_dictionary = lambda: dictionary  # type: ignore[method-assign]

    result = tool.invoke({"code_type": "diagnosis", "codes": ["K35900"]}, CasePackage())
    assert result.analysis_status is FieldStatus.FILLED
    assert result.payload[0].value == "K35900"
    raw = insurance.read_text(encoding="utf-8")
    evidence = result.payload[0].evidence
    assert raw[evidence.char_start : evidence.char_end] == "K35900"


# —— 版本提示码 ——


def test_expired_dictionary_gives_version_hint_and_flags_hits(tmp_path):
    """字典表已过期：给版本提示码，命中结果降置信并注明待人工确认。"""
    path = write_dictionary(tmp_path, valid_until="2026-06-30")
    dictionary = load_icd_dictionary(path)
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.EXPIRED
    assert check.code == "ICD_VERSION_EXPIRED"
    assert "已过期" in check.message
    assert "国卫办医发〔2016〕24号" in check.basis

    tool = IcdMappingTool()
    tool.load_dictionary = lambda: dictionary  # type: ignore[method-assign]
    result = tool.invoke({"code_type": "diagnosis", "codes": ["K35.9"]}, CasePackage())

    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["version_hint"]["code"] == "ICD_VERSION_EXPIRED"
    candidate = result.payload[0]
    assert candidate.confidence < 0.9
    assert "待人工确认" in candidate.note


def test_non_clinical_edition_gives_version_hint(tmp_path):
    """字典表不是临床版：给版本提示码（不拦截，但要说清）。"""
    path = write_dictionary(tmp_path, icd_version="医保版 2026", edition="医保版")
    dictionary = load_icd_dictionary(path)
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.EDITION_NOT_CLINICAL
    assert "临床版" in check.message


def test_missing_version_metadata_gives_version_hint(tmp_path):
    """字典表没写版本与有效期：判不了合规与否，也要给提示码。"""
    path = write_dictionary(tmp_path, icd_version="", edition="", valid_from="", valid_until="")
    dictionary = load_icd_dictionary(path)
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.METADATA_MISSING
    assert "icd_version" in check.message


def test_not_yet_valid_dictionary_gives_version_hint(tmp_path):
    path = write_dictionary(tmp_path, valid_from="2027-01-01", valid_until="2027-12-31")
    dictionary = load_icd_dictionary(path)
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.NOT_YET_VALID


def test_valid_dictionary_reports_ok(tmp_path):
    path = write_dictionary(tmp_path)
    dictionary = load_icd_dictionary(path)
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.OK
    assert check.ok is True


# —— 字典表本身的失败路径 ——


def test_missing_dictionary_file_raises_explicit_error(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_ICD_DICTIONARY, str(tmp_path / "不存在.json"))
    with pytest.raises(ExtractionError) as err:
        IcdMappingTool().invoke({"code_type": "diagnosis", "codes": ["K35.9"]}, CasePackage())
    assert err.value.code is ErrorCode.ICD_DICTIONARY_INVALID
    assert ENV_ICD_DICTIONARY in str(err.value.context)


def test_broken_dictionary_file_raises_explicit_error(tmp_path, monkeypatch):
    broken = tmp_path / "坏的.json"
    broken.write_text("{不是 JSON", encoding="utf-8")
    monkeypatch.setenv(ENV_ICD_DICTIONARY, str(broken))
    with pytest.raises(ExtractionError) as err:
        IcdMappingTool().invoke({"code_type": "diagnosis", "codes": ["K35.9"]}, CasePackage())
    assert err.value.code is ErrorCode.ICD_DICTIONARY_INVALID


def test_dictionary_missing_section_raises_explicit_error():
    with pytest.raises(ExtractionError) as err:
        parse_icd_dictionary({"icd10": {}}, path="内存表")
    assert err.value.code is ErrorCode.ICD_DICTIONARY_INVALID
    assert "icd9cm3" in str(err.value.context)


def test_dictionary_with_broken_date_raises_explicit_error():
    with pytest.raises(ExtractionError) as err:
        parse_icd_dictionary(
            {
                "icd_version": "临床版",
                "edition": "临床版",
                "valid_until": "2026/12/31",
                "icd10": {},
                "icd9cm3": {},
            },
            path="内存表",
        )
    assert err.value.code is ErrorCode.ICD_DICTIONARY_INVALID


# —— 外置可换 ——


def test_dictionary_path_is_swappable_by_environment_variable(tmp_path, monkeypatch):
    """换一张字典表，命中结果跟着变（外置可更新，版本可换）。"""
    first = write_dictionary(tmp_path, icd10={"K35.9": "急性化脓性阑尾炎（穿孔性）"})
    monkeypatch.setenv(ENV_ICD_DICTIONARY, str(first))
    result = IcdMappingTool().invoke({"code_type": "diagnosis", "codes": ["K35.9"]}, CasePackage())
    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["dictionary_path"] == str(first)

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    second = write_dictionary(
        other_dir, icd10={"K35.9": "急性阑尾炎"}, icd_version="临床版 2027", edition="临床版"
    )
    monkeypatch.setenv(ENV_ICD_DICTIONARY, str(second))
    result = IcdMappingTool().invoke({"code_type": "diagnosis", "codes": ["K35.9"]}, CasePackage())
    assert result.analysis_status is FieldStatus.FILLED
    assert "急性阑尾炎" in result.payload[0].note
    assert "临床版 2027" in result.metadata["dictionary_version"]


def test_bundled_default_dictionary_is_a_sample_snapshot(tmp_path, monkeypatch):
    """随包样例表只覆盖样例病历包里的编码，且自带版本元数据。"""
    monkeypatch.delenv(ENV_ICD_DICTIONARY, raising=False)
    from frontpage_fill.tools.icd_mapping import default_icd_dictionary

    dictionary = default_icd_dictionary()
    assert dictionary.entries_for("diagnosis")
    assert dictionary.code_system() == "clinical"
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.OK
    # 样例表不冒充全量库：条目数很少
    assert len(dictionary.entries_for("diagnosis")) + len(dictionary.entries_for("operation")) <= 10


# —— 从病历包取编码 ——


def test_codes_are_read_from_case_package_when_not_given(tmp_path):
    """入参不给编码时，从病历包结构化来源的编码列取，并带上同行名称与角色。"""
    tool = tool_for(tmp_path)
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称", "诊断代码"],
        [
            {"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎（穿孔性）", "诊断代码": "K35.9"},
            {"诊断类型": "其他诊断", "诊断名称": "高血压 3 级（极高危）", "诊断代码": "I10.05"},
            {"诊断类型": "其他诊断", "诊断名称": "未收录的病", "诊断代码": "K99.99"},
        ],
    )
    result = tool.invoke({"code_type": "diagnosis"}, make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    assert [item.value for item in result.payload] == ["K35.9", "I10.05"]
    assert "角色=主要诊断" in result.payload[0].note
    assert "出院诊断 第 1 行" in result.payload[0].note
    # 未覆盖的那条仍显式标记，且不进 payload
    assert result.metadata["uncovered"][0]["code"] == "K99.99"
    assert result.payload and all(item.value != "K99.99" for item in result.payload)


def test_operation_role_is_readable_in_the_note(tmp_path):
    """手术行的「主要标识」要换算成「主要手术」，不能把「1」直接写进备注。"""
    tool = tool_for(tmp_path)
    table = make_table(
        "手术操作",
        ["手术名称", "手术代码", "主要标识"],
        [
            {"手术名称": "腹腔镜下阑尾切除术", "手术代码": "47.07", "主要标识": "1"},
            {"手术名称": "其他手术", "手术代码": "47.99", "主要标识": ""},
        ],
    )
    result = tool.invoke({"code_type": "operation"}, make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    notes = [item.note for item in result.payload]
    assert any("角色=主要手术" in note for note in notes)
    assert not any("角色=1" in note for note in notes)


def test_placeholder_cells_are_skipped_and_traced(tmp_path):
    """占位值（NULL）不是编码：跳过并留痕，不当成未覆盖去报警。"""
    tool = tool_for(tmp_path)
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称", "诊断代码"],
        [
            {"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎（穿孔性）", "诊断代码": "K35.9"},
            {"诊断类型": "其他诊断", "诊断名称": "NULL", "诊断代码": "NULL"},
        ],
    )
    result = tool.invoke({"code_type": "diagnosis"}, make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["uncovered"] == []
    assert result.metadata["skipped_placeholders"]


def test_failed_source_table_propagates_original_error_code(tmp_path):
    """承载编码列的来源整源失败：沿用适配层原错误码，不静默当成「表里没有编码」。"""
    tool = tool_for(tmp_path)
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称"],
        [],
        status="failed",
        missing_columns=["诊断代码"],
    )
    with pytest.raises(ExtractionError) as err:
        tool.invoke({"code_type": "diagnosis"}, make_package(table))
    assert err.value.code is ErrorCode.COLUMN_MISSING
    assert "诊断代码" in err.value.context["missing"]


def test_no_codes_anywhere_is_absent_not_failed(tmp_path):
    """包里没有这类编码列：来源中确无（absent），不是失败。"""
    tool = tool_for(tmp_path)
    table = make_table("住院登记", ["住院号"], [{"住院号": "住院号示例-001"}])
    result = tool.invoke({"code_type": "diagnosis"}, make_package(table))

    assert result.analysis_status is FieldStatus.ABSENT
    assert "来源中确无" in result.metadata["reason"]
    assert "error_code" not in result.metadata


# —— 工具契约 ——


def test_invalid_arguments_are_rejected_before_run(tmp_path):
    """入参不合规 → E2004，工具没跑起来。"""
    tool = tool_for(tmp_path)
    with pytest.raises(ExtractionError) as err:
        tool.invoke({"code_type": "不存在的类"}, CasePackage())
    assert err.value.code is ErrorCode.TOOL_ARGS_INVALID


def test_extra_arguments_are_rejected(tmp_path):
    """契约外的参数直接判不合规，不静默丢弃。"""
    tool = tool_for(tmp_path)
    with pytest.raises(ExtractionError) as err:
        tool.invoke({"code_type": "diagnosis", "codes": [], "多余参数": 1}, CasePackage())
    assert err.value.code is ErrorCode.TOOL_ARGS_INVALID


def test_tool_is_registered_in_default_registry():
    """默认工具集里能按名取到本工具（且仍惰性）。"""
    from frontpage_fill.agent.registry import build_default_registry

    registry = build_default_registry()
    assert "icd_mapping" in registry.visible_names()
    assert registry.instantiated_count == 0
    assert registry.get("icd_mapping").name == "icd_mapping"


def test_tool_declaration_carries_the_argument_contract():
    """下发给模型的契约里带完整的入参 JSON Schema。"""
    declaration = IcdMappingTool().declaration()
    properties = declaration["parameters"]["properties"]
    assert "code_type" in properties
    assert "codes" in properties
    assert "name_hints" in properties


def test_insurance_style_code_against_clinical_table_is_structure_invalid(tmp_path):
    """医保版码（6 位无点）拿到临床版字典表上：报结构不合格，不报「字典未覆盖」。

    这是两套编码体系混用的典型现场（结算清单的码贴进了首页导出表），必须与
    「这张表没收录这个码」分开说。
    """
    tool = tool_for(tmp_path)  # 临床版字典表
    result = tool.invoke({"code_type": "operation", "codes": ["068100"]}, CasePackage())

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.ICD_CODE_STRUCTURE_INVALID.value
    assert result.metadata["invalid"][0]["code"] == "068100"
    assert result.metadata["uncovered"] == []
    assert MARKER_NOT_COVERED not in result.metadata["reason"]


def test_gold_sample_dictionary_is_loadable_as_an_insurance_style_table():
    """金标准夹具里的样例字典表（6 位无点、无版本元数据）也能读，版本给提示码。"""
    dictionary = load_icd_dictionary(SAMPLE_DICTIONARY)
    assert dictionary.entries_for("diagnosis")
    check = check_dictionary_version(dictionary, today=TODAY)
    assert check.hint is VersionHint.METADATA_MISSING
    assert dictionary.code_system() == "unknown"
