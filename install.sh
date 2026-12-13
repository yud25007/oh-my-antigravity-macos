#!/usr/bin/env bash
# oh-my-antigravity · macOS 一键安装
#
#   ./install.sh              # 软链 + 写 ~/.zshrc 自启块 + CA 进钥匙串
#   ./install.sh --no-trust   # 跳过钥匙串（不弹权限）
#   ./install.sh --no-shell   # 不写 ~/.zshrc（只用 wrap / launch-app）
#   BIN=~/bin/agylauncher ./install.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/agy_launcher.py"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
BIN="${BIN:-$BIN_DIR/agylauncher}"
PY="${PYTHON:-$(command -v python3 || echo /usr/bin/python3)}"
DATA_DIR="${AGY_DATA_DIR:-$HOME/Library/Application Support/AgyLauncher}"

TRUST=1; SHELLINIT=1
for a in "$@"; do
  case "$a" in
    --no-trust) TRUST=0 ;;
    --no-shell) SHELLINIT=0 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "未知参数：$a" >&2; exit 2 ;;
  esac
done

say() { printf '  \033[36m→\033[0m %s\n' "$1"; }
ok()  { printf '  \033[32m🟢\033[0m %s\n' "$1"; }
warn(){ printf '  \033[33m🟡\033[0m %s\n' "$1"; }

echo "== oh-my-antigravity · macOS 安装 =="
[ -f "$SRC" ] || { echo "🔴 找不到 $SRC"; exit 1; }
[ -x "$SRC" ] || chmod +x "$SRC"
ok "主程序：$SRC"

# 0. 依赖
if ! "$PY" -c 'import cryptography' 2>/dev/null; then
  warn "缺 cryptography（仅签证书用），尝试安装…"
  "$PY" -m pip install --quiet cryptography 2>/dev/null \
    && ok "cryptography 已装" || warn "装不上就手动：$PY -m pip install cryptography"
fi

# 1. 全局命令
mkdir -p "$BIN_DIR"
ln -sf "$SRC" "$BIN"
ok "已链到 $BIN"
case ":$PATH:" in
  *":$BIN_DIR:"*) ok "$BIN_DIR 在 PATH 里" ;;
  *) warn "$BIN_DIR 不在 PATH 里，请自行加进 ~/.zshrc" ;;
esac

# 2. 证书进钥匙串（可选，让 curl/git/python 也信任本地 CA）
if [ "$TRUST" = "1" ]; then
  say "把本地根 CA 装进登录钥匙串…"
  "$BIN" --data-dir "$DATA_DIR" trust && ok "CA 已信任" || warn "钥匙串写入失败（不影响主流程，可回退 AGY_CA_CERT）"
fi

# 3. shell 自启块
if [ "$SHELLINIT" = "1" ]; then
  "$BIN" --data-dir "$DATA_DIR" shell-init --install >/dev/null
  ok "自启块已写入 ~/.zshrc（幂等，重装只替换旧块）"
fi

echo
echo "== 完成 =="
echo "  新开一个终端窗口，然后直接："
echo "      agy models"
echo "      agy usage"
echo "      agy -p \"你的问题\""
echo
echo "  桌面端： agylauncher launch-app --force"
echo "  自检：   agylauncher doctor"
echo "  验证：   $HERE/verify.sh --app"
echo "  卸载：   $HERE/uninstall.sh"