"""降级路径与恢复（模型不可达时的责任边界）。

入口：

- :class:`~frontpage_fill.degrade.degradation.ModelBackedExtraction` —— 跑模型
  相关的那两栏取材，并在模型不可达 / 超时 / 结构化校验失败时守住四条纪律
  （不自动选值、不填字段、不提交、状态不被误推进）；
- :class:`~frontpage_fill.degrade.degradation.ModelJob` —— 一栏模型判定任务；
- :class:`~frontpage_fill.degrade.snapshot.ResumeSnapshot` —— 续跑快照
  （跨进程续跑时复用上一轮候选，避免重复调模型 → 不重复计费）。
"""

from .degradation import (
    MODEL_ERROR_CODES,
    NEXT_ACTION_RETRY,
    NEXT_ACTION_REVIEW,
    DegradationEvent,
    ExtractionOutcome,
    ModelBackedExtraction,
    ModelJob,
    build_model_jobs,
)
from .snapshot import ResumeSnapshot, build_snapshot, snapshot_path

__all__ = [
    "MODEL_ERROR_CODES",
    "NEXT_ACTION_RETRY",
    "NEXT_ACTION_REVIEW",
    "DegradationEvent",
    "ExtractionOutcome",
    "ModelBackedExtraction",
    "ModelJob",
    "ResumeSnapshot",
    "build_model_jobs",
    "build_snapshot",
    "snapshot_path",
]
