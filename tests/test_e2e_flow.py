"""端到端集成回归：病历包 → 候选 → 守门 → 确认 → 提交 → 回执 → 导出。

这一组用例把产品主干**一次跑通**，盯的是四件事：

1. **一条命令跑通全链** —— ``cli submit`` 从一份住院病历包进来到回执与三件套
   导出，退出码 0，产物齐（填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON +
   回执 JSON）；
2. **未确认栏位不进提交体** —— 只确认一栏就提交，链路拒发（退出码 8），
   **一次出站请求都不发**；全确认后，报文体里的栏位与已确认栏位**逐个相等**；
3. **同一把幂等键只落一份首页** —— 平台侧按键去重（协议级替身真的按
   ``Idempotency-Key`` 去重），产品侧幂等台账同键重投不再发第二次；
4. **守门违规在提交前被拦下** —— 硬违规一票否决，**未向平台出站**。

平台替身（``tests/mpi_stub.py``）是**测试替身层**：真 HTTP、真凭据头、真按键
去重。产品代码里没有它，走的是 ``CF_MPI_BASE_URL`` 指向的院内正式对接面。
"""

from __future__ import annotations

import csv
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from mpi_stub import STUB_APP_KEY, STUB_TOKEN, LocalPlatformStub  # noqa: E402

from frontpage_fill.cli import main as cli_main  # noqa: E402
from frontpage_fill.outbound.mpi_submit import MpiSubmitClient  # noqa: E402
from frontpage_fill.state.idempotency import IdempotencyKey  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CASE_PACK = PROJECT_ROOT / "tests" / "fixtures" / "case_pack_demo"
OPERATOR = "李编码员"

#: 这份病历包要确认的四个栏位（每一条都对应窗口里的一次确认）。
ALL_FIELDS = ("主要诊断", "其他诊断", "主要手术", "离院方式")


def _adopt_args(fields=ALL_FIELDS) -> list[str]:
    args: list[str] = []
    for field in fields:
        args.extend(["--adopt", field])
    return args


@pytest.fixture()
def stub():
    """本地病案平台替身（真 HTTP 服务；用完自动关）。"""
    server = LocalPlatformStub()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def env(stub, tmp_path, monkeypatch):
    """把出站对接面指到替身上（凭据仍走环境变量，代码里不写死端点）。"""
    monkeypatch.setenv("CF_MPI_BASE_URL", stub.base_url)
    monkeypatch.setenv("CF_MPI_TOKEN", STUB_TOKEN)
    monkeypatch.setenv("CF_MPI_APP_KEY", STUB_APP_KEY)
    monkeypatch.setenv("CF_MPI_TIMEOUT", "5")
    # 本机作业台账（幂等台账 / 绑定库）落在临时目录，不污染真实作业目录。
    monkeypatch.setenv("CF_HOME", str(tmp_path / "home"))
    return stub


def _violating_pack(tmp_path: Path) -> Path:
    """造一份**守门必拦**的病历包：离院方式=转院，但没填拟接收机构。

    R4（依据：医保结算清单字段规范 §3.4）：离院方式 ∈ {2,3} → 拟接收机构名称 ∧
    拟接收机构代码 非空。这里故意只改一处，其余照抄样例包 —— 让违规来自
    **现场数据本身**，而不是靠 mock 出来的规则结论。
    """
    target = tmp_path / "case_pack_violating"
    shutil.copytree(CASE_PACK, target)
    record = target / "出院记录.txt"
    raw = record.read_bytes()
    text = raw.decode("gb18030")
    assert "四、离院方式\n治愈\n" in text, "样例包的离院方式小节形态变了，先更新用例"
    text = text.replace("四、离院方式\n治愈\n", "四、离院方式\n转院\n", 1)
    record.write_bytes(text.encode("gb18030"))
    return target


# —— 1. 一条命令跑通全链 ——


def test_end_to_end_cli_submit_produces_bundle_and_receipt(env, tmp_path, capsys):
    """病历包 → 候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出。"""
    out = tmp_path / "out"
    code = cli_main(
        [
            "submit",
            "--case",
            str(CASE_PACK),
            "--out",
            str(out),
            "--operator",
            OPERATOR,
            *_adopt_args(),
        ]
    )
    assert code == 0, capsys.readouterr().out

    # 出站真的发了一次，平台落了一份首页。
    assert env.request_count == 1
    assert env.landed_count == 1

    # 回执落盘：回执号、住院号、提交版本、幂等键、整单态都对得上。
    receipt_files = list(out.glob("*回执.json"))
    assert len(receipt_files) == 1
    receipt = json.loads(receipt_files[0].read_text(encoding="utf-8"))
    assert receipt["inpatient_no"] == "住院号示例-001"
    assert receipt["case_no"] == "病案号示例-001"
    assert receipt["submit_version"] == 1
    assert receipt["idempotency_key"] == "住院号示例-001#1"
    assert receipt["order_state"] == "accepted"
    assert receipt["receipt"]["status"] == "accepted"
    assert receipt["receipt"]["receipt_no"]

    # 三件套齐：填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON。
    xlsx = list(out.glob("*填报表.xlsx"))
    audit = list(out.glob("*审计行.csv"))
    trace = list(out.glob("*轨迹.json"))
    assert len(xlsx) == 1 and xlsx[0].stat().st_size > 0
    assert len(audit) == 1 and audit[0].stat().st_size > 0
    assert len(trace) == 1 and json.loads(trace[0].read_text(encoding="utf-8"))

    # 审计行带确认人与确认时间（这份表是人工确认过的，不是候选态）。
    with audit[0].open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert {row["字段名"] for row in rows} == set(ALL_FIELDS)
    assert {row["确认人"] for row in rows} == {OPERATOR}
    assert all(row["确认时间"] for row in rows)
    assert all(row["动作"] == "采纳" for row in rows)


def test_extraction_keeps_evidence_for_every_candidate(env, tmp_path, capsys):
    """每条候选都带出处文书、原文句与字符区间（人工翻文书才找得到的那一句）。"""
    out = tmp_path / "out"
    code = cli_main(
        ["submit", "--case", str(CASE_PACK), "--out", str(out), "--operator", OPERATOR, *_adopt_args()]
    )
    assert code == 0

    rows = list(csv.DictReader((out / "frontpage-candidates.csv").open(encoding="utf-8-sig")))
    assert len(rows) >= 5
    # 取材走了文书要素抽取与结构化来源两条路（不同工具各出一路）。
    tools = {row["来源工具"] for row in rows}
    assert {"doc_extract", "structured_source"} <= tools, f"取材来源工具不齐：{tools}"
    # 出处文书不止一份（文书 + 结构化导出）。
    assert len({row["出处文书"] for row in rows if row["出处文书"]}) >= 2
    # 每条候选都指得到原文句与字符区间。
    assert all(row["原文句"] for row in rows)
    assert all(row["字符区间"] for row in rows)


def test_three_inbound_routes_run_the_same_main_path(env, tmp_path, monkeypatch, capsys):
    """三路取数形态（文件投递 / HIS 只读视图 / 报告接口）走的是同一条主干。

    - **文件投递**：完整跑通并提交成功（平台落一份首页）；
    - **HIS 只读视图**：同一份病例，换个来源照样跑通并提交（走**新提交版本**，
      因为内容与上一版不同 —— 同键配两版内容会被幂等闸门拦下，那是对的）；
    - **报告接口**：这一路只承载报告正文，单独跑**填不满首页**，守门 R2
      （主要诊断唯一）在提交前就把单子拦下 —— 不会推一份空表出去。
    """
    import conformance_support as cs

    # —— 第一路：文件投递 ——
    file_out = tmp_path / "out_file"
    code = cli_main(
        [
            "submit",
            "--case",
            str(CASE_PACK),
            "--out",
            str(file_out),
            "--operator",
            OPERATOR,
            *_adopt_args(),
        ]
    )
    assert code == 0, capsys.readouterr().out
    assert env.landed_count == 1

    # —— 第二路：HIS 只读视图（真 SQLite 视图库 + 只读凭据位）——
    his_db = cs.build_his_db(tmp_path / "his_view.db")
    monkeypatch.setenv("CF_HIS_DSN", cs.dsn_for(his_db))
    monkeypatch.setenv("CF_HIS_USER", "只读账号")
    monkeypatch.setenv("CF_HIS_PASSWORD", "只读口令")

    his_out = tmp_path / "out_his"
    code = cli_main(
        [
            "submit",
            "--source",
            "his",
            "--inpatient-no",
            cs.INPATIENT_NO,
            "--out",
            str(his_out),
            "--operator",
            OPERATOR,
            "--adopt",
            "主要诊断",
            "--adopt",
            "其他诊断",
            "--adopt",
            "主要手术",
            "--blank",
            "离院方式=HIS 只读视图未带出院医嘱，本栏留空并说明",
            "--submit-version",
            "2",
        ]
    )
    assert code == 0, capsys.readouterr().out
    assert env.landed_count == 2, "第二个提交版本是另一份首页，平台上应落两份"

    # 两路取到的**临床内容**一致（HIS 那一路的取值带 ICD 代码后缀）。
    file_rows = list(
        csv.DictReader((file_out / "frontpage-candidates.csv").open(encoding="utf-8-sig"))
    )
    his_rows = list(
        csv.DictReader((his_out / "frontpage-candidates.csv").open(encoding="utf-8-sig"))
    )
    file_primary = next(
        row["候选值"] for row in file_rows if row["字段名"] == "主要诊断" and row["状态"] == "filled"
    )
    his_primary = next(
        row["候选值"] for row in his_rows if row["字段名"] == "主要诊断" and row["状态"] == "filled"
    )
    assert file_primary.startswith("急性化脓性阑尾炎（穿孔性）")
    assert his_primary.startswith("急性化脓性阑尾炎（穿孔性）")

    # —— 第三路：报告接口（这一路单独填不满首页，守门先拦下）——
    server, _ = cs.start_report_server(cs.default_responder())
    try:
        monkeypatch.setenv("CF_REPORT_BASE_URL", cs.base_url_of(server))
        monkeypatch.setenv("CF_REPORT_TOKEN", cs.REPORT_TOKEN)
        monkeypatch.setenv("CF_REPORT_TIMEOUT", "5")
        report_out = tmp_path / "out_report"
        code = cli_main(
            [
                "run",
                "--source",
                "report",
                "--inpatient-no",
                cs.INPATIENT_NO,
                "--out",
                str(report_out),
            ]
        )
    finally:
        cs.stop_report_server(server)

    assert code == 7, "报告这一路没有主要诊断，守门该拦下"
    assert env.landed_count == 2, "被拦下的单子不得再落一份首页"
    report_guard = json.loads((report_out / "guard-report.json").read_text(encoding="utf-8"))
    assert any(item["rule_id"] == "R2" for item in report_guard["violations"])


# —— 2. 未确认栏位不进提交体 ——


def test_unconfirmed_field_blocks_submission_and_never_leaves_host(env, tmp_path, capsys):
    """只确认一栏就提交 → 拒发，一次出站请求都不发。"""
    out = tmp_path / "out"
    code = cli_main(
        [
            "submit",
            "--case",
            str(CASE_PACK),
            "--out",
            str(out),
            "--operator",
            OPERATOR,
            "--adopt",
            "主要诊断",
        ]
    )
    assert code == 8, capsys.readouterr().out
    assert env.request_count == 0, "未确认栏位时不得出站"
    assert env.landed_count == 0
    # 守门报告仍落盘（排障要看「为什么没提交」）。
    assert (out / "guard-report.json").exists()


def test_submission_body_contains_only_confirmed_fields(env, tmp_path, capsys):
    """全确认后，报文体里的栏位与已确认栏位逐个相等（不多不少）。"""
    out = tmp_path / "out"
    code = cli_main(
        ["submit", "--case", str(CASE_PACK), "--out", str(out), "--operator", OPERATOR, *_adopt_args()]
    )
    assert code == 0

    body = env.requests[0]["body"]
    names = [item["name"] for item in body["fields"]]
    assert sorted(names) == sorted(ALL_FIELDS)
    # 每一栏都带确认人（没确认过的栏位进不来，也就没有确认人）。
    assert all(item["confirmed_by"] == OPERATOR for item in body["fields"])
    assert all(item["confirmed_at"] for item in body["fields"])
    # 报文本身带数据集口径与幂等键。
    assert body["dataset"] == "住院病人调查表"
    assert body["idempotency_key"] == "住院号示例-001#1"
    assert body["hard_check"]["confirmed_count"] == len(ALL_FIELDS)


def test_failed_field_never_enters_submission_body(tmp_path, monkeypatch, capsys):
    """取材失败的栏位不进提交体（失败不是空值，不得按「-」蒙混）。"""
    from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate
    from frontpage_fill.errors import ExtractionError
    from frontpage_fill.models import Evidence, FieldCandidate, FieldStatus
    from frontpage_fill.outbound.mpi_submit import build_frontpage_payload

    gate = ConfirmationGate(operator=OPERATOR)
    gate.load(
        [
            FieldCandidate(
                field_name="主要诊断",
                value="急性化脓性阑尾炎（穿孔性）",
                status=FieldStatus.FILLED,
                evidence=Evidence(
                    doc_type="出院记录",
                    doc_id="出院记录.txt",
                    line_no=25,
                    char_start=472,
                    char_end=485,
                    quote="急性化脓性阑尾炎（穿孔性）",
                ),
                basis="domain/dictionaries/医保结算清单字段规范.md §3",
                confidence=0.95,
                source_tool="doc_extract",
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
    payload = build_frontpage_payload(
        gate, inpatient_no="住院号示例-001", submit_version=1, operator=OPERATOR
    )
    assert payload.field_names() == ["主要诊断"]
    assert "病理报告正文" not in payload.field_names()
    assert payload.hard_check["omitted_count"] == 1


def test_pending_fields_are_reported_not_guessed(env, tmp_path, capsys):
    """未确认栏位要被点名报出来，不是悄悄替人拍板。"""
    out = tmp_path / "out"
    code = cli_main(
        ["submit", "--case", str(CASE_PACK), "--out", str(out), "--operator", OPERATOR, "--adopt", "主要诊断"]
    )
    captured = capsys.readouterr()
    assert code == 8
    assert "未确认栏位" in captured.out
    assert "主要手术" in captured.out
    assert "离院方式" in captured.out


# —— 3. 同一把幂等键只落一份首页 ——


def test_same_idempotency_key_lands_only_one_frontpage(stub, monkeypatch):
    """产品真实出站客户端 + 同一把幂等键连发两次 → 平台只落一份首页。

    这是平台侧的去重语义：请求头里的 ``Idempotency-Key`` 相同，平台就只入库
    一份，重投返回首次回执。产品侧再叠一层幂等台账，两层都在。
    """
    monkeypatch.setenv("CF_MPI_BASE_URL", stub.base_url)
    monkeypatch.setenv("CF_MPI_TOKEN", STUB_TOKEN)
    monkeypatch.setenv("CF_MPI_APP_KEY", STUB_APP_KEY)
    monkeypatch.setenv("CF_MPI_TIMEOUT", "5")

    key = IdempotencyKey(inpatient_no="住院号示例-001", submit_version=1)
    body = {
        "dataset": "住院病人调查表",
        "dataset_version": "2016",
        "inpatient_no": "住院号示例-001",
        "case_no": "病案号示例-001",
        "submit_version": 1,
        "fields": [{"name": "主要诊断", "value": "急性化脓性阑尾炎（穿孔性）"}],
        "hard_check": {"confirmed_count": 1},
    }

    client = MpiSubmitClient()
    try:
        first = client.post(key, body)
        second = client.post(key, body)
    finally:
        client.close()

    assert stub.request_count == 2, "重投确实又发了一次请求"
    assert stub.landed_count == 1, "平台上只应落一份首页"
    assert first["receipt_no"] == second["receipt_no"]
    assert second["status"] == "accepted"


def test_same_key_replay_does_not_send_a_second_request(env, tmp_path, monkeypatch, capsys):
    """同一把键重投（产品幂等台账）→ 不再发第二次，回执取首次的。"""
    from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate
    from frontpage_fill.models import Evidence, FieldCandidate, FieldStatus, OrderState
    from frontpage_fill.outbound.mpi_submit import FrontpageSubmitService
    from frontpage_fill.state.idempotency import IdempotencyService, IdempotencyStore
    from frontpage_fill.state.order_state import OrderStateMachine

    gate = ConfirmationGate(operator=OPERATOR)
    gate.load(
        [
            FieldCandidate(
                field_name="主要诊断",
                value="急性化脓性阑尾炎（穿孔性）",
                status=FieldStatus.FILLED,
                evidence=Evidence(
                    doc_type="出院记录",
                    doc_id="出院记录.txt",
                    line_no=25,
                    char_start=472,
                    char_end=485,
                    quote="急性化脓性阑尾炎（穿孔性）",
                ),
                basis="domain/dictionaries/医保结算清单字段规范.md §3",
                confidence=0.95,
                source_tool="doc_extract",
            )
        ]
    )
    gate.confirm("主要诊断", ConfirmationChoice.ADOPT)

    machine = OrderStateMachine(inpatient_no="住院号示例-001")
    machine.transition(OrderState.EXTRACTING)
    machine.transition(OrderState.CANDIDATES_READY)
    machine.transition(OrderState.CONFIRMING)
    service = FrontpageSubmitService(
        idempotency=IdempotencyService(
            store=IdempotencyStore(db_path=tmp_path / "idem.sqlite3")
        ),
        order_machine=machine,
    )
    first = service.submit(gate, inpatient_no="住院号示例-001", submit_version=1, operator=OPERATOR)
    second = service.submit(gate, inpatient_no="住院号示例-001", submit_version=1, operator=OPERATOR)

    assert env.request_count == 1, "同键重投不得再发第二次请求"
    assert env.landed_count == 1
    assert first.receipt_no == second.receipt_no
    assert second.replayed is True


# —— 4. 守门违规在提交前被拦下 ——


def test_guard_violation_blocks_before_submission(env, tmp_path, capsys):
    """离院方式=转院却没填拟接收机构 → R4 硬违规，提交前拦下，不出站。"""
    out = tmp_path / "out"
    code = cli_main(
        [
            "submit",
            "--case",
            str(_violating_pack(tmp_path)),
            "--out",
            str(out),
            "--operator",
            OPERATOR,
            *_adopt_args(),
        ]
    )
    captured = capsys.readouterr()
    assert code == 7, captured.out
    assert env.request_count == 0, "守门硬违规时不得出站"
    assert env.landed_count == 0
    assert "R4" in captured.out

    # 守门报告落盘，且带依据（文件 + 条款），不是光一个错误码。
    report = json.loads((out / "guard-report.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    violations = report["violations"]
    assert any(item["rule_id"] == "R4" for item in violations)
    rule4 = next(item for item in violations if item["rule_id"] == "R4")
    assert rule4["basis"]["source_file"]
    assert rule4["basis"]["clause"]
    assert rule4["basis"]["quote"]


def test_violating_pack_is_only_violated_on_the_discharge_rule(env, tmp_path):
    """违规只来自那一处现场数据，不是把整包判成不合规。"""
    out = tmp_path / "out"
    cli_main(
        [
            "submit",
            "--case",
            str(_violating_pack(tmp_path)),
            "--out",
            str(out),
            "--operator",
            OPERATOR,
            *_adopt_args(),
        ]
    )
    report = json.loads((out / "guard-report.json").read_text(encoding="utf-8"))
    assert [item["rule_id"] for item in report["violations"]] == ["R4"]
