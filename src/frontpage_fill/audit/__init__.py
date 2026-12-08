"""逐字段审计行。

审计行回答的是质控岗与内审最常问的那一句：「这一栏为什么填成这个」。

任务 13 先落**内存台账 + CSV 导出**：确认动作发生时立即留下一行，
含确认人与确认时间。任务 36 起补齐 **SQLite 落库与索引**（``store/sqlite.py``），
本模块仍是「行」的唯一写入口（``persist()`` 落库 / ``load()`` 读回），
不另起第二份实现。
"""

from .ledger import AUDIT_COLUMNS, AUDIT_ROW_FIELDS, AuditLedger, AuditRow

__all__ = ["AUDIT_COLUMNS", "AUDIT_ROW_FIELDS", "AuditLedger", "AuditRow"]
