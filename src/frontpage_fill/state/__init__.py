"""业务状态机：字段态与整单态。

两套状态机各管一段，不互相代答：

- **字段态**（``field_state.py``）：一个首页栏走到哪一步了 ——
  ``unresolved → candidate → confirmed｜blank_with_reason → submitted → accepted``，
  失败支 ``failed``。
- **整单态**（``order_state.py``）：一份住院病历包走到哪一步了 ——
  ``received → extracting → candidates_ready → confirming → submitting →
  submitted → accepted｜rejected｜pending_ack → replaying``。
- **实体绑定**（``entity_binding.py``）：住院号 ↔ 病案号 的绑定与歧义拒绝 ——
  同一住院号出现在两份病历包、同名不同住院号、病案号对不上，一律拒判不合并。
- **幂等台账**（``idempotency.py``）：幂等键 = 住院号 + 提交版本 ——
  同一份首页不得被提交两次；同键重投返回首次回执，并发同键只落一条。

共同纪律：非法迁移显式被拒并说清理由；``failed`` 不是空值；
确认必须带确认人与确认时间；未确认字段不进提交体。
"""

from .base import StateTransitionRecord, TransitionTable
from .entity_binding import (
    AmbiguityItem,
    AmbiguityKind,
    BindingCandidate,
    BindingOutcome,
    BindingRecord,
    BindingStatus,
    EntityBindingService,
    EntityBindingStore,
    candidates_from_package,
)
from .field_state import (
    FIELD_TRANSITIONS,
    FieldRecord,
    FieldStateMachine,
    LEGAL_TRANSITIONS,
    LEGAL_NOTES,
    REJECTION_HINTS,
)
from .idempotency import (
    IDEMPOTENCY_TABLE,
    RECEIPT_STATUS_MAP,
    REPLAYABLE_STATUSES,
    RETRYABLE_STATUSES,
    IdempotencyKey,
    IdempotencyRecord,
    IdempotencyService,
    IdempotencyStore,
    SubmitOutcome,
    SubmitStatus,
    payload_digest,
)
from .order_state import (
    LEGAL_NOTES as ORDER_LEGAL_NOTES,
    LEGAL_TRANSITIONS as ORDER_LEGAL_TRANSITIONS,
    ORDER_TRANSITIONS,
    STAGE_CHAIN,
    OrderRecord,
    OrderStateMachine,
    REJECTION_HINTS as ORDER_REJECTION_HINTS,
)
from .pending import (
    ENV_PENDING_PATH,
    PENDING_FILENAME,
    PendingItem,
    PendingList,
    default_pending_path,
)

__all__ = [
    "StateTransitionRecord",
    "TransitionTable",
    "FIELD_TRANSITIONS",
    "IDEMPOTENCY_TABLE",
    "RECEIPT_STATUS_MAP",
    "REPLAYABLE_STATUSES",
    "RETRYABLE_STATUSES",
    "IdempotencyKey",
    "IdempotencyRecord",
    "IdempotencyService",
    "IdempotencyStore",
    "SubmitOutcome",
    "SubmitStatus",
    "payload_digest",
    "FieldRecord",
    "FieldStateMachine",
    "LEGAL_TRANSITIONS",
    "LEGAL_NOTES",
    "REJECTION_HINTS",
    "ORDER_TRANSITIONS",
    "STAGE_CHAIN",
    "OrderRecord",
    "OrderStateMachine",
    "ORDER_LEGAL_TRANSITIONS",
    "ORDER_LEGAL_NOTES",
    "ORDER_REJECTION_HINTS",
    "AmbiguityItem",
    "AmbiguityKind",
    "BindingCandidate",
    "BindingOutcome",
    "BindingRecord",
    "BindingStatus",
    "EntityBindingService",
    "EntityBindingStore",
    "candidates_from_package",
    "ENV_PENDING_PATH",
    "PENDING_FILENAME",
    "PendingItem",
    "PendingList",
    "default_pending_path",
]
