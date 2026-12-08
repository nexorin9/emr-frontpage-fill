# LIS·PACS 报告接口对接规范（入站 · 只读）

> 本文件是**正式对接规范**：给信息科看「这个工具要连哪个接口、发什么、收什么、失败了怎么办」。
> 与测试替身（`tests/test_adapter_report_api.py` 里的本地 HTTP 服务）分开写 ——
> 替身只用于协议兼容验证，不是最终对接面。
> 错误码口径见 [`error-codes.md`](error-codes.md)。

## 1. 这条接口解决什么

病案首页里有几栏**只能从报告正文里读**：

| 首页字段 | 报告来源 | 为什么结构化表里没有 |
|---|---|---|
| 主要诊断 / 主要手术 | 病理报告 | 良恶性、浸润深度、有无淋巴结转移只写在病理正文里 |
| 手术操作 | 手术记录 / 病理报告 | 手术记录是自由文书，不是结构化导出 |
| 离院方式 | 出院记录 | 出院记录正文 |

编码员翻的就是这几份报告。本接口把**病理、检验、影像报告正文**取回来，作为
「文书」进入同一套取材与出处锚点流程 —— 取到的每一段都能指回是哪份报告的第几行。

## 2. 配置面（凭据全部来自环境变量）

| 环境变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `CF_REPORT_BASE_URL` | 是 | — | 报告服务根地址（形如 `https://lis.example.internal`）。**代码里不出现主机地址** |
| `CF_REPORT_TOKEN` | 是 | — | 访问令牌，以 `Authorization: Bearer` 头发送，不进 URL、不进日志 |
| `CF_REPORT_TIMEOUT` | 否 | `15` | 单次查询超时（秒）。超时按 `E1203` 落该类报告 failed，其余类型继续 |
| `CF_REPORT_REPORTS_PATH` | 否 | `/api/v1/reports` | 查询路径（相对 `base_url`）。各院前置机路径前缀不同，可改这一项而不用改代码 |

**不走系统代理**（客户端 `trust_env=False`）：报告正文含患者病理诊断，经个人机器上
的系统代理出网等于把住院数据从院内科网隧道出去。内网前置机本来就该直连。

## 3. 请求

```http
GET {CF_REPORT_BASE_URL}{CF_REPORT_REPORTS_PATH}?inpatient_no={住院号}&report_type={类型}
Authorization: Bearer {CF_REPORT_TOKEN}
Accept: application/json
```

| 查询参数 | 必填 | 说明 |
|---|---|---|
| `inpatient_no` | 是 | 住院号。**主键**：报告按住院号取，不用姓名匹配 |
| `report_type` | 是 | `病理` / `检验` / `影像`。三类各查各的 —— 一类查挂不影响另外两类（部分成功） |
| `exam_no` | 否 | 指定检查号时只取该份报告（按检查号重取某一份时用） |

三类报告分别查询，不做「一次查全」的合并请求：合并请求里任何一类慢都会拖住另外两类，
部分成功也就无从谈起。

## 4. 回包

```json
{
  "code": "0",
  "message": "success",
  "data": {
    "reports": [
      {
        "exam_no": "EX20260305001",
        "report_type": "病理",
        "report_time": "2026-03-05 10:20",
        "report_text": "（镜下）阑尾壁各层弥漫性中性粒细胞浸润，浆膜面可见炎性渗出……",
        "status": "reported"
      },
      {
        "exam_no": "EX20260306002",
        "report_type": "影像",
        "status": "error",
        "error_code": "PACS-2043",
        "error_message": "报告未审核"
      }
    ]
  }
}
```

### 4.1 字段集

| 字段 | 必填 | 说明 |
|---|---|---|
| `code` | 是 | 回执码。`0` / `200` / `ok` / `success` 视为成功；其余**原样透出**到 `remote_error_code` |
| `message` | 否 | 人读说明，进 `SourceResult.message` |
| `data.reports` | 是 | 报告数组。缺这一段判 `E1206`（不猜、不兜底） |
| `data.reports[].exam_no` | 是 | 检查号。**报告条目的主键**，缺则判 `E1206`（无法绑定住院号） |
| `data.reports[].report_type` | 否 | 报告类型；缺则用本次查询的类型 |
| `data.reports[].report_time` | 否 | 报告时间，统一 `YYYY-MM-DD HH:MM` |
| `data.reports[].report_text` | 否 | 报告正文（可含换行）。空则该字段落 `absent` |
| `data.reports[].status` | 否 | `reported` 等为已出；`error` / `failed` 为条目级失败；`pending` / 未出为 `absent` |
| `data.reports[].error_code` | 否 | 条目级错误码，**原样透出** |
| `data.reports[].error_message` | 否 | 条目级错误说明 |

### 4.2 条目三态 → 字段三态

| 条目状态 | 判定 | 首页字段落 |
|---|---|---|
| 有正文 | `status` 非失败且 `report_text` 非空 | `filled` |
| 正文为空 / 报告未出 | `report_text` 为空，或 `status` 为 `pending` / 未出 | `absent`（来源中确无） |
| 对端报条目级错误 | `error_code` 非空，或 `status` 为 `error` / `failed` | `failed`（取材失败） |

**一条报告取不全就不算取到**：首页字段要的是这份报告的结论，正文缺一半还按 `filled`
走，等于把一次取材失败伪装成「来源里本来就没有」。

## 5. 幂等语义

| 场景 | 行为 |
|---|---|
| 同一 `exam_no` 重取 | **就地更新，不重复入库**：报告列表长度不变、来源结果就地替换、告警不堆重复；正文被医院改过时重取拿到的是新正文 |
| 按 `exam_no` 定向重取 | 请求带 `exam_no` 参数，只取该份；并入病历包时仍按 `exam_no` 幂等 |
| 三类报告分别重取 | 某一类重取不影响另外两类的既有结果 |

重复入库会让「这份报告算了几次」这类统计全错，也会让同一段正文在文书抽取时被抽两遍。

## 6. 失败与恢复

| 现场 | 错误码 | 恢复动作 |
|---|---|---|
| 查询超时 | `E1203` | 该类报告 failed，其余类继续；调大 `CF_REPORT_TIMEOUT` 后重取（幂等） |
| 主机不可达 | `E1202` | 查网络与前置机进程后重取 |
| HTTP 4xx / 回执码报错 | `E1204` | **不重试**；按 `remote_error_code` 找信息科定位后重取 |
| HTTP 5xx | `E1205` | 稍后重取（幂等） |
| 401 / 403 | `E1207` | 重新申请令牌 |
| 回包结构不合规 | `E1206` | 对报文样例；**不用正则从乱回包里捞字段** |

失败一律**不静默改数据、不静默留空**：失败的类在 `CasePackage.source_results` 与
`warnings` 里可查，对应首页字段落 `failed`，且 `failed` 字段绝不进提交体。

## 7. 本轮实连范围

| 项 | 状态 |
|---|---|
| 协议与配置面（请求形状 / 鉴权头 / 回包解析 / 错误码 / 幂等） | **本轮实现并有测试**（`tests/test_adapter_report_api.py`，跑真实本地 HTTP 服务） |
| 院内 LIS / PACS 真实端点 | **未实连** —— 需信息科提供 `CF_REPORT_BASE_URL` 与令牌，并按本规范确认报文样例（尤其 `data.reports` 的段名与 `status` 取值） |
| 测试替身 | 仅协议验证用，**不是最终对接面** |
