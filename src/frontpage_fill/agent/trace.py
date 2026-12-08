"""取材轨迹与模型调用元数据落盘：工具调用逐条留痕 + 模型调用可审计。

机制来源（``github_ref/MedRAX/medrax/agent/agent.py``）：

- ``:16-33`` ``ToolCallLog`` TypedDict —— 一次工具调用的日志条目形状：
  ``timestamp`` / ``tool_call_id`` / ``name`` / ``args`` / ``content``；
- ``:168-193`` ``_save_tool_calls()`` —— 把这一轮的工具调用逐条写成
  ``logs/tool_calls_{timestamp}.json``（``json.dump(logs, f, indent=4)``）。

与源实现的三处差别（都往「院内可核对」的方向走）：

1. **模型调用也逐条记**：源实现只记工具调用 —— 模型那一次花了多久、烧了多少
   token、回包是哪一版，全都不留。本轮把**模型调用**也记进同一份轨迹
   （耗时 / token 数 / 请求 id / 输入摘要哈希 / 结构化结果哈希 / 是否降级）。
   模型不可达、超时、结构化校验失败这几种降级在源实现里根本不可见 —— 在本轮
   它们各带错误码与 ``is_degraded=true`` 落在轨迹里，事后一眼看得出「这一栏
   是模型没答，还是模型答了但没法用」。
2. **文件名带住院号 + 提交版本**：源实现用时间戳命名，时间戳只说明「什么时候
   跑的」，说明不了「是哪一单」。本轮用 ``trace-{住院号}-v{提交版本}.json`` ——
   与幂等键同源，因此「哪一次提交对应哪一份轨迹」不需要靠时间对齐。
3. **轨迹与逐字段审计行同批落盘**：源实现只落轨迹。本轮一次调用把轨迹与审计行
   一起写出去（``save_trace_batch``），两者互为对照 —— 轨迹说「这次取材做了什么」，
   审计行说「这一栏最后填成了什么」。

**为什么只存摘要哈希、不存原文**：轨迹要能外发给信息科与厂商做质量复盘，
而轨迹里带着住院号的原文片段，等于把病历内容再复制一份出去。这里只留**摘要
哈希**（SHA-256 前 16 位）：既能证明「这次调用用的就是这份输入」，又不带原文。
原文本来就在病历包里，审计行的出处列指回去即可。

**为什么降级要单独标**：``is_degraded`` 不是「失败」的同义词。一次模型调用
可以是「调通了但产出被判为不可用」（候选出处对不上原文），也可以是「压根没调通」
（端点不可达）。前者要人工核对原文，后者要重试取材 —— 两者的下一步动作不同，
所以降级标记必须带着错误码一起看。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from ..digest import DIGEST_LENGTH, digest_of
from ..errors import ErrorCode, ExtractionError

#: 轨迹文件格式版本（结构变了就 +1；旧轨迹仍按已知字段解析，不静默丢弃）。
#: v2：模型调用条目新增 ``attempt_count``（5xx 退避重试时这一趟试了几次）。
TRACE_FORMAT_VERSION = 2

#: 文件名里允许的字符：除「路径分隔符与控制字符」外都放行（含中文），
#: 免得住院号里的中文被替换成一串下划线，看不出是哪一单。
_UNSAFE_NAME = re.compile(r"[^\w.\-]+", re.UNICODE)


# —— 摘要哈希 ——


def safe_name_part(text: str) -> str:
    """把住院号 / 病案号变成能进文件名的片段。

    住院号里带中文与短横线是常态（``住院号示例-001``），全替换成下划线就看不出
    是哪一单了。因此只替换**真正不能进文件名**的字符（路径分隔符、控制字符），
    并在发生替换时补一段摘要 —— 两个不同的住院号 sanitize 成同一个片段时，
    靠摘要区分，文件名不会互相覆盖。
    """
    raw = str(text or "").strip()
    cleaned = _UNSAFE_NAME.sub("_", raw).strip("._-")
    if not cleaned:
        return "未标识"
    if cleaned != raw:
        return f"{cleaned}-{digest_of(raw)}"
    return cleaned


# —— 轨迹条目 ——


@dataclass(frozen=True)
class ToolCallRecord:
    """一次取材工具调用的留痕。

    形状对应源实现的 ``ToolCallLog``（``tool_call_id`` / ``name`` / ``args`` /
    ``content`` / ``timestamp``），另外补上本轮需要的失败与降级信息。
    """

    call_id: str
    tool: str
    field_name: str = ""
    status: str = ""
    round_index: int = 0
    elapsed_ms: float = 0.0
    error_code: str = ""
    is_degraded: bool = False
    args: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool,
            "field": self.field_name,
            "status": self.status,
            "round": self.round_index,
            "elapsed_ms": self.elapsed_ms,
            "error_code": self.error_code,
            "is_degraded": self.is_degraded,
            "args": dict(self.args),
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ToolCallRecord":
        return cls(
            call_id=str(data.get("call_id", "")),
            tool=str(data.get("tool", "")),
            field_name=str(data.get("field", "")),
            status=str(data.get("status", "")),
            round_index=int(data.get("round", 0) or 0),
            elapsed_ms=float(data.get("elapsed_ms", 0.0) or 0.0),
            error_code=str(data.get("error_code", "") or ""),
            is_degraded=bool(data.get("is_degraded", False)),
            args=dict(data.get("args", {}) or {}),
            notes=list(data.get("notes", []) or []),
        )


@dataclass(frozen=True)
class ModelCallRecord:
    """一次模型调用的可审计元数据。

    「模型这一趟到底发生了什么」在源实现里不留痕；本轮逐条记下：

    - ``elapsed_ms`` —— 这一趟耗时；
    - ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` —— 用量；
    - ``request_id`` —— 对端给的请求号，厂商侧排障时对得上；
    - ``input_digest`` —— 输入摘要哈希（**不含原文**）；
    - ``output_digest`` —— 结构化结果摘要哈希；
    - ``attempt_count`` —— 这一趟实际发了几次（5xx 退避重试时 >1）；
    - ``is_degraded`` + ``error_code`` —— 降级与否、为什么降级。
    """

    call_id: str
    tool: str = ""
    field_name: str = ""
    model: str = ""
    endpoint: str = ""
    request_id: str = ""
    elapsed_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    input_digest: str = ""
    output_digest: str = ""
    finish_reason: str = ""
    attempt_count: int = 1
    is_degraded: bool = False
    error_code: str = ""
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool,
            "field": self.field_name,
            "model": self.model,
            "endpoint": self.endpoint,
            "request_id": self.request_id,
            "elapsed_ms": self.elapsed_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "input_digest": self.input_digest,
            "output_digest": self.output_digest,
            "finish_reason": self.finish_reason,
            "attempt_count": self.attempt_count,
            "is_degraded": self.is_degraded,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ModelCallRecord":
        return cls(
            call_id=str(data.get("call_id", "")),
            tool=str(data.get("tool", "") or ""),
            field_name=str(data.get("field", "") or ""),
            model=str(data.get("model", "") or ""),
            endpoint=str(data.get("endpoint", "") or ""),
            request_id=str(data.get("request_id", "") or ""),
            elapsed_ms=float(data.get("elapsed_ms", 0.0) or 0.0),
            prompt_tokens=int(data.get("prompt_tokens", 0) or 0),
            completion_tokens=int(data.get("completion_tokens", 0) or 0),
            total_tokens=int(data.get("total_tokens", 0) or 0),
            input_digest=str(data.get("input_digest", "") or ""),
            output_digest=str(data.get("output_digest", "") or ""),
            finish_reason=str(data.get("finish_reason", "") or ""),
            attempt_count=int(data.get("attempt_count", 1) or 1),
            is_degraded=bool(data.get("is_degraded", False)),
            error_code=str(data.get("error_code", "") or ""),
            error_message=str(data.get("error_message", "") or ""),
        )


# —— 轨迹收集器 ——


class TraceCollector:
    """一单（或一次运行）的轨迹收集器。

    两种调用逐条追加：

    - **工具调用** —— 编排层与派发层跑完后把留痕并进来
      （``ingest_tool_calls``），不需要改它们的出参形状；
    - **模型调用** —— 由 :class:`TracedGateway` 在网关外层自动记录，
      业务代码不写一行「记一下」的样板。

    收集器本身不落盘；落盘交给 :func:`save_trace_batch`，轨迹与审计行同批写。
    """

    def __init__(
        self,
        *,
        inpatient_no: str = "",
        case_no: str = "",
        submit_version: int = 1,
        label: str = "",
    ) -> None:
        self.inpatient_no = inpatient_no
        self.case_no = case_no
        self.submit_version = submit_version
        self.label = label
        self.tool_calls: list[ToolCallRecord] = []
        self.model_calls: list[ModelCallRecord] = []
        self.runs: list[dict[str, Any]] = []
        self._tool_seq = 0
        self._model_seq = 0

    # —— 工具调用 ——

    def record_tool(
        self,
        *,
        tool: str,
        field_name: str = "",
        status: str = "",
        round_index: int = 0,
        elapsed_ms: float = 0.0,
        error_code: str = "",
        is_degraded: bool = False,
        args: Optional[Mapping[str, Any]] = None,
        notes: Optional[Iterable[str]] = None,
    ) -> ToolCallRecord:
        """记一次工具调用（追加语义，不改写先前条目）。"""
        self._tool_seq += 1
        record = ToolCallRecord(
            call_id=f"tc-{self._tool_seq:03d}",
            tool=tool,
            field_name=field_name,
            status=status,
            round_index=round_index,
            elapsed_ms=elapsed_ms,
            error_code=error_code,
            is_degraded=is_degraded,
            args=dict(args or {}),
            notes=[str(item) for item in (notes or [])],
        )
        self.tool_calls.append(record)
        return record

    def ingest_tool_calls(self, entries: Iterable[Mapping[str, Any]]) -> int:
        """并入编排层 / 派发层已有的留痕（**不改它们的结构**）。

        两边的字段名不完全一样（编排层用 ``round`` / ``error``，派发层用
        ``call_id`` / ``error``），这里做一次归一 —— 归一只做**搬运**，不重新
        判断失败与否：失败与降级由产生留痕的那一层说了算。
        """
        count = 0
        for entry in entries or []:
            data = dict(entry or {})
            error_code = str(data.get("error_code") or data.get("error") or "")
            status = str(data.get("status") or "")
            is_degraded = bool(data.get("is_degraded", data.get("degraded", False)))
            if status == "failed":
                # 失败支天然是降级：这次调用没拿到可用结果。
                is_degraded = True
            self.record_tool(
                tool=str(data.get("tool", "") or ""),
                field_name=str(data.get("field", "") or ""),
                status=status,
                round_index=int(data.get("round", 0) or 0),
                elapsed_ms=float(data.get("elapsed_ms", 0.0) or 0.0),
                error_code=error_code,
                is_degraded=is_degraded,
                args=data.get("args") or {},
                notes=data.get("notes") or [],
            )
            count += 1
        return count

    # —— 模型调用 ——

    def record_model(
        self,
        *,
        tool: str = "",
        field_name: str = "",
        model: str = "",
        endpoint: str = "",
        request_id: str = "",
        elapsed_ms: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        input_digest: str = "",
        output_digest: str = "",
        finish_reason: str = "",
        attempt_count: int = 1,
        is_degraded: bool = False,
        error_code: str = "",
        error_message: str = "",
    ) -> ModelCallRecord:
        """记一次模型调用（追加语义）。"""
        self._model_seq += 1
        record = ModelCallRecord(
            call_id=f"mc-{self._model_seq:03d}",
            tool=tool,
            field_name=field_name,
            model=model,
            endpoint=endpoint,
            request_id=request_id,
            elapsed_ms=elapsed_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            input_digest=input_digest,
            output_digest=output_digest,
            finish_reason=finish_reason,
            attempt_count=attempt_count,
            is_degraded=is_degraded,
            error_code=error_code,
            error_message=error_message,
        )
        self.model_calls.append(record)
        return record

    def degrade_last_model_call(self, reason: str) -> Optional[ModelCallRecord]:
        """把最近一次模型调用标成降级（**调通了但产出不可用**）。

        与「压根没调通」的区别在于错误码：这里给 ``E5101``（产出不可用），
        而端点不可达走网关自己的错误码。两种降级的下一步动作不同 —— 前者要
        人工核对原文，后者要重试取材 —— 所以标记时必须说清是哪一种。
        """
        if not self.model_calls:
            return None
        last = self.model_calls[-1]
        degraded = replace(
            last,
            is_degraded=True,
            error_code=last.error_code or ErrorCode.TRACE_OUTPUT_UNUSABLE.value,
            error_message=reason or last.error_message,
        )
        self.model_calls[-1] = degraded
        return degraded

    # —— 运行标记 ——

    def begin_run(self, label: str = "") -> dict[str, Any]:
        """开一次运行（追加一条运行标记）。

        一单可能跑好几趟（模型不可达 → 重试 → 降级恢复），每趟留一条运行标记，
        事后才知道「这一栏试了几次」。标记只追加，不改写。
        """
        run = {
            "run_index": len(self.runs) + 1,
            "label": label or self.label,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.runs.append(run)
        return run

    # —— 汇总与序列化 ——

    def summary(self) -> dict[str, Any]:
        """轨迹汇总（一眼看完整单跑了多少趟、烧了多少 token、有没有降级）。"""
        return {
            "tool_call_count": len(self.tool_calls),
            "model_call_count": len(self.model_calls),
            "degraded_tool_calls": sum(1 for item in self.tool_calls if item.is_degraded),
            "degraded_model_calls": sum(1 for item in self.model_calls if item.is_degraded),
            "total_tool_elapsed_ms": round(sum(item.elapsed_ms for item in self.tool_calls), 3),
            "total_model_elapsed_ms": round(sum(item.elapsed_ms for item in self.model_calls), 3),
            "total_tokens": sum(item.total_tokens for item in self.model_calls),
            "run_count": len(self.runs),
        }

    def to_dict(self, *, case_digest: str = "", audit: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        """轨迹文档（落盘形状）。"""
        return {
            "trace_format_version": TRACE_FORMAT_VERSION,
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "submit_version": self.submit_version,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "case_digest": case_digest,
            "runs": [dict(run) for run in self.runs],
            "tool_calls": [item.to_dict() for item in self.tool_calls],
            "model_calls": [item.to_dict() for item in self.model_calls],
            "summary": self.summary(),
            "audit": dict(audit or {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TraceCollector":
        """由落盘形状还原收集器（供事后复盘：轨迹 → 候选与出处）。"""
        payload = dict(data or {})
        collector = cls(
            inpatient_no=str(payload.get("inpatient_no", "") or ""),
            case_no=str(payload.get("case_no", "") or ""),
            submit_version=int(payload.get("submit_version", 1) or 1),
        )
        for item in payload.get("tool_calls", []) or []:
            collector.tool_calls.append(ToolCallRecord.from_dict(item))
        for item in payload.get("model_calls", []) or []:
            collector.model_calls.append(ModelCallRecord.from_dict(item))
        for run in payload.get("runs", []) or []:
            collector.runs.append(dict(run))
        collector._tool_seq = len(collector.tool_calls)
        collector._model_seq = len(collector.model_calls)
        return collector

    def merge_from(self, previous: "TraceCollector") -> None:
        """并入同一单此前的轨迹（同住院号 + 同提交版本的多次运行）。"""
        self.tool_calls = list(previous.tool_calls) + list(self.tool_calls)
        self.model_calls = list(previous.model_calls) + list(self.model_calls)
        self.runs = list(previous.runs) + list(self.runs)
        self._tool_seq = len(self.tool_calls)
        self._model_seq = len(self.model_calls)


# —— 带轨迹的模型网关 ——


class TracedGateway:
    """包在模型网关外层的轨迹记录器。

    业务层仍然只认「一个网关」，只是这一个会顺手把每次调用记进
    :class:`TraceCollector`。记录发生在**网关外层**，因此：

    - 调用成功 → 记下用量、请求 id、输入 / 输出摘要哈希、**这一趟试了几次**；
    - 调用失败（端点不可达 / 超时 / 4xx / 5xx / 结构化校验失败）→ 记下
      ``is_degraded=true`` 与错误码，**再把异常原样抛出** ——
      降级路径（只给原文候选片段、不选值）仍由工具层决定，网关不替它做主。

    网关不替业务层判断「这次结果能不能用」：那属于工具与编排的职责。

    **元数据只采一处**：网关已经在 ``ModelReply.metadata`` 里算好了耗时、
    token、请求 id 与摘要哈希，本类直接取用（网关没给元数据时才回落到本地
    估算）。这样「轨迹里写的」与「网关算的」永远是同一份数，不会两处口径
    对不上。
    """

    def __init__(
        self,
        gateway: Any,
        collector: TraceCollector,
        *,
        tool: str = "",
        field_name: str = "",
    ) -> None:
        self.gateway = gateway
        self.collector = collector
        self.tool = tool
        self.field_name = field_name

    def complete(
        self,
        messages: Sequence[Any],
        *,
        tools: Optional[Sequence[Any]] = None,
        response_schema: Any = None,
        temperature: Optional[float] = None,
    ) -> Any:
        """调一次模型，并把这一次调用记进轨迹。"""
        endpoint = ""
        model = ""
        config = getattr(self.gateway, "config", None)
        if config is not None:
            endpoint = str(getattr(config, "endpoint", lambda: "")() or "")
            model = str(getattr(config, "model", "") or "")
        input_digest = digest_of(
            {
                "messages": _message_summary(messages),
                "tools": _tool_summary(tools),
                "response_schema": getattr(response_schema, "__name__", "") or "",
                "temperature": temperature,
            }
        )

        started = time.perf_counter()
        try:
            reply = self.gateway.complete(
                messages,
                tools=tools,
                response_schema=response_schema,
                temperature=temperature,
            )
        except ExtractionError as err:
            self.collector.record_model(
                tool=self.tool,
                field_name=self.field_name,
                model=str(err.context.get("model") or model),
                endpoint=endpoint,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                input_digest=input_digest,
                attempt_count=int(err.context.get("attempts", 1) or 1),
                is_degraded=True,
                error_code=err.code.value,
                error_message=err.message,
            )
            raise
        except Exception as err:  # noqa: BLE001 - 兜底也要留痕，异常原样抛出
            self.collector.record_model(
                tool=self.tool,
                field_name=self.field_name,
                model=model,
                endpoint=endpoint,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                input_digest=input_digest,
                is_degraded=True,
                error_code=ErrorCode.MODEL_CONNECT_FAILED.value,
                error_message=f"{type(err).__name__}: {err}",
            )
            raise

        usage = getattr(reply, "usage", None)
        data = getattr(reply, "data", None)
        content = getattr(reply, "content", "") or ""
        meta = getattr(reply, "metadata", None)
        self.collector.record_model(
            tool=self.tool,
            field_name=self.field_name,
            model=str(getattr(reply, "model", "") or model),
            endpoint=str(getattr(meta, "endpoint", "") or endpoint),
            request_id=str(
                getattr(meta, "request_id", "") or getattr(reply, "request_id", "") or ""
            ),
            elapsed_ms=float(
                getattr(meta, "elapsed_ms", 0.0)
                or round((time.perf_counter() - started) * 1000, 3)
            ),
            prompt_tokens=int(
                getattr(meta, "prompt_tokens", 0)
                or getattr(usage, "prompt_tokens", 0)
                or 0
            ),
            completion_tokens=int(
                getattr(meta, "completion_tokens", 0)
                or getattr(usage, "completion_tokens", 0)
                or 0
            ),
            total_tokens=int(
                getattr(meta, "total_tokens", 0) or getattr(usage, "total_tokens", 0) or 0
            ),
            input_digest=str(getattr(meta, "input_digest", "") or input_digest),
            output_digest=str(
                getattr(meta, "output_digest", "")
                or digest_of(data if data is not None else content)
            ),
            finish_reason=str(
                getattr(meta, "finish_reason", "")
                or getattr(reply, "finish_reason", "")
                or ""
            ),
            attempt_count=int(getattr(meta, "attempt_count", 1) or 1),
            is_degraded=False,
        )
        return reply


def _message_summary(messages: Sequence[Any]) -> list[dict[str, Any]]:
    """消息摘要：**只留角色与内容哈希，不留原文**。

    原文留在病历包里；轨迹要能外发做质量复盘，带着原文就等于把病历内容再
    复制一份出去。
    """
    items: list[dict[str, Any]] = []
    for message in messages or []:
        if isinstance(message, Mapping):
            role = str(message.get("role", "") or "")
            content = str(message.get("content", "") or "")
        else:
            role = str(getattr(message, "role", "") or "")
            content = str(getattr(message, "content", "") or "")
        items.append({"role": role, "content_digest": digest_of(content)})
    return items


def _tool_summary(tools: Optional[Sequence[Any]]) -> list[str]:
    """工具清单摘要（只要工具名，不带整份 schema）。"""
    names: list[str] = []
    for spec in tools or []:
        if isinstance(spec, Mapping):
            function = spec.get("function") or {}
            name = function.get("name") if isinstance(function, Mapping) else None
        else:
            function = getattr(spec, "function", None)
            name = getattr(function, "name", None) if function is not None else None
        names.append(str(name or ""))
    return sorted(names)


# —— 落盘 ——


@dataclass(frozen=True)
class TraceArtifacts:
    """一批落盘产物（轨迹 + 审计行）。"""

    trace_path: Path
    audit_path: Optional[Path]
    inpatient_no: str
    submit_version: int
    audit_rows: int = 0
    tool_call_count: int = 0
    model_call_count: int = 0
    degraded_model_calls: int = 0


def trace_filename(inpatient_no: str, submit_version: int) -> str:
    """轨迹文件名（带住院号 + 提交版本）。"""
    return f"trace-{safe_name_part(inpatient_no)}-v{int(submit_version)}.json"


def audit_filename(inpatient_no: str, submit_version: int) -> str:
    """审计行文件名（与轨迹同名族，便于成对取用）。"""
    return f"audit-{safe_name_part(inpatient_no)}-v{int(submit_version)}.csv"


def save_trace_batch(
    collector: TraceCollector,
    out_dir: Path,
    *,
    inpatient_no: str,
    submit_version: int = 1,
    ledger: Any = None,
    case_digest: str = "",
) -> TraceArtifacts:
    """把轨迹与逐字段审计行**同批**落盘。

    文件名带住院号与提交版本（与幂等键同源）：同一单的轨迹与审计行因此
    永远成对，不会出现「拿了审计行却对不上轨迹」。

    同住院号 + 同提交版本的**再次运行**会并进同一份轨迹（轨迹是累积的
    审计线索，不是单次快照）—— 模型不可达 → 重试 → 降级恢复，这三趟在轨迹里
    各留一条，事后数得清「这一栏试了几次」。

    ``ledger`` 传了就同批写审计行 CSV；没传则轨迹里的 ``audit.rows`` 记 0 并
    在 ``audit.file`` 留空 —— 明确写「本批无审计行」，而不是悄悄不写。
    """
    identifier = str(inpatient_no or "").strip()
    if not identifier:
        raise ExtractionError(
            ErrorCode.TRACE_IDENTITY_MISSING,
            "轨迹落盘缺住院号：没有权威主键的轨迹事后对不上是哪一单",
            inpatient_no=inpatient_no,
        )
    version = int(submit_version)
    if version <= 0:
        raise ExtractionError(
            ErrorCode.TRACE_VERSION_INVALID,
            "轨迹落盘的提交版本非法：必须是正整数",
            submit_version=submit_version,
        )

    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    trace_path = target / trace_filename(identifier, version)

    # 同单同版本的历次运行并进同一份轨迹。
    if trace_path.exists():
        try:
            previous = TraceCollector.from_dict(json.loads(trace_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            # 旧轨迹读不动时不静默覆盖：换一份带摘要的新文件名，原文件留着。
            trace_path = target / f"{trace_path.stem}-{digest_of(trace_path.read_bytes())}.json"
            previous = TraceCollector(inpatient_no=identifier, submit_version=version)
        collector.merge_from(previous)

    collector.inpatient_no = identifier
    collector.submit_version = version

    audit_path: Optional[Path] = None
    audit_rows = 0
    if ledger is not None:
        audit_path = target / audit_filename(identifier, version)
        ledger.to_csv(audit_path)
        audit_rows = len(ledger)

    document = collector.to_dict(
        case_digest=case_digest,
        audit={
            "file": audit_path.name if audit_path is not None else "",
            "rows": audit_rows,
        },
    )
    trace_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    summary = collector.summary()
    return TraceArtifacts(
        trace_path=trace_path,
        audit_path=audit_path,
        inpatient_no=identifier,
        submit_version=version,
        audit_rows=audit_rows,
        tool_call_count=int(summary["tool_call_count"]),
        model_call_count=int(summary["model_call_count"]),
        degraded_model_calls=int(summary["degraded_model_calls"]),
    )


def build_extraction_trace(
    case: Any,
    state: Any,
    guardrail: Mapping[str, Any],
) -> dict[str, Any]:
    """取材轨迹文档（CLI 运维通道与桌面界面共用同一份形状）。

    形状里带 ``case`` 与 ``candidates`` —— 复盘（``ops/replay.py``）靠这两样
    重建字段候选与出处，不必重跑取材；``converged`` / ``order_state`` /
    ``gap_fields`` 让「这一单收没收敛、卡在哪」在轨迹里一眼可见。

    为什么放在这里而不是 CLI 里：CLI 的 ``extract`` / ``run`` / ``export``
    三个子命令与桌面界面的三件套导出**要落同一份轨迹**。两份实现迟早会长得
    不一样，而长得不一样的轨迹没人敢拿去复盘 —— 所以只有这一份实现。
    """
    return {
        "case": case.to_dict(),
        "converged": state.converged,
        "order_state": state.order_state.value,
        "gap_fields": list(state.gap_fields),
        "blocked_fields": list(state.blocked_fields),
        "rounds": state.round_index,
        "node_trace": list(state.node_trace),
        "tool_calls": list(state.tool_calls),
        "blocked_candidates": list(state.blocked_candidates),
        "conflicts": list(state.conflicts),
        "source_conflicts": list(state.source_conflicts),
        "consistency_states": dict(state.consistency_states),
        "guardrail": dict(guardrail),
        # 每栏的最终三态（每栏一种）：轨迹里留一份，事后复盘不必再推一遍。
        "field_outcomes": {
            name: outcome.to_dict() for name, outcome in state.field_outcomes().items()
        },
        "context": [
            {
                "round": entry.round_index,
                "node": entry.node,
                "kind": entry.kind,
                "field": entry.field_name,
                "tool": entry.tool_name,
                "status": entry.status,
                "detail": entry.detail,
            }
            for entry in state.context
        ],
        "candidates": [item.to_dict() for item in state.candidates],
    }


__all__ = [
    "DIGEST_LENGTH",
    "TRACE_FORMAT_VERSION",
    "ModelCallRecord",
    "ToolCallRecord",
    "TraceArtifacts",
    "TraceCollector",
    "TracedGateway",
    "audit_filename",
    "build_extraction_trace",
    "digest_of",
    "safe_name_part",
    "save_trace_batch",
    "trace_filename",
]
