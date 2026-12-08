"""取数适配层①：EMR 病历包文件投递（七类院内真实形态 + 契约对齐）。

测试全部跑**真文件**：真 xlsx、真 csv、真 txt、真 docx。没有替身对象 ——
表头多一行、单元格合并一下、编码换个字节序，出来的差别就在解析结果里。

覆盖的七类形态（任务书点名）：

1. 多表头：标题行 + 分组表头行压着字段名表头，表头靠「已知字段名命中数」定位
2. 合并单元格：分组表头与数据区的合并区都要展开回填
3. 生僻字：GB18030 才解得开的字要解出来，GBK 文件要如实标成 GBK
4. 缺列：整源 failed + 缺失列名，其余来源照常取材
5. 超长字段：截断并留痕（原文长度 + 截断后长度都记）
6. 空值：空单元格读成空串（不是 "None"），整列为空记 absent（不是 failed）
7. 脏行：占位垃圾行与全空行跳过并计数

另附：docx 文书、TSV 分隔符嗅探、多 sheet xlsx、编码读不动只废该来源、
专属来源表按各自的必备列判、列名归一、与取材工具的必备列口径对齐。
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

import pytest
from openpyxl import Workbook

from frontpage_fill.adapters.file_drop import (
    MAX_FIELD_LEN,
    SHARED_REQUIRED_COLUMNS,
    SOURCE_KINDS,
    FileDropAdapter,
    canonical_column,
    load_case_pack,
    required_columns_for,
    sniff_delimiter,
    source_kind_of,
)
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import FieldStatus
from frontpage_fill.tools.structured_source import SOURCE_SPECS, StructuredSourceTool

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"

#: GBK 装得下、GB18030 也装得下的生僻字。
GBK_RARE_CHARS = "髋疝蠡蘡鼹郯鸬"
#: 只有 GB18030 装得下的字（GBK 解码会直接报错）。
GB18030_ONLY_CHARS = "𪚥䶮"

HEADERS = ["住院号", "病案号", "诊断类型", "诊断名称", "诊断代码", "入院病情"]


# —— 夹具构造 ——


def write_xlsx(
    path: Path,
    rows: Sequence[Sequence[Any]],
    *,
    sheet_title: str = "住院病案首页（结构化导出）",
    merges: Iterable[str] = (),
) -> Path:
    """写一份真 xlsx（可带合并区）。"""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    for row_idx, row in enumerate(rows, start=1):
        for col_idx, value in enumerate(row, start=1):
            sheet.cell(row=row_idx, column=col_idx, value=value)
    for merge in merges:
        sheet.merge_cells(merge)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


def write_docx(path: Path, paragraphs: Sequence[str]) -> Path:
    """写一份真 docx（zip + OOXML，不引第三方依赖）。"""
    body = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", document)
        archive.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
    return path


def diagnosis_row(name: str = "急性化脓性阑尾炎（穿孔性）") -> list[Any]:
    return ["住院号示例-001", "病案号示例-001", "主要诊断", name, "K35.9", "有"]


# —— 形态①：多表头 ——


def test_multi_header_xlsx_locates_the_field_header_row(tmp_path: Path) -> None:
    """标题行 + 分组表头行压着字段名表头：表头行要定位到第三行，不能拿前两行当数据。"""
    pack = tmp_path / "pack"
    rows = [
        ["住院病案首页 · 结构化导出（脱敏样例）", None, None, None, None, None],
        ["住院登记", None, "出院诊断", None, None, None],
        list(HEADERS),
        diagnosis_row(),
    ]
    write_xlsx(
        pack / "住院病案首页_结构化导出.xlsx",
        rows,
        merges=["A1:F1", "A2:B2", "C2:F2"],
    )

    package = load_case_pack(pack)
    table = package.tables[0]

    assert table.columns == HEADERS
    assert len(table.rows) == 1, "标题行与分组表头行被当成了数据行"
    assert table.rows[0]["诊断名称"] == "急性化脓性阑尾炎（穿孔性）"
    assert table.rows[0]["__meta__"]["row_no"] == 4  # 出处锚点用的行号是表内真实行号


def test_multi_header_csv_skips_preamble_rows(tmp_path: Path) -> None:
    """CSV 前面压着导出说明行：表头照样定位到真正的字段名行。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    lines = [
        "住院病案首页（结构化导出）",
        "导出时间：2026-03-12 08:00　导出人：病案室",
        "",
        ",".join(HEADERS),
        ",".join(str(value) for value in diagnosis_row()),
    ]
    (pack / "住院病案首页（结构化导出）.csv").write_text(
        "\n".join(lines), encoding="utf-8"
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.columns == HEADERS
    assert len(table.rows) == 1
    assert table.rows[0]["住院号"] == "住院号示例-001"


def test_unknown_table_has_no_header_row(tmp_path: Path) -> None:
    """整张表认不出字段名 → 整源 failed + 报出该来源的必备列，不静默当空表。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "结构化导出.csv").write_text(
        "姓名,年龄,单位\n示例患者,47,普通外科\n", encoding="utf-8"
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.status == "failed"
    assert table.missing_columns == list(SHARED_REQUIRED_COLUMNS)
    assert table.rows == []
    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].error_code == ErrorCode.COLUMN_MISSING.value


# —— 形态②：合并单元格 ——


def test_merged_cells_are_expanded_and_backfilled(tmp_path: Path) -> None:
    """合并区要展开回填：数据区合并的住院号，两个数据行都得有值。"""
    pack = tmp_path / "pack"
    rows = [
        list(HEADERS),
        ["住院号示例-001", "病案号示例-001", "主要诊断", "急性化脓性阑尾炎（穿孔性）", "K35.9", "有"],
        [None, "病案号示例-001", "其他诊断", "急性化脓性腹膜炎", "K35.9", "有"],
    ]
    write_xlsx(pack / "住院病案首页_结构化导出.xlsx", rows, merges=["A2:A3"])

    package = load_case_pack(pack)
    table = package.tables[0]
    assert len(table.rows) == 2
    assert table.rows[0]["住院号"] == "住院号示例-001"
    assert table.rows[1]["住院号"] == "住院号示例-001", "合并区没回填，第二行住院号丢了"
    assert table.rows[1]["诊断名称"] == "急性化脓性腹膜炎"


def test_merged_group_header_does_not_become_a_column(tmp_path: Path) -> None:
    """分组表头是合并的：展开后不能多出「住院登记」这种列。"""
    pack = tmp_path / "pack"
    rows = [
        ["住院登记", None, "出院诊断", None],
        list(HEADERS),
        diagnosis_row(),
    ]
    write_xlsx(pack / "住院病案首页_结构化导出.xlsx", rows, merges=["A1:B1", "C1:D1"])

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.columns == HEADERS
    assert "住院登记" not in table.columns


# —— 形态③：生僻字与编码 ——


def test_gb18030_only_characters_are_decoded(tmp_path: Path) -> None:
    """GBK 装不下的字要解出来，且如实标成 GB18030。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    text = f"生僻字校验位：{GBK_RARE_CHARS}{GB18030_ONLY_CHARS}\n出院诊断：急性化脓性阑尾炎（穿孔性）\n"
    (pack / "出院记录.txt").write_bytes(text.encode("gb18030"))

    package = load_case_pack(pack)
    document = package.documents[0]
    assert document.encoding == "gb18030"
    assert GB18030_ONLY_CHARS in document.text
    assert GBK_RARE_CHARS in document.text
    assert "�" not in document.text, "出现了替换字符，说明解码乱码"


def test_gbk_file_is_labelled_gbk_not_gb18030(tmp_path: Path) -> None:
    """GBK 内容要标成 GBK：GB18030 是超集，先试 gbk 才能把两者分开。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    text = f"生僻字校验位：{GBK_RARE_CHARS}\n"
    (pack / "出院记录.txt").write_bytes(text.encode("gbk"))

    package = load_case_pack(pack)
    document = package.documents[0]
    assert document.encoding == "gbk"
    assert GBK_RARE_CHARS in document.text


def test_utf8_bom_is_stripped_so_columns_still_match(tmp_path: Path) -> None:
    """带 UTF-8 BOM 的 CSV：首列表头不能变成「\\ufeff住院号」而被误判成缺列。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "结构化导出.csv").write_bytes(
        ("﻿" + ",".join(HEADERS) + "\n" + ",".join(str(v) for v in diagnosis_row()) + "\n").encode(
            "utf-8"
        )
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.status == "filled"
    assert table.columns[0] == "住院号"
    assert package.failed_sources() == []


def test_unreadable_encoding_fails_only_that_source(tmp_path: Path) -> None:
    """编码读不动 → 该文件来源 failed（E1002），其余文件照常取材。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "出院记录.txt").write_bytes(b"\xff\xfe\xfd\xfc")
    write_xlsx(pack / "住院病案首页_结构化导出.xlsx", [list(HEADERS), diagnosis_row()])

    package = load_case_pack(pack)

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].source_name == "出院记录.txt"
    assert failed[0].error_code == ErrorCode.ENCODING_UNSUPPORTED.value
    assert package.documents == [], "读不动的文书不能变成半截正文"
    # 其余来源照常：一份出不了院记录不能把整包拖死
    assert package.tables[0].status == "filled"
    assert package.tables[0].rows[0]["诊断名称"] == "急性化脓性阑尾炎（穿孔性）"


# —— 形态④：缺列 ——


def test_dedicated_source_missing_column_fails_whole_source(tmp_path: Path) -> None:
    """专属来源表缺必备列 → 整源 failed + 缺失列名；其余来源照常取材。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "住院登记.csv").write_text(
        "住院号,入院时间,出院时间\n住院号示例-001,2026-03-02 09:20,2026-03-11 11:05\n",
        encoding="utf-8",
    )
    (pack / "出院诊断.csv").write_text(
        "诊断类型,诊断代码\n主要诊断,K35.9\n", encoding="utf-8"
    )

    package = load_case_pack(pack)

    diagnosis = package.table_by_name("出院诊断.csv")
    assert diagnosis is not None
    assert diagnosis.status == "failed"
    assert diagnosis.missing_columns == ["诊断名称"]
    assert diagnosis.rows == [], "缺列的来源不产出半截行"

    failed = [item for item in package.failed_sources() if item.source_name == "出院诊断.csv"]
    assert len(failed) == 1
    assert failed[0].error_code == ErrorCode.COLUMN_MISSING.value
    assert failed[0].missing_columns == ["诊断名称"]

    registration = package.table_by_name("住院登记.csv")
    assert registration is not None and registration.status == "filled"
    assert package.inpatient_no == "住院号示例-001"


def test_shared_export_table_missing_columns_reports_names(tmp_path: Path) -> None:
    """首页导出表缺列 → 整源 failed + 缺失列名（共享表按主表必备列判）。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "结构化导出.csv").write_text(
        "住院号,病案号\n住院号示例-001,病案号示例-001\n", encoding="utf-8"
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.status == "failed"
    assert table.missing_columns == ["诊断类型", "诊断名称"]
    assert table.rows == []


def test_dedicated_table_uses_its_own_required_columns(tmp_path: Path) -> None:
    """住院登记专属表按住院登记的必备列判：不能拿首页导出表的必备列去卡它。

    病案室常把四类来源拆成四个文件投递。住院登记表只有住院号 / 入院时间 /
    出院时间三列是正常的，用「首页导出表必备列」去卡它，等于把正常的投递判成坏文件。
    """
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "住院登记.csv").write_text(
        "住院号,入院时间,出院时间\n住院号示例-001,2026-03-02 09:20,2026-03-11 11:05\n",
        encoding="utf-8",
    )

    package = load_case_pack(pack)
    table = package.table_by_name("住院登记.csv")
    assert table is not None
    assert table.status == "filled"
    assert table.rows[0]["住院号"] == "住院号示例-001"
    assert package.failed_sources() == []


# —— 形态⑤：超长字段 ——


def test_long_field_is_truncated_with_trace(tmp_path: Path) -> None:
    """超长字段截断到 2000 字符，原文长度与截断后长度都要留痕。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    long_note = "阑尾周围脓肿并局限性腹膜炎，" * 200  # 2800 字符，超过 2000 的上限
    (pack / "住院登记.csv").write_text(
        "住院号,入院时间,出院时间,备注\n"
        f"住院号示例-001,2026-03-02 09:20,2026-03-11 11:05,{long_note}\n",
        encoding="utf-8",
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    row = table.rows[0]
    assert len(row["备注"]) == MAX_FIELD_LEN
    truncated = row["__meta__"]["truncated"]["备注"]
    assert truncated["original_len"] == len(long_note)
    assert truncated["kept_len"] == MAX_FIELD_LEN
    assert any("超长" in note for note in table.notes)


# —— 形态⑥：空值 ——


def test_empty_cell_reads_as_empty_string(tmp_path: Path) -> None:
    """空单元格读成空串，不是字符串 "None"。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "住院登记.csv").write_text(
        "住院号,入院时间,出院时间,病案号\n住院号示例-001,2026-03-02 09:20,2026-03-11 11:05,\n",
        encoding="utf-8",
    )

    package = load_case_pack(pack)
    row = package.tables[0].rows[0]
    assert row["病案号"] == ""
    assert "None" not in row.values()


def test_empty_column_is_absent_not_failed(tmp_path: Path) -> None:
    """整列为空 → 来源中确无（absent），不是取材失败（failed）。

    列存在但一个值都没有 = 查过了、确无；列都没取到 = 失败。
    两者混用会把一次可见的故障写成「本来就没有」。
    """
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "出院诊断.csv").write_text(
        "诊断类型,诊断名称\n主要诊断,\n其他诊断,\n", encoding="utf-8"
    )

    package = load_case_pack(pack)
    table = package.table_by_name("出院诊断.csv")
    assert table is not None
    assert table.status == "filled", "空列不是失败，来源本身是读到了的"
    assert "诊断名称" in table.empty_columns
    assert package.failed_sources() == []

    result = StructuredSourceTool().invoke({"kind": "diagnosis", "role": "primary"}, package)
    assert result.analysis_status is FieldStatus.ABSENT
    assert "整列为空" in result.metadata["reason"]
    assert result.payload == []


# —— 形态⑦：脏行 ——


def test_dirty_rows_are_skipped_and_counted(tmp_path: Path) -> None:
    """占位垃圾行与全空行都要跳过并计数，剩下的行照常入库。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    lines = [
        ",".join(HEADERS),
        ",".join(str(value) for value in diagnosis_row()),
        "住院号示例-001,病案号示例-001,其他诊断,NULL,NULL,",
        ",".join([""] * len(HEADERS)),
    ]
    (pack / "住院病案首页（结构化导出）.csv").write_text(
        "\n".join(lines), encoding="utf-8"
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.skipped_rows == 2, "两行脏行都要计数"
    assert len(table.rows) == 1
    assert table.rows[0]["诊断名称"] == "急性化脓性阑尾炎（穿孔性）"


# —— 其余形态 ——


def test_docx_document_is_read(tmp_path: Path) -> None:
    """docx 文书要读得出正文（zip + OOXML，不引第三方依赖）。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    write_docx(
        pack / "出院记录.docx",
        ["住院病案·出院记录", "主要诊断：急性化脓性阑尾炎（穿孔性）"],
    )

    package = load_case_pack(pack)
    assert len(package.documents) == 1
    document = package.documents[0]
    assert document.doc_type == "出院记录"
    assert "急性化脓性阑尾炎（穿孔性）" in document.text


def test_broken_docx_fails_only_that_source(tmp_path: Path) -> None:
    """docx 损坏 → 该来源 failed，不产半截正文；同包里的表照常读。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "出院记录.docx").write_bytes(b"not a zip file at all")
    write_xlsx(pack / "住院病案首页_结构化导出.xlsx", [list(HEADERS), diagnosis_row()])

    package = load_case_pack(pack)
    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].source_name == "出院记录.docx"
    assert failed[0].error_code == ErrorCode.ENCODING_UNSUPPORTED.value
    assert package.documents == []
    assert package.tables[0].status == "filled"


def test_tsv_delimiter_is_sniffed(tmp_path: Path) -> None:
    """制表符分隔的导出表也要读得出来（按逗号切会整行读成一列）。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "结构化导出.tsv").write_text(
        "\t".join(HEADERS) + "\n" + "\t".join(str(value) for value in diagnosis_row()) + "\n",
        encoding="utf-8",
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert table.columns == HEADERS
    assert table.rows[0]["诊断名称"] == "急性化脓性阑尾炎（穿孔性）"


def test_multi_sheet_xlsx_yields_one_table_per_sheet(tmp_path: Path) -> None:
    """一份 xlsx 多个 sheet → 每个 sheet 一张表（院内导出常把首页与手术分表）。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    workbook = Workbook()
    first = workbook.active
    first.title = "住院病案首页（结构化导出）"
    for col_idx, name in enumerate(HEADERS, start=1):
        first.cell(row=1, column=col_idx, value=name)
    for col_idx, value in enumerate(diagnosis_row(), start=1):
        first.cell(row=2, column=col_idx, value=value)
    second = workbook.create_sheet("手术操作")
    for col_idx, name in enumerate(["手术名称", "手术代码", "手术日期"], start=1):
        second.cell(row=1, column=col_idx, value=name)
    for col_idx, value in enumerate(["腹腔镜下阑尾切除术", "47.07", "2026-03-03"], start=1):
        second.cell(row=2, column=col_idx, value=value)
    workbook.save(pack / "病历包导出.xlsx")

    package = load_case_pack(pack)
    names = [table.name for table in package.tables]
    assert names == ["住院病案首页（结构化导出）", "手术操作"]
    assert package.table_by_name("手术操作").rows[0]["手术名称"] == "腹腔镜下阑尾切除术"


def test_header_column_with_group_prefix_is_normalised(tmp_path: Path) -> None:
    """表头写成「出院诊断·诊断名称」要归一到规范列名。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    headers = ["住院号", "出院诊断·诊断类型", "出院诊断·诊断名称"]
    (pack / "结构化导出.csv").write_text(
        ",".join(headers) + "\n" + ",".join(str(v) for v in ["住院号示例-001", "主要诊断", "急性化脓性阑尾炎（穿孔性）"]) + "\n",
        encoding="utf-8",
    )

    package = load_case_pack(pack)
    table = package.tables[0]
    assert "诊断名称" in table.columns
    assert "出院诊断·诊断名称" not in table.columns
    assert any("列名归一" in note for note in table.notes)


# —— 契约对齐 ——


def test_source_kind_specs_align_with_structured_source_tool() -> None:
    """适配层的必备列口径要与取材工具认的必备列一致 —— 否则两路取数结果对不上。"""
    mapping = {
        "registration": "registration",
        "diagnosis": "diagnosis",
        "operation": "operation",
        "order_execution": "order_execution",
    }
    for kind in SOURCE_KINDS:
        tool_spec = SOURCE_SPECS[mapping[kind.kind]]
        assert set(kind.required_columns) == set(tool_spec.required_columns), kind.kind
        assert set(kind.optional_columns) == set(tool_spec.optional_columns), kind.kind


def test_source_kind_recognition_and_required_columns() -> None:
    """表名 → 来源认定的口径。"""
    assert source_kind_of("出院诊断.csv").kind == "diagnosis"
    assert source_kind_of("住院登记信息（导出）.csv").kind == "registration"
    assert source_kind_of("住院病案首页（结构化导出）") is None
    assert required_columns_for("出院诊断.csv") == ("诊断类型", "诊断名称")
    assert required_columns_for("住院病案首页（结构化导出）") == SHARED_REQUIRED_COLUMNS


def test_canonical_column_normalisation() -> None:
    """列名归一：认得的归一，认不动的原样保留。"""
    assert canonical_column("诊断名称") == "诊断名称"
    assert canonical_column(" 出院诊断·诊断名称 ") == "诊断名称"
    assert canonical_column("手术名称（必填）") == "手术名称"
    assert canonical_column("住院登记") == "住院登记"  # 分组词不是列名，原样留着
    assert canonical_column("") == ""


def test_empty_pack_reports_empty_source(tmp_path: Path) -> None:
    """包里一个可识别来源都没有 → 整单级 E1004。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    with pytest.raises(ExtractionError) as excinfo:
        load_case_pack(pack)
    assert excinfo.value.code is ErrorCode.EMPTY_SOURCE


def test_all_sources_unreadable_reports_the_real_failure(tmp_path: Path) -> None:
    """全部来源都读不动 → 抛真实的失败原因，不是笼统的「包里没有来源」。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "出院记录.txt").write_bytes(b"\xff\xfe\xfd\xfc")
    with pytest.raises(ExtractionError) as excinfo:
        load_case_pack(pack)
    assert excinfo.value.code is ErrorCode.ENCODING_UNSUPPORTED


def test_missing_pack_path_is_rejected(tmp_path: Path) -> None:
    """路径不存在 → E1001，不猜。"""
    with pytest.raises(ExtractionError) as excinfo:
        load_case_pack(tmp_path / "不存在的病历包")
    assert excinfo.value.code is ErrorCode.FILE_NOT_FOUND


def test_adapter_requires_case_path() -> None:
    """适配器接口：不给路径就拒，不静默取当前目录。"""
    with pytest.raises(ExtractionError) as excinfo:
        FileDropAdapter().fetch()
    assert excinfo.value.code is ErrorCode.FILE_NOT_FOUND


def test_unknown_file_type_is_skipped_with_a_note(tmp_path: Path) -> None:
    """不认识的附件类型跳过并留痕，不算失败。"""
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    (pack / "封面说明.pdf").write_bytes(b"%PDF-1.4")
    write_xlsx(pack / "住院病案首页_结构化导出.xlsx", [list(HEADERS), diagnosis_row()])

    package = load_case_pack(pack)
    assert package.failed_sources() == []
    assert any("封面说明.pdf" in warning for warning in package.warnings)


# —— 与样例病历包的一致性（回归护栏）——


def test_demo_fixture_still_parses_to_the_same_fields() -> None:
    """真实样例包（多表头 + 合并单元格 + 生僻字 + 脏行 + 超长字段）解析结果不变。"""
    package = load_case_pack(FIXTURE_DIR)

    assert package.inpatient_no == "住院号示例-001"
    assert package.case_no == "病案号示例-001"
    assert len(package.documents) == 1
    assert package.documents[0].encoding == "gb18030"

    table = package.tables[0]
    assert table.status == "filled"
    assert table.rows, "样例包的数据行没读出来"
    names = [row["诊断名称"] for row in table.rows if row.get("诊断名称")]
    assert "急性化脓性阑尾炎（穿孔性）" in names
    assert table.skipped_rows >= 1, "脏行没有跳过计数"
    assert any("超长" in note for note in table.notes)
    assert package.failed_sources() == []
