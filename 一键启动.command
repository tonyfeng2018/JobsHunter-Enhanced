#!/bin/bash
# BossHunter 一键启动器（macOS 双击即可运行）
# ----------------------------------------------------------------------------
# 作用：在一个脚本里完成「检查环境 → 安装依赖 → 启动本地网页工作台」。
# 双击本文件会打开一个终端窗口，全程中文提示，按提示操作即可。
# 所有路径都基于本脚本所在目录，不依赖任何个人电脑路径。
# ----------------------------------------------------------------------------
set -u

# 定位到仓库根目录（脚本所在位置）
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT" || exit 1

echo "============================================================"
echo "  BossHunter 智能求职工作台  ·  一键启动"
echo "============================================================"
echo "项目目录：$ROOT"
echo ""

# ---------- 1. 检查 Python 3.10+ ----------
PY=""
for cand in python3.11 python3.12 python3.13 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    ver="$("$cand" -c 'import sys; print("%d%d" % sys.version_info[:2])' 2>/dev/null)"
    if [ -n "$ver" ] && [ "$ver" -ge 310 ]; then
      PY="$cand"
      break
    fi
  fi
done
if [ -z "$PY" ]; then
  echo "❌ 未找到 Python 3.10 或更高版本。"
  echo "   请先安装：https://www.python.org/downloads/  （或执行 brew install python@3.11）"
  echo "   安装完成后重新双击本文件。"
  read -r -p "按回车键关闭窗口..." _
  exit 1
fi
echo "✅ Python：$(command -v "$PY") ($("$PY" -V 2>&1))"

# ---------- 2. 检查 Node.js / npm ----------
if ! command -v npm >/dev/null 2>&1; then
  echo "❌ 未找到 Node.js / npm（前端页面需要它来构建）。"
  echo "   请安装 Node.js 22 或更高版本：https://nodejs.org/"
  echo "   安装完成后重新双击本文件。"
  read -r -p "按回车键关闭窗口..." _
  exit 1
fi
echo "✅ Node.js：$(node -v 2>/dev/null)  npm：$(npm -v 2>/dev/null)"

# ---------- 3. 首次运行：安装依赖并构建前端 ----------
if [ ! -x "$ROOT/.venv/bin/bosshunter" ]; then
  echo ""
  echo "🔧 首次运行，正在安装运行环境（约 1-3 分钟，请耐心等待）..."
  echo ""

  if [ ! -d "$ROOT/.venv" ]; then
    "$PY" -m venv .venv || { echo "❌ 创建虚拟环境失败"; read -r -p "按回车键关闭..." _; exit 1; }
  fi

  echo "   → 安装前端依赖并构建页面..."
  npm --prefix src/bosshunter/web/frontend ci >/dev/null 2>&1 || \
  npm --prefix src/bosshunter/web/frontend install >/dev/null 2>&1 || \
  { echo "❌ 前端依赖安装失败，请检查网络后重试"; read -r -p "按回车键关闭..." _; exit 1; }
  npm --prefix src/bosshunter/web/frontend run build >/dev/null 2>&1 || \
  { echo "❌ 前端构建失败，请检查 Node.js 版本"; read -r -p "按回车键关闭..." _; exit 1; }

  echo "   → 安装 Python 程序..."
  .venv/bin/python -m pip install --quiet --upgrade pip >/dev/null 2>&1
  .venv/bin/python -m pip install -e ".[pdf]" >/dev/null 2>&1 || \
  { echo "❌ Python 依赖安装失败，请检查网络后重试"; read -r -p "按回车键关闭..." _; exit 1; }

  echo "✅ 运行环境安装完成"
else
  echo "✅ 运行环境已就绪（跳过安装）"
fi

# ---------- 4. 生成默认配置（如不存在）----------
if [ ! -f "$ROOT/config.yaml" ] && [ -f "$ROOT/config.example.yaml" ]; then
  echo ""
  echo "📝 首次运行，正在生成默认配置文件 config.yaml"
  cp "$ROOT/config.example.yaml" "$ROOT/config.yaml"
  echo "   （你的个人配置和 API Key 只保存在本地，不会被上传）"
fi

# ---------- 5. 清理由网络下载带来的系统隔离标记（避免 macOS 拦截）----------
xattr -d com.apple.quarantine "$ROOT/一键启动.command" 2>/dev/null || true
xattr -dr com.apple.quarantine "$ROOT/scripts" 2>/dev/null || true

# ---------- 6. 启动工作台 ----------
echo ""
echo "🚀 正在启动本地网页工作台..."
echo "   启动后浏览器会自动打开 http://127.0.0.1:8686"
echo "   如果没自动打开，请手动复制上面地址到浏览器。"
echo ""
echo "💡 使用提示："
echo "   · 招聘平台需要你在浏览器里手动登录（脚本不会替你登录）"
echo "   · API Key 请在网页面板的「配置」里填写，只保存在本地"
echo "   · 关闭本终端窗口不会停止服务；如需停止可在面板操作或结束进程"
echo "============================================================"
echo ""

# 用 dedicated Chrome + 工作台一起启动（复用已有的成熟启动器）
if [ -f "$ROOT/scripts/macos/start_bosshunter.sh" ]; then
  exec bash "$ROOT/scripts/macos/start_bosshunter.sh"
else
  # 兜底：直接启动网页服务
  exec "$ROOT/.venv/bin/bosshunter" web
fi
