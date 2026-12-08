#!/usr/bin/env bash
#
# 端到端集成回归（一条命令跑通主干）。
#
#   一份住院病历包 → 三路取材 → 候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套导出
#
# 三件事依次做：
#
#   1. 起一个**本地病案平台替身**（协议级 HTTP 服务，在 tests/mpi_stub.py 里 ——
#      测试替身层，不在产品代码里），把端点与凭据写进状态文件；
#   2. 跑 `cli submit` 真跑一单：出站、收回执、导出三件套，逐个核对产物在不在；
#   3. 跑端到端回归用例与**全量** pytest 回归（完整输出落盘）。
#
# 出站对接面仍然是**院内正式接口**（CF_MPI_BASE_URL 指向的那个）：脚本只是把
# CF_MPI_BASE_URL 指到本地替身上，凭据位仍然是环境变量（CF_MPI_TOKEN /
# CF_MPI_APP_KEY），产品代码里没有端点字面量。
#
# 用法：
#   bash scripts/e2e.sh                     # 在项目根目录跑
#   E2E_LOG_DIR=../logs bash scripts/e2e.sh # 把回归日志落到指定目录
#
# 退出码：0 = 全链路跑通且回归全绿；非 0 = 哪一步没过，见输出。

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

# 回归日志目录：默认落在 round 根的 logs/（存在就用它），否则落项目内 logs/。
if [ -z "${E2E_LOG_DIR:-}" ]; then
  if [ -d "$PROJECT_ROOT/../logs" ]; then
    E2E_LOG_DIR="$PROJECT_ROOT/../logs"
  else
    E2E_LOG_DIR="$PROJECT_ROOT/logs"
  fi
fi
mkdir -p "$E2E_LOG_DIR"

WORK_DIR="$(mktemp -d)"
STUB_PID=""
cleanup() {
  if [ -n "$STUB_PID" ] && kill -0 "$STUB_PID" 2>/dev/null; then
    kill "$STUB_PID" 2>/dev/null || true
    wait "$STUB_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

PYTHON="${PYTHON:-python3}"
OPERATOR="${E2E_OPERATOR:-李编码员}"
CASE_PACK="${E2E_CASE_PACK:-tests/fixtures/case_pack_demo}"
OUT_DIR="$WORK_DIR/out"

echo "=== 0/4 准备：本地病案平台替身（测试替身层） ==="
"$PYTHON" tests/mpi_stub.py --state-file "$WORK_DIR/stub.json" >"$WORK_DIR/stub.log" 2>&1 &
STUB_PID=$!

STATE_FILE="$WORK_DIR/stub.json"
for _ in $(seq 1 100); do
  if [ -s "$STATE_FILE" ]; then
    break
  fi
  sleep 0.1
done
if [ ! -s "$STATE_FILE" ]; then
  echo "本地替身没起来（见 $WORK_DIR/stub.log）" >&2
  exit 1
fi

STUB_BASE_URL="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1]))["base_url"])' "$STATE_FILE")"
STUB_TOKEN="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1]))["token"])' "$STATE_FILE")"
STUB_APP_KEY="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1]))["app_key"])' "$STATE_FILE")"
export CF_MPI_BASE_URL="$STUB_BASE_URL"
export CF_MPI_TOKEN="$STUB_TOKEN"
export CF_MPI_APP_KEY="$STUB_APP_KEY"
export CF_MPI_TIMEOUT="${CF_MPI_TIMEOUT:-5}"
# 本机作业台账落在临时目录，不污染真实作业目录。
export CF_HOME="$WORK_DIR/home"
echo "出站对接面：${CF_MPI_BASE_URL}（凭据位来自环境变量）"

echo "=== 1/4 跑一单：病历包 → 候选 → 守门 → 逐栏确认 → 提交 → 回执 → 三件套 ==="
"$PYTHON" -m frontpage_fill.cli submit \
  --case "$CASE_PACK" \
  --out "$OUT_DIR" \
  --operator "$OPERATOR" \
  --adopt 主要诊断 \
  --adopt 其他诊断 \
  --adopt 主要手术 \
  --adopt 离院方式

echo "--- 核对产物 ---"
for pattern in "*回执.json" "*填报表.xlsx" "*审计行.csv" "*轨迹.json" "frontpage-candidates.csv" "guard-report.json"; do
  found=0
  for file in $OUT_DIR/$pattern; do
    if [ -f "$file" ]; then
      found=1
      break
    fi
  done
  if [ "$found" -ne 1 ]; then
    echo "缺产物：$OUT_DIR/$pattern" >&2
    exit 1
  fi
  echo "  ✓ $pattern"
done

echo "=== 2/4 端到端回归用例（三条整链路断言） ==="
"$PYTHON" -m pytest tests/test_e2e_flow.py -q

echo "=== 3/4 全量 pytest 回归（完整输出落盘） ==="
REGRESSION_LOG="$E2E_LOG_DIR/task46-regression.log"
set +e
"$PYTHON" -m pytest -q >"$REGRESSION_LOG" 2>&1
REGRESSION_CODE=$?
set -e
tail -n 5 "$REGRESSION_LOG"
echo "全量回归日志：$REGRESSION_LOG"

echo "=== 4/4 结果 ==="
if [ "$REGRESSION_CODE" -ne 0 ]; then
  echo "全量回归未通过（退出码 $REGRESSION_CODE），详见 $REGRESSION_LOG" >&2
  exit "$REGRESSION_CODE"
fi
echo "端到端链路跑通，全量回归全绿。"
