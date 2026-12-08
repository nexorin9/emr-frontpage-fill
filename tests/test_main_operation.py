"""主要手术的选择与排序（国卫办医发〔2016〕24号 第二十二条）。

模型这一段走**真实本地 HTTP 服务**（``127.0.0.1`` 随机端口上的
``ThreadingHTTPServer``）+ 真实 ``ModelGateway``：抓的是真的发出去的那份
OpenAI-compatible 请求，回的也是真的结构化响应 —— 不是内存替身。

锁住七条不变量：

1. **主手术置首行 + 与主要诊断有对应关系**：主手术排在手术及操作栏首位，
   且与主要诊断落在同一部位（依据 第二十二条）；
2. **规则判定逐条给依据**：每条判定带文件 + 文号 + 条款，判不了就说判不了；
3. **不静默通过**：规则不满足时仍给候选，但标注「不满足」并标须人工裁定；
4. **无手术记录 → absent 不臆造**：本次没做手术，主手术留空（按 ``-`` 填）；
5. **手术日期缺失 → 该栏 failed**：不是 absent，也不静默留空；
6. **模型排序必须���来源手术项的排列**：漏项 / 编造整份拒收，不做「尽力而为」；
7. **锚点可回放**：每条候选都能回放到来源那一句。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.agent.registry import build_default_registry
from frontpage_fill.errors import ErrorCode
from frontpage_fill.gateway import GatewayConfig, ModelGateway
from frontpage_fill.models import (
    CasePackage,
    Document,
    FieldStatus,
    StructuredTable,
)
from frontpage_fill.tools.main_operation import (
    VERDICT_FAIL,
    VERDICT_OK,
    VERDICT_UNKNOWN,
    MainOperationTool,
    correspondence,
    order_operations,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"

#: 出院记录里手术操作节的锚点（与任务 1 / 13 / 22 的产物一致）。
OPERATION_QUOTE = "腹腔镜下阑尾切除术"


# —— 真实本地 HTTP 服务（OpenAI-compatible 回包）——


class _ChatHandler(BaseHTTPRequestHandler):
    """把请求转交给测试里给的 responder，并记录收到的请求体。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        self.server.captured.append(  # type: ignore[attr-defined]
            {"path": self.path, "body": json.loads(raw)}
        )
        status, payload = self.server.responder(len(self.server.captured))  # type: ignore[attr-defined]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # noqa: D102 - 静音访问日志
        return


Responder = Callable[[int], "tuple[int, dict[str, Any]]"]


@pytest.fixture()
def start_server():
    """起一个真实本地 HTTP 服务；用完自动关。"""
    started: list[tuple[ThreadingHTTPServer, threading.Thread]] = []

    def _start(responder: Responder) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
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


def chat_reply(content: dict[str, Any], *, request_id: str = "srv-1") -> dict[str, Any]:
    """OpenAI-compatible 对话补全回包（``content`` 是结构化输出的 JSON 字符串）。"""
    return {
        "id": request_id,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps(content, ensure_ascii=False),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def make_gateway(server: ThreadingHTTPServer) -> ModelGateway:
    """指向本地服务的真实模型网关（绕开系统代理，避免被环境变量带偏）。"""
    host, port = server.server_address[0], server.server_address[1]
    config = GatewayConfig(
        base_url=f"http://{host}:{port}/v1",
        api_key="test-key",
        model="test-model",
        timeout=5.0,
    )
    return ModelGateway(config, transport=httpx.HTTPTransport(trust_env=False))


def order_reply(*items: tuple[str, str]) -> dict[str, Any]:
    """模型回包：手术及操作栏的填写顺序（名称 + 理由）。"""
    return {
        "operations": [{"name": name, "reason": reason} for name, reason in items],
        "note": "",
    }


# —— 病历包构造 ——


def make_table(name: str, columns: list[str], rows: list[dict]) -> StructuredTable:
    """造一张结构化来源表（行号写进 __meta__，与文件投递适配器同形）。"""
    table = StructuredTable(
        name=name,
        doc_id=f"{name}.xlsx",
        columns=list(columns),
        rows=[dict(row) for row in rows],
        status="filled",
    )
    for index, row in enumerate(table.rows):
        row.setdefault(
            "__meta__",
            {"table_name": name, "doc_id": table.doc_id, "row_no": index + 1},
        )
    return table


def discharge_record(lines: list[str], *, doc_id: str = "出院记录.txt") -> Document:
    """出院记录（文书来源）—— 真实形态：分节 + 空行。"""
    return Document(
        doc_type="出院记录",
        doc_id=doc_id,
        text="\n".join(lines) + "\n",
        encoding="utf-8",
    )


def make_package(
    operations: list[dict],
    *,
    diagnosis: str = "急性化脓性阑尾炎（穿孔性）",
    diagnosis_code: str = "K35.9",
    document: Optional[Document] = None,
    with_diagnosis: bool = True,
) -> CasePackage:
    """造一份住院病历包（结构化导出表 + 可选文书）。

    ``operations`` 每项是手术操作表的行：手术名称 / 手术代码 / 手术日期 / 主要标识。
    """
    columns = ["住院号", "诊断类型", "诊断名称", "诊断代码", "手术名称", "手术代码", "手术日期", "主要标识"]
    rows: list[dict] = []
    if with_diagnosis:
        rows.append(
            {
                "住院号": "住院号示例-001",
                "诊断类型": "主要诊断",
                "诊断名称": diagnosis,
                "诊断代码": diagnosis_code,
            }
        )
    for item in operations:
        rows.append({"住院号": "住院号示例-001", **item})
    table = make_table("住院病案首页（结构化导出）", columns, rows)
    package = CasePackage(
        inpatient_no="住院号示例-001",
        case_no="病案号示例-001",
        tables=[table],
        documents=[document] if document is not None else [],
    )
    return package


@pytest.fixture()
def package():
    """真实形态病历包（文件投递适配器读出来的）。"""
    return load_case_pack(FIXTURE_DIR)


# —— 1. 主手术置首行 + 与主要诊断有对应关系 ——


def test_main_operation_is_first_row_and_corresponds_to_primary_diagnosis(package):
    """主手术排在首位，且与主要诊断落在同一部位。"""
    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    main = result.payload[0]
    assert main.field_name == "主要手术"
    assert main.value == "腹腔镜下阑尾切除术（47.07）"
    # 主手术置首行
    assert result.metadata["filled_order"][0]["name"] == OPERATION_QUOTE
    # 与主要诊断有对应关系（阑尾）
    rule = _rule(result, "R-B")
    assert rule["verdict"] == VERDICT_OK
    assert "阑尾" in rule["reason"]
    # 规则判定带依据（文件 + 文号 + 条款）
    assert "国卫办医发〔2016〕24号" in rule["basis"]
    assert "第二十二条" in rule["basis"]


def test_main_operation_rule_checks_all_carry_basis(package):
    """每条规则判定都带依据，不留「凭经验」的空判定。"""
    result = MainOperationTool().invoke({}, package)

    checks = result.metadata["rule_checks"]
    assert len(checks) >= 3
    for check in checks:
        assert check["basis"], "规则判定必须带依据"
        assert check["verdict"] in {VERDICT_OK, VERDICT_FAIL, VERDICT_UNKNOWN}
        assert check["reason"]


def test_main_operation_candidate_anchor_replays(package):
    """候选的出处锚点可回放（切出来就是来源里那一格 / 那一行）。"""
    result = MainOperationTool().invoke({}, package)

    candidate = result.payload[0]
    assert candidate.evidence is not None
    assert candidate.evidence.quote == OPERATION_QUOTE
    table = package.table_by_name("住院病案首页（结构化导出）")
    assert table is not None
    # 锚点的行号是导出表里的原始行号（脏行被跳过后与行下标不再相等）
    row = next(
        row
        for row in table.rows
        if int((row.get("__meta__") or {}).get("row_no") or 0) == candidate.evidence.line_no
    )
    assert row["手术名称"] == candidate.evidence.quote


def test_document_operation_anchor_replays_to_source_text():
    """文书来源的手术条目锚点可回放到原文句（doc.text[起:止] == 原文句）。"""
    document = discharge_record(
        [
            "住院病案·出院记录",
            "",
            "三、出院诊断",
            "1. 急性化脓性阑尾炎（穿孔性）",
            "",
            "五、手术操作",
            "剖腹探查术   2026-03-02",
            "腹腔镜下阑尾切除术   2026-03-03",
            "",
        ]
    )
    package = make_package([], document=document)

    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    candidate = result.payload[0]
    assert candidate.evidence is not None
    assert document.text[candidate.evidence.char_start : candidate.evidence.char_end] == (
        candidate.evidence.quote
    )
    assert candidate.evidence.line_no == 7


# —— 2. 无手术记录 → absent，不臆造 ——


def test_no_operation_record_leaves_main_operation_absent():
    """本次没做手术 → 主手术留空（absent），不臆造。"""
    package = make_package(
        [],
        document=discharge_record(
            [
                "住院病案·出院记录",
                "",
                "三、出院诊断",
                "1. 急性化脓性阑尾炎（穿孔性）",
                "",
                "四、离院方式",
                "治愈",
            ]
        ),
    )

    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.ABSENT
    assert result.payload == []
    assert "没有手术" in result.metadata["reason"]
    assert "不臆造" in result.metadata["reason"]


def test_operation_source_failure_is_failed_not_absent():
    """手术来源整源失败（字段改名）→ failed，不当成「没有手术」。"""
    package = make_package([{"手术名称": "腹腔镜下阑尾切除术", "主要标识": "1"}])
    # 把手术名称列改掉 → 手术操作来源缺列
    table = package.tables[0]
    table.columns = [c for c in table.columns if c != "手术名称"]
    table.rows = [
        {k: v for k, v in row.items() if k != "手术名称"} for row in table.rows
    ]

    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.COLUMN_MISSING.value
    assert "读不动的来源不是" in result.metadata["reason"]


def test_undecidable_without_model_or_document_fails_explicitly():
    """来源没标主要项、模型也不可达、文书也没有 → 判不了（failed），不猜。"""
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-03"},
        ]
    )

    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.MAIN_OPERATION_UNDECIDABLE.value
    assert result.payload == []
    assert "不臆造" in result.metadata["reason"]


# —— 3. 手术日期缺失 → 该栏 failed ——


def test_missing_operation_date_fails_the_date_field():
    """主手术有名字却没日期 → 手术日期栏落 failed（不是 absent，也不静默留空）。"""
    package = make_package(
        [{"手术名称": "腹腔镜下阑尾切除术", "手术代码": "47.07", "主要标识": "1"}]
    )

    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    date_candidates = [c for c in result.payload if c.field_name == "手术日期"]
    assert len(date_candidates) == 1
    assert date_candidates[0].status is FieldStatus.FAILED
    assert date_candidates[0].value is None
    assert "手术日期缺失" in date_candidates[0].note
    assert result.metadata["date_field_status"] == "failed"


def test_operation_date_taken_from_document_when_table_has_none():
    """结构化表没写日期、文书写了 → 日期取文书的（跨来源互补，不是各算一条）。"""
    document = discharge_record(
        [
            "住院病案·出院记录",
            "",
            "三、出院诊断",
            "1. 急性化脓性阑尾炎（穿孔性）",
            "",
            "五、手术操作",
            "腹腔镜下阑尾切除术   2026-03-03",
        ]
    )
    package = make_package(
        [{"手术名称": "腹腔镜下阑尾切除术", "手术代码": "47.07", "主要标识": "1"}],
        document=document,
    )

    result = MainOperationTool().invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    date_candidates = [c for c in result.payload if c.field_name == "手术日期"]
    assert date_candidates[0].status is FieldStatus.FILLED
    assert date_candidates[0].value == "2026-03-03"
    # 同一条手术在两处来源各算一条会数重 —— 合并后只有一条
    assert len(result.metadata["operations"]) == 1
    assert result.metadata["operations"][0]["corroborating"] == ["出院记录.txt"]


# —— 4. 规则不满足 → 给候选 + 说明，不静默通过 ——


def test_main_operation_not_in_first_row_is_flagged():
    """来源把主手术标在第 2 行 → 规则不满足，候选照给但标须人工裁定。"""
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {
                "手术名称": "腹腔镜下阑尾切除术",
                "手术日期": "2026-03-03",
                "主要标识": "1",
            },
        ]
    )

    result = MainOperationTool().invoke({}, package)

    rule = _rule(result, "R-A 主手术在首行")
    assert rule["verdict"] == VERDICT_FAIL
    assert "第 2 行" in rule["reason"]
    # 候选照给（值与出处不动），但标了须人工裁定
    candidate = result.payload[0]
    assert candidate.field_name == "主要手术"
    assert candidate.value == "腹腔镜下阑尾切除术"
    assert candidate.needs_adjudication is True


def test_main_operation_not_matching_diagnosis_is_flagged():
    """主手术与主要诊断不是同一部位 → 规则不满足，标须人工裁定。"""
    package = make_package(
        [
            {
                "手术名称": "腹腔镜下胆囊切除术",
                "手术代码": "51.23",
                "手术日期": "2026-03-03",
                "主要标识": "1",
            }
        ]
    )

    result = MainOperationTool().invoke({}, package)

    rule = _rule(result, "R-B")
    assert rule["verdict"] == VERDICT_FAIL
    assert "不是同一部位" in rule["reason"]
    assert result.payload[0].needs_adjudication is True


def test_supportive_operation_is_indeterminate_not_mismatch():
    """探查一类的支持性手术 → 判不了，不硬凑「不对应」。"""
    package = make_package(
        [
            {
                "手术名称": "剖腹探查术",
                "手术日期": "2026-03-02",
                "主要标识": "1",
            }
        ]
    )

    result = MainOperationTool().invoke({}, package)

    rule = _rule(result, "R-B")
    assert rule["verdict"] == VERDICT_UNKNOWN
    assert "支持性操作" in rule["reason"]
    # 判不了不是「不对应」→ 不因此标须人工裁定
    assert result.payload[0].needs_adjudication is False


def test_correspondence_is_three_valued():
    """部位对应关系判定本身是三值的（纯函数，可单测）。"""
    assert correspondence("腹腔镜下阑尾切除术", "急性化脓性阑尾炎（穿孔性）")[0] == VERDICT_OK
    assert correspondence("腹腔镜下胆囊切除术", "急性化脓性阑尾炎（穿孔性）")[0] == VERDICT_FAIL
    assert correspondence("剖腹探查术", "急性化脓性阑尾炎（穿孔性）")[0] == VERDICT_UNKNOWN
    # 诊断里没有部位词 → 判不了
    assert correspondence("腹腔镜下阑尾切除术", "高血压 3 级（极高危）")[0] == VERDICT_UNKNOWN


# —— 5. 排序：手术及操作按时间先后 ——


def test_operations_are_collected_in_surgery_date_order():
    """采集到的手术清单按手术日期先后排列（缺日期的排在后面）。"""
    package = make_package(
        [
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-05", "主要标识": "1"},
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {"手术名称": "腹腔冲洗引流术", "手术日期": "2026-03-03"},
        ]
    )

    result = MainOperationTool().invoke({}, package)

    names = [item["name"] for item in result.metadata["operations"]]
    assert names == ["剖腹探查术", "腹腔冲洗引流术", "腹腔镜下阑尾切除术"]


def test_operation_without_date_sorts_last():
    """没写日期的手术排在最后（不是「日期为零」）。"""
    items = order_operations(
        [
            _item("甲", date="2026-03-02"),
            _item("乙", date=""),
            _item("丙", date="2026-03-01"),
        ]
    )
    assert [item.name for item in items] == ["丙", "甲", "乙"]


# —— 6. 模型路径：排序必须是来源手术项的排列 ——


def test_model_order_is_used_when_source_does_not_flag_main_operation(start_server):
    """来源没标主要项 → 问模型；模型给的排序被采用，主手术落在首位。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                order_reply(
                    ("腹腔镜下阑尾切除术", "与主要诊断急性化脓性阑尾炎对应，本次为选择性手术"),
                    ("剖腹探查术", "入院当日先行探查，时间在前"),
                )
            ),
        )
    )
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-03"},
        ]
    )

    result = MainOperationTool(gateway=make_gateway(server)).invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["selection_source"] == "模型排序"
    assert result.metadata["filled_order"][0]["name"] == "腹腔镜下阑尾切除术"
    assert result.metadata["selection_reason"]
    # 请求体带的是来源手术清单与主要诊断，不是「答案」
    body = server.captured[0]["body"]
    content = body["messages"][-1]["content"]
    assert "剖腹探查术" in content
    assert "急性化脓性阑尾炎" in content
    assert body["response_format"]["type"] == "json_schema"


def test_model_order_that_omits_or_invents_operations_is_rejected(start_server):
    """模型漏项 / 编造 → 整份拒收，不做「尽力而为」的修补。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                order_reply(
                    ("腹腔镜下阑尾切除术", "主手术"),
                    ("全麻下剖腹探查术", "来源里没有这台手术"),
                )
            ),
        )
    )
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-03"},
        ],
        document=discharge_record(
            [
                "住院病案·出院记录",
                "",
                "五、手术操作",
                "剖腹探查术   2026-03-02",
                "腹腔镜下阑尾切除术   2026-03-03",
            ]
        ),
    )

    result = MainOperationTool(gateway=make_gateway(server)).invoke({}, package)

    # 拒收后退回确定性路径（文书首行），并标降级待人工确认
    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["selection_source"] == "文书首行"
    assert result.metadata["degraded"] is True
    assert result.metadata["uncertain"] is True
    # 退回路径也标了「须人工确认」
    assert "待人工确认" in result.payload[0].note


def test_model_order_not_by_date_is_flagged_by_rule(start_server):
    """模型把其余手术排成非时间先后 → 规则判不满足，标须人工裁定。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                order_reply(
                    ("腹腔镜下阑尾切除术", "主手术"),
                    ("腹腔冲洗引流术", "术后冲洗"),
                    ("剖腹探查术", "入院当日探查"),
                )
            ),
        )
    )
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {"手术名称": "腹腔冲洗引流术", "手术日期": "2026-03-03"},
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-05"},
        ]
    )

    result = MainOperationTool(gateway=make_gateway(server)).invoke({}, package)

    rule = _rule(result, "R-A 其余手术按时间先后排序")
    assert rule["verdict"] == VERDICT_FAIL
    assert result.payload[0].needs_adjudication is True


def test_model_unreachable_falls_back_to_document_first_line(start_server):
    """模型不可达 → 退回文书首行（标降级、待人工确认），不静默猜。"""
    server = start_server(lambda n: (500, {"error": "upstream boom"}))
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02"},
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-03"},
        ],
        document=discharge_record(
            [
                "住院病案·出院记录",
                "",
                "五、手术操作",
                "剖腹探查术   2026-03-02",
                "腹腔镜下阑尾切除术   2026-03-03",
            ]
        ),
    )

    result = MainOperationTool(gateway=make_gateway(server)).invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    assert result.metadata["degraded"] is True
    assert result.metadata["selection_source"] == "文书首行"
    assert "模型不可达" in result.payload[0].note


def test_double_flagged_main_operations_are_reported_as_conflict():
    """来源把两条手术都标成主要项 → 两份取值并列交人工，不自动择一。"""
    package = make_package(
        [
            {"手术名称": "剖腹探查术", "手术日期": "2026-03-02", "主要标识": "1"},
            {"手术名称": "腹腔镜下阑尾切除术", "手术日期": "2026-03-03", "主要标识": "1"},
        ]
    )

    result = MainOperationTool().invoke({}, package)

    conflicts = result.metadata["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "来源主要标识自相矛盾"
    assert len(conflicts[0]["values"]) == 2
    # 两份取值并列 → 不自动择一：判不出主手术，落 failed 并把冲突摆出来
    assert result.analysis_status is FieldStatus.FAILED
    assert result.payload == []
    assert "须人工裁定" in result.metadata["reason"]


# —— 7. 工具注册与 CLI 端到端 ——


def test_tool_is_registered_in_default_registry():
    registry = build_default_registry()
    assert "main_operation" in registry.visible_names()
    # 登记不实例化（惰性工厂）
    assert registry.instantiated_count == 0


def test_cli_main_operation_writes_candidates_and_rule_report(tmp_path, package):
    """CLI 端到端：候选 CSV + 排序 / 规则判定 JSON 落盘。"""
    from frontpage_fill.cli import main as cli_main

    out_dir = tmp_path / "out"
    code = cli_main(
        ["main-operation", "--case", str(FIXTURE_DIR), "--out", str(out_dir)]
    )

    assert code == 0
    csv_path = out_dir / "main-operation-candidates.csv"
    json_path = out_dir / "main-operation-order.json"
    assert csv_path.exists()
    assert json_path.exists()
    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["main_operation"]["name"] == OPERATION_QUOTE
    assert report["filled_order"][0]["name"] == OPERATION_QUOTE
    assert report["rule_checks"]
    assert report["auto_selected"] is False
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "主要手术" in text
    assert OPERATION_QUOTE in text


# —— 内部工具 ——


def _rule(result, prefix: str) -> dict[str, Any]:
    """按规则名取一条判定。"""
    for check in result.metadata["rule_checks"]:
        if check["rule"].startswith(prefix):
            return check
    raise AssertionError(f"没有名为「{prefix}」的规则判定")


def _item(name: str, *, date: str = "") -> Any:
    """造一条手术条目（给纯函数排序用）。"""
    from frontpage_fill.tools.main_operation import OperationItem

    return OperationItem(name=name, date=date)
