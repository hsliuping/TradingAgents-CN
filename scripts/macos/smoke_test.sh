#!/usr/bin/env bash
# ============================================================================
# smoke_test.sh - macOS 便携包冒烟测试（无 GUI，CI 可用）
# ============================================================================
# 用法: bash scripts/macos/smoke_test.sh [PKG_DIR]
# 流程: 启动 → 探活(HTTP 200) → 停止 → 端口校验
# 环境变量 TRADINGAGENTS_NO_BROWSER=1 跳过打开浏览器
# ============================================================================
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ARG="${1:-}"
if [[ -z "$ARG" ]]; then
    PKG_DIR="$(ls -d "$ROOT"/release/TradingAgents-CN-macOS-v*-arm64 2>/dev/null | head -1 || true)"
else
    PKG_DIR="$ARG"
fi
PKG_DIR="$(cd "$PKG_DIR" 2>/dev/null && pwd || true)"
[[ -n "$PKG_DIR" ]] || { echo "用法: bash scripts/macos/smoke_test.sh [解压后的包目录]" >&2; exit 1; }
[[ -x "$PKG_DIR/启动.command" ]] || { echo "未找到 启动.command: $PKG_DIR" >&2; exit 1; }

MONGO_PORT=27019
REDIS_PORT=6381
WEB_PORT=8002

say() { echo "[冒烟] $*"; }
port_in_use() { nc -z 127.0.0.1 "$1" >/dev/null 2>&1; }

say "启动: $PKG_DIR"
TRADINGAGENTS_NO_BROWSER=1 bash "$PKG_DIR/启动.command" || { echo "[冒烟] 启动失败" >&2; exit 1; }

say "探活 http://127.0.0.1:$WEB_PORT ..."
READY=0
for i in $(seq 1 120); do
    CODE="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$WEB_PORT/" 2>/dev/null || echo 000)"
    [[ "$CODE" == "200" ]] && { READY=1; break; }
    sleep 1
done
[[ "$READY" -eq 1 ]] || { echo "[冒烟] 探活失败（最后 HTTP 状态: ${CODE}）" >&2; exit 1; }
say "HTTP 200 通过"

say "停止服务..."
bash "$PKG_DIR/停止.command" || true

sleep 2
LEFT=""
port_in_use "$WEB_PORT" && LEFT="$LEFT 后端:$WEB_PORT"
port_in_use "$REDIS_PORT" && LEFT="$LEFT Redis:$REDIS_PORT"
port_in_use "$MONGO_PORT" && LEFT="$LEFT MongoDB:$MONGO_PORT"
[[ -n "$LEFT" ]] && { echo "[冒烟] 停止后端口仍被占用:${LEFT}" >&2; exit 1; }

say "全部通过：启动 / 探活 / 停止 / 端口释放"
