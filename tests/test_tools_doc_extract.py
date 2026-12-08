"""取材工具②文书要素抽取的验收用例（任务 22）。

锁住本任务的不变量：

1. **三类文书都能抽**：出院记录（诊断 / 离院方式 / 手术操作）、手术记录
   （手术名称 / 手术日期）、病理报告（病理诊断），每类至少一条正例。
2. **三态不混淆**：取到 → ``filled``；文书里确无 → ``absent``；文书读不出来
   或解析异常 → ``failed``（带错误码）。「工具不支持这个要素」是第四种，
   落在 ``E2007`` 显式报错一侧，**不是 absent**。
3. **出处锚点可回放**：每条候选带文书名 + 行号 + 字符区间，且
   ``doc.text[char_start:char_end] == quote``（两步内回放到原文句）。
4. **原文不改写**：要素句保留原文表述，不做同义改写；GB18030 文书读出来
   不乱码、不出替换字符。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import CasePackage, Document, FieldStatus
from frontpage_fill.tools.doc_extract import DocExtractTool

# —— 样例文书 ——

DISCHARGE_RECORD = """出院记录
患者姓名：某某，男，61岁，汉族
住院号：<示例住院号-04>  病案号：<示例病案号-04>
入院时间：2026-03-19 13:05  出院时间：2026-03-28 09:50
一、入院情况
主诉：持续胸痛 6 小时。
二、诊疗经过
急诊行经皮冠状动脉介入治疗，植入药物洗脱支架 1 枚。
三、出院情况
患者无胸痛发作，心电图 ST 段回落至基线，按治愈出院。
四、出院诊断
1. 急性 ST 段抬高型心肌梗死
2. 高血压 3 级（极高危）
"""

SURGERY_NOTE = """手术记录
患者姓名：某某，男，47岁，汉族
术前诊断：急性化脓性阑尾炎（穿孔性）
手术名称：腹腔镜下阑尾切除术
手术日期：2026-03-03
手术方式：全身麻醉
"""

PATHOLOGY_REPORT = """病理报告
标本名称：右肺上叶后段穿刺活检组织
报告日期：2026-03-14
镜下描述：可见异型上皮细胞巢，核仁明显，免疫组化提示非小细胞癌倾向。
病理诊断：肺恶性肿瘤
"""


def make_case(*documents: Document, **kwargs) -> CasePackage:
    """造一个只含文书的病历包。"""
    package = CasePackage(source_kind="file_drop")
    package.documents.extend(documents)
    package.inpatient_no = kwargs.get("inpatient_no", "<示例住院号-01>")
    package.case_no = kwargs.get("case_no", "<示例病案号-01>")
    return package


def discharge_record(text: str = DISCHARGE_RECORD) -> Document:
    return Document(doc_type="出院记录", doc_id="出院记录.txt", text=text, encoding="utf-8")


def run_tool(tool: DocExtractTool, package: CasePackage, doc_type: str, field_name: str):
    """按工具真实入参契约调一次（走 invoke，契约不合规会被拒）。"""
    return tool.invoke({"doc_type": doc_type, "field_name": field_name}, package)


def only_candidate(result):
    """出参里应恰好有一条候选；多于一条直接判失败（避免测试被噪声蒙混过去）。"""
    assert len(result.payload) == 1, f"期望恰好一条候选，实际 {len(result.payload)} 条"
    return result.payload[0]


# —— 1. 出院记录 ——


def test_primary_diagnosis_carries_replayable_anchor():
    """主要诊断：值 + 文书名 + 行号 + 字符区间，且区间切片等于原文句。"""
    tool = DocExtractTool()
    package = make_case(discharge_record())

    result = run_tool(tool, package, "出院记录", "主要诊断")
    assert result.analysis_status is FieldStatus.FILLED

    candidate = only_candidate(result)
    assert candidate.value == "急性 ST 段抬高型心肌梗死"
    evidence = candidate.evidence
    assert evidence is not None, "候选必须带出处锚点"
    assert evidence.doc_type == "出院记录"
    assert evidence.doc_id == "出院记录.txt"
    assert evidence.line_no == 12, "「1. 急性 ST 段抬高型心肌梗死」在第 12 行"
    assert candidate.source_tool == "doc_extract"
    # 2 步回放：字段 → 出处 → 原文句
    assert evidence.quote == "急性 ST 段抬高型心肌梗死"
    assert candidate.evidence.char_end - candidate.evidence.char_start == len(evidence.quote)


def test_all_diagnoses_returns_every_numbered_entry():
    """出院诊断栏：全量条目各一条候选，各自带锚点。"""
    tool = DocExtractTool()
    package = make_case(discharge_record())

    result = run_tool(tool, package, "出院记录", "出院诊断")
    assert result.analysis_status is FieldStatus.FILLED
    values = [item.value for item in result.payload]
    assert values == ["急性 ST 段抬高型心肌梗死", "高血压 3 级（极高危）"]
    for candidate in result.payload:
        assert candidate.evidence is not None
        assert candidate.evidence.line_no > 0


def test_other_diagnoses_skips_the_first_entry():
    """其他诊断：出院诊断的非首条。"""
    tool = DocExtractTool()
    package = make_case(discharge_record())

    result = run_tool(tool, package, "出院记录", "其他诊断")
    assert result.analysis_status is FieldStatus.FILLED
    assert [item.value for item in result.payload] == ["高血压 3 级（极高危）"]


def test_discharge_method_from_explicit_section():
    """显式「离院方式」小节：整节内容就是离院方式。"""
    tool = DocExtractTool()
    text = "出院记录\n一、入院情况\n主诉：腹痛。\n四、离院方式\n治愈\n"
    package = make_case(discharge_record(text))

    result = run_tool(tool, package, "出院记录", "离院方式")
    assert result.analysis_status is FieldStatus.FILLED
    candidate = only_candidate(result)
    assert candidate.value == "治愈"
    assert candidate.evidence.quote == "治愈"
    assert candidate.evidence.line_no == 5


def test_discharge_method_from_discharge_condition_section():
    """院内出院记录常把离院方式写在「三、出院情况」里，不写独立小节。

    只认「离院方式」小节就会把本来能判的字段判成「来源中确无」。
    """
    tool = DocExtractTool()
    package = make_case(discharge_record())

    result = run_tool(tool, package, "出院记录", "离院方式")
    assert result.analysis_status is FieldStatus.FILLED
    candidate = only_candidate(result)
    assert candidate.value == "治愈"
    assert candidate.evidence.line_no == 10, "「按治愈出院」在第 10 行"
    assert candidate.evidence.quote == "治愈"


def test_discharge_method_transfer_wins_over_general_improvement():
    """「一般情况好转，予转院至上级医院」：病人是转走的，离院方式=转院。

    转归（好转）不是离院方式；先命中「好转」就会把去向填错。
    """
    tool = DocExtractTool()
    text = (
        "出院记录\n"
        "三、出院情况\n"
        "患者无呕血黑便，复查血红蛋白稳定，予转院至上级医院进一步治疗。\n"
    )
    package = make_case(discharge_record(text))

    result = run_tool(tool, package, "出院记录", "离院方式")
    assert result.analysis_status is FieldStatus.FILLED
    assert only_candidate(result).value == "转院"


def test_discharge_method_improvement_without_discharge_wording_is_absent():
    """只写「患者一般情况好转」而没有出院表述 → 不能当成离院方式=好转。"""
    tool = DocExtractTool()
    text = "出院记录\n三、出院情况\n患者一般情况好转。\n"
    package = make_case(discharge_record(text))

    result = run_tool(tool, package, "出院记录", "离院方式")
    assert result.analysis_status is FieldStatus.ABSENT
    assert result.metadata["reason"].strip()


# —— 2. 手术记录 ——


def test_surgery_note_operation_and_date():
    """手术记录：手术名称 + 手术日期，各自带锚点。"""
    tool = DocExtractTool()
    package = make_case(
        Document(doc_type="手术记录", doc_id="手术记录.txt", text=SURGERY_NOTE, encoding="utf-8")
    )

    result = run_tool(tool, package, "手术记录", "主要手术")
    assert result.analysis_status is FieldStatus.FILLED
    candidate = only_candidate(result)
    assert candidate.value == "腹腔镜下阑尾切除术"
    assert candidate.evidence.line_no == 4
    assert candidate.evidence.quote == "腹腔镜下阑尾切除术"
    assert "2026-03-03" in candidate.note

    date_result = run_tool(tool, package, "手术记录", "手术日期")
    assert date_result.analysis_status is FieldStatus.FILLED
    assert only_candidate(date_result).value == "2026-03-03"


# —— 3. 病理报告 ——


def test_pathology_diagnosis_carries_anchor():
    """病理报告：病理诊断取值 + 锚点（病理报告不是「一定没有」）。"""
    tool = DocExtractTool()
    package = make_case(
        Document(doc_type="病理报告", doc_id="病理报告.txt", text=PATHOLOGY_REPORT, encoding="utf-8")
    )

    result = run_tool(tool, package, "病理报告", "病理诊断")
    assert result.analysis_status is FieldStatus.FILLED
    candidate = only_candidate(result)
    assert candidate.value == "肺恶性肿瘤"
    assert candidate.evidence.doc_type == "病理报告"
    assert candidate.evidence.line_no == 5
    assert candidate.evidence.quote == "肺恶性肿瘤"


# —— 4. 三态分界 ——


def test_empty_document_is_absent_not_failed():
    """空文书 → 「来源中确无」，不是取材失败。"""
    tool = DocExtractTool()
    package = make_case(
        Document(doc_type="出院记录", doc_id="出院记录.txt", text="   \n\n", encoding="utf-8")
    )

    result = run_tool(tool, package, "出院记录", "主要诊断")
    assert result.analysis_status is FieldStatus.ABSENT
    assert result.metadata["reason"].strip()
    assert "error_code" not in result.metadata


def test_element_absent_in_document_is_absent():
    """文书里确无该要素 → absent（带理由）。"""
    tool = DocExtractTool()
    package = make_case(
        Document(
            doc_type="病理报告",
            doc_id="病理报告.txt",
            text="病理报告\n标本名称：皮肤活检组织\n",
            encoding="utf-8",
        )
    )

    result = run_tool(tool, package, "病理报告", "病理诊断")
    assert result.analysis_status is FieldStatus.ABSENT
    assert "确无" in result.metadata["reason"]


def test_missing_document_is_absent_when_no_failed_source():
    """包里压根没有这份文书 → absent（不是 failed）。"""
    tool = DocExtractTool()
    package = make_case()

    result = run_tool(tool, package, "病理报告", "病理诊断")
    assert result.analysis_status is FieldStatus.ABSENT
    assert "确无" in result.metadata["reason"]


def test_unsupported_element_raises_instead_of_claiming_absent():
    """工具不支持的要素 → E2007 显式报错，不许回 absent。

    回 absent 会让编码员把「工具没抽」误当成「病历里没有」——
    金标准回归 GOLD-A43 说的就是这个缺陷。
    """
    tool = DocExtractTool()
    package = make_case(discharge_record())

    with pytest.raises(ExtractionError) as excinfo:
        run_tool(tool, package, "出院记录", "联系人")
    assert excinfo.value.code is ErrorCode.TOOL_ELEMENT_UNSUPPORTED
    assert excinfo.value.context["field_name"] == "联系人"


def test_undecodable_source_is_failed_not_absent(tmp_path: Path):
    """文书读不出来（编码不可解码）→ failed 并带原始错误码 E1002。

    取不出来不等于没有值：写成 absent 就把一次可见的故障抹成了空值。
    """
    case_dir = tmp_path / "case_pack"
    case_dir.mkdir()
    (case_dir / "出院记录.txt").write_bytes(b"\x81\x20\xff\xfe")
    (case_dir / "住院登记.csv").write_text(
        "住院号,入院时间,出院时间\n<示例住院号-23>,2026-04-18 22:40,2026-04-26 10:20\n",
        encoding="utf-8",
    )

    package = load_case_pack(case_dir)
    failed = {result.source_name: result for result in package.failed_sources()}
    assert "出院记录.txt" in failed, "读不动的文书必须留下失败来源记录"
    assert failed["出院记录.txt"].error_code == ErrorCode.ENCODING_UNSUPPORTED.value

    tool = DocExtractTool()
    result = run_tool(tool, package, "出院记录", "出院诊断")
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.ENCODING_UNSUPPORTED.value
    assert result.metadata["reason"].strip()
    assert result.metadata["analysis_status"] == FieldStatus.FAILED.value
    assert result.metadata["analysis_status"] != FieldStatus.ABSENT.value


def test_unparseable_document_text_is_failed():
    """文书正文不是文本（坏数据）→ failed（E2008），不是 absent。"""
    tool = DocExtractTool()
    package = make_case(
        Document(doc_type="出院记录", doc_id="出院记录.txt", text=b"\xff\xfe bytes", encoding="utf-8")
    )

    result = run_tool(tool, package, "出院记录", "主要诊断")
    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.DOC_PARSE_FAILED.value


def test_failed_and_absent_never_swap():
    """failed 与 absent 互不相顶：出参三态与错误码/理由各归各家。"""
    tool = DocExtractTool()
    package = make_case(discharge_record())

    absent = run_tool(tool, package, "病理报告", "病理诊断")
    assert absent.analysis_status is FieldStatus.ABSENT
    assert absent.metadata.get("error_code") is None

    broken = make_case(
        Document(doc_type="出院记录", doc_id="出院记录.txt", text=b"\xff\xfe", encoding="utf-8")
    )
    failed = run_tool(tool, broken, "出院记录", "主要诊断")
    assert failed.analysis_status is FieldStatus.FAILED
    assert failed.metadata.get("error_code")


# —— 5. 原文不改写 + 编码不乱码 ——


def test_gb18030_document_is_read_without_mojibake(tmp_path: Path):
    """GB18030 文书端到端读通：不出替换字符，取值与原文逐字相等。"""
    case_dir = tmp_path / "case_pack"
    case_dir.mkdir()
    text = (
        "出院记录\n"
        "三、出院情况\n"
        "患者无胸痛发作，心电图 ST 段回落至基线，按治愈出院。\n"
        "四、出院诊断\n"
        "1. 急性化脓性阑尾炎（穿孔性）\n"
        "备注：含生僻字 𪚥 与 鼹。\n"
    )
    (case_dir / "出院记录.txt").write_bytes(text.encode("gb18030"))

    package = load_case_pack(case_dir)
    doc = package.document_by_type("出院记录")
    assert doc is not None
    assert "�" not in doc.text, "GB18030 文书读出来不能有替换字符"
    assert "𪚥" in doc.text, "GB18030 独占字必须原样读出"

    tool = DocExtractTool()
    result = run_tool(tool, package, "出院记录", "主要诊断")
    assert result.analysis_status is FieldStatus.FILLED
    candidate = only_candidate(result)
    assert candidate.value == "急性化脓性阑尾炎（穿孔性）"
    assert candidate.evidence.quote == candidate.value


def test_every_anchor_replays_to_the_verbatim_source_sentence():
    """锚点不变量：doc.text[char_start:char_end] == quote，且 quote 是原文子串。"""
    tool = DocExtractTool()
    package = make_case(
        discharge_record(),
        Document(doc_type="手术记录", doc_id="手术记录.txt", text=SURGERY_NOTE, encoding="utf-8"),
        Document(doc_type="病理报告", doc_id="病理报告.txt", text=PATHOLOGY_REPORT, encoding="utf-8"),
    )

    queries = [
        ("出院记录", "主要诊断"),
        ("出院记录", "其他诊断"),
        ("出院记录", "出院诊断"),
        ("出院记录", "离院方式"),
        ("手术记录", "主要手术"),
        ("手术记录", "手术日期"),
        ("病理报告", "病理诊断"),
    ]
    checked = 0
    for doc_type, field_name in queries:
        result = run_tool(tool, package, doc_type, field_name)
        assert result.analysis_status is FieldStatus.FILLED, f"{doc_type}/{field_name} 应取到值"
        doc = package.document_by_type(doc_type)
        for candidate in result.payload:
            evidence = candidate.evidence
            assert evidence is not None, f"{doc_type}/{field_name} 的候选缺出处锚点"
            assert doc.text[evidence.char_start : evidence.char_end] == evidence.quote, (
                f"{doc_type}/{field_name} 锚点回放不等：切片与原文句不一致"
            )
            assert evidence.quote in doc.text
            assert evidence.line_no >= 1
            checked += 1
    assert checked >= 8, "锚点校验覆盖的候选数太少，测试没真跑到东西"
