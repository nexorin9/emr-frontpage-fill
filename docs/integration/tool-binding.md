# 工具契约绑定：schema 下发 · 入参校验 · 上下文累积

> 对应任务 20。实现落在 `src/frontpage_fill/agent/tool_binding.py`，
> 协议载荷落在 `src/frontpage_fill/gateway/model_gateway.py`。

## 一句话

**每个取材工具的入参 schema 随请求下发；模型给的参数先过 pydantic 契约再进工具；
上下文只追加，因此追问时上一轮的候选与出处仍在。**

## 机制来源与本轮处置

| 源产品机制 | 代码证据 | 本轮处置 |
|---|---|---|
| 工具契约直接绑给模型 | `github_ref/MedRAX/medrax/agent/agent.py:102` `self.model = model.bind_tools(tools)` | **保留机制**：绑定层产出 `tools` 载荷（对话补全 + 函数声明），随请求下发 |
| 名字键索引 | `github_ref/MedRAX/medrax/agent/agent.py:101` `{t.name: t for t in tools}` | **保留机制**：注册表名字键派发（任务 21 接上派发链路） |
| 上下文追加语义 | `github_ref/MedRAX/medrax/agent/agent.py:45` `Annotated[List[AnyMessage], operator.add]` | **保留并加厚**：上下文除消息外，并入字段候选与出处锚点 |

**三处与源实现的差别**（都往「院内可核对、不静默」的方向走）：

1. **不绑厂商 SDK**：源实现绑的是源框架的 `BaseTool` 列表；本轮绑自己的协议载荷，
   由单一 `ModelGateway` 发出。业务层不认识任何厂商类型，换院内端点不动业务代码。
2. **进工具之前先校验**：源实现把模型给的 `args` 直接送进 `tool.invoke`；本轮先按
   pydantic 契约校验，不合规即拒。
3. **上下文并入候选与出处**：源实现上下文只是消息列表；本轮追问时模型仍看得到
   上一轮那句原文。

## 下发面：工具契约怎么进请求

`ToolBinding.declarations()` 从注册表登记时记下的契约生成载荷，**不实例化任何工具**：

```json
{
  "type": "function",
  "function": {
    "name": "doc_extract",
    "description": "从出院记录 / 手术记录 / 病理报告等自由文书抽首页要素……",
    "parameters": {
      "type": "object",
      "properties": {
        "doc_type": {"type": "string", "description": "要抽的文书类型，如 出院记录 / 手术记录 / 病理报告"},
        "field_name": {"type": "string", "description": "要抽的字段名，如 主要诊断 / 其他诊断 / 离院方式 / 主要手术"}
      },
      "required": ["doc_type", "field_name"],
      "additionalProperties": false
    }
  }
}
```

- `parameters` 就是该工具 `args_schema.model_json_schema()` 的原样 —— 不是手抄的摘要。
- 工具入参基类 `extra="forbid"`，因此 `additionalProperties: false` 一并下发：
  模型多给一个参数，模型自己就能看出这件事不合契约。
- 白名单裁剪过的注册表，**被裁掉的工具其 schema 也不下发** —— 模型看不见就调不了。

## 校验面：入参不合规怎么办

| 情形 | 错误码 | 表现 |
|---|---|---|
| 参数不合 pydantic 契约（缺字段 / 多字段 / 类型不对） | `E2004` | 抛错，**未执行工具**、未改参数、未再发一次模型请求 |
| 工具名未登记 | `E2001` | 显式报错并列出已登记的名字 |
| 工具已被白名单裁掉 | `E2006` | 显式报错并列出当前可见工具 |
| `arguments` 不是合法 JSON | `E5006` | 协议层结构不合规，**不做正则兜底** |

`E2004` 的错误上下文带逐条说明与两个明确标记：

```python
err.context["errors"]          # ["doc_type: Field required", "extra_hint: Extra inputs are not permitted"]
err.context["tool_invoked"]    # False —— 这次调用没有进入工具
err.context["args_unchanged"]  # True  —— 参数没有被替他改
err.context["given_args"]      # 模型原始给参，原样留痕
```

**为什么不给模型「善意补全」**：模型多给一个参数，通常意味着它理解错了这个工具的
schema。替他改掉，错误就被藏起来了 —— 后面首页那一栏为什么是空的，没人说得清。

## 累积面：上下文里还剩什么

`AgentContext` 只追加、不改写（对应源实现的 `operator.add` 语义）：

| 追加动作 | 进上下文的东西 |
|---|---|
| `add_user(text)` / `ask(question)` | 一条用户消息 |
| `add_assistant(content, tool_calls)` | 模型的一轮回应 + 它要调的工具 |
| `add_tool_result(call, result)` | 工具结果摘要（值 + 出处文书 + 行号 + 字符区间 + 原文句 + 依据 + 状态）**并把候选并入候选池** |

因此追问之后：

- `context.candidate_for("主要诊断")` 仍给出上一轮的候选；
- `context.evidence_for("主要诊断")` 仍给出出处锚点（文书 + 行号 + 字符区间 + 原文句）；
- 回灌给模型的消息里带 `tool_call_id`，模型知道哪条结果对应哪次调用。

**为什么必须带 `tool_call_id`**：少了它，模型无法把结果与自己的那次调用对上，
追问就会答偏 —— 表现为「明明给了原文，它还是说没找到」。

## 验收

```bash
python3 -m pytest tests/test_bind_tools.py -q     # 15 passed
python3 -m pytest tests/ -q                        # 540 passed（全量）
```

用例跑**真实本地 HTTP 服务**（`127.0.0.1` 随机端口上的 `ThreadingHTTPServer`），
抓的是真的发出去的那份 JSON：请求体里的 `tools` 段逐个核对 schema、入参不合规时
断言工具一次都没跑且只发过一次模型请求。
