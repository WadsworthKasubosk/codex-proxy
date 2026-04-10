#!/usr/bin/env bash
# Codex → DeepSeek 代理启动脚本
# 用法: bash start.sh [port]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 读取 .env（如果存在）
if [ -f "$SCRIPT_DIR/.env" ]; then
  export $(grep -v '^#' "$SCRIPT_DIR/.env" | xargs)
fi

if [ -z "$DEEPSEEK_API_KEY" ]; then
  echo "错误: 未设置 DEEPSEEK_API_KEY"
  echo "  方式1: export DEEPSEEK_API_KEY=sk-xxx && bash start.sh"
  echo "  方式2: 在 codex-proxy/.env 写 DEEPSEEK_API_KEY=sk-xxx"
  exit 1
fi

PORT="${1:-${PROXY_PORT:-9090}}"
export PROXY_PORT="$PORT"

echo "启动代理 http://localhost:$PORT  model=${PROXY_MODEL:-deepseek-chat}"
cd "$SCRIPT_DIR"
python proxy.py
