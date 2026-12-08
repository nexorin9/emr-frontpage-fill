"""数据地基自检：内部模型、字段三态与取数适配器统一契约。

锁住三组不变量：

1. **序列化往返逐字段相等**：``CasePackage`` / ``FieldCandidate`` / ``Evidence`` /
   ``Document`` / ``StructuredTable`` / ``SourceResult`` 经 JSON 往返后逐字段相等，
   轨迹文件因此可回放（不丢正文、不丢行）。
2. **三态互斥**：``failed``（取材失败）与 ``absent``（来源中确无）不可互换，
   换态显式抛 ``TristateViolationError``，原候选不被就地改写。
3. **缺列 → 整源 failed**：缺失列名随失败一起返回，且不从残缺来源推断任何值
   （不产出半截行）。
"""

from __future__ import annotations

import json
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any

import pytest

from frontpage_fill.adapters.base import (
    BaseAdapter,
    failure_result,
    filled_result,
    missing_columns,
    missing_columns_result,
)
from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.models import (
    CasePackage,
    Document,
    Evidence,
    FieldCandidate,
    FieldState,
    FieldStatus,
    OrderState,
    SourceOutcome,
    SourceResult,
    StructuredTable,
    TristateViolationError,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"


# —— 取样工具 ——


def _sample_evidence() -> Evidence:
    return Evidence(
        doc_type="出院记录",
        doc_id="出院记录.txt",
        line_no=25,
        char_start=472,
        char_end=485,
        quote="急性化脓性阑尾炎（穿孔性）",
    )


def _sample_candidate() -> FieldCandidate:
    return FieldCandidate(
        field_name="主要诊断",
        value="急性化脓性阑尾炎（穿孔性）",
        status=FieldStatus.FILLED,
        evidence=_sample_evidence(),
        basis="domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条",
        basis_kind="明文",
        confidence=0.9,
        source_tool="doc_extract",
        note="诊断类型=主要诊断",
    )


def _sample_package() -> CasePackage:
    return CasePackage(
        inpatient_no="ZY0012345",
        case_no="BA2024011500",
        admission_time="2024-01-10 09:20:00",
        discharge_time="2024-01-15 11:05:00",
        documents=[
            Document(
                doc_type="出院记录",
                doc_id="出院记录.txt",
                text="患者入院后行阑尾切除术，术后恢复良好。\n主要诊断：急性化脓性阑尾炎（穿孔性）\n",
                encoding="gb18030",
            )
        ],
        tables=[
            StructuredTable(
                name="住院病案首页",
                doc_id="住院病案首页_结构化导出.xlsx",
                columns=["住院号", "病案号", "诊断类型", "诊断名称"],
                rows=[
                    {
                        "住院号": "ZY0012345",
                        "病案号": "BA2024011500",
                        "诊断类型": "主要诊断",
                        "诊断名称": "急性化脓性阑尾炎（穿孔性）",
                        "__meta__": {"table_name": "住院病案首页", "doc_id": "住院病案首页_结构化导出.xlsx", "row_no": 2},
                    },
                    {
                        "住院号": "ZY0012345",
                        "病案号": "BA2024011500",
                        "诊断类型": "其他诊断",
                        "诊断名称": "阑尾周围脓肿",
                        "__meta__": {"table_name": "住院病案首页", "doc_id": "住院病案首页_结构化导出.xlsx", "row_no": 3},
                    },
                ],
                skipped_rows=1,
                status="filled",
                missing_columns=[],
                notes=["字段「备注」超长（原文 2400 字符）已截断至 2000"],
            )
        ],
        reports=[{"exam_no": "EX20240112001", "report_type": "病理", "report_text": "急性化脓性阑尾炎"}],
        source_kind="file_drop",
        warnings=["结构化来源中未取到住院号，住院登记信息留空"],
        source_results=[
            filled_result("住院病案首页", row_count=2),
            failure_result("报告接口", "E1002", "编码探测失败"),
        ],
    )


def _assert_same(actual: Any, expected: Any) -> None:
    """逐字段比较两个 dataclass 实例。"""
    assert type(actual) is type(expected)
    for spec in dataclass_fields(actual):
        assert getattr(actual, spec.name) == getattr(expected, spec.name), f"字段 {spec.name} 不相等"


# —— 1. 序列化往返 ——


def test_case_package_round_trips_field_by_field():
    """CasePackage 经 JSON 往返后逐字段相等（文书正文与表格行都不丢）。"""
    original = _sample_package()
    payload = json.loads(json.dumps(original.to_dict(), ensure_ascii=False))
    restored = CasePackage.from_dict(payload)
    _assert_same(restored, original)


def test_case_package_round_trip_keeps_document_text_and_table_rows():
    """往返后文书正文与结构化行原样保留 —— 轨迹可回放的前提。"""
    original = _sample_package()
    restored = CasePackage.from_dict(json.loads(json.dumps(original.to_dict(), ensure_ascii=False)))
    assert restored.documents[0].text == original.documents[0].text
    assert restored.tables[0].rows == original.tables[0].rows
    assert restored.tables[0].skipped_rows == original.tables[0].skipped_rows
    assert restored.tables[0].notes == original.tables[0].notes
    assert restored.reports == original.reports


def test_field_candidate_round_trips_field_by_field():
    """FieldCandidate 往返后逐字段相等，出处锚点不丢。"""
    original = _sample_candidate()
    restored = FieldCandidate.from_dict(json.loads(json.dumps(original.to_dict(), ensure_ascii=False)))
    _assert_same(restored, original)
    assert restored.evidence is not None
    assert restored.evidence.quote == "急性化脓性阑尾炎（穿孔性）"
    assert restored.status is FieldStatus.FILLED


def test_evidence_round_trips_and_keeps_locator():
    """Evidence 往返后定位串不变（界面「回跳原文」依赖它）。"""
    original = _sample_evidence()
    restored = Evidence.from_dict(json.loads(json.dumps(original.to_dict(), ensure_ascii=False)))
    _assert_same(restored, original)
    assert restored.locator() == original.locator()


def test_document_and_table_round_trip_field_by_field():
    """Document / StructuredTable 往返后逐字段相等。"""
    package = _sample_package()
    doc = Document.from_dict(json.loads(json.dumps(package.documents[0].to_dict(), ensure_ascii=False)))
    _assert_same(doc, package.documents[0])
    table = StructuredTable.from_dict(json.loads(json.dumps(package.tables[0].to_dict(), ensure_ascii=False)))
    _assert_same(table, package.tables[0])


def test_source_result_round_trips_field_by_field():
    """SourceResult 往返后逐字段相等，失败码与缺失列名不丢。"""
    original = missing_columns_result("住院病案首页", ["诊断类型", "诊断名称"])
    restored = SourceResult.from_dict(json.loads(json.dumps(original.to_dict(), ensure_ascii=False)))
    _assert_same(restored, original)
    assert restored.failed is True
    assert restored.missing_columns == ["诊断类型", "诊断名称"]
    assert restored.error_code == "E1003"


def test_case_package_round_trip_from_real_fixture():
    """真实形态病历包往返后逐字段相等。"""
    original = load_case_pack(FIXTURE_DIR)
    restored = CasePackage.from_dict(json.loads(json.dumps(original.to_dict(), ensure_ascii=False)))
    _assert_same(restored, original)


# —— 2. 字段三态互斥 ——


def test_failed_and_absent_cannot_convert_to_each_other():
    """failed ↔ absent 转换显式抛错。"""
    with pytest.raises(TristateViolationError) as excinfo:
        FieldStatus.FAILED.transition_to(FieldStatus.ABSENT)
    assert "failed" in str(excinfo.value) and "absent" in str(excinfo.value)

    with pytest.raises(TristateViolationError):
        FieldStatus.ABSENT.transition_to(FieldStatus.FAILED)


def test_failed_and_absent_are_mutually_exclusive_flags():
    """两个方向的可判定性互为否定。"""
    assert FieldStatus.FAILED.can_transition_to(FieldStatus.ABSENT) is False
    assert FieldStatus.ABSENT.can_transition_to(FieldStatus.FAILED) is False
    assert FieldStatus.FAILED.can_transition_to(FieldStatus.FAILED) is True
    assert FieldStatus.FILLED.can_transition_to(FieldStatus.ABSENT) is True
    assert FieldStatus.FILLED.can_transition_to(FieldStatus.FAILED) is True
    assert FieldStatus.ABSENT.can_transition_to(FieldStatus.ABSENT) is True


def test_candidate_with_status_raises_and_keeps_original_unchanged():
    """候选换态越界时抛错，且原候选不被就地改写。"""
    failed = FieldCandidate(
        field_name="主要诊断",
        value=None,
        status=FieldStatus.FAILED,
        source_tool="structured_source",
        note="取材失败：[E1003] 结构化来源缺列",
    )
    with pytest.raises(TristateViolationError) as excinfo:
        failed.with_status(FieldStatus.ABSENT)
    assert "主要诊断" in str(excinfo.value)
    assert failed.status is FieldStatus.FAILED
    assert failed.value is None

    absent = FieldCandidate(
        field_name="主要手术",
        value=None,
        status=FieldStatus.ABSENT,
        source_tool="structured_source",
    )
    with pytest.raises(TristateViolationError):
        absent.with_status(FieldStatus.FAILED)
    assert absent.status is FieldStatus.ABSENT


def test_candidate_with_status_allows_legal_transitions():
    """合法换态照常放行，并保留其余字段。"""
    candidate = _sample_candidate()
    changed = candidate.with_status(FieldStatus.FAILED, note="回写失败")
    assert changed.status is FieldStatus.FAILED
    assert changed.evidence == candidate.evidence
    assert changed.note == "回写失败"
    assert candidate.status is FieldStatus.FILLED  # 原对象不动


def test_failed_status_is_flagged_as_failure():
    """failed 是独立失败支，属性上可判定。"""
    assert FieldStatus.FAILED.is_failure is True
    assert FieldStatus.ABSENT.is_failure is False
    assert FieldStatus.FILLED.is_failure is False


# —— 3. 字段态 / 整单态取值集合 ——


def test_field_state_covers_spec_states():
    """字段态取值集合与 spec.md「业务状态生命周期」一致。"""
    values = {state.value for state in FieldState}
    assert values == {
        "unresolved",
        "candidate",
        "confirmed",
        "blank_with_reason",
        "submitted",
        "accepted",
        "failed",
    }


def test_order_state_covers_spec_states():
    """整单态取值集合与 spec.md 一致。"""
    values = {state.value for state in OrderState}
    assert values == {
        "received",
        "extracting",
        "candidates_ready",
        "confirming",
        "submitting",
        "submitted",
        "accepted",
        "rejected",
        "pending_ack",
        "replaying",
    }


# —— 4. 取数适配器统一契约：缺列 → 整源 failed ——


class _DemoAdapter(BaseAdapter):
    """测试用适配器：按必备列校验，缺列即整源 failed。"""

    name = "demo"
    source_kind = "file_drop"
    required_columns = ("住院号", "诊断类型", "诊断名称")

    def fetch(self, **params: Any) -> CasePackage:
        package = CasePackage(source_kind=self.source_kind)
        result = self.check_required_columns(params.get("columns", []), "住院病案首页")
        if result is not None:
            self.record(package, result)
            return package
        self.record(package, filled_result("住院病案首页", row_count=1))
        return package


def test_missing_columns_result_carries_column_names_and_error_code():
    """缺列 → 整源 failed，结果对象带缺失列名与错误码。"""
    result = missing_columns_result("住院病案首页", ["诊断类型", "诊断名称"])
    assert result.status is SourceOutcome.FAILED
    assert result.failed is True
    assert result.missing_columns == ["诊断类型", "诊断名称"]
    assert result.error_code == "E1003"
    assert "不从残缺来源推断任何值" in result.message


def test_missing_columns_helper_keeps_order_and_dedupes():
    """缺失列清单保序去重。"""
    assert missing_columns(["住院号", "诊断名称"], ["住院号", "诊断类型", "诊断名称", "诊断类型"]) == ["诊断类型"]


def test_adapter_marks_whole_source_failed_and_returns_no_rows():
    """缺列时该来源整源 failed，不产出半截数据。"""
    adapter = _DemoAdapter()
    package = adapter.fetch(columns=["住院号", "病案号"])

    assert len(package.source_results) == 1
    failed = package.source_results[0]
    assert failed.failed is True
    assert failed.missing_columns == ["诊断类型", "诊断名称"]
    assert failed.error_code == "E1003"
    assert package.tables == []  # 不产出半截行
    assert package.failed_sources() == [failed]
    assert package.warnings and "住院病案首页" in package.warnings[0]


def test_adapter_records_success_when_columns_present():
    """列齐时来源记 filled。"""
    adapter = _DemoAdapter()
    package = adapter.fetch(columns=["住院号", "诊断类型", "诊断名称"])
    assert package.source_results[0].status is SourceOutcome.FILLED
    assert package.failed_sources() == []


def test_file_drop_missing_columns_yields_failed_source_with_names(tmp_path):
    """真实文件投递形态：缺列 → 该来源整源 failed + 缺失列名。"""
    broken = tmp_path / "病历包"
    broken.mkdir()
    header = "住院号,病案号\nZY001,BA001\n"
    (broken / "结构化导出.csv").write_text(header, encoding="utf-8")

    package = load_case_pack(broken)
    table = package.tables[0]
    assert table.status == "failed"
    assert table.missing_columns == ["诊断类型", "诊断名称"]
    assert table.rows == []  # 不从残缺文件推断任何值

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].error_code == "E1003"
    assert failed[0].missing_columns == ["诊断类型", "诊断名称"]


def test_file_drop_healthy_source_records_filled_result():
    """列齐的真实病历包：来源记 filled，失败清单为空。"""
    package = load_case_pack(FIXTURE_DIR)
    assert package.failed_sources() == []
    assert any(result.status is SourceOutcome.FILLED for result in package.source_results)
