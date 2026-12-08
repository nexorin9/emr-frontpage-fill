# 病案平台首页提交对接规范（出站 · 写回）

> 本文件是**正式对接规范**：给信息科看「这个工具要往病案平台写什么、发什么、
> 收什么、失败了怎么办、重复提交会不会多出一份首页」。
> 与测试替身（`tests/test_mpi_submit.py` 里的本地 HTTP 服务）分开写 ——
> 替身只用于协议兼容验证，不是最终对接面。
> 错误码口径见 [`error-codes.md`](error-codes.md)；幂等台账口径见
> [`idempotency.md`](idempotency.md)。

## 1. 这条接口解决什么

编码员逐栏确认过的病案首页，要**真的进到院内病案平台**，才算闭环。本接口是本产品
**唯一**往外写的地方：

| 环节 | 本接口承担的事 |
|---|---|
| 写什么 | 《住院病人调查表》数据集（已确认栏位）+ 硬校验凭据（这道确认闸门的证据） |
| 写到哪 | 院内病案平台首页提交接口 |
| 怎么写 | HTTP POST + JSON，鉴权走 `Authorization: Bearer` + `X-App-Key` |
| 写重了怎么办 | 幂等键 = 住院号 + 提交版本；同键重投不产生第二份首页 |
| 写成了吗 | 回执 `{case_no, submit_version, receipt_no, status}`，状态驱动整单态 |

**本接口不碰**医嘱、处方、收费与临床文书签署；只写病案首页这一张表。

## 2. 配置面（凭据全部来自环境变量）

| 环境变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `CF_MPI_BASE_URL` | 是 | — | 病案平台根地址（形如 `https://mpi.example.internal`）。**代码里不出现主机地址** |
| `CF_MPI_TOKEN` | 是 | — | 访问令牌，以 `Authorization: Bearer` 头发送，不进 URL、不进日志 |
| `CF_MPI_APP_KEY` | 是 | — | 应用标识，以 `X-App-Key` 头发送。院内多系统共用一套网关时用它区分调用方 |
| `CF_MPI_TIMEOUT` | 否 | `20` | 单次提交超时（秒）。超时落 `pending_ack`，**不自动重发** |
| `CF_MPI_SUBMIT_PATH` | 否 | `/api/v1/medical-record/frontpage` | 提交路径（相对 `base_url`）。各院前置机路径前缀不同，可改这一项而不用改代码 |
| `CF_MPI_MAX_RETRIES` | 否 | `2` | **仅** 5xx 的退避重试次数（合计 3 次请求）。**上限写死 2**，写大于 2 直接报 `E2901` |
| `CF_MPI_BACKOFF_BASE_SECONDS` | 否 | `0.5` | 退避基数（秒）。第 n 次等待 = 基数 × 2^(n-1) |
| `CF_MPI_BACKOFF_MAX_SECONDS` | 否 | `8` | 单次退避封顶（秒） |

**不走系统代理**（客户端 `trust_env=False`）：提交体带患者首页字段，经个人机器上的
系统代理出网等于把住院数据从院内科网隧道出去。内网前置机本来就该直连。

**为什么 5xx 重试次数写死上限**：首页提交不是幂等的读操作 —— 重试次数越多，
「平台上落了两份首页」的概率越大。4xx、超时、连接不可达一律**不自动重试**。

## 3. 请求

```http
POST {CF_MPI_BASE_URL}{CF_MPI_SUBMIT_PATH}
Authorization: Bearer {CF_MPI_TOKEN}
X-App-Key: {CF_MPI_APP_KEY}
Idempotency-Key: {住院号#提交版本 的百分号编码}
Content-Type: application/json; charset=utf-8
Accept: application/json
```

| 头 | 必填 | 说明 |
|---|---|---|
| `Authorization` | 是 | `Bearer {CF_MPI_TOKEN}` |
| `X-App-Key` | 是 | 应用标识 |
| `Idempotency-Key` | 是 | 幂等键。规范键串是 `<住院号>#<提交版本>`，但住院号未必是 ASCII（脱敏样例就是中文住院号），而 HTTP 头值只允许 ASCII —— 因此这里放**百分号编码**后的值。平台侧 `unquote` 一下即可还原规范键串；住院号本来就是纯数字的医院（`00012345#1`）编码后与原串逐字相同 |

### 报文体（字段集）

```json
{
  "dataset": "住院病人调查表",
  "dataset_version": "2016",
  "inpatient_no": "住院号示例-001",
  "case_no": "病案号示例-001",
  "submit_version": 1,
  "idempotency_key": "住院号示例-001#1",
  "fields": [
    {
      "name": "主要诊断",
      "value": "急性化脓性阑尾炎（穿孔性）",
      "note": "",
      "status": "filled",
      "confirmed_by": "李编码员",
      "confirmed_at": "2026-03-05 10:20:00",
      "evidence": "出院记录（出院记录.txt）第 25 行 字符 472-485",
      "basis": "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 4 条"
    },
    {
      "name": "其他诊断",
      "value": "-",
      "note": "本次住院无其他诊断",
      "status": "absent",
      "confirmed_by": "李编码员",
      "confirmed_at": "2026-03-05 10:20:00",
      "evidence": "",
      "basis": "domain/dictionaries/医保结算清单字段规范.md §3 填报硬规则第 3 条"
    }
  ],
  "hard_check": {
    "confirmed_count": 2,
    "blanked_count": 1,
    "omitted_count": 1,
    "operator": "李编码员",
    "checked_at": "2026-03-05 10:20:00"
  }
}
```

| 报文键 | 说明 |
|---|---|
| `dataset` / `dataset_version` | 数据集名与版本（《住院病人调查表》2016 版） |
| `inpatient_no` | 住院号。**权威主键**，也是幂等键的一半 |
| `case_no` | 病案号（来自 HIS 住院登记，首次绑定后落库） |
| `submit_version` | 提交版本。幂等键的另一半，从 1 起，改完字段重提走**新版本** |
| `idempotency_key` | 规范键串（可读形式；请求头里是它的百分号编码） |
| `fields[]` | **只有已确认的栏位**。见下「哪些栏位不进报文」 |
| `hard_check` | 确认闸门的凭据：确认了几栏、留空几栏、因取材失败未填几栏、谁确认的、什么时候确认的 |

### `fields[]` 每栏的字段

| 键 | 说明 |
|---|---|
| `name` | 栏位名称，取自**院内首页模板表**（外置可换，见 `guard-coverage.md`） |
| `value` | 栏位取值。留空并说明的栏位按 `-` 提交（`confirm.BLANK_SUBMISSION_VALUE`） |
| `note` | 留空原因 / 改写说明 |
| `status` | 取值状态：`filled` / `absent`（来源中确无）/ `failed`（取材失败，**不进报文**） |
| `confirmed_by` / `confirmed_at` | 确认人 / 确认时间。**没有这两个值就不算确认过** |
| `evidence` | 出处定位（文书 + 行号 + 字符区间）。值从哪来，2 步内回放得到 |
| `basis` | 依据（文件 + 文号 + 条款） |

### 哪些栏位不进报文（硬纪律）

| 情形 | 处理 | 为什么 |
|---|---|---|
| **未确认**的栏位 | 不进报文；且**整单不得提交** | 没经过人过目的候选值不得随提交体送出 |
| **取材失败**（`failed`）的栏位 | 不进报文 | 失败不是空值 —— 不得用「留空并说明」把一次取材故障抹掉 |
| 留空并说明的栏位 | 按 `-` 提交并附说明 | 「来源中确无」是合法终态，与失败不同 |
| 本工具不取材的栏位 | 不进报文 | 由院内模板与平台侧补齐；报文体只带本工具覆盖的栏位 |

这条纪律在**出站侧独立再判一次**（不只依赖确认层）：来源一旦把未确认 / 失败栏位
混进报文，出站侧直接报 `E2908` 并点名是哪几栏 —— 宁可提交失败，也不让平台收到
一份编码员没见过的表。

### 硬校验字段（`hard_check`）

平台据此知道这份表**经过了逐栏人工确认**，而不是机器直接填的：

| 键 | 含义 |
|---|---|
| `confirmed_count` | 随报文送出的栏位数 |
| `blanked_count` | 其中按 `-` 提交（留空并说明）的栏位数 |
| `omitted_count` | 因**取材失败**而未填的栏位数。**只记数不记名** —— 失败栏位不进报文 |
| `operator` / `checked_at` | 确认人与确认时间 |

## 4. 回包

```json
{
  "code": "0",
  "message": "success",
  "data": {
    "case_no": "病案号示例-001",
    "submit_version": 1,
    "receipt_no": "回执号示例-001",
    "status": "accepted",
    "error_code": "",
    "error_message": "",
    "field_errors": []
  }
}
```

| 回包字段 | 必填 | 说明 |
|---|---|---|
| `case_no` | 是 | 病案号。平台侧最终认定的那一份 |
| `submit_version` | 是 | 平台确认收到的提交版本 |
| `receipt_no` | 是 | 回执号。**没有回执号就无法证明落地**，本产品直接判失败（`E2906`），不猜、不兜底 |
| `status` | 是 | `accepted` / `rejected`；`partial` 视同 `accepted`（部分成功，见下） |
| `error_code` | `rejected` 时必填 | 平台回执错误码。**原样显示**给编码员，不改写、不归并 |
| `error_message` | 否 | 平台给的原因说明 |
| `field_errors[]` | 否 | 栏目级回退清单（部分成功时逐栏给） |

### 部分成功（栏目级回退）

平台整单入库、但部分栏目被自己的规则打回时：

```json
{
  "code": "0",
  "data": {
    "receipt_no": "回执号示例-002",
    "status": "partial",
    "field_errors": [
      {"field_name": "手术及操作", "error_code": "MPI-4102", "message": "手术日期缺失"}
    ]
  }
}
```

本产品把 `partial` 归一为 `accepted` 并单独标 `partial=true`：这份首页**已经是
一份有效首页**，只是有几栏要改 —— 改完走**新的提交版本**重提，而不是重投旧键。
被平台打回的栏位由编码员在本机上逐条处理。

### 状态归一

| 平台 `status` | 本产品回执状态 | 整单态 |
|---|---|---|
| `accepted` / `success` / `ok` | `accepted` | `accepted` |
| `partial` / `partial_success` | `accepted`（`partial=true`） | `accepted` |
| `rejected` / `reject` / `failed` | `rejected` | `rejected` |
| `pending_ack` | `pending_ack` | `pending_ack` |

**HTTP 200 但业务码报错**（`code` 不是 `0`）按 `rejected` 处理，不当成功。

## 5. 错误码与失败语义

| 错误码 | 现场 | 重试 | 落点 | 编码员看到什么 |
|---|---|---|---|---|
| `E2901` | 凭据位缺失 / 配置非法（含 5xx 重试次数越界） | — | 提交前 | 配置不全，指名缺哪个环境变量 |
| `E2902` | 主机不可达 / 连接被拒 | 不重试 | 键释放（`aborted`），整单**不推进** | 「平台没连上，键已释放，可重试」 |
| `E2903` | 提交超时 | 不重试 | `pending_ack` | 「平台收没收未知，用同一把键重投」 |
| `E2904` | HTTP 4xx | **不重试** | `rejected` | 平台错误码原样显示 |
| `E2905` | HTTP 5xx | 退避重试 ≤2 次 | 仍失败则 `pending_ack` | 「平台侧未知，同键重投」 |
| `E2906` | 回包结构不合规（非 JSON / 缺回执号 / 状态不认得 / `rejected` 缺 `error_code`） | 不重试 | 提交失败 | 「回执看不懂，不记为已提交」 |
| `E2907` | 401 / 403 | 不重试 | 提交失败 | 「令牌或应用标识有问题」 |
| `E2908` | 提交体不合规（未确认栏位混入 / 缺住院号 / 整单未进确认环节） | — | 提交前 | 点名是哪几栏 |

**超时为什么不是 rejected**：超时只说明「我们没收到回执」，**不说明「平台没收到」**。
写成 rejected，编码员会以为这次没成交、改完字段再提 —— 而平台上可能已经落了一份
首页，结果是两份首页、一份覆盖一份。落 `pending_ack` 并用**同一把幂等键**重投，
平台侧按键去重，才不会重复。

**5xx 为什么退避后仍落 pending_ack**：5xx 是平台自己出错，我们同样不知道请求有没有
被处理。重试 ≤2 次（合计 3 次请求）后仍失败，按「状态未知」处理。

### 本地占位回执号

平台在两种情况下**不会**给回执号：HTTP 4xx 拒收、HTTP 200 但业务码报错 —— 没生成
东西，凭什么给号。但幂等台账要求回执号非空（没有回执号就无法证明落地），因此
本产品用**本地占位号**顶上，并显式标明它不是平台的号：

| 前缀 | 含义 |
|---|---|
| `LOCAL-` | 平台没给号（4xx / 业务码报错）时本产品编的本地流水号 |
| `PENDING-` | 超时 / 5xx 退避耗尽时的「待回执」占位号。平台回执到达后被真实回执号覆盖 |

## 6. 幂等语义

```
幂等键 = 住院号 + 提交版本        （规范键串：<住院号>#<提交版本>）
```

| 场景 | 出站请求次数 | 台账 | 平台上的首页份数 |
|---|---|---|---|
| 首次提交 | 1 | 1 行 `accepted` / `rejected` | 1 |
| 同键重投（已 accepted） | **0**（返回首次回执，`replayed=true`） | 仍是 1 行 | 1 |
| 同键重投（`pending_ack`） | 1（用**同一把键**） | 1 行，改写为新状态 | 1 |
| 平台已拒收后复用旧键 | 0 | 1 行 `rejected` | 1（**拒绝复用这把键**，修正后须换版本） |
| 改完字段重提 | 1（**新版本**） | 新增 1 行 | 2（版本 2，版本 1 的历史留着） |

平台侧按 `Idempotency-Key` 去重：同一把键只应有一份首页。三道本地闸门见
[`idempotency.md`](idempotency.md)：表级唯一约束、事务写锁、同进程按键串行化。

**并发同键**：后到的那个等前一个落地再拿首次回执；等不到（默认 10 秒）就报 `E2602`
（`reason=concurrent_in_flight`），**不静默再发一次**。

## 7. 落地顺序（谁在什么时候推）

```
编码员逐栏三选一确认（字段态 → confirmed / blank_with_reason）
  → 提交闸门：未确认栏位 = 0 才放行
  → 整单态：confirming → submitting
  → 幂等台账占位（住院号 + 提交版本）
  → 出站 POST（Idempotency-Key 随请求头）
  → 回执解析
  → 整单态：submitted → accepted｜rejected｜pending_ack
  → 台账落回执（回执号 / 病案号 / 错误码 / 原文）
```

## 8. 降级中的提交一律被拒

取材那一段若处在**降级**（模型不可达 / 超时 / 结构化校验失败），整单停在
`extracting`，只交出原文片段与出处位置 —— 值还没判出来。此时提交被拒
（`E2802`），出站**一个字节都不发**：

```python
service.submit(gate, inpatient_no=..., degraded=True)   # → E2802
```

降级守护（`degrade/degradation.py`）另有一个 `submit_fn` 插口，出站协议用
`as_submit_fn(client, payload)` 接上去即可（同一把键不重发）：

```python
from frontpage_fill.outbound import MpiSubmitClient, as_submit_fn

client = MpiSubmitClient(env=os.environ)
runner.submit(payload, submit_fn=as_submit_fn(client, payload), inpatient_no=...)
```

> **口径分层**：降级守护那条路径只保证「降级不放行 + 同键不重发」；
> **回执 → 整单态**的映射（`pending_ack`、本地占位回执号）在
> `FrontpageSubmitService` 那一层 —— 它才知道「平台状态未知」意味着什么。
> 界面与 CLI 的正式提交路径走服务层。

---

## 9. 真实端点未实连的范围

本轮**未**连接任何真实院内病案平台（无院内凭据、无真实端点）。已实连验证的是：

| 项 | 验证方式 |
|---|---|
| 出站真实发出 HTTP POST | 本地真实 HTTP 服务（`127.0.0.1` 随机端口，`ThreadingHTTPServer`），不是内存替身 |
| 鉴权头 / 幂等键头 / 报文体 | 服务端抓到的真实请求逐字段核对 |
| 4xx 不重试 / 5xx 退避 ≤2 次 / 超时 | 真 4xx、真 5xx、真超时（服务端真的睡过去，客户端真的等不到） |
| 幂等重投 | 真发两遍请求后看服务端收到几次 |
| 回执状态与整单态推进 | 走产品真实链路（候选 → 确认 → 裁报文 → 出站 → 回执 → 状态机 → 台账） |

院内真实端点的接入条件：`CF_MPI_BASE_URL` / `CF_MPI_TOKEN` / `CF_MPI_APP_KEY` 三个
环境变量按院内实际填好，并把 `CF_MPI_SUBMIT_PATH` 对上院内路径。接入后请先拿一份
**测试住院病历**走一遍，确认回执字段名与本规范一致（各厂商叫法可能不同，回包解析
已做常见别名兼容，但**首次对接仍需人工核对一遍**）。
