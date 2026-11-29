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

# Windows 注册表常把 .js 标成 text/plain。ES Module 遇到非 JavaScript MIME 会拒绝执行，页面只剩空的 #app。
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


def _spawn_detached(argv: list[str], cwd: Path, out_log: Path, err_log: Path) -> None:
    """拉起数据库进程，不注册为开机启动项。"""
    out_log.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": open(out_log, "ab"),
        "stderr": open(err_log, "ab"),
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(argv, **kwargs)


def _wait_port(host: str, port: int, name: str, err_log: Path, timeout: int = 90) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(host, port):
            print(f"[run_server] {name} 已就绪：{host}:{port}")
            return
        time.sleep(1)
    print(f"[run_server] {name} 未能在 {timeout} 秒内就绪，请查看 {err_log}", file=sys.stderr)
    sys.exit(1)


def _ensure_local_service(name: str, host: str, port: int, exe: Path, argv: list[str], cwd: Path, log_stem: str) -> None:
    """端口未监听时启动捆绑的数据库。已在监听或指向远程主机时不处理。"""
    if not _is_local_host(host):
        print(f"[run_server] {name} 主机为 {host}，跳过本地拉起")
        return
    probe = "127.0.0.1" if host.strip().lower() == "localhost" else host
    if _port_open(probe, port):
        print(f"[run_server] {name} 已在 {probe}:{port} 监听")
        return
    if not exe.is_file():
        print(f"[run_server] 未找到捆绑的 {name}：{exe}", file=sys.stderr)
        sys.exit(1)
    cwd.mkdir(parents=True, exist_ok=True)
    log_dir = PROJECT_ROOT / "logs"
    err_log = log_dir / f"{log_stem}.err.log"
    print(f"[run_server] 正在启动 {name}：{exe}")
    _spawn_detached(argv, cwd, log_dir / f"{log_stem}.out.log", err_log)
    _wait_port(probe, port, name, err_log)


def ensure_local_datastores() -> None:
    """启动网站前拉起本机 MongoDB / Redis。不是开机自启，只在本次启动入口里执行。"""
    mongo_exe = PROJECT_ROOT / "runtime" / "mongodb" / "bin" / ("mongod.exe" if os.name == "nt" else "mongod")
    mongo_data = PROJECT_ROOT / "data" / "mongodb"
    _ensure_local_service(
        "MongoDB",
        settings.MONGODB_HOST,
        int(settings.MONGODB_PORT),
        mongo_exe,
        [str(mongo_exe), "--dbpath", str(mongo_data), "--port", str(settings.MONGODB_PORT), "--bind_ip", "127.0.0.1"],
        mongo_data,
        "mongod",
    )
    redis_exe = PROJECT_ROOT / "runtime" / "redis" / ("redis-server.exe" if os.name == "nt" else "redis-server")
    redis_data = PROJECT_ROOT / "data" / "redis"
    _ensure_local_service(
        "Redis",
        settings.REDIS_HOST,
        int(settings.REDIS_PORT),
        redis_exe,
        [
            str(redis_exe),
            "--port", str(settings.REDIS_PORT),
            "--bind", "127.0.0.1",
            "--save", "900", "1",
            "--appendonly", "no",
        ],
        redis_data,
        "redis",
    )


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