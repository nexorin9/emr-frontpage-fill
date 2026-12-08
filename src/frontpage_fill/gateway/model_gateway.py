"""单一模型网关：OpenAI-compatible 协议，配置面全走环境变量。

业务层（取材工具、守门规则、状态机、界面）**只认这一个网关**，不直接 import
任何厂商 SDK —— 厂商协议只出现在本模块内部，将来换院内自建端点、本地模型或
云服务，业务代码一行不动。

**为什么是「单一」而不是「按厂商各写一个」**：本产品 ``ai_role=core``，模型只
做「给候选 + 给理由」，取值与否由人决定。若业务层直接调厂商 SDK，那么换端点
就要动业务代码，而「换了端点之后模型输出格式变了」这类故障会散落在业务各层，
最后没人说得清是哪一次调用出的问题。收敛到一个网关后，协议差异集中在一处，
出问题时轨迹里能一次看全。

**配置面**（与参考实现同构：源产品从 ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL``
读环境变量注入模型客户端，见 ``github_ref/MedRAX/main.py:113-120``；本轮换成
院内可读的 ``CF_MODEL_*`` 前缀）：

===========================  ============================================
环境变量                     含义
===========================  ============================================
``CF_MODEL_BASE_URL``        端点根地址（必填）
``CF_MODEL_API_KEY``         凭据（必填）
``CF_MODEL_NAME``            模型名（必填）
``CF_MODEL_TIMEOUT``         秒级超时，默认 30
``CF_MODEL_TEMPERATURE``     采样温度，默认 0.0（要可复现就别乱调）
``CF_MODEL_MAX_RETRIES``     5xx 退避重试上限，默认 2
===========================  ============================================

代码内**不出现**任何端点 / 令牌字面量：全部来自环境变量，缺失时显式报错并
点名缺哪一项（``E5001``）。

**结构化输出**：字段取值要求 JSON schema 严格模式。解析失败归类为
``E5006`` 且上下文标 ``failure_kind=structured_validation_failed``，
**不做正则兜底** —— 用正则从一段自然话里「捞」一个 JSON，捞出来的东西看着像
值，其实来源不明，写进病案首页是不可接受的。

**四类 HTTP 错误语义**（连接超时 / 读取超时 / 4xx / 5xx）**分开成不同错误码**，
不让「超时」和「被拒」在业务层看起来是同一件事：

============================  ==========  ==================================
错误码                        重试        理由
============================  ==========  ==================================
``E5002`` 连接不可达 / 连接超时  不重试      端点本身不通，再试也是不通
``E5003`` 读取超时             不重试      读取超时与连接超时的下一步不同
``E5004`` HTTP 4xx            **不重试**  请求被拒，重试只会把错误放大
``E5005`` HTTP 5xx            退避 ≤2 次  服务端临时故障，重试有意义
============================  ==========  ==================================

退避策略沿用参考产品的写法（``github_ref/MedRAX/quickstart.py:52`` 的
``@retry(wait=wait_exponential(...), stop=stop_after_attempt(3))``）：
**指数退避 + 最多 3 次调用**（首发 1 次 + 重试 ≤2 次）。本轮把它落成网关
自己的实现，不引第三方重试库 —— 病区机器上少一个依赖少一份安装事故。

**可审计调用元数据**：每次调用都产出一份 :class:`CallMetadata`（模型 / 端点 /
耗时 / token 数 / 请求 id / 输入摘要哈希 / 结构化结果哈希 / 是否降级 / 试了几次），
随取材轨迹同批落盘。网关是唯一发起模型调用的地方，因此元数据只需在一处采集。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional, Sequence, Type, Union

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..digest import digest_of
from ..errors import ErrorCode, ExtractionError

# —— 环境变量名（真源在此，配置面与文档都从这里长出来）——
ENV_BASE_URL = "CF_MODEL_BASE_URL"
ENV_API_KEY = "CF_MODEL_API_KEY"
ENV_MODEL_NAME = "CF_MODEL_NAME"
ENV_TIMEOUT = "CF_MODEL_TIMEOUT"
ENV_TEMPERATURE = "CF_MODEL_TEMPERATURE"
ENV_MAX_RETRIES = "CF_MODEL_MAX_RETRIES"
ENV_BACKOFF_BASE_SECONDS = "CF_MODEL_BACKOFF_BASE_SECONDS"
ENV_BACKOFF_MAX_SECONDS = "CF_MODEL_BACKOFF_MAX_SECONDS"

#: OpenAI-compatible 的对话补全路径（相对 ``base_url``）。
CHAT_COMPLETIONS_PATH = "/chat/completions"

#: 必填环境变量（缺任何一项都直接拒，不给「先跑起来再说」的机会）。
REQUIRED_ENV_VARS: tuple[str, ...] = (ENV_BASE_URL, ENV_API_KEY, ENV_MODEL_NAME)

#: 结构化输出失败的归类标签（写进错误上下文，事后一眼分得清是「协议不合规」
#: 还是「模型给的结构化内容不合规」）。
FAILURE_KIND_STRUCTURED = "structured_validation_failed"
FAILURE_KIND_PROTOCOL = "protocol_violation"


# —— 配置面 ——


class GatewayConfig(BaseModel):
    """模型网关配置。

    配置只从环境变量长出来；本模型不提供「在代码里写死端点」的口子，
    避免某天有人为了跑通测试把生产端点抄进源码。
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str
    api_key: str
    model: str
    timeout: float = 30.0
    temperature: float = 0.0
    max_retries: int = 2
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 8.0

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
    ) -> "GatewayConfig":
        """从环境变量读配置。

        缺失项一次性全部点名（而不是报第一个就退出）：信息科配一次端点要
        来回试好几轮，把缺的项目一次列全能省掉几轮往返。
        """
        source: Mapping[str, str] = os.environ if env is None else env

        missing = [
            name
            for name in REQUIRED_ENV_VARS
            if not str(source.get(name, "") or "").strip()
        ]
        if missing:
            raise ExtractionError(
                ErrorCode.MODEL_CONFIG_INVALID,
                "模型网关配置缺失",
                missing=list(missing),
                required=list(REQUIRED_ENV_VARS),
                hint="复制 .env.example 为 .env 后填写；缺项一律不猜默认值",
            )

        timeout = _read_number(source, ENV_TIMEOUT, 30.0, cast=float)
        temperature = _read_number(source, ENV_TEMPERATURE, 0.0, cast=float)
        max_retries = _read_number(source, ENV_MAX_RETRIES, 2, cast=int)
        backoff_base = _read_number(source, ENV_BACKOFF_BASE_SECONDS, 0.5, cast=float)
        backoff_max = _read_number(source, ENV_BACKOFF_MAX_SECONDS, 8.0, cast=float)

        if max_retries < 0:
            raise ExtractionError(
                ErrorCode.MODEL_CONFIG_INVALID,
                f"模型网关配置项取值非法：{ENV_MAX_RETRIES}",
                variable=ENV_MAX_RETRIES,
                raw=max_retries,
                expected="非负整数（0 表示不重试）",
            )
        if backoff_base < 0 or backoff_max < 0:
            raise ExtractionError(
                ErrorCode.MODEL_CONFIG_INVALID,
                "模型网关退避时长取值非法：不能为负",
                variable=f"{ENV_BACKOFF_BASE_SECONDS} / {ENV_BACKOFF_MAX_SECONDS}",
                raw=f"{backoff_base} / {backoff_max}",
                expected="非负秒数",
            )

        return cls(
            base_url=str(source[ENV_BASE_URL]).strip(),
            api_key=str(source[ENV_API_KEY]).strip(),
            model=str(source[ENV_MODEL_NAME]).strip(),
            timeout=timeout,
            temperature=temperature,
            max_retries=max_retries,
            backoff_base_seconds=backoff_base,
            backoff_max_seconds=backoff_max,
        )

    def backoff_delay(self, attempt: int) -> float:
        """第 ``attempt`` 次失败后等多久再重试（指数退避，有上限）。

        ``attempt`` 从 1 起数：首发失败等 ``base``，第二次失败等 ``2 × base``，
        以此类推，单次等待不超过 ``backoff_max_seconds``。
        """
        if attempt < 1:
            attempt = 1
        delay = self.backoff_base_seconds * (2 ** (attempt - 1))
        return min(delay, self.backoff_max_seconds)

    def endpoint(self) -> str:
        """对话补全端点（``base_url`` 末尾斜杠会被吃掉，不出双斜杠）。"""
        return f"{self.base_url.rstrip('/')}{CHAT_COMPLETIONS_PATH}"


def _read_number(
    source: Mapping[str, str],
    name: str,
    default: Any,
    *,
    cast: Any,
) -> Any:
    """读一个数值型环境变量；写了但写坏了要显式报错，不能默默用默认值。"""
    raw = str(source.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        raise ExtractionError(
            ErrorCode.MODEL_CONFIG_INVALID,
            f"模型网关配置项取值非法：{name}",
            variable=name,
            raw=raw,
            expected=cast.__name__,
        ) from None


# —— 协议结构（OpenAI-compatible）——


class FunctionCall(BaseModel):
    """函数调用（OpenAI-compatible 形态）。

    ``arguments`` 是 **JSON 字符串**（不是已解析的对象）：这是协议的规定。
    解析不出来就是协议层结构不合规，归 ``E5006``，**不做正则兜底**。
    """

    model_config = ConfigDict(extra="ignore")

    name: str = ""
    arguments: str = ""


class ToolCallSpec(BaseModel):
    """模型给出的一次工具调用。"""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    type: str = "function"
    function: FunctionCall = Field(default_factory=FunctionCall)


class ChatMessage(BaseModel):
    """对话消息。

    ``tool_calls`` / ``tool_call_id`` / ``name`` 是回灌工具结果时必须带的三件套：
    模型要知道「哪次调用该回哪条结果」。缺了 ``tool_call_id``，模型无法把
    结果与自己的那次调用对上，追问就会答偏。
    """

    model_config = ConfigDict(extra="forbid")

    role: str
    content: str = ""
    tool_calls: Optional[list[ToolCallSpec]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


class ToolSpec(BaseModel):
    """工具声明（OpenAI-compatible 的 function 形态）。

    本轮只做**结构校验与透传**：把工具的 JSON Schema 下发给模型是任务 20 的
    职责；这里保证形状不坏，不替模型决定调哪个工具。
    """

    model_config = ConfigDict(extra="forbid")

    type: str = "function"
    function: dict[str, Any]

    @field_validator("function")
    @classmethod
    def _require_name(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not str(value.get("name", "") or "").strip():
            raise ValueError("function 声明缺少 name")
        return value


class JsonSchemaSpec(BaseModel):
    """结构化输出的 schema 段。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    schema_: dict[str, Any] = Field(alias="schema")
    strict: bool = True


class ResponseFormat(BaseModel):
    """结构化输出参数（``json_schema`` 严格模式）。"""

    model_config = ConfigDict(extra="forbid")

    type: str = "json_schema"
    json_schema: JsonSchemaSpec


class ChatCompletionRequest(BaseModel):
    """对话补全请求体。"""

    model_config = ConfigDict(extra="forbid")

    model: str
    messages: list[ChatMessage]
    temperature: float = 0.0
    stream: bool = False
    response_format: Optional[ResponseFormat] = None
    tools: Optional[list[ToolSpec]] = None


class ChatCompletionResponseMessage(BaseModel):
    """响应里的 assistant 消息。

    ``tool_calls`` 是模型要调工具时给出的调用清单；取值时由绑定层
    （``agent/tool_binding.py``）按 pydantic 契约逐条校验。
    """

    model_config = ConfigDict(extra="ignore")

    role: str = "assistant"
    content: Optional[str] = None
    tool_calls: list[ToolCallSpec] = Field(default_factory=list)


class ChatCompletionChoice(BaseModel):
    """候选分支。"""

    model_config = ConfigDict(extra="ignore")

    index: int = 0
    message: ChatCompletionResponseMessage
    finish_reason: Optional[str] = None


class ChatCompletionUsage(BaseModel):
    """用量。"""

    model_config = ConfigDict(extra="ignore")

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionResponse(BaseModel):
    """对话补全响应体。"""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    model: str = ""
    created: int = 0
    choices: list[ChatCompletionChoice] = Field(default_factory=list)
    usage: ChatCompletionUsage = Field(default_factory=ChatCompletionUsage)


# —— 网关出参 ——


@dataclass(frozen=True)
class CallMetadata:
    """一次模型调用的**可审计元数据**。

    「模型这一趟到底发生了什么」在源产品的普通调用路径里不留痕（源实现只在
    基准跑批的日志文件里记 duration 与 usage，见
    ``github_ref/MedRAX/quickstart.py:140-156``）。本轮把它做成**每一次调用
    都产出**的一等对象，随取材轨迹同批落盘：

    - ``model`` / ``endpoint`` —— 调的是谁、调的哪台；
    - ``elapsed_ms`` —— 这一趟耗时；
    - ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` —— 用量；
    - ``request_id`` —— 对端给的请求号，厂商侧排障时对得上；
    - ``input_digest`` —— 输入摘要哈希（**不含原文**）；
    - ``output_digest`` —— 结构化结果摘要哈希；
    - ``attempt_count`` —— 这一趟实际发了几次（5xx 退避重试会 >1）；
    - ``is_degraded`` / ``error_code`` —— 是否降级、为什么降级。

    失败路径（端点不可达 / 超时 / 4xx / 5xx / 结构化校验失败）不产出本对象，
    但同样的字段会写进异常的 ``context``，因此**失败的那一趟也留得住痕**。
    """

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
    http_status: int = 0
    is_degraded: bool = False
    error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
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
            "http_status": self.http_status,
            "is_degraded": self.is_degraded,
            "error_code": self.error_code,
        }


@dataclass(frozen=True)
class ModelReply:
    """一次模型调用的结果。

    ``data`` 只在请求了结构化输出且解析成功时才有值；解析失败会抛
    ``E5006``，**不会**给一个「差不多」的 dict 蒙混过关。

    ``tool_calls`` 是模型要调工具时给出的调用清单（协议层的原始形态）；
    交给哪个工具、参数合不合契约，由绑定层判定。

    ``metadata`` 是这一趟的可审计元数据（见 :class:`CallMetadata`）。
    """

    content: str
    data: Optional[dict[str, Any]]
    request_id: str
    model: str
    finish_reason: str
    usage: ChatCompletionUsage
    raw: dict[str, Any]
    tool_calls: tuple[ToolCallSpec, ...] = ()
    metadata: Optional[CallMetadata] = None


# —— 网关 ——


class ModelGateway:
    """唯一一处知道「模型是怎么调的」的地方。

    业务层只调 :meth:`complete`，拿到 :class:`ModelReply`。
    """

    def __init__(
        self,
        config: Optional[GatewayConfig] = None,
        *,
        client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.config = config if config is not None else GatewayConfig.from_env()
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=self.config.timeout,
            transport=transport,
            # 不走系统代理：提示词里带着病历原文片段，走个人机器上的
            # HTTP_PROXY 等环境变量等于把患者内容绕一圈。与报告接口
            # 适配器（adapters/report_api.py）同一口径。
            trust_env=False,
        )

    # —— 生命周期 ——

    def close(self) -> None:
        """关掉自建客户端（注入进来的不关）。"""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "ModelGateway":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # —— 请求构造 ——

    def build_request(
        self,
        messages: Sequence[Union[ChatMessage, Mapping[str, Any]]],
        *,
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
        response_schema: Optional[Type[BaseModel]] = None,
        temperature: Optional[float] = None,
    ) -> ChatCompletionRequest:
        """构造请求体。

        ``response_schema`` 给的是 pydantic 模型类：既用于下发 JSON Schema，
        也用于**回程校验** —— 模型返回的 JSON 必须能过这个模型的校验，
        否则整次调用判失败。
        """
        chat_messages: list[ChatMessage] = []
        for item in messages:
            if isinstance(item, ChatMessage):
                chat_messages.append(item)
            else:
                chat_messages.append(ChatMessage.model_validate(dict(item)))

        response_format: Optional[ResponseFormat] = None
        if response_schema is not None:
            response_format = ResponseFormat(
                json_schema=JsonSchemaSpec(
                    name=response_schema.__name__,
                    schema_=response_schema.model_json_schema(),
                    strict=True,
                )
            )

        tool_specs: Optional[list[ToolSpec]] = None
        if tools:
            tool_specs = [ToolSpec.model_validate(dict(spec)) for spec in tools]

        return ChatCompletionRequest(
            model=self.config.model,
            messages=chat_messages,
            temperature=(
                self.config.temperature if temperature is None else float(temperature)
            ),
            response_format=response_format,
            tools=tool_specs,
        )

    # —— 调用 ——

    def complete(
        self,
        messages: Sequence[Union[ChatMessage, Mapping[str, Any]]],
        *,
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
        response_schema: Optional[Type[BaseModel]] = None,
        temperature: Optional[float] = None,
    ) -> ModelReply:
        """发一次请求并解析回包。

        出参带 :class:`CallMetadata`：这一趟调了谁、花了多久、烧了多少 token、
        输入与结构化结果的摘要哈希、试了几次。轨迹层直接取它落盘，业务层
        不必自己记「这趟花了多久」。
        """
        request = self.build_request(
            messages,
            tools=tools,
            response_schema=response_schema,
            temperature=temperature,
        )
        payload = request.model_dump(by_alias=True, exclude_none=True)
        started = time.perf_counter()
        response, attempts = self._post(payload)
        reply = self.parse_response(response, response_schema=response_schema)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)

        metadata = CallMetadata(
            model=reply.model or self.config.model,
            endpoint=self.config.endpoint(),
            request_id=reply.request_id,
            elapsed_ms=elapsed_ms,
            prompt_tokens=reply.usage.prompt_tokens,
            completion_tokens=reply.usage.completion_tokens,
            total_tokens=reply.usage.total_tokens,
            input_digest=digest_of(payload),
            output_digest=digest_of(
                reply.data if reply.data is not None else reply.content
            ),
            finish_reason=reply.finish_reason,
            attempt_count=attempts,
            http_status=response.status_code,
            is_degraded=False,
        )
        return replace(reply, metadata=metadata)

    def _post(self, payload: Mapping[str, Any]) -> tuple[httpx.Response, int]:
        """发 HTTP 请求；四类失败分开成不同错误码，5xx 走指数退避重试。

        **重试矩阵**（为什么这样分）：

        - 4xx（请求被拒）：**不重试** —— 凭据错、模型名错、请求体不合规，重试
          只会把同一个错误放大成多次；
        - 5xx（服务端临时故障）：退避重试 ≤ ``max_retries`` 次，即最多
          ``1 + max_retries`` 次调用（默认 3 次），每次间隔指数增长；
        - 连接不可达 / 连接超时 / 读取超时：**不重试** —— 与 5xx 分开成各自
          的错误码，处置动作不同（前者查端点与网络策略，后者查服务端容量）。

        失败时错误上下文带 ``attempts`` / ``elapsed_ms`` / ``model`` /
        ``endpoint``，因此**失败的那一趟也留得住痕**。
        """
        url = self.config.endpoint()
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        started = time.perf_counter()
        attempts = 0
        backoffs: list[float] = []

        while True:
            attempts += 1
            try:
                response = self._client.post(
                    url,
                    json=dict(payload),
                    headers=headers,
                    timeout=self.config.timeout,
                )
            except httpx.ConnectTimeout:
                raise ExtractionError(
                    ErrorCode.MODEL_CONNECT_FAILED,
                    "模型网关连接超时",
                    endpoint=url,
                    model=self.config.model,
                    timeout=self.config.timeout,
                    attempts=attempts,
                    retryable=False,
                    elapsed_ms=self._elapsed_ms(started),
                ) from None
            except httpx.ReadTimeout:
                raise ExtractionError(
                    ErrorCode.MODEL_READ_TIMEOUT,
                    "模型网关读取超时",
                    endpoint=url,
                    model=self.config.model,
                    timeout=self.config.timeout,
                    attempts=attempts,
                    retryable=False,
                    elapsed_ms=self._elapsed_ms(started),
                ) from None
            except httpx.TimeoutException:
                raise ExtractionError(
                    ErrorCode.MODEL_READ_TIMEOUT,
                    "模型网关超时",
                    endpoint=url,
                    model=self.config.model,
                    timeout=self.config.timeout,
                    attempts=attempts,
                    retryable=False,
                    elapsed_ms=self._elapsed_ms(started),
                ) from None
            except httpx.HTTPError as err:
                raise ExtractionError(
                    ErrorCode.MODEL_CONNECT_FAILED,
                    "模型网关不可达",
                    endpoint=url,
                    model=self.config.model,
                    reason=type(err).__name__,
                    attempts=attempts,
                    retryable=False,
                    elapsed_ms=self._elapsed_ms(started),
                ) from None

            if response.status_code >= 500:
                if attempts <= self.config.max_retries:
                    delay = self.config.backoff_delay(attempts)
                    backoffs.append(delay)
                    time.sleep(delay)
                    continue
                raise ExtractionError(
                    ErrorCode.MODEL_HTTP_SERVER_ERROR,
                    "模型服务端错误",
                    endpoint=url,
                    model=self.config.model,
                    status=response.status_code,
                    attempts=attempts,
                    retryable=True,
                    backoff_seconds=list(backoffs),
                    elapsed_ms=self._elapsed_ms(started),
                    hint="5xx 退避重试已用尽；转人工处理，不推进字段状态",
                )
            if response.status_code >= 400:
                raise ExtractionError(
                    ErrorCode.MODEL_HTTP_CLIENT_ERROR,
                    "模型请求被拒绝",
                    endpoint=url,
                    model=self.config.model,
                    status=response.status_code,
                    attempts=attempts,
                    retryable=False,
                    elapsed_ms=self._elapsed_ms(started),
                )
            return response, attempts

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return round((time.perf_counter() - started) * 1000, 3)

    # —— 回包解析 ——

    def parse_response(
        self,
        response: httpx.Response,
        *,
        response_schema: Optional[Type[BaseModel]] = None,
    ) -> ModelReply:
        """解析回包；结构不合规一律抛 ``E5006``，不猜、不兜底。

        错误上下文里的 ``failure_kind`` 把两类不合规分开：

        - ``protocol_violation`` —— 回包本身就不是协议形状（不是 JSON、顶层
          不是对象、没有 ``choices``）；这是**对端或链路**的问题；
        - ``structured_validation_failed`` —— 回包形状对，但模型给的结构化
          内容没通过 schema 校验；这是**模型产出**的问题。

        两者的下一步动作不同：前者查端点与代理，后者查提示词与模型。因此
        错误码可以共用（都属「响应不合规」），但归类必须分开留痕。
        """
        try:
            body = response.json()
        except ValueError:
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "模型响应不是合法 JSON",
                status=response.status_code,
                failure_kind=FAILURE_KIND_PROTOCOL,
                body_preview=response.text[:200],
            ) from None
        if not isinstance(body, dict):
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "模型响应顶层不是对象",
                got=type(body).__name__,
                failure_kind=FAILURE_KIND_PROTOCOL,
            )

        try:
            parsed = ChatCompletionResponse.model_validate(body)
        except ValidationError as err:
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "模型响应结构不符合协议",
                errors=_format_validation_error(err),
                failure_kind=FAILURE_KIND_PROTOCOL,
            ) from None

        if not parsed.choices:
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "模型响应没有 choices",
                request_id=parsed.id,
                failure_kind=FAILURE_KIND_PROTOCOL,
            )

        choice = parsed.choices[0]
        content = choice.message.content or ""
        data: Optional[dict[str, Any]] = None
        if response_schema is not None:
            data = self._parse_structured(content, response_schema)

        return ModelReply(
            content=content,
            data=data,
            request_id=parsed.id,
            model=parsed.model,
            finish_reason=choice.finish_reason or "",
            usage=parsed.usage,
            raw=body,
            tool_calls=tuple(choice.message.tool_calls),
        )

    @staticmethod
    def _parse_structured(
        content: str,
        response_schema: Type[BaseModel],
    ) -> dict[str, Any]:
        """严格解析结构化输出。

        **不做正则兜底**：模型回「好的，结果是 ``{...}``」时，正则能捞出一个
        JSON，但那段文本不在 schema 约束内，来源也不明。这里宁可判失败，
        让上层走降级路径。

        三类失败统一归类为 ``structured_validation_failed``：解析失败 / 不是
        对象 / 不合 schema —— 都是「模型给的内容不可用」，下一步都是人工
        核对原文，不重试也不兜底。
        """
        try:
            data = json.loads(content)
        except json.JSONDecodeError as err:
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "结构化输出解析失败（不做正则兜底）",
                schema=response_schema.__name__,
                reason=str(err),
                failure_kind=FAILURE_KIND_STRUCTURED,
                content_preview=content[:200],
            ) from None
        if not isinstance(data, dict):
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "结构化输出不是对象",
                schema=response_schema.__name__,
                got=type(data).__name__,
                failure_kind=FAILURE_KIND_STRUCTURED,
            )
        try:
            response_schema.model_validate(data)
        except ValidationError as err:
            raise ExtractionError(
                ErrorCode.MODEL_RESPONSE_INVALID,
                "结构化输出不符合 schema",
                schema=response_schema.__name__,
                errors=_format_validation_error(err),
                failure_kind=FAILURE_KIND_STRUCTURED,
            ) from None
        return data


def _format_validation_error(err: ValidationError) -> list[str]:
    """把 pydantic 校验错误压成紧凑的一行行说明。"""
    lines = []
    for item in err.errors():
        loc = ".".join(str(part) for part in item.get("loc", ())) or "(根)"
        lines.append(f"{loc}: {item.get('msg', '')}")
    return lines
