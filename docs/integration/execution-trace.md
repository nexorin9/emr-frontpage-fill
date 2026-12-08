# 取材轨迹与模型调用留痕

> 一句话：**「这次取材做了什么」与「这一栏最后填成了什么」必须成对留着，
> 而且事后要能一眼看出模型这一趟是答了、还是没答。**

实现：`src/frontpage_fill/agent/trace.py`　落盘入口：`save_trace_batch()`
相关：`docs/integration/error-codes.md`（E2701 / E2702 / E2703）

---

## 1. 两份产物，别混

| 文件 | 是什么 | 谁看 |
|------|--------|------|
| `out/extraction-trace.json` | **单次运行的快照**：候选值、冲突明细、口径核对、编排状态 | 事后复盘「这一单当时看到了什么」 |
| `out/trace-{住院号}-v{提交版本}.json` | **可审计的轨迹批次**：工具调用 + 模型调用的逐条留痕 | 质控岗、内审、信息科排障 |
| `out/audit-{住院号}-v{提交版本}.csv` | **逐字段审计行**：这一栏填成了什么、谁在什么时候确认的 | 质控岗、内审 |

轨迹与审计行**一次调用同批落盘**（`save_trace_batch(..., ledger=...)`），
文件名带住院号 + 提交版本 —— 与幂等键同源，因此「哪一次提交对应哪一份轨迹」
不需要靠时间对齐。

---

## 2. 轨迹里记什么

### 2.1 工具调用（`tool_calls`）

```json
{
  "call_id": "tc-001",
  "tool": "doc_extract",
  "field": "主要诊断",
  "status": "filled",
  "round": 1,
  "elapsed_ms": 0.083,
  "error_code": "",
  "is_degraded": false,
  "args": {"doc_type": "出院记录", "field_name": "主要诊断"},
  "notes": []
}
```

| 字段 | 口径 |
|------|------|
| `status` | 字段级三态：`filled` / `absent` / `failed`（与编排、界面、审计、提交体四处同源） |
| `error_code` | 失败时的错误码（`E1003` 缺列 / `E2001` 工具名不认识 / …） |
| `is_degraded` | 这次调用没拿到可用结果（失败支天然是降级） |
| `elapsed_ms` | 本次调用耗时 |

### 2.2 模型调用（`model_calls`）

```json
{
  "call_id": "mc-001",
  "tool": "primary_diagnosis",
  "field": "主要诊断",
  "model": "test-model",
  "endpoint": "http://127.0.0.1:PORT/v1/chat/completions",
  "request_id": "srv-1",
  "elapsed_ms": 12.4,
  "prompt_tokens": 120,
  "completion_tokens": 40,
  "total_tokens": 160,
  "input_digest": "3f2a1b8c9d0e1f20",
  "output_digest": "8a7b6c5d4e3f2a1b",
  "finish_reason": "stop",
  "is_degraded": false,
  "error_code": "",
  "error_message": ""
}
```

| 字段 | 口径 |
|------|------|
| `request_id` | 对端给的请求号，厂商侧排障时对得上 |
| `total_tokens` | 用量（`prompt_tokens` / `completion_tokens` 同列） |
| `input_digest` | 输入摘要哈希（**只有哈希，没有原文**） |
| `output_digest` | 结构化结果摘要哈希 |
| `is_degraded` | 这次调用是不是降级 |
| `error_code` | 降级的原因（`E5005` 5xx / `E5006` 结构化不合规 / `E2703` 产出不可用 …） |

---

## 3. 为什么只存摘要哈希、不存原文

轨迹要能外发给信息科与厂商做质量复盘。轨迹里带着住院号的原文片段，等于把
病历内容再复制一份出去 —— 副本越多，越容易在流转中失控。

因此轨迹里**只有 SHA-256 前 16 位摘要**：

- 能证明「这次调用用的就是这份输入」（输入不变 → 哈希不变）；
- 不带原文（原文在病历包里，审计行的出处列指回去即可）。

---

## 4. 降级不是失败：两种「没答成」的下一步动作不同

| 情形 | 错误码 | `is_degraded` | 下一步动作 |
|------|--------|----------------|------------|
| 端点不可达 / 连接超时 | `E5002` | `true` | **重试取材**（模型没答，问题在通路） |
| HTTP 5xx | `E5005` | `true` | **重试取材** |
| HTTP 4xx | `E5004` | `true` | 改请求（入参 / 契约），不是重试 |
| 结构化输出不合规 | `E5006` | `true` | **人工核对原文**（模型答了，但捞不出结构） |
| 候选出处对不上原文 | `E2703` | `true` | **人工核对原文**（模型答了，产出不可用） |
| 网关未配置 | `E5001` | `true` | 配 `CF_MODEL_*` 后重跑 |

降级发生时**状态不被误推进**：字段落 `failed`（阻塞项），整单停在
`candidates_ready` 之前，不选值、不填字段、不提交。

---

## 5. 同单同版本的历次运行会并进同一份轨迹

轨迹是**累积的审计线索**，不是单次快照。模型不可达 → 重试 → 降级恢复，
这三趟在轨迹里各留一条运行标记（`runs`），事后数得清「这一栏试了几次」。

```bash
# 第一次跑（模型不可达）
python3 -m frontpage_fill.cli primary-diagnosis --case tests/fixtures/case_pack_demo --out out/
# 第二次跑（模型恢复）
python3 -m frontpage_fill.cli primary-diagnosis --case tests/fixtures/case_pack_demo --out out/
# 轨迹里 runs 有 2 条，model_calls 有 2 条（一降级一正常）
```

---

## 6. 落盘纪律

| 纪律 | 做法 |
|------|------|
| 缺住院号 | 显式报 `E2701`，**不猜**住院号 |
| 提交版本非正整数 | 显式报 `E2702` |
| 没有审计行 | 轨迹里 `audit.rows = 0`、`audit.file = ""`，**明确写「本批无审计行」**，而不是悄悄不写 |
| 旧轨迹读不动 | 不静默覆盖：改落一份带摘要的新文件名，原文件留着 |
| 审计行归属 | 逐字段明细只进审计 CSV，轨迹里不复制（各归各的） |

---

## 7. 怎么用

```python
from frontpage_fill.agent.trace import TraceCollector, TracedGateway, save_trace_batch

collector = TraceCollector(inpatient_no=case.inpatient_no, case_no=case.case_no)
collector.begin_run("extract")
collector.ingest_tool_calls(state.tool_calls)          # 编排层留痕并进来

gateway = TracedGateway(real_gateway, collector, tool="primary_diagnosis", field_name="主要诊断")
reply = gateway.complete(messages, response_schema=Schema)   # 模型调用自动留痕

artifacts = save_trace_batch(
    collector,
    out_dir,
    inpatient_no=case.inpatient_no,
    submit_version=1,
    ledger=gate.audit,          # 逐字段审计行，同批落盘
)
print(artifacts.trace_path, artifacts.audit_path)
```

事后复盘：`TraceCollector.from_dict(json.loads(trace_path.read_text()))` 把轨迹读回内存。

---

## 8. 相关文档

- 错误码全表：`docs/integration/error-codes.md`
- 模型网关协议与配置：`docs/integration/model-gateway.md`
- 本机台账（五张表）与两步回放：`docs/integration/local-store.md`
- 逐字段审计行：`src/frontpage_fill/audit/ledger.py`
