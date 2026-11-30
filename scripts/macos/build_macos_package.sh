#!/usr/bin/env bash
# ============================================================================
# build_macos_package.sh - macOS 便携包打包脚本（社区版）
# ============================================================================
# 在 macOS（Apple Silicon，arm64）上运行。产出：
#   release/TradingAgents-CN-macOS-v<版本>-arm64/
#     ├── 启动.command / 停止.command / 使用说明.txt
#     ├── app/ 核心源码（app core tradingagents config prompts installer）
#     ├── .env / requirements.txt / VERSION ...
#     ├── frontend/dist/        前端构建产物
#     ├── runtime/              python / mongodb / redis 内嵌运行时
#     └── data/                 mongodb dbpath + redis 数据目录
#   以及同目录下的 .tar.gz 压缩包
#
# 用法：
#   bash scripts/macos/build_macos_package.sh                  # 读 VERSION 文件
#   bash scripts/macos/build_macos_package.sh --version 3.0.1
#   bash scripts/macos/build_macos_package.sh --skip-frontend  # 复用已有前端产物
#
# 环境变量：
#   PIP_INDEX_URL  自定义 PyPI 镜像（可选）
#   PBS_TAG        python-build-standalone 发布 tag（默认 latest）
# ============================================================================
set -euo pipefail
export LC_ALL=en_US.UTF-8

VERSION=""
SKIP_FRONTEND=0
COMPILE_SIM_DIR=""
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MONGO_VERSION="7.0.14"
REDIS_VERSION="7.2.5"
MONGO_PORT=27019
REDIS_PORT=6381
WEB_PORT=8002
OUT_DIR="$ROOT/release"
PBS_TAG="${PBS_TAG:-latest}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) VERSION="$2"; shift 2;;
        --skip-frontend) SKIP_FRONTEND=1; shift;;
        --compile-sim) COMPILE_SIM_DIR="$2"; shift 2;;
        -h|--help) sed -n '2,22p' "$0"; exit 0;;
        *) echo "未知参数: $1" >&2; exit 1;;
    esac
done

[[ -z "$VERSION" ]] && VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION")"
PKG_NAME="TradingAgents-CN-macOS-v${VERSION#v}-arm64"
PKG_DIR="$OUT_DIR/$PKG_NAME"

step() { printf '\n==> %s\n' "$1"; }
ok()   { printf '  [OK] %s\n' "$1"; }
warn() { printf '  [警告] %s\n' "$1"; }
fail() { printf '  [失败] %s\n' "$1" >&2; exit 1; }

download() { # download <url> <dest>
    local url="$1" dest="$2" i
    for i in 1 2 3; do
        if curl -fsSL --retry 2 --max-time 600 "$url" -o "$dest"; then return 0; fi
        warn "下载失败（第 $i 次）: $url"
        sleep 3
    done
    fail "下载最终失败: $url"
}

# ---------------------------------------------------------------- 平台检查
OS="$(uname -s)"
ARCH="$(uname -m)"
[[ "$OS" == "Darwin" ]] || fail "本脚本仅支持 macOS（当前: ${OS}）"
[[ "$ARCH" == "arm64" ]] || fail "v1 仅支持 Apple Silicon（arm64）；Intel Mac 请使用 Docker 版镜像"

# ---------------------------------------------------------------- 1. 准备目录
step "[1/7] 准备打包目录"
rm -rf "$PKG_DIR"
mkdir -p "$PKG_DIR/runtime/mongodb/bin" "$PKG_DIR/runtime/redis" \
         "$PKG_DIR/data/mongodb" "$PKG_DIR/data/redis" "$PKG_DIR/data/uploads"
ok "目录结构就绪: $PKG_DIR"

# ---------------------------------------------------------------- 2. 同步源码
step "[2/7] 同步源码"
for d in app core tradingagents config prompts installer; do
    [[ -d "$ROOT/$d" ]] || { warn "缺少目录 ${d}（跳过）"; continue; }
    mkdir -p "$PKG_DIR/$d"
    ( cd "$ROOT/$d" && find . -name '__pycache__' -prune -o -name '*.pyc' -prune -o -type f -print0 \
        | tar --null -cf - . ) | tar -xf - -C "$PKG_DIR/$d"
done
for f in requirements.txt pyproject.toml .env.example VERSION README.md LICENSE THIRD_PARTY_NOTICES.md; do
    [[ -f "$ROOT/$f" ]] && cp "$ROOT/$f" "$PKG_DIR/$f"
done
ok "源码同步完成"

# ---------------------------------------------------------------- 3. 前端产物
step "[3/7] 前端构建产物"
if [[ "$SKIP_FRONTEND" -eq 1 ]]; then
    [[ -f "$ROOT/frontend/dist/index.html" ]] || fail "--skip-frontend 但 frontend/dist 不存在"
    cp -R "$ROOT/frontend/dist" "$PKG_DIR/frontend"
    ok "复用已有 frontend/dist"
else
    command -v node >/dev/null 2>&1 || fail "未找到 Node.js（需 >= 18 构建前端）"
    ( cd "$ROOT/frontend" && npm ci --no-audit --no-fund && npm run build ) || fail "前端构建失败"
    cp -R "$ROOT/frontend/dist" "$PKG_DIR/frontend"
    ok "前端构建并同步完成"
fi

# ---------------------------------------------------------------- 4. 内嵌 Python
step "[4/7] 内嵌 Python（python-build-standalone）"
PY_DIR="$PKG_DIR/runtime/python"
AUTH=(-H "Accept: application/vnd.github+json")
if [[ -n "${GITHUB_TOKEN:-}" ]]; then AUTH+=(-H "Authorization: Bearer $GITHUB_TOKEN"); fi
PY_URL="$(curl -fsSL "${AUTH[@]}" "https://api.github.com/repos/astral-sh/python-build-standalone/releases/$PBS_TAG" \
    | grep -oE '"browser_download_url": "[^"]*"' \
    | grep -E "cpython-3\.11\.[0-9]+%2B[0-9]+-(aarch64|x86_64)-apple-darwin-install_only\.tar\.gz" | head -1 \
    | sed 's/.*": "//; s/"$//' || true)"
[[ -n "$PY_URL" ]] || fail "未找到 python-build-standalone 的 arm64 install_only 资产（tag=${PBS_TAG}）"
TMPX="$(mktemp -d)"
download "$PY_URL" "$TMPX/python.tar.gz"
tar -xzf "$TMPX/python.tar.gz" -C "$TMPX"
mv "$TMPX/python" "$PY_DIR"
rm -rf "$TMPX"
PY="$PY_DIR/bin/python3"
[[ -x "$PY" ]] || fail "内嵌 Python 不可用: $PY"
"$PY" -V
ok "内嵌 Python 就绪: $("$PY" -V)"

step "[4.5/7] 安装 Python 依赖"
PIP_ARGS=(-m pip install --disable-pip-version-check --no-cache-dir -r "$PKG_DIR/requirements.txt")
[[ -n "${PIP_INDEX_URL:-}" ]] && PIP_ARGS+=(-i "$PIP_INDEX_URL")
( cd "$PKG_DIR" && "$PY" "${PIP_ARGS[@]}" ) || fail "依赖安装失败"
"$PY" -c "import fastapi, uvicorn, pymongo, redis" 2>/dev/null \
    && ok "关键依赖导入验证通过" \
    || fail "关键依赖导入失败（fastapi/uvicorn/pymongo/redis）"

# ---------------------------------------------------------------- 4.6 模拟 Pro 编译
if [[ -n "$COMPILE_SIM_DIR" ]]; then
    step "[4.6/7] 模拟 Pro Cython 编译（目录: ${COMPILE_SIM_DIR}）"
    bash "$SCRIPT_DIR/compile_sim.sh" "$PKG_DIR" "$COMPILE_SIM_DIR" "$PY" \
        || fail "模拟编译失败（真实 Pro 包会在此阻断，请检查 ${COMPILE_SIM_DIR}）"
fi

# ---------------------------------------------------------------- 5. MongoDB
step "[5/7] 内嵌 MongoDB $MONGO_VERSION"
MONGO_PKG="mongodb-macos-arm64-$MONGO_VERSION.tgz"
TMPX="$(mktemp -d)"
download "https://fastdl.mongodb.org/osx/$MONGO_PKG" "$TMPX/$MONGO_PKG"
tar -xzf "$TMPX/$MONGO_PKG" -C "$TMPX"
INNER="$(find "$TMPX" -mindepth 1 -maxdepth 1 -type d | head -1)"
cp "$INNER/bin/mongod" "$PKG_DIR/runtime/mongodb/bin/mongod"
chmod +x "$PKG_DIR/runtime/mongodb/bin/mongod"
rm -rf "$TMPX"
ok "mongod 就绪（仅保留 mongod 二进制）"

# ---------------------------------------------------------------- 6. Redis
step "[6/7] 源码编译 Redis $REDIS_VERSION"
TMPX="$(mktemp -d)"
download "https://download.redis.io/releases/redis-$REDIS_VERSION.tar.gz" "$TMPX/redis.tgz"
tar -xzf "$TMPX/redis.tgz" -C "$TMPX"
( cd "$TMPX/redis-$REDIS_VERSION" && make -j"$(sysctl -n hw.ncpu)" BUILD_TLS=no >"$TMPX/build.log" 2>&1 ) \
    || { tail -40 "$TMPX/build.log" >&2; fail "Redis 编译失败（完整日志: $TMPX/build.log）"; }
cp "$TMPX/redis-$REDIS_VERSION/src/redis-server" "$PKG_DIR/runtime/redis/redis-server"
cp "$TMPX/redis-$REDIS_VERSION/src/redis-cli" "$PKG_DIR/runtime/redis/redis-cli"
chmod +x "$PKG_DIR/runtime/redis/redis-server" "$PKG_DIR/runtime/redis/redis-cli"
rm -rf "$TMPX"
ok "redis-server/redis-cli 就绪"

# ---------------------------------------------------------------- 7. 配置与脚本
step "[7/7] 生成 .env 与启动脚本"
MONGO_PORT="$MONGO_PORT" REDIS_PORT="$REDIS_PORT" WEB_PORT="$WEB_PORT" \
"$PY" - "$ROOT/.env.example" "$PKG_DIR/.env" <<'PY'
import os, re, secrets, sys
src, dst = sys.argv[1], sys.argv[2]
overrides = {
    "MONGODB_HOST": "127.0.0.1",
    "MONGODB_PORT": os.environ["MONGO_PORT"],
    "MONGODB_USERNAME": "",
    "MONGODB_PASSWORD": "",
    # 本地 mongod 未启用认证，必须清掉 .env.example 里的占位凭据连接串（否则认证失败）
    "MONGODB_CONNECTION_STRING": "mongodb://127.0.0.1:%s/tradingagents" % os.environ["MONGO_PORT"],
    "REDIS_HOST": "127.0.0.1",
    "REDIS_PORT": os.environ["REDIS_PORT"],
    "REDIS_PASSWORD": "",
    "REDIS_DB": "0",
    "JWT_SECRET": secrets.token_hex(32),
    "CSRF_SECRET": secrets.token_hex(32),
    "ADMIN_DEFAULT_PASSWORD": "admin" + secrets.token_hex(4),
    "HOST": "127.0.0.1",
    "PORT": os.environ["WEB_PORT"],
    "DEBUG": "false",
}
seen, out = set(), []
with open(src, encoding="utf-8") as f:
    for line in f.read().splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=", line)
        if m and m.group(1) in overrides:
            out.append(f"{m.group(1)}={overrides[m.group(1)]}")
            seen.add(m.group(1))
        else:
            out.append(line)
for k, v in overrides.items():
    if k not in seen:
        out.append(f"{k}={v}")
with open(dst, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
PY
ok ".env 已生成（随机 JWT/CSRF 密钥与管理员密码）"

cp "$SCRIPT_DIR/start.command" "$PKG_DIR/启动.command"
cp "$SCRIPT_DIR/stop.command" "$PKG_DIR/停止.command"
cp "$SCRIPT_DIR/使用说明.txt" "$PKG_DIR/使用说明.txt"
chmod +x "$PKG_DIR/启动.command" "$PKG_DIR/停止.command"

GIT_SHA="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
cat > "$PKG_DIR/BUILD_INFO" <<EOF
名称: TradingAgents-CN macOS 便携包（社区版）
版本: $VERSION
架构: $ARCH
Python: $("$PY" -V 2>&1)
MongoDB: $MONGO_VERSION
Redis: $REDIS_VERSION
Git: $GIT_SHA
构建时间: $(date '+%Y-%m-%d %H:%M:%S %Z')
EOF

# ---------------------------------------------------------------- 打包
step "打包 tar.gz"
( cd "$OUT_DIR" && COPYFILE_DISABLE=1 tar -czf "$PKG_NAME.tar.gz" "$PKG_NAME" )
SIZE="$(du -sh "$OUT_DIR/$PKG_NAME.tar.gz" | cut -f1)"
ok "打包完成: release/$PKG_NAME.tar.gz（${SIZE}）"
echo ""
echo "管理员默认密码已写入包内 .env（ADMIN_DEFAULT_PASSWORD）。"
echo "下一步可运行冒烟测试: bash scripts/macos/smoke_test.sh \"$PKG_DIR\""
