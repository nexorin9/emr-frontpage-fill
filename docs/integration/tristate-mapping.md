# 源产品三态词汇 → 本轮字段三态：映射表与差异说明

> 对应任务 41。映射表落盘在 `src/frontpage_fill/source_tristate.py`
> （`SOURCE_STATUS_TO_FIELD_STATUS`），出参适配落
> `src/frontpage_fill/tools/base.py::ToolResult.from_source_output`，
> 对照测试落 `tests/test_tristate_equivalence.py`。

## 一句话

**源产品的工具出参用「一次调用一个状态」的三态（`completed` /
`completed_no_finding` / `failed`）描述「这次调用怎么样」；本轮把它下沉到
字段级（`filled` / `absent` / `failed`）描述「这一栏现在是什么状态」。
映射表逐项钉死，映射表与实现不一致时对照测试硬失败。**

## 映射表

| 源产品 `analysis_status` | 本轮字段三态 | 判定算子 | 代码证据 |
|---|---|---|---|
| `completed` | `filled` | 源侧调用成功并给出了结论 → 本轮「取到值」 | `classification.py:120` / `grounding.py:182` / `report_generation.py:198` |
| `completed_no_finding` | `absent` | 源侧调用成功但这个要素没有 → 本轮「来源中确无」（不是失败） | `grounding.py:190` / `grounding.py:226` |
| `failed` | `failed` | 源侧调用失败 → 本轮「取材失败」（阻塞项） | `classification.py:127` / `grounding.py:239` / `report_generation.py:207` |

证据路径全在 `github_ref/MedRAX/medrax/tools/` 下。源产品词表**封闭为三个值**
（`grep -rn analysis_status github_ref/` 覆盖 9 个工具，没有第四个值），
因此映射表也恰好三条。

**为什么「没找到」不能映成 `failed`**：本轮三态里 `absent` 与 `failed` 的
处置动作完全不同 —— `absent` 可按「-」提交并附说明（不是缺口），
`failed` 是阻塞项（不得确认、不得按空值提交、必须重试取材）。
把 `completed_no_finding` 映成 `failed`，会让「本来就没有」的栏位逼编码员
去重试一个根本没坏的来源；反过来把 `failed` 映成 `absent`，一次可见的故障
就被改写成「来源中确无」，故障现场从此消失 —— 没人知道该找信息科还是该回
原文核对。这两条是本轮三态纪律的红线，因此由对照测试逐项钉住。

## 差异：源为工具级，本轮为字段级

源产品那套三态与本轮三态**只共享语义档位，不共享作用域与配套规则**。
以下五条差异是本轮领养时必须自己补上的部分：

| # | 差异 | 源产品（工具级） | 本轮（字段级） | 本轮落点 |
|---|---|---|---|---|
| 1 | **作用域粒度** | 一次工具调用 = 一个状态 | 一栏（首页字段）= 一个终态；多个来源各报各的 | `tristate.resolve_outcomes` 按「取到值 > 取材失败 > 来源中确无」收敛成一栏一终态 |
| 2 | **失败信息** | `failed` 只带一句 `error_details` / `error` 字符串 | `failed` 必须带**错误码**；`absent` 必须带 `reason` | `translate_source_metadata` 补齐：失败落 `E2002`（取材失败），确无补一句固定口径的 `reason` |
| 3 | **多来源合并** | 单工具单状态，没有合并问题 | 同一栏可能同时收到 `filled` + `failed` + `absent` | 取到值优先；失败来源留痕在 `degraded_sources`，**不改判**该栏终态 |
| 4 | **失败支更细** | 只有单一 `failed` | 失败支再分「取材失败」与「出处失效」（`FailureCause`） | 出处失效的下一步动作是**人工回原文核对**，不是重试取材 |
| 5 | **出处坐标系** | 影像 bbox（模型坐标 + 原图坐标两套） | 文书句子 + 行号 + 字符区间 | `tools/evidence_anchor.py` 的锚点校验结论 `verified` / `no_anchor` / `drifted` / `out_of_range` / `source_missing` |

第 5 条的对应关系钉在 `ANCHOR_STATUS_SOURCE_STATUS`（`tools/evidence_anchor.py`）：
锚点结论换了词，**语义档位没换** —— `verified` ≡ `completed`、
`no_anchor` ≡ `completed_no_finding`、三个失败原因同属 `failed`。

## 落地点

| 位置 | 作用 |
|---|---|
| `src/frontpage_fill/source_tristate.py::SOURCE_STATUS_TO_FIELD_STATUS` | 映射表本体（唯一真源） |
| `src/frontpage_fill/source_tristate.py::map_source_status` | 词表不认识就抛 `E3101`，不静默兜底 |
| `src/frontpage_fill/source_tristate.py::translate_source_metadata` | 源元数据 → 本轮元数据（补 `reason` / `error_code`，留 `source_analysis_status` 与 `source_metadata` 供回溯） |
| `src/frontpage_fill/tools/base.py::ToolResult.from_source_output` | 源形态出参 → 本轮统一出参契约 `(Payload, Metadata)` |
| `src/frontpage_fill/tools/evidence_anchor.py::ANCHOR_STATUS_SOURCE_STATUS` | 锚点结论 ↔ 源三态的对应（导入时校验词表封闭） |

## 对照测试守什么

`tests/test_tristate_equivalence.py` 守五件事：

1. **逐项钉住映射表** —— 三条映射逐条断言，词表封闭（不多不少三条），
   映射目标恰好铺满本轮字段三态且**互不重合**（`failed` 与 `absent` 不得合并）；
2. **源语义样例输入 → 本轮预期三态** —— 取源产品真实出参形状（分类 / 定位 /
   报告生成三个工具的元数据原样）走完整链路：源出参 → 统一出参契约 →
   字段级候选 → 一栏一终态，断言终态就是映射表说的那一档；
3. **等价路径** —— 同一件事用源词汇与用本轮词汇分别声明，走同一段下游链路，
   终态必须逐条相等（两种词汇，同一个结论）；
4. **不留人工豁免开关** —— 对照测试文件自身不得出现 `skip` / `xfail` 之类
   的人工放行口（有后门，纪律就作废了）；
5. **文档与映射表一致** —— 本文档必须同时写清三个源词汇、三个本轮词汇与
   「工具级 → 字段级」的差异说明，且每个源词汇与它的目标写在同一行。

第 1 条与第 2 条合起来就是「映射表与实现不一致时测试必须失败」：
改了表 → 第 1 条炸；改了实现（工具级 → 字段级的落点）→ 第 2 条炸；
表与实现都没改而文档漂了 → 第 5 条炸。

## 错误码

| 码 | 触发条件 | 处置建议 |
|---|---|---|
| `E3101` | 源产品 `analysis_status` 词汇不认识 / 缺失；或源出参自相矛盾（说「没找到」却带着 payload） | 检查来源工具的出参契约；不要静默兜底成失败 —— 兜底会把「不认识一种状态」变成「一次取材失败」，故障现场就丢了 |
