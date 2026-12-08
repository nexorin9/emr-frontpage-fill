"""待确认清单：没有同等颗粒度明文依据的判定留在这里等人确认。

一份首页要经得起质控岗与内审追问，靠的是「这一栏凭什么填成这样」。判定分两路：

- **有明文依据** → 走守门规则（``guard/rules.py``）：违规进 ``violations``，
  「经验推断」进 ``advisories``，两者都随报告落盘；
- **没有同等颗粒度条文** → 连守门规则都进不去。比如主要诊断的选取
  （病情最复杂 / 资源消耗最多）：2016 规范只规范了其他诊断填写顺序（第十九条）
  与主要手术选择（第二十二条），主要诊断本身没有同等颗粒度条文（见
  ``spec.md``「判不了的判定」）。这类判定只能以**经验推断**的形式留在本清单里，
  由编码员人工确认。

本清单三件事：

1. **落盘**：JSON 文件（``CF_PENDING_LIST_PATH``，默认 ``CF_HOME/pending-confirmations.json``），
   随项目一起交付 —— 编码员下班前能把当天的待确认项导出来给质控岗看；
2. **可比**：同一栏位再次取材时能与上一条比对 —— 主要诊断换了取值会提示
   MDC 归属随之改变（依据 ``domain/groupers/CHS-DRG分组逻辑.md`` §1）；
3. **不越权**：清单里的条目**不是**已生效事实，不进提交体（提交体裁剪见
   ``confirm.py``：未确认字段一律不进提交体）。

条目字段沿用审计行的口径（字段 / 值 / 理由 / 依据 / 出处 / 置信 / 风险标记 /
影响提示 / 生成时间），因此清单与审计行可以对得上：清单说「这一栏待确认」，
审计行说「这一栏最后是谁在什么时候确认成什么」。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

#: 待确认清单文件路径的环境变量（优先于 ``CF_HOME`` 下的默认位置）。
ENV_PENDING_PATH = "CF_PENDING_LIST_PATH"

#: 待确认清单文件名（落在 ``CF_HOME`` 下）。
PENDING_FILENAME = "pending-confirmations.json"

#: 清单文件版本（结构变了才动，避免老文件读不出来时静默当空清单）。
PENDING_SCHEMA_VERSION = 1


def default_home() -> Path:
    """本机作业台账目录（``CF_HOME``，默认 ``~/.frontpage_fill``）。

    与 ``state/entity_binding.py`` 同一处口径：绑定库与待确认清单落在同一个
    本机目录，信息科换机器时只要搬一个目录。
    """
    raw = os.environ.get("CF_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".frontpage_fill"


def default_pending_path() -> Path:
    """待确认清单文件路径（``CF_PENDING_LIST_PATH`` → ``CF_HOME`` → 默认家目录）。"""
    raw = os.environ.get(ENV_PENDING_PATH, "").strip()
    if raw:
        return Path(raw).expanduser()
    return default_home() / PENDING_FILENAME


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def make_item_id(field_name: str, value: str) -> str:
    """条目标识：同栏同值恒等 —— 重复取材不会把同一条待确认项堆成多条。"""
    digest = hashlib.sha1(f"{field_name}|{value}".encode("utf-8")).hexdigest()
    return f"{field_name}-{digest[:12]}"


@dataclass(frozen=True)
class PendingItem:
    """一条待确认项。

    ``basis_kind`` 恒为「经验推断」：进本清单的前提就是没有明文依据。
    写明它，是为了让人知道**这一栏为什么不能自动过**。
    """

    field_name: str
    value: str = ""
    reason: str = ""
    basis: str = ""
    basis_kind: str = "经验推断"
    source_doc: str = ""
    source_locator: str = ""
    quote: str = ""
    confidence: float = 0.0
    risk: str = ""
    mdc_impact: str = ""
    item_id: str = ""
    created_at: str = ""

    def with_id(self) -> "PendingItem":
        """补上条目标识与生成时间（不可变对象，返回新实例）。"""
        from dataclasses import replace

        return replace(
            self,
            item_id=self.item_id or make_item_id(self.field_name, self.value),
            created_at=self.created_at or _now(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "field_name": self.field_name,
            "value": self.value,
            "reason": self.reason,
            "basis": self.basis,
            "basis_kind": self.basis_kind,
            "source_doc": self.source_doc,
            "source_locator": self.source_locator,
            "quote": self.quote,
            "confidence": self.confidence,
            "risk": self.risk,
            "mdc_impact": self.mdc_impact,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingItem":
        return cls(
            field_name=str(data.get("field_name", "")),
            value=str(data.get("value", "")),
            reason=str(data.get("reason", "")),
            basis=str(data.get("basis", "")),
            basis_kind=str(data.get("basis_kind", "经验推断")),
            source_doc=str(data.get("source_doc", "")),
            source_locator=str(data.get("source_locator", "")),
            quote=str(data.get("quote", "")),
            confidence=float(data.get("confidence", 0.0)),
            risk=str(data.get("risk", "")),
            mdc_impact=str(data.get("mdc_impact", "")),
            item_id=str(data.get("item_id", "")),
            created_at=str(data.get("created_at", "")),
        )


@dataclass
class PendingList:
    """待确认清单。

    ``path`` 为空表示**只在内存里**（不落盘）：调用方显式决定要不要写文件，
    不给「默认悄悄写到某个目录」的口子。
    """

    items: list[PendingItem] = field(default_factory=list)
    path: Optional[Path] = None

    # —— 增查 ——

    def add(self, item: PendingItem) -> PendingItem:
        """登记一条待确认项（同栏同值覆盖，不堆重复）。"""
        stored = item.with_id()
        self.items = [existing for existing in self.items if existing.item_id != stored.item_id]
        self.items.append(stored)
        return stored

    def extend(self, items: Iterable[PendingItem]) -> list[PendingItem]:
        return [self.add(item) for item in items]

    def for_field(self, field_name: str) -> list[PendingItem]:
        """某一栏的待确认项。"""
        return [item for item in self.items if item.field_name == field_name]

    def latest(self, field_name: str) -> Optional[PendingItem]:
        """某一栏最近登记的一条（比「上一条主要诊断」用）。"""
        items = self.for_field(field_name)
        return items[-1] if items else None

    def field_names(self) -> list[str]:
        return sorted({item.field_name for item in self.items})

    # —— 落盘 ——

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PENDING_SCHEMA_VERSION,
            "generated_at": _now(),
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingList":
        return cls(items=[PendingItem.from_dict(raw) for raw in data.get("items", [])])

    def write(self, path: Optional[Path] = None) -> Path:
        """把清单写成 JSON（原子替换：先写临时文件再改名）。

        原子替换是必要的：清单是编码员当班期间唯一一份「还差哪些没定」的记录，
        写到一半断电留下半个文件，比晚写两秒严重得多。
        """
        target = Path(path) if path is not None else self.path
        if target is None:
            target = default_pending_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        temp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
        self.path = target
        return target

    @classmethod
    def read(cls, path: Optional[Path] = None) -> "PendingList":
        """读清单；文件不存在当作空清单（不是错误）。"""
        target = Path(path) if path is not None else default_pending_path()
        if not target.exists():
            return cls(items=[], path=target)
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 清单读不动时**不静默当空**：显式报错，让人知道这份记录丢了。
            from ..errors import ErrorCode, ExtractionError

            raise ExtractionError(
                ErrorCode.PENDING_LIST_INVALID,
                "待确认清单读不动（文件损坏或不是合法 JSON）",
                path=str(target),
            ) from None
        return cls.from_dict(data).with_path(target)

    def with_path(self, path: Path) -> "PendingList":
        self.path = Path(path)
        return self


__all__ = [
    "ENV_PENDING_PATH",
    "PENDING_FILENAME",
    "PENDING_SCHEMA_VERSION",
    "PendingItem",
    "PendingList",
    "default_home",
    "default_pending_path",
    "make_item_id",
]
