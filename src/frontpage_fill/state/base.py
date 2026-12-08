"""状态机公共件：迁移表 + 迁移留痕。

字段态（``field_state.py``）与整单态（``order_state.py``）共用同一副骨架：

- ``TransitionTable`` —— 合法迁移表 + 拒绝理由表。把「什么不能做」也写进
  代码，而不是散在调用方的 if 里：非法迁移的拒绝理由必须是一句能直接给
  编码员看的中文，而不是 ``invalid transition``。
- ``StateTransitionRecord`` —— 每次迁移留一行痕。后续落 SQLite（任务 36）
  与逐字段审计行（任务 35）直接用它，不再另造一套结构。

一条纪律贯穿两套状态机：**非法迁移必须被显式拒绝并说清理由**。
静默忽略一次非法迁移，等于让状态与实际业务事实悄悄分叉 —— 等到质控岗
追问「这一栏为什么是空的」，已经没人说得清是哪一步走岔的。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from ..errors import StateTransitionError


@dataclass(frozen=True)
class StateTransitionRecord:
    """一次状态迁移的留痕。

    ``scope`` 取 ``field`` / ``order``；``entity`` 是字段名或住院号；
    ``reason`` 记这一跳为什么发生（合法边的语义），``actor`` 记谁触发的
    （编码员 / 系统 / 平台回执）。
    """

    scope: str
    entity: str
    from_state: str
    to_state: str
    reason: str = ""
    actor: str = ""
    at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "entity": self.entity,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "reason": self.reason,
            "actor": self.actor,
            "at": self.at,
        }


class TransitionTable:
    """合法迁移表 + 拒绝理由表。

    三张表：

    - ``legal``：当前态 → 允许的目标态；
    - ``notes``：每条合法边的语义（「这一步在业务上意味着什么」），写进迁移留痕；
    - ``hints``：重要非法边的专属拒绝理由；表里没有的非法边用通用理由兜底，
      通用理由同样带当前态、目标态与允许目标态清单。
    """

    def __init__(
        self,
        *,
        scope: str,
        label: str,
        legal: Mapping[str, tuple[str, ...]],
        notes: Optional[Mapping[tuple[str, str], str]] = None,
        hints: Optional[Mapping[tuple[str, str], str]] = None,
    ) -> None:
        self.scope = scope
        self.label = label
        self._legal = {key: tuple(value) for key, value in legal.items()}
        self._notes = dict(notes or {})
        self._hints = dict(hints or {})

    def allowed(self, current: str) -> tuple[str, ...]:
        """当前态允许的目标态清单。"""
        return self._legal.get(current, ())

    def is_legal(self, current: str, target: str) -> bool:
        return target in self._legal.get(current, ())

    def note(self, current: str, target: str) -> str:
        """合法边的业务语义。"""
        return self._notes.get((current, target), "")

    def rejection_reason(self, current: str, target: str) -> str:
        """非法迁移的可读拒绝理由。"""
        allowed = self.allowed(current)
        allowed_text = "、".join(allowed) if allowed else "无（终态）"
        hint = self._hints.get((current, target), "该迁移不在允许的迁移表内。")
        return (
            f"{self.label}「{current}」不能迁移到「{target}」：{hint}"
            f"当前态允许的目标态：{allowed_text}。"
        )

    def reject(self, current: str, target: str, *, entity: str = "", **extra: Any) -> StateTransitionError:
        """构造并抛出非法迁移异常。"""
        raise StateTransitionError(
            self.rejection_reason(current, target),
            current=current,
            target=target,
            allowed=list(self.allowed(current)),
            scope=self.scope,
            entity=entity,
            **extra,
        )
