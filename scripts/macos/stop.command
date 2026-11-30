#!/bin/bash
# ============================================================================
# TradingAgents-CN macOS 便携包 - 停止脚本（双击运行）
# ============================================================================
# 停止顺序：后端 → Redis → MongoDB（优雅关闭）
# ============================================================================
set -u

DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME="$DIR/runtime"
LOGS="$RUNTIME/logs"
REDIS_CLI="$RUNTIME/redis/redis-cli"
MONGO_PORT=27019
REDIS_PORT=6381
WEB_PORT=8002

say() { echo "[停止] $*"; }
port_in_use() { nc -z 127.0.0.1 "$1" >/dev/null 2>&1; }

# ---- 1. 后端 ----
SERVER_PID="$(cat "$RUNTIME/server.pid" 2>/dev/null || true)"
if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    say "停止后端 (PID $SERVER_PID)..."
    kill "$SERVER_PID" 2>/dev/null || true
    for _ in $(seq 1 30); do
        kill -0 "$SERVER_PID" 2>/dev/null || break
        sleep 1
    done
    kill -9 "$SERVER_PID" 2>/dev/null || true
    rm -f "$RUNTIME/server.pid"
fi

# ---- 2. Redis ----
if [[ -x "$REDIS_CLI" ]]; then
    say "停止 Redis..."
    "$REDIS_CLI" -p "$REDIS_PORT" shutdown nosave 2>/dev/null || true
fi
REDIS_PID="$(cat "$RUNTIME/redis.pid" 2>/dev/null || true)"
if [[ -n "$REDIS_PID" ]] && kill -0 "$REDIS_PID" 2>/dev/null; then
    kill "$REDIS_PID" 2>/dev/null || true
fi
rm -f "$RUNTIME/redis.pid"

# ---- 3. MongoDB ----
MONGO_PID="$(cat "$RUNTIME/mongod.pid" 2>/dev/null || true)"
if [[ -n "$MONGO_PID" ]] && kill -0 "$MONGO_PID" 2>/dev/null; then
    say "停止 MongoDB (PID ${MONGO_PID}，优雅关闭需数秒)..."
    kill "$MONGO_PID" 2>/dev/null || true
    for _ in $(seq 1 30); do
        kill -0 "$MONGO_PID" 2>/dev/null || break
        sleep 1
    done
    kill -9 "$MONGO_PID" 2>/dev/null || true
    rm -f "$RUNTIME/mongod.pid"
fi

# ---- 1b. 兜底：后端可能派生子进程继承监听 socket（主进程已死但端口仍占用）----
PORT_PIDS="$(lsof -ti tcp:"$WEB_PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [[ -n "$PORT_PIDS" ]]; then
    say "端口 $WEB_PORT 仍被占用 (PID $(echo "$PORT_PIDS" | tr '\n' ' '))，强制结束..."
    kill $PORT_PIDS 2>/dev/null || true
    sleep 2
    kill -9 $PORT_PIDS 2>/dev/null || true
fi

# ---- 校验 ----
sleep 1
LEFT=""
port_in_use "$WEB_PORT" && LEFT="$LEFT 后端:$WEB_PORT"
port_in_use "$REDIS_PORT" && LEFT="$LEFT Redis:$REDIS_PORT"
port_in_use "$MONGO_PORT" && LEFT="$LEFT MongoDB:$MONGO_PORT"

if [[ -z "$LEFT" ]]; then
    say "全部服务已停止（数据保留在 data/ 目录，下次启动自动恢复）"
else
    echo "[警告] 仍有服务占用端口:${LEFT}（可能由其他程序使用）" >&2
fi
