"""单端口托管启动入口（一键安装脚本配套）

用途：
  一键安装版同时提供 Web 界面与 API。Pro 版由 nginx 反代前端静态文件，
  一键安装版不使用 nginx，因此在本入口中把 frontend/dist 挂载到同一个
  FastAPI 应用上（SPA 回退），用户只访问一个地址。

用法（在安装目录根目录执行，.env 已由安装脚本生成）：
    .venv/Scripts/python installer/run_server.py   # Windows
    .venv/bin/python installer/run_server.py       # Linux / macOS
"""

import mimetypes
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

# Windows 注册表常把 .js 标成 text/plain（IE 时代的遗留映射）。ES Module 遇到非 JavaScript
# MIME 类型会拒绝执行，页面只剩空的 #app（白屏）。这里强制覆盖为浏览器可接受的类型。
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")

# Windows 下 stdout/stderr 重定向到文件时默认 cp1252/locale 编码，中文与 emoji 输出会抛
# UnicodeEncodeError 导致启动失败，统一改为 UTF-8（errors=replace 兜底）
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 确保项目根目录在 sys.path（venv 可能不含项目根目录）
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import settings


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _is_local_host(host: str) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def _probe_host(host: str) -> str:
    return "127.0.0.1" if (host or "").strip().lower() in {"", "localhost"} else host.strip()


def _find_bundled_exe(patterns: list[str]) -> Path | None:
    """按候选模式在项目内查找捆绑的数据库可执行文件。

    vendors 下的版本目录不固定（如 mongodb-win32-x86_64-windows-8.0.13），
    因此优先用递归匹配，避免升级版本后路径失效。
    """
    for pattern in patterns:
        for candidate in PROJECT_ROOT.glob(pattern):
            if candidate.is_file():
                return candidate
    return None


def _spawn_detached(argv: list[str], cwd: Path, out_log: Path, err_log: Path) -> None:
    """拉起数据库进程，不注册为开机启动项。"""
    out_log.parent.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    # 子进程继承这两个文件句柄，父进程打开后即可交给 Popen
    with open(out_log, "ab") as out, open(err_log, "ab") as err:
        subprocess.Popen(argv, stdout=out, stderr=err, **kwargs)


def _wait_port(host: str, port: int, name: str, err_log: Path, timeout: int = 90) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(host, port):
            print(f"[run_server] {name} 已就绪：{host}:{port}")
            return
        time.sleep(1)
    print(f"[run_server] {name} 未能在 {timeout} 秒内就绪，请查看 {err_log}", file=sys.stderr)
    sys.exit(1)


def _start_mongodb_if_needed() -> None:
    """端口未监听时拉起捆绑的 MongoDB。已在监听或指向远程主机时不处理。"""
    if not _is_local_host(settings.MONGODB_HOST):
        print(f"[run_server] MongoDB 主机为 {settings.MONGODB_HOST}，跳过本地拉起")
        return
    host = _probe_host(settings.MONGODB_HOST)
    port = int(settings.MONGODB_PORT)
    if _port_open(host, port):
        print(f"[run_server] MongoDB 已在 {host}:{port} 监听")
        return

    exe = _find_bundled_exe(
        [
            "runtime/mongodb/bin/mongod.exe",
            "runtime/mongodb/bin/mongod",
            "vendors/mongodb/**/bin/mongod.exe",
            "vendors/mongodb/**/mongod",
        ]
    )
    if not exe:
        print(
            "[run_server] 未找到捆绑的 MongoDB 可执行文件，且本机 "
            f"{host}:{port} 未监听，请检查安装是否完整",
            file=sys.stderr,
        )
        sys.exit(1)

    dbpath = PROJECT_ROOT / "data" / "mongodb" / "db"
    argv = [str(exe), "--dbpath", str(dbpath), "--bind_ip", "127.0.0.1", "--port", str(port)]
    if settings.MONGODB_USERNAME and settings.MONGODB_PASSWORD:
        # 与安装脚本保持一致：已初始化账号的库需要开启鉴权
        argv.append("--auth")

    err_log = PROJECT_ROOT / "logs" / "mongod.err.log"
    print(f"[run_server] 正在启动 MongoDB：{exe}")
    _spawn_detached(argv, PROJECT_ROOT, PROJECT_ROOT / "logs" / "mongod.out.log", err_log)
    _wait_port(host, port, "MongoDB", err_log)


def _start_redis_if_needed() -> None:
    """端口未监听时拉起捆绑的 Redis。已在监听或指向远程主机时不处理。"""
    if not _is_local_host(settings.REDIS_HOST):
        print(f"[run_server] Redis 主机为 {settings.REDIS_HOST}，跳过本地拉起")
        return
    host = _probe_host(settings.REDIS_HOST)
    port = int(settings.REDIS_PORT)
    if _port_open(host, port):
        print(f"[run_server] Redis 已在 {host}:{port} 监听")
        return

    exe = _find_bundled_exe(
        [
            "runtime/redis/redis-server.exe",
            "runtime/redis/redis-server",
            "vendors/redis/**/redis-server.exe",
            "vendors/redis/**/redis-server",
        ]
    )
    if not exe:
        print(
            "[run_server] 未找到捆绑的 Redis 可执行文件，且本机 "
            f"{host}:{port} 未监听，请检查安装是否完整",
            file=sys.stderr,
        )
        sys.exit(1)

    data_dir = PROJECT_ROOT / "data" / "redis" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    conf_path = PROJECT_ROOT / "runtime" / "redis.conf"
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    # Windows 版 Redis（msys2）要求目录使用正斜杠；配置需 UTF-8 无 BOM
    conf_lines = [
        "bind 127.0.0.1",
        f"port {port}",
        f"dir {data_dir.as_posix()}",
        "appendonly yes",
        "save 900 1",
        "save 300 10",
        "save 60 10000",
    ]
    if settings.REDIS_PASSWORD:
        conf_lines.append(f"requirepass {settings.REDIS_PASSWORD}")
    conf_path.write_text("\n".join(conf_lines), encoding="utf-8")

    err_log = PROJECT_ROOT / "logs" / "redis.err.log"
    print(f"[run_server] 正在启动 Redis：{exe}")
    _spawn_detached(
        [str(exe), conf_path.as_posix()],
        PROJECT_ROOT,
        PROJECT_ROOT / "logs" / "redis.out.log",
        err_log,
    )
    _wait_port(host, port, "Redis", err_log)


def ensure_local_datastores() -> None:
    """启动网站前拉起本机 MongoDB / Redis。

    不是开机自启：只在执行本启动入口、且对应端口尚未监听时拉起一次，
    端口就绪后再加载应用，避免重启电脑后数据库没跑导致初始化失败。
    """
    _start_mongodb_if_needed()
    _start_redis_if_needed()


ensure_local_datastores()

from app.main import app  # 数据库就绪后再加载应用，避免启动阶段连不上 MongoDB

from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

DIST_DIR = PROJECT_ROOT / "frontend" / "dist"
INDEX_HTML = DIST_DIR / "index.html"

# 不应被 SPA 兜底接管的路径前缀（这些路由已在 app.main 注册，兜底路由最后注册不会抢到它们）
_NON_SPA_PREFIXES = ("api", "health", "healthz", "readyz", "docs", "redoc", "openapi.json", "ws")

_static_mounts_done = False


def mount_frontend() -> None:
    """把 frontend/dist 挂载为静态资源（幂等）"""
    global _static_mounts_done
    if _static_mounts_done:
        return
    if not DIST_DIR.is_dir():
        print(f"[run_server] 警告：未找到前端构建产物 {DIST_DIR}，本次仅提供 API 服务", file=sys.stderr)
        return
    assets_dir = DIST_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
    # app.main 的根路由（返回 API 信息 JSON）与单端口托管冲突：单端口模式下 / 由前端 SPA 接管
    # （Pro 版走 nginx 反代，不经过本入口，不受影响）
    app.router.routes = [
        r
        for r in app.router.routes
        if not (getattr(r, "path", None) == "/" and getattr(r, "methods", None) == {"GET"})
    ]
    print(f"[run_server] 前端静态资源已挂载：{DIST_DIR}")
    _static_mounts_done = True


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    """SPA 兜底：已存在的静态文件直接返回，其余返回 index.html"""
    if full_path.split("/", 1)[0] in _NON_SPA_PREFIXES:
        return JSONResponse({"success": False, "message": "Not Found"}, status_code=404)
    candidate = (DIST_DIR / full_path).resolve()
    # 防路径穿越
    try:
        candidate.relative_to(DIST_DIR.resolve())
    except ValueError:
        candidate = INDEX_HTML
    if candidate.is_file():
        return FileResponse(candidate)
    if INDEX_HTML.is_file():
        return FileResponse(INDEX_HTML)
    return JSONResponse({"success": False, "message": "Not Found"}, status_code=404)


def main() -> None:
    mount_frontend()
    import uvicorn

    print(f"[run_server] 访问地址：http://{settings.HOST}:{settings.PORT}")
    uvicorn.run(app, host=settings.HOST, port=settings.PORT)


if __name__ == "__main__":
    main()
