#!/bin/bash
# ============================================================================
# TradingAgents-CN macOS 便携包 - 启动脚本（双击运行）
# ============================================================================
# 双击本文件（首次需右键 → 打开 以绕过 Gatekeeper）：
#   1. 启动内嵌 MongoDB (127.0.0.1:27019)
#   2. 启动内嵌 Redis    (127.0.0.1:6381)
#   3. 启动后端 + 前端   (http://localhost:8002)
#   4. 自动打开浏览器
# ============================================================================
set -u

DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME="$DIR/runtime"
DATA="$DIR/data"
LOGS="$RUNTIME/logs"
PY="$RUNTIME/python/bin/python3"
MONGOD="$RUNTIME/mongodb/bin/mongod"
REDIS="$RUNTIME/redis/redis-server"
MONGO_PORT=27019
REDIS_PORT=6381
WEB_PORT=8002

mkdir -p "$LOGS" "$DATA/mongodb" "$DATA/redis"

say() { echo "[启动] $*"; }
port_in_use() { nc -z 127.0.0.1 "$1" >/dev/null 2>&1; }

if [[ ! -x "$PY" ]]; then
    echo "[错误] 内嵌 Python 缺失: ${PY}（安装包可能不完整）" >&2
    exit 1
fi

# ---- 1. MongoDB ----
if port_in_use "$MONGO_PORT"; then
    say "MongoDB 端口 $MONGO_PORT 已被占用（可能已在运行，跳过启动）"
else
    say "启动 MongoDB (端口 $MONGO_PORT)..."
    "$MONGOD" --dbpath "$DATA/mongodb" --port "$MONGO_PORT" --bind_ip 127.0.0.1 \
        --pidfilepath "$RUNTIME/mongod.pid" --logpath "$LOGS/mongod.log" --fork || {
        echo "[错误] MongoDB 启动失败，日志: $LOGS/mongod.log" >&2
        tail -20 "$LOGS/mongod.log" >&2
        exit 1
    }
fi

# ---- 2. Redis ----
if port_in_use "$REDIS_PORT"; then
    say "Redis 端口 $REDIS_PORT 已被占用（可能已在运行，跳过启动）"
else
    say "启动 Redis (端口 $REDIS_PORT)..."
    "$REDIS" --port "$REDIS_PORT" --bind 127.0.0.1 --save "" --appendonly no \
        --pidfile "$RUNTIME/redis.pid" --daemonize yes \
        --logfile "$LOGS/redis.log" || {
        echo "[错误] Redis 启动失败，日志: $LOGS/redis.log" >&2
        tail -20 "$LOGS/redis.log" >&2
        exit 1
    }
fi

# ---- 3. 后端 + 前端 ----
if port_in_use "$WEB_PORT"; then
    say "服务端口 $WEB_PORT 已在监听（可能已在运行，跳过启动）"
else
    say "启动 TradingAgents-CN 服务 (端口 $WEB_PORT)..."
    ( cd "$DIR" && nohup "$PY" installer/run_server.py \
        > "$LOGS/server.out.log" 2> "$LOGS/server.err.log" &
      echo $! > "$RUNTIME/server.pid" )
fi

# ---- 4. 等待就绪 ----
say "等待服务就绪（最长 120 秒）..."
READY=0
for i in $(seq 1 120); do
    if curl -fsS -o /dev/null "http://127.0.0.1:$WEB_PORT/" 2>/dev/null; then
        READY=1
        break
    fi
    SERVER_PID="$(cat "$RUNTIME/server.pid" 2>/dev/null || true)"
    if [[ -n "$SERVER_PID" ]] && ! kill -0 "$SERVER_PID" 2>/dev/null; then
        # 后端进程已退出 → 启动失败
        echo "[错误] 服务启动失败，日志尾部:" >&2
        tail -30 "$LOGS/server.err.log" "$LOGS/server.out.log" 2>/dev/null >&2
        exit 1
    fi
    sleep 1
done

if [[ "$READY" -eq 1 ]]; then
    say "服务已就绪: http://localhost:$WEB_PORT"
else
    echo "[警告] 120 秒内未就绪，请查看日志: $LOGS/" >&2
fi

# ---- 5. 打开浏览器 ----
if [[ "${TRADINGAGENTS_NO_BROWSER:-0}" != "1" ]] && [[ "$READY" -eq 1 ]]; then
    open "http://localhost:$WEB_PORT" 2>/dev/null || true
fi

echo ""
echo "============================================================"
echo "  TradingAgents-CN 已启动"
echo "  访问地址:  http://localhost:$WEB_PORT"
echo "  停止服务:  双击同目录下的 停止.command"
echo "  运行日志:  $LOGS/"
echo "  数据目录:  $DATA/"
echo "============================================================"
