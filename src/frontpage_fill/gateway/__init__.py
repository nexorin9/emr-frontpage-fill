"""模型网关。

本轮只暴露**一个**入口 :class:`ModelGateway`：业务层取候选、走降级、留轨迹，
全部经过它。厂商协议（OpenAI-compatible）只出现在 ``model_gateway`` 内部，
换端点不动业务代码。

四类 HTTP 错误语义与退避重试策略已在任务 38 落地（连接超时 / 读取超时 /
4xx 不重试 / 5xx 指数退避 ≤2 次）；模型不可达时的降级与「状态不被误推进」
在任务 39 落地。
"""

from .model_gateway import (
    CHAT_COMPLETIONS_PATH,
    ENV_API_KEY,
    ENV_BACKOFF_BASE_SECONDS,
    ENV_BACKOFF_MAX_SECONDS,
    ENV_BASE_URL,
    ENV_MAX_RETRIES,
    ENV_MODEL_NAME,
    ENV_TEMPERATURE,
    ENV_TIMEOUT,
    FAILURE_KIND_PROTOCOL,
    FAILURE_KIND_STRUCTURED,
    REQUIRED_ENV_VARS,
    CallMetadata,
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionResponseMessage,
    ChatCompletionUsage,
    ChatMessage,
    FunctionCall,
    GatewayConfig,
    JsonSchemaSpec,
    ModelGateway,
    ModelReply,
    ResponseFormat,
    ToolCallSpec,
    ToolSpec,
)

__all__ = [
    "CHAT_COMPLETIONS_PATH",
    "ENV_API_KEY",
    "ENV_BACKOFF_BASE_SECONDS",
    "ENV_BACKOFF_MAX_SECONDS",
    "ENV_BASE_URL",
    "ENV_MAX_RETRIES",
    "ENV_MODEL_NAME",
    "ENV_TEMPERATURE",
    "ENV_TIMEOUT",
    "FAILURE_KIND_PROTOCOL",
    "FAILURE_KIND_STRUCTURED",
    "REQUIRED_ENV_VARS",
    "CallMetadata",
    "ChatCompletionChoice",
    "ChatCompletionRequest",
    "ChatCompletionResponse",
    "ChatCompletionResponseMessage",
    "ChatCompletionUsage",
    "ChatMessage",
    "FunctionCall",
    "GatewayConfig",
    "JsonSchemaSpec",
    "ModelGateway",
    "ModelReply",
    "ResponseFormat",
    "ToolCallSpec",
    "ToolSpec",
]
