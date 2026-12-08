"""主要诊断候选与理由：候选带理由与出处、标「经验推断」、不自动选定。

模型这一段走**真实本地 HTTP 服务**（``127.0.0.1`` 随机端口上的
``ThreadingHTTPServer``）+ 真实 ``ModelGateway``：抓的是真的发出去的那份
OpenAI-compatible 请求，回的也是真的结构化响应 —— 不是内存替身。

锁住六条不变量：

1. **候选带理由 + 出处**：每条候选都有理由、文书、原文句与字符区间，
   且锚点可回放（``doc.text[char_start:char_end] == quote``）；
2. **一律标「经验推断」**：主要诊断的选取规则无同等颗粒度明文条文，
   候选与待确认清单条目都写明这一点；
3. **不自动选定**：工具不产出「已选定」的取值，不确认、不提交；
4. **MDC 影响提示**：主要诊断候选与来源原样取值不一致时，提示该栏影响 MDC 归属
   （依据 ``domain/groupers/CHS-DRG分组逻辑.md`` §1）；
5. **降级不选值**：模型不可达 / 结构化校验失败 / 锚点漂移 → 该栏落 ``failed``，
   原文片段与出处位置照给，状态不被误推进；
6. **高风险字段置顶但不自动确认**：界面上单列标记 + 置顶，确认动作仍要人点。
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
from frontpage_fill.errors import ErrorCode, ExtractionError
from frontpage_fill.gateway import GatewayConfig, ModelGateway
from frontpage_fill.models import HIGH_RISK_FIELDS, RISK_LABEL, FieldCandidate, FieldStatus
from frontpage_fill.state.pending import PendingList
from frontpage_fill.tools.consistency import normalize_claim
from frontpage_fill.tools.primary_diagnosis import (
    BASIS_KIND_INFERRED,
    MDC_IMPACT_HINT,
    PrimaryDiagnosisTool,
    mdc_impact,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "case_pack_demo"

#: 出院记录里「急性化脓性阑尾炎（穿孔性）」的锚点（与任务 1 / 13 的产物一致）。
PRIMARY_QUOTE = "急性化脓性阑尾炎（穿孔性）"
PRIMARY_LINE = 25
PRIMARY_CHAR_START = 472
PRIMARY_CHAR_END = 485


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


def candidate_payload(**overrides: Any) -> dict[str, Any]:
    """一条候选（可覆盖任一字段，用来做负例）。"""
    payload = {
        "value": PRIMARY_QUOTE,
        "reason": "出院记录「三、出院诊断」第 1 条即急性化脓性阑尾炎（穿孔性），为本次住院的主要诊断",
        "source_doc": "出院记录.txt",
        "quote": PRIMARY_QUOTE,
        "line_no": PRIMARY_LINE,
        "char_start": PRIMARY_CHAR_START,
        "char_end": PRIMARY_CHAR_END,
        "confidence": 0.86,
    }
    payload.update(overrides)
    return payload


@pytest.fixture()
def package():
    return load_case_pack(FIXTURE_DIR)


@pytest.fixture()
def pending(tmp_path: Path) -> PendingList:
    return PendingList(path=tmp_path / "pending-confirmations.json")


# —— 1. 候选带理由 + 出处 + 「经验推断」标注 ——


def test_candidates_carry_reason_evidence_and_inferred_basis(start_server, package, pending):
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload()], "note": "按出院诊断顺序"}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FILLED
    assert len(result.payload) == 1
    candidate = result.payload[0]
    assert candidate.field_name == "主要诊断"
    assert candidate.value == PRIMARY_QUOTE
    # 理由在备注里，也在元数据里单独可读
    assert "理由" in candidate.note
    assert "急性化脓性阑尾炎" in candidate.note
    assert result.metadata["candidates"][0]["reason"]
    # 出处：文书 + 原文句 + 行号 + 字符区间
    assert candidate.evidence is not None
    assert candidate.evidence.doc_type == "出院记录"
    assert candidate.evidence.doc_id == "出院记录.txt"
    assert candidate.evidence.quote == PRIMARY_QUOTE
    assert candidate.evidence.line_no == PRIMARY_LINE
    assert candidate.evidence.char_start == PRIMARY_CHAR_START
    assert candidate.evidence.char_end == PRIMARY_CHAR_END
    # 锚点可回放：切出来的就是那句原文
    document = package.document_by_type("出院记录")
    assert document is not None
    assert document.text[candidate.evidence.char_start : candidate.evidence.char_end] == PRIMARY_QUOTE
    # 依据类型：这一栏没有同等颗粒度明文条文 → 经验推断
    assert candidate.basis_kind == BASIS_KIND_INFERRED == "经验推断"
    assert result.metadata["basis_kind"] == "经验推断"
    assert "经验推断" in candidate.basis


def test_model_request_carries_source_fragments_and_no_selection_instruction(start_server, package, pending):
    """请求体里带的是来源原文片段，且提示词不含「已选定」这类指令。"""
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload()], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    tool.invoke({}, package)

    body = server.captured[0]["body"]
    content = body["messages"][-1]["content"]
    assert "出院记录" in content
    assert PRIMARY_QUOTE in content
    # 结构化输出参数随请求下发（JSON schema 严格模式）
    assert body["response_format"]["type"] == "json_schema"
    assert "candidates" in body["response_format"]["json_schema"]["schema"]["properties"]


# —— 2. 不自动选定 ——


def test_tool_never_auto_selects(start_server, package, pending):
    """工具不选值：候选只是候选，不进确认、不进提交体。"""
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload()], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.metadata["auto_selected"] is False
    # 候选全部停在「候选」层：没有确认人、没有确认时间
    for candidate in result.payload:
        assert candidate.status is FieldStatus.FILLED
        assert not hasattr(candidate, "confirmed_by")
    # 待确认清单里的条目带的是「待确认」语义，不是已生效事实
    item = pending.latest("主要诊断")
    assert item is not None
    assert item.basis_kind == "经验推断"
    assert "confirmed_by" not in item.to_dict()
    assert "confirmed_at" not in item.to_dict()


# —— 3. 待确认清单落盘 ——


def test_candidates_land_in_pending_list_on_disk(start_server, package, tmp_path):
    """候选进待确认清单并落盘（清单随项目一起交付）。"""
    pending_path = tmp_path / "pending-confirmations.json"
    pending = PendingList(path=pending_path)
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload()], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert pending_path.exists()
    data = json.loads(pending_path.read_text(encoding="utf-8"))
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["field_name"] == "主要诊断"
    assert item["value"] == PRIMARY_QUOTE
    assert item["basis_kind"] == "经验推断"
    assert item["risk"] == RISK_LABEL
    assert item["reason"]
    assert item["source_doc"] == "出院记录"
    assert result.metadata["pending_path"] == str(pending_path)


def test_pending_list_read_failure_is_explicit(tmp_path):
    """清单读不动时显式报错，不静默当空清单（否则待办记录凭空消失）。"""
    broken = tmp_path / "pending-confirmations.json"
    broken.write_text("{ 这不是 JSON", encoding="utf-8")
    with pytest.raises(ExtractionError) as err:
        PendingList.read(broken)
    assert err.value.code.value == ErrorCode.PENDING_LIST_INVALID.value


# —— 4. MDC 影响提示 ——


def test_mdc_impact_appears_when_primary_diagnosis_candidate_changes(start_server, package, pending):
    """候选与来源原样取值不一致 → 提示该栏影响 MDC 归属。"""
    document = package.document_by_type("出院记录")
    assert document is not None
    other = "急性化脓性腹膜炎"
    offset = document.text.find(other)
    assert offset > 0
    other_start, other_end = offset, offset + len(other)
    other_line = document.text.count("\n", 0, offset) + 1

    server = start_server(
        lambda n: (
            200,
            chat_reply(
                {
                    "candidates": [
                        candidate_payload(
                            value=other,
                            quote=other,
                            line_no=other_line,
                            char_start=other_start,
                            char_end=other_end,
                            reason="术后病理与出院诊断第 2 条支持腹膜炎为主要诊断",
                        )
                    ],
                    "note": "",
                }
            ),
        )
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    impact = result.metadata["mdc_impact"]
    assert impact["changed"] is True
    # 比对的是临床结论：结构化来源那条带 ICD 编码，归一后与文书那条同结论
    assert normalize_claim(impact["previous"]) == PRIMARY_QUOTE
    assert impact["current"] == other
    assert impact["hint"] == MDC_IMPACT_HINT
    assert "CHS-DRG" in impact["hint"]
    assert "domain/groupers/CHS-DRG分组逻辑.md §1" in impact["basis"]
    # 提示出现在候选备注与待确认清单条目里
    assert MDC_IMPACT_HINT in result.payload[0].note
    assert pending.latest("主要诊断").mdc_impact == MDC_IMPACT_HINT


def test_mdc_impact_absent_when_candidate_unchanged(start_server, package, pending):
    """取值与来源一致 → 不提示变更（提示只在真变了的时候出现）。"""
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload()], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    impact = result.metadata["mdc_impact"]
    assert impact["changed"] is False
    assert impact["hint"] == ""
    assert MDC_IMPACT_HINT not in result.payload[0].note


def test_mdc_impact_comparator_is_pure():
    """比对函数本身是纯函数：空值不算变更，相等不算变更。"""
    assert mdc_impact("", "急性化脓性阑尾炎")["changed"] is False
    assert mdc_impact(None, "急性化脓性阑尾炎")["changed"] is False
    assert mdc_impact("A", "A")["changed"] is False
    assert mdc_impact("A", "B")["changed"] is True
    assert mdc_impact("A", "B")["hint"] == MDC_IMPACT_HINT


# —— 5. 降级：模型不可达 / 结构不合规 / 锚点漂移 ——


def test_model_unreachable_degrades_without_selecting(start_server, package, pending):
    """模型不可达 → 该栏落 failed，原文片段照给，不选值、不填字段。"""
    server = start_server(lambda n: (500, {"error": "upstream boom"}))
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.MODEL_HTTP_SERVER_ERROR.value
    assert result.metadata["degraded"] is True
    assert result.payload == []
    # 原文候选片段与出处位置仍然给得出来
    raw = result.metadata["raw_excerpts"]
    assert raw
    assert any(item["quote"] for item in raw)
    # 没选值 → 待确认清单里没有新增条目
    assert pending.items == []


def test_missing_gateway_config_degrades_to_failed(package, pending, monkeypatch):
    """网关未配置 → 同样降级（配置缺失是显式错误码，不静默当「确无」）。"""
    for name in ("CF_MODEL_BASE_URL", "CF_MODEL_API_KEY", "CF_MODEL_NAME"):
        monkeypatch.delenv(name, raising=False)
    tool = PrimaryDiagnosisTool(pending=pending)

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
                    "candidates": [candidate_payload(char_start=100, char_end=113)],
                    "note": "",
                }
            ),
        )
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.PRIMARY_DIAGNOSIS_NO_CANDIDATE.value
    rejected = result.metadata["rejected_candidates"]
    assert len(rejected) == 1
    assert "锚点漂移" in rejected[0]["reason"]
    assert result.payload == []


def test_candidate_without_reason_is_rejected(start_server, package, pending):
    """没理由的候选不进候选池（无理由 = 模型没读原文的痕迹）。"""
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload(reason="")], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert "没有理由" in result.metadata["rejected_candidates"][0]["reason"]


def test_structured_output_schema_violation_degrades(start_server, package, pending):
    """结构化输出不合规 → 降级（不正则兜底），不选值。"""
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [{"value": PRIMARY_QUOTE}], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.analysis_status is FieldStatus.FAILED
    assert result.metadata["error_code"] == ErrorCode.MODEL_RESPONSE_INVALID.value
    assert result.payload == []


# —— 6. 高风险字段：单列标记 + 界面置顶 + 不自动确认 ——


def test_high_risk_field_is_pinned_and_marked_in_table():
    """主要诊断在表格里置顶并单列标记，但确认动作仍要人点。"""
    from PySide6.QtCore import Qt

    from frontpage_fill.ui.field_table import FieldTableModel

    model = FieldTableModel()
    candidates = [
        FieldCandidate(field_name="离院方式", value="治愈", status=FieldStatus.FILLED),
        FieldCandidate(field_name="主要诊断", value=PRIMARY_QUOTE, status=FieldStatus.FILLED),
    ]
    model.set_candidates(candidates, {}, set())

    rows = model.field_rows()
    assert rows[0].field_name == "主要诊断"
    assert rows[0].risk == RISK_LABEL
    assert rows[0].confirmation == "", "置顶不等于自动确认"
    assert model.data(model.index(0, 0), Qt.DisplayRole) == f"主要诊断（{RISK_LABEL}）"
    assert model.data(model.index(1, 0), Qt.DisplayRole) == "离院方式"
    assert "主要诊断" in HIGH_RISK_FIELDS


def test_primary_diagnosis_candidate_is_marked_high_risk(start_server, package, pending):
    """候选备注带高风险标记（界面、清单、审计三处共用一个字串）。"""
    server = start_server(
        lambda n: (200, chat_reply({"candidates": [candidate_payload()], "note": ""}))
    )
    tool = PrimaryDiagnosisTool(gateway=make_gateway(server), pending=pending)

    result = tool.invoke({}, package)

    assert result.metadata["high_risk_fields"] == ["主要诊断"]
    assert RISK_LABEL in result.payload[0].note


# —— 7. 工具注册与包内导出 ——


def test_tool_is_registered_in_default_registry():
    registry = build_default_registry()
    assert "primary_diagnosis" in registry.visible_names()
    # 登记不实例化（惰性工厂）
    assert registry.instantiated_count == 0
