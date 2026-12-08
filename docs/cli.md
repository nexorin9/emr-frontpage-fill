# CLI 运维通道参考

> **CLI 是运维与排障通道，不是岗位日常入口。** 编码员日常在桌面窗口里干活
> （拖病历包 → 逐条确认 → 提交）；CLI 用在窗口之外：**跑一份 / 复盘一单 /
> 导一批 / 跑回归 / 自检环境**。

命令入口统一是 `python3 -m frontpage_fill.cli <子命令>`（也可装成
`frontpage-fill` 命令行）。所有凭据位只从环境变量读，代码内不出现连接串与
令牌字面量。

---

## 一、运维子命令

| 子命令 | 用途 | 关键参数 |
|---|---|---|
| `run` | 运维跑单：按入站形态取病历包 → 取材 → 守门 → 三态统计 | `--source file\|his\|report`、`--case`、`--inpatient-no`、`--out`、`--operator` |
| `submit` | 端到端跑一单：候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出 | 同 `run`，另加 `--adopt` / `--rewrite` / `--blank` / `--submit-version` |
| `replay` | 从轨迹 JSON 重建字段候选与出处，输出可读复盘文本 | `--trace`、`--out` |
| `export` | 导出三件套：首页填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON | `--trace` 或 `--case`、`--audit`、`--out` |
| `eval` | 跑金标准回归：混淆矩阵 + precision / recall / 拒判率，并判门槛 | `--out` |
| `doctor` | 环境变量与端点连通性自检 | `--json` |

### `run` —— 跑一份

`run` 比 `extract` 多走一步**守门**：把这份首页按规则核一遍，硬违规当场报出来
（会拦下提交），经验推断的结论进待确认清单（只提示不拦）。运维跑一单时先看
守门结论，再决定要不要提交。

产物：`frontpage-candidates.csv`（候选 + 出处）、`guard-report.json`（守门报告）、
`frontpage-run.json`（取材轨迹）、`trace-<住院号>-v<版本>.json`（可审计轨迹批次）。

### `submit` —— 端到端跑一单

把主干一次跑通：一份住院病历包进来到回执与三件套导出，中间过**四道闸门**，
任何一道不过都不往下走：

| 闸门 | 不通过时 | 出站了吗 |
|---|---|---|
| 守门（硬违规） | 退出码 7，逐条列出违规与依据原文 | **没有** |
| 确认闸门（未确认栏位 / 取材失败栏位） | 退出码 8，未确认栏位逐个点名 | **没有** |
| 幂等闸门（同一把键已绑过另一份内容） | 显式报错，让你换提交版本 | 视情况 |
| 降级闸门（模型不可达） | 拒绝提交，只交原文片段与出处位置 | **没有** |

确认动作逐条给，每一条都对应编码员在窗口里点的那一下：

```bash
python3 -m frontpage_fill.cli submit \
  --case <病历包目录> --out out/ --operator 李编码员 \
  --adopt 主要诊断 --adopt 其他诊断 --adopt 主要手术 \
  --rewrite 离院方式=转院 \
  --blank 其他诊断=本次住院无其他诊断
```

**没给的栏位就是没确认** —— 链路不会替人拍板（退出码 8，一次出站请求都不发）。
出站对接面是院内病案平台接口，凭据位 `CF_MPI_BASE_URL` / `CF_MPI_TOKEN` /
`CF_MPI_APP_KEY` 只从环境变量读。

产物：候选 CSV + 守门报告 + 取材轨迹 + **回执 JSON** + 三件套（填报表 xlsx /
审计行 csv / 轨迹 json）。

> 端到端回归用例在 `tests/test_e2e_flow.py`；一条命令跑全链（含本地平台替身）
> 见 `scripts/e2e.sh`。

### `replay` —— 复盘一单

复盘是**事后**动作：病历包已经不在手边，但轨迹还在。`replay` 从轨迹里把候选、
出处、锚点校验与确认留痕重建出来，不重跑取材也能把「这一栏为什么填成这个」
讲清楚。锚点会拿轨迹里的病历包**重新校验一遍**：原文被改写就报漂移，不静默改区间。

吃两种轨迹形状：

| 轨迹形状 | 复盘答什么 |
|---|---|
| 取材轨迹（`extraction-trace.json` / `frontpage-run.json`） | 这一栏取到了什么、出自哪句 |
| 可审计轨迹批次（`trace-<住院号>-v<版本>.json`） | 这一栏最后填成了什么、谁确认的、什么时候 |

产物：`replay-report.json`（结构化）+ `replay-report.txt`（人可读）。

### `export` —— 导一批

导出**三件套**：病案首页填报表（xlsx，表头冻结）、逐字段审计行（csv）、取材轨迹
（json）。文件名带住院号与提交版本（与幂等键同源）。

审计行优先用 `--audit` 指定的确认台账；没给就导**候选态**行（动作列写
「未确认（候选态）」，确认人留空）—— 没确认过的事不能写成确认过。

### `eval` —— 跑回归

与 `scripts/eval_gold.py` 同一份实现（CLI 只是把它调起来，不另写一份评测逻辑，
两份口径迟早分叉）。只读人工标注的 `tests/gold/`；`tests/stress/` 是生成集，
**不参与任何指标**。

### `doctor` —— 自检环境

只回答「跑不起来到底卡在哪」：环境变量没配、端点连不上、还是本机台账目录没权限。

**一条纪律贯穿 doctor：只报「有没有配」，不报「配的是什么」。** 凭据位
（API key / 令牌 / 口令）的明文一律不进输出 —— 自检日志经常被贴进工单、贴进
微信群，贴出去的就是泄露。端点只显示 **主机:端口**（不含路径、账号、查询串）
与可达性；端点可达性用**一次 TCP 连接**判定（不开业务请求）。

---

## 二、入站形态（`run --source`）

形态是**入站选择**，不是三条并行的业务路径：取回来之后编排、守门、导出走的都是
同一条主路径。排障时三类故障都要有复现入口 —— 投递包缺列、HIS 视图列改名、
报告接口超时。

| `--source` | 走哪条取数路 | 凭据位 | 必填参数 |
|---|---|---|---|
| `file`（默认） | EMR 病历包文件投递 | 不取凭据 | `--case` |
| `his` | HIS 只读视图（只读 SQL） | `CF_HIS_DSN` / `CF_HIS_USER` / `CF_HIS_PASSWORD` | `--inpatient-no` |
| `report` | LIS / PACS 报告接口 | `CF_REPORT_BASE_URL` / `CF_REPORT_TOKEN` | `--inpatient-no` |

参数与形态不配套时**显式报错退出码 2**：「参数没给」与「来源里确无」是两种完全
不同的现场，混起来会把排障引到错误的方向上。

> 各形态的字段范围不同：HIS 视图这一路不承载自由文书，报告接口这一路不承载
> 结构化来源与住院登记。**哪一路没带某类来源，那一栏落 `absent`（来源中确无），
> 不落 `failed`（取材失败）** —— 查不到与查询挂了是两回事。

---

## 三、退出码

| 退出码 | 含义 | 谁会返回 |
|---|---|---|
| `0` | 正常产出 | 全部子命令 |
| `2` | 参数不合法 / 提取失败（错误行带错误码，如 `[E1001]`） | 全部子命令 |
| `3` | 编排未收敛 / 本栏判不出（**缺口字段清单在输出里**） | `run` / `extract` / `anchor` / `main-operation` / `other-diagnosis` / `admission-condition` |
| `4` | 降级：模型不可达或产出不可用 —— 只给原文片段与出处位置，**未选值、未填字段、未提交** | `primary-diagnosis` / `main-operation` / `admission-condition` / `degrade` |
| `5` | 自检必填项缺失（缺哪几项会点名） | `doctor` |
| `6` | 金标准回归跑通了但**未达门槛**（不掩盖，误判明细在 `reports/gold-matrix.md` 里逐条列着） | `eval` |
| `7` | 守门有硬违规：按规则这份首页该被拦下，先改字段再提交 | `run` / `submit` |
| `8` | 尚有未确认栏位：**未确认栏位不进提交体**，本次不出站 | `submit` |
| `9` | 平台明确拒收（平台错误码原样透出）；改完字段须换**新的提交版本**重提 | `submit` |
| `10` | 平台状态未知（超时 / 服务端错误退避耗尽）；用**同一把幂等键**重投，不会落第二份首页 | `submit` |

退出码 `3` 与 `7` 的区别值得记牢：**`3` 是这一单还没取齐**，`7` 是**取齐了但不合格**。
两者产物都已落盘，可以直接查候选 CSV 与守门报告。

---

## 四、典型排障动线

```bash
# 1) 环境自检：先看配置位齐不齐、端点通不通（输出里不会有密钥明文）
python3 -m frontpage_fill.cli doctor

# 2) 跑一份，看守门结论（硬违规会拦下提交）
python3 -m frontpage_fill.cli run --case <病历包目录> --out out/

# 3) 复盘一单：这一栏为什么填成这个
python3 -m frontpage_fill.cli replay --trace out/frontpage-run.json --out out/

# 4) 导三件套交出去
python3 -m frontpage_fill.cli export --trace out/frontpage-run.json --out out/

# 5) 端到端跑一单：确认过的才提交，回执与三件套一起落
python3 -m frontpage_fill.cli submit --case <病历包目录> --out out/ --operator 李编码员 \
  --adopt 主要诊断 --adopt 其他诊断 --adopt 主要手术 --adopt 离院方式

# 6) 改了规则之后跑回归，看三个数有没有回退
python3 -m frontpage_fill.cli eval --out reports/
```

---

## 五、相关文档

| 文档 | 内容 |
|---|---|
| `docs/integration/error-codes.md` | 三形态统一错误码表（码 / 触发条件 / 处置建议） |
| `docs/integration/execution-trace.md` | 取材轨迹的结构与可回放口径 |
| `docs/integration/local-store.md` | 本机台账（`CF_HOME`）与逐字段审计行 |
| `docs/integration/field-map.md` | 换院区改映射表不改适配器代码 |
| `uis/UI_BASELINE.md` | 窗口侧的视觉基线（CLI 不涉及） |
