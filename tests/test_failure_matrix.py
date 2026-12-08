"""失败路径矩阵：八类失败各钉一个用例，逐条验「失败不静默」。

八类现场（覆盖三种取数形态）：

===  ==========  ==========  ==============================================
编号  形态        错误码      现场
===  ==========  ==========  ==============================================
F1    HIS 视图   ``E1101``   连不上：库文件不存在 / 主机不可达
F2    HIS 视图   ``E1003``   字段改名：视图列被改名（列集合比对路径）
F3    HIS 视图   ``E1102``   权限不足：只读账号对视图无 SELECT
F4    文件投递   ``E1003``   缺列：导出表少必备列（同一码的另一个入口）
F5    文件投递   ``E1002``   编码错：文件编码识别不了（utf-8/gbk/gb18030 全失败）
F6    报告接口   ``E1203``   超时：对端慢（真超时，非模拟）
F7    报告接口   ``E1204``   错误码：对端回执码原样透出
F8    报告接口   ——          幂等重投：同一检查号重取不重复入库
===  ==========  ==========  ==============================================

每一类都验同一条底线：

1. **失败不静默改数据** —— 失败来源**不产出半截行**，其余来源的数据逐字段未被改写；
2. **失败不静默留空** —— 失败来源在 ``source_results`` 里带错误码登记，
   ``warnings`` 里留痕，绝不悄悄变成「来源中确无」；
3. **有对应错误码** —— 每类失败落到唯一的、可查的错误码上。

F8 不是错误现场，而是「重投」这一动作的幂等保证：重投后报告列表长度不变、
来源结果不堆重复条目 —— 否则一次重取就会把「这份报告算了几次」这类统计带歪。
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from frontpage_fill.adapters.his_view import (  # noqa: E402
    HisViewConfig,
    load_his_case_pack,
)
from frontpage_fill.adapters.file_drop import load_case_pack  # noqa: E402
from frontpage_fill.adapters.report_api import (  # noqa: E402
    REPORT_FIELD_BY_TYPE,
    load_report_case_pack,
    report_field_statuses,
)
from frontpage_fill.errors import ErrorCode, ExtractionError  # noqa: E402
from frontpage_fill.models import SourceOutcome  # noqa: E402
from conformance_support import (  # noqa: E402
    INPATIENT_NO,
    REPORT_EXAM_NOS,
    REPORT_TEXTS,
    build_file_pack,
    build_his_db,
    default_responder,
    dsn_for,
    project,
    report_env,
    start_report_server,
    stop_report_server,
)
from his_fixture import build_his_db as build_his_db_variant  # noqa: E402

SQLITE_USER = "只读账号"
SQLITE_PASSWORD = "只读口令"

#: 八类失败的元数据（供矩阵表与报告生成共用）。
FAILURE_CASES: tuple[dict[str, str], ...] = (
    {
        "case_id": "F1",
        "形态": "HIS 只读视图",
        "现场": "连不上：库文件不存在（主机不可达 / 库没开）",
        "错误码": ErrorCode.DB_UNREACHABLE.value,
        "影响面": "整单级",
        "断言要点": "整单中止，不产出半截病历包；错误上下文带数据源地址",
    },
    {
        "case_id": "F2",
        "形态": "HIS 只读视图",
        "现场": "字段改名：视图列被改名（列集合比对路径）",
        "错误码": ErrorCode.COLUMN_MISSING.value,
        "影响面": "来源级",
        "断言要点": "该视图整源 failed 且带缺失列名；其余视图照常取材，数据未被改写",
    },
    {
        "case_id": "F3",
        "形态": "HIS 只读视图",
        "现场": "权限不足：只读账号对视图无 SELECT",
        "错误码": ErrorCode.DB_PERMISSION_DENIED.value,
        "影响面": "来源级",
        "断言要点": "该视图整源 failed；其余视图照常取材，数据未被改写",
    },
    {
        "case_id": "F4",
        "形态": "EMR 病历包文件投递",
        "现场": "缺列：导出表少必备列",
        "错误码": ErrorCode.COLUMN_MISSING.value,
        "影响面": "来源级",
        "断言要点": "该来源整源 failed 且带缺失列名、不产半截行；同包其他文件照常取材",
    },
    {
        "case_id": "F5",
        "形态": "EMR 病历包文件投递",
        "现场": "编码错：文件编码识别不了（utf-8 / gbk / gb18030 全失败）",
        "错误码": ErrorCode.ENCODING_UNSUPPORTED.value,
        "影响面": "来源级",
        "断言要点": "该文件来源 failed 并留痕；同包其他文件照常取材，数据未被改写",
    },
    {
        "case_id": "F6",
        "形态": "LIS·PACS 报告接口",
        "现场": "超时：对端慢（服务端真睡过去）",
        "错误码": ErrorCode.REPORT_TIMEOUT.value,
        "影响面": "来源级",
        "断言要点": "该类报告整源 failed、对应首页字段落 failed；其余两类照常取到",
    },
    {
        "case_id": "F7",
        "形态": "LIS·PACS 报告接口",
        "现场": "错误码：对端回执报错（HTTP 4xx + 回执码）",
        "错误码": ErrorCode.REPORT_HTTP_CLIENT_ERROR.value,
        "影响面": "来源级",
        "断言要点": "对端回执码原样透出（不改写、不归并）；其余两类照常取到",
    },
    {
        "case_id": "F8",
        "形态": "LIS·PACS 报告接口",
        "现场": "幂等重投：同一检查号重取",
        "错误码": "（非失败现场：重投的幂等保证）",
        "影响面": "——",
        "断言要点": "重取后报告列表长度不变、正文就地更新、来源结果不堆重复条目",
    },
)


def _observation(
    *,
    error_code: str,
    scope: str,
    failed_sources: list[str],
    half_rows: int,
    others_intact: bool,
    silent: bool,
    detail: str = "",
) -> dict[str, Any]:
    """一次失败的观测结果（矩阵表与报告生成共用这份结构）。"""
    return {
        "error_code": error_code,
        "scope": scope,
        "failed_sources": failed_sources,
        "half_rows": half_rows,
        "others_intact": others_intact,
        "silent": silent,
        "detail": detail,
    }


# —— F1 连不上 ——


def run_unreachable(tmp_path: Path) -> dict[str, Any]:
    config = HisViewConfig(
        dsn=dsn_for(tmp_path / "不存在的库.db"),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    with pytest.raises(ExtractionError) as excinfo:
        load_his_case_pack(INPATIENT_NO, config=config)
    error = excinfo.value
    return _observation(
        error_code=error.code.value,
        scope="整单级",
        failed_sources=[],
        half_rows=0,
        others_intact=True,  # 整单中止：没有产出任何数据，也就没有改写任何数据
        silent=False,
        detail=error.message,
    )


# —— F2 字段改名 ——


def run_renamed_column(tmp_path: Path) -> dict[str, Any]:
    db_path = build_his_db_variant(tmp_path / "renamed.db", variant="renamed")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)

    failed = package.failed_sources()
    broken = package.table_by_name("出院诊断")
    healthy = project(package)

    return _observation(
        error_code=failed[0].error_code if failed else "",
        scope="来源级",
        failed_sources=[item.source_name for item in failed],
        half_rows=len(broken.rows) if broken else -1,
        others_intact=(
            healthy["registration"]["住院号"] == INPATIENT_NO
            and healthy["operations"] != []
        ),
        silent=not failed or not any(package.warnings),
        detail="；".join(failed[0].missing_columns) if failed else "",
    )


# —— F3 权限不足 ——


def run_permission_denied(tmp_path: Path) -> dict[str, Any]:
    db_path = build_his_db(tmp_path / "denied.db")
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
    broken = package.table_by_name("出院诊断")
    healthy = project(package)

    return _observation(
        error_code=failed[0].error_code if failed else "",
        scope="来源级",
        failed_sources=[item.source_name for item in failed],
        half_rows=len(broken.rows) if broken else -1,
        others_intact=healthy["registration"]["住院号"] == INPATIENT_NO,
        silent=not failed or not any(package.warnings),
        detail=failed[0].message if failed else "",
    )


# —— F4 缺列 ——


def run_missing_column(tmp_path: Path) -> dict[str, Any]:
    pack = build_file_pack(tmp_path / "pack")
    # 专属来源表「出院诊断.csv」少一列必备列 → 整源 failed
    (pack / "出院诊断.csv").write_text(
        "住院号,诊断类型,诊断代码\n住院号示例-001,主要诊断,K35.9\n",
        encoding="utf-8-sig",
    )
    package = load_case_pack(pack)
    failed = package.failed_sources()
    broken = package.table_by_name("出院诊断.csv")

    return _observation(
        error_code=failed[0].error_code if failed else "",
        scope="来源级",
        failed_sources=[item.source_name for item in failed],
        half_rows=len(broken.rows) if broken else -1,
        others_intact=package.inpatient_no == INPATIENT_NO,
        silent=not failed or not any(package.warnings),
        detail="；".join(failed[0].missing_columns) if failed else "",
    )


# —— F5 编码错 ——


def run_bad_encoding(tmp_path: Path) -> dict[str, Any]:
    pack = build_file_pack(tmp_path / "pack")
    # utf-8 / gbk / gb18030 全解不开的字节（0x80 不是合法 GBK/GB18030 首字节）
    (pack / "手术记录.csv").write_bytes(b"\x80\x81\x82\x83")
    package = load_case_pack(pack)
    failed = package.failed_sources()

    return _observation(
        error_code=failed[0].error_code if failed else "",
        scope="来源级",
        failed_sources=[item.source_name for item in failed],
        half_rows=0,
        others_intact=package.inpatient_no == INPATIENT_NO and bool(package.tables),
        silent=not failed or not any(package.warnings),
        detail=failed[0].message if failed else "",
    )


# —— F6 超时 ——


def run_report_timeout(tmp_path: Path) -> dict[str, Any]:
    def responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "检验":
            return 200, "{}", 2.0  # 服务端真睡 2 秒；客户端超时 0.3 秒
        return default_responder()(query)

    server, _ = start_report_server(responder)
    try:
        package = load_report_case_pack(
            INPATIENT_NO,
            env=report_env(f"http://127.0.0.1:{server.server_address[1]}", CF_REPORT_TIMEOUT="0.3"),
        )
    finally:
        stop_report_server(server)

    failed = package.failed_sources()
    statuses = report_field_statuses(package)

    return _observation(
        error_code=failed[0].error_code if failed else "",
        scope="来源级",
        failed_sources=[item.source_name for item in failed],
        half_rows=0,
        others_intact=(
            statuses[REPORT_FIELD_BY_TYPE["病理"]] == "filled"
            and statuses[REPORT_FIELD_BY_TYPE["影像"]] == "filled"
        ),
        silent=not failed or not any(package.warnings),
        detail=failed[0].message if failed else "",
    )


# —— F7 错误码 ——


def run_remote_error_code(tmp_path: Path) -> dict[str, Any]:
    import json

    def responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "影像":
            body = {"code": "LIS-2043", "message": "检查号不存在"}
            return 400, json.dumps(body, ensure_ascii=False), 0.0
        return default_responder()(query)

    server, _ = start_report_server(responder)
    try:
        package = load_report_case_pack(
            INPATIENT_NO,
            env=report_env(f"http://127.0.0.1:{server.server_address[1]}"),
        )
    finally:
        stop_report_server(server)

    failed = package.failed_sources()
    statuses = report_field_statuses(package)

    return _observation(
        error_code=failed[0].error_code if failed else "",
        scope="来源级",
        failed_sources=[item.source_name for item in failed],
        half_rows=0,
        others_intact=(
            statuses[REPORT_FIELD_BY_TYPE["病理"]] == "filled"
            and statuses[REPORT_FIELD_BY_TYPE["检验"]] == "filled"
        ),
        silent=not failed or not any(package.warnings),
        detail=(
            f"回执码={failed[0].remote_error_code}" if failed else ""
        ),
    )


# —— F8 幂等重投 ——


def run_idempotent_refetch(tmp_path: Path) -> dict[str, Any]:
    state = {"text": REPORT_TEXTS["病理"]}

    def responder(query: dict[str, str]) -> tuple[int, str, float]:
        kind = query.get("report_type", "病理")
        return 200, _payload(kind, state["text"]), 0.0

    def _payload(kind: str, text: str) -> str:
        import json

        body = {
            "code": "0",
            "message": "success",
            "data": {
                "reports": [
                    {
                        "exam_no": REPORT_EXAM_NOS[kind],
                        "report_type": kind,
                        "report_time": "2026-03-05 10:20",
                        "report_text": text,
                        "status": "reported",
                    }
                ]
            },
        }
        return json.dumps(body, ensure_ascii=False)

    server, _ = start_report_server(responder)
    try:
        adapter_env = report_env(f"http://127.0.0.1:{server.server_address[1]}")
        package = load_report_case_pack(INPATIENT_NO, env=adapter_env)
        before_reports = len(package.reports)
        before_sources = len(package.source_results)
        before_docs = len(package.documents)

        # 医院改过报告正文，重取一次
        state["text"] = REPORT_TEXTS["病理"] + "（补充：阑尾周围脓肿形成）"
        from frontpage_fill.adapters.report_api import ReportApiAdapter

        adapter = ReportApiAdapter(env=adapter_env)
        try:
            adapter.merge(package, inpatient_no=INPATIENT_NO)
        finally:
            adapter.close()
    finally:
        stop_report_server(server)

    after_reports = len(package.reports)
    updated = [r for r in package.reports if r["report_type"] == "病理"][0]

    intact = (
        after_reports == before_reports
        and len(package.source_results) == before_sources
        and len(package.documents) == before_docs
        and updated["report_text"] == state["text"]
        and len({r["exam_no"] for r in package.reports}) == after_reports
    )
    return _observation(
        error_code="",
        scope="——",
        failed_sources=[],
        half_rows=0,
        others_intact=intact,
        silent=False,
        detail=(
            f"报告列表 {before_reports} → {after_reports}，"
            f"来源结果 {before_sources} → {len(package.source_results)}，"
            f"正文就地更新={updated['report_text'] == state['text']}"
        ),
    )


#: 用例编号 → 执行器（矩阵表与报告生成共用）。
RUNNERS: dict[str, Callable[[Path], dict[str, Any]]] = {
    "F1": run_unreachable,
    "F2": run_renamed_column,
    "F3": run_permission_denied,
    "F4": run_missing_column,
    "F5": run_bad_encoding,
    "F6": run_report_timeout,
    "F7": run_remote_error_code,
    "F8": run_idempotent_refetch,
}


# —— 矩阵断言 ——


@pytest.mark.parametrize("case", FAILURE_CASES, ids=[c["case_id"] for c in FAILURE_CASES])
def test_failure_case_matches_expected_error_code(case: dict[str, str], tmp_path: Path) -> None:
    """每一类失败都落到它该落的错误码上，且失败不静默。"""
    observation = RUNNERS[case["case_id"]](tmp_path)

    if case["case_id"] == "F8":
        # 幂等重投不是失败现场：断言「重投不产生重复、不改写已有数据」
        assert observation["others_intact"] is True, observation["detail"]
        assert observation["half_rows"] == 0
        assert observation["silent"] is False
        return

    assert observation["error_code"] == case["错误码"], (
        f"{case['case_id']} 期望错误码 {case['错误码']}，实际 {observation['error_code']}"
    )
    # 失败不静默改数据：失败来源不产出半截行
    assert observation["half_rows"] == 0, f"{case['case_id']} 产出了半截数据"
    # 失败不静默留空：失败来源登记在案、告警留痕
    assert observation["silent"] is False, f"{case['case_id']} 失败被静默吞掉"
    # 其余来源的数据未被改写
    assert observation["others_intact"] is True, f"{case['case_id']} 其余来源数据被改写"


def test_matrix_covers_eight_failure_classes() -> None:
    """矩阵覆盖八类现场，且每类都有唯一执行器。"""
    assert len(FAILURE_CASES) == 8
    assert {case["case_id"] for case in FAILURE_CASES} == set(RUNNERS)
    assert len({case["错误码"] for case in FAILURE_CASES}) >= 6, "错误码覆盖太窄"


def test_failed_source_is_never_reported_as_absent(tmp_path: Path) -> None:
    """失败来源绝不落成「来源中确无」—— 取材工具沿用原错误码，不换成 absent。"""
    from frontpage_fill.tools.structured_source import StructuredSourceTool

    db_path = build_his_db_variant(tmp_path / "renamed.db", variant="renamed")
    config = HisViewConfig(
        dsn=dsn_for(db_path),
        user=SQLITE_USER,
        password=SQLITE_PASSWORD,
    )
    package = load_his_case_pack(INPATIENT_NO, config=config)

    with pytest.raises(ExtractionError) as excinfo:
        StructuredSourceTool().invoke({"kind": "diagnosis", "role": "primary"}, package)
    # 沿用适配层登记的 E1003，不改写成别的码，也不当 absent
    assert excinfo.value.code is ErrorCode.COLUMN_MISSING
    assert "诊断名称" in str(excinfo.value.context.get("missing", []))


def test_failed_source_result_carries_error_code(tmp_path: Path) -> None:
    """失败来源在 source_results 里带错误码，在 warnings 里留痕。"""
    pack = build_file_pack(tmp_path / "pack")
    (pack / "出院诊断.csv").write_text(
        "住院号,诊断类型,诊断代码\n住院号示例-001,主要诊断,K35.9\n",
        encoding="utf-8-sig",
    )
    package = load_case_pack(pack)

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].status is SourceOutcome.FAILED
    assert failed[0].error_code == ErrorCode.COLUMN_MISSING.value
    assert failed[0].missing_columns == ["诊断名称"]
    assert any("E1003" in warning for warning in package.warnings)


def test_timeout_is_a_real_timeout_not_a_simulated_one(tmp_path: Path) -> None:
    """超时是真超时：服务端真的睡过去，客户端真的等不到，整单没被拖死。"""
    def responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "检验":
            return 200, "{}", 2.0
        return default_responder()(query)

    server, _ = start_report_server(responder)
    started = time.perf_counter()
    try:
        package = load_report_case_pack(
            INPATIENT_NO,
            env=report_env(f"http://127.0.0.1:{server.server_address[1]}", CF_REPORT_TIMEOUT="0.3"),
        )
    finally:
        stop_report_server(server)
    elapsed = time.perf_counter() - started

    failed = package.failed_sources()
    assert failed[0].error_code == ErrorCode.REPORT_TIMEOUT.value
    assert elapsed < 2.0, f"超时没有生效，耗时 {elapsed:.2f}s"
