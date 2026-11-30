# macOS 便携包（社区版）构建与分发

> 状态：**社区版全流程已在 GitHub Actions 免费 runner 跑通**（CI 冒烟：启动 → HTTP 200 → 停止 → 端口释放全过），产物 363MB。Pro 版按 §6 复用。
> 更新：随每次踩坑持续补充「踩坑记录」一节。

## 1. 目标

给 Mac 用户提供与 Windows 绿色版同级的体验：**下载 → 解压 → 双击 → 浏览器自动打开，零命令行、零 Docker**。

v1 仅支持 **Apple Silicon（arm64）**；Intel Mac 继续使用 Docker 版镜像（python-build-standalone 近期 release 已不再提供 x86_64 darwin 资产，Intel 兼容列为后续事项）。

## 2. 产物结构

```
TradingAgents-CN-macOS-v<版本>-arm64/
├── 启动.command              # 双击：mongod → redis → 后端 → 打开浏览器
├── 停止.command              # 双击：优雅停止三服务
├── 使用说明.txt              # Gatekeeper 右键打开、端口、常见问题
├── BUILD_INFO                # 版本/构建信息
├── app/ core/ tradingagents/ # 源码（包根目录即项目根，run_server.py 按 PROJECT_ROOT 定位）
├── installer/run_server.py
├── frontend/dist/            # 构建好的前端静态文件
├── runtime/
│   ├── python/               # python-build-standalone 3.11 + 依赖 site-packages
│   ├── mongodb/bin/mongod    # MongoDB 官方 macOS tgz，只保留 mongod
│   └── redis/redis-server    # CI 上源码编译（redis-cli 一并保留用于停止）
├── data/
│   ├── mongodb/              # dbpath（重启自动恢复）
│   └── redis/                # 无持久化（--save "" --appendonly no）
├── .env                      # 构建期生成：固定端口 + 随机 JWT/CSRF/管理员密码
└── requirements.txt / VERSION / README.md / LICENSE / THIRD_PARTY_NOTICES.md
```

端口：**8002（主程序）/ 27019（MongoDB）/ 6381（Redis）**，与 Windows 绿色版一致，且避开 Mac 用户常见的 Homebrew 默认端口（27017/6379）。

## 3. 关键技术决策（踩坑预防）

### 3.1 内嵌 Python：python-build-standalone，不用 venv

- 官方 python.org 的 macOS 安装包不是 relocatable 的；python-build-standalone 的 `install_only` 资产设计为「解压即用、可整体移动」。
- **不要建 venv**：venv 的 `pyvenv.cfg` 里写死构建机绝对路径，用户移动文件夹后导入即坏。依赖直接装进 `runtime/python` 自身的 site-packages（等价于 Windows 嵌入式 Python 的做法）。
- 资产名形如 `cpython-3.11.18+20261124-aarch64-apple-darwin-install_only.tar.gz`（GNU 命名 aarch64 = arm64）；tag 每月滚动，**脚本动态从 release API 过滤**，不写死 URL。
- macOS `.so` 扩展（uvicorn 等）wheel 均含 arm64 macOS 构建，pip 直装无源码编译。

### 3.2 MongoDB：官方 tgz，砍到只剩 mongod

- 下载 `https://fastdl.mongodb.org/osx/mongodb-macos-arm64-7.0.14.tgz`（注意 `/osx/` 平台前缀，见踩坑 #4）。
- 不启用 `--auth`，`.env` 必须把 `MONGODB_CONNECTION_STRING` 覆盖为无凭据连接串（保留占位凭据 = 认证失败，install.sh 已踩过）。

### 3.3 Redis：CI 源码编译

- `download.redis.io/releases/redis-7.2.5.tar.gz`，macOS runner 自带 Xcode CLT，`make -j` 两三分钟。
- 不用 Homebrew：便携包不能依赖用户机器上的 brew。

### 3.4 启动脚本用 .command + --fork/--daemonize + pidfile

- 双击即 Terminal 执行；`mongod --fork --pidfile` 与 `redis-server --daemonize yes --pidfile` 保证双击后脚本立即返回、进程驻留。
- 停止脚本按 pidfile kill，再兜底端口占用校验。
- `TRADINGAGENTS_NO_BROWSER=1` 支持无 GUI（CI 冒烟测试用）。

### 3.5 Gatekeeper

未经公证的 .command 与内嵌二进制带 quarantine 属性。**用户首次必须右键 → 打开**。已在「使用说明.txt」中置顶；后续如需免右键，需 Apple Developer 公证（$99/年），暂缓。

### 3.6 模拟 Pro 编译（--compile-sim）

Pro 版闭源分发的核心是把关键目录 Cython 编译成二进制扩展（Windows `.pyd` / macOS `.so`，见 Pro 仓 `scripts/deployment/compile_pro_complete.ps1`）。社区版 CI 没有这一步，但 Pro 复用打包管线时**编译产物能否正常启动**正是最大风险点。为此构建脚本提供 `--compile-sim <目录>`：对指定目录（如 `app/utils`）执行与 Pro 相同的 Cython 编译（`cython>=3` + 同款 compiler_directives，排除 `__init__.py`）→ 逐模块 import 验证 → 删源，再用同一个冒烟测试跑启动。**编译 → 删源 → 启动整条路径在免费 CI 上提前验证**，Pro 版发版时零试错成本。

## 4. 使用（构建机 / CI）

```bash
# 完整构建（macOS arm64）
bash scripts/macos/build_macos_package.sh
bash scripts/macos/build_macos_package.sh --version 3.0.1 --skip-frontend

# 冒烟测试（解压包目录传参，或自动找 release/ 下最新包）
bash scripts/macos/smoke_test.sh
```

GitHub Actions（开源仓免费额度）：`.github/workflows/macos-package.yml`，
`workflow_dispatch` 手动触发 → 前端构建 → 打包 → CI 内冒烟 → 上传 artifact（保留 14 天）。

## 5. 踩坑记录（持续补充）

| # | 问题 | 解决 |
|---|------|------|
| 1 | 脚本从 python-build-standalone release API 过滤资产时写死 `-arm64-`，但资产名实际是 `-aarch64-`（aarch64 = arm64 的 GNU 命名），grep 无匹配 → `set -euo pipefail` 下静默退出，无报错信息 | 模式改为 `(aarch64\|x86_64)`；资产解析管道末尾加 `\|\| true`，并在失败时输出明确报错 |
| 2 | GitHub 要求：workflow_dispatch 触发非默认分支时，workflow 文件必须**同时存在于默认分支**（main）才能注册 | workflow 文件同步一份到 main（内容不变，dispatch 时 `--ref community` 检出 community 分支） |
| 3 | PBS `install_only` tarball 解压出的顶层目录就叫 `python`，脚本里 `mv runtime/python* runtime/python` 会把目录移进自己 → "Invalid argument" | 一律先解压到临时目录再 `mv`，避免 glob 匹配到目标自身 |
| 4 | MongoDB 官方下载 URL 平台段不同：macOS 带 **`/osx/`** 前缀（`fastdl.mongodb.org/osx/mongodb-macos-arm64-7.0.14.tgz`），写成 `fastdl.mongodb.org/mongodb-macos-...` 会 ~3 秒快速 404，三次重试全挂 | 参照 install.sh 的 `DL_OS` 写法：linux → `/linux/`，darwin → `/osx/`；GitHub 侧 fail() 会打印重试日志，直接看 URL 即可定位 |
| 5 | CI runner 默认 **C locale**，bash 会把 `$VAR` 后紧邻的全角字符（如 `$SIZE）` 里的 `）`）的 UTF-8 字节并入变量名 → `SIZE\ufffd: unbound variable`，报错行号还带偏移 | ①所有紧邻全角字符的展开加花括号 `${VAR}`；②脚本头 `export LC_ALL=en_US.UTF-8` 双保险。规律：**中文文案里嵌变量，一律写花括号** |
| 6 | Redis 7.2.5 macOS runner 源码编译 ~41s（Xcode CLT 自带 clang），`make` 输出重定向到日志文件，失败时 tail 40 行 | 编译类步骤务必留日志文件，别吞到 /dev/null——CI 排错只能看文本 |
| 7 | macOS runner 默认 bash 是 **3.2**（系统自带）：不支持负数数组下标（`${arr[-1]}` → "bad array subscript"）、不支持 `mapfile`/关联数组等 | 数组取末尾用 `${arr[${#arr[@]}-1]}`；或脚本头 `brew install bash` 换新 bash。Pro 复用时同样注意 |
| 8 | Cython 生成的 setup.py 若用 `sys.argv[1:]` 传模块清单，`python setup.py build_ext --inplace` 会把 `build_ext` 当成模块名 → `ValueError: 'build_ext.py' doesn't match any files` | 模块清单直接写进生成的 setup.py（Python 字面量），不经过 argv 传递 |
| 9 | 模块清单字面量生成时若用 `paste -sd, -` 拼接，整串会变成**一个**字符串塞进 `Extension(src=[整串])` → `ValueError: 'a,b,c.py' doesn't match any files` | 用 `printf '"%s",\n' "${MODS[@]}"` 逐行输出字面量再嵌入 heredoc |
| 10 | macOS bash 3.2 中 `${mod//./\/}`（点→斜杠替换）会把替换串里的 `\/` 带出**字面反斜杠**，产出 `app\/utils\/x` 路径 → 文件明明存在却全部报「缺.so」（诊断 find 却能找到，症状极具迷惑性） | 斜杠路径直接从 `find` 结果收集（`MODPATHS`），只在需要点分模块名时用 `tr '/' '.'` 转换；不要在 bash 3.2 上做路径字符串手术 |
| 11 | 后端主进程被 SIGTERM 后瞬间退出（`kill -0` 立即失败），但 8002 端口仍被占用：应用的 lifespan 启动时派生的**子进程继承了监听 socket fd**，主进程死了 socket 还在子进程手里 | stop.command 不能只信 pidfile：`lsof -ti tcp:$WEB_PORT -sTCP:LISTEN` 找出仍监听端口的全部 PID 兜底强杀 |
| 12 | artifact 大小风险（内嵌 Python+MongoDB+Redis+前端，估计 500MB-1GB） | **实测 363MB**，upload-artifact 无压力（上限 256MB 的是 Actions 缓存，artifact 上限大得多） |
| 13 | 全流程首次全绿耗时：前端构建 ~7min + 打包 ~6min + 编译模拟 ~1min + 冒烟 ~4min ≈ **18-20 分钟/次**（含下载与上传） | 后续构建因缓存与 runner 调度通常更快；社区版 CI 免费跑通即沉淀，Pro 复用零试错 |
| 14 | 本机直连 GitHub API 下载 363MB artifact 极慢/易断连（wsarecv connection reset） | 结构核验放 CI 内 `Assert package structure` 步骤完成（关键路径断言 + .so 清单 + 源码删净检查），不依赖本机下载 |
| 15 | 冒烟日志确认 socket 继承兜底真实生效：stop 时「端口 8002 仍被占用 (PID 13756)」→ lsof 强杀 → 全部停止 | 兜底不是理论防御，CI 里每次冒烟都会命中（后端子进程确实继承 socket） |
| 16 | WeasyPrint 在 macOS 包内检测失败（缺 libgobject）——**非致命**：属可选能力降级，与便携包无关（Windows 版同样降级） | 冒烟照常 HTTP 200；Excel/PDF 导出能力在无 GUI 依赖环境外的表现需真机验证 |

## 6. Pro 版复用指南

Pro 版为闭源分发，差异点：

1. **源码 → Cython 编译产物**：打包时把 `app/ core/ tradingagents/` 替换为编译后的 `.so`（Windows 便携版同款流程），或走我们既有的分发打包管线；其余结构不变。同步循环按目录递归复制，Pro 模块（`app/pro/`、`core/pro/`）天然包含，无需改脚本。
2. **runner 成本**：Pro 私有仓 Actions 按分钟计费且预算已 $0。**macOS runner 按 10× 倍率扣分钟数**（Linux 1×、Windows 2×、macOS 10×），私有仓免费额度 2000 分钟/月 ≈ 200 macOS 分钟 ≈ 13 次完整构建。策略（按优先级）：
   - 社区版把全流程跑通后，Pro 发版时用**本机 Mac 跑一次 `build_macos_package.sh`**（脚本自包含，零 CI 依赖），零分钟消耗；
   - 或临时充值跑一次 CI（单次约 15 分钟 × 10 = 150 分钟额度）。
   - 产物构建一次即可长期分发，构建耗时不再是每次发版的固定成本。
3. **闭源依赖**：Pro 版 `core/pro/*` 整包剔除逻辑在同步源码时按既有规则处理（社区版无此目录，天然规避）。
4. **workflow 触发**：Pro 仓 workflow 文件放默认分支（`main`/`pro-main` 对应的远程默认分支）注册 dispatch，构建分支再 checkout；`GITHUB_TOKEN` 权限 `contents: read` 即够。
5. **文档**：Pro 仓库 `docs/03-development/deployment/` 下维护镜像文档，引用本文件 + Pro 专有差异。
