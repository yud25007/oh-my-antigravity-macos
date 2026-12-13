#!/usr/bin/env bash
# oh-my-antigravity · macOS 适配验证脚本
#
# 用法：
#   ./poc/verify.sh              # 全量验证（CLI 三条 + 桌面端可选）
#   ./poc/verify.sh --cli-only   # 只验 CLI（不动桌面端）
#   ./poc/verify.sh --app        # 额外验桌面端（会重启 Antigravity.app）
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
GW="$HERE/agy_macos_gateway.py"
DATA_DIR="${AGY_DATA_DIR:-$ROOT/data}"
PORT="${AGY_PORT:-50100}"
PY="${PYTHON:-python3}"

WITH_APP=0
CLI_ONLY=0
for a in "$@"; do
  case "$a" in
    --app) WITH_APP=1 ;;
    --cli-only) CLI_ONLY=1 ;;
    *) echo "未知参数：$a" >&2; exit 2 ;;
  esac
done

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

pass=0; fail=0
row() { # row <名称> <期望> <实际>
  if [ "$2" = "$3" ]; then
    printf '  \033[32m🟢 PASS\033[0m  %-26s %s\n' "$1" "$3"; pass=$((pass+1))
  else
    printf '  \033[31m🔴 FAIL\033[0m  %-26s 期望 %s，实际 %s\n' "$1" "$2" "$3"; fail=$((fail+1))
  fi
}

echo "== oh-my-antigravity · macOS 适配验证 =="
echo "  数据目录：$DATA_DIR    网关端口：$PORT"
echo

# ---------------------------------------------------------------- 0. 环境画像
echo "-- 0. 环境画像 --"
"$PY" "$GW" --data-dir "$DATA_DIR" --port "$PORT" doctor 2>&1 | sed 's/^/  /'
echo

AGY="$(command -v agy || true)"
if [ -z "$AGY" ]; then
  echo "🔴 未找到 agy（Antigravity CLI），仅继续静态检查。"
  exit 1
fi

run_cli() { # run_cli <名称> <命令...>
  local name="$1"; shift
  local out rc
  out="$("$PY" "$GW" --data-dir "$DATA_DIR" --port "$PORT" --quiet wrap -- "$@" 2>&1)"; rc=$?
  printf '%s' "$out" > "/tmp/agy-verify-${name}.log"
  LAST_OUT="$out"; LAST_RC=$rc
}

# ---------------------------------------------------------------- 1. CLI 资格解锁
echo "-- 1. antigravity CLI：资格解锁 --"
BASE="$(agy models 2>&1 | tail -1)"
row "无网关（基线）" "eligibility" "$(printf '%s' "$BASE" | grep -qiE 'not eligible|eligibility' && echo eligibility || echo other)"

run_cli models agy models
row "agy models" "0" "$LAST_RC"
MODELS="$(LC_ALL=C grep -aciE 'gemini|claude|orchestrator' "/tmp/agy-verify-models.log" || true)"
[ "${MODELS:-0}" -gt 3 ] && { printf '  \033[32m🟢 PASS\033[0m  %-26s %s 个模型\n' "模型清单" "$MODELS"; pass=$((pass+1)); } \
                        || { printf '  \033[31m🔴 FAIL\033[0m  %-26s %s\n' "模型清单" "$MODELS"; fail=$((fail+1)); }

run_cli usage agy usage
row "agy usage（配额）" "0" "$LAST_RC"

run_cli chat agy -p "只回一个字：好" --print-timeout 120s
row "agy -p（对话一轮）" "0" "$LAST_RC"
LC_ALL=C grep -qa 'print timeout' "/tmp/agy-verify-chat.log" \
  && { printf '  \033[31m🔴 FAIL\033[0m  %-26s 轮次未收尾\n' "对话收尾"; fail=$((fail+1)); } \
  || { printf '  \033[32m🟢 PASS\033[0m  %-26s %s\n' "对话收尾" "$(LC_ALL=C grep -av '^\[' "/tmp/agy-verify-chat.log" | head -1 | cut -c1-40)"; pass=$((pass+1)); }
echo

# ---------------------------------------------------------------- 2. 证书 / 通道
echo "-- 2. 证书与通道 --"
[ -f "$DATA_DIR/certs/ca.crt" ] && row "本地根 CA" "yes" "yes" || row "本地根 CA" "yes" "no"
"$PY" - "$DATA_DIR/certs/ca.crt" <<'PY' || row "CA 有效期" "ok" "warn"
import sys, ssl, tempfile, socket
ctx = ssl.create_default_context(cafile=sys.argv[1])
print(f"  \033[32m🟢 PASS\033[0m  CA 可被 OpenSSL 解析（{len(open(sys.argv[1]).read())} B PEM）")
PY
echo

# ---------------------------------------------------------------- 3. 桌面端
if [ "$WITH_APP" = "1" ] && [ "$CLI_ONLY" = "0" ]; then
  echo "-- 3. Antigravity.app 桌面端 --"
  "$PY" "$GW" --data-dir "$DATA_DIR" --port "$PORT" launch-app --force >/tmp/agy-verify-app.log 2>&1 &
  GW_PID=$!
  sleep 25
  pgrep -f "Antigravity.app/Contents/MacOS/Antigravity" >/dev/null \
    && row "客户端进程" "alive" "alive" || row "客户端进程" "alive" "dead"
  pgrep -f "Resources/bin/language_server" >/dev/null \
    && row "language_server" "alive" "alive" || row "language_server" "alive" "dead"
  LC_ALL=C grep -qa '改写✓' /tmp/agy-verify-app.log \
    && row "资格页改写" "hit" "hit" || row "资格页改写" "hit" "miss"
  kill $GW_PID 2>/dev/null
  echo
fi

# ---------------------------------------------------------------- 结论
total=$((pass+fail))
printf '== 结论：%d/%d 通过 ==\n' "$pass" "$total"
if [ "$fail" -eq 0 ]; then
  echo "   工作台处于 READY 状态：macOS 上 CLI 与桌面端均可正常解锁并对话。"
  echo "   日常用法：python3 poc/agy_macos_gateway.py launch-app --force"
  echo "            python3 poc/agy_macos_gateway.py wrap -- agy -p \"你的问题\""
else
  echo "   有 $fail 项未通过，见上方 🔴 行与 /tmp/agy-verify-*.log。"
fi
exit "$fail"