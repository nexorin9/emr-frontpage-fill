# 数据来源与许可证

本项目的语料分两档，来源必须分清 —— 拿溯源冒充事实，比没有溯源更糟。

| 档位 | 落点 | 参与通过判定 | 来源 |
|------|------|------------|------|
| **金标准** | `tests/gold/` | **是** | 人工标注的真实脱敏教学样例（30 份病历包 / 60 条字段级标注），见 `tests/gold/PROVENANCE.md` |
| **压力集与语料** | `tests/stress/` · `data/corpus/` | 否 | 本地确定性合成器 + 公开数据集溯源（见下） |

## 公开数据集：Synthea

| 项 | 值 |
|---|---|
| 项目 | Synthea（synthetichealth/synthea） |
| 来源地址 | `https://github.com/synthetichealth/synthea/releases/download/v3.0.0/synthea.jar`（备用：`…/v3.0.0/synthea.zip`） |
| 实测 sha256 | `f4745d81af57dc1411363f7b2c37e6b0be7c041bea70d2caca146fd4b3a970c6`（2026-12-08 首次下载记录） |
| 校验方式 | **首次信任（TOFU）**：未设置 `CF_SYNTHEA_SHA256` 时只记录实测值并显式标注待固定 |
| 许可证 | 代码 Apache-2.0；生成的仿真患者数据 CC0（<https://github.com/synthetichealth/synthea/blob/master/LICENSE>） |
| 落盘位置 | `data/synthea/synthea.jar`（`data/` 在 `.gitignore` 内，不进版本库） |

复现与固定校验值：

```bash
# 下载 + 校验（拿不到就自动降级，退出码仍为 0）
python3 scripts/fetch_synthea.py

# 固定校验值后再取：地址或文件被改动都会触发降级
CF_SYNTHEA_SHA256=f4745d81af57dc1411363f7b2c37e6b0be7c041bea70d2caca146fd4b3a970c6 \
  python3 scripts/fetch_synthea.py

# 只校验本地已有文件
python3 scripts/fetch_synthea.py --verify-only data/synthea/synthea.jar
```

每次运行都会把来源、校验值、校验方式、降级原因写进 `data/MANIFEST.json`。

## 降级口径

拿不到公开数据集**不是构建失败**。脚本会：

1. 依次尝试候选地址，记录每次失败原因；
2. 全部失败时回退到本地确定性合成器，打印明确提示，**退出码仍为 0**；
3. 把 `corpus_source` 标成 `synthetic`，把降级原因写进 `degradation_reason`，
   一句都不含糊。

`data/MANIFEST.json` 里 `corpus_source` 与 `synthea` 是两回事：
前者说语料**实际**怎么来的，后者是公开数据集的**溯源记录**。

## Synthea 为什么没直接用来生成语料

两条硬理由，都是事实，不是偷懒：

1. **本机没有可用的 JRE**（`java -version` 失败），jar 下载得到也执行不了；
2. **编码体系对不上**：Synthea 输出的是 ICD-10-CM / SNOMED-CT（如 `530.11`、SNOMED 概念号），
   院内 ICD 字典是 ICD-10「1 字母 + 5 数字」（如 `K35100`）与 ICD-9-CM-3「6 位纯数字」。
   两套编码不能直接互换，Synthea 数据只能作规模压测与鲁棒性素材，
   **不得直接进字典校验**。

因此本轮语料由 `scripts/synth_case_pack.py` 生成：内置的诊断/手术编码子集是**合成子集**，
不是官方字典（真实库在 `code.nhsa.gov.cn` 动态维护，见 `domain/dictionaries/医保编码规则_ICD与药品.md` §5）。

## 合成语料里的院内真实形态

`data/corpus/` 的每份病历包都刻意带上这些形态，每一种都能在适配器上打出可观测行为：

| 形态 | 覆盖 | 适配器上的可见行为 |
|------|------|-------------------|
| UTF-8 / GBK / GB18030 | 各约 1/3 | GB18030 病例含 GBK 装不下的生僻字，GBK 下解码必失败 |
| 多表头 + 合并单元格 | 全部 | 表头行靠「已知字段名命中数」定位 |
| 空入院病情栏 | 80 份 | 该栏不参与取值 |
| 空诊断栏 + 脏行 | 45 / 64 份 | 内容列全是占位垃圾值的行被跳过并计数 |
| 超长字段 | 53 份 | 超过 2000 字符的备注被截断并留痕 |
| 缺列 | 29 份 | 该来源整源 failed（E1003 + 缺失列名），不从残缺文件推断 |

## 生成物放哪

| 路径 | 内容 | 是否进版本库 |
|------|------|------------|
| `data/corpus/` | 320 份病历包本体 + `SHA256SUMS.txt` | 否（`.gitignore` 的 `data/`） |
| `data/MANIFEST.json` | 来源、校验值、许可证、降级原因 | 否 |
| `data/synthea/` | 下载的 jar | 否 |
| `tests/stress/stress_samples.jsonl` | 6400 条字段级压力样本 | **是** |
| `docs/integration/dataset-sources.md` | 本文件 | **是** |

语料本体可由脚本逐字节重建，所以不入库；入库的是可复核的样本、来源清单与本文件。

## 克隆下来之后怎么办

`data/` 不在版本库里，所以**刚克隆的仓库是没有语料的**。两条路：

| 想做的事 | 跑什么 |
|----------|--------|
| 重建全部底座（语料 + 字段级压力样本 + 来源清单） | `bash scripts/run_all.sh` |
| 只跑 benchmark（耗时与正确率报告） | `python3 scripts/bench_benchmark.py` |

第二条路会**自举**：`scripts/bench_benchmark.py` 发现本地没有语料时，
用本地确定性合成器按**全量份数**重建到 `data/corpus/`，并在报告的
「口径与证据等级」一节写明「本次语料来源：本地确定性合成器重建」。
字段级样本写到临时目录，**不会**改写入库的 `tests/stress/stress_samples.jsonl`。

这条自举路径与 `scripts/fetch_synthea.py` 的降级口径是同一套：
**拿不到语料不是构建失败**，但要**说出来**，不能静默产出一份空报告。
