# 字段名映射表（外置可更新 · 换院区只改表不改代码）

> 视图叫什么、列叫什么、报告接口字段叫什么 —— 这些是**本院的数据字典**，不是判断口径。
> 写死在代码里，等于每次换院区都要改代码、发版、重跑测试。放进一份可更新的映射表，
> 换院区只改表。

## 一、这份表管什么

| 段 | 管哪样 | 谁在用 |
|----|--------|--------|
| `views` | HIS 只读视图的**视图名**与**列名对照**、必备列 / 可选列 | `adapters/his_view.py` |
| `aliases` | 规范列名 → 院内别名（文件投递的**导出表头**认这些名字） | `adapters/file_drop.py` |
| `report_fields` | 规范字段名 → 对端字段名候选（**报告接口回包**认这些名字） | `adapters/report_api.py` |

**默认表**：`src/frontpage_fill/adapters/field_map.default.json`（随包发布，默认院区用规范列名）。

**院区自改**：环境变量 `CF_ADAPTER_FIELD_MAP` 指向本院自己的 JSON 表；不设就用默认表。

```bash
# .env 里
CF_ADAPTER_FIELD_MAP=/etc/frontpage-fill/adapter-field-map.json
```

## 二、硬规矩

1. **只有表里声明过的名字才认。** 院内改了列名却没在表里登记，照样报 `E1003`（字段改名），
   缺失列名随错返回。静默接受一个没登记的名字，等于把一次可见的格式变更伪装成
   「一切正常」，信息科再也查不出是哪一列变了。
2. **表坏了就报错（`E1109`），不静默退回默认表。** 退回默认表会把「本院列名不同」
   变成一批莫名其妙的 `E1003`，现场根本看不出是自己的映射表没配。
3. **映射表只换名字，不换口径。** 「这一类来源要哪些字段」由取材工具
   `tools/structured_source.py` 的 `SOURCE_SPECS` 定，与本表无关；本表里的
   `required` / `optional` 必须与它逐项一致（`tests/test_adapter_his_view.py` 有对齐用例）。
4. **凭据不进表。** 表里只有视图名与列名；DSN、令牌、口令一律走环境变量。

## 三、格式

```json
{
  "version": "2026-03",
  "campus": "默认院区",
  "views": [
    {
      "name": "住院登记",
      "view": "V_HIS_ADMISSION",
      "key_column": "住院号",
      "required": ["住院号", "入院时间", "出院时间"],
      "optional": ["病案号", "性别", "年龄", "科室"],
      "columns": {
        "住院号": "住院号",
        "病案号": "病案号",
        "入院时间": "入院时间",
        "出院时间": "出院时间",
        "性别": "性别",
        "年龄": "年龄",
        "科室": "科室"
      }
    }
  ],
  "aliases": {
    "诊断名称": ["诊断名", "DIAG_NAME"]
  },
  "report_fields": {
    "exam_no": ["checkNo"],
    "report_text": ["reportBody"]
  }
}
```

### `views[]` 每项的字段

| 字段 | 必填 | 含义 |
|------|------|------|
| `name` | 是 | **内部来源名**（`住院登记` / `出院诊断` / `手术操作` / `医嘱执行`），必须与取材工具认的名字一致 |
| `view` | 是 | 库内视图名 |
| `key_column` | 是 | 过滤列的**内部列名**（按住院号取数的那一列，默认 `住院号`） |
| `required` | 是 | 必备列（内部列名）。缺任一 → 该来源整源 `failed`（`E1003`） |
| `optional` | 是 | 可选列。缺 → 对应首页字段不产出，**不算整源失败** |
| `columns` | 是 | 内部列名 → 库内列名 的对照。**库内列名不得重复** |

### `aliases` / `report_fields`

| 字段 | 含义 |
|------|------|
| 键 | 规范名（内部统一叫法：规范列名 / 规范字段名） |
| 值 | 院内或厂商叫法的候选名数组（保序，取第一个命中的） |

`aliases` 的键必须命中产品已知的规范列名，否则报 `E1109`（映射表指错了地方）。
`report_fields` 的键限于 `exam_no` / `report_time` / `report_text` / `status` /
`error_code` / `error_message`；未声明的字段仍按内置候选名识别。

## 四、换院区的实际动作

以「示范院区 B」为例（视图名、导出表头列名、报告接口字段名全换一套）：

| 要改的 | 默认院区 | 示范院区 B | 改哪 |
|--------|----------|------------|------|
| 视图名 | `V_HIS_ADMISSION` | `V_B_ADMISSION` | `views[].view` |
| 视图列名 | `住院号` | `IP_NO` | `views[].columns` |
| 导出表头列名 | `诊断名称` | `DIAG_NAME` | `aliases` |
| 报告接口字段名 | `exam_no` | `checkNo` | `report_fields` |

**代码一行不动**：适配器从映射表读视图名与列名对照，导出表头按别名归一，
报告回包按候选名取值。验证用例见
`tests/test_conformance.py::test_campus_b_reads_the_same_case_through_the_mapping_table`
—— 三路取到的内容与默认院区逐字段相等。

## 五、相关文件

| 文件 | 作用 |
|------|------|
| `src/frontpage_fill/adapters/field_map.py` | 映射表的加载与校验（结构不对一律显式报错） |
| `src/frontpage_fill/adapters/field_map.default.json` | 随包发布的默认表 |
| `src/frontpage_fill/errors.py` | `E1109` 错误码定义 |
| `docs/integration/error-codes.md` | 统一错误码表（含 `E1109` 与映射表两行） |
| `reports/adapter-conformance.md` | 三形态一致性 + 八类失败矩阵的实跑报告 |
| `tests/test_conformance.py` | 一致性与映射表驱动的用例 |
