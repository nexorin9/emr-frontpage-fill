"""三态语义对照测试：源产品工具出参 → 本轮字段三态。

本轮把源产品「工具统一出参 + 三态 ``analysis_status``」的机制领养过来，
但把三态从**工具级**下沉到**字段级**。这次领养有两个方向的风险：

- **映射表写错**：把 ``completed_no_finding`` 映成 ``failed``，「本来就没有」
  的栏位变成阻塞项；把 ``failed`` 映成 ``absent``，一次可见的故障被改写成
  「来源中确无」，故障就此消失。
- **映射表与实现漂移**：表改了、实现没改（或反过来），两边各说各话。

因此本文件做四件事，缺一不可：

1. **逐项钉住映射表**（``completed``→``filled`` / ``completed_no_finding``→
   ``absent`` / ``failed``→``failed``），并守住词表封闭（三个词、一个不多
   一个不少，目标恰好覆盖本轮字段三态且互不重合）；
2. **源语义样例输入 → 本轮预期三态**：拿源产品真实出参形状（分类 / 定位 /
   报告生成三个工具的元数据原样）走完整链路 —— 源出参 → 统一出参契约 →
   字段级候选 → 一栏一终态 —— 断言终态就是映射表说的那一档；
3. **等价路径**：同一件事用本轮词汇直接声明，走同一段链路，终态必须与源
   词汇路径**逐条相等**（这才是「对照」：两种词汇，同一个结论）；
4. **不留人工豁免开关**：本文件自身不得出现 ``skip`` / ``xfail`` 之类的
   人工放行口，映射表与实现不一致时必须硬失败。

最后一节还额外守着**文档**：``docs/integration/tristate-mapping.md`` 必须
同时写清三个源词汇、三个本轮词汇与「工具级 → 字段级」的差异说明 ——
文档与映射表各说各话，下一个接手的人就不知道该信哪个。
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

from frontpage_fill.agent.dispatch import ensure_field_candidates
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import FieldCandidate, FieldStatus
from frontpage_fill.source_tristate import (
    SOURCE_STATUS_COMPLETED,
    SOURCE_STATUS_COMPLETED_NO_FINDING,
    SOURCE_STATUS_EVIDENCE,
    SOURCE_STATUS_FAILED,
    SOURCE_STATUS_TO_FIELD_STATUS,
    SOURCE_STATUS_VALUES,
    map_source_status,
    translate_source_metadata,
)
from frontpage_fill.tools.base import ToolResult
from frontpage_fill.tools.evidence_anchor import (
    ANCHOR_STATUS_SOURCE_STATUS,
    AnchorStatus,
)
from frontpage_fill.tristate import resolve_outcomes

DOC_PATH = Path(__file__).resolve().parents[1] / "docs" / "integration" / "tristate-mapping.md"


# —— 源产品真实出参形状（原样取自参考实现的失败/完成分支） ——

#: 分类工具（``classification.py:117-128``）：成功给出概率字典，异常时带 error。
SOURCE_COMPLETED_METADATA = {
    "image_path": "/tmp/chest_xray.png",
    "analysis_status": "completed",
    "note": "Probabilities range from 0 to 1, with higher values indicating higher likelihood of the condition.",
}

#: 定位工具（``grounding.py:177-191``）：模型没找到短语 → completed_no_finding。
SOURCE_NO_FINDING_METADATA = {
    "image_path": "/tmp/chest_xray.png",
    "original_size": (512, 512),
    "model_input_size": (448, 448),
    "device": "cuda",
    "analysis_status": "completed_no_finding",
}

#: 定位工具（``grounding.py:237-241``）：异常 → failed + error_details。
SOURCE_FAILED_METADATA = {
    "image_path": "/tmp/chest_xray.png",
    "analysis_status": "failed",
    "error_details": "CUDA out of memory",
}

#: 报告生成工具（``report_generation.py:204-208``）：异常 → failed + error。
SOURCE_FAILED_REPORT_METADATA = {
    "image_path": "/tmp/chest_xray.png",
    "analysis_status": "failed",
    "error": "Error generating report: CUDA out of memory",
}


def _filled_candidate() -> FieldCandidate:
    """一条取到值的字段候选（源侧 ``completed`` 的等价物）。"""
    return FieldCandidate(
        field_name="主要诊断",
        value="急性化脓性阑尾炎（穿孔性）",
        status=FieldStatus.FILLED,
        source_tool="doc_extract",
        note="出自院记录",
    )


# —— 1. 映射表逐项断言 ——


def test_mapping_table_pins_each_source_status():
    """映射表逐项钉死：completed→filled / completed_no_finding→absent / failed→failed。"""
    assert SOURCE_STATUS_TO_FIELD_STATUS[SOURCE_STATUS_COMPLETED] is FieldStatus.FILLED
    assert (
        SOURCE_STATUS_TO_FIELD_STATUS[SOURCE_STATUS_COMPLETED_NO_FINDING]
        is FieldStatus.ABSENT
    )
    assert SOURCE_STATUS_TO_FIELD_STATUS[SOURCE_STATUS_FAILED] is FieldStatus.FAILED


def test_mapping_table_covers_the_whole_source_vocabulary():
    """词表封闭：映射表恰好覆盖源产品的三个词汇，一个不多一个不少。"""
    assert set(SOURCE_STATUS_TO_FIELD_STATUS) == set(SOURCE_STATUS_VALUES)
    assert len(SOURCE_STATUS_VALUES) == 3
    assert set(SOURCE_STATUS_VALUES) == {
        "completed",
        "completed_no_finding",
        "failed",
    }


def test_mapping_targets_cover_the_field_tristate_without_collision():
    """映射目标恰好铺满本轮字段三态，且互不重合。

    这是「failed ≠ absent」这条红线的机检形式：如果两个源词汇映到同一档，
    「没找到」与「失败」就在字段级被合并了 —— 恰好是本轮最不许犯的错。
    """
    targets = list(SOURCE_STATUS_TO_FIELD_STATUS.values())
    assert len(targets) == len(set(targets)) == 3
    assert set(targets) == set(FieldStatus)


def test_every_source_status_has_code_evidence():
    """每个源词汇都带代码证据（不是凭印象写的机制）。"""
    for status in SOURCE_STATUS_VALUES:
        evidence = SOURCE_STATUS_EVIDENCE.get(status) or ()
        assert evidence, f"{status} 缺代码证据"
        for pointer in evidence:
            assert pointer.startswith("github_ref/MedRAX/medrax/tools/")
            assert ".py:" in pointer


def test_unknown_source_status_is_an_explicit_error():
    """词表不认识就显式报错（E3101），不静默兜底成失败。"""
    with pytest.raises(ExtractionError) as excinfo:
        map_source_status("completed_partially")
    assert excinfo.value.code is ErrorCode.SOURCE_STATUS_UNKNOWN
    assert "completed_partially" in str(excinfo.value)

    with pytest.raises(ExtractionError) as excinfo:
        map_source_status(None)
    assert excinfo.value.code is ErrorCode.SOURCE_STATUS_UNKNOWN


# —— 2. 源语义样例输入 → 本轮预期三态 ——


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (SOURCE_COMPLETED_METADATA, FieldStatus.FILLED),
        (SOURCE_NO_FINDING_METADATA, FieldStatus.ABSENT),
        (SOURCE_FAILED_METADATA, FieldStatus.FAILED),
        (SOURCE_FAILED_REPORT_METADATA, FieldStatus.FAILED),
    ],
)
def test_source_metadata_yields_the_expected_field_tristate(metadata, expected):
    """源产品出参形状 → 本轮统一出参 → 字段级终态，落点就是映射表那一档。"""
    payload = [_filled_candidate()] if expected is FieldStatus.FILLED else []
    result = ToolResult.from_source_output(payload, dict(metadata), tool_name="source_tool")

    # 统一出参契约：状态词已是本轮词汇
    assert result.analysis_status is expected

    # 字段级：工具级状态落成这一栏的状态
    candidates = ensure_field_candidates("主要诊断", "source_tool", result, list(result.payload))
    outcomes = resolve_outcomes(candidates)
    assert outcomes["主要诊断"].status is expected


def test_source_failure_keeps_the_original_reason_and_gains_an_error_code():
    """源侧只带一句 error_details，本轮失败必须带错误码，且原话不丢。"""
    result = ToolResult.from_source_output([], dict(SOURCE_FAILED_METADATA), tool_name="source_tool")
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.TOOL_FAILED.value
    assert "CUDA out of memory" in result.metadata["reason"]
    # 源侧元数据原样留痕，事后查得到「这一栏是按哪个源状态翻过来的」
    assert result.metadata["source_analysis_status"] == "failed"
    assert result.metadata["source_metadata"]["error_details"] == "CUDA out of memory"


def test_source_no_finding_gets_a_reason_because_absent_requires_one():
    """源侧 completed_no_finding 不带理由，本轮 absent 必须带 reason。"""
    result = ToolResult.from_source_output([], dict(SOURCE_NO_FINDING_METADATA), tool_name="x")
    assert result.analysis_status is FieldStatus.ABSENT
    assert result.metadata["reason"].strip()
    assert "completed_no_finding" in result.metadata["reason"]


def test_source_no_finding_is_not_a_failure():
    """「没找到」不能落成失败：失败是阻塞项，确无可以按「-」提交。"""
    result = ToolResult.from_source_output([], dict(SOURCE_NO_FINDING_METADATA), tool_name="x")
    assert result.analysis_status is not FieldStatus.FAILED
    candidates = ensure_field_candidates("主要诊断", "x", result, [])
    outcome = resolve_outcomes(candidates)["主要诊断"]
    assert outcome.status is FieldStatus.ABSENT
    assert outcome.failed is False
    assert outcome.confirmable is False


def test_self_contradictory_source_output_is_rejected():
    """源侧说「没找到」却带着 payload —— 显式报错，不悄悄择一个信。"""
    with pytest.raises(ExtractionError) as excinfo:
        ToolResult.from_source_output(
            [_filled_candidate()], dict(SOURCE_NO_FINDING_METADATA), tool_name="x"
        )
    assert excinfo.value.code is ErrorCode.SOURCE_STATUS_UNKNOWN


def test_translate_source_metadata_keeps_source_traceability():
    """翻译后的元数据带源状态词与源元数据，可回溯。"""
    translated = translate_source_metadata(SOURCE_NO_FINDING_METADATA)
    assert translated["source_analysis_status"] == "completed_no_finding"
    assert translated["source_metadata"]["original_size"] == (512, 512)
    assert "analysis_status" not in translated


# —— 3. 等价路径：两种词汇，同一个结论 ——


@pytest.mark.parametrize(
    ("source_metadata", "native_status"),
    [
        (SOURCE_COMPLETED_METADATA, FieldStatus.FILLED),
        (SOURCE_NO_FINDING_METADATA, FieldStatus.ABSENT),
        (SOURCE_FAILED_METADATA, FieldStatus.FAILED),
    ],
)
def test_source_vocabulary_and_native_vocabulary_agree(source_metadata, native_status):
    """同一件事用两种词汇声明，字段级终态必须逐条相等。

    这是「对照」的落点：源词汇路径与本轮词汇路径走同一段下游链路
    （统一出参 → 字段级候选 → 一栏一终态），结论必须一致。
    """
    source_payload = [_filled_candidate()] if native_status is FieldStatus.FILLED else []
    source_result = ToolResult.from_source_output(
        source_payload, dict(source_metadata), tool_name="source_tool"
    )
    native_result = _native_result(native_status)

    source_outcome = resolve_outcomes(
        ensure_field_candidates("主要诊断", "source_tool", source_result, list(source_result.payload))
    )["主要诊断"]
    native_outcome = resolve_outcomes(
        ensure_field_candidates("主要诊断", "doc_extract", native_result, list(native_result.payload))
    )["主要诊断"]

    assert source_outcome.status is native_outcome.status
    assert source_outcome.status is native_status
    assert source_outcome.value == native_outcome.value


def _native_result(status: FieldStatus) -> ToolResult:
    """本轮词汇的直接声明（对照组的另一条腿）。"""
    if status is FieldStatus.FILLED:
        return ToolResult.filled([_filled_candidate()])
    if status is FieldStatus.ABSENT:
        return ToolResult.absent("来源中确无")
    return ToolResult.failed(ErrorCode.TOOL_FAILED.value, "取材失败")


# —— 4. 映射表 ↔ 实现：锚点结论与源三态的对应 ——


def test_anchor_statuses_map_back_onto_the_source_vocabulary():
    """锚点工具领养的是源 grounding 的三态，结论词换了但语义档位没换。"""
    assert ANCHOR_STATUS_SOURCE_STATUS[AnchorStatus.VERIFIED] == SOURCE_STATUS_COMPLETED
    assert (
        ANCHOR_STATUS_SOURCE_STATUS[AnchorStatus.NO_ANCHOR]
        == SOURCE_STATUS_COMPLETED_NO_FINDING
    )
    for status in (
        AnchorStatus.DRIFTED,
        AnchorStatus.OUT_OF_RANGE,
        AnchorStatus.SOURCE_MISSING,
    ):
        assert ANCHOR_STATUS_SOURCE_STATUS[status] == SOURCE_STATUS_FAILED

    # 对应关系落在登记的源词表内（导入时已断言，这里再钉一次）
    assert set(ANCHOR_STATUS_SOURCE_STATUS.values()) <= set(SOURCE_STATUS_VALUES)


# —— 5. 文档与映射表一致 ——


def test_mapping_doc_records_vocabulary_and_differences():
    """映射文档必须同时写清三个源词汇、三个本轮词汇与工具级→字段级差异。"""
    assert DOC_PATH.exists(), f"缺映射文档：{DOC_PATH}"
    text = DOC_PATH.read_text(encoding="utf-8")

    for source_status in SOURCE_STATUS_VALUES:
        assert source_status in text, f"映射文档没写源词汇 {source_status}"
    for native_status in ("filled", "absent", "failed"):
        assert native_status in text, f"映射文档没写本轮词汇 {native_status}"
    assert "工具级" in text and "字段级" in text, "映射文档没写作用域差异"
    assert "completed_no_finding" in text and "absent" in text


def test_mapping_doc_lists_each_source_status_with_its_target():
    """文档里每个源词汇旁边必须写清它映到哪一档（不能只列词表不列对应）。"""
    text = DOC_PATH.read_text(encoding="utf-8")
    for source_status, target in SOURCE_STATUS_TO_FIELD_STATUS.items():
        assert source_status in text
        assert target.value in text
        # 同一行内出现源词与目标词，说明这一行确实在讲这一条映射
        assert any(
            source_status in line and target.value in line
            for line in text.splitlines()
        ), f"映射文档没有把 {source_status} → {target.value} 写在同一行"


# —— 6. 不留人工豁免开关 ——


def test_this_test_file_has_no_manual_exemption_switch():
    """本文件不得带人工放行口（跳过 / 预期失败标记）。

    「映射表与实现不一致时测试必须失败」这条纪律，靠的就是没有后门：
    有人给某条映射挂上跳过标记，纪律就作废了。所以这里把本文件自己的
    源码扫一遍（禁用词在下面拼出来，免得本文件自己撞上自己）。
    """
    source = inspect.getsource(sys.modules[__name__])
    marker = "pytest.mark."
    for forbidden in (marker + "skip", marker + "xfail", "pytest." + "skip(", "pytest." + "xfail("):
        assert forbidden not in source, f"对照测试里出现人工豁免开关：{forbidden}"
