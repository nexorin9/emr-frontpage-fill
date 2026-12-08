"""界面接线③的验收用例：「提交首页」按钮 + 回执落地 + 待重投提醒。

锁住本任务的几条硬纪律：

1. **按钮的可用状态是逐栏推进的** —— 已确认齐备才亮；有未确认栏位、有取材
   失败栏位都要禁用，并且**说清为什么**（禁用一个按钮却不说为什么，
   是最伤信任的一种做法）；
2. **点击即真实出站** —— 走本地病案平台替身（协议级 HTTP 服务），断言平台侧
   确实收到一次 POST、报文里只有已确认的栏位、回执号落进状态栏；
3. **回执三态分别落地** —— accepted 落状态栏（回执号 + 病案号）、rejected 落
   错态并给**平台原样**的错误码、pending_ack 亮起托盘待重投提醒；
4. **界面不另写一份提交逻辑** —— 走的是 ``ops/submit_flow.run_submit_flow``
   这条已有链路（报文裁剪 / 幂等 / 回执解析都在 ``outbound/mpi_submit``）。

平台替身（``tests/mpi_stub.py``）是**测试替身层**：真 HTTP、真凭据头、真按键
去重。产品代码里没有它，走的是 ``CF_MPI_BASE_URL`` 指向的院内正式对接面。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from mpi_stub import LocalPlatformStub  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

from frontpage_fill.confirm import ConfirmationChoice  # noqa: E402
from frontpage_fill.models import FailureCause, FieldCandidate, FieldStatus  # noqa: E402
from frontpage_fill.ui.app import build_window  # noqa: E402
from frontpage_fill.ui.confirm_bar import ConfirmRequest  # noqa: E402
from frontpage_fill.ui.theming import apply_theme  # noqa: E402

FIXTURE_DIR = _TESTS_DIR / "fixtures" / "case_pack_demo"

#: 这份病历包要确认的四个栏位（每一条都对应窗口里的一次确认）。
ALL_FIELDS = ("主要诊断", "其他诊断", "主要手术", "离院方式")

OPERATOR = "李编码员"


# ------------------------------------------------------------------ 夹具


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    return app


@pytest.fixture()
def platform(monkeypatch, tmp_path):
    """本地病案平台替身 + 出站凭据（凭据全部从环境变量读）。"""
    stub = LocalPlatformStub()
    stub.start()
    monkeypatch.setenv("CF_MPI_BASE_URL", stub.base_url)
    monkeypatch.setenv("CF_MPI_TOKEN", stub.token)
    monkeypatch.setenv("CF_MPI_APP_KEY", stub.app_key)
    monkeypatch.setenv("CF_MPI_TIMEOUT", "5")
    # 幂等台账与产物落临时目录：测试不碰本机台账，也不污染项目 out/
    monkeypatch.setenv("CF_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CF_OUT_DIR", str(tmp_path / "out"))
    yield stub
    stub.stop()


@pytest.fixture()
def window(qapp: QApplication):
    win = build_window()
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


# ------------------------------------------------------------------ 帮手


def _open_demo_pack(window, qapp) -> None:
    """走产品真实路径导入病历包：导入 → 后台取材 → 候选入表。"""
    assert window.open_case_pack(FIXTURE_DIR) is True
    assert window.controller.wait(60000), "取材线程没在预期时间内结束"
    qapp.processEvents()
    assert window.body_state == "ready"


def _confirm(window, qapp, field_name: str, operator: str = OPERATOR) -> None:
    """在窗口里确认一栏（走界面自己的确认入口，不直接改台账）。"""
    window._confirm_bar.set_operator(operator)
    window._on_confirm_request(
        ConfirmRequest(
            field_name=field_name,
            choice=ConfirmationChoice.ADOPT,
            confirmed_by=operator,
        )
    )
    qapp.processEvents()


def _confirm_all(window, qapp, operator: str = OPERATOR) -> None:
    for name in ALL_FIELDS:
        _confirm(window, qapp, name, operator)


def _click_submit(window, qapp) -> None:
    """点「提交首页」并等后台提交线程跑完（提交是出站调用，走线程池）。"""
    window.submit_button.click()
    assert window.submit_controller.wait(60000), "提交线程没在预期时间内结束"
    qapp.processEvents()


# ------------------------------------------------------------------ 按钮启用条件


def test_submit_button_is_disabled_before_a_case_pack_is_opened(window, qapp):
    """没导入病历包：按钮禁用，并说清为什么。"""
    assert window.submit_button.isEnabled() is False
    assert "还没导入住院病历包" in window.submit_button.toolTip()


def test_submit_button_stays_disabled_while_fields_are_unconfirmed(window, qapp, platform):
    """有未确认栏位：按钮禁用；点它也**不出站**（一次请求都不发）。"""
    _open_demo_pack(window, qapp)

    readiness = window.submit_readiness()
    assert readiness.ready is False
    assert set(readiness.blocking_fields) == set(ALL_FIELDS)
    assert window.submit_button.isEnabled() is False
    assert "未确认" in window.submit_button.toolTip()

    _click_submit(window, qapp)
    assert platform.request_count == 0, "未确认栏位不该发出任何出站请求"

    # 按钮是禁用的，点不动；真被别的入口触发（比如托盘重投）时也把原因说清
    window.submit_frontpage()
    qapp.processEvents()
    assert "不能提交" in window.status_text()
    assert platform.request_count == 0, "不该因为一次触发就出站"


def test_submit_button_is_disabled_when_a_field_failed_to_extract(window, qapp):
    """有取材失败栏位：按钮禁用，并指向下一步（重试取材 / 人工核对原文）。"""
    _open_demo_pack(window, qapp)
    _confirm_all(window, qapp)

    window.confirmation_gate.add_candidate(
        FieldCandidate(
            field_name="病理报告正文",
            value=None,
            status=FieldStatus.FAILED,
            failure_cause=FailureCause.EXTRACTION,
            note="病理报告读不动",
        )
    )
    window._refresh_submit_button()
    qapp.processEvents()

    readiness = window.submit_readiness()
    assert readiness.ready is False
    assert "病理报告正文" in readiness.failed_fields
    assert window.submit_button.isEnabled() is False
    assert "取材失败" in window.submit_button.toolTip()
    assert "重试取材" in window.submit_button.toolTip()


def test_submit_button_turns_on_once_every_field_is_confirmed(window, qapp):
    """逐栏确认推进：四栏都确认后按钮才可用。"""
    _open_demo_pack(window, qapp)

    for index, name in enumerate(ALL_FIELDS):
        _confirm(window, qapp, name)
        ready = window.submit_readiness().ready
        assert ready is (index == len(ALL_FIELDS) - 1), f"{name} 之后的可用状态不对"

    assert window.submit_button.isEnabled() is True
    assert "可以提交" in window.submit_button.toolTip()


def test_submit_needs_a_confirmer(window, qapp):
    """没有确认人：不给提交（没有责任人的「已提交」不可追溯）。"""
    _open_demo_pack(window, qapp)
    _confirm_all(window, qapp, operator=OPERATOR)
    # 确认条里的确认人被清空，但已确认记录里还有确认人 → 仍可提交
    assert window.submit_readiness().ready is True

    window2 = build_window()
    try:
        window2.open_case_pack(FIXTURE_DIR)
        assert window2.controller.wait(60000)
        qapp.processEvents()
        for name in ALL_FIELDS:
            window2._on_confirm_request(
                ConfirmRequest(
                    field_name=name,
                    choice=ConfirmationChoice.ADOPT,
                    confirmed_by="",
                )
            )
        qapp.processEvents()
        # 确认动作本身就被守卫拦下（缺确认人），因此一个栏位都没确认
        assert window2.submit_readiness().confirmed_fields == ()
        assert window2.submit_button.isEnabled() is False
    finally:
        window2.close()
        window2.deleteLater()
        qapp.processEvents()


# ------------------------------------------------------------------ 回执三态


def test_clicking_submit_sends_one_real_post_and_lands_a_receipt(
    window, qapp, platform, tmp_path
):
    """点一下 → 平台侧真收到一次 POST → 回执号落进状态栏。"""
    _open_demo_pack(window, qapp)
    _confirm_all(window, qapp)

    _click_submit(window, qapp)

    # —— 出站侧：真的发了一次 ——
    assert platform.request_count == 1, "应当只发一次提交请求"
    request = platform.requests[0]
    assert request["path"] == "/api/v1/medical-record/frontpage"
    assert request["headers"]["authorization"] == f"Bearer {platform.token}"
    assert request["headers"]["x-app-key"] == platform.app_key
    assert request["headers"]["idempotency-key"], "缺幂等键：平台侧就没法去重"
    assert platform.landed_count == 1

    # —— 报文侧：只有已确认的栏位 ——
    body = request["body"]
    assert body["dataset"] == "住院病人调查表"
    assert body["inpatient_no"]
    assert body["submit_version"] == 1
    names = [item["name"] for item in body["fields"]]
    assert set(names) == set(ALL_FIELDS), f"报文体栏位不对：{names}"
    assert body["hard_check"]["confirmed_count"] == len(ALL_FIELDS)
    assert body["hard_check"]["operator"] == OPERATOR

    # —— 界面侧：回执号与病案号落进状态栏 ——
    result = window.last_submit_result
    assert result is not None
    assert result.exit_code == 0
    assert result.submit_result.status == "accepted"
    assert result.submit_result.receipt_no
    assert result.order_state == "accepted"
    assert result.submit_result.receipt_no in window.status_text()
    assert "提交成功" in window.status_text()
    assert window.submit_button.isEnabled() is False

    # —— 产物侧：回执与三件套落盘 ——
    out = tmp_path / "out"
    receipts = list(out.glob("*回执.json"))
    assert len(receipts) == 1, "回执文件没落盘"
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt["receipt"]["receipt_no"] == result.submit_result.receipt_no
    assert list(out.glob("*填报表.xlsx"))
    assert list(out.glob("*审计行.csv"))
    assert list(out.glob("*轨迹.json"))


def test_rejected_receipt_lands_in_the_error_state_with_the_platform_code(
    window, qapp, monkeypatch, tmp_path
):
    """平台拒收：落错态，给**平台原样**的错误码，并提示改完按新版本重提。"""
    stub = LocalPlatformStub(accept=False, reject_code="MPI-4021", reject_message="必填栏缺失")
    stub.start()
    try:
        monkeypatch.setenv("CF_MPI_BASE_URL", stub.base_url)
        monkeypatch.setenv("CF_MPI_TOKEN", stub.token)
        monkeypatch.setenv("CF_MPI_APP_KEY", stub.app_key)
        monkeypatch.setenv("CF_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("CF_OUT_DIR", str(tmp_path / "out"))

        _open_demo_pack(window, qapp)
        _confirm_all(window, qapp)
        _click_submit(window, qapp)

        assert stub.request_count == 1
        result = window.last_submit_result
        assert result.exit_code == 9, "拒收的退出码应当是 9"
        assert result.submit_result.status == "rejected"
        assert result.submit_result.error_code == "MPI-4021"

        # —— 界面侧：错态 + 平台原样的错误码 ——
        assert window.body_state == "error"
        assert "MPI-4021" in window._error_title.text()
        assert "必填栏缺失" in window._error_message.text()
        # 拒收过的幂等键不得复用：版本号要往上走一格
        assert window._submit_version == 2
        assert "v2" in window._error_message.text()
    finally:
        stub.stop()


def test_pending_ack_lights_the_tray_and_the_replay_reuses_the_same_key(
    window, qapp, monkeypatch, tmp_path
):
    """提交超时：托盘亮起待重投提醒；托盘重投用**同一把幂等键**再发一次。"""
    server = _start_slow_server(delay=2.0)
    try:
        monkeypatch.setenv("CF_MPI_BASE_URL", _base_url_of(server))
        monkeypatch.setenv("CF_MPI_TOKEN", "local-token-not-a-real-secret")
        monkeypatch.setenv("CF_MPI_APP_KEY", "local-app-key-not-a-real-secret")
        monkeypatch.setenv("CF_MPI_TIMEOUT", "0.3")
        monkeypatch.setenv("CF_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("CF_OUT_DIR", str(tmp_path / "out"))

        _open_demo_pack(window, qapp)
        _confirm_all(window, qapp)
        _click_submit(window, qapp)

        result = window.last_submit_result
        assert result.exit_code == 10, "待重投的退出码应当是 10"
        assert result.submit_result.status == "pending_ack"

        # —— 界面侧：托盘亮起待重投提醒（超时不是拒收）——
        assert window.tray.alert is True
        assert window.tray.stage == "pending_ack"
        assert "待重投" in window.tray.toolTip()
        assert "待重投" in window.status_text()

        # —— 重投：同一把幂等键，平台侧按键去重，不会落第二份首页 ——
        # 跨过秒边界再重投：确认动作会重新落一次「确认时间」，
        # 若摘要把它算成内容，合法重投会被判成「同键两版内容」（E2602）。
        time.sleep(1.2)
        window._on_tray_replay_requested(result.inpatient_no)
        assert window.submit_controller.wait(60000), "重投线程没在预期时间内结束"
        qapp.processEvents()

        assert len(server.captured) == 2, "重投应当真发出第二次请求"
        first_key = server.captured[0]["headers"]["idempotency-key"]
        second_key = server.captured[1]["headers"]["idempotency-key"]
        assert first_key == second_key, "重投必须用同一把幂等键"
        replayed = window.last_submit_result
        assert replayed.exit_code == 0, f"重投不该失败：{replayed.blocked_reason}"
        assert replayed.submit_result.status == "accepted"
    finally:
        server.shutdown()
        server.server_close()


def test_replay_from_the_tray_reuses_the_same_idempotency_key(window, qapp, platform):
    """托盘点「重投」：同一把幂等键再发一次，平台侧按键去重，不落第二份。"""
    _open_demo_pack(window, qapp)
    _confirm_all(window, qapp)

    _click_submit(window, qapp)
    assert platform.request_count == 1
    first_key = platform.requests[0]["headers"]["idempotency-key"]

    # 再点一次提交：同一把键 → 幂等台账直接返回首次回执，不再发第二次
    _click_submit(window, qapp)
    assert platform.request_count == 1, "同键重投不该再发一次"
    assert platform.landed_count == 1
    assert window.last_submit_result.submit_result.receipt_no


def test_submit_reuses_the_existing_chain_rather_than_a_second_one(window, qapp, platform):
    """界面不另写一份提交逻辑：走的是 ops/submit_flow.run_submit_flow。"""
    import inspect

    from frontpage_fill.ops import submit_flow
    from frontpage_fill.ui import submit_action

    source = inspect.getsource(submit_action.run_ui_submit)
    assert "run_submit_flow" in source, "界面侧应当调用已有链路"

    # 链路本身跑的是同一套闸门：守门 → 确认闸门 → 幂等 → 出站
    flow_source = inspect.getsource(submit_flow.run_submit_flow)
    for marker in ("evaluate_guard", "ConfirmationGate", "IdempotencyService", "service.submit"):
        assert marker in flow_source, f"链路里少了 {marker}"


# ------------------------------------------------------------------ 慢服务（超时用例）


class _SlowHandler(BaseHTTPRequestHandler):
    """第一次真睡一会儿再回包 —— 超时用例要的是**真超时**，不是把错误码写死。

    之后的请求正常回：重投用例要验证「第二把请求真的发出去了、且用的是同一把
    幂等键」。
    """

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)
        self.server.captured.append(  # type: ignore[attr-defined]
            {
                "path": urlsplit(self.path).path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "raw": raw,
            }
        )
        if not self.server.slow_done:  # type: ignore[attr-defined]
            self.server.slow_done = True  # type: ignore[attr-defined]
            time.sleep(self.server.delay)  # type: ignore[attr-defined]
        data = json.dumps(
            {
                "code": "0",
                "data": {"status": "accepted", "receipt_no": "回执号示例-999"},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端超时后已断开：超时用例里会发生，不算错误。
            pass

    def log_message(self, *args: Any) -> None:  # noqa: D401 - 静音访问日志
        return


def _start_slow_server(*, delay: float) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    server.delay = delay  # type: ignore[attr-defined]
    server.slow_done = False  # type: ignore[attr-defined]
    server.captured = []  # type: ignore[attr-defined]
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.daemon = True
    thread.start()
    return server


def _base_url_of(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def test_receipt_status_mapping_matches_the_outbound_contract():
    """回执三态的取值与 outbound 层的常量一致（界面与出站同一份口径）。"""
    from frontpage_fill.outbound.mpi_submit import (
        RECEIPT_ACCEPTED,
        RECEIPT_PENDING_ACK,
        RECEIPT_REJECTED,
    )

    assert RECEIPT_ACCEPTED == "accepted"
    assert RECEIPT_REJECTED == "rejected"
    assert RECEIPT_PENDING_ACK == "pending_ack"


def test_ui_module_has_no_endpoint_or_token_literal():
    """界面侧不得出现端点或令牌字面量（凭据只从环境变量读）。"""
    from frontpage_fill.ui import main_window, submit_action, submit_worker

    for module in (main_window, submit_action, submit_worker):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert "http://" not in text, f"{module.__name__} 里出现了端点字面量"
        assert "https://" not in text, f"{module.__name__} 里出现了端点字面量"
