"""出站写回：病案平台首页提交。

本产品唯一往外写的地方。编码员逐栏确认过的首页，经幂等键保护后 POST 到
院内病案平台，拿到回执（病案号 / 回执号 / 状态），并驱动整单态
``submitting → submitted → accepted｜rejected｜pending_ack``。

对接规范（字段集 + 报文样例 + 错误码表 + 幂等语义）见
``docs/integration/mpi-submit-spec.md``；统一错误码表见
``docs/integration/error-codes.md``。
"""

from .mpi_submit import (
    DATASET_NAME,
    DATASET_VERSION,
    ENV_APP_KEY,
    ENV_BASE_URL,
    ENV_TOKEN,
    LOCAL_RECEIPT_PREFIX,
    MAX_RETRY_CEILING,
    PENDING_RECEIPT_PREFIX,
    RECEIPT_ACCEPTED,
    RECEIPT_PENDING_ACK,
    RECEIPT_REJECTED,
    REQUIRED_ENV_VARS,
    SUBMIT_PATH,
    ConfirmationSource,
    FieldError,
    FrontpagePayload,
    FrontpageSubmitService,
    MpiSubmitClient,
    MpiSubmitConfig,
    SubmitReceipt,
    SubmitResult,
    as_submit_fn,
    build_frontpage_payload,
)

__all__ = [
    "DATASET_NAME",
    "DATASET_VERSION",
    "ENV_APP_KEY",
    "ENV_BASE_URL",
    "ENV_TOKEN",
    "LOCAL_RECEIPT_PREFIX",
    "MAX_RETRY_CEILING",
    "PENDING_RECEIPT_PREFIX",
    "RECEIPT_ACCEPTED",
    "RECEIPT_PENDING_ACK",
    "RECEIPT_REJECTED",
    "REQUIRED_ENV_VARS",
    "SUBMIT_PATH",
    "ConfirmationSource",
    "FieldError",
    "FrontpagePayload",
    "FrontpageSubmitService",
    "MpiSubmitClient",
    "MpiSubmitConfig",
    "SubmitReceipt",
    "SubmitResult",
    "as_submit_fn",
    "build_frontpage_payload",
]
