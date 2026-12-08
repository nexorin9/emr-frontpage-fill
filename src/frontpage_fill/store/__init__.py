"""本机存储：字段态 / 整单态 / 逐字段审计行 / 本地快照 + 状态迁移记录。

审计链的最后一环。台账落在本机（``CF_HOME``，默认 ``~/.frontpage_fill/``），
与绑定库、幂等台账**共用同一个 SQLite 文件**，表名各不相干 —— 一台编码机上的
作业台账是一个整体。

落库的东西只有一样意义：**事后能回答「这一栏为什么填成这个」**。
因此写入幂等（同一行不重复落）、落库必带住院号（没有主键的行查不回去）、
回放两步可达（任一字段两步内回到「出自哪份文书哪一句」）。
"""

from .sqlite import (
    AUDIT_ROW_FIELDS,
    AUDIT_TABLE,
    FIELD_STATE_TABLE,
    ORDER_STATE_TABLE,
    REPLAY_STEPS,
    SNAPSHOT_TABLE,
    STORE_TABLES,
    TRANSITION_TABLE,
    FieldReplay,
    FrontPageStore,
)

__all__ = [
    "AUDIT_ROW_FIELDS",
    "AUDIT_TABLE",
    "FIELD_STATE_TABLE",
    "ORDER_STATE_TABLE",
    "REPLAY_STEPS",
    "SNAPSHOT_TABLE",
    "STORE_TABLES",
    "TRANSITION_TABLE",
    "FieldReplay",
    "FrontPageStore",
]
