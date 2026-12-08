# 住院号 ↔ 病案号 实体绑定与歧义拒绝

> 依据：`spec.md` →「闭环维度逐项验收」第一行（权威数据源与实体绑定）。
> 代码：`src/frontpage_fill/state/entity_binding.py`；测试：`tests/test_entity_binding.py`。

## 一句话

跨系统作业的权威实体只有**住院号**；病案号以 **HIS 住院登记**为准，首次绑定后落本机绑定库。
**有歧义就拒判，不自动合并、不自动取其一。**

## 为什么必须拒判

同一住院号出现在两份病历包里、或者同名却是不同住院号 —— 这两种情形一旦让工具
「挑一个」，挑错的那一份会一路带到首页提交，最后变成一份**对不上号的病案首页**。
「哪个才是对的」是编码员与信息科的判断，不是工具的判断。

## 三类歧义与错误码

| 歧义 | 错误码 | 触发条件 | 拒判行为 |
|---|---|---|---|
| 同一住院号出现在多份病历包 | `E1301` | 同一住院号在**同一类来源**里出现多份（如两份文件投递包） | 列出两份来源路径 + 差异字段，不合并 |
| 同名不同住院号 | `E1302` | 同一个姓名名下有 ≥2 个住院号 | 列出全部候选住院号与来源，不按姓名合并 |
| 病案号与已有绑定对不上 | `E1303` | 同一住院号对应多个病案号；或病案号已被别的住院号占用；或已绑定住院号再来一个新病案号 | 并列两个病案号/住院号，不替人挑 |
| 住院号缺失 | `E1304` | 包内取不到住院号（无权威主键） | 显式报错，不猜 |

**跨来源不算歧义**：文件投递（`file_drop`）与 HIS 只读视图（`his_view`）拿到同一个
住院号且病案号一致 —— 那是互相印证，不是重复投递，拒判反而把正常的交叉核对堵死。

## 落库位置与配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `CF_HOME` | `~/.frontpage_fill` | 本机作业台账目录 |
| 绑定库文件 | `$CF_HOME/frontpage.sqlite3` | 与字段态 / 审计行共用同一个 SQLite 文件，表名互不重叠 |

两张表：

- `entity_binding` —— 住院号（主键） ↔ 病案号 绑定，含姓名、来源类型、来源路径、绑定时间；
  按 `case_no` 建索引（反查「这个病案号是不是别的住院号的」）。
- `entity_pending` —— **待人工处理清单**：每条歧义一行，含歧义类型、错误码、说明、
  候选住院号、来源文件路径、差异字段、创建时间、处理状态。

首次绑定写 `entity_binding`；之后的同住院号来源**复用首次绑定**（不覆盖 —— 覆盖等于
默默改号）。若新来源的病案号与库里不一致 → 拒判（`E1303`）。

## 拒判落到哪里

拒判时做三件事，缺一不可：

1. 歧义清单进 `entity_pending`（落库，进编码员的待人工处理清单）；
2. 拒判原因写进**整单记录**（`OrderStateMachine.mark_blocked`：错误码 + 说明 + 一行留痕）；
3. 抛 `EntityAmbiguityError`，异常上带完整歧义清单
   （`ambiguities` / `blocked_inpatient_nos`）。

**整单状态不推进**：仍停在 `received`。一旦推进到 `extracting` / `candidates_ready`，
界面上就会把这单显示成「已在处理」，而实际上它连身份都没对齐。

> 歧义拒判**不落** `rejected` —— 整单态里的 `rejected` 专指平台回执 `rejected`，
> 混用会让编码员分不清是自己没确认还是平台不收。

## 差异字段

同一住院号的多份来源不一致时，逐项比对下列字段并列出**差在哪儿**：
病案号、姓名、性别、年龄、入院时间、出院时间、科别、科室（外加来源表自带的其它列）。

## 用法

```python
from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.state import EntityBindingService, candidates_from_package

package = load_case_pack(case_dir)
candidates = candidates_from_package(package, source_path=str(case_dir))
outcome = EntityBindingService().bind(candidates)   # 有歧义则抛 EntityAmbiguityError
```

## 与主路径的关系

| 环节 | 本模块的位置 |
|---|---|
| 入站 | 三种取数形态产出统一 `CasePackage` 后，先过实体绑定 |
| 编排 | 绑定通过才进 `extracting`（顺序由调用方保证） |
| 提交 | 幂等键 `inpatient_no + submit_version` 的另一半就是这里的住院号 |

## 未实连范围

本模块只读写**本机** SQLite，不连任何院内系统；住院号与病案号的**权威来源始终是
HIS 住院登记**。本轮未实连真实 HIS 环境 —— 绑定行为用真实形态的脱敏病历包目录
（真文件、真 CSV、真 `file_drop` 适配层）验证，字段与口径与 `spec.md` 的最小数据
格式一致。
