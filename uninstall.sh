#!/usr/bin/env bash
# oh-my-antigravity · macOS 卸载（只删自己装的东西，不动 agy 与客户端）
#
#   ./uninstall.sh              # 删软链 + 删 .zshrc 自启块 + 停网关
#   ./uninstall.sh --keep-certs # 保留证书目录
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${BIN:-$HOME/.local/bin/agylauncher}"
DATA_DIR="${AGY_DATA_DIR:-$HOME/Library/Application Support/AgyLauncher}"
MARK_BEGIN="# >>> agy-launcher (oh-my-antigravity macOS) >>>"
MARK_END="# <<< agy-launcher <<<"
KEEP_CERTS=0
[ "${1:-}" = "--keep-certs" ] && KEEP_CERTS=1

say() { printf '  \033[36m→\033[0m %s\n' "$1"; }
ok()  { printf '  \033[32m🟢\033[0m %s\n' "$1"; }

echo "== 卸载 =="

# 1. 停网关
if [ -x "$BIN" ] || [ -f "$HERE/agy_launcher.py" ]; then
  "${PYTHON:-python3}" "$HERE/agy_launcher.py" --data-dir "$DATA_DIR" stop 2>/dev/null || true
  ok "已停常驻网关"
fi

# 2. 删软链
if [ -L "$BIN" ]; then
  rm -f "$BIN"; ok "已删软链 $BIN"
else
  [ -e "$BIN" ] && say "$BIN 不是软链，保留"
fi

# 3. 清 .zshrc 块
RC="$HOME/.zshrc"
if [ -f "$RC" ] && grep -qF "$MARK_BEGIN" "$RC"; then
  python3 - "$RC" "$MARK_BEGIN" "$MARK_END" <<'PY'
import sys, pathlib
rc, begin, end = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
txt = rc.read_text()
i = txt.find(begin)
j = txt.find(end, i)
if i >= 0 and j >= 0:
    out = (txt[:i].rstrip("\n") + "\n" + txt[j + len(end):].lstrip("\n"))
    rc.write_text(out.rstrip("\n") + "\n")
    print("  \033[32m🟢\033[0m 已从 ~/.zshrc 移除自启块")
PY
else
  say "~/.zshrc 里没有自启块"
fi

# 4. 证书目录
if [ "$KEEP_CERTS" = "1" ]; then
  say "保留 $DATA_DIR"
elif [ -d "$DATA_DIR" ]; then
  rm -rf "$DATA_DIR"; ok "已删数据目录 $DATA_DIR（CA/日志/dump）"
else
  say "$DATA_DIR 不存在"
fi

echo
echo "  agy 与 Antigravity.app 未受影响。重新安装：$HERE/install.sh"