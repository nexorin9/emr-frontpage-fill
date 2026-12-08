"""工具契约直绑模型：入参 schema 随请求下发 + 入参校验 + 上下文累积。

机制来源（``github_ref/MedRAX/medrax/agent/agent.py``）：

- ``:102`` ``self.model = model.bind_tools(tools)`` —— 工具契约直接绑给模型，
  模型按契约给参；业务层不必自己拼提示词去逐个描述参数；
- ``:101`` ``{t.name: t for t in tools}`` —— 名字键索引；
- ``:45`` ``Annotated[List[AnyMessage], operator.add]`` —— 上下文追加语义。

与源实现的三处差别（都往「院内可核对、不静默」的方向走）：

1. **不绑厂商 SDK**：源实现绑的是源框架的 ``BaseTool`` 列表；本轮绑的是
   **我们自己的协议载荷**（兼容协议的 ``tools`` 段：对话补全 + 函数声明），
   由单一 ``ModelGateway`` 发出。业务层不认识任何厂商类型，换院内端点不动
   业务代码。
2. **进工具之前先校验**：源实现把模型给的 ``args`` 直接送进 ``tool.invoke``；
   本轮先按 pydantic 契约校验 —— 不合规就抛 ``E2004``（结构化校验失败错误码），
   **不执行工具、不改参数、不静默重试**。模型多给一个参数，通常意味着它
   理解错了这个工具的 schema，替他改掉等于把错误藏起来。
3. **上下文里并入候选与出处**：源实现的上下文只是消息列表；本轮除消息外还
   并入**字段候选与出处锚点**。编码员追问「主要诊断为什么不是 X」时，
   上一轮的候选、出处文书、原文句仍在上下文里，模型能对着原文回答。

本模块只做「契约下发 + 入参校验 + 上下文累积」三件事；按名派发与重试上限
在任务 21 落地，本轮不越界。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from ..errors import ErrorCode, ExtractionError
from ..models import Evidence, FieldCandidate
from ..tools.base import ToolResult
from .registry import ToolRegistry


@dataclass(frozen=True)
class BoundToolCall:
    """模型给出的一次工具调用（**尚未执行**）。"""

    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    field_name: str = ""


class ToolBinding:
    """把注册表里可见工具的入参 schema 随请求下发，并守住入参契约。"""

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    # —— 下发 ——

    def declarations(self) -> list[dict[str, Any]]:
        """兼容协议的 ``tools`` 载荷（对话补全 + 函数声明）。

        取自注册表登记时记下的契约，**不实例化任何工具** —— 「把 schema 交给
        模型」与「真正去取材」是两件事，不该绑在一起。
        """
        specs: list[dict[str, Any]] = []
        for decl in self.registry.declarations():
            specs.append(
                {
                    "type": "function",
                    "function": {
                        "name": decl["name"],
                        "description": decl.get("description", ""),
                        "parameters": decl.get("parameters")
                        or {"type": "object", "properties": {}},
                    },
                }
            )
        return specs

    def bind(self) -> list[dict[str, Any]]:
        """``bind_tools`` 语义的别名（与源实现 ``model.bind_tools(tools)`` 同形）。"""
        return self.declarations()

    def tool_names(self) -> list[str]:
        """当前可见（已应用白名单）的工具名。"""
        return [spec["function"]["name"] for spec in self.declarations()]

    def schema_of(self, name: str) -> dict[str, Any]:
        """某个可见工具的入参 JSON Schema。"""
        for spec in self.declarations():
            if spec["function"]["name"] == name:
                return spec["function"]["parameters"]
        raise ExtractionError(
            ErrorCode.TOOL_UNKNOWN,
            "未知工具名",
            tool=name,
            known=self.tool_names(),
        )

    # —— 校验 ——

    def validate_call(self, call: BoundToolCall) -> dict[str, Any]:
        """按工具的 pydantic 契约校验模型给的入参。

        校验通过 → 返回规范化后的入参；校验失败 → 抛 ``E2004``，上下文里带
        逐条错误说明，并明确 ``tool_invoked=False`` / ``args_unchanged=True``：
        这次调用**没有**进入工具，参数**没有**被改。

        工具名不认识（``E2001``）或已被白名单裁掉（``E2006``）由注册表报错，
        这里不另设一套口径。
        """
        tool = self.registry.get(call.name)
        try:
            validated = tool.validate_args(call.args)
        except ExtractionError as err:
            raise ExtractionError(
                ErrorCode.TOOL_ARGS_INVALID,
                "模型给出的入参不符合工具契约（已拒绝：未执行工具、未改参数）",
                tool=call.name,
                schema=getattr(tool.args_schema, "__name__", ""),
                errors=list(err.context.get("errors", [])),
                tool_invoked=False,
                args_unchanged=True,
                given_args=dict(call.args),
            ) from None
        return validated.model_dump()

    # —— 回包解析 ——

    def parse_tool_calls(self, reply: Any) -> list[BoundToolCall]:
        """从模型回包里取出工具调用。

        ``arguments`` 是 JSON 字符串；解析不出来就是协议层结构不合规，
        归 ``E5006``，**不做正则兜底**。
        """
        calls: list[BoundToolCall] = []
        for spec in getattr(reply, "tool_calls", ()) or ():
            calls.append(
                BoundToolCall(
                    id=spec.id,
                    name=spec.function.name,
                    args=_parse_arguments(spec.function.arguments),
                )
            )
        return calls


def _parse_arguments(raw: str) -> dict[str, Any]:
    """把协议里的 ``arguments`` JSON 字符串解析成 dict。"""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise ExtractionError(
            ErrorCode.MODEL_RESPONSE_INVALID,
            "工具调用参数不是合法 JSON（不做正则兜底）",
            reason=str(err),
            preview=text[:200],
        ) from None
    if not isinstance(data, dict):
        raise ExtractionError(
            ErrorCode.MODEL_RESPONSE_INVALID,
            "工具调用参数不是 JSON 对象",
            got=type(data).__name__,
        )
    return data


# —— 上下文累积 ——


@dataclass
class ContextMessage:
    """上下文里的一条消息（追加语义：只追加，不改写）。"""

    role: str
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""


class AgentContext:
    """追加语义的对话上下文。

    对应源实现 ``Annotated[List[AnyMessage], operator.add]``：每轮只追加，
    不改写先前条目 —— 因此「追问之后上下文里还剩什么」可以逐条回放。

    与源实现的差别：上下文除了消息，还并入**字段候选与出处锚点**。
    """

    def __init__(self, system_prompt: str = "") -> None:
        self.system_prompt = system_prompt
        self._messages: list[ContextMessage] = []
        self._candidates: list[FieldCandidate] = []

    # —— 追加 ——

    def add_user(self, text: str) -> ContextMessage:
        """追加一条用户消息。"""
        message = ContextMessage(role="user", content=text)
        self._messages.append(message)
        return message

    def ask(self, question: str) -> ContextMessage:
        """追问：追加一条用户消息，**不动**先前消息与候选。

        这是「追问保留上一轮候选与出处」的入口 —— 追问答不上，多半不是模型
        笨，而是上下文里已经没有那句话了。
        """
        return self.add_user(question)

    def add_assistant(
        self,
        content: str = "",
        tool_calls: Sequence[BoundToolCall] = (),
    ) -> ContextMessage:
        """追加模型的一轮回应（可带工具调用清单）。"""
        message = ContextMessage(
            role="assistant",
            content=content,
            tool_calls=[
                {"id": call.id, "name": call.name, "args": dict(call.args)}
                for call in tool_calls
            ],
        )
        self._messages.append(message)
        return message

    def add_tool_result(self, call: BoundToolCall, result: ToolResult) -> ContextMessage:
        """并入一次工具结果：候选进候选池，摘要进消息流。"""
        candidates = list(result.payload)
        self.append_candidates(candidates)
        message = ContextMessage(
            role="tool",
            content=_render_tool_result(call, result),
            tool_call_id=call.id,
            name=call.name,
        )
        self._messages.append(message)
        return message

    def append_candidates(self, candidates: Iterable[FieldCandidate]) -> None:
        """并入候选（只追加，不改写先前候选）。"""
        self._candidates.extend(candidates)

    # —— 读 ——

    def messages(self) -> list[ContextMessage]:
        return list(self._messages)

    def payload(self) -> list[dict[str, Any]]:
        """兼容协议的 messages 载荷。"""
        items: list[dict[str, Any]] = []
        if self.system_prompt:
            items.append({"role": "system", "content": self.system_prompt})
        for message in self._messages:
            item: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.tool_calls:
                item["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["args"], ensure_ascii=False),
                        },
                    }
                    for call in message.tool_calls
                ]
            if message.tool_call_id:
                item["tool_call_id"] = message.tool_call_id
            if message.name:
                item["name"] = message.name
            items.append(item)
        return items

    def candidates(self) -> list[FieldCandidate]:
        """上下文里的全部候选（按加入顺序）。"""
        return list(self._candidates)

    def candidate_for(self, field_name: str) -> Optional[FieldCandidate]:
        """某字段的最新候选（后加入的覆盖先加入的）。"""
        for candidate in reversed(self._candidates):
            if candidate.field_name == field_name:
                return candidate
        return None

    def evidence_for(self, field_name: str) -> list[Evidence]:
        """某字段的全部出处锚点 —— 追问「为什么」时看的就是这个。"""
        return [
            candidate.evidence
            for candidate in self._candidates
            if candidate.field_name == field_name and candidate.evidence is not None
        ]


def _render_tool_result(call: BoundToolCall, result: ToolResult) -> str:
    """把工具结果渲染成一段可回灌的摘要（值 + 出处 + 依据 + 状态）。

    失败时把**错误码与原因**一并带上：模型下一轮看得见自己错在哪、该改用哪个
    工具，才可能自己改对；只回灌一个 ``status: failed`` 等于让模型瞎猜。
    """
    summary = {
        "tool": call.name,
        "status": str(result.metadata.get("analysis_status", "")),
        "candidates": [
            {
                "field": candidate.field_name,
                "value": candidate.value,
                "status": candidate.status.value,
                "source_doc": candidate.evidence.doc_type if candidate.evidence else "",
                "line_no": candidate.evidence.line_no if candidate.evidence else 0,
                "char_start": candidate.evidence.char_start if candidate.evidence else 0,
                "char_end": candidate.evidence.char_end if candidate.evidence else 0,
                "quote": candidate.evidence.quote if candidate.evidence else "",
                "basis": candidate.basis,
                "basis_kind": candidate.basis_kind,
                "confidence": candidate.confidence,
            }
            for candidate in result.payload
        ],
    }
    error_code = str(result.metadata.get("error_code") or "")
    reason = str(result.metadata.get("reason") or "")
    if error_code:
        summary["error_code"] = error_code
    if reason:
        summary["reason"] = reason
    return json.dumps(summary, ensure_ascii=False)
