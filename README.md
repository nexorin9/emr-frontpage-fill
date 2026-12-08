# 病案首页智能填报

> 病案编码员把一份住院病历包拖进窗口，十几秒内看到首页主要诊断、手术操作、离院方式的候选值 —— 每条都带出处文书、原文句与行号；逐条确认后提交病案平台，回执返回病案号与版本号。

住院病案首页 40 余栏，人工翻 4–6 份文书才能凑齐。本工具把「找那句话」这一步交给程序：从结构化导出表与出院记录等文书并行取材，给出候选值与**可回跳的出处**（文书 + 行号 + 字符区间），剩下的判断与确认仍由编码员逐条做完。本工具只产出候选值与填报表，**不出诊断建议或治疗建议**，不自动签名或代签；模型输出未经人工逐条确认不进入提交体。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 病案室编码员 | 出院后 24 小时内拿到待编码的住院病历包，今天要处理 8–15 份 | 首页主要诊断、手术操作、离院方式等字段的候选值与出处，逐条确认后即可提交病案平台 |
| 病案质控岗 | 抽查已填报的首页，某一栏看着不对劲 | 该栏填成这样的出处文书、原文句与行号，两步之内回跳原文核对 |
| 信息科 | 排查某份病历包为什么有一栏填不出来 | 每个来源的取数状态分得清：取到了 / 来源里确实没有 / 取材过程失败 |
| 医保办（只读） | 月度复核出院诊断口径是否与清单一致 | 逐字段的候选值与依据出处，识别「首页主诊断」与「结算清单主诊断」的混用 |

## 能力要点

- **一份病历包一次读完**：结构化导出表与出院记录等文书并行取材，首页多个字段同时出候选值；同一字段双路来源交叉核对，一致则合并来源，不一致则并列交给人看。
- **每条候选都指得到原文**：带出处文书、行号与字符区间 —— 出处片段在原文上切片必须等于原文句，这是硬校验。字段 → 出处 → 原文句，2 步可达。
- **出处随原文校验，不是一张旧截图**：病历包被重投、原文被改写时，原先那句的字符区间可能已经指向别的内容。工具每次回放都重新校验，对不上就**明说这一栏对不上**（并给出该区间当前的原文），绝不把区间悄悄挪到「差不多」的位置。
- **「查不到」和「查坏了」分得清**：来源里确实没有（来源中确无）与取材过程出错（取材失败）是两种状态，失败不会伪装成空值，也不会悄悄改数据；取材失败该**重试取材**，出处失效该**回原文人工核对**。
- **两套口径不混用**：包里带了医保结算清单时，清单口径的主诊断只作参考、不回填首页。两份口径取值不同就**并列摆出来**交人裁定，拦截理由写进逐字段审计行。
- **难判的那一栏只给候选**：主要诊断的选取规则没有同等颗粒度的明文条文，工具不替人拍板 —— 模型给候选、给理由、指出处（到行号与字符区间），一律标「经验推断」并登记进待确认清单。模型不可达时只交原文片段与出处位置，不选值、不填字段、不提交。
- **现场脏数据照单全收**：GB18030 生僻字、多表头、合并单元格、空诊断栏、脏行、超长字段都能读进来；读不动的部分留痕而不是猜 —— 缺列时整源作废并报出缺哪几列。

## 快速开始

### 依赖

Python ≥ 3.10；桌面形态（PySide6）需要 Windows 10/11 或 Linux 桌面环境，无显示环境下 CLI 竖切同样可跑。全部依赖见 `requirements.txt`：PySide6、pydantic、httpx、openpyxl、pytest。

### 安装

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install -e .                     # 把 src/ 装进当前环境，命令可直接跑
cp .env.example .env                # 复制配置占位（带注释的凭据位清单），按院内实际填写
```

### 配置

配置一律走环境变量，代码内不出现任何连接串或令牌字面量。`.env.example` 是带注释的凭据位占位清单，复制为 `.env` 后按院内实际填写。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `CF_HOME` | `~/.frontpage_fill` | 本机状态、审计行与轨迹的落库目录 |
| `CF_MODEL_BASE_URL` / `CF_MODEL_API_KEY` / `CF_MODEL_NAME` | 无 | 模型网关（OpenAI-compatible 协议）；缺失时只出原文候选片段与出处位置，不自动选值 |
| `CF_MODEL_TIMEOUT` / `CF_MODEL_TEMPERATURE` / `CF_MODEL_MAX_RETRIES` | `30` / `0.0` / `2` | 单次调用超时（秒）/ 采样温度 / 可重试错误的最大重试次数 |
| `CF_MPI_BASE_URL` / `CF_MPI_TOKEN` / `CF_MPI_APP_KEY` | 无 | 病案平台首页提交接口根地址 / 令牌 / 应用标识 |
| `CF_MPI_SUBMIT_PATH` / `CF_MPI_TIMEOUT` | `/api/v1/medical-record/frontpage` / `20` | 提交路径（各院前缀不同，改这项不改代码）/ 单次提交超时；超时按 `E2903` 落 `pending_ack`，用**同一把幂等键**重投，不自动重发 |
| `CF_HIS_DSN` / `CF_HIS_USER` / `CF_HIS_PASSWORD` | 无 | HIS 只读视图连接信息（只读账号）；DSN 不要带账号口令 |
| `CF_HIS_QUERY_TIMEOUT` / `CF_REPORT_TIMEOUT` | `15` / `15` | 单条只读 SQL 超时 / 单次报告查询超时；超时只让该来源落 failed，其余来源继续取材 |
| `CF_REPORT_BASE_URL` / `CF_REPORT_TOKEN` / `CF_REPORT_REPORTS_PATH` | 无 / 无 / `/api/v1/reports` | 报告接口根地址 / 令牌 / 查询路径（各院前缀不同，改这项不改代码） |
| `CF_ADAPTER_FIELD_MAP` | 随包默认表 | 本院字段名映射表（视图名 / 导出表头列名 / 报告接口字段名）。换院区只改这张表，不改代码；格式见 `docs/integration/field-map.md` |
| `CF_ICD_DICTIONARY` | 随包样例表 | 本院 ICD 字典表（诊断 ICD-10 + 手术 ICD-9-CM-3）。随包那张只覆盖样例包里的 3 个编码，**不冒充官方全量库**；格式见 `docs/integration/icd-dictionary.md` |
| `CF_ICD_BUSINESS_RULES` / `CF_FRONTPAGE_TEMPLATE` | 随包默认表 | 编码业务校验规则表（`经验推断` 条目只进待确认清单、不拦提交）/ 院内首页模板表（必填栏集合的唯一真源；各院不同、随版本变，不写死在代码里，读不动会显式报错不静默放行）。格式见 `docs/integration/guard-icd-layers.md` 与 `docs/integration/guard-coverage.md` |

### 构建与验证

```bash
python3 scripts/build_demo_fixture.py      # 生成真实形态样例病历包（GB18030 出院记录 + 多表头导出表）
python3 -m pytest tests/ -q                # 跑测试：竖切主路径 / 锚点回放 / 字段三态 / 令牌层 / 主屏骨架
python3 -m frontpage_fill.cli extract --case tests/fixtures/case_pack_demo --out out/   # 跑一份病历包 → 候选值与取材轨迹
python3 -m frontpage_fill                  # 起主窗口（桌面常驻形态）：导入 → 逐栏确认 → 提交 → 回执落状态栏
```

### 主命令速查

```bash
# 跑一份住院病历包 → 候选值 CSV + 取材轨迹 JSON
python3 -m frontpage_fill.cli extract --case tests/fixtures/case_pack_demo --out out/
# 端到端跑一单：候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出
python3 -m frontpage_fill.cli submit --case tests/fixtures/case_pack_demo --out out/ \
  --operator 李编码员 --adopt 主要诊断 --adopt 其他诊断 --adopt 主要手术 --adopt 离院方式
# 主要诊断候选（模型给候选与理由，不自动选定）→ 候选 CSV + 待确认清单
CF_MODEL_BASE_URL=http://127.0.0.1:8765/v1 CF_MODEL_API_KEY=local-stub CF_MODEL_NAME=local-stub \
  python3 -m frontpage_fill.cli primary-diagnosis --case tests/fixtures/case_pack_demo --out out/
# 出处回放：字段 → 出处 → 原文句（2 步）→ 回放记录 JSON
python3 -m frontpage_fill.cli anchor --case tests/fixtures/case_pack_demo --out out/
# 模型不可达时的降级取材（只交原文片段与出处位置）→ 降级报告 JSON
python3 -m frontpage_fill.cli degrade --case tests/fixtures/case_pack_demo --out out/
# 环境自检（只报「有没有配」与可达性，不打印密钥明文）
python3 -m frontpage_fill.cli doctor
```

## 命令 / API / 配置说明

### 关键配置项

完整配置表见上文「快速开始 → 配置」，逐项说明见 `.env.example`。所有凭据位只从环境变量读取；`doctor` 自检只打印「是否已配置」与端点可达性，不打印密钥明文。CLI 运维通道的完整用法（六个运维子命令 `run` / `submit` / `replay` / `export` / `eval` / `doctor`、入站形态、退出码表、排障动线）见 **`docs/cli.md`**。

### CLI 子命令与接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `python3 -m frontpage_fill.cli extract` | 跑一份住院病历包，产出带出处的首页候选值、取材轨迹与口径核对结论 | `--case <病历包目录>`（必填）、`--out <产物目录>`（默认 `out/`） |
| `python3 -m frontpage_fill.cli submit` | 端到端跑一单：候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出；**未确认栏位与守门硬违规都在出站前拦下** | `--source file\|his\|report`、`--case`、`--inpatient-no`、`--out`、`--operator <确认人>`、`--adopt <字段名>`（可重复）、`--rewrite <字段名=新值>`、`--blank <字段名=原因>`、`--submit-version`（默认 1） |
| `python3 -m frontpage_fill.cli run` | 运维跑单：按入站形态取病历包 → 取材 → 守门 → 三态统计 | `--source file\|his\|report`（默认 `file`）、`--case`、`--inpatient-no`、`--out`、`--operator` |
| `python3 -m frontpage_fill.cli primary-diagnosis` / `main-operation` / `other-diagnosis` / `admission-condition` | 四个栏位专用的取材子命令：主要诊断候选、主要手术选择与排序、其他诊断排序（并发症先于合并症）、入院病情四取值判定；**均不自动选定**，产出候选与待确认清单 | `--case`（必填）、`--out`、`--pending <清单路径>`、`--hint <口径提示>` |
| `python3 -m frontpage_fill.cli anchor` | 出处回放：字段 → 出处 → 原文句（2 步），并随当前原文校验锚点；原文被改写 / 区间越界 / 来源缺失都显式报错，**不静默改区间** | `--case` 或 `--trace`（二选一）、`--field <字段名>`（可重复）、`--out` |
| `python3 -m frontpage_fill.cli degrade` | 跑模型相关的两栏取材；**模型不可达时只交出原文片段与出处位置**（不选值、不填字段、不提交） | `--case`（必填）、`--out`、`--pending`、`--resume`（模型恢复后续跑同一单，已解决的栏不再重复调模型） |
| `python3 -m frontpage_fill.cli replay` / `export` | 从轨迹 JSON 重建字段候选与出处输出可读复盘文本 / 导出三件套（首页填报表 xlsx + 审计行 csv + 轨迹 JSON） | `--trace`（`replay` 必填）或 `--case`、`--audit`、`--out` |
| `python3 -m frontpage_fill.cli eval` / `doctor` | 跑金标准回归（混淆矩阵 + 三指标并判门槛）/ 环境变量与端点连通性自检（**不打印密钥明文**） | `--out`、`--json` |
| `POST {CF_MPI_BASE_URL}{CF_MPI_SUBMIT_PATH}` | 出站：病案平台首页提交（仅提交人工确认过的字段；凭据 `CF_MPI_TOKEN` / `CF_MPI_APP_KEY` 从环境变量读） | 报文字段集、幂等语义与错误码表见 `docs/integration/mpi-submit-spec.md`；窗口里的「提交首页」按钮与 CLI `submit` 走同一条链路 |
| `GET {CF_REPORT_BASE_URL}{CF_REPORT_REPORTS_PATH}` | 入站：检验 / 病理 / 影像报告正文 | 请求带 `inpatient_no` 与 `report_type` 两参数，令牌 `CF_REPORT_TOKEN` 从环境变量读；回包字段集与条目三态 → 字段三态的映射见 `docs/integration/report-api-spec.md` |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 病历包路径不存在 / 无可识别来源 | `[E1001]` / `[E1004]` 提取失败 | 检查 `--case` 路径与目录内文件类型 |
| 文件编码无法识别 / 文书格式读不动 | `[E1002]` 该来源整源失败，**其余来源继续取材** | 确认是 UTF-8 / GBK / GB18030 文本；旧版 `.doc` 请另存为 `.docx` |
| 结构化来源缺列 / 字段超长 / 映射表坏了 | `[E1003]` 整源 failed 并带回缺失列名，**不从残缺文件推断任何值** / 截断至 2000 字符并在表备注留痕 / `[E1109]` 显式报错不静默退回默认表 | 按列名补齐导出表；如需完整原文从源系统重新导出；修 `CF_ADAPTER_FIELD_MAP` 指的 JSON 表 |
| HIS 连不上 / 无权限 / 字符集非 UTF-8 / 超时 | `[E1101]`–`[E1104]`，均不产半截包 | 按错误码核 DSN、只读账号授权与字符集；超时只让该来源落 failed |
| 报告接口超时 / 部分成功 / 回执错误码 | `[E1203]` / 成功部分入包、失败部分落 failed / `[E1204]` 原样透出对端错误码 | 按 `docs/integration/report-api-spec.md` 处置；同一 `exam_no` 重取幂等 |
| 一栏同时收到几种回报（取到值 / 查不到 / 读不动） | 收敛成**一个**终态：取到值 > 取材失败 > 来源中确无 | 取到值的那一路成立时，失败来源记在「降级来源」留痕，不改判本栏 |
| 一栏是「取材失败」/「出处失效」 | 界面文案分别是「取材失败」与「出处失效」，不得共用一条提示 | 前者**重试取材**，后者**回原文人工核对**；两者都**不进提交体** |
| 同一住院号两份病历包 / 同名不同住院号 | `[E1301]` / `[E1302]` 拒判，**不自动合并、不自动取其一** | 进待人工处理清单，列候选住院号与来源路径 |
| 本机台账打不开 / 不可写 | `[E1401]` 显式报错，**不静默跳过落库** | 查 `CF_HOME` 指向的目录是否可写；台账没落，这一栏的来路就查不回去了 |
| 工具名非法 / 工具执行异常 | `[E2001]` 重试上限 2 次后该字段落 failed / `[E2002]` 该字段落 failed，**其余来源继续** | 属编排配置或数据问题，查取材轨迹 JSON 里该轮的错误码 |
| 编码结构不合格 / 字典未覆盖 | `[E2102]` 不查表、不产出候选，标「结构不合格」/「字典未覆盖」并给最接近候选 | 核对导出的是临床版（`K35.9`）还是医保版（`K35900`）的码，别混用 |
| 编排未收敛 | `[E3001]` 显式报出缺口字段清单；`run` 退出码 3，候选 CSV 与轨迹照样落盘 | 补齐缺失来源或人工填写后重跑；**「来源中确无」不算失败** |
| 守门有硬违规 | `run` / `submit` 退出码 **7**，逐条列出并带依据文件、文号与条款原文；**一次出站请求都不发** | 按规则先改字段再提交；「待确认」（经验推断）只提示、不拦提交 |
| `submit` 退出码 **8** / **9** / **10** | 8 = 尚有未确认栏位，拒发且一次出站都不发；9 = 平台明确拒收（错误码原样透出）；10 = 超时或服务端错误退避耗尽，平台侧是否收到未知 | 8：逐栏做三选一再提交；9：按平台错误码改字段后**换新的提交版本**重提；10：用**同一把幂等键**重投，平台上不落第二份首页 |
| 锚点区间越界 / 内容漂移 / 来源缺失 | `[E2301]` / `[E2302]`（回放不返回原文句，但给出该区间当前内容）/ `[E2303]` | 人工核对该栏抄哪句；**工具不静默把区间挪到别处** |
| 模型网关未配置 / 不可达 / 答了但产出不可用 | `[E5001]` / 停在取材阶段只给原文候选片段与出处位置 / `[E2703]` 该栏落 failed 且轨迹标 `is_degraded=true` | 不自动选值、不填字段、不提交；模型恢复后从轨迹续跑；`E2703` 该**人工核对原文**（不是重试取材） |

> 完整错误码表（三形态统一口径：码 / 触发条件 / 处置建议）见 `docs/integration/error-codes.md`。

### 对接现有系统

| 方向 | 对端系统 | 形态 | 读/写 | 凭据位（全部取自环境变量） | 失败语义 |
|------|----------|------|-------|--------------------------|----------|
| 入站① | 院内 EMR / 病案室共享目录 | 病历包文件投递（xlsx / csv / tsv / txt / docx） | 读 | 无（本机目录） | 缺列 → 整源 failed（带缺失列名）；编码识别失败 → 该来源 failed，**其余来源继续取材** |
| 入站② | HIS 只读视图 / 存储过程 | 只读 SQL | 读 | `CF_HIS_DSN` / `CF_HIS_USER` / `CF_HIS_PASSWORD` | 连不上 / 无权限 / 字段改名 / 字符集 / 查询超时五类各给独立错误码 |
| 入站③ | LIS · PACS 报告接口 | HTTP GET | 读 | `CF_REPORT_BASE_URL` / `CF_REPORT_TOKEN` | 超时 → 该类报告 failed；部分成功 → 成功部分入包、失败部分落 failed；回执错误码原样透出；同一 `exam_no` 重取幂等 |
| 出站 | 病案平台首页提交 | HTTP POST | 写 | `CF_MPI_BASE_URL` / `CF_MPI_TOKEN` / `CF_MPI_APP_KEY` | 幂等键 = 住院号 + 提交版本；拒收（平台错误码原样透出）/ 超时（落 `pending_ack`，用**同一把幂等键**重投，平台上不落第二份） |

- **一致性**：三种入站形态产出**同一个**内部结构，同一份样例走三路逐字段相等（有 conformance 测试守住）；字段名映射表外置，换院区只改表不改代码。
- **院内边界**：只读 HIS 视图与报告接口，只写病案平台首页提交；不触碰医嘱、处方、收费与临床文书签署。
- **未实连范围**：院内真实端点（模型网关 / HIS / 报告接口 / 病案平台）本轮均以**协议级本地替身**验证，协议面与配置面已按正式规范实现；各对接页的「实连范围声明」逐条写明已实连与未实连部分。

## 典型场景

### 场景 1：编码员交接班后处理一份待编码病历包

1. **面板路径**：把病历包目录（结构化导出表 + 出院记录等文书）拖进窗口，或点空态里的「导入病历包…」从共享目录取。
2. 中栏字段表格给出主要诊断、手术操作、离院方式的候选值，每行带出处；点中一行 → 右侧出处面板给原文句与字符区间 → 点「回跳原文」核对那一句。
3. 在确认条里逐栏做三选一（采纳 / 改写 / 留空并说明）；四栏齐备后「提交首页」才可用，点击即出站，回执号回落在状态栏。

```bash
python3 -m frontpage_fill.cli extract --case tests/fixtures/case_pack_demo --out out/
# 打开 out/frontpage-candidates.csv：每行一个字段候选，含出处文书 / 行号 / 字符区间 / 原文句
```

### 场景 2：质控岗抽查某一栏填得对不对

1. **面板路径**：在窗口中栏的字段表格里点中该栏（例如「主要诊断」）→ 右侧出处面板直接显示出处文书、行号、字符区间与原文句。
2. 点「回跳原文」在原文窗口里核对那一句；锚点失效时原文窗口顶部会明说「锚点校验失败」并把锚定句与当前原文并排给出。
3. 若两路来源给出不同值，两个候选会在中栏并列出现，质控岗自行判断，工具不自动裁定。

```bash
python3 -c 'import csv;[print(r["候选值"],"|",r["出处文书"],r["行号"],"|",r["原文句"]) for r in csv.DictReader(open("out/frontpage-candidates.csv",encoding="utf-8-sig")) if r["字段名"]=="主要诊断"]'
```

### 场景 3：信息科排查某份病历包为什么少一栏

1. **面板路径**：窗口中栏那一行的取值状态列直接写着「取材失败」还是「来源中确无」——两者是不同的一句话；点这行，右侧出处面板给出该栏该做的下一步。
2. 状态栏的统一统计给出覆盖率与失败率两行数（两率不合并）。
3. 要定位到具体哪一轮、哪个来源、哪个错误码，再打开取材轨迹 JSON 逐轮看工具调用与状态。

```bash
python3 -c 'import json;t=json.load(open("out/extraction-trace.json"));[print(c["round"],c["tool"],c["field"],c["status"],c.get("error")) for c in t["tool_calls"]];print("收敛：",t["converged"],"缺口字段：",t["gap_fields"])'
```

## 输出样例

全量产物样例（主要诊断候选与待确认清单、其他诊断排序清单、锚点回放记录、口径核对结论、金标准回归报告）见 **`docs/examples.md`**，下面是最常用的两份。

### 候选值表（`out/frontpage-candidates.csv`）

UTF-8-BOM 编码，Excel 双击可直接打开，不乱码。字段名顺序：字段名、候选值、状态、出处文书、出处定位、行号、字符区间、原文句、依据、依据类型、置信、来源工具、备注、口径冲突。末列 `口径冲突` 标出哪一栏因两套口径打架**须人工裁定**。

| 字段名 | 候选值 | 状态 | 出处文书 | 行号 | 字符区间 | 原文句 | 来源工具 | 口径冲突 |
|--------|--------|------|----------|------|----------|--------|----------|----------|
| 主要诊断 | 急性化脓性阑尾炎（穿孔性） | filled | 出院记录 | 25 | 472-485 | 急性化脓性阑尾炎（穿孔性） | doc_extract | |
| 主要诊断 | 急性化脓性阑尾炎（穿孔性）（K35.9） | filled | 住院病案首页（结构化导出） | 4 | 0-13 | 急性化脓性阑尾炎（穿孔性） | structured_source | |
| 主要手术 | 腹腔镜下阑尾切除术 | filled | 出院记录 | 33 | 533-542 | 腹腔镜下阑尾切除术 | doc_extract | |
| 离院方式 | 治愈 | filled | 出院记录 | 30 | 522-524 | 治愈 | doc_extract | |

### 取材轨迹（`out/extraction-trace.json`）

每轮一次工具调用，含轮次、工具名、目标字段、入参、状态、耗时毫秒与错误码；另有整单收敛结论与缺口字段清单。

```json
{"converged": true, "gap_fields": [], "rounds": 7,
 "tool_calls": [
  {"round": 1, "node": "execute", "tool": "doc_extract", "field": "主要诊断",
   "args": {"doc_type": "出院记录", "field_name": "主要诊断"},
   "status": "filled", "error": null, "elapsed_ms": 0.412}]}
```

## 概念 / 实测对照

### 视觉目标

见 `docs/concepts/visual-target.md`：起始态 / 首个可用瞬间 / 成形态三个画面，配色（主色 `#0E7490` + 语义四色 + 9 级中性灰）、字体层级、8px 间距栅格与必须可达的约束。本环境不具备图像生成能力，故只提供结构化视觉目标卡，**未伪造概念图**。

### 实测证据

以下均为**真实运行截图**（真起 Qt 控件 grab 所得，非设计稿），由 `python3 scripts/capture_release_screenshots.py` 一次采集，数据取自真实形态住院病历包跑真实取材编排得到的候选值；其余各特性的取证截图清单见 **`docs/screenshots/index.md`**。

![主屏满数据 · 真实候选入表](docs/screenshots/release-01-ready-candidates-1280x800.png)

主屏满数据：四栏候选（主要诊断 / 其他诊断 / 主要手术 / 离院方式）全部来自真实病历包，每行给出取值状态、出处文书与置信；下方是逐条确认区。

![空态 · 未导入病历包](docs/screenshots/release-02-empty-no-case-pack.png)

空态：中栏给下一步动作「导入病历包…」（点击真的打开目录选择器），左栏说明病历包也可以直接从资源管理器拖进窗口。

![加载态 · 取材进行中](docs/screenshots/release-03-loading-extracting.png)

加载态：取材在后台线程池里跑（截图时取材线程仍在跑，`controller.busy=True`），阶段进度条 + 阶段文案与状态栏、托盘同一口径。

![错态 · 模型端点不可达](docs/screenshots/release-04-error-model-unreachable.png)

错态：错误码 `E5002` 与原因**取自真实降级事件**（模型端点指向一个没人监听的端口，真跑一次拿到的），不是手写的假错误码；三条恢复路径是三个能点的按钮。

> **诚实标注**：左为视觉目标（`docs/concepts/visual-target.md`），下为实测证据（`docs/screenshots/`）。
> 目标是设计意图，实测是当前实现，两者**必然有差距**；本 README 不生成事后效果图去抹平差距。
> 已知的差距：1024 宽下中栏字段表需要横向滚动才能看到「置信 / 确认」两列（列宽优先，不压缩数值列），
> 窄屏一次性看全六列还没做到。

## 架构与数据流

```
住院病历包（目录）
   ├─ 结构化导出表 xlsx / csv ─┐
   ├─ 文书 txt（GB18030 等）  ─┼──→ 取数适配层 ──→ 统一内部结构 CasePackage
   └─ 报告接口（JSON 回包）  ─┘        │
                                        ▼
                    编排层：process ──→ execute ──→ process（回边）
                             │              └── 按名字键派发到取材工具
                             ▼
       结构化来源工具（住院登记 / 出院诊断 / 手术操作）
       文书要素抽取工具（出院记录 / 手术记录 / 病理报告）
                             ▼
                       字段候选 { 值, 出处文书, 行号, 字符区间, 原文句, 依据, 置信, 状态 }
                             ▼
                    out/frontpage-candidates.csv　　out/extraction-trace.json
                             ▼
      守门（唯一性 · 必填覆盖 · 编码三层校验）→ 逐栏确认闸门（采纳 / 改写 / 留空并说明）
                             ▼  未确认与失败栏不进提交体；违规拦在出站之前
        幂等键 = 住院号 + 提交版本 ──→ POST 病案平台首页提交 ──→ 回执（受理 / 拒收 / 待重投）
                             ▼
     三件套导出：首页填报表 xlsx + 逐字段审计行 csv + 取材轨迹 JSON
```

### 关键不变量

| 不变量 | 落点（`src/frontpage_fill/` 下） |
|--------|------|
| **锚点可回放**：候选的字符区间在原文上切片必须等于原文句；原文被改写或区间越界时锚点校验失败并显式标记，不静默改区间 | `tools/evidence_anchor.py` |
| **三态互斥**：`filled`（取到值）/ `absent`（来源中确无）/ `failed`（取材失败）互不冒充；失败字段绝不进提交体 | `tristate.py` / `confirm.py` |
| **四处同一状态**：编排、界面、审计、提交体对同一栏说的是同一句话；口径真源只有一处，不在两处各判一次 | `tristate.py` |
| **两率不混算**：覆盖率按取到值算，失败率按失败算；「来源中确无」两边都不进。失败率再按成因拆成取材失败与出处失效 —— 两者的责任人是不同的 | `tristate.py` |
| **一栏一条**：同一栏重复确认被拒，台账里一栏一条，统计口径才站得住 | `audit/ledger.py` |
| **缺列不推断 / 一源失败不中断整单**：结构化来源缺列 → 整源 failed 并带缺失列名，不从残缺文件推断任何值；单个来源失败只让该来源的字段落 failed | `adapters/` |
| **收敛才结束**：必填字段未齐备时显式报出缺口字段清单，不静默结束、不假装成功 | `agent/orchestrator.py` |
| **不静默改数据**：任何失败路径都不把数据改成「看起来正常」的样子 | 全链路 |
| **幂等键 = 住院号 + 提交版本**：同键重投平台上不落第二份首页 | `state/idempotency.py` / `outbound/mpi_submit.py` |
| **实体绑定不自动合并**：住院号 ↔ 病案号有歧义就拒判并进待人工处理清单 | `state/entity_binding.py` |

> 双层状态机（字段态 / 整单态）、审计链字段与三态口径的完整说明见 **`docs/architecture.md`**。

## 安全与合规边界

- 只产出**候选值与填报表**，不出诊断建议或治疗建议，不做临床决策。
- 不自动签名、不代签；提交必须由编码员逐条确认后发起。
- 模型输出未经人工逐条确认不进入提交体；模型不可达时只给原文候选片段与出处位置，状态不被误推进。
- 凭据全部从环境变量读取，代码内不出现连接串或令牌字面量；导出物按院内编码员既有口径保留住院号，不落患者可识别明细。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 竖切主路径跑通 | `python3 -m frontpage_fill.cli extract --case tests/fixtures/case_pack_demo --out out/` | 退出码 0，产出 `out/frontpage-candidates.csv`（9 行候选）与 `out/extraction-trace.json` |
| 竖切自检（锚点回放 / GB18030 / 三态） | `python3 -m pytest tests/test_vertical_slice.py -q` | 5 passed；候选的字符区间在原文上切片等于原文句；utf-8 与 gbk 均不可解而 gb18030 可解；来源中确无落 absent、缺列落 failed（E1003） |
| 取样例可重跑 | `python3 scripts/build_demo_fixture.py` | 退出码 0，样例病历包生成且内容确定（重复运行结果一致） |
| 判得对（门槛回归） | `python3 scripts/eval_gold.py` | 退出码 0，落 `reports/gold-matrix.md` 与 `reports/gold-matrix.json`；工具级 precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 10% |
| 金标准门槛测试 | `python3 -m pytest tests/test_gold_regression.py -q` | 14 passed；三指标达标，未达标的子门槛每条都有整改指向 |
| 出处 2 步回放 | `python3 -m frontpage_fill.cli anchor --case tests/fixtures/case_pack_demo --out out/` | 退出码 0，落 `out/anchor-replay.json`；每个字段 `step_count=2`、`replayed=true` |
| 锚点随原文校验 | `python3 -m pytest tests/test_evidence_anchor.py -q` | 24 passed；篡改原文后锚点校验失败并标 `E2301` / `E2302` / `E2303`，区间不被静默改写 |
| 三态四处一致 | `python3 -m pytest tests/test_field_tristate.py -q` | 30 passed；失败栏不进提交体；「来源中确无」与「取材失败」文案、统计口径分别可断言 |
| 轨迹留痕 | `python3 -m pytest tests/test_trace.py -q` | 17 passed；轨迹 JSON 含 tool_calls 与 model_calls，降级调用标 `is_degraded=true`，同批落盘且文件名带住院号 + 提交版本 |
| 三形态一致性 | `python3 -m pytest tests/test_conformance.py -q` | 同一份样例走三路产出逐字段相等；八类失败路径矩阵各自命中 |
| 窗口提交链路 | `python3 -m pytest tests/test_ui_submit.py -q` | 12 passed；按钮启用条件三例（已确认齐备 / 有未确认栏位 / 有取材失败栏位）、点击即真实发出一次 HTTP POST 并拿到回执号、拒收回执落错态、超时亮托盘待重投且重投用同一把幂等键 |
| 发布态截图可复现 | `python3 scripts/capture_release_screenshots.py` | 退出码 0，落 `docs/screenshots/release-01-ready-candidates-1280x800.png` 起共六张真实渲染图；加载态那张截图时取材线程仍在跑（`controller.busy=True`），错态那张的 `E5002` 取自真实降级事件 |
| 令牌层可渲染 | `python3 theme.py --check` | 令牌条目 96 / 控件覆盖 32 类；缺令牌即报错，不退回默认皮肤 |

## 项目结构

```
emr-frontpage-fill/
├── README.md                     # 产品说明（本文件）
├── requirements.txt / pyproject.toml / conftest.py   # 依赖清单 / 打包配置（src 布局）/ 让 pytest 从 src/ 导入包
├── .env.example / .gitignore / qrcode.jpg            # 配置占位（无真实密钥）/ 忽略规则 / 关注区块配图
├── theme.py / theme.qss          # 令牌加载与 QSS 渲染（启动期注入器；theme.py --check 自检）
├── design-system/default/        # 设计令牌真源（tokens.json / tokens.css）+ 底稿说明
├── assets/icons/                 # SVG 图标（含 dark/ 深色版；禁 emoji 当图标）
├── src/frontpage_fill/
│   ├── cli.py                    # 运维通道：13 个子命令（extract / run / submit / replay / export / eval / doctor + 栏位专用）
│   ├── models.py / errors.py     # 内部模型（CasePackage / FieldCandidate / Evidence / 字段三态）/ 统一错误码
│   ├── tristate.py               # 三态口径唯一真源：终态收敛 / 界面文案 / 统计（覆盖率·失败率）
│   ├── confirm.py                # 确认闸门：三选一确认 + 提交体裁剪（失败栏永不出站）
│   ├── export.py / digest.py / doc_types.py # 三件套导出 / 摘要哈希 / 文书类型与出院记录小节识别
│   ├── adapters/                 # 取数适配层：base 统一契约 + file_drop / his_view / report_api 三形态 + field_map 映射表
│   ├── agent/                    # 编排层：registry 惰性注册表 + orchestrator 两节点编排 + dispatch 按名派发 + tool_binding schema 下发 + trace 留痕
│   ├── tools/                    # 取材工具集：base 契约 + structured_source / doc_extract / evidence_anchor / guardrail / consistency / primary_diagnosis / main_operation / other_diagnosis_order / admission_condition / icd_mapping
│   ├── guard/                    # 守门层：rules 规则引擎 + coverage 必填覆盖 + icd_layers 编码三层 + time_los 时间勾稽 + 外置模板表与规则表
│   ├── state/                    # 状态层：field_state 字段态 + order_state 整单态 + entity_binding 实体绑定 + idempotency 幂等键 + pending 待办清单
│   ├── store/sqlite.py           # 本机台账五张表（字段态 / 整单态 / 审计行 / 快照 / 迁移记录）+ 两步回放
│   ├── audit/ledger.py           # 逐字段审计行：谁在何时确认了什么 + 按栏位统计口径 + 落库/读回
│   ├── ops/                      # 运行编排：pipeline 主链 + submit_flow 提交链（界面与 CLI 共用）+ inbound / replay / gold_eval / doctor
│   ├── outbound/mpi_submit.py    # 出站客户端：病案平台首页提交（幂等键 + 回执三态）
│   ├── gateway/model_gateway.py  # 单一模型网关：OpenAI-compatible 协议 + 结构化输出 + 可审计调用元数据
│   ├── degrade/                  # 降级层：两类降级（模型不可达 / 产出不可用）+ 可续跑快照
│   ├── source_tristate.py        # 源产品三态词汇 → 本轮字段三态的映射表与翻译
│   └── ui/                       # 界面层：app 装配 + main_window 三栏 + field_table 表格 + evidence_panel 出处 + source_viewer 回跳 + confirm_bar 确认 + submit_action/submit_worker 提交 + tray 托盘 + states 七态 + pagination 分页 + icons/motion/theming
├── scripts/                      # 可重跑脚本：build_demo_fixture 样例包 / eval_gold 金标准回归 / bench_benchmark 耗时与正确率 / e2e.sh 端到端回归 / run_all.sh 数据地基 / fetch_synthea + synth_case_pack 数据底座 / local_model_stub 协议替身 / capture_* 真实渲染截图
├── tests/                        # 约 60 个测试文件 + gold（人工标注 truth）/ stress（生成数据）/ fixtures（样例病历包）
├── docs/                         # 开发文档：cli 运维参考 / DESIGN 令牌说明 / ui-stack 选型六决策 / architecture 架构全解 / examples 输出样例全解 / concepts 视觉目标 / screenshots 实测截图与索引 / integration 对接规范与错误码表
├── data/                         # 数据地基（公开数据集 + 合成语料 + MANIFEST），不纳入版本库
├── reports/                      # 实跑报告（一致性报告 / 金标准混淆矩阵 / benchmark）
└── out/                          # 运行期产物（候选值 CSV / 轨迹 JSON / 回执），不纳入版本库
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)