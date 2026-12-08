"""按名派发：模型给出工具名 → 注册表查表 → 执行 → 出参回灌下一轮上下文。

机制来源（``github_ref/MedRAX/medrax/agent/agent.py``）：

- ``:133-166`` ``execute_tools`` —— 逐个取出模型给的工具调用，按名字键派发
  （``self.tools[call["name"]].invoke(call["args"])``），把结果包成
  ``ToolMessage`` 回灌上下文；
- ``:148-151`` 非法工具名的处置 —— 源实现只打印一行 ``invalid tool, please
  retry``，然后把这句话当成工具结果回灌；**没有重试上限**，模型可以一直叫错
  名字，源实现既不报错也不留痕。

与源实现的三处差别（都往「院内可核对、不静默」的方向走）：

1. **非法工具名不再是一句口头禅**：源实现回灌的是字符串 ``invalid tool,
   please retry``，模型看不见「到底有哪些工具可用」；本轮回灌带错误码、带
   可见工具清单的结构化失败，模型知道该改叫什么。
2. **重试有上限**：源实现没有上限；本轮每个工具名的重试次数上限为
   ``MAX_DISPATCH_RETRIES``（2），用尽即把整单标为**可恢复失败**（E2003），
   而不是继续空转。
3. **工具异常不吞**：源实现把工具异常直接抛回给模型；本轮捕获成该工具的
   **字段级 failed**（错误码 E2002 + 异常类型与原文），其余工具继续跑；
   异常对象原样挂在结果上（``outcome.cause``），调用方要重抛随时能重抛。

派发与重试的三类结果：

============================  ==========================================  ==================
情形                          处置                                        字段三态
============================  ==========================================  ==================
合法工具名                    执行 → 出参回灌上下文                        由工具声明
非法工具名 / 入参不合规      给重试机会（≤2 次），回灌「请改用什么」        暂不动
重试用尽                      E2003 → 整单标为可恢复失败                    落 failed
工具抛异常 / 出参违约         该工具 failed，其余工具继续                  落 failed
============================  ==========================================  ==================

**可重试与不可重试的划线**：只有「模型自己下一轮能改对」的错误才给重试机会 ——
工具名不存在（E2001）、工具已被白名单裁掉（E2006）、入参不合规（E2004）。
工具真的跑不动了（异常 E2002、出参违约 E2005）不给重试：重试同一个跑不动的
工具只是把失败重演一遍，失败即刻落字段级 ``failed``，让编码员看见它。

**为什么失败不能写成 absent**：``absent`` 是「来源中确无」，是可以按「-」提交
并附说明的合法终态；``failed`` 是「没取到」，是阻塞项。派发失败属于后者 ——
把它写成 absent，等于让一个查不到的字段以「确实没有」的样子混进提交体。

**为什么整单标为「可恢复失败」时不推进状态**：``rejected`` 在整单态里只从
``submitted`` 进入，专指平台回执拒收；取材阶段的重试耗尽不是平台拒收，因此
用 ``mark_blocked`` 登记错误码与原因，**状态停在原地**（通常是 ``extracting``），
等人或等下一轮重来。误推进状态等于让界面上把这单显示成「已在处理」。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from ..errors import ErrorCode, ExtractionError
from ..models import CasePackage, FailureCause, FieldCandidate, FieldStatus
from ..tools.base import ToolResult
from .registry import ToolRegistry
from .tool_binding import AgentContext, BoundToolCall

# 每个工具名的重试次数上限（源实现没有上限）
MAX_DISPATCH_RETRIES = 2

# 可由模型自己纠正的错误：给一次重试机会
RETRYABLE_CODES = frozenset(
    {
        ErrorCode.TOOL_UNKNOWN,
        ErrorCode.TOOL_NOT_WHITELISTED,
        ErrorCode.TOOL_ARGS_INVALID,
    }
)


@dataclass
class DispatchOutcome:
    """一次派发的结果。

    ``status`` 是**字段级**三态；``retry_requested`` 表示「这一轮请模型改一改
    再来」；``exhausted`` 表示重试已用尽、整单已被标为可恢复失败。
    """

    call_id: str
    tool_name: str
    field_name: str
    status: FieldStatus
    candidates: list[FieldCandidate] = field(default_factory=list)
    error_code: str = ""
    message: str = ""
    retry_count: int = 0
    retry_requested: bool = False
    exhausted: bool = False
    tool_invoked: bool = False
    cause: Optional[BaseException] = None

    @property
    def failed(self) -> bool:
        """是否失败支。"""
        return self.status is FieldStatus.FAILED

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool_name,
            "field": self.field_name,
            "status": self.status.value,
            "candidates": [c.to_dict() for c in self.candidates],
            "error": self.error_code,
            "message": self.message,
            "retry": self.retry_count,
            "retry_requested": self.retry_requested,
            "exhausted": self.exhausted,
            "tool_invoked": self.tool_invoked,
        }


def ensure_field_candidates(
    field_name: str,
    tool_name: str,
    result: ToolResult,
    payload: list[FieldCandidate],
) -> list[FieldCandidate]:
    """把工具级三态落成**字段级**三态。

    工具声明 ``absent`` / ``failed`` 时常常带空 payload（「这个来源里查不到」
    或「这个来源取数失败」）。编排层知道这次调用是为哪个字段安排的，因此由它
    补一条该字段的三态候选：

    - ``absent`` → 该字段在此来源中确无（可按「-」提交并附说明，不是缺口）；
    - ``failed`` → 该字段取材失败（是阻塞项，不得被 absent 盖住）。

    没有这一步，工具声明的「确无 / 失败」会只留在工具出参里，字段三态在
    上下文里就丢了，收敛判定只能靠「有没有候选值」猜，把失败猜成缺字段。
    """
    if result.analysis_status is FieldStatus.FILLED:
        return payload
    if any(candidate.field_name == field_name for candidate in payload):
        return payload

    metadata = result.metadata
    if result.analysis_status is FieldStatus.ABSENT:
        reason = str(metadata.get("reason") or "来源中确无")
        return payload + [
            FieldCandidate(
                field_name=field_name,
                value=None,
                status=FieldStatus.ABSENT,
                basis="",
                source_tool=tool_name,
                note=f"来源中确无：{reason}",
            )
        ]

    error_code = str(metadata.get("error_code") or ErrorCode.TOOL_FAILED.value)
    reason = str(metadata.get("reason") or "取材失败")
    cause = _failure_cause_of(metadata)
    return payload + [
        FieldCandidate(
            field_name=field_name,
            value=None,
            status=FieldStatus.FAILED,
            basis="",
            source_tool=tool_name,
            note=f"{_failure_note_prefix(cause)}：[{error_code}] {reason}",
            failure_cause=cause,
        )
    ]


def _failure_cause_of(metadata: dict[str, Any]) -> FailureCause:
    """工具出参里的失败成因。

    工具已经知道自己是「取值失败」还是「出处失效」（锚点工具会把
    ``failure_cause`` 写进出参），编排层只做**搬运**，不自己判断 ——
    两处各判一次就会漂移。
    """
    raw = str(metadata.get("failure_cause") or "")
    if raw:
        try:
            return FailureCause(raw)
        except ValueError:
            pass
    return FailureCause.EXTRACTION


def _failure_note_prefix(cause: FailureCause) -> str:
    """失败候选的说明前缀（与界面文案同源，避免两处措辞不一致）。"""
    return "出处失效" if cause is FailureCause.PROVENANCE else "取材失败"


class ToolDispatcher:
    """按名派发器：把模型给出的工具调用变成字段级候选并回灌上下文。

    用法::

        dispatcher = ToolDispatcher(registry, AgentContext(), case)
        for outcome in dispatcher.dispatch_all(calls):
            ...  # outcome.status / outcome.error_code / outcome.retry_requested

    派发结果同时落在三处，供不同用途消费：

    - ``outcome`` —— 这一次调用的成败与三态；
    - ``dispatcher.candidates`` —— 字段级三态候选（供编排层与审计层消费）；
    - ``dispatcher.trace`` —— 逐次派发留痕（供轨迹落盘与事后复盘）。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        context: AgentContext,
        case: CasePackage,
        *,
        max_retries: int = MAX_DISPATCH_RETRIES,
        order_machine: Any = None,
    ) -> None:
        self.registry = registry
        self.context = context
        self.case = case
        self.max_retries = max_retries
        self.order_machine = order_machine
        self.candidates: list[FieldCandidate] = []
        self.trace: list[dict[str, Any]] = []
        self.recoverable_failure = False
        self.failure_error_code = ""
        self.failure_reason = ""
        self._retry_counts: dict[str, int] = {}

    # —— 派发 ——

    def dispatch(self, call: BoundToolCall) -> DispatchOutcome:
        """按名派发一次工具调用。"""
        started = time.perf_counter()
        field_name = resolve_field_name(call)

        try:
            tool = self.registry.get(call.name)
        except ExtractionError as err:
            # 工具名不存在 / 被白名单裁掉：模型下一轮能改对 → 给重试机会
            return self._reject(call, err, field_name, started)

        try:
            result = tool.invoke(call.args, self.case)
        except ExtractionError as err:
            if err.code in RETRYABLE_CODES:
                # 入参不合规：模型下一轮能改对 → 给重试机会
                return self._reject(call, err, field_name, started)
            # 出参违约：工具跑完了但说话不算数 → 直接落失败，不重试
            return self._fail(call, err, field_name, started)
        except Exception as err:  # 工具异常不吞：转成该工具的 failed
            return self._fail(call, err, field_name, started)

        payload = ensure_field_candidates(field_name, call.name, result, list(result.payload))
        self.candidates.extend(payload)
        self.context.add_tool_result(call, ToolResult(payload=list(payload), metadata=dict(result.metadata)))

        outcome = DispatchOutcome(
            call_id=call.id,
            tool_name=call.name,
            field_name=field_name,
            status=result.analysis_status,
            candidates=payload,
            tool_invoked=True,
        )
        self._append_trace(outcome, started)
        return outcome

    def dispatch_all(self, calls: Sequence[BoundToolCall]) -> list[DispatchOutcome]:
        """派发一轮里的全部工具调用。

        一个工具抛异常或重试耗尽，**不打断**其余工具：已经取到的候选要留住，
        没取到的要显式落 failed。
        """
        return [self.dispatch(call) for call in calls]

    def dispatch_reply(self, reply: Any, binding: Any) -> list[DispatchOutcome]:
        """从模型回包派发一轮工具调用（模型给出工具名 → 派发 → 回灌）。"""
        return self.dispatch_all(binding.parse_tool_calls(reply))

    # —— 拒绝（可重试） ——

    def _reject(
        self,
        call: BoundToolCall,
        err: ExtractionError,
        field_name: str,
        started: float,
    ) -> DispatchOutcome:
        """模型这一步没走对：工具名不认识 / 入参不合规。

        重试次数用尽之前只**要求重试**，不落字段级 failed —— 模型下一轮可能
        就叫对了；提前落 failed 会把一个后来取到值的字段也算成失败阻塞项。
        重试次数用尽才是整单的可恢复失败。
        """
        count = self._retry_counts.get(call.name, 0)
        visible = "、".join(self.registry.visible_names()) or "（当前无可用工具）"

        if count < self.max_retries:
            count += 1
            self._retry_counts[call.name] = count
            error_code = err.code.value
            message = (
                f"[{error_code}] {err.message}；请改用可用工具重试"
                f"（可用工具：{visible}；已重试 {count}/{self.max_retries} 次）"
            )
            outcome = DispatchOutcome(
                call_id=call.id,
                tool_name=call.name,
                field_name=field_name,
                status=FieldStatus.FAILED,
                error_code=error_code,
                message=message,
                retry_count=count,
                retry_requested=True,
                cause=err,
            )
            self._echo_failure(call, error_code, message)
            self._append_trace(outcome, started)
            return outcome

        error_code = ErrorCode.TOOL_RETRY_EXHAUSTED.value
        message = (
            f"[{error_code}] 工具名「{call.name}」重试 {count} 次仍不可用"
            f"（原始错误 {err.code.value}：{err.message}），整单标为可恢复失败。"
        )
        outcome = DispatchOutcome(
            call_id=call.id,
            tool_name=call.name,
            field_name=field_name,
            status=FieldStatus.FAILED,
            error_code=error_code,
            message=message,
            retry_count=count,
            exhausted=True,
            cause=err,
        )
        self._record_field_failure(call, field_name, error_code, message)
        self._echo_failure(call, error_code, message)
        self._mark_recoverable_failure(error_code, message)
        self._append_trace(outcome, started)
        return outcome

    # —— 失败（不可重试） ——

    def _fail(
        self,
        call: BoundToolCall,
        err: BaseException,
        field_name: str,
        started: float,
    ) -> DispatchOutcome:
        """工具跑不动了：异常或出参违约 → 该工具落 failed，其余工具继续。

        异常**不吞**：类型与原文写进错误码上下文与候选说明，原异常对象挂在
        ``outcome.cause`` 上，调用方要重抛随时能重抛。
        """
        if isinstance(err, ExtractionError):
            error_code = err.code.value
            reason = err.message
        else:
            error_code = ErrorCode.TOOL_FAILED.value
            reason = f"{type(err).__name__}: {err}"

        message = f"[{error_code}] 取材工具「{call.name}」执行失败：{reason}"
        outcome = DispatchOutcome(
            call_id=call.id,
            tool_name=call.name,
            field_name=field_name,
            status=FieldStatus.FAILED,
            error_code=error_code,
            message=message,
            cause=err,
        )
        self._record_field_failure(call, field_name, error_code, message)
        self._echo_failure(call, error_code, message)
        self._append_trace(outcome, started)
        return outcome

    # —— 内部 ——

    def _record_field_failure(
        self,
        call: BoundToolCall,
        field_name: str,
        error_code: str,
        message: str,
    ) -> None:
        """落一条字段级 failed 候选（绝不写成 absent）。"""
        candidate = FieldCandidate(
            field_name=field_name,
            value=None,
            status=FieldStatus.FAILED,
            basis="",
            source_tool=call.name,
            note=f"取材失败：{message}",
        )
        self.candidates.append(candidate)
        self.context.append_candidates([candidate])

    def _echo_failure(self, call: BoundToolCall, error_code: str, message: str) -> None:
        """把失败回灌上下文：模型下一轮看得见自己错在哪。"""
        self.context.add_tool_result(call, ToolResult.failed(error_code, message))

    def _mark_recoverable_failure(self, error_code: str, reason: str) -> None:
        """整单标为可恢复失败（登记错误码与原因，**不推进状态**）。

        ``rejected`` 在整单态里只从 ``submitted`` 进入，专指平台回执拒收；
        取材阶段的重试耗尽不是平台拒收，因此用 ``mark_blocked`` 登记，
        状态停在原地等人或等下一轮重来。
        """
        self.recoverable_failure = True
        self.failure_error_code = error_code
        self.failure_reason = reason
        if self.order_machine is not None:
            self.order_machine.mark_blocked(error_code, reason)

    def _append_trace(self, outcome: DispatchOutcome, started: float) -> None:
        self.trace.append(
            {
                "call_id": outcome.call_id,
                "tool": outcome.tool_name,
                "field": outcome.field_name,
                "status": outcome.status.value,
                "error": outcome.error_code or None,
                "message": outcome.message,
                "retry": outcome.retry_count,
                "retry_requested": outcome.retry_requested,
                "exhausted": outcome.exhausted,
                "tool_invoked": outcome.tool_invoked,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            }
        )


def resolve_field_name(call: BoundToolCall) -> str:
    """这次调用服务的是哪个字段。

    模型只给工具名与参数，字段名通常在参数里（``field_name``）。取不到时
    退回工具名 —— 失败候选仍会带工具名，不会静默丢掉这条失败。
    """
    if call.field_name.strip():
        return call.field_name.strip()
    for key in ("field_name", "字段名", "field"):
        value = call.args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return call.name
