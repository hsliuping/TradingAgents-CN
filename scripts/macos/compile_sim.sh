#!/usr/bin/env bash
# ============================================================================
# compile_sim.sh - 模拟 Pro 版 Cython 编译步骤（社区版验证用）
# ============================================================================
# Pro 版发版时会把核心目录编译成二进制扩展（Windows 下 .pyd / macOS 下 .so），
# 本脚本在社区版包里对指定目录做同样的 Cython 编译并删源，用于在免费 CI 上
# 提前验证「编译 → 删源 → 启动」整条路径，让 Pro 版复用时零风险。
#
# 用法: compile_sim.sh <包目录> <相对目录> <python 可执行文件>
# 行为: pip 装 cython/setuptools → setup.py cythonize 编译（.so 落源旁）→
#       逐模块 import 验证 → 删除对应 .py 源文件与中间产物
# ============================================================================
set -euo pipefail

PKG_DIR="$1"
TARGET="$2"
PY="$3"

[[ -d "$PKG_DIR/$TARGET" ]] || { echo "[编译模拟] 目录不存在: $PKG_DIR/$TARGET" >&2; exit 1; }

step() { printf '\n  ==> %s\n' "$1"; }
ok()   { printf '  [OK] %s\n' "$1"; }

# ---- 1. 编译工具 ----
step "安装 cython / setuptools（装入内嵌 Python）"
"$PY" -m pip install --disable-pip-version-check --no-cache-dir \
    "cython>=3.0,<4" "setuptools>=68" | tail -1

# ---- 2. 收集模块清单（排除 __init__.py，与 Pro 约定一致）----
# 注意：macOS bash 3.2 的 ${mod//./\/} 替换会带出字面反斜杠，
# 所以斜杠路径直接从 find 结果收集，不再做字符串转换
cd "$PKG_DIR"
MODS=(); MODPATHS=()
while IFS= read -r f; do
    MODPATH="${f%.py}"
    MODPATHS+=("$MODPATH")
    MODS+=("$(printf '%s' "$MODPATH" | tr '/' '.')")
done < <(find "$TARGET" -name '*.py' ! -name '__init__.py' | sort)
[[ ${#MODS[@]} -gt 0 ]] || { echo "[编译模拟] 目录下无 .py 模块: $TARGET" >&2; exit 1; }
ok "待编译模块 ${#MODS[@]} 个: ${MODS[0]} ... ${MODS[${#MODS[@]}-1]}"

# ---- 3. 生成 setup.py 并编译（编译指令与 Pro compile_pro_complete.ps1 一致）----
step "Cython 编译（.so 就地生成）"
SETUP_PY="setup_cython_sim.py"
# 模块清单直接写入 setup.py（不能靠 sys.argv 传，否则 build_ext 会被当成模块名）
MODS_LITERAL="$(printf '"%s",\n' "${MODS[@]}")"
cat > "$SETUP_PY" <<EOF
from setuptools import setup, Extension
from Cython.Build import cythonize

DIRECTIVES = {
    "language_level": "3",
    "annotation_typing": False,
    "embedsignature": False,
    "boundscheck": False,
    "wraparound": False,
}

MODULES = [$MODS_LITERAL]

extensions = [
    Extension(mod, [mod.replace(".", "/") + ".py"],
              extra_compile_args=["-O2"])
    for mod in MODULES
]

setup(
    name="tradingagents-cython-sim",
    ext_modules=cythonize(extensions, compiler_directives=DIRECTIVES),
)
EOF
"$PY" "$SETUP_PY" build_ext --inplace 2>&1 | tail -30 || {
    echo "[编译模拟] Cython 编译失败（模块清单: ${MODS[*]}）" >&2; exit 1;
}

# ---- 3.5 诊断：定位 .so 实际落点 ----
step "诊断：.so 落点"
SO_HITS="$(find "$PKG_DIR" -name '*.so' -not -path '*/runtime/*' 2>/dev/null)"
printf '  %s\n' "${SO_HITS:-（未找到任何 .so）}"

# ---- 4. 断言产物存在 + 逐模块 import 验证 + 删源 ----
FAILED=()
i=0
while [[ $i -lt ${#MODS[@]} ]]; do
    mod="${MODS[$i]}"
    base="$PKG_DIR/${MODPATHS[$i]}"
    ls "$base"*.so >/dev/null 2>&1 || { FAILED+=("$mod(缺.so)"); i=$((i+1)); continue; }
    ( cd "$PKG_DIR" && "$PY" -c "import $mod" ) || { FAILED+=("$mod(import失败)"); i=$((i+1)); continue; }
    i=$((i+1))
done
[[ ${#FAILED[@]} -eq 0 ]] || { echo "[编译模拟] 验证失败: ${FAILED[*]}" >&2; exit 1; }

for rel in "${MODPATHS[@]}"; do
    rm -f "$PKG_DIR/$rel.py"                  # 删源（模拟闭源分发）
    rm -f "$PKG_DIR/$rel.c"                   # 删中间产物
done
rm -f "$SETUP_PY"
rm -rf build
ok "编译+验证通过，源码已删除（${#MODS[@]} 个 .so）"
