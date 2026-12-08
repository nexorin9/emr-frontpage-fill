# 压力与鲁棒性数据（tests/stress/）

生成数据只进本目录，用于压测与鲁棒性验证。

- **不参与通过判定**：本目录的任何结果都不得用于声称准确率、precision 或 recall。
- **与 `tests/gold/` 物理分开**：两目录不得有交集（有断言守住：文件名、case_id、sample_id 三层都查）。
- 规模目标：≥300 份住院病历包、≥5000 条字段级样本，覆盖 UTF-8 / GBK / GB18030 三种编码。

## 本目录内容

| 文件 | 内容 |
|---|---|
| `stress_samples.jsonl` | 6400 条字段级压力样本（320 份合成病历包 × 20 个首页栏位） |

## 怎么生成的

```bash
bash scripts/run_all.sh
```

`scripts/synth_case_pack.py` 是确定性合成器：固定 seed → 逐字节相同的产物；
`scripts/run_all.sh` 会跑两遍并逐行比对 sha256 清单，把「幂等」变成可复核的证据。
病历包本体落在 `data/corpus/`（体积大、可重建，不进版本库），
来源与校验值记录在 `data/MANIFEST.json` 与 `docs/integration/dataset-sources.md`。

## 单条记录字段

| 字段 | 说明 |
|------|------|
| `sample_id` | 样本编号（`STRESS-00001` 起），不与金标准撞号 |
| `dataset` | 固定 `stress` |
| `generated_by` | 生成来源标记（`synth_case_pack.py`） |
| `case_id` | 所属合成病历包（`SYNTH-CASE-0001` 起） |
| `field_name` | 压的是哪个首页栏位 |
| `input` | 判定上下文：候选值、候选来源、编码、案例摘要；冲突类另带并列值与冲突原因 |
| `expected_verdict` | 期望判定：`filled` / `absent` / `manual` |
| `expected_value` | 期望值；非 `filled` 态一律为 `null` |
| `is_negative` | 是否负样本 |
| `negative_class` | 负样本类别（应判不出 / 应判错 / 字段缺失 / 口径冲突） |

## 自检

```bash
python3 -m pytest tests/test_data_baseline.py tests/test_gold.py -q
```

覆盖：规模门槛、三种编码覆盖（含「GB18030 病例在 GBK 下必须解不开」）、
同 seed 幂等、缺列整源 failed、脏行跳过计数、与金标准的物理分开、断网降级退出码为 0。
