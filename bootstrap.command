#!/usr/bin/env bash
# BossHunter 一键安装脚本（macOS）
# 用法：在“终端”里执行  bash ~/BossHunter/bootstrap.command
set -euo pipefail

cd "$(dirname "$0")"
echo "==> 工作目录：$(pwd)"
# 同时把输出写入 install.log，便于事后查看
exec > >(tee install.log) 2>&1

# ---------- 1. 选择 Python 解释器（>= 3.10，优先 3.11 兼容性最好） ----------
PY=""
for cand in python3.11 python3.12 python3.13 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    ver=$("$cand" -c 'import sys; print("%d%d" % sys.version_info[:2])')
    if [ "$ver" -ge 310 ]; then
      PY="$cand"
      break
    fi
  fi
done

if [ -z "$PY" ]; then
  echo "!! 未找到 Python 3.10+，请先执行：brew install python@3.11" >&2
  exit 1
fi
echo "==> 使用解释器：$(command -v "$PY") ($("$PY" -V 2>&1))"

# ---------- 2. 清理上次未完成的虚拟环境 ----------
if [ -d .venv ]; then
  echo "==> 移除旧的 .venv"
  rm -rf .venv
fi
"$PY" -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip

# ---------- 3. 构建前端（dist 不入库，必须先构建） ----------
echo "==> 安装前端依赖"
npm --prefix src/bosshunter/web/frontend ci
echo "==> 构建前端产物"
npm --prefix src/bosshunter/web/frontend run build

# ---------- 4. 安装 Python 包（含 PDF 备用渲染依赖） ----------
echo "==> 安装 bosshunter"
.venv/bin/python -m pip install -e ".[pdf]"

# ---------- 5. 验证 ----------
echo "==> 验证安装"
.venv/bin/python -m bosshunter.main --help >/dev/null && echo "OK: bosshunter 已可用"

cat <<'EOF'

安装完成。接下来：

  1) 启动本地工作台（会自动打开 http://127.0.0.1:8686）
       cd ~/BossHunter && source .venv/bin/activate && bosshunter web

  2) 在面板里上传真实简历、设置岗位条件、填入 AI API Key（只填在本地）

  3) 带独立用户目录启动 Chrome（Chrome 136+ 必须这样），并在这个窗口登录招聘平台
       open -na "Google Chrome" --args --remote-debugging-port=9222 --user-data-dir="$HOME/.bosshunter-chrome"

  4) 检查连接并开跑
       bosshunter ai-status
       bosshunter connect
       bosshunter run

提示：新开终端需要先 source .venv/bin/activate，否则找不到 bosshunter 命令。
EOF
