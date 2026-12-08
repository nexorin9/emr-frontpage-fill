"""出站写回：病案平台首页提交（真实 HTTP POST + 回执 + 幂等重投）。

测试全部跑**真实本地 HTTP 服务**（``127.0.0.1`` 随机端口上的
``ThreadingHTTPServer``），不是内存替身：超时是真超时（服务端真的睡过去，
客户端真的等不到），5xx 是真 5xx（服务端真的连拒三次），幂等重投是真发两遍
请求后看服务端收到几次。

主路径走的是**产品真实链路**：候选 → 逐栏三选一确认 → 裁报文 → 出站 POST →
回执解析 → 整单态推进 → 幂等台账落库，中间没有一处是「测试专用分支」。

覆盖的现场：

* 出站真实发出 HTTP POST，报文体不含未确认与取材失败的栏位；
* 回执错误码（平台原样透出）��部分成功（栏目级回退清单）；
* 幂等重投（同键只发一次，重投返回首次回执）；
* 4xx 不重试直接落 rejected / 5xx 退避 ≤2 次后落 pending_ack / 超时落
  pending_ack / 不可达不推进整单态。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urlsplit

import pytest

from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.models import Evidence, FieldCandidate, FieldStatus, OrderState
from frontpage_fill.outbound.mpi_submit import (
    ENV_APP_KEY,
    ENV_BASE_URL,
    ENV_MAX_RETRIES,
    ENV_TIMEOUT,
    ENV_TOKEN,
    LOCAL_RECEIPT_PREFIX,
    MAX_RETRY_CEILING,
    PENDING_RECEIPT_PREFIX,
    RECEIPT_ACCEPTED,
    RECEIPT_PENDING_ACK,
    RECEIPT_REJECTED,
    REQUIRED_ENV_VARS,
    SUBMIT_PATH,
    MpiSubmitClient,
    MpiSubmitConfig,
    FrontpagePayload,
    as_submit_fn,
    build_frontpage_payload,
)
from frontpage_fill.outbound.mpi_submit import FrontpageSubmitService
from frontpage_fill.state.idempotency import (
    IdempotencyKey,
    IdempotencyService,
    IdempotencyStore,
    SubmitStatus,
    payload_digest,
)
from frontpage_fill.state.order_state import OrderStateMachine

TOKEN = "mpi-token-not-a-real-secret"
APP_KEY = "mpi-app-key-not-a-real-secret"
INPATIENT_NO = "住院号示例-001"
CASE_NO = "病案号示例-001"
MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "frontpage_fill"
    / "outbound"
    / "mpi_submit.py"
)

Responder = Callable[[dict[str, Any]], "tuple[int, str, float]"]


# —— 真实本地 HTTP 服务 ——


class _MpiHandler(BaseHTTPRequestHandler):
    """把 POST 转交给测试里给的 responder。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {"__unparsable__": raw.decode("utf-8", "replace")}
        self.server.captured.append(  # type: ignore[attr-defined]
            {
                "path": urlsplit(self.path).path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": body,
                "raw": raw,
            }
        )
        status, payload, delay = self.server.responder(body)  # type: ignore[attr-defined]
        if delay:
            time.sleep(delay)
        data = payload.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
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
        server = ThreadingHTTPServer(("127.0.0.1", 0), _MpiHandler)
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
        ENV_APP_KEY: APP_KEY,
        ENV_TIMEOUT: "5",
    }
    env.update(overrides)
    return env


# —— 回包样例 ——


def accepted_body(
    *,
    receipt_no: str = "回执号示例-001",
    status: str = "accepted",
    field_errors: Optional[list[dict[str, Any]]] = None,
    code: str = "0",
) -> str:
    data: dict[str, Any] = {
        "case_no": CASE_NO,
        "submit_version": 1,
        "receipt_no": receipt_no,
        "status": status,
    }
    if field_errors:
        data["field_errors"] = field_errors
    return json.dumps({"code": code, "message": "success", "data": data}, ensure_ascii=False)


def rejected_body(*, error_code: str = "MPI-4021", message: str = "必填栏缺失") -> str:
    return json.dumps(
        {
            "code": error_code,
            "message": message,
            "data": {"status": "rejected", "error_code": error_code, "error_message": message},
        },
        ensure_ascii=False,
    )


def http_error_body(*, status: int, code: str, message: str) -> str:
    return json.dumps({"code": code, "message": message}, ensure_ascii=False)


def static_responder(
    status: int, payload: str, delay: float = 0.0
) -> Responder:
    def _responder(body: dict[str, Any]) -> tuple[int, str, float]:
        return status, payload, delay

    return _responder


# —— 确认闸门（产品真实链路） ——


def evidence(doc_id: str = "出院记录.txt", line_no: int = 25) -> Evidence:
    return Evidence(
        doc_type="出院记录",
        doc_id=doc_id,
        line_no=line_no,
        char_start=472,
        char_end=485,
        quote="急性化脓性阑尾炎（穿孔性）",
    )


def make_gate(*, confirm_operation: bool = True, primary_value: str = "急性化脓性阑尾炎（穿孔性）") -> ConfirmationGate:
    """一个真实的确认闸门：一栏已确认、一栏留空说明、一栏取材失败。

    ``confirm_operation=False`` 时「手术及操作」留着未确认 —— 用来测
    「未确认栏位不进提交体」与「未确认栏位时不得提交」。
    ``primary_value`` 用来造「内容真的改了」的第二份提交体。
    """
    gate = ConfirmationGate(operator="李编码员")
    gate.load(
        [
            FieldCandidate(
                field_name="主要诊断",
                value=primary_value,
                status=FieldStatus.FILLED,
                evidence=evidence(),
                basis="domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条",
                confidence=0.95,
                source_tool="doc_extract",
            ),
            FieldCandidate(
                field_name="其他诊断",
                value="",
                status=FieldStatus.ABSENT,
                basis="domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 3 条",
                confidence=0.6,
                source_tool="structured_source",
            ),
            FieldCandidate(
                field_name="手术及操作",
                value="腹腔镜下阑尾切除术",
                status=FieldStatus.FILLED,
                confidence=0.9,
                source_tool="structured_source",
            ),
            FieldCandidate(
                field_name="病理报告正文",
                value=None,
                status=FieldStatus.FAILED,
                basis="报告接口取材失败",
                source_tool="report_api",
            ),
        ]
    )
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT)
    gate.confirm(
        "其他诊断",
        ConfirmationChoice.BLANK_WITH_REASON,
        reason="本次住院无其他诊断",
    )
    if confirm_operation:
        gate.confirm("手术及操作", ConfirmationChoice.ADOPT)
    return gate


def machine_at_confirming(inpatient_no: str = INPATIENT_NO) -> OrderStateMachine:
    """把整单态推到确认环节（提交的前置条件）。"""
    machine = OrderStateMachine(inpatient_no=inpatient_no)
    machine.transition(OrderState.EXTRACTING)
    machine.transition(OrderState.CANDIDATES_READY)
    machine.transition(OrderState.CONFIRMING)
    return machine


def service_for(
    server: ThreadingHTTPServer,
    tmp_path: Path,
    *,
    machine: Optional[OrderStateMachine] = None,
    env_overrides: Optional[dict[str, str]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> FrontpageSubmitService:
    """搭一套完整的提交服务（真实出站客户端 + 真实幂等台账 + 整单态）。"""
    env = make_env(base_url_of(server), **(env_overrides or {}))
    client = MpiSubmitClient(env=env, sleep=sleep or time.sleep)
    idempotency = IdempotencyService(store=IdempotencyStore(db_path=tmp_path / "idem.sqlite3"))
    return FrontpageSubmitService(
        client=client,
        idempotency=idempotency,
        order_machine=machine,
    )


# —— 1. 配置面 ——


def test_config_reads_env_vars():
    config = MpiSubmitConfig.from_env(
        {
            ENV_BASE_URL: "https://mpi.example.internal/",
            ENV_TOKEN: TOKEN,
            ENV_APP_KEY: APP_KEY,
        }
    )
    assert config.base_url == "https://mpi.example.internal/"
    assert config.endpoint() == "https://mpi.example.internal" + SUBMIT_PATH
    assert config.max_retries == MAX_RETRY_CEILING
    assert config.timeout > 0


def test_config_lists_all_missing_env_vars():
    with pytest.raises(ExtractionError) as excinfo:
        MpiSubmitConfig.from_env({})
    error = excinfo.value
    assert error.code is ErrorCode.MPI_CONFIG_INVALID
    assert error.context["missing"] == list(REQUIRED_ENV_VARS)


def test_config_rejects_broken_timeout():
    with pytest.raises(ExtractionError) as excinfo:
        MpiSubmitConfig.from_env(
            {
                ENV_BASE_URL: "https://mpi.example.internal",
                ENV_TOKEN: TOKEN,
                ENV_APP_KEY: APP_KEY,
                ENV_TIMEOUT: "abc",
            }
        )
    assert excinfo.value.code is ErrorCode.MPI_CONFIG_INVALID
    assert excinfo.value.context["variable"] == ENV_TIMEOUT


def test_config_rejects_retry_above_ceiling():
    """5xx 重试次数写死上限 2：首页提交不是幂等读操作。"""
    with pytest.raises(ExtractionError) as excinfo:
        MpiSubmitConfig.from_env(
            {
                ENV_BASE_URL: "https://mpi.example.internal",
                ENV_TOKEN: TOKEN,
                ENV_APP_KEY: APP_KEY,
                ENV_MAX_RETRIES: "5",
            }
        )
    error = excinfo.value
    assert error.code is ErrorCode.MPI_CONFIG_INVALID
    assert error.context["ceiling"] == MAX_RETRY_CEILING


# —— 2. 提交体裁剪 ——


def test_payload_excludes_unconfirmed_and_failed_fields():
    """未确认栏位与取材失败栏位绝不进提交体（连名字都不出现）。"""
    gate = make_gate(confirm_operation=False)
    payload = build_frontpage_payload(
        gate,
        inpatient_no=INPATIENT_NO,
        case_no=CASE_NO,
        submit_version=1,
        operator="李编码员",
    )
    names = payload.field_names()
    assert "主要诊断" in names
    assert "其他诊断" in names
    assert "手术及操作" not in names  # 未确认
    assert "病理报告正文" not in names  # 取材失败

    serialized = json.dumps(payload.to_dict(), ensure_ascii=False)
    assert "手术及操作" not in serialized
    assert "病理报告正文" not in serialized
    assert "腹腔镜下阑尾切除术" not in serialized

    # 留空并说明的栏位按 `-` 提交并附说明。
    assert payload.value_of("其他诊断") == "-"
    hard = payload.hard_check
    assert hard["confirmed_count"] == 2
    assert hard["blanked_count"] == 1
    assert hard["omitted_count"] == 1
    assert hard["operator"] == "李编码员"


def test_payload_rejects_leaked_failed_field():
    """来源把失败栏位塞进提交体时，出站侧独立拦下（不靠上游守规矩）。"""

    class _BrokenSource:
        def submission_body(self):
            return [{"字段名": "病理报告正文", "值": "误填", "说明": "", "确认人": "x"}]

        def pending_fields(self):
            return []

        def failed_fields(self):
            return ["病理报告正文"]

    with pytest.raises(ExtractionError) as excinfo:
        build_frontpage_payload(_BrokenSource(), inpatient_no=INPATIENT_NO)
    error = excinfo.value
    assert error.code is ErrorCode.MPI_PAYLOAD_INVALID
    assert "病理报告正文" in error.context["leaked_fields"]


def test_payload_requires_inpatient_no():
    with pytest.raises(ExtractionError) as excinfo:
        build_frontpage_payload(make_gate(), inpatient_no="")
    assert excinfo.value.code is ErrorCode.MPI_PAYLOAD_INVALID


def test_replay_digest_ignores_attempt_timestamp():
    """重投摘要只算**内容**：本次尝试的时间戳变了，不该被判成「同键两版内容」。

    这是一条真踩过的坑：摘要里带上 ``checked_at``，编码员点「重投」就被告知
    「同一把键配了两版内容，去换版本号」—— 把工具自己的记账毛刺甩给现场。
    """
    gate = make_gate()
    first = build_frontpage_payload(
        gate, inpatient_no=INPATIENT_NO, submit_version=1, at="2026-03-05 10:20:00"
    )
    second = build_frontpage_payload(
        gate, inpatient_no=INPATIENT_NO, submit_version=1, at="2026-03-05 10:25:00"
    )
    assert first.hard_check["checked_at"] != second.hard_check["checked_at"]
    assert payload_digest(first.canonical()) == payload_digest(second.canonical())


def test_replay_digest_tracks_real_content_change():
    """内容真变了（改了取值）→ 摘要必须变 → 该换版本号而不是重投。"""
    before = build_frontpage_payload(
        make_gate(), inpatient_no=INPATIENT_NO, submit_version=1
    )
    after = build_frontpage_payload(
        make_gate(primary_value="急性化脓性阑尾炎"),
        inpatient_no=INPATIENT_NO,
        submit_version=1,
    )
    assert payload_digest(before.canonical()) != payload_digest(after.canonical())


def test_replay_digest_ignores_confirmation_timestamp():
    """逐栏「确认时间」变了也不该改摘要 —— 同键重投要能过去。

    这是另一条真踩过的坑（任务 47 接线时暴露）：同一份首页隔一分钟重投，
    确认动作会重新落一次「确认时间」；摘要把它算成内容，合法重投就被判成
    「同键两版内容」（E2602），编码员被告知去换版本号 —— 重投路径直接断掉。
    """
    first = build_frontpage_payload(
        make_gate(), inpatient_no=INPATIENT_NO, submit_version=1
    )
    second = build_frontpage_payload(
        make_gate(), inpatient_no=INPATIENT_NO, submit_version=1
    )
    # 两次提交各自确认过，确认时间不同（这里显式改掉，避免依赖时钟）
    moved = second.to_dict()
    for item in moved["fields"]:
        item["confirmed_at"] = "2026-03-05 11:59:59"
    moved_payload = FrontpagePayload(
        inpatient_no=moved["inpatient_no"],
        submit_version=moved["submit_version"],
        fields=tuple(moved["fields"]),
        hard_check=moved["hard_check"],
        case_no=moved["case_no"],
    )
    assert moved_payload.to_dict()["fields"][0]["confirmed_at"] != (
        first.to_dict()["fields"][0]["confirmed_at"]
    )
    assert payload_digest(first.canonical()) == payload_digest(moved_payload.canonical())


def test_replay_digest_still_tracks_confirmation_owner():
    """换人确认是**内容变了** → 摘要必须变（确认时间可变，确认人不可变）。"""
    first = build_frontpage_payload(
        make_gate(), inpatient_no=INPATIENT_NO, submit_version=1
    )
    other = first.to_dict()
    for item in other["fields"]:
        item["confirmed_by"] = "另一个人"
    other_payload = FrontpagePayload(
        inpatient_no=other["inpatient_no"],
        submit_version=other["submit_version"],
        fields=tuple(other["fields"]),
        hard_check=other["hard_check"],
        case_no=other["case_no"],
    )
    assert payload_digest(first.canonical()) != payload_digest(other_payload.canonical())


# —— 3. 出站真实 POST ——


def test_real_post_sends_dataset_body_and_headers(start_server, tmp_path):
    """出站真的发出 HTTP POST：路径、鉴权头、幂等键头、报文体逐项核对。"""
    server = start_server(static_responder(200, accepted_body()))
    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine)

    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO, case_no=CASE_NO)

    assert len(server.captured) == 1
    captured = server.captured[0]
    assert captured["path"] == SUBMIT_PATH
    headers = captured["headers"]
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["x-app-key"] == APP_KEY
    # 幂等键走百分号编码（住院号未必是 ASCII）：可原样解码回规范键串。
    assert headers["idempotency-key"] == quote(f"{INPATIENT_NO}#1", safe="")
    assert unquote(headers["idempotency-key"]) == f"{INPATIENT_NO}#1"
    assert headers["idempotency-key"].isascii()
    assert headers["content-type"].startswith("application/json")

    body = captured["body"]
    assert body["dataset"] == "住院病人调查表"
    assert body["inpatient_no"] == INPATIENT_NO
    assert body["case_no"] == CASE_NO
    assert body["submit_version"] == 1
    names = [item["name"] for item in body["fields"]]
    assert names == ["主要诊断", "其他诊断", "手术及操作"]
    assert body["hard_check"]["confirmed_count"] == 3
    # 取材失败栏位不随报文送出。
    assert "病理报告正文" not in json.dumps(body, ensure_ascii=False)

    assert result.status == RECEIPT_ACCEPTED
    assert result.receipt_no == "回执号示例-001"
    assert result.case_no == CASE_NO
    assert result.order_state == OrderState.ACCEPTED.value


def test_post_does_not_go_through_system_proxy(start_server, tmp_path, monkeypatch):
    """不走系统代理：提交体带患者首页字段，不经个人机器的代理出网。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    server = start_server(static_responder(200, accepted_body()))
    service = service_for(server, tmp_path, machine=machine_at_confirming())
    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO)
    assert result.status == RECEIPT_ACCEPTED
    assert len(server.captured) == 1


def test_code_has_no_endpoint_or_token_literal():
    """代码内不出现主机地址与令牌字面量。"""
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "http://" not in source
    assert "https://" not in source
    assert TOKEN not in source
    assert APP_KEY not in source


# —— 4. 回执语义 ——


def test_rejected_receipt_keeps_platform_error_code(start_server, tmp_path):
    """平台拒收：错误码原样显示，整单落 rejected。"""
    server = start_server(static_responder(200, rejected_body(error_code="MPI-4021")))
    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine)
    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO)

    assert result.status == RECEIPT_REJECTED
    assert result.error_code == "MPI-4021"
    assert result.error_message == "必填栏缺失"
    assert result.order_state == OrderState.REJECTED.value
    assert machine.record.error_code == "MPI-4021"

    # 台账落 rejected：这把键不得复用。
    record = service.idempotency.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.REJECTED.value
    assert record.error_code == "MPI-4021"


def test_partial_success_reports_field_errors(start_server, tmp_path):
    """部分成功：整单入库，但平台逐栏给了回退原因。"""
    payload = accepted_body(
        status="accepted",
        field_errors=[
            {"field_name": "手术及操作", "error_code": "MPI-4102", "message": "手术日期缺失"}
        ],
    )
    server = start_server(static_responder(200, payload))
    service = service_for(server, tmp_path, machine=machine_at_confirming())
    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO)

    assert result.status == RECEIPT_ACCEPTED
    assert result.partial is True
    assert len(result.field_errors) == 1
    assert result.field_errors[0].field_name == "手术及操作"
    assert result.field_errors[0].error_code == "MPI-4102"
    assert result.order_state == OrderState.ACCEPTED.value


def test_receipt_without_number_is_rejected(start_server, tmp_path):
    """没有回执号就无法证明落地：判失败，不记为已提交。"""
    body = json.dumps(
        {"code": "0", "data": {"status": "accepted", "submit_version": 1}},
        ensure_ascii=False,
    )
    server = start_server(static_responder(200, body))
    service = service_for(server, tmp_path, machine=machine_at_confirming())
    with pytest.raises(ExtractionError) as excinfo:
        service.submit(make_gate(), inpatient_no=INPATIENT_NO)
    assert excinfo.value.code is ErrorCode.MPI_RESPONSE_INVALID


def test_rejected_without_error_code_is_rejected(start_server, tmp_path):
    """rejected 却没带 error_code：编码员无从知道该改什么，显式报错。"""
    body = json.dumps(
        {"code": "0", "data": {"status": "rejected", "receipt_no": "R-1"}},
        ensure_ascii=False,
    )
    server = start_server(static_responder(200, body))
    service = service_for(server, tmp_path, machine=machine_at_confirming())
    with pytest.raises(ExtractionError) as excinfo:
        service.submit(make_gate(), inpatient_no=INPATIENT_NO)
    assert excinfo.value.code is ErrorCode.MPI_RESPONSE_INVALID


# —— 5. 幂等重投 ——


def test_idempotent_replay_sends_only_one_request(start_server, tmp_path):
    """同键重投：出站只发一次，重投逐字返回首次回执。"""
    server = start_server(static_responder(200, accepted_body()))
    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine)
    gate = make_gate()  # 同一份确认记录（重投不重新确认）

    first = service.submit(gate, inpatient_no=INPATIENT_NO, case_no=CASE_NO)
    second = service.submit(gate, inpatient_no=INPATIENT_NO, case_no=CASE_NO)

    assert len(server.captured) == 1  # 出站只被调用一次
    assert first.replayed is False
    assert second.replayed is True
    assert second.receipt_no == first.receipt_no
    assert second.status == RECEIPT_ACCEPTED

    records = service.idempotency.version_history(INPATIENT_NO)
    assert len(records) == 1
    assert records[0].status == SubmitStatus.ACCEPTED.value


def test_replay_after_timeout_uses_same_key(start_server, tmp_path):
    """超时后用同一把键重投：平台侧按键去重，不产生第二份首页。"""
    state = {"first": True}

    def _responder(body: dict[str, Any]) -> tuple[int, str, float]:
        if state["first"]:
            state["first"] = False
            return 200, accepted_body(), 2.0  # 真睡 2 秒 → 客户端超时
        return 200, accepted_body(receipt_no="回执号示例-002"), 0.0

    server = start_server(_responder)
    machine = machine_at_confirming()
    service = service_for(
        server,
        tmp_path,
        machine=machine,
        env_overrides={ENV_TIMEOUT: "0.3"},
    )
    gate = make_gate()  # 同一份确认记录

    first = service.submit(gate, inpatient_no=INPATIENT_NO)
    assert first.status == RECEIPT_PENDING_ACK
    assert first.receipt_no.startswith(PENDING_RECEIPT_PREFIX)
    assert machine.record.state is OrderState.PENDING_ACK

    record = service.idempotency.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.PENDING_ACK.value

    # 重投：同一把键（pending_ack 可重投），整单先走 replaying。
    second = service.submit(gate, inpatient_no=INPATIENT_NO)
    assert second.status == RECEIPT_ACCEPTED
    assert second.receipt_no == "回执号示例-002"
    assert len(server.captured) == 2
    assert server.captured[0]["headers"]["idempotency-key"] == server.captured[1]["headers"][
        "idempotency-key"
    ]


# —— 6. 失败语义 ——


def test_http_4xx_is_rejected_without_retry(start_server, tmp_path):
    """4xx 不重试，直接落 rejected，回执错误码原样透出。"""
    server = start_server(
        static_responder(400, http_error_body(status=400, code="MPI-4003", message="报文格式不合规"))
    )
    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine)
    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO)

    assert len(server.captured) == 1  # 不重试
    assert result.status == RECEIPT_REJECTED
    assert result.error_code == "MPI-4003"
    assert result.error_message == "报文格式不合规"
    assert result.receipt_no.startswith(LOCAL_RECEIPT_PREFIX)
    assert machine.record.state is OrderState.REJECTED


def test_http_5xx_backs_off_then_pending_ack(start_server, tmp_path):
    """5xx 退避 ≤2 次后落 pending_ack（平台侧状态未知，同键可重投）。"""
    server = start_server(static_responder(500, http_error_body(status=500, code="MPI-5000", message="平台内部错误")))
    delays: list[float] = []

    def _sleep(seconds: float) -> None:
        delays.append(seconds)

    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine, sleep=_sleep)
    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO)

    assert len(server.captured) == 1 + MAX_RETRY_CEILING  # 首发 + 2 次退避重试
    assert len(delays) == MAX_RETRY_CEILING
    assert delays[0] < delays[1]  # 指数退避
    assert result.status == RECEIPT_PENDING_ACK
    assert result.error_code == ErrorCode.MPI_HTTP_SERVER_ERROR.value
    assert machine.record.state is OrderState.PENDING_ACK

    record = service.idempotency.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.PENDING_ACK.value


def test_timeout_becomes_pending_ack(start_server, tmp_path):
    """超时落 pending_ack：不判失败（平台可能已收到），同键可重投。"""
    server = start_server(static_responder(200, accepted_body(), delay=2.0))
    machine = machine_at_confirming()
    service = service_for(
        server, tmp_path, machine=machine, env_overrides={ENV_TIMEOUT: "0.3"}
    )
    result = service.submit(make_gate(), inpatient_no=INPATIENT_NO)

    assert result.status == RECEIPT_PENDING_ACK
    assert result.error_code == ErrorCode.MPI_TIMEOUT.value
    assert machine.record.state is OrderState.PENDING_ACK

    record = service.idempotency.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.PENDING_ACK.value


def test_unreachable_does_not_advance_order_state(tmp_path):
    """不可达：请求没发出去，键释放，整单不推进（不谎称「已在提交」）。"""
    # 找一个确定没人监听的端口。
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]

    machine = machine_at_confirming()
    env = make_env(f"http://127.0.0.1:{dead_port}")
    client = MpiSubmitClient(env=env)
    service = FrontpageSubmitService(
        client=client,
        idempotency=IdempotencyService(store=IdempotencyStore(db_path=tmp_path / "idem.sqlite3")),
        order_machine=machine,
    )

    with pytest.raises(ExtractionError) as excinfo:
        service.submit(make_gate(), inpatient_no=INPATIENT_NO)
    assert excinfo.value.code is ErrorCode.MPI_UNREACHABLE

    # 整单没被推进到「已提交」之后（没有回执就没有 submitted / rejected），
    # 拒判原因登记在案。
    assert machine.record.state is OrderState.SUBMITTING
    assert machine.record.error_code == ErrorCode.MPI_UNREACHABLE.value
    assert machine.record.receipt_no == ""

    record = service.idempotency.record(INPATIENT_NO, 1)
    assert record is not None
    assert record.status == SubmitStatus.ABORTED.value  # 键释放，可重试


# —— 7. 提交闸门 ——


def test_submit_blocked_while_fields_pending(start_server, tmp_path):
    """还有未确认栏位时不得提交。"""
    server = start_server(static_responder(200, accepted_body()))
    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine)
    with pytest.raises(ExtractionError) as excinfo:
        service.submit(make_gate(confirm_operation=False), inpatient_no=INPATIENT_NO)
    # make_gate(confirm_operation=False) 里「手术及操作」未确认 → 闸门拦下。
    assert excinfo.value.code is ErrorCode.MPI_PAYLOAD_INVALID
    assert "手术及操作" in excinfo.value.context["pending_fields"]
    assert len(server.captured) == 0  # 一个字节都没发出去


def test_submit_requires_confirming_stage(tmp_path):
    """没走过确认环节的整单不得提交。"""
    machine = OrderStateMachine(inpatient_no=INPATIENT_NO)
    service = FrontpageSubmitService(
        client=MpiSubmitClient(env=make_env("http://127.0.0.1:1")),
        idempotency=IdempotencyService(store=IdempotencyStore(db_path=tmp_path / "idem.sqlite3")),
        order_machine=machine,
    )
    with pytest.raises(ExtractionError) as excinfo:
        service.submit(make_gate(), inpatient_no=INPATIENT_NO)
    assert excinfo.value.code is ErrorCode.MPI_PAYLOAD_INVALID
    assert excinfo.value.context["current"] == OrderState.RECEIVED.value


def test_degraded_order_is_not_submitted(start_server, tmp_path):
    """降级中不得提交（E2802）：值还没判出来，提交出去的是没人确认过的表。"""
    server = start_server(static_responder(200, accepted_body()))
    machine = machine_at_confirming()
    service = service_for(server, tmp_path, machine=machine)
    with pytest.raises(ExtractionError) as excinfo:
        service.submit(make_gate(), inpatient_no=INPATIENT_NO, degraded=True)
    assert excinfo.value.code is ErrorCode.DEGRADED_SUBMIT_BLOCKED
    assert len(server.captured) == 0  # 一个字节都没发出去


def test_as_submit_fn_plugs_into_degradation_guard(start_server, tmp_path):
    """降级守护的 ``submit_fn`` 插口：出站协议接得上，且同键不重发。"""
    server = start_server(static_responder(200, accepted_body()))
    client = MpiSubmitClient(env=make_env(base_url_of(server)))
    payload = build_frontpage_payload(make_gate(), inpatient_no=INPATIENT_NO)
    submit_fn = as_submit_fn(client, payload)

    key = IdempotencyKey(inpatient_no=INPATIENT_NO, submit_version=1)
    receipt = submit_fn(key)
    assert receipt["status"] == RECEIPT_ACCEPTED
    assert receipt["receipt_no"] == "回执号示例-001"
    assert len(server.captured) == 1
    assert server.captured[0]["headers"]["idempotency-key"] == quote(key.key, safe="")
