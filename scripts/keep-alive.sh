#!/bin/bash
# BossHunter 面板守护脚本：面板掉线时自动重启。
# 用法（在仓库根目录执行）：nohup bash scripts/keep-alive.sh >/dev/null 2>&1 &

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG="$ROOT/data/keep-alive.log"
mkdir -p "$ROOT/data"

while true; do
  if ! curl -s --noproxy '*' -m 5 -o /dev/null http://127.0.0.1:8686/api/health; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') 面板未响应，正在重启" >> "$LOG"
    cd "$ROOT" || exit 1
    if [ -x "$ROOT/.venv/bin/bosshunter" ]; then
      RUNNER="$ROOT/.venv/bin/bosshunter"
    else
      RUNNER="bosshunter"
    fi
    nohup "$RUNNER" web --no-open \
      >> "$ROOT/data/web.log" 2>> "$ROOT/data/web.err.log" &
    sleep 15
  fi
  sleep 20
done
