"""取材工具①结构化来源的验收用例（住院登记 / 出院诊断 / 手术操作 / 医嘱执行）。

锁住本任务的三条不变量：

1. **三态不混淆**：查得到 → ``filled``；查不到 → ``absent``（来源中确无）；
   查询异常 / 字段改名 → ``failed``（带错误码）。三者绝不互相顶替。
2. **单源失败不中断整单**：一源失败，其余来源照常出候选，失败在轨迹里可查。
3. **出处锚点可回放**：每条候选都带表名 + 行号 + 单元格字符区间，字符区间切片
   等于原文句。

失败与「确无」的分界只有一条：**这个来源在包里存不存在、读不读得动**。
存在但读不动（字段改名、编码错、超时）→ failed；不存在或确实没有这条记录
→ absent。判错一次，要么整单卡住，要么把一次可见的故障写成「来源里本来就没有」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.orchestrator import (
    DeterministicPlanner,
    ExtractionOrchestrator,
)
from frontpage_fill.agent.registry import build_default_registry
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import (
    CasePackage,
    FieldStatus,
    SourceOutcome,
    SourceResult,
    StructuredTable,
)
from frontpage_fill.tools.structured_source import (
    SOURCE_SPECS,
    StructuredSourceTool,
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
    notes: list[str] | None = None,
) -> StructuredTable:
    """造一张结构化来源表（行号写进 __meta__，与文件投递适配器同形）。"""
    table = StructuredTable(
        name=name,
        doc_id=doc_id,
        columns=list(columns),
        rows=[dict(row) for row in rows],
        status=status,
        missing_columns=list(missing_columns or []),
        notes=list(notes or []),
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
                SourceResult(source_name=table.name, status=SourceOutcome.FILLED, row_count=len(table.rows))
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


def invoke(tool: StructuredSourceTool, kind: str, role: str = "any", case: CasePackage | None = None):
    return tool.invoke({"kind": kind, "role": role}, case or make_package())


class _UnreadableCell:
    """单元格内容不可读（模拟取数时脏数据导致的查询异常）。"""

    def __str__(self):  # pragma: no cover - 只在异常路径被调用
        raise RuntimeError("单元格内容不可读")


# —— 四类来源都能查 ——


def test_registration_query_returns_registration_fields():
    """住院登记：住院号 / 病案号 / 入出院时间 / 科别 / 性别 / 年龄都出候选。"""
    table = make_table(
        "住院登记",
        ["住院号", "病案号", "入院时间", "出院时间", "科室", "性别", "年龄"],
        [
            {
                "住院号": "住院号示例-001",
                "病案号": "病案号示例-001",
                "入院时间": "2026-03-02 09:20",
                "出院时间": "2026-03-11 11:05",
                "科室": "普通外科病区",
                "性别": "男",
                "年龄": "47岁",
            }
        ],
    )
    result = invoke(StructuredSourceTool(), "registration", "any", make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    values = {c.field_name: c.value for c in result.payload}
    assert values["住院号"] == "住院号示例-001"
    assert values["病案号"] == "病案号示例-001"
    assert values["入院时间"] == "2026-03-02 09:20"
    assert values["出院时间"] == "2026-03-11 11:05"
    assert values["科别"] == "普通外科病区"
    assert values["性别"] == "男"
    assert values["年龄"] == "47岁"
    assert result.metadata["kind"] == "registration"
    assert result.metadata["table"] == "住院登记"


def test_diagnosis_query_splits_primary_and_other():
    """出院诊断：按诊断类型分主要诊断 / 其他诊断，各自带出处行号。"""
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称", "诊断代码", "入院病情"],
        [
            {"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎（穿孔性）", "诊断代码": "K35.9", "入院病情": "有"},
            {"诊断类型": "其他诊断", "诊断名称": "急性化脓性腹膜炎", "诊断代码": "K35.9", "入院病情": "有"},
        ],
    )
    tool = StructuredSourceTool()

    primary = invoke(tool, "diagnosis", "primary", make_package(table))
    assert primary.analysis_status is FieldStatus.FILLED
    assert [c.field_name for c in primary.payload] == ["主要诊断"]
    assert primary.payload[0].value == "急性化脓性阑尾炎（穿孔性）（K35.9）"
    # 主要诊断选择无同等颗粒度条文 → 标经验推断，人工最终确认
    assert primary.payload[0].basis_kind == "经验推断"
    assert primary.payload[0].evidence.line_no == 1

    other = invoke(tool, "diagnosis", "other", make_package(table))
    assert [c.field_name for c in other.payload] == ["其他诊断"]
    assert other.payload[0].basis_kind == "明文"


def test_operation_query_splits_primary_and_other():
    """手术操作：按主要标识分主要手术 / 其他手术，备注带手术日期。"""
    table = make_table(
        "手术操作",
        ["手术名称", "手术代码", "手术日期", "主要标识"],
        [
            {"手术名称": "腹腔镜下阑尾切除术", "手术代码": "47.07", "手术日期": "2026-03-03", "主要标识": "1"},
            {"手术名称": "腹腔镜下胆囊切除术", "手术代码": "51.23", "手术日期": "2026-03-05", "主要标识": "0"},
        ],
    )
    result = invoke(StructuredSourceTool(), "operation", "any", make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    by_field = {c.field_name: c for c in result.payload}
    assert by_field["主要手术"].value == "腹腔镜下阑尾切除术（47.07）"
    assert "手术日期=2026-03-03" in by_field["主要手术"].note
    assert by_field["其他手术"].value == "腹腔镜下胆囊切除术（51.23）"


def test_order_execution_query_returns_operation_candidates():
    """医嘱执行：手术类医嘱执行记录 → 主要手术候选，带执行状态与执行时间。"""
    table = make_table(
        "医嘱执行",
        ["医嘱内容", "医嘱类别", "执行时间", "执行状态", "主要标识", "麻醉方式"],
        [
            {
                "医嘱内容": "在全身麻醉下行腹腔镜下阑尾切除术",
                "医嘱类别": "手术医嘱",
                "执行时间": "2026-03-03 10:30",
                "执行状态": "已执行",
                "主要标识": "1",
                "麻醉方式": "全身麻醉",
            },
            {
                "医嘱内容": "静脉输液",
                "医嘱类别": "治疗医嘱",
                "执行时间": "2026-03-03 09:00",
                "执行状态": "已执行",
                "主要标识": "",
                "麻醉方式": "",
            },
        ],
    )
    result = invoke(StructuredSourceTool(), "order_execution", "operation", make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    assert [c.field_name for c in result.payload] == ["主要手术"]
    candidate = result.payload[0]
    assert candidate.value == "在全身麻醉下行腹腔镜下阑尾切除术"
    assert "执行状态=已执行" in candidate.note
    assert "执行时间=2026-03-03 10:30" in candidate.note
    assert "麻醉方式=全身麻醉" in candidate.note


def test_order_execution_discharge_role_yields_discharge_method():
    """出院类医嘱 → 离院方式候选；映射无明文算子，标经验推断。"""
    table = make_table(
        "医嘱执行",
        ["医嘱内容", "医嘱类别", "执行时间", "执行状态"],
        [
            {
                "医嘱内容": "转院至市第一人民医院继续治疗",
                "医嘱类别": "出院医嘱",
                "执行时间": "2026-03-11 11:05",
                "执行状态": "已执行",
            }
        ],
    )
    result = invoke(StructuredSourceTool(), "order_execution", "discharge", make_package(table))

    assert result.analysis_status is FieldStatus.FILLED
    candidate = result.payload[0]
    assert candidate.field_name == "离院方式"
    assert candidate.value == "转院"
    assert candidate.basis_kind == "经验推断"
    assert "转院至市第一人民医院" in candidate.note


def test_order_execution_skips_unexecuted_orders():
    """未执行 / 已作废的医嘱不是已发生的诊疗行为，不进首页候选。"""
    table = make_table(
        "医嘱执行",
        ["医嘱内容", "医嘱类别", "执行状态"],
        [
            {"医嘱内容": "在全身麻醉下行腹腔镜下阑尾切除术", "医嘱类别": "手术医嘱", "执行状态": "未执行"},
            {"医嘱内容": "剖腹探查术", "医嘱类别": "手术医嘱", "执行状态": "已作废"},
        ],
    )
    result = invoke(StructuredSourceTool(), "order_execution", "operation", make_package(table))

    assert result.analysis_status is FieldStatus.ABSENT
    assert result.metadata["reason"]
    assert result.payload == []


# —— 三态：查不到 / 查询失败 / 字段改名 ——


def test_source_with_no_records_is_absent_not_failed():
    """表在但没有记录 → 来源中确无（absent），不是失败。"""
    table = make_table("出院诊断", ["诊断类型", "诊断名称", "诊断代码"], [])
    result = invoke(StructuredSourceTool(), "diagnosis", "primary", make_package(table))

    assert result.analysis_status is FieldStatus.ABSENT
    assert "查不到记录" in result.metadata["reason"]
    assert "error_code" not in result.metadata


def test_source_absent_from_package_is_absent_not_failed():
    """包里根本没有这类来源 → absent；不因此把整单判成失败。"""
    table = make_table("出院诊断", ["诊断类型", "诊断名称"], [{"诊断类型": "主要诊断", "诊断名称": "急性阑尾炎"}])
    result = invoke(StructuredSourceTool(), "order_execution", "operation", make_package(table))

    assert result.analysis_status is FieldStatus.ABSENT
    assert "不含医嘱执行来源" in result.metadata["reason"]


def test_renamed_column_is_failed_with_error_code_and_missing_names():
    """字段改名（缺列）→ 整源 failed，带错误码与缺失列名，不从残缺来源推断。"""
    table = make_table(
        "住院病案首页（结构化导出）",
        ["住院号", "病案号", "诊断类型"],  # 「诊断名称」被改名 → 缺列
        [{"住院号": "住院号示例-001", "病案号": "病案号示例-001", "诊断类型": "主要诊断"}],
    )
    with pytest.raises(ExtractionError) as excinfo:
        invoke(StructuredSourceTool(), "diagnosis", "primary", make_package(table))

    err = excinfo.value
    assert err.code is ErrorCode.COLUMN_MISSING
    assert err.code.value == "E1003"
    assert "诊断名称" in err.context["missing"]
    assert err.context["table"] == "住院病案首页（结构化导出）"


def test_source_already_failed_by_adapter_keeps_original_error_code():
    """适配层已判失败的来源，沿用原错误码，不被统一改成「缺列」。"""
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称"],
        [],
        status="failed",
        missing_columns=["诊断名称"],
    )
    package = make_package(table)
    package.source_results = [
        SourceResult(
            source_name="出院诊断",
            status=SourceOutcome.FAILED,
            error_code=ErrorCode.ENCODING_UNSUPPORTED.value,
            message="无法识别文件编码（utf-8 / gb18030 / gbk 均失败）",
        )
    ]

    with pytest.raises(ExtractionError) as excinfo:
        invoke(StructuredSourceTool(), "diagnosis", "primary", package)

    err = excinfo.value
    assert err.code is ErrorCode.ENCODING_UNSUPPORTED
    assert err.code.value == "E1002"
    assert "无法识别文件编码" in err.message


def test_query_exception_is_failed_not_absent():
    """查询异常（单元格内容不可读）→ failed，绝不当成「来源中确无」。"""
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称"],
        [{"诊断类型": "主要诊断", "诊断名称": _UnreadableCell()}],
    )
    with pytest.raises(ExtractionError) as excinfo:
        invoke(StructuredSourceTool(), "diagnosis", "primary", make_package(table))

    err = excinfo.value
    assert err.code is ErrorCode.TOOL_FAILED
    assert err.context["exception"] == "RuntimeError"


def test_absent_and_failed_never_collide_on_same_package():
    """同一个包里：一源查不到（absent）、另一源字段改名（failed），两态分开。"""
    package = make_package(
        make_table("出院诊断", ["诊断类型", "诊断名称"], []),  # 查不到记录
        make_table("住院登记", ["住院号"], []),  # 字段改名：缺入院时间 / 出院时间
    )
    tool = StructuredSourceTool()

    absent_result = invoke(tool, "diagnosis", "primary", package)
    assert absent_result.analysis_status is FieldStatus.ABSENT

    with pytest.raises(ExtractionError) as excinfo:
        invoke(tool, "registration", "any", package)
    assert excinfo.value.code is ErrorCode.COLUMN_MISSING
    assert "入院时间" in excinfo.value.context["missing"]


# —— 单源失败不中断整单 ——


def test_one_source_failure_does_not_stop_other_tools():
    """一源失败：其余来源照常出候选，失败字段落 failed 且带错误码。"""
    case = load_case_pack(FIXTURE_DIR)  # 首页导出表缺入院/出院时间 → 登记来源 failed
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "住院号"],
        planner=DeterministicPlanner(
            {
                "主要诊断": [("structured_source", {"kind": "diagnosis", "role": "primary"})],
                "住院号": [("structured_source", {"kind": "registration", "role": "any"})],
            }
        ),
    )
    state = orchestrator.run(case, strict=False)

    # 另一源照常出候选
    primary = [c for c in state.candidates if c.field_name == "主要诊断"]
    assert primary and any(c.status is FieldStatus.FILLED for c in primary)

    # 失败源落字段级 failed，错误码在备注里可查
    failed = [c for c in state.candidates if c.status is FieldStatus.FAILED]
    assert failed, "登记来源缺列应当落 failed"
    assert failed[0].field_name == "住院号"
    assert ErrorCode.COLUMN_MISSING.value in failed[0].note

    # 失败在轨迹里可查
    errors = [call["error"] for call in state.tool_calls if call.get("error")]
    assert ErrorCode.COLUMN_MISSING.value in errors
    assert "住院号" in state.blocked_fields


# —— 出处锚点 ——


def test_candidates_carry_table_row_anchor():
    """每条候选带表名 + 行号 + 字符区间，字符区间切片等于原文句。"""
    table = make_table(
        "出院诊断",
        ["诊断类型", "诊断名称", "诊断代码"],
        [{"诊断类型": "主要诊断", "诊断名称": "急性化脓性阑尾炎（穿孔性）", "诊断代码": "K35.9"}],
    )
    result = invoke(StructuredSourceTool(), "diagnosis", "primary", make_package(table))

    evidence = result.payload[0].evidence
    assert evidence is not None
    assert evidence.doc_type == "出院诊断"
    assert evidence.line_no == 1
    assert evidence.char_start == 0
    assert evidence.char_end == len(evidence.quote)
    assert evidence.quote == "急性化脓性阑尾炎（穿孔性）"
    assert evidence.locator()


# —— 入参契约 ——


def test_role_must_match_kind():
    """kind 与 role 不搭配 → 入参不合规（E2004），调用不发生。"""
    tool = StructuredSourceTool()
    with pytest.raises(ExtractionError) as excinfo:
        tool.invoke({"kind": "order_execution", "role": "primary"}, make_package())

    err = excinfo.value
    assert err.code is ErrorCode.TOOL_ARGS_INVALID
    assert err.context["tool"] == "structured_source"


def test_every_source_kind_declares_required_columns():
    """四类来源都要写死必备列，否则「缺列 → failed」这条规则形同虚设。"""
    assert set(SOURCE_SPECS) == {"registration", "diagnosis", "operation", "order_execution"}
    for spec in SOURCE_SPECS.values():
        assert spec.required_columns, f"{spec.kind} 未声明必备列"
        assert spec.identity_columns or spec.preferred_names, f"{spec.kind} 无法认表"
