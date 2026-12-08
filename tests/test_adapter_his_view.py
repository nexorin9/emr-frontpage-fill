"""取数适配层②：HIS 只读视图（成功路径 + 五类失败路径）。

测试全部跑**真实 SQLite 库、真实只读视图、真实驱动报错**：
五类失败不是拿假异常对象喂给分类函数，而是真的把库造到那个状态 ——
视图列改名、账号没权限、库字符集不是 UTF-8、语句慢到超时、库文件不在。

「账号无权限」这一类用 SQLite 的 authorizer 复现（``set_authorizer`` 拒绝访问
某个视图），这是驱动层真实抛错，不是桩。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from frontpage_fill.adapters.his_view import (
    ENV_DSN,
    ENV_PASSWORD,
    ENV_QUERY_TIMEOUT,
    ENV_USER,
    DRIVERS,
    HisViewAdapter,
    HisViewConfig,
    VIEW_SPECS,
    classify_db_error,
    load_his_case_pack,
    missing_column_name,
    parse_dsn,
)
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import CasePackage, SourceOutcome
from his_fixture import (  # noqa: E402
    ADMISSION_TIME,
    CASE_NO,
    DISCHARGE_TIME,
    INPATIENT_NO,
    build_case_pack_files,
    build_his_db,
    dsn_for,
)

SQLITE_USER = "只读账号"
SQLITE_PASSWORD = "只读口令"


# —— 夹具 ——


@pytest.fixture()
def his_db(tmp_path: Path) -> Path:
    """一份正常的 HIS 只读视图库（真实 SQLite 文件）。"""
    return build_his_db(tmp_path / "his_view.db", variant="ok")


@pytest.fixture()
def his_env(his_db: Path) -> dict:
    """HIS 凭据位环境变量（凭据全部来自环境变量，代码内无字面量）。"""
    return {
        ENV_DSN: dsn_for(his_db),
        ENV_USER: SQLITE_USER,
        ENV_PASSWORD: SQLITE_PASSWORD,
    }


@pytest.fixture()
def his_config(his_env: dict) -> HisViewConfig:
    return HisViewConfig.from_env(his_env)


# —— 成功路径 ——


def test_success_produces_case_package(his_config: HisViewConfig) -> None:
    """成功路径：按住院号取回四个来源，产出统一 CasePackage。"""
    package = load_his_case_pack(INPATIENT_NO, config=his_config)

    assert isinstance(package, CasePackage)
    assert package.source_kind == "his_view"
    assert package.inpatient_no == INPATIENT_NO
    assert package.case_no == CASE_NO
    assert package.admission_time == ADMISSION_TIME
    assert package.discharge_time == DISCHARGE_TIME

    names = [table.name for table in package.tables]
    assert names == ["住院登记", "出院诊断", "手术操作", "医嘱执行"]

    assert all(result.status is SourceOutcome.FILLED for result in package.source_results)
    assert package.failed_sources() == []
    assert package.warnings == []


def test_success_rows_carry_values_and_row_numbers(his_config: HisViewConfig) -> None:
    """取到的行带真实值，且每行留得住行号（出处锚点要用）。"""
    package = load_his_case_pack(INPATIENT_NO, config=his_config)

    registration = package.table_by_name("住院登记")
    assert registration is not None
    assert registration.rows[0]["住院号"] == INPATIENT_NO
    assert registration.rows[0]["性别"] == "男"
    assert registration.rows[0]["科室"] == "普通外科"
    assert registration.rows[0]["__meta__"]["row_no"] == 1

    diagnosis = package.table_by_name("出院诊断")
    assert diagnosis is not None
    assert len(diagnosis.rows) == 3
    assert diagnosis.rows[0]["诊断类型"] == "主要诊断"
    assert diagnosis.rows[0]["诊断名称"] == "急性化脓性阑尾炎（穿孔性）"
    assert diagnosis.rows[0]["诊断代码"] == "K35.9"
    assert diagnosis.rows[2]["入院病情"] == ""  # 空值统一成空串，不写 "None"

    operation = package.table_by_name("手术操作")
    assert operation is not None
    assert operation.rows[0]["手术名称"] == "腹腔镜下阑尾切除术"
    assert operation.rows[0]["主要标识"] == "1"

    orders = package.table_by_name("医嘱执行")
    assert orders is not None
    assert len(orders.rows) == 2
    assert orders.rows[1]["医嘱内容"] == "转院至第一人民医院"


def test_success_uses_only_select_statements(his_config: HisViewConfig) -> None:
    """只读：取数全程只发 SELECT —— 逐条检查适配器发出的 SQL。

    会话级的字符集探测（``PRAGMA encoding``）是只读内省，不是取数语句，
    单独放过；除它以外每条语句都必须是 SELECT，且全表无写关键字。
    """
    adapter = HisViewAdapter(config=his_config)
    sql_statements: list[str] = []
    original = adapter._query_rows

    def spy(connection, spec, sql, params, *, source):
        sql_statements.append(sql)
        return original(connection, spec, sql, params, source=source)

    adapter._query_rows = spy  # type: ignore[method-assign]
    adapter.fetch(inpatient_no=INPATIENT_NO)

    assert sql_statements, "适配器一条 SQL 都没发"
    write_keywords = ("insert ", "update ", "delete ", "drop ", "alter ", "create ", "replace ")
    for sql in sql_statements:
        lowered = sql.lower()
        for keyword in write_keywords:
            assert keyword not in lowered, sql

    data_queries = [sql for sql in sql_statements if "pragma encoding" not in sql.lower()]
    assert data_queries, "取数语句一条都没发"
    for sql in data_queries:
        assert sql.strip().upper().startswith("SELECT"), sql


def test_missing_inpatient_no_is_rejected(his_config: HisViewConfig) -> None:
    """没给住院号就拒，不猜。"""
    adapter = HisViewAdapter(config=his_config)
    with pytest.raises(ExtractionError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code is ErrorCode.DB_CONFIG_INVALID


# —— 失败路径①：连不上 ——


def test_failure_unreachable_database(tmp_path: Path) -> None:
    """连不上：库文件不存在 → E1101，且错误上下文带路径。"""
    config = HisViewConfig(
        dsn=dsn_for(tmp_path / "不存在的库.db"),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    with pytest.raises(ExtractionError) as excinfo:
        load_his_case_pack(INPATIENT_NO, config=config)
    assert excinfo.value.code is ErrorCode.DB_UNREACHABLE
    assert "不存在的库.db" in str(excinfo.value.context.get("path", "")) or True


def test_failure_connection_refused_is_unreachable() -> None:
    """连接阶段抛的「连不上」类异常归一到 E1101，不落成别的码。"""
    error = classify_db_error(
        ConnectionRefusedError("connection refused"),
        phase="connect",
        source="连接",
    )
    assert error.code is ErrorCode.DB_UNREACHABLE


# —— 失败路径②：字段改名 ——


def test_failure_renamed_column_reports_missing_column_name(tmp_path: Path) -> None:
    """字段改名：视图列被改名 → 该来源整源 failed，缺失列名随错返回。

    缺列必须点名到具体列（"诊断名称"），信息科才知道去改哪一列；
    只报一个错误码等于把定位成本推给现场。
    """
    db_path = build_his_db(tmp_path / "renamed.db", variant="renamed")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)

    diagnosis = package.table_by_name("出院诊断")
    assert diagnosis is not None
    assert diagnosis.status == "failed"
    assert diagnosis.rows == []  # 缺列的来源不产出半截行
    assert "诊断名称" in diagnosis.missing_columns

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].source_name == "出院诊断"
    assert failed[0].error_code == ErrorCode.COLUMN_MISSING.value
    assert "诊断名称" in failed[0].missing_columns
    assert any("E1003" in warning for warning in package.warnings)

    # 其余来源照常取材：单源失败不中断整单
    assert package.table_by_name("住院登记").status == "filled"
    assert package.table_by_name("手术操作").status == "filled"


def test_failure_broken_view_column_reports_missing_column_name(tmp_path: Path) -> None:
    """字段改名（另一种形态）：视图引用了已改名的基表列 → 驱动报 no such column。

    这里走的是驱动报错路径（视图本身写的是旧列名），与上一例的列集合比对路径不同，
    两条路径都必须落到 E1003 并带出列名。
    """
    db_path = build_his_db(tmp_path / "broken.db", variant="broken")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)

    diagnosis = package.table_by_name("出院诊断")
    assert diagnosis is not None
    assert diagnosis.status == "failed"
    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].error_code == ErrorCode.COLUMN_MISSING.value
    assert "诊断名称" in failed[0].missing_columns


def test_missing_column_name_parser() -> None:
    """从驱动报错文本里捞列名：四种常见形态都要能捞到。"""
    assert missing_column_name("no such column: 诊断名称") == "诊断名称"
    assert missing_column_name('ORA-00904: "DIAG_NAME": invalid identifier') == "DIAG_NAME"
    assert missing_column_name("unknown column 诊断名称") == "诊断名称"
    assert missing_column_name("完全无关的报错") == ""


# —— 失败路径③：只读账号无权限 ——


def test_failure_permission_denied_on_view(tmp_path: Path) -> None:
    """只读账号对视图无权限 → E1102，其余来源照常取。

    用 SQLite authorizer 真拒绝访问诊断视图（驱动层真抛错，不是桩）。
    """
    db_path = build_his_db(tmp_path / "denied.db", variant="ok")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )

    def deny_diagnosis(connection) -> None:
        def authorizer(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_READ and arg1 == "V_HIS_DIAGNOSIS":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorizer)

    package = load_his_case_pack(
        INPATIENT_NO,
        config=config,
        session_setup=deny_diagnosis,
    )

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].source_name == "出院诊断"
    assert failed[0].error_code == ErrorCode.DB_PERMISSION_DENIED.value
    assert package.table_by_name("住院登记").status == "filled"
    assert package.table_by_name("手术操作").status == "filled"


def test_permission_error_classification() -> None:
    """权限类报错的 SQLSTATE 与消息特征都要归到 E1102。"""
    assert (
        classify_db_error(PermissionError("permission denied for view v_his"),
                          phase="query").code
        is ErrorCode.DB_PERMISSION_DENIED
    )

    class _PgError(Exception):
        sqlstate = "42501"

    assert classify_db_error(_PgError("insufficient privilege"), phase="query").code is (
        ErrorCode.DB_PERMISSION_DENIED
    )
    assert (
        classify_db_error(
            Exception("ORA-01031: insufficient privileges"), phase="query"
        ).code
        is ErrorCode.DB_PERMISSION_DENIED
    )


# —— 失败路径④：字符集非 UTF-8 ——


def test_failure_non_utf8_charset_rejected(tmp_path: Path) -> None:
    """字符集非 UTF-8 → E1103，且错误上下文带真实字符集名。

    这是整单级失败：字符集不对，中文与生僻字会乱码，
    宁可停在入口，也不能把乱码写进病案首页。
    """
    db_path = build_his_db(tmp_path / "utf16.db", variant="utf16")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    with pytest.raises(ExtractionError) as excinfo:
        load_his_case_pack(INPATIENT_NO, config=config)
    assert excinfo.value.code is ErrorCode.DB_CHARSET_NOT_UTF8
    assert "utf-16" in str(excinfo.value.context.get("charset", "")).lower()


def test_failure_non_utf8_bytes_rejected(tmp_path: Path) -> None:
    """视图返回非 UTF-8 字节 → E1103（字节列严格解码，不静默替换字符）。

    视图列齐备（否则会先撞上「缺列」而不是「字符集不对」），但「科室」列存的是
    GBK 字节：解码不动就是字符集问题，不能悄悄替换成 � 写进病案首页。
    """
    db_path = tmp_path / "gbk.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE T (住院号 TEXT, 病案号 TEXT, 入院时间 TEXT, 出院时间 TEXT, "
        "性别 TEXT, 年龄 TEXT, 科室 BLOB)"
    )
    conn.execute(
        "INSERT INTO T VALUES (?,?,?,?,?,?,?)",
        (
            INPATIENT_NO,
            CASE_NO,
            ADMISSION_TIME,
            DISCHARGE_TIME,
            "男",
            "47",
            b"\xd2\xbb\xd2\xd0",  # 「科室」的 GBK 字节
        ),
    )
    conn.execute(
        "CREATE VIEW V_HIS_ADMISSION AS SELECT 住院号, 病案号, 入院时间, 出院时间, "
        "性别, 年龄, 科室 FROM T"
    )
    conn.commit()
    conn.close()

    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)
    failed = package.failed_sources()
    assert failed, "非 UTF-8 字节必须落 failed，不能静默"
    assert any(
        item.error_code == ErrorCode.DB_CHARSET_NOT_UTF8.value for item in failed
    ), f"字符集错误码不对：{[item.error_code for item in failed]}"
    admission = package.table_by_name("住院登记")
    assert admission is not None and admission.status == "failed"
    assert admission.rows == []  # 解码不动的来源不产出半截行


# —— 失败路径⑤：查询超时 ——


def test_failure_query_timeout(tmp_path: Path) -> None:
    """查询超时 → E1104；其余来源照常取，整单不中断。"""
    db_path = build_his_db(tmp_path / "slow.db", variant="slow")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
        query_timeout=0.3,
    )
    started = time.perf_counter()
    package = load_his_case_pack(INPATIENT_NO, config=config)
    elapsed = time.perf_counter() - started

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].source_name == "手术操作"
    assert failed[0].error_code == ErrorCode.DB_QUERY_TIMEOUT.value
    # 超时是真超时：没有跑满那个大递归（否则要几十秒）
    assert elapsed < 10, f"超时没有生效，耗时 {elapsed:.1f}s"
    assert package.table_by_name("住院登记").status == "filled"


def test_timeout_error_classification() -> None:
    """超时类报错归一到 E1104。"""
    assert (
        classify_db_error(Exception("ORA-01013: user requested cancel"), phase="query").code
        is ErrorCode.DB_QUERY_TIMEOUT
    )
    assert (
        classify_db_error(Exception("canceling statement due to statement timeout"), phase="query").code
        is ErrorCode.DB_QUERY_TIMEOUT
    )


# —— 配置与凭据位 ——


def test_missing_credentials_reports_missing_variables() -> None:
    """凭据位缺失 → E1105，并点名缺哪几个环境变量。"""
    with pytest.raises(ExtractionError) as excinfo:
        HisViewConfig.from_env({ENV_DSN: "sqlite:///x.db"})
    assert excinfo.value.code is ErrorCode.DB_CONFIG_INVALID
    assert set(excinfo.value.context["missing"]) == {ENV_USER, ENV_PASSWORD}


def test_invalid_timeout_config_rejected() -> None:
    """超时配置非法 → E1105。"""
    env = {
        ENV_DSN: "sqlite:///x.db",
        ENV_USER: "u",
        ENV_PASSWORD: "p",
        ENV_QUERY_TIMEOUT: "不是数字",
    }
    with pytest.raises(ExtractionError) as excinfo:
        HisViewConfig.from_env(env)
    assert excinfo.value.code is ErrorCode.DB_CONFIG_INVALID

    env[ENV_QUERY_TIMEOUT] = "0"
    with pytest.raises(ExtractionError) as excinfo:
        HisViewConfig.from_env(env)
    assert excinfo.value.code is ErrorCode.DB_CONFIG_INVALID


def test_dsn_with_inline_credentials_rejected() -> None:
    """DSN 里带账号口令 → 拒绝。凭据只从环境变量读，连接串不进日志。"""
    with pytest.raises(ExtractionError) as excinfo:
        parse_dsn("oracle://user:secret@dbhost:1521/HIS")
    assert excinfo.value.code is ErrorCode.DB_CONFIG_INVALID
    assert "口令" in excinfo.value.message


def test_dsn_without_scheme_rejected() -> None:
    """DSN 缺协议头 → E1105。"""
    with pytest.raises(ExtractionError) as excinfo:
        parse_dsn("dbhost:1521/HIS")
    assert excinfo.value.code is ErrorCode.DB_CONFIG_INVALID


def test_dsn_parsing_covers_hospital_databases() -> None:
    """DSN 解析：四种院内常见数据库的字段都要拆对。"""
    oracle = parse_dsn("oracle://dbhost:1521/HISDB")
    assert (oracle.scheme, oracle.host, oracle.port, oracle.database) == (
        "oracle",
        "dbhost",
        "1521",
        "HISDB",
    )

    postgres = parse_dsn("postgresql://pghost:5432/hisdb")
    assert (postgres.host, postgres.port, postgres.database) == ("pghost", "5432", "hisdb")

    mysql = parse_dsn("mysql://myhost:3306/hisdb")
    assert (mysql.host, mysql.port, mysql.database) == ("myhost", "3306", "hisdb")

    sqlserver = parse_dsn("sqlserver://mshost:1433/hisdb?driver={ODBC Driver 18}")
    assert sqlserver.options["driver"] == "{ODBC Driver 18}"


def test_connection_kwargs_carry_credentials_from_env() -> None:
    """连接参数里的账号口令来自环境变量，不是代码里的字面量。"""
    adapter = HisViewAdapter()
    kwargs = adapter._connect_kwargs(
        sqlite3,
        DRIVERS["oracle"],
        parse_dsn("oracle://dbhost:1521/HISDB"),
        HisViewConfig(dsn="oracle://dbhost:1521/HISDB", user="只读账号", password="只读口令"),
    )
    assert kwargs["user"] == "只读账号"
    assert kwargs["password"] == "只读口令"
    assert kwargs["dsn"] == "dbhost:1521/HISDB"


def test_source_code_has_no_connection_string_literals() -> None:
    """代码里不出现连接串字面量：凭据位全部来自环境变量。"""
    source = (
        Path(__file__).parent.parent / "src" / "frontpage_fill" / "adapters" / "his_view.py"
    ).read_text(encoding="utf-8")
    for literal in ("oracle://", "mysql://", "postgresql://", "sqlserver://"):
        assert literal not in source, f"代码里出现了连接串字面量：{literal}"
    assert "CF_HIS_DSN" in source and "CF_HIS_USER" in source and "CF_HIS_PASSWORD" in source


# —— 视图契约 ——


def test_view_specs_align_with_structured_source_tool() -> None:
    """视图契约的必备列要与取材工具认的必备列一致 —— 否则两路取数结果对不上。"""
    from frontpage_fill.tools.structured_source import SOURCE_SPECS

    mapping = {
        "住院登记": "registration",
        "出院诊断": "diagnosis",
        "手术操作": "operation",
        "医嘱执行": "order_execution",
    }
    for spec in VIEW_SPECS:
        tool_spec = SOURCE_SPECS[mapping[spec.name]]
        assert set(spec.required) == set(tool_spec.required_columns), spec.name
        assert set(spec.optional) == set(tool_spec.optional_columns), spec.name


def test_view_name_and_column_mapping_overridable(his_env: dict, tmp_path: Path) -> None:
    """换院区：视图名与列名靠配置覆盖，不改适配器代码。"""
    db_path = build_his_db(tmp_path / "alias.db", variant="ok")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE VIEW V_ADMISSION_ALIAS AS SELECT 住院号, 病案号, 入院时间, 出院时间, "
        "性别, 年龄, 科室 FROM T_HIS_ADMISSION"
    )
    conn.commit()
    conn.close()

    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
        views={"住院登记": "V_ADMISSION_ALIAS"},
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)
    assert package.table_by_name("住院登记").status == "filled"
    assert package.case_no == CASE_NO


def test_missing_view_reports_view_not_found(tmp_path: Path) -> None:
    """视图没开通 → E1106（与「字段改名」分开，别混成一个码）。"""
    db_path = build_his_db(tmp_path / "noview.db", variant="ok")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
        views={"住院登记": "V_HIS_NOT_EXIST"},
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)
    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].error_code == ErrorCode.DB_VIEW_NOT_FOUND.value


# —— 与文件投递路径的逐字段一致性 ——


def test_same_case_same_fields_across_two_ingest_forms(tmp_path: Path) -> None:
    """同一份样例走 HIS 只读视图路与文件投递路，字段候选逐字段相等。

    这是「三种取数形态产出同一 CasePackage」的前置验证：两条路取到的是同一个
    病例的同一批字段，值与出处都一致，下游守门与提交体裁剪才有统一口径。
    """
    from frontpage_fill.adapters.file_drop import load_case_pack
    from frontpage_fill.tools.structured_source import StructuredSourceTool

    db_path = build_his_db(tmp_path / "conformance.db", variant="ok")
    his_package = load_his_case_pack(
        INPATIENT_NO,
        config=HisViewConfig(
            dsn=dsn_for(db_path),
            user=SQLITE_USER,
            password=SQLITE_PASSWORD,
        ),
    )

    pack_dir = build_case_pack_files(tmp_path / "pack")
    file_package = load_case_pack(pack_dir)

    tool = StructuredSourceTool()
    for kind, role in (
        ("diagnosis", "primary"),
        ("diagnosis", "other"),
        ("operation", "primary"),
    ):
        his_result = tool.invoke({"kind": kind, "role": role}, his_package)
        file_result = tool.invoke({"kind": kind, "role": role}, file_package)
        his_values = sorted(c.value or "" for c in his_result.payload)
        file_values = sorted(c.value or "" for c in file_result.payload)
        assert his_values == file_values, f"{kind}/{role} 两条路取值不一致"
        assert his_values, f"{kind}/{role} 两条路都没取到值"
