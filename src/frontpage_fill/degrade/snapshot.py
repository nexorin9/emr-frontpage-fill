"""续跑快照：这一趟取到了什么、哪一栏还欠着。

**为什么需要它**：轨迹（``agent/trace.py``）是给信息科与厂商看的**审计视图** ——
它只留摘要哈希，不带原文（轨迹要能外发，带原文等于把病历内容再复制一份出去）。
但「模型恢复后重跑同一单，不重复计费」需要的是另一件东西：**上一轮到底取到了
哪些候选值**。候选值带原文句，只能落在本机。

因此本模块另落一份**续跑快照**（``out/resume-{住院号}-v{版本}.json``）：

- 与轨迹同源命名（住院号 + 提交版本），一一对应，不靠时间对齐；
- 落候选值与出处（带原文句），只在本机，不外发；
- 续跑时按它决定「哪一栏不用再调模型」—— 已取到的栏不重复调用模型，
  免得同一份内容再付一次模型费用；
- 失败栏**不进**可复用部分：失败栏必须重试，重试时才重新调模型。

快照里也记降级本身（``degraded`` / ``error_code`` / ``reason``）—— 事后翻到
这一单，知道「上次是模型没答上来」，而不是「上次什么都没跑」。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..agent.trace import safe_name_part
from ..errors import ErrorCode, ExtractionError
from ..models import FieldCandidate, FieldStatus

#: 快照文件名前缀（与轨迹 ``trace-{住院号}-v{版本}.json`` 同源命名）。
SNAPSHOT_PREFIX = "resume"


def snapshot_path(out_dir: Path | str, inpatient_no: str, submit_version: int = 1) -> Path:
    """续跑快照的落盘路径（住院号 + 提交版本，与幂等键同源）。"""
    return Path(out_dir) / f"{SNAPSHOT_PREFIX}-{safe_name_part(inpatient_no)}-v{int(submit_version)}.json"


@dataclass
class ResumeSnapshot:
    """一单的续跑状态：上一轮取到了什么、哪一栏欠着。"""

    inpatient_no: str = ""
    case_no: str = ""
    submit_version: int = 1
    generated_at: str = ""
    degraded: bool = False
    error_code: str = ""
    reason: str = ""
    #: 每栏一条：``{"status": "filled"|"absent", "candidates": [...]}``。
    #: **失败栏不在这里** —— 失败必须重试，不进可复用部分。
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)

    # —— 可复用部分 ——

    def reusable(self) -> dict[str, list[FieldCandidate]]:
        """可复用的栏 → 候选值。

        键存在即表示「这一栏上一轮已经解决」，值为空列表表示这一栏当时的结论是
        「来源中确无」（没有候选值，但也不必再调一次模型）。
        """
        reusable: dict[str, list[FieldCandidate]] = {}
        for name, entry in self.fields.items():
            status = str(entry.get("status") or "")
            if status not in (FieldStatus.FILLED.value, FieldStatus.ABSENT.value):
                continue
            candidates = [
                FieldCandidate.from_dict(item) for item in entry.get("candidates") or []
            ]
            reusable[name] = candidates
        return reusable

    def resolved_fields(self) -> set[str]:
        """上一轮已解决（不必再调模型）的栏位。"""
        return set(self.reusable())

    # —— 序列化 ——

    def to_dict(self) -> dict[str, Any]:
        return {
            "inpatient_no": self.inpatient_no,
            "case_no": self.case_no,
            "submit_version": self.submit_version,
            "generated_at": self.generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "degraded": self.degraded,
            "error_code": self.error_code,
            "reason": self.reason,
            "fields": {name: dict(entry) for name, entry in self.fields.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ResumeSnapshot":
        payload = dict(data or {})
        fields = payload.get("fields")
        if not isinstance(fields, dict):
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                "续跑快照结构非法：fields 段必须是「栏位 → 结论」的对象。",
                got=type(fields).__name__,
            )
        version = payload.get("submit_version", 1)
        try:
            submit_version = int(version)
        except (TypeError, ValueError):
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                f"续跑快照的提交版本号非法：{version!r}（须为正整数）。",
                submit_version=version,
            ) from None
        if submit_version < 1:
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                f"续跑快照的提交版本号非法：{submit_version}（须 ≥ 1）。",
                submit_version=submit_version,
            )
        return cls(
            inpatient_no=str(payload.get("inpatient_no", "") or ""),
            case_no=str(payload.get("case_no", "") or ""),
            submit_version=submit_version,
            generated_at=str(payload.get("generated_at", "") or ""),
            degraded=bool(payload.get("degraded", False)),
            error_code=str(payload.get("error_code", "") or ""),
            reason=str(payload.get("reason", "") or ""),
            fields={str(name): dict(entry or {}) for name, entry in fields.items()},
        )

    # —— 落盘 ——

    def write(self, path: Path | str) -> Path:
        """落盘快照。落不下去要显式报错 —— 落盘失败等于「这一趟的结论没留下」，
        续跑时只能重新调模型，白花一次模型费用。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return target

    @classmethod
    def read(cls, path: Path | str) -> "ResumeSnapshot":
        """读快照。读不动 / 结构非法都显式报错，不静默退回「空快照」。"""
        target = Path(path)
        if not target.exists():
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                f"续跑快照不存在：{target}",
                path=str(target),
            )
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                f"续跑快照读不动：{target}（{err}）",
                path=str(target),
            ) from None
        if not isinstance(data, dict):
            raise ExtractionError(
                ErrorCode.DEGRADE_STATE_INVALID,
                f"续跑快照顶层结构非法：{target}",
                path=str(target),
                got=type(data).__name__,
            )
        return cls.from_dict(data)


def build_snapshot(
    *,
    inpatient_no: str,
    case_no: str = "",
    submit_version: int = 1,
    degraded: bool = False,
    error_code: str = "",
    reason: str = "",
    candidates: Optional[list[FieldCandidate]] = None,
) -> ResumeSnapshot:
    """由本轮候选与三态结论装配快照。

    只有**已解决**的栏进快照（取到值 / 来源中确无）；失败栏不进 ——
    失败必须重试，重试时才重新调模型。
    """
    from ..tristate import resolve_outcomes

    grouped: dict[str, list[FieldCandidate]] = {}
    for candidate in candidates or []:
        grouped.setdefault(candidate.field_name, []).append(candidate)

    resolved = resolve_outcomes(candidates or [])
    fields: dict[str, dict[str, Any]] = {}
    for name, outcome in resolved.items():
        if outcome.status is FieldStatus.FAILED:
            # 失败栏不进可复用部分：续跑时这一栏必须重试。
            continue
        fields[name] = {
            "status": outcome.status.value,
            "value": outcome.value or "",
            "candidates": [item.to_dict() for item in grouped.get(name, [])],
        }

    snapshot = ResumeSnapshot(
        inpatient_no=inpatient_no,
        case_no=case_no,
        submit_version=submit_version,
        degraded=degraded,
        error_code=error_code,
        reason=reason,
        fields=fields,
    )
    return snapshot


__all__ = [
    "SNAPSHOT_PREFIX",
    "ResumeSnapshot",
    "build_snapshot",
    "snapshot_path",
]
