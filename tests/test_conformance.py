"""三适配器一致性 conformance：同一份样例走三条取数路，产出同一结构、同一内容。

**比的是什么**：同一个病例分别经**文件投递 / HIS 只读视图 / 报告接口**三条路取回来，
落到同一个内部结构 ``CasePackage``。比的是：

1. **同一结构** —— 三路产出的顶层字段名完全一致；同一类元素（文书 / 结构化来源 /
   来源结果）的字段名在三路之间完全一致（结构不因取数形态而变）。
2. **同一内容** —— 三路各自承载的那部分业务内容逐字段相等：
   结构化来源（住院登记 / 出院诊断 / 手术操作 / 医嘱执行）由文件投递与 HIS 只读视图
   两路提供，逐字段相等；报告正文由文件投递与报告接口两路提供，逐字段相等。
3. **与基准相等** —— 每路取到的内容与手写基准（``conformance_support.expected_view``）
   逐字段相等。基准是手写的常量，不是拿实现自己算出来的 —— 拿实现当自己的判卷
   标准，等于没比。

**没比的是什么**（说清楚比免误读）：HIS 只读视图这一路不承载自由文书（报告正文
在它那儿是结构化字段），报告接口这一路不承载结构化来源。因此「三路内容完全相等」
不是本测试的主张；主张的是**同一结构 + 同一病例的同一份业务内容**。

最后一条用例是**映射表驱动**的：换一家院区（视图名、导出表头列名、报告接口字段名
全换一套），只改映射表、不改一行业务代码，三路取到的内容必须与默认院区逐字段相等。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from frontpage_fill.adapters.field_map import (  # noqa: E402
    ENV_FIELD_MAP,
    FieldMap,
    default_field_map,
    field_map_from_env,
    load_field_map,
    parse_field_map,
)
from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.adapters.his_view import (  # noqa: E402
    ENV_DSN,
    ENV_PASSWORD,
    ENV_USER,
    HisViewConfig,
    load_his_case_pack,
)
from frontpage_fill.adapters.report_api import load_report_case_pack  # noqa: E402
from frontpage_fill.errors import ErrorCode, ExtractionError  # noqa: E402
from frontpage_fill.models import CasePackage  # noqa: E402
from conformance_support import (  # noqa: E402
    CAMPUS_B_FIELD_MAP,
    collect_three_routes,
    CAMPUS_B_REPORT_FIELDS,
    INPATIENT_NO,
    STRUCTURED_KEYS,
    build_file_pack,
    build_file_pack_campus_b,
    build_his_db,
    build_his_db_campus_b,
    default_responder,
    dsn_for,
    expected_view,
    project,
    report_env,
    start_report_server,
    stop_report_server,
    structure_signature,
    write_field_map,
)

SQLITE_USER = "只读账号"
SQLITE_PASSWORD = "只读口令"


# —— 夹具 ——


@pytest.fixture()
def his_db(tmp_path: Path) -> Path:
    return build_his_db(tmp_path / "his_view.db")


@pytest.fixture()
def his_config(his_db: Path) -> HisViewConfig:
    return HisViewConfig(
        dsn=dsn_for(his_db),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
        field_map=default_field_map(),
    )


@pytest.fixture()
def file_pack(tmp_path: Path) -> Path:
    return build_file_pack(tmp_path / "pack")


@pytest.fixture()
def report_server():
    server, captured = start_report_server(default_responder())
    yield server, captured
    stop_report_server(server)


@pytest.fixture()
def three_routes(tmp_path: Path):
    """三路各取一遍同一个病例。"""
    packages = collect_three_routes(tmp_path / "routes")
    return packages["file_drop"], packages["his_view"], packages["report_api"]


# —— 1. 同一结构 ——


def test_all_routes_produce_the_same_internal_structure(three_routes) -> None:
    """三路产出同一个 CasePackage 类型，顶层字段名完全一致。"""
    file_package, his_package, report_package = three_routes

    for package in (file_package, his_package, report_package):
        assert isinstance(package, CasePackage)

    signatures = [structure_signature(pkg) for pkg in three_routes]
    assert signatures[0]["package_fields"] == signatures[1]["package_fields"]
    assert signatures[1]["package_fields"] == signatures[2]["package_fields"]
    assert "source_results" in signatures[0]["package_fields"]
    assert "tables" in signatures[0]["package_fields"]


def test_same_element_kind_has_same_fields_across_routes(three_routes) -> None:
    """同一类元素在三路之间的字段名一致：结构不因取数形态而变。"""
    file_package, his_package, report_package = three_routes

    file_sig = structure_signature(file_package)
    his_sig = structure_signature(his_package)
    report_sig = structure_signature(report_package)

    # 结构化来源：文件投递与 HIS 只读视图两路都带，字段名必须一致
    assert file_sig["table_fields"] == his_sig["table_fields"]
    assert file_sig["table_fields"], "两路都带了结构化来源，字段名不该为空"

    # 自由文书：文件投递与报告接口两路都带，字段名必须一致
    assert file_sig["document_fields"] == report_sig["document_fields"]
    assert file_sig["document_fields"], "两路都带了文书，字段名不该为空"

    # 来源结果：三路都带，字段名必须一致
    assert file_sig["source_result_fields"] == his_sig["source_result_fields"]
    assert his_sig["source_result_fields"] == report_sig["source_result_fields"]


def test_packages_round_trip_without_loss(three_routes) -> None:
    """三路产出都能原样往返（结构稳定，序列化不丢字段）。"""
    for package in three_routes:
        restored = CasePackage.from_dict(package.to_dict())
        assert restored.to_dict() == package.to_dict()


# —— 2. 同一内容 · 结构化来源 ——


def test_structured_sources_are_field_by_field_equal(three_routes) -> None:
    """结构化来源：文件投递与 HIS 只读视图两路逐字段相等。"""
    file_package, his_package, _ = three_routes

    file_view = project(file_package)
    his_view = project(his_package)

    for key in STRUCTURED_KEYS:
        assert file_view[key] == his_view[key], f"{key} 两路不一致"


def test_each_route_matches_the_handwritten_baseline(three_routes) -> None:
    """每路取到的内容与手写基准逐字段相等（基准不是实现算出来的）。"""
    file_package, his_package, report_package = three_routes

    assert project(file_package) == expected_view("file_drop")
    assert project(his_package) == expected_view("his_view")
    assert project(report_package) == expected_view("report_api")


def test_structured_candidates_are_identical_across_routes(three_routes) -> None:
    """下游真正消费的东西也一致：取材工具给出的字段候选逐条相等。

    比内容还不够 —— 守门与提交体裁剪吃的是**候选值**，所以候选值必须一致。
    """
    from frontpage_fill.tools.structured_source import StructuredSourceTool

    file_package, his_package, _ = three_routes
    tool = StructuredSourceTool()

    for kind, role in (
        ("registration", "any"),
        ("diagnosis", "primary"),
        ("diagnosis", "other"),
        ("operation", "primary"),
        ("order_execution", "operation"),
    ):
        file_result = tool.invoke({"kind": kind, "role": role}, file_package)
        his_result = tool.invoke({"kind": kind, "role": role}, his_package)
        file_values = sorted(c.value or "" for c in file_result.payload)
        his_values = sorted(c.value or "" for c in his_result.payload)
        assert file_values == his_values, f"{kind}/{role} 两路候选值不一致"
        assert file_values, f"{kind}/{role} 两路都没取到值"


# —— 3. 同一内容 · 报告正文 ——


def test_report_texts_are_field_by_field_equal(three_routes) -> None:
    """报告正文：文件投递的文书与报告接口的回包正文逐字相等。"""
    file_package, _, report_package = three_routes

    file_docs = {doc.doc_type: doc.text for doc in file_package.documents}
    report_docs = {doc.doc_type: doc.text for doc in report_package.documents}

    assert file_docs == report_docs
    assert file_docs, "两路都该带报告正文"


def test_report_route_keeps_exam_no_and_text(three_routes) -> None:
    """报告接口这一路：检查号与正文都在，且与基准一致。"""
    _, _, report_package = three_routes

    reports = {r["exam_no"]: r["report_text"] for r in report_package.reports}
    assert reports == expected_view("report_api")["reports"]


# —— 4. 映射表驱动：换院区只改表，不改代码 ——


def test_campus_b_reads_the_same_case_through_the_mapping_table(
    tmp_path: Path, monkeypatch
) -> None:
    """示范院区 B：视图名 / 导出表头列名 / 报告接口字段名全换，三路结果仍逐字段相等。

    这是「字段名映射表外置可更新」的落点：换院区改的是**表**，不是代码。
    """
    map_path = write_field_map(tmp_path / "campus_b.json", CAMPUS_B_FIELD_MAP)
    campus_b = load_field_map(map_path)
    monkeypatch.setenv(ENV_FIELD_MAP, str(map_path))

    # 三路都通过环境变量取映射表（不传 field_map 参数，走真实配置面）
    file_package = load_case_pack(build_file_pack_campus_b(tmp_path / "pack_b"))
    his_package = load_his_case_pack(
        INPATIENT_NO,
        config=HisViewConfig(
            dsn=dsn_for(build_his_db_campus_b(tmp_path / "campus_b.db")),
            user=SQLITE_USER,
            password=SQLITE_PASSWORD,
        ),
        env={ENV_FIELD_MAP: str(map_path)},
    )
    server, _ = start_report_server(default_responder(CAMPUS_B_REPORT_FIELDS))
    try:
        report_package = load_report_case_pack(
            INPATIENT_NO,
            env={**report_env(f"http://127.0.0.1:{server.server_address[1]}"), ENV_FIELD_MAP: str(map_path)},
        )
    finally:
        stop_report_server(server)

    # 与默认院区的基准逐字段相等：换院区换的是名字，不是内容
    assert project(file_package) == expected_view("file_drop")
    assert project(his_package) == expected_view("his_view")
    assert project(report_package) == expected_view("report_api")


def test_two_mapping_tables_drive_two_different_column_mappings(tmp_path: Path) -> None:
    """两份映射表驱动出两套不同的列映射 —— 映射表确实在驱动行为，不是摆设。"""
    default_map = default_field_map()
    campus_b = parse_field_map(CAMPUS_B_FIELD_MAP, source="内联")

    default_view = default_map.view_by_name("住院登记")
    campus_b_view = campus_b.view_by_name("住院登记")
    assert default_view is not None and campus_b_view is not None

    assert default_view.db_column("住院号") == "住院号"
    assert campus_b_view.db_column("住院号") == "IP_NO"
    assert default_view.view == "V_HIS_ADMISSION"
    assert campus_b_view.view == "V_B_ADMISSION"

    # 别名表也随表变：默认院区不认英文列名，示范院区 B 认
    assert "IP_NO" not in default_map.alias_map().get("住院号", ())
    assert "IP_NO" in campus_b.alias_map().get("住院号", ())


def test_undeclared_column_rename_still_reports_column_missing(tmp_path: Path) -> None:
    """没在映射表里登记的改名，照样报缺列 —— 映射表不是「什么都认」的通行证。"""
    from frontpage_fill.adapters.file_drop import canonical_column

    default_map = default_field_map()
    aliases = default_map.alias_map()
    # 默认院区没有声明英文别名
    assert canonical_column("DIAG_NAME", aliases) == "DIAG_NAME"

    campus_b = parse_field_map(CAMPUS_B_FIELD_MAP, source="内联")
    assert canonical_column("DIAG_NAME", campus_b.alias_map()) == "诊断名称"


def test_field_map_from_env_falls_back_to_default(tmp_path: Path) -> None:
    """没设环境变量 → 用随包默认表；设了但表坏了 → 显式报错，不静默退回默认表。"""
    assert field_map_from_env({}).describe() == default_field_map().describe()

    broken = tmp_path / "broken.json"
    broken.write_text("{ 这不是合法 JSON", encoding="utf-8")
    with pytest.raises(ExtractionError) as excinfo:
        field_map_from_env({ENV_FIELD_MAP: str(broken)})
    assert excinfo.value.code is ErrorCode.FIELD_MAP_INVALID


def test_invalid_field_map_is_rejected_explicitly() -> None:
    """映射表结构不对 → 显式报错并点名，不静默套默认值。"""
    with pytest.raises(ExtractionError) as excinfo:
        parse_field_map({"views": []}, source="内联")
    assert excinfo.value.code is ErrorCode.FIELD_MAP_INVALID

    with pytest.raises(ExtractionError) as excinfo:
        parse_field_map(
            {
                "views": [
                    {
                        "name": "住院登记",
                        "view": "V_X",
                        "key_column": "病案号",
                        "required": ["住院号"],
                        "optional": [],
                        "columns": {"住院号": "IP_NO"},
                    }
                ]
            },
            source="内联",
        )
    # key_column 声明的列不在 columns 里 → 显式报错
    assert excinfo.value.code is ErrorCode.FIELD_MAP_INVALID

    with pytest.raises(ExtractionError) as excinfo:
        parse_field_map(
            {
                "views": [
                    {
                        "name": "住院登记",
                        "view": "V_X",
                        "key_column": "住院号",
                        "required": ["入院时间"],
                        "optional": [],
                        "columns": {"住院号": "IP_NO"},
                    }
                ]
            },
            source="内联",
        )
    # 声明了 columns 里没有的必备列 → 显式报错
    assert excinfo.value.code is ErrorCode.FIELD_MAP_INVALID


def test_field_map_dataclass_is_immutable_snapshot() -> None:
    """映射表是不可变快照：取出来之后改了它，取数行为不会跟着变。"""
    mapping = default_field_map()
    assert isinstance(mapping, FieldMap)
    with pytest.raises(Exception):
        mapping.campus = "别的院区"  # type: ignore[misc]
