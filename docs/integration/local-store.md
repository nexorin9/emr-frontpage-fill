# 本机台账：五张表与两步回放

> 病案首页填完之后，质控岗与内审追问的从来不是「填了没有」，
> 而是**「这一栏为什么填成这个」**。这个问题只有一处能回答：落库的审计行。

## 落点

| 项 | 值 | 说明 |
|----|----|------|
| 库文件 | `CF_HOME/frontpage.sqlite3`（默认 `~/.frontpage_fill/frontpage.sqlite3`） | 路径由环境变量 `CF_HOME` 指定，不随当前工作目录漂移 |
| 与谁共用 | 绑定库（`entity_binding` / `entity_pending`）、幂等台账（`idempotency_record`）**共用同一个文件** | 一台编码机上的作业台账是一个整体；表名各不相干 |
| 落库时机 | 确认动作发生时逐行落；状态迁移每次落一行 | 守卫拒掉的非法确认**不留痕**（没发生的动作不该出现在台账上） |
| 导出 | 审计行 CSV 由库里读回后导出（`AuditLedger.load(store, 住院号).to_csv(path)`） | 台账只有一个出处，内存那份与库里那份可能不同步 |

## 五张表

| 表 | 记什么 | 主键 / 索引 |
|----|--------|-------------|
| `field_state` | 一栏现在在哪一态（字段态迁移机的落点） | 主键 `(住院号, 字段名)`；索引：住院号 / 病案号 / 字段名 |
| `order_state` | 一单走到哪一步（整单态迁移机的落点） | 主键 `住院号`；索引：病案号 |
| `audit_row` | 一栏凭什么填成这个（逐字段审计行） | 索引：住院号 / `(住院号, 字段名)` / 病案号 / 字段名 |
| `case_snapshot` | 一单当时看到的原文与结构化来源（本地快照） | 主键 `(住院号, 提交版本)` |
| `state_transition` | 谁在什么时候把状态推到了哪一步 | 索引：`(住院号, entity)` |

**审计行落库用英文键、导出用中文列名**：库里那一套要能被 SQL 直接查（「按字段回放」
就靠它），导出那一套要给质控岗用 Excel 打开。字段序真源是
`src/frontpage_fill/audit/ledger.py` 的 `AUDIT_ROW_FIELDS`（落库）与
`AUDIT_COLUMNS`（导出），两处一一对应。

## 两步回放

任一字段**两步之内**回到「出自哪份文书哪一句」：

| 步骤 | 调用 | 给出什么 |
|------|------|----------|
| 1 | `store.list_fields(住院号)` | 这一单有哪些栏：字段名 / 字段态 / 取值状态 / 最终值 / 确认人 / 确认时间 |
| 2 | `store.replay_field(住院号, 字段名)` | 出处文书 / 出处定位 / 原文句 / 依据 / 确认人 / 确认时间 / 变更原因，以及该栏**全部**审计行（改写前后各一行） |

```python
from frontpage_fill.store.sqlite import FrontPageStore

store = FrontPageStore()                       # 库路径取自 CF_HOME
fields = store.list_fields("住院号示例-001")    # 第 1 步
replay = store.replay_field("住院号示例-001", "主要诊断")   # 第 2 步
print(replay.source_doc, replay.source_locator, replay.quote)
```

`replay_field` 在该栏**没有审计行**时返回 `None` —— 不编一条出来。

## 三条纪律

1. **落库必须带住院号**（否则 `E1403`）。没有权威主键的行查不回去，等于没记。
2. **写入幂等**。同一行审计行按内容摘要去重，重复落库不会变成两行 ——
   「保存」点了两遍、程序重跑一遍，台账上都只该有一行；否则「这一栏被确认了
   两次」会被算成两件事，审计行数与界面显示的栏数对不上。
3. **存储出错显式报错**（`E1401` / `E1402`），不静默跳过。跳过意味着这一栏的
   来路没被记下，而台账上少了一行与「本来就没有」是两件事。

## 代码位置

| 内容 | 位置 |
|------|------|
| 存储实现 | `src/frontpage_fill/store/sqlite.py`（`FrontPageStore`） |
| 审计行定义与导出 | `src/frontpage_fill/audit/ledger.py`（`AuditRow` / `AuditLedger`） |
| 确认闸门（写审计行） | `src/frontpage_fill/confirm.py`（`ConfirmationGate`） |
| 字段态 / 整单态迁移留痕 | `src/frontpage_fill/state/field_state.py` / `state/order_state.py` |
| 错误码 | `src/frontpage_fill/errors.py`（`E1401` / `E1402` / `E1403`） |
