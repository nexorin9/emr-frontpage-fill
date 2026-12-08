"""逐字段审计行：候选值 → 最终值的每一步都留痕。

为什么必须有它：病案首页填完之后，质控岗与内审追问的从来不是「填了没有」，
而是「这一栏凭什么填成这样」。没有出处、没有确认人、没有时间的「已填」，
在追问面前等于没填。

一行审计行记清九件事：

1. **字段名** —— 哪一栏；
2. **候选值** —— 工具给的是什么；
3. **最终值** —— 人确认下来的是什么（改写时与候选值不同）；
4. **动作** —— 采纳 / 改写 / 留空并说明；
5. **取值状态** —— 字段三态（filled / absent / failed），失败与确无分开记；
6. **出处** —— 文书 + 定位 + 原文句；
7. **依据** —— 条款或「经验推断」；
8. **确认人 / 确认时间** —— 谁在什么时候点的确认；
9. **变更原因** —— 改写理由或留空理由。

本模块只负责「行」与「台账」，不负责判断能不能确认 —— 那是
``state/field_state.py`` 的迁移守卫的事。两者分开的原因很直接：
守卫拒掉一次非法确认时，**不该**留下一行审计（没发生的动作不能出现在台账上）。

任务 36 起，本模块同时是**落库写入口**：``persist()`` 把行写进本机台账
（``store/sqlite.py``），``load()`` 把台账里的行读回内存以便导出 CSV。
两件事都在这里做，理由是「行」只有一份实现 —— 台账、界面、导出三处各造一份
结构，早晚会长得不一样，而长得不一样的台账没人敢信。
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注，运行期不引入，避免循环依赖
    from ..store.sqlite import FieldReplay, FrontPageStore

#: 审计行字段序（CSV 导出与界面展示共用一份真源）
AUDIT_COLUMNS: list[str] = [
    "字段名",
    "取值状态",
    "失败类型",
    "动作",
    "候选值",
    "最终值",
    "出处文书",
    "出处定位",
    "原文句",
    "依据",
    "模型调用",
    "确认人",
    "确认时间",
    "变更原因",
]

#: 审计行的**落库**字段序（英文键，与 ``store/sqlite.py`` 的表列一一对应）。
#: 库里用英文键是为了能被 SQL 直接查（「按字段回放」就靠它）；导出用上面的中文列名。
AUDIT_ROW_FIELDS: tuple[str, ...] = (
    "field_name",
    "status",
    "failure_kind",
    "action",
    "candidate_value",
    "field_value",
    "source_doc",
    "source_locator",
    "quote",
    "basis",
    "model_call_id",
    "confirmed_by",
    "confirmed_at",
    "change_reason",
)


@dataclass(frozen=True)
class AuditRow:
    """一条逐字段审计行。"""

    field_name: str
    field_value: str = ""
    candidate_value: str = ""
    action: str = ""
    status: str = ""
    #: 失败支的成因（``extraction`` 取材失败 / ``provenance`` 出处失效）。
    #: 非失败态为空串 —— 台账与失败率统计因此用同一套口径分栏。
    failure_kind: str = ""
    source_doc: str = ""
    source_locator: str = ""
    quote: str = ""
    basis: str = ""
    model_call_id: str = ""
    confirmed_by: str = ""
    confirmed_at: str = ""
    change_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        # 内部用英文键，导出与展示用中文列名
        return {
            "字段名": data["field_name"],
            "取值状态": data["status"],
            "失败类型": data["failure_kind"],
            "动作": data["action"],
            "候选值": data["candidate_value"],
            "最终值": data["field_value"],
            "出处文书": data["source_doc"],
            "出处定位": data["source_locator"],
            "原文句": data["quote"],
            "依据": data["basis"],
            "模型调用": data["model_call_id"],
            "确认人": data["confirmed_by"],
            "确认时间": data["confirmed_at"],
            "变更原因": data["change_reason"],
        }

    def to_record(self) -> dict[str, Any]:
        """落库口径（**英文键**，与 ``store.sqlite.AUDIT_ROW_FIELDS`` 一一对应）。

        库里存英文键、导出用中文列名：库里那一套要能被 SQL 直接查（「按字段回放」
        就靠它），导出那一套要给质控岗用 Excel 打开。同一份行，两种键。
        """
        data = asdict(self)
        return {key: data[key] for key in AUDIT_ROW_FIELDS}

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> "AuditRow":
        """由落库口径（英文键）还原一行。"""
        return cls(
            field_name=str(data.get("field_name", "")),
            field_value=str(data.get("field_value", "") or ""),
            candidate_value=str(data.get("candidate_value", "") or ""),
            action=str(data.get("action", "") or ""),
            status=str(data.get("status", "") or ""),
            failure_kind=str(data.get("failure_kind", "") or ""),
            source_doc=str(data.get("source_doc", "") or ""),
            source_locator=str(data.get("source_locator", "") or ""),
            quote=str(data.get("quote", "") or ""),
            basis=str(data.get("basis", "") or ""),
            model_call_id=str(data.get("model_call_id", "") or ""),
            confirmed_by=str(data.get("confirmed_by", "") or ""),
            confirmed_at=str(data.get("confirmed_at", "") or ""),
            change_reason=str(data.get("change_reason", "") or ""),
        )


class AuditLedger:
    """逐字段审计台账。

    任务 13 先落内存台账 + CSV 导出；SQLite 落库与索引在任务 36 补齐，
    届时本类仍是唯一的写入口。
    """

    def __init__(self, rows: Optional[Iterable[AuditRow]] = None) -> None:
        self._rows: list[AuditRow] = list(rows or [])

    # —— 写入 ——

    def append(self, row: AuditRow) -> AuditRow:
        """追加一行审计行。"""
        self._rows.append(row)
        return row

    def extend(self, rows: Iterable[AuditRow]) -> None:
        for row in rows:
            self.append(row)

    # —— 读取 ——

    def rows(self) -> list[AuditRow]:
        return list(self._rows)

    def for_field(self, field_name: str) -> list[AuditRow]:
        """按字段名回放该栏的全部审计行（确认、改写、再次确认都在内）。"""
        return [row for row in self._rows if row.field_name == field_name]

    def confirmed_by(self, operator: str) -> list[AuditRow]:
        """按确认人回放。"""
        return [row for row in self._rows if row.confirmed_by == operator]

    def status_counts(self) -> dict[str, int]:
        """按取值状态统计**栏位数**（口径与界面 / 提交体一致）。

        两个要点：

        1. **按栏位计，不按行计** —— 同一栏确认两次（改写后再确认）只算一栏，
           否则台账里的栏数会越滚越大，与界面显示的栏数对不上；
        2. **状态取该栏最后一条审计行的取值状态** —— 它就是这一栏的终态，
           与确认闸门、界面、提交体说的是同一句话。

        「来源中确无」与「取材失败」分开计：确无不是失败，
        两者混在一起就看不出有多少栏是查不动的。

        失败栏再按**成因**分（``extraction`` 取材失败 / ``provenance`` 出处失效）——
        与 ``tristate.build_stats`` 用同一套分法，台账与失败率统计因此对得上。
        """
        latest: dict[str, str] = {}
        latest_kind: dict[str, str] = {}
        for row in self._rows:
            latest[row.field_name] = row.status
            latest_kind[row.field_name] = row.failure_kind
        counts = {
            "total": len(latest),
            "filled": 0,
            "absent": 0,
            "failed": 0,
            "extraction": 0,
            "provenance": 0,
        }
        for field_name, status in latest.items():
            if status in ("filled", "absent"):
                counts[status] += 1
            elif status == "failed":
                counts["failed"] += 1
                kind = latest_kind.get(field_name) or "extraction"
                counts[kind if kind in ("extraction", "provenance") else "extraction"] += 1
        return counts

    def to_dicts(self) -> list[dict[str, Any]]:
        return [row.to_dict() for row in self._rows]

    def __len__(self) -> int:
        return len(self._rows)

    # —— 落库与读回 ——

    def persist(
        self,
        store: "FrontPageStore",
        *,
        inpatient_no: str,
        case_no: str = "",
    ) -> int:
        """把内存台账落进本机库，返回**新增**行数。

        写入幂等：内容摘要相同的行不重复插，因此「保存」点了两遍、程序重跑一遍，
        库里都只有一行 —— 台账行数与界面显示的栏数才对得上。
        """
        return store.save_audit_rows(
            [row.to_record() for row in self._rows],
            inpatient_no=inpatient_no,
            case_no=case_no,
        )

    @classmethod
    def load(
        cls,
        store: "FrontPageStore",
        inpatient_no: str,
        *,
        field_name: str = "",
    ) -> "AuditLedger":
        """从本机库读回一行行审计（按住院号，可按字段名过滤）。

        质控岗拿到的导出 CSV 因此是**库里那份**，不是内存里那份 ——
        两者可能不同步（程序崩在落库前、换台机器接着做），台账只有一个出处。
        """
        rows = store.audit_rows(inpatient_no, field_name or None)
        return cls([AuditRow.from_record(row) for row in rows])

    def replay(
        self,
        store: "FrontPageStore",
        inpatient_no: str,
        field_name: str,
    ) -> Optional["FieldReplay"]:
        """两步回放的第二步：这一栏凭什么填成这个（返回 ``FieldReplay``）。

        第一步是 ``store.list_fields(住院号)``（这一单有哪些栏），
        第二步是本方法（这一栏的出处）。两步之内回到「出自哪份文书哪一句」。
        """
        return store.replay_field(inpatient_no, field_name)

    # —— 导出 ——

    def to_csv(self, path: "str | Path") -> Path:
        """导出审计行 CSV（UTF-8-BOM，Excel 可直接打开）。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=AUDIT_COLUMNS)
            writer.writeheader()
            for row in self._rows:
                writer.writerow(row.to_dict())
        return target


__all__ = ["AUDIT_COLUMNS", "AUDIT_ROW_FIELDS", "AuditLedger", "AuditRow"]
