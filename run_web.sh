#!/bin/bash
# 一键启动本地工作台（需先完成安装，见 中文使用教程.md）。
# 用法：在仓库根目录执行  bash run_web.sh
cd "$(dirname "$0")" || exit 1
if [ -x "./.venv/bin/bosshunter" ]; then
  exec ./.venv/bin/bosshunter web
else
  exec bosshunter web
fi
