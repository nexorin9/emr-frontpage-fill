# 模型网关对接说明（OpenAI-compatible）

> 本页是**正式对接规范**：院内自建端点、本地模型与云服务共用同一套配置面。
> 测试替身（本地协议替身）只出现在 `tests/` 里，不是最终对接方式。

## 1. 为什么是单一网关

业务层（取材工具 / 守门规则 / 状态机 / 界面）**只调一个 `ModelGateway`**，
不直接 import 任何厂商 SDK。协议差异集中在一处，换端点不动业务代码。

本产品 `ai_role=core`：模型只负责「给候选值 + 给理由」，**取值与否由人决定**。
模型输出未经人工确认不进提交体（见任务 39 的降级与状态不推进约束）。

## 2. 配置面（全部走环境变量）

代码内不出现任何端点 / 令牌字面量。缺失项**一次性全部点名**，避免信息科配一次
端点来回试好几轮。

| 环境变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `CF_MODEL_BASE_URL` | 是 | — | 端点根地址，例如 `https://model-endpoint.example.internal/v1` |
| `CF_MODEL_API_KEY` | 是 | — | 凭据；作为 `Authorization: Bearer <key>` 发送 |
| `CF_MODEL_NAME` | 是 | — | 模型名，随请求体 `model` 字段下发 |
| `CF_MODEL_TIMEOUT` | 否 | `30` | 秒级超时；连接超时与读取超时分别归类 |
| `CF_MODEL_TEMPERATURE` | 否 | `0.0` | 采样温度；病案取值要可复现，默认 0 |
| `CF_MODEL_MAX_RETRIES` | 否 | `2` | 5xx 退避重试上限（**重试次数**；调用次数 = 1 + 该值，最大 3） |
| `CF_MODEL_BACKOFF_BASE_SECONDS` | 否 | `0.5` | 退避基数：首发失败等这个时长，之后每次翻倍 |
| `CF_MODEL_BACKOFF_MAX_SECONDS` | 否 | `8.0` | 单次退避上限（超过按这个值等） |

配置项读取入口：`frontpage_fill.gateway.GatewayConfig.from_env()`。
缺项抛 `E5001`，异常上下文的 `missing` 字段列出全部缺失变量名；
取值写坏（超时不是数字、重试次数为负、退避时长为负）同样抛 `E5001` 并点名变量，
**不静默退回默认值**。

`.env.example` 是占位模板（无真实密钥），复制为 `.env` 后填写；`.env` 不进版本库。

**不走系统代理**：网关自建客户端用 `trust_env=False`，提示词里的病历原文片段
不绕个人机器上的 `HTTP_PROXY` 等环境变量（与报告接口适配器同一口径）。

## 3. 协议

- 方法与路径：`POST {CF_MODEL_BASE_URL}/chat/completions`
- 请求头：`Authorization: Bearer {CF_MODEL_API_KEY}`、`Content-Type: application/json`
- 请求体（OpenAI-compatible）：

```json
{
  "model": "由 CF_MODEL_NAME 指定",
  "messages": [{"role": "user", "content": "…"}],
  "temperature": 0.0,
  "stream": false,
  "response_format": {
    "type": "json_schema",
    "json_schema": {"name": "FrontpageCandidate", "schema": {…}, "strict": true}
  }
}
```

- 响应体（只取业务需要的字段，其余忽略）：

```json
{
  "id": "req_xxx",
  "model": "…",
  "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "…"}, "finish_reason": "stop"}
  ],
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
}
```

## 4. 结构化输出

字段取值要求 JSON schema **严格模式**：调用方传 pydantic 模型类，网关既用它
生成 `response_format.json_schema.schema` 下发（`strict: true`），又用它做
**回程校验** —— 模型返回的 JSON 必须能通过该模型的校验，否则整次调用判失败。

**不做正则兜底**：模型回「好的，结果是 `{...}`」这类自然话 + JSON 混排时，
正则能捞出一个 JSON，但那段文本不在 schema 约束内、来源也不明。宁可判失败，
让上层走降级路径，也不把来源不明的值写进病案首页。

**两类不合规分开归类**（错误上下文里的 `failure_kind`）：

| `failure_kind` | 触发条件 | 归类 | 下一步 |
|---|---|---|---|
| `structured_validation_failed` | 结构化内容解析失败 / 不是对象 / 不合 schema | 模型产出不可用 | 人工核对原文；不重试、不兜底 |
| `protocol_violation` | 回包不是 JSON / 顶层不是对象 / 没有 `choices` | 对端或链路不合规 | 查端点、代理与端点版本 |

两者错误码都是 `E5006`（都属「响应不合规」），但归类必须分开留痕 —— 下一步
动作完全不同。

## 5. 错误语义与重试矩阵

| 错误码 | 触发条件 | 是否重试 | 处置 |
|---|---|---|---|
| `E5001` | 配置缺失或取值非法 | — | 按 `missing` 清单补环境变量后重跑 |
| `E5002` | 连接不可达 / 连接超时 | **不重试** | 核对端点可达性与网络策略；不推进状态 |
| `E5003` | 读取超时 | **不重试** | 端点侧响应过慢；调大 `CF_MODEL_TIMEOUT` 或走降级 |
| `E5004` | HTTP 4xx | **不重试** | 核对凭据、模型名与请求体；重试只会把错误放大 |
| `E5005` | HTTP 5xx | 指数退避重试 ≤ `CF_MODEL_MAX_RETRIES` 次 | 重试用尽仍失败 → 转人工处理，不推进字段状态 |
| `E5006` | 响应结构 / 结构化输出不合规 | **不重试** | 不兜底、不猜值；该字段落失败，走人工确认 |

四类 HTTP 失败**分开成不同错误码**，不让「超时」和「被拒」在业务层看起来是
同一件事 —— 前者重试有意义，后者重试只是把错误放大。

**退避算法**：第 1 次失败等 `CF_MODEL_BACKOFF_BASE_SECONDS`，第 2 次等 2 倍，
依此类推，单次等待不超过 `CF_MODEL_BACKOFF_MAX_SECONDS`。
**调用次数上限 = 1 + `CF_MODEL_MAX_RETRIES`**（默认 3 次）。

失败异常的上下文带 `attempts`（这一趟发了几次）、`backoff_seconds`（每次等了
多久）、`elapsed_ms`、`model`、`endpoint`、`status` —— **失败的那一趟同样
留得住痕**。

## 6. 可审计调用元数据

每次调用都产出一份 `CallMetadata`（`ModelReply.metadata`），随取材轨迹同批落盘：

| 字段 | 含义 |
|---|---|
| `model` | 调的是哪个模型 |
| `endpoint` | 调的哪台端点（由 `CF_MODEL_BASE_URL` 拼出） |
| `request_id` | 对端给的请求号，厂商侧排障时对得上 |
| `elapsed_ms` | 这一趟耗时（含退避等待） |
| `prompt_tokens` / `completion_tokens` / `total_tokens` | 用量 |
| `input_digest` | 输入摘要哈希（**不含原文**，SHA-256 前 16 位） |
| `output_digest` | 结构化结果摘要哈希 |
| `attempt_count` | 这一趟实际发了几次（5xx 退避重试时 >1） |
| `http_status` | 对端回的状态码 |
| `is_degraded` / `error_code` | 是否降级、为什么降级 |

轨迹里的数与网关算的数是**同一份**（轨迹层直接取 `ModelReply.metadata`，
不另算一遍），不会出现两处口径对不上。

## 7. 与业务层的关系

```
业务层（取材工具 / 守门 / 状态机 / 界面）
        │  只认 ModelGateway.complete()
        ▼
frontpage_fill.gateway.model_gateway
        │  OpenAI-compatible HTTP（httpx）
        ▼
院内自建端点 / 本地模型 / 云服务
```

- 业务模块**不得** import 厂商 SDK（`openai` / `anthropic` 等）。仓库内有
  机检用例守着这条（`tests/test_model_gateway_client.py::test_business_layer_has_no_vendor_sdk_import`）。
- 网关是**唯一**发起模型调用的地方，因此调用元数据只需在一处采集，即可随取材
  轨迹落盘（轨迹条目见 `docs/integration/execution-trace.md`）。

## 8. 实连范围声明

- **已实连**：协议面用**真实本地 HTTP 服务**（`ThreadingHTTPServer`，127.0.0.1
  随机端口）验证 —— 请求形状、结构化回包、4xx 不重试、5xx 退避后调用次数均
  为真实网络调用计数（见 `tests/test_model_gateway_protocol.py`）。
- **未实连**：院内真实模型端点（本轮无凭据）。生产接入按本页配置面与字段规范
  即可，无需改代码；连接超时一类用传输层替身驱动错误归类，属验证手段而非
  最终对接面。
