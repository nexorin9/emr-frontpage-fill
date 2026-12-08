# 金标准夹具（tests/gold/）

判定内核的 truth 放这里：**人工标注的字段级判定**，参与通过判定。

## 本目录内容

| 文件 | 内容 |
|---|---|
| `case_packages.json` | 30 份脱敏教学样例病历包（输入侧）：文书行数组 + 结构化来源行 |
| `annotations.jsonl` | 60 条字段级标注（判定侧），每行一条 JSON |
| `icd_sample_dictionary.json` | 样例 ICD 字典表（fixture，非官方全量库） |
| `PROVENANCE.md` | **溯源与局限**：从哪来、谁标的、哪些没做到（先读这个） |

> 病历包里的文书对象除 `doc_id / doc_type / encoding / lines` 外还有一个可选字段 `decodable`：
> 缺省按 `true` 处理；写 `false` 表示该文书的字节流**三种编码都解不开**（任务 19 为复现
> 「文书取材失败」这一真实形态加的，详见 `PROVENANCE.md` §7）。

## 硬约束

- 样例**不得**由规则生成器产出（生成器按规则造数，规则当然全过，属自证循环）。生成数据只允许进 `tests/stress/`。
- 负样本占比 ≥ 50%，覆盖：应判不出、应判错、编码员分歧项、字段缺失、口径冲突、文书自相矛盾。
- 出处锚点必须可回放：文书记锚点的，字符区间切片必须等于原文句。
- `tests/gold/` 与 `tests/stress/` 物理分开：数据文件不同名、case_id 不撞号。

## 单条记录字段

| 字段 | 说明 |
|------|------|
| `annotation_id` | 标注唯一编号（GOLD-A01 … GOLD-A60） |
| `case_id` | 所属病历包 |
| `dataset` | 固定 `gold` |
| `field_name` | 判定的是首页哪个栏位（主要诊断 / 主要手术 / 诊断代码 / 离院方式 …） |
| `input` | 该次判定的上下文：案例摘要、诱导候选值与候选来源 |
| `expected_verdict` | 期望判定：`filled` / `absent` / `failed` / `manual` |
| `expected_value` | 期望值；非 `filled` 态一律为 `null` |
| `expected_basis` | 依据：文件 + 文号 / 条款 + 原文摘录 |
| `expected_source` | 出处：文书 + 行号，或结构化来源 + 行 + 字段 |
| `evidence` | 可回放锚点：`{doc_id, line_no, quote}` 或 `{table, field, value}` |
| `is_negative` | 是否负样本 |
| `negative_class` | 负样本类别（正样本为 `null`） |
| `failure_reason` | `failed` 态专用：失败原因与错误码 |
| `disagreement` | 编码员分歧项专用：两方取值、仲裁人、仲裁结论、仲裁依据 |
| `annotator` | 标注人 |
| `reasoning` | 人工判断理由 |

## 判定取值域

| 判定 | 含义 | 产品内对应 |
|---|---|---|
| `filled` | 取到值且有依据 | 字段候选 → 人工确认后可进提交体 |
| `absent` | 来源中确无 | 提交体按 `-` 填并附说明 |
| `failed` | 取材 / 校验失败 | **绝不进提交体**，不得当作空值 |
| `manual` | 来源有内容但有冲突或无明文算子 | 留空并说明 / 交人工裁定，不自动取值 |

**任务 19 的「拒判率」口径**：正确落在 `absent` / `failed` / `manual` 三类的条数占比（见 `PROVENANCE.md` §4）。

## 自检

```bash
python3 -m pytest tests/test_gold.py -q
```

覆盖：规模与字段完整性、负样本比例 ≥ 50%、六类负样本齐备、锚点逐条回放、编码结构与字典覆盖、与压力集物理分开。

## 回归评测（任务 19）

```bash
python3 scripts/eval_gold.py     # 写 reports/gold-matrix.md 与 reports/gold-matrix.json
python3 -m pytest tests/test_gold_regression.py -q
```

评测把本目录的 60 条标注跑一遍**产品自己的判定路径**（物化成真实形态文件 → `file_drop` 适配器
→ 取材工具 → 字段级三态），出混淆矩阵与 precision / recall / 拒判率；
口径、门槛与逐条整改指向见 `reports/gold-matrix.md`。
