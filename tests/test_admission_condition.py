"""入院病情标志：取值域受约束、判定标「经验推断」、不自动置值。

模型这一段走**真实本地 HTTP 服务**（``127.0.0.1`` 随机端口上的
``ThreadingHTTPServer``）+ 真实 ``ModelGateway``：抓的是真的发出去的那份
OpenAI-compatible 请求，回的也是真的结构化响应 —— 不是内存替身。

锁住六条不变量：

1. **取值域只允许四取值**（无 / 有 / 入院前已有 / 非本次入院）：域外取值一律
   拒收并逐条留痕，不静默塞进候选池；
2. **逐条诊断判定**：字段名带诊断名，不同诊断的候选互不覆盖；
3. **每条候选带理由 + 出处 + 「经验推断」标注**，且锚点可回放
   （``doc.text[char_start:char_end] == quote``）；
4. **不自动置值**：未确认前这一栏不进提交体；
5. **降级不选值**：模型不可达 / 结构化校验失败 / 锚点漂移 → 该栏落 ``failed``，
   原文片段与出处位置照给，状态不被误推进；
6. **来源已填取值只作基线**：一致就提示一致，不一致就并列两值待人工裁定，
   来源取值本身落在四取值域外时显式记为取值域违规。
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
from frontpage_fill.confirm import ConfirmationChoice, ConfirmationGate
from frontpage_fill.errors import ErrorCode
from frontpage_fill.gateway import GatewayConfig, ModelGateway
from frontpage_fill.models import CasePackage, FieldStatus
from frontpage_fill.state.pending import PendingList
from frontpage_fill.tools.admission_condition import (
    ADMISSION_CONDITION_VALUES,
    BASIS_KIND_INFERRED,
    FIELD_NAME,
    AdmissionConditionTool,
    collect_admission_narrative,
    field_name_for,
    normalize_admission_condition,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"

#: 出院记录里「既往高血压病史 3 年……」那一句的锚点（绝对字符位，锁死小节切分口径）。
PRE_EXISTING_QUOTE = "既往高血压病史 3 年，长期口服苯磺酸氨氯地平片，"
PRE_EXISTING_CHAR_START = 237
PRE_EXISTING_CHAR_END = 262
PRE_EXISTING_LINE = 15

#: 出院记录里「患者因急性化脓性阑尾炎急腹症入院。」那一句的锚点。
PRESENT_QUOTE = "患者因急性化脓性阑尾炎急腹症入院。"
PRESENT_CHAR_START = 138
PRESENT_CHAR_END = 155
PRESENT_LINE = 13

#: 三条出院诊断（与 fixture 的结构化导出表一致）。
PRIMARY_DIAGNOSIS = "急性化脓性阑尾炎（穿孔性）"
OTHER_DIAGNOSIS = "急性化脓性腹膜炎"
COMORBIDITY_DIAGNOSIS = "高血压 3 级（极高危）"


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


def flag_payload(diagnosis: str, value: str, **overrides: Any) -> dict[str, Any]:
    """一条入院病情标志候选（可覆盖任一字段，用来做负例）。"""
    payload = {
        "diagnosis": diagnosis,
        "value": value,
        "reason": "入院情况小节写明「既往高血压病史 3 年」，为入院前就有的基础疾病",
        "source_doc": "出院记录.txt",
        "quote": PRE_EXISTING_QUOTE,
        "line_no": PRE_EXISTING_LINE,
        "char_start": PRE_EXISTING_CHAR_START,
        "char_end": PRE_EXISTING_CHAR_END,
        "confidence": 0.82,
    }
    payload.update(overrides)
    return payload


def three_flags() -> list[dict[str, Any]]:
    """三条诊断各一条候选（与 fixture 的出院诊断一致）。"""
    return [
        flag_payload(
            PRIMARY_DIAGNOSIS,
            "有",
            reason="入院情况写明「患者因急性化脓性阑尾炎急腹症入院」，为本次入院的病",
            quote=PRESENT_QUOTE,
            line_no=PRESENT_LINE,
            char_start=PRESENT_CHAR_START,
            char_end=PRESENT_CHAR_END,
        ),
        flag_payload(
            OTHER_DIAGNOSIS,
            "有",
            reason="入院情况写明「患者因急性化脓性阑尾炎急腹症入院」，腹膜炎为本次住院期间出现",
            quote=PRESENT_QUOTE,
            line_no=PRESENT_LINE,
            char_start=PRESENT_CHAR_START,
            char_end=PRESENT_CHAR_END,
        ),
        flag_payload(
            COMORBIDITY_DIAGNOSIS,
            "入院前已有",
            reason="入院情况写明「既往高血压病史 3 年」，为入院前就有的基础疾病",
        ),
    ]


@pytest.fixture()
def package():
    return load_case_pack(FIXTURE_DIR)


@pytest.fixture()
def pending(tmp_path: Path) -> PendingList:
    return PendingList(path=tmp_path / "pending-confirmations.json")


# —— 1. 取值域只允许四取值 ——


def test_value_domain_is_exactly_four_values():
    """入院病情标志的取值域固定四档（顺序即首页填报顺序）。"""
    assert ADMISSION_CONDITION_VALUES == ("无", "有", "入院前已有", "非本次入院")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("无", "无"),
        ("有", "有"),
        ("入院前已有", "入院前已有"),
        ("非本次入院", "非本次入院"),
        ("  有  ", "有"),
        ("入院前已有。", "入院前已有"),
        ("非本次入院；", "非本次入院"),
        # 语义等价的写法归一到同一档
        ("入院前已存在", "入院前已有"),
        ("非本次入院原因", "非本次入院"),
    ],
)
def test_normalize_accepts_only_domain_values_and_equivalents(raw: str, expected: str):
    """域内取值与等价写法能归一；域外取值一律归一失败（不猜）。"""
    assert normalize_admission_condition(raw) == expected


@pytest.mark.parametrize("raw", ["是", "否", "1", "2", "有（本院）", "有（本次入院）", "入院前", "", None])
def test_normalize_rejects_out_of_domain_values(raw: Any):
    """域外取值不归一 —— 尤其「有（本院）」这种近似写法不做同义猜测。"""
    assert normalize_admission_condition(raw) is None


def test_out_of_domain_model_value_is_rejected_not_silently_accepted(start_server, package, pending):
    """模型给出域外取值 → 拒收并逐条留痕，不进候选池。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply({"flags": [flag_payload(COMORBIDITY_DIAGNOSIS, "是")], "note": ""}),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.ADMISSION_CONDITION_NO_CANDIDATE.value
    rejected = result.metadata["rejected_candidates"]
    assert len(rejected) == 1
    assert rejected[0]["value"] == "是"
    assert "取值不在四取值域内" in rejected[0]["reason"]
    # 域外取值没被塞进候选池
    assert result.payload == []
    assert pending.items == []


def test_equivalent_wording_is_normalized_into_the_domain(start_server, package, pending):
    """语义等价的写法归一到取值域内的档位（候选值必是四取值之一）。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                {"flags": [flag_payload(COMORBIDITY_DIAGNOSIS, "入院前已存在")], "note": ""}
            ),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    assert result.payload[0].value == "入院前已有"
    assert result.payload[0].value in ADMISSION_CONDITION_VALUES


def test_value_domain_travels_with_the_request_schema(start_server, package, pending):
    """取值域随结构化输出 schema 下发（协议层也带着这四档）。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    tool.invoke({}, package)

    body = server.captured[0]["body"]
    schema = body["response_format"]["json_schema"]["schema"]
    # 条目 schema 走 $ref → $defs（pydantic 的标准形状）
    item_schema = schema["properties"]["flags"]["items"]
    if "$ref" in item_schema:
        item_schema = schema["$defs"][item_schema["$ref"].split("/")[-1]]
    description = item_schema["properties"]["value"]["description"]
    assert body["response_format"]["type"] == "json_schema"
    for value in ADMISSION_CONDITION_VALUES:
        assert value in description
    # 请求体里带的是诊断清单与入院情况原文，且提示词不暗示取哪一档
    content = body["messages"][-1]["content"]
    assert PRIMARY_DIAGNOSIS in content
    assert "既往高血压病史" in content


# —— 2. 逐条诊断判定 ——


def test_each_diagnosis_gets_its_own_field_and_candidate(start_server, package, pending):
    """逐条诊断给候选，字段名带诊断名（首页这一栏是每个诊断一行）。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    names = [candidate.field_name for candidate in result.payload]
    assert names == [
        field_name_for(PRIMARY_DIAGNOSIS),
        field_name_for(OTHER_DIAGNOSIS),
        field_name_for(COMORBIDITY_DIAGNOSIS),
    ]
    values = {candidate.field_name: candidate.value for candidate in result.payload}
    assert values[field_name_for(PRIMARY_DIAGNOSIS)] == "有"
    assert values[field_name_for(COMORBIDITY_DIAGNOSIS)] == "入院前已有"
    assert result.metadata["value_domain"] == list(ADMISSION_CONDITION_VALUES)


def test_same_value_on_two_diagnoses_does_not_collapse_in_pending_list(start_server, package, pending):
    """两条诊断取同一档位时，清单里仍是两条（条目标识按「字段名|取值」算）。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    tool.invoke({}, package)

    items = pending.for_field(field_name_for(PRIMARY_DIAGNOSIS))
    assert len(items) == 1
    assert len(pending.for_field(field_name_for(OTHER_DIAGNOSIS))) == 1
    assert len(pending.items) == 3


def test_candidate_for_unknown_diagnosis_is_rejected(start_server, package, pending):
    """模型凭空收一条不存在的诊断 → 拒收，不进候选池。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply({"flags": [flag_payload("肺栓塞", "有")], "note": ""}),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert "不在本包的出院诊断清单里" in result.metadata["rejected_candidates"][0]["reason"]


# —— 3. 每条候选带理由 + 出处 + 「经验推断」标注 ——


def test_candidates_carry_reason_evidence_and_inferred_basis(start_server, package, pending):
    """每条候选都有理由、出处（可回放）与「经验推断」标注。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    candidate = result.payload[0]
    assert "理由" in candidate.note
    assert "依据类型：经验推断" in candidate.note
    assert candidate.basis_kind == BASIS_KIND_INFERRED == "经验推断"
    assert result.metadata["basis_kind"] == "经验推断"
    # 依据写明「缺哪一条」：判定算子缺失
    assert "判定算子" in candidate.basis
    assert "国卫办医发〔2016〕24号" in candidate.basis
    # 出处：文书 + 原文句 + 行号 + 字符区间，且锚点可回放
    assert candidate.evidence is not None
    assert candidate.evidence.doc_type == "出院记录"
    assert candidate.evidence.quote == PRESENT_QUOTE
    assert candidate.evidence.line_no == PRESENT_LINE
    document = package.document_by_type("出院记录")
    assert document is not None
    assert (
        document.text[candidate.evidence.char_start : candidate.evidence.char_end] == PRESENT_QUOTE
    )


def test_pending_items_are_marked_inferred_and_land_on_disk(start_server, package, tmp_path):
    """候选进待确认清单并落盘，条目标「经验推断」、带理由与出处。"""
    pending_path = tmp_path / "pending-confirmations.json"
    pending = PendingList(path=pending_path)
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert pending_path.exists()
    data = json.loads(pending_path.read_text(encoding="utf-8"))
    assert len(data["items"]) == 3
    item = next(
        entry for entry in data["items"] if entry["field_name"] == field_name_for(COMORBIDITY_DIAGNOSIS)
    )
    assert item["value"] == "入院前已有"
    assert item["basis_kind"] == "经验推断"
    assert item["reason"]
    assert item["source_doc"] == "出院记录"
    assert item["quote"] == PRE_EXISTING_QUOTE
    assert result.metadata["pending_path"] == str(pending_path)


def test_candidate_without_reason_is_rejected(start_server, package, pending):
    """没理由的候选不进候选池（无理由 = 模型没读原文的痕迹）。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                {"flags": [flag_payload(COMORBIDITY_DIAGNOSIS, "入院前已有", reason="")], "note": ""}
            ),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert "没有理由" in result.metadata["rejected_candidates"][0]["reason"]


# —— 4. 不自动置值：未确认不进提交体 ——


def test_unconfirmed_field_stays_out_of_submission_body(start_server, package, pending):
    """候选只是候选：未确认前这一栏不进提交体。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    gate = ConfirmationGate(operator="李编码员")
    gate.load(result.payload)

    body = gate.submission_body()
    assert body == []
    assert field_name_for(PRIMARY_DIAGNOSIS) in gate.pending_fields()
    assert field_name_for(PRIMARY_DIAGNOSIS) not in gate.confirmed_fields()


def test_confirmed_field_enters_submission_body_with_the_domain_value(start_server, package, pending):
    """人工确认后才进提交体，值落在四取值域内。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    gate = ConfirmationGate(operator="李编码员")
    gate.load(result.payload)
    gate.confirm(field_name_for(COMORBIDITY_DIAGNOSIS), ConfirmationChoice.ADOPT)

    body = gate.submission_body()
    assert len(body) == 1
    assert body[0]["字段名"] == field_name_for(COMORBIDITY_DIAGNOSIS)
    assert body[0]["值"] == "入院前已有"
    assert body[0]["确认人"] == "李编码员"
    assert body[0]["依据"]
    # 其余两条仍未确认，不在提交体里
    assert field_name_for(PRIMARY_DIAGNOSIS) in gate.pending_fields()


def test_tool_never_auto_selects(start_server, package, pending):
    """工具不选值：元数据里 auto_selected 恒为 False。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.metadata["auto_selected"] is False
    for candidate in result.payload:
        assert candidate.status is FieldStatus.FILLED
        assert not hasattr(candidate, "confirmed_by")


# —— 5. 降级：模型不可达 / 结构不合规 / 锚点漂移 ——


def test_model_unreachable_degrades_without_selecting(start_server, package, pending):
    """模型不可达 → 该栏落 failed，原文片段照给，不选值、不填字段。"""
    server = start_server(lambda n: (500, {"error": "upstream boom"}))
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.MODEL_HTTP_SERVER_ERROR.value
    assert result.metadata["degraded"] is True
    assert result.payload == []
    raw = result.metadata["raw_excerpts"]
    assert raw
    assert any("既往高血压病史" in item["text"] for item in raw)
    assert pending.items == []


def test_missing_gateway_config_degrades_to_failed(package, pending, monkeypatch):
    """网关未配置 → 同样降级（配置缺失是显式错误码，不静默当「确无」）。"""
    for name in ("CF_MODEL_BASE_URL", "CF_MODEL_API_KEY", "CF_MODEL_NAME"):
        monkeypatch.delenv(name, raising=False)
    tool = AdmissionConditionTool(pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.MODEL_CONFIG_INVALID.value
    assert result.metadata["degraded"] is True
    assert result.payload == []


def test_anchor_drift_is_rejected_explicitly(start_server, package, pending):
    """锚点漂移显式拒收，不静默把字符区间挪到别处。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                {
                    "flags": [
                        flag_payload(
                            COMORBIDITY_DIAGNOSIS,
                            "入院前已有",
                            char_start=100,
                            char_end=125,
                        )
                    ],
                    "note": "",
                }
            ),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.ADMISSION_CONDITION_NO_CANDIDATE.value
    assert "锚点漂移" in result.metadata["rejected_candidates"][0]["reason"]
    assert result.payload == []


def test_structured_output_schema_violation_degrades(start_server, package, pending):
    """结构化输出不合规 → 降级（不正则兜底），不选值。"""
    server = start_server(
        lambda n: (200, chat_reply({"flags": [{"diagnosis": COMORBIDITY_DIAGNOSIS}], "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.MODEL_RESPONSE_INVALID.value
    assert result.payload == []


# —— 6. 来源已填取值只作基线 ——


def test_baseline_agreement_is_reported(start_server, package, pending):
    """候选取值与来源已填取值一致 → 提示一致，不标待裁定。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                {
                    "flags": [
                        flag_payload(
                            PRIMARY_DIAGNOSIS,
                            "有",
                            reason="入院情况写明「患者因急性化脓性阑尾炎急腹症入院」",
                            quote=PRESENT_QUOTE,
                            line_no=PRESENT_LINE,
                            char_start=PRESENT_CHAR_START,
                            char_end=PRESENT_CHAR_END,
                        )
                    ],
                    "note": "",
                }
            ),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    candidate = result.payload[0]
    assert "与来源已填取值「有」一致" in candidate.note
    assert candidate.needs_adjudication is False
    detail = result.metadata["admission_conditions"][0]
    assert detail["baseline_flag"] == "有"
    assert detail["baseline_divergence"] == "一致"


def test_baseline_divergence_is_listed_not_adjudicated(start_server, package, pending):
    """候选与来源已填取值不一致 → 两个取值并列，标待人工裁定，工具不择一。"""
    server = start_server(
        lambda n: (
            200,
            chat_reply(
                {
                    "flags": [
                        flag_payload(
                            PRIMARY_DIAGNOSIS,
                            "非本次入院",
                            reason="入院情况写明阑尾炎为既往腹膜炎后遗",
                            quote=PRESENT_QUOTE,
                            line_no=PRESENT_LINE,
                            char_start=PRESENT_CHAR_START,
                            char_end=PRESENT_CHAR_END,
                        )
                    ],
                    "note": "",
                }
            ),
        )
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    candidate = result.payload[0]
    assert candidate.value == "非本次入院"
    assert candidate.needs_adjudication is True
    assert "不一致" in candidate.note
    assert "「有」" in candidate.note and "「非本次入院」" in candidate.note
    detail = result.metadata["admission_conditions"][0]
    assert detail["baseline_divergence"] == "不一致"


def test_out_of_domain_baseline_is_flagged_explicitly(start_server, package, pending):
    """来源已填取值落在四取值域外 → 显式记为取值域违规，不当合法取值传下去。"""
    from frontpage_fill.tools.admission_condition import collect_diagnoses

    # 结构化表里「高血压 3 级」那一行的入院病情写成「是」（域外写法）。
    case = load_case_pack(FIXTURE_DIR)
    for table in case.tables:
        for row in table.rows:
            if row.get("诊断名称") == COMORBIDITY_DIAGNOSIS:
                row["入院病情"] = "是"
    rows, _ = collect_diagnoses(case)
    target = next(row for row in rows if row.name == COMORBIDITY_DIAGNOSIS)
    assert target.baseline_in_domain is False
    assert target.baseline_normalized == ""

    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": ""}))
    )
    tool = AdmissionConditionTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, case)

    violations = result.metadata["out_of_domain_baselines"]
    assert len(violations) == 1
    assert violations[0]["diagnosis"] == COMORBIDITY_DIAGNOSIS
    assert "不在四取值域内" in violations[0]["reason"]
    detail = next(
        item
        for item in result.metadata["admission_conditions"]
        if item["diagnosis"] == COMORBIDITY_DIAGNOSIS
    )
    assert detail["baseline_in_domain"] is False
    assert detail["needs_adjudication"] is True


# —— 7. 来源中确无与取材失败的分界 ——


def test_absent_when_no_diagnosis_in_package(package, pending):
    """包里没有出院诊断 → 来源中确无（不是取材失败）。"""
    tool = AdmissionConditionTool(pending=pending)

    result = tool.invoke({}, CasePackage())

    assert result.analysis_status is FieldStatus.ABSENT
    assert result.payload == []
    assert "出院诊断" in result.metadata["reason"]


def test_absent_when_no_narrative_and_no_baseline(package, pending):
    """既无入院情况叙述、又无已填取值 → 来源中确无从判定的依据。"""
    case = load_case_pack(FIXTURE_DIR)
    case.documents = []
    for table in case.tables:
        for row in table.rows:
            row["入院病情"] = ""
    tool = AdmissionConditionTool(pending=pending)

    result = tool.invoke({}, case)

    assert result.analysis_status is FieldStatus.ABSENT
    assert result.metadata["value_domain"] == list(ADMISSION_CONDITION_VALUES)


def test_failed_source_is_not_absent(package, pending):
    """出院诊断来源读不动 → failed（沿用适配层原码），不是「没有出院诊断」。"""
    case = load_case_pack(FIXTURE_DIR)
    case.documents = []
    for table in case.tables:
        table.status = "failed"
        table.missing_columns = ["诊断名称"]
    tool = AdmissionConditionTool(pending=pending)

    result = tool.invoke({}, case)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.COLUMN_MISSING.value
    assert "出院诊断来源读不动" in result.metadata["reason"]
    assert result.payload == []


def test_narrative_excerpts_are_anchored_to_the_source_text(package):
    """入院情况叙述片段逐句带字符区间，且能在原文里切片复核。"""
    excerpts = collect_admission_narrative(package)

    document = package.document_by_type("出院记录")
    assert document is not None
    texts = [item.text for item in excerpts]
    assert any("既往高血压病史" in text for text in texts)
    assert any("急性化脓性阑尾炎急腹症入院" in text for text in texts)
    for item in excerpts:
        assert document.text[item.char_start : item.char_end] == item.text
    # 绝对字符位锁死（防止小节切分口径漂移）
    pre = next(item for item in excerpts if "既往高血压病史" in item.text)
    assert (pre.char_start, pre.char_end) == (PRE_EXISTING_CHAR_START, PRE_EXISTING_CHAR_END)
    assert pre.line_no == PRE_EXISTING_LINE


# —— 8. 工具注册与包内导出 ——


def test_tool_is_registered_in_default_registry():
    registry = build_default_registry()
    assert "admission_condition" in registry.visible_names()
    # 登记不实例化（惰性工厂）
    assert registry.instantiated_count == 0


# —— 9. CLI 交付面 ——


def test_cli_admission_condition_produces_candidates_and_pending_list(
    start_server, tmp_path, monkeypatch, capsys
):
    """CLI 子命令跑通：候选 CSV + 逐条明细 JSON + 待确认清单落盘。"""
    from frontpage_fill.cli import main

    server = start_server(
        lambda n: (200, chat_reply({"flags": three_flags(), "note": "按入院情况叙述判定"}))
    )
    host, port = server.server_address[0], server.server_address[1]
    monkeypatch.setenv("CF_MODEL_BASE_URL", f"http://{host}:{port}/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("CF_MODEL_NAME", "test-model")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    out_dir = tmp_path / "out"
    code = main(
        [
            "admission-condition",
            "--case",
            str(FIXTURE_DIR),
            "--out",
            str(out_dir),
        ]
    )

    assert code == 0
    csv_path = out_dir / "admission-condition-candidates.csv"
    json_path = out_dir / "admission-condition-details.json"
    assert csv_path.exists()
    assert json_path.exists()
    # UTF-8-BOM，Excel 可直开
    assert csv_path.read_bytes().startswith(b"\xef\xbb\xbf")

    import csv as _csv

    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(_csv.DictReader(handle))
    assert len(rows) == 3
    by_name = {row["诊断名称"]: row for row in rows}
    assert by_name[COMORBIDITY_DIAGNOSIS]["候选值"] == "入院前已有"
    assert by_name[COMORBIDITY_DIAGNOSIS]["依据类型"] == "经验推断"
    assert by_name[COMORBIDITY_DIAGNOSIS]["理由"]
    assert by_name[COMORBIDITY_DIAGNOSIS]["出处定位"]
    # 来源已填取值与比对结论都落在 CSV 里
    assert by_name[PRIMARY_DIAGNOSIS]["来源已填取值"] == "有"
    assert by_name[PRIMARY_DIAGNOSIS]["来源比对"] == "一致"

    details = json.loads(json_path.read_text(encoding="utf-8"))
    assert details["value_domain"] == list(ADMISSION_CONDITION_VALUES)
    assert details["auto_selected"] is False
    assert len(details["admission_conditions"]) == 3

    pending_path = out_dir / "pending-confirmations.json"
    assert pending_path.exists()
    pending_data = json.loads(pending_path.read_text(encoding="utf-8"))
    assert len(pending_data["items"]) == 3
    assert all(item["basis_kind"] == "经验推断" for item in pending_data["items"])

    out = capsys.readouterr().out
    assert "未自动置值" in out


def test_cli_admission_condition_degrades_without_model(tmp_path, monkeypatch, capsys):
    """模型未配置 → 退出码 4，降级产物落盘（不静默当「来源中确无」）。"""
    from frontpage_fill.cli import main

    for name in ("CF_MODEL_BASE_URL", "CF_MODEL_API_KEY", "CF_MODEL_NAME"):
        monkeypatch.delenv(name, raising=False)
    out_dir = tmp_path / "out"

    code = main(
        [
            "admission-condition",
            "--case",
            str(FIXTURE_DIR),
            "--out",
            str(out_dir),
        ]
    )

    assert code == 4
    degraded = out_dir / "admission-condition-degraded.json"
    assert degraded.exists()
    data = json.loads(degraded.read_text(encoding="utf-8"))
    assert data["analysis_status"] == "failed"
    assert data["error_code"] == ErrorCode.MODEL_CONFIG_INVALID.value
    assert data["value_domain"] == list(ADMISSION_CONDITION_VALUES)
    assert any("既往高血压病史" in item["text"] for item in data["raw_excerpts"])
    assert "未选值、未填字段、未提交" in capsys.readouterr().out
