#!/usr/bin/env bash
# 一键重建语料底座：公开数据集 → 合成病历包 → 字段级样本 → 来源清单。
#
# 幂等是硬要求：固定 seed + 产物 sha256 清单比对。默认会**跑两遍**，
# 第二遍写到临时目录，两遍的 sha256 清单逐行相同才算过。
# 只跑一遍时用 --skip-idempotency-check（但那样就没有幂等证据了）。
#
# 用法：
#   bash scripts/run_all.sh                       # 完整跑（含幂等校验）
#   bash scripts/run_all.sh --skip-idempotency-check
#   bash scripts/run_all.sh --count 32            # 小批量试跑

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

COUNT=320
SEED=20261207
SKIP_IDEMPOTENCY=0
CORPUS_DIR="data/corpus"
STRESS_FILE="tests/stress/stress_samples.jsonl"
MANIFEST="data/MANIFEST.json"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --count) COUNT="$2"; shift 2 ;;
    --seed) SEED="$2"; shift 2 ;;
    --corpus-dir) CORPUS_DIR="$2"; shift 2 ;;
    --stress-file) STRESS_FILE="$2"; shift 2 ;;
    --manifest) MANIFEST="$2"; shift 2 ;;
    --skip-idempotency-check) SKIP_IDEMPOTENCY=1; shift ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

echo "=== 1/3 生成合成语料与字段级样本 ==="
# 规模不达标不算中断：小批量试跑仍要把幂等校验与清单跑完，
# 最终是否达标由第 3 步的 --check 统一判定（退出码即最终退出码）。
python3 scripts/synth_case_pack.py \
  --count "${COUNT}" \
  --seed "${SEED}" \
  --corpus-dir "${CORPUS_DIR}" \
  --stress-file "${STRESS_FILE}" \
  || echo "[警告] 规模未达门槛，继续执行其余步骤，最终以 --check 的结果为准" >&2

if [[ "${SKIP_IDEMPOTENCY}" -eq 0 ]]; then
  echo
  echo "=== 2/3 幂等校验：同 seed 再跑一遍，逐行比对 sha256 清单 ==="
  IDEMPOTENT_DIR="$(mktemp -d)"
  trap 'rm -rf "${IDEMPOTENT_DIR}"' EXIT
  python3 scripts/synth_case_pack.py \
    --count "${COUNT}" \
    --seed "${SEED}" \
    --corpus-dir "${IDEMPOTENT_DIR}/corpus" \
    --stress-file "${IDEMPOTENT_DIR}/stress_samples.jsonl" >/dev/null || true

  if diff -u "${CORPUS_DIR}/SHA256SUMS.txt" "${IDEMPOTENT_DIR}/corpus/SHA256SUMS.txt" >/dev/null \
     && cmp -s "${STRESS_FILE}" "${IDEMPOTENT_DIR}/stress_samples.jsonl"; then
    echo "幂等校验通过：两遍产物的 sha256 清单与压力集样本逐字节相同"
  else
    echo "幂等校验失败：同 seed 两遍产物不一致" >&2
    diff -u "${CORPUS_DIR}/SHA256SUMS.txt" "${IDEMPOTENT_DIR}/corpus/SHA256SUMS.txt" | head -40 >&2 || true
    exit 1
  fi
else
  echo
  echo "=== 2/3 幂等校验已跳过（--skip-idempotency-check） ==="
fi

echo
echo "=== 3/3 公开数据集与来源清单 ==="
# 放在最后：清单要连语料统计一起写，所以等语料生成完再落。
# 取不到公开数据集时脚本内部自动降级到本地合成器，退出码仍为 0。
python3 scripts/fetch_synthea.py \
  --manifest "${MANIFEST}" \
  --corpus-dir "${CORPUS_DIR}" \
  --stress-file "${STRESS_FILE}"

echo
echo "=== 规模自检（读既有产物） ==="
python3 scripts/synth_case_pack.py \
  --check \
  --corpus-dir "${CORPUS_DIR}" \
  --stress-file "${STRESS_FILE}"

echo
echo "全部完成："
echo "  语料：${CORPUS_DIR}（sha256 清单 ${CORPUS_DIR}/SHA256SUMS.txt）"
echo "  压力集：${STRESS_FILE}"
echo "  来源清单：${MANIFEST}"
