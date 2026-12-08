"""取数适配层③：LIS·PACS 报告接口（成功路径 + 四类失败路径）。

测试全部跑**真实本地 HTTP 服务**（``127.0.0.1`` 随机端口上的 ``ThreadingHTTPServer``），
不是内存替身：超时是真超时（服务端真的睡过去，客户端真的等不到），错误码是真 HTTP
状态码 + 真回执体，幂等重投是真发两遍请求后看列表长度。

四类失败各钉一个用例：**超时 / 部分成功 / 回执错误码原样透出 / 幂等重投**。
外加鉴权失败、服务端错误、回包结构不合规、请求形状与「代码内无端点令牌字面量」。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlsplit

import pytest

from frontpage_fill.adapters.report_api import (
    ENV_BASE_URL,
    ENV_REPORTS_PATH,
    ENV_TIMEOUT,
    ENV_TOKEN,
    REPORT_FIELD_BY_TYPE,
    REPORT_TYPES,
    REQUIRED_ENV_VARS,
    REPORTS_PATH,
    STATUS_EMPTY,
    STATUS_FAILED,
    STATUS_FILLED,
    ReportApiAdapter,
    ReportApiConfig,
    failed_report_fields,
    load_report_case_pack,
    report_field_statuses,
    source_name_of,
)
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import SourceOutcome

TOKEN = "report-token-not-a-real-secret"
INPATIENT_NO = "住院号示例-001"
MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "frontpage_fill"
    / "adapters"
    / "report_api.py"
)

Responder = Callable[[dict[str, str]], "tuple[int, str, float]"]


# —— 真实本地 HTTP 服务 ——


class _ReportHandler(BaseHTTPRequestHandler):
    """把请求转交给测试里给的 responder。"""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        parsed = urlsplit(self.path)
        query = dict(parse_qsl(parsed.query))
        self.server.captured.append(  # type: ignore[attr-defined]
            {
                "path": parsed.path,
                "query": query,
                "headers": {key.lower(): value for key, value in self.headers.items()},
            }
        )
        status, payload, delay = self.server.responder(query)  # type: ignore[attr-defined]
        if delay:
            time.sleep(delay)
        body = payload.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端超时后已断开：这正是超时用例里会发生的事，不算错误。
            pass

    def log_message(self, *args: Any) -> None:  # noqa: D401 - 静音访问日志
        return


@pytest.fixture()
def start_server():
    """起一个真实本地 HTTP 服务；用完自动关。"""
    started: list[tuple[ThreadingHTTPServer, threading.Thread]] = []

    def _start(responder: Responder) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ReportHandler)
        server.responder = responder  # type: ignore[attr-defined]
        server.captured = []  # type: ignore[attr-defined]
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.daemon = True
        thread.start()
        started.append((server, thread))
        return server

    yield _start

    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def base_url_of(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def make_env(base_url: str, **overrides: str) -> dict[str, str]:
    env = {
        ENV_BASE_URL: base_url,
        ENV_TOKEN: TOKEN,
        ENV_TIMEOUT: "5",
    }
    env.update(overrides)
    return env


def report_payload(
    report_type: str,
    exam_no: str,
    text: str,
    *,
    status: str = "reported",
    error_code: str = "",
    error_message: str = "",
) -> dict[str, Any]:
    """一条报告的回包条目。"""
    item: dict[str, Any] = {
        "exam_no": exam_no,
        "report_type": report_type,
        "report_time": "2026-03-05 10:20",
        "report_text": text,
        "status": status,
    }
    if error_code:
        item["error_code"] = error_code
        item["error_message"] = error_message
    return {"code": "0", "message": "success", "data": {"reports": [item]}}


def default_responder(report_type: str = "病理", exam_no: str = "EX-001", text: str = "急性化脓性阑尾炎") -> Responder:
    """三类报告各回一条。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        kind = query.get("report_type", report_type)
        body = report_payload(kind, f"{exam_no}-{kind}", text)
        return 200, json.dumps(body, ensure_ascii=False), 0.0

    return _responder


def adapter_for(base_url: str, **env_overrides: str) -> ReportApiAdapter:
    return ReportApiAdapter(env=make_env(base_url, **env_overrides))


# —— 1. 配置面 ——


def test_config_reads_env_vars():
    config = ReportApiConfig.from_env(
        {ENV_BASE_URL: "https://report.example.internal", ENV_TOKEN: TOKEN}
    )
    assert config.base_url == "https://report.example.internal"
    assert config.token == TOKEN
    assert config.endpoint() == "https://report.example.internal" + REPORTS_PATH


def test_config_lists_all_missing_env_vars():
    with pytest.raises(ExtractionError) as excinfo:
        ReportApiConfig.from_env({})
    error = excinfo.value
    assert error.code is ErrorCode.REPORT_CONFIG_INVALID
    assert error.context["missing"] == list(REQUIRED_ENV_VARS)


def test_config_rejects_broken_timeout():
    with pytest.raises(ExtractionError) as excinfo:
        ReportApiConfig.from_env(
            {ENV_BASE_URL: "https://report.example.internal", ENV_TOKEN: TOKEN, ENV_TIMEOUT: "abc"}
        )
    assert excinfo.value.code is ErrorCode.REPORT_CONFIG_INVALID
    assert excinfo.value.context["variable"] == ENV_TIMEOUT


def test_reports_path_can_be_overridden():
    config = ReportApiConfig.from_env(
        {
            ENV_BASE_URL: "https://report.example.internal",
            ENV_TOKEN: TOKEN,
            ENV_REPORTS_PATH: "lispacs/query",
        }
    )
    assert config.endpoint() == "https://report.example.internal/lispacs/query"


def test_module_has_no_endpoint_or_token_literal():
    """代码内不出现主机地址或令牌字面量（端点与凭据只从环境变量来）。"""
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "http://" not in source
    assert "https://" not in source
    assert TOKEN not in source


# —— 2. 成功路径 ——


def test_fetch_produces_case_package(start_server):
    server = start_server(default_responder())
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO)

    assert package.source_kind == "report_api"
    assert package.inpatient_no == INPATIENT_NO
    assert len(package.reports) == len(REPORT_TYPES)
    assert {record["report_type"] for record in package.reports} == set(REPORT_TYPES)
    assert all(record["status"] == STATUS_FILLED for record in package.reports)
    assert all(record["inpatient_no"] == INPATIENT_NO for record in package.reports)

    # 三个来源都记 filled，且没有失败来源
    assert len(package.source_results) == len(REPORT_TYPES)
    assert all(result.status is SourceOutcome.FILLED for result in package.source_results)
    assert package.failed_sources() == []

    # 报告正文同时落成文书，供文书要素抽取按文书类型取材
    doc_ids = {doc.doc_id for doc in package.documents}
    assert doc_ids == {f"EX-001-{kind}" for kind in REPORT_TYPES}
    assert {doc.doc_type for doc in package.documents} == {"病理报告", "检验报告", "影像报告"}
    assert package.document_by_type("病理报告").text == "急性化脓性阑尾炎"


def test_request_shape(start_server):
    server = start_server(default_responder())
    adapter = adapter_for(base_url_of(server))
    adapter.fetch(inpatient_no=INPATIENT_NO)

    captured = server.captured
    assert len(captured) == len(REPORT_TYPES)
    first = captured[0]
    assert first["path"] == REPORTS_PATH
    assert first["query"]["inpatient_no"] == INPATIENT_NO
    assert first["query"]["report_type"] in REPORT_TYPES
    assert first["headers"]["authorization"] == f"Bearer {TOKEN}"
    # 令牌只出现在请求头里，不进 URL / 查询串
    assert TOKEN not in first["path"]
    assert TOKEN not in "".join(f"{k}={v}" for k, v in first["query"].items())


def test_exam_no_filter_is_sent_when_given(start_server):
    server = start_server(default_responder())
    adapter = adapter_for(base_url_of(server))
    adapter.fetch(inpatient_no=INPATIENT_NO, exam_no="EX-777")
    assert all(item["query"]["exam_no"] == "EX-777" for item in server.captured)


def test_missing_inpatient_no_is_rejected(start_server):
    server = start_server(default_responder())
    adapter = adapter_for(base_url_of(server))
    with pytest.raises(ExtractionError) as excinfo:
        adapter.fetch(inpatient_no="")
    assert excinfo.value.code is ErrorCode.REPORT_CONFIG_INVALID


# —— 3. 失败路径 · 超时 ——


def test_timeout_marks_that_source_failed(start_server):
    """服务端真的睡过去 → 客户端真超时 → 该类报告整源 failed（E1203）。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "检验":
            return 200, "{}", 2.0  # 睡 2 秒；客户端超时 0.3 秒
        return default_responder()(query)

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server), **{ENV_TIMEOUT: "0.3"})
    package = adapter.fetch(inpatient_no=INPATIENT_NO)

    failed = [result for result in package.source_results if result.failed]
    assert len(failed) == 1
    assert failed[0].source_name == source_name_of("检验")
    assert failed[0].error_code == ErrorCode.REPORT_TIMEOUT.value
    assert failed[0].remote_error_code == ""
    assert any("E1203" in warning for warning in package.warnings)


# —— 4. 失败路径 · 部分成功 ——


def test_partial_success_keeps_got_parts_and_marks_failed_field(start_server):
    """病理查到了、检验超时、影像查到了 —— 查到的进包，查挂的那类落 failed。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "检验":
            return 200, "{}", 2.0
        return default_responder()(query)

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server), **{ENV_TIMEOUT: "0.3"})
    package = adapter.fetch(inpatient_no=INPATIENT_NO)

    # 成功的部分照常入包
    got_types = {record["report_type"] for record in package.reports}
    assert got_types == {"病理", "影像"}
    assert len(package.reports) == 2

    # 失败的那类落 failed（不是 absent：不是「来源中确无」，是查挂了）
    statuses = report_field_statuses(package)
    assert statuses[REPORT_FIELD_BY_TYPE["检验"]] == "failed"
    assert statuses[REPORT_FIELD_BY_TYPE["病理"]] == "filled"
    assert statuses[REPORT_FIELD_BY_TYPE["影像"]] == "filled"
    assert failed_report_fields(package) == [REPORT_FIELD_BY_TYPE["检验"]]

    # 整单不中断：其余来源继续取材
    assert len([r for r in package.source_results if not r.failed]) == 2


def test_item_level_failure_marks_field_failed(start_server):
    """一条报告对端报错 → 该类型字段落 failed（不按「来源中确无」处理）。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "病理":
            body = {
                "code": "0",
                "message": "success",
                "data": {
                    "reports": [
                        {
                            "exam_no": "EX-ERR-1",
                            "report_type": "病理",
                            "status": "error",
                            "error_code": "PACS-2043",
                            "error_message": "报告未审核",
                        }
                    ]
                },
            }
            return 200, json.dumps(body, ensure_ascii=False), 0.0
        return default_responder()(query)

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO)

    failed_records = [r for r in package.reports if r["status"] == STATUS_FAILED]
    assert len(failed_records) == 1
    assert failed_records[0]["error_code"] == "PACS-2043"
    assert failed_records[0]["error_message"] == "报告未审核"

    statuses = report_field_statuses(package)
    assert statuses[REPORT_FIELD_BY_TYPE["病理"]] == "failed"
    assert statuses[REPORT_FIELD_BY_TYPE["检验"]] == "filled"

    # 取不到正文的条目不产文书（空文书会把这次失败伪装成「文书在但没内容」）
    assert package.document_by_type("病理报告") is None


def test_empty_report_body_is_absent_not_failed(start_server):
    """报告已回但正文为空 → 来源中确无（absent），不是取材失败。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        body = report_payload("病理", "EX-EMPTY-1", "")
        return 200, json.dumps(body, ensure_ascii=False), 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    assert package.reports[0]["status"] == STATUS_EMPTY
    assert report_field_statuses(package)[REPORT_FIELD_BY_TYPE["病理"]] == "absent"
    assert failed_report_fields(package) == []


# —— 5. 失败路径 · 回执错误码原样透出 ——


def test_remote_error_code_is_passed_through_verbatim(start_server):
    """对端回执码原样透出，不改写、不归并到本产品码上。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        if query.get("report_type") == "影像":
            body = {"code": "LIS-2043", "message": "检查号不存在"}
            return 400, json.dumps(body, ensure_ascii=False), 0.0
        return default_responder()(query)

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO)

    failed = [result for result in package.source_results if result.failed]
    assert len(failed) == 1
    assert failed[0].source_name == source_name_of("影像")
    assert failed[0].error_code == ErrorCode.REPORT_HTTP_CLIENT_ERROR.value
    assert failed[0].remote_error_code == "LIS-2043"
    assert "检查号不存在" in failed[0].message


def test_envelope_error_code_is_passed_through_verbatim(start_server):
    """HTTP 200 但回执码报错（院内接口常见）同样原样透出。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        body = {"code": "PACS-5001", "message": "前置机繁忙"}
        return 200, json.dumps(body, ensure_ascii=False), 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    failed = package.failed_sources()
    assert len(failed) == 1
    assert failed[0].error_code == ErrorCode.REPORT_HTTP_CLIENT_ERROR.value
    assert failed[0].remote_error_code == "PACS-5001"


def test_auth_failure_has_its_own_code(start_server):
    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        return 401, json.dumps({"code": "401", "message": "token expired"}), 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    failed = package.failed_sources()
    assert failed[0].error_code == ErrorCode.REPORT_AUTH_FAILED.value


def test_server_error_has_its_own_code(start_server):
    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        return 500, json.dumps({"code": "E500", "message": "boom"}), 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    failed = package.failed_sources()
    assert failed[0].error_code == ErrorCode.REPORT_HTTP_SERVER_ERROR.value
    assert failed[0].remote_error_code == "E500"


def test_invalid_response_structure_is_rejected(start_server):
    """回包不是 JSON / 缺 reports 段 → 判失败，不猜、不兜底。"""

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        return 200, "not a json body", 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    failed = package.failed_sources()
    assert failed[0].error_code == ErrorCode.REPORT_RESPONSE_INVALID.value


def test_missing_reports_section_is_rejected(start_server):
    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        return 200, json.dumps({"code": "0", "data": {"total": 0}}), 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    failed = package.failed_sources()
    assert failed[0].error_code == ErrorCode.REPORT_RESPONSE_INVALID.value


def test_unreachable_endpoint_is_reported(start_server):
    """端点不可达 → E1202（与超时 E1203 分开：一个是网络没通，一个是对端慢）。"""
    dead = ReportApiAdapter(env=make_env(f"http://127.0.0.1:{_free_port()}"))
    package = dead.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    failed = package.failed_sources()
    assert failed[0].error_code == ErrorCode.REPORT_UNREACHABLE.value


def test_client_bypasses_system_proxy(start_server, monkeypatch):
    """不走系统代理：报告正文含患者病理诊断，不能从个人代理隧道出去。"""
    server = start_server(default_responder())
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO, report_types=("病理",))

    assert package.failed_sources() == []
    assert len(package.reports) == 1


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# —— 6. 失败路径 · 幂等重投 ——


def test_refetch_is_idempotent(start_server):
    """同一 exam_no 重取不重复入库：报告列表长度不变，正文就地更新。"""
    state = {"text": "第一版病理报告正文"}

    def _responder(query: dict[str, str]) -> tuple[int, str, float]:
        kind = query.get("report_type", "病理")
        body = report_payload(kind, f"EX-IDEM-{kind}", state["text"])
        return 200, json.dumps(body, ensure_ascii=False), 0.0

    server = start_server(_responder)
    adapter = adapter_for(base_url_of(server))
    package = adapter.fetch(inpatient_no=INPATIENT_NO)

    reports_before = len(package.reports)
    docs_before = len(package.documents)
    assert reports_before == len(REPORT_TYPES)

    # 医院改过报告正文，重取一次
    state["text"] = "第二版病理报告正文（补充浸润深度）"
    adapter.merge(package, inpatient_no=INPATIENT_NO)

    assert len(package.reports) == reports_before
    assert len(package.documents) == docs_before
    assert len({record["exam_no"] for record in package.reports}) == reports_before

    updated = [r for r in package.reports if r["report_type"] == "病理"][0]
    assert updated["report_text"] == "第二版病理报告正文（补充浸润深度）"
    assert package.document_by_type("病理报告").text == "第二版病理报告正文（补充浸润深度）"

    # 来源结果也是就地替换，不堆重复条目
    assert len(package.source_results) == len(REPORT_TYPES)


def test_module_level_helper_returns_case_package(start_server):
    server = start_server(default_responder())
    package = load_report_case_pack(
        INPATIENT_NO,
        env=make_env(base_url_of(server)),
        report_types=("病理",),
    )
    assert package.inpatient_no == INPATIENT_NO
    assert len(package.reports) == 1
    assert package.reports[0]["report_type"] == "病理"
