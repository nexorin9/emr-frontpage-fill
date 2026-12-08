"""出处锚定测试：锚点随原文校验 + 2 步回放。

对应验收：任一字段 2 步内定位回原文句；篡改原文后锚点校验失败并显式标记。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.orchestrator import ExtractionOrchestrator
from frontpage_fill.agent.registry import build_default_registry
from frontpage_fill.cli import main as cli_main
from frontpage_fill.errors import ErrorCode
from frontpage_fill.models import CasePackage, Document, Evidence, FieldCandidate, FieldStatus
from frontpage_fill.tools.evidence_anchor import (
    AnchorStatus,
    EvidenceAnchorTool,
    line_span,
    locate_value,
    replay_all_anchors,
    replay_field_anchor,
    verify_anchor,
    verify_anchor_in_document,
)

FIXTURE = Path("tests/fixtures/case_pack_demo")


@pytest.fixture(scope="module")
def package() -> CasePackage:
    """真实形态样例病历包（GB18030 出院记录 + 结构化导出 xlsx）。"""
    return load_case_pack(FIXTURE)


@pytest.fixture(scope="module")
def candidates(package: CasePackage) -> list[FieldCandidate]:
    """跑一遍取材，拿到带出处的候选值。"""
    orchestrator = ExtractionOrchestrator(
        registry=build_default_registry(),
        required_fields=["主要诊断", "主要手术", "离院方式"],
    )
    return orchestrator.run(package).candidates


# —— 锚点校验：原文未动 ——


def test_anchor_verifies_against_untouched_original(package: CasePackage, candidates) -> None:
    """原文没动过时，锚点区间里的内容与锚定原文句逐字相等。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None

    check = verify_anchor(evidence, package)
    assert check.status is AnchorStatus.VERIFIED
    assert check.ok is True
    assert check.error_code == ""
    document = package.document_by_type(evidence.doc_type)
    assert document is not None
    assert document.text[evidence.char_start : evidence.char_end] == evidence.quote
    assert "逐字相等" in check.reason


def test_verified_anchor_reports_line_and_quote_ambiguity(package: CasePackage, candidates) -> None:
    """行号对不上、同一句出现多次，都要在结论里说清（但不判成漂移）。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None
    shifted = Evidence(
        doc_type=evidence.doc_type,
        doc_id=evidence.doc_id,
        line_no=evidence.line_no + 3,
        char_start=evidence.char_start,
        char_end=evidence.char_end,
        quote=evidence.quote,
    )
    check = verify_anchor(shifted, package)
    assert check.status is AnchorStatus.VERIFIED
    assert check.line_mismatch is True
    assert "行号" in check.reason


# —— 锚点校验：原文被改写 ——


def test_rewritten_original_marks_anchor_drifted(package: CasePackage, candidates) -> None:
    """原文被改写 → 锚点校验失败并显式标记；区间不被静默挪走。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None

    tampered = CasePackage(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        documents=[
            Document(
                doc_type=doc.doc_type,
                doc_id=doc.doc_id,
                text=doc.text.replace(evidence.quote, "急性化脓性阑尾炎（未穿孔）"),
                encoding=doc.encoding,
            )
            if doc.doc_type == evidence.doc_type
            else doc
            for doc in package.documents
        ],
        tables=list(package.tables),
    )

    check = verify_anchor(evidence, tampered)
    assert check.status is AnchorStatus.DRIFTED
    assert check.failed is True
    assert check.error_code == ErrorCode.ANCHOR_DRIFTED.value
    assert check.actual != check.expected
    assert check.actual == "急性化脓性阑尾炎（未穿孔）"
    # 区间保持原样：不静默改到「差不多」的位置
    assert (check.char_start, check.char_end) == (evidence.char_start, evidence.char_end)


def test_drifted_anchor_is_not_silently_relocated(package: CasePackage, candidates) -> None:
    """锚点漂移后回放**不返回原文句**（回放未完成），但要给出当前内容供人工核对。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None
    tampered = CasePackage(
        documents=[
            Document(
                doc_type=doc.doc_type,
                doc_id=doc.doc_id,
                text=doc.text.replace(evidence.quote, "急性化脓性阑尾炎（未穿孔）"),
                encoding=doc.encoding,
            )
            if doc.doc_type == evidence.doc_type
            else doc
            for doc in package.documents
        ],
        tables=list(package.tables),
    )
    resolution = replay_field_anchor("主要诊断", candidates, tampered)
    assert resolution.replayed is False
    assert resolution.quote == ""
    assert resolution.status is AnchorStatus.DRIFTED
    assert resolution.check is not None
    assert resolution.check.actual == "急性化脓性阑尾炎（未穿孔）"
    assert resolution.steps[0].action == "字段 → 出处"


def test_out_of_range_anchor_is_flagged(package: CasePackage, candidates) -> None:
    """区间越界（原文被截断）→ 显式失败，不静默改区间。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None
    broken = Evidence(
        doc_type=evidence.doc_type,
        doc_id=evidence.doc_id,
        line_no=evidence.line_no,
        char_start=evidence.char_start,
        char_end=evidence.char_end + 5000,
        quote=evidence.quote,
    )
    check = verify_anchor(broken, package)
    assert check.status is AnchorStatus.OUT_OF_RANGE
    assert check.error_code == ErrorCode.ANCHOR_OUT_OF_RANGE.value
    assert "超出原文长度" in check.reason


def test_missing_source_is_flagged(package: CasePackage, candidates) -> None:
    """锚点指向的来源不在包里 → 显式失败（不是「锚点没问题」）。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None
    orphan = Evidence(
        doc_type="会诊记录",
        doc_id="会诊记录.txt",
        line_no=evidence.line_no,
        char_start=evidence.char_start,
        char_end=evidence.char_end,
        quote=evidence.quote,
    )
    check = verify_anchor(orphan, package)
    assert check.status is AnchorStatus.SOURCE_MISSING
    assert check.error_code == ErrorCode.ANCHOR_SOURCE_MISSING.value


def test_table_anchor_verifies_and_detects_removed_row(package: CasePackage, candidates) -> None:
    """结构化来源的行锚点同样随当前表格校验；行被删掉即显式失败。"""
    table_candidate = next(
        c for c in candidates if c.evidence and c.evidence.char_start == 0 and c.evidence.doc_id != ""
    )
    evidence = table_candidate.evidence
    assert evidence is not None
    check = verify_anchor(evidence, package)
    assert check.status is AnchorStatus.VERIFIED

    trimmed = CasePackage(
        inpatient_no=package.inpatient_no,
        case_no=package.case_no,
        documents=list(package.documents),
        tables=[
            type(table)(**{**table.to_dict(), "rows": []}) if table.name == evidence.doc_type else table
            for table in package.tables
        ],
    )
    drifted = verify_anchor(evidence, trimmed)
    assert drifted.status is AnchorStatus.OUT_OF_RANGE
    assert drifted.error_code == ErrorCode.ANCHOR_OUT_OF_RANGE.value


# —— 2 步回放 ——


def test_every_anchored_field_replays_to_source_sentence_in_two_steps(
    package: CasePackage, candidates
) -> None:
    """任一带锚点的字段都能在 2 步内定位回原文句。"""
    resolutions = replay_all_anchors(candidates, package)
    assert resolutions, "样例病历包应当至少有一个带锚点的字段"
    for resolution in resolutions:
        assert resolution.step_count == 2, f"{resolution.field_name} 回放超过 2 步"
        assert resolution.replayed is True
        assert resolution.quote
        assert resolution.quote in resolution.line_text
        assert resolution.steps[0].action == "字段 → 出处"
        assert resolution.steps[1].action == "出处 → 原文句"
        assert resolution.steps[1].target == resolution.quote


def test_replay_reaches_the_very_sentence_the_coder_quotes(package: CasePackage, candidates) -> None:
    """回放到的那一句，与候选值记的锚定原文句逐字相等。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    resolution = replay_field_anchor("主要诊断", candidates, package)
    assert resolution.evidence is not None
    assert resolution.quote == primary.evidence.quote
    assert resolution.value == primary.value
    assert resolution.step_count == 2


def test_replay_reports_field_without_anchor(package: CasePackage, candidates) -> None:
    """没有锚点的候选（结构化来源且未带行号）不假装能回放。"""
    plain = FieldCandidate(
        field_name="无锚点字段",
        value="某个值",
        status=FieldStatus.FILLED,
        evidence=None,
    )
    resolution = replay_field_anchor("无锚点字段", [plain], package)
    assert resolution.replayed is False
    assert resolution.step_count == 0
    assert "没有出处锚点" in resolution.reason


def test_replay_of_unknown_field_is_explicit(package: CasePackage, candidates) -> None:
    """字段不存在 → 显式说没有候选值，不返回空回放。"""
    resolution = replay_field_anchor("不存在的字段", candidates, package)
    assert resolution.replayed is False
    assert "没有" in resolution.reason


# —— 工具契约 ——


def test_tool_locates_value_and_builds_anchor(package: CasePackage) -> None:
    """工具按取值在包里建立锚点，并随原文校验。"""
    tool = EvidenceAnchorTool()
    result = tool.invoke({"field_name": "主要诊断", "value": "急性化脓性阑尾炎（穿孔性）"}, package)
    assert result.analysis_status is FieldStatus.FILLED
    candidate = result.payload[0]
    assert candidate.evidence is not None
    assert candidate.evidence.quote == "急性化脓性阑尾炎（穿孔性）"
    assert candidate.evidence.line_no >= 1
    assert result.metadata["anchor_status"] == AnchorStatus.VERIFIED.value
    assert len(result.metadata["steps"]) == 2


def test_tool_reports_absent_when_value_nowhere_in_sources(package: CasePackage) -> None:
    """来源中确无该取值 → absent（不是 failed，也不是「锚点没问题」）。"""
    result = EvidenceAnchorTool().invoke(
        {"field_name": "主要诊断", "value": "并不存在的诊断名"}, package
    )
    assert result.analysis_status is FieldStatus.ABSENT
    assert "来源中确无" in result.metadata["reason"]
    assert result.payload == []


def test_tool_reports_failed_when_recorded_anchor_drifted(package: CasePackage, candidates) -> None:
    """给了已记录的锚点、而原文已被改写 → failed 并带错误码，不静默改区间。"""
    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    evidence = primary.evidence
    assert evidence is not None
    tampered = CasePackage(
        documents=[
            Document(
                doc_type=doc.doc_type,
                doc_id=doc.doc_id,
                text=doc.text.replace(evidence.quote, "急性化脓性阑尾炎（未穿孔）"),
                encoding=doc.encoding,
            )
            if doc.doc_type == evidence.doc_type
            else doc
            for doc in package.documents
        ],
        tables=list(package.tables),
    )
    result = EvidenceAnchorTool().invoke(
        {
            "field_name": "主要诊断",
            "value": evidence.quote,
            "expected": evidence.to_dict(),
        },
        tampered,
    )
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.ANCHOR_DRIFTED.value
    assert result.payload == []


def test_tool_rejects_args_outside_contract(package: CasePackage) -> None:
    """入参不合规 → E2004，工具的 run 根本没被调用。"""
    from frontpage_fill.errors import ExtractionError

    with pytest.raises(ExtractionError) as err:
        EvidenceAnchorTool().invoke({"field_name": "主要诊断"}, package)
    assert err.value.code is ErrorCode.TOOL_ARGS_INVALID

    with pytest.raises(ExtractionError) as err:
        EvidenceAnchorTool().invoke(
            {"field_name": "主要诊断", "value": "x", "多一个参数": 1}, package
        )
    assert err.value.code is ErrorCode.TOOL_ARGS_INVALID


def test_tool_is_registered_by_name() -> None:
    """锚定工具在默认注册表里按名字键登记（可按名派发）。"""
    registry = build_default_registry()
    assert "evidence_anchor" in registry.visible_names()
    assert registry.instantiated_count == 0
    tool = registry.get("evidence_anchor")
    assert tool.name == "evidence_anchor"


# —— 定位辅助 ——


def test_locate_value_finds_sentence_in_document(package: CasePackage) -> None:
    """取值 → 位置：文书里能定位到句，并给出行号与字符区间。"""
    evidence = locate_value(package, "急性化脓性阑尾炎（穿孔性）")
    assert evidence is not None
    document = package.document_by_type(evidence.doc_type)
    assert document is not None
    assert document.text[evidence.char_start : evidence.char_end] == evidence.quote
    span = line_span(document.text, evidence.line_no)
    assert span is not None
    assert span[0] <= evidence.char_start and evidence.char_end <= span[1]


def test_locate_value_returns_none_when_absent(package: CasePackage) -> None:
    assert locate_value(package, "并不存在的诊断名") is None


def test_verify_anchor_in_document_reports_missing_document(package: CasePackage) -> None:
    """文书不在包里 → 来源缺失，而不是「校验通过」。"""
    orphan = Evidence(
        doc_type="病理报告",
        doc_id="病理报告.txt",
        line_no=1,
        char_start=0,
        char_end=4,
        quote="abcd",
    )
    check = verify_anchor_in_document(orphan, Document("病理报告", "病理报告.txt", "abcd", "utf-8"))
    assert check.status is AnchorStatus.VERIFIED
    assert verify_anchor(orphan, package).status is AnchorStatus.SOURCE_MISSING


# —— CLI 回放入口 ——


def test_cli_anchor_writes_replay_record(tmp_path: Path) -> None:
    """CLI 回放入口落一份可核对的回放记录（每段两步 + 校验结论）。"""
    exit_code = cli_main(
        ["anchor", "--case", str(FIXTURE), "--field", "主要诊断", "--out", str(tmp_path)]
    )
    assert exit_code == 0
    payload = json.loads((tmp_path / "anchor-replay.json").read_text(encoding="utf-8"))
    assert payload["verified"] == 1
    assert payload["failed"] == 0
    resolution = payload["resolutions"][0]
    assert resolution["field_name"] == "主要诊断"
    assert resolution["step_count"] == 2
    assert resolution["replayed"] is True
    assert resolution["quote"] == "急性化脓性阑尾炎（穿孔性）"
    assert resolution["line_no"] >= 1
    assert resolution["steps"][0]["action"] == "字段 → 出处"
    assert resolution["steps"][1]["action"] == "出处 → 原文句"


def test_cli_anchor_replays_from_trace_without_rerunning_extraction(tmp_path: Path) -> None:
    """事后复盘：给一份取材轨迹 JSON，直接回放，不必重跑取材。"""
    extract_dir = tmp_path / "extract"
    assert cli_main(["extract", "--case", str(FIXTURE), "--out", str(extract_dir)]) == 0
    trace_path = extract_dir / "extraction-trace.json"
    assert trace_path.exists()

    exit_code = cli_main(["anchor", "--trace", str(trace_path), "--out", str(tmp_path / "replay")])
    payload = json.loads((tmp_path / "replay" / "anchor-replay.json").read_text(encoding="utf-8"))
    assert exit_code == 0
    assert payload["verified"] >= 1
    for resolution in payload["resolutions"]:
        assert resolution["step_count"] == 2
        assert resolution["replayed"] is True


def test_cli_anchor_without_input_is_rejected(tmp_path: Path) -> None:
    """既不给 --case 也不给 --trace → 显式报错退出码 2。"""
    assert cli_main(["anchor", "--out", str(tmp_path)]) == 2


# —— 界面回跳（与模块共用同一处锚点判定）——


@pytest.fixture(scope="module")
def qapp():
    """离屏 Qt 应用（界面类用例共用）。"""
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from frontpage_fill.ui.theming import apply_theme

    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    return app


def test_panel_shows_two_step_replay_path(qapp, package: CasePackage, candidates) -> None:
    """界面里的回放路径就是两步：字段 → 出处 → 原文句。"""
    from frontpage_fill.ui.evidence_panel import EvidencePanel

    primary = next(c for c in candidates if c.field_name == "主要诊断" and c.evidence)
    panel = EvidencePanel()
    panel.set_evidence(
        primary.evidence,
        package.document_by_type(primary.evidence.doc_type),
        status="filled",
        basis="测试依据",
        field_name="主要诊断",
    )
    path = panel.replay_path_text
    assert "第 1 步 字段 主要诊断 → 出处" in path
    assert "第 2 步 出处 → 原文句" in path
    assert "第 25 行" in path


def test_viewer_flags_drift_with_shared_verification(qapp) -> None:
    """原文被改写时，回跳原文窗口明说「锚点校验失败」（与模块同一处判定）。"""
    from frontpage_fill.ui.source_viewer import SourceViewerDialog

    document = Document("出院记录", "出院记录.txt", "1. 急性化脓性阑尾炎（穿孔性）", "utf-8")
    good = Evidence("出院记录", "出院记录.txt", 1, 3, 16, "急性化脓性阑尾炎（穿孔性）")
    viewer = SourceViewerDialog(document, good)
    assert viewer.notice_text == ""

    drifted = Evidence("出院记录", "出院记录.txt", 1, 3, 16, "急性化脓性阑尾炎（未穿孔）")
    viewer2 = SourceViewerDialog(document, drifted)
    assert "锚点校验失败" in viewer2.notice_text
