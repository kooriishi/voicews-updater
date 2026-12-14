#!/bin/bash
# voicews-updater 单个可执行文件构建脚本（版本 0.2.0）
#
# 用法：
#   bash packaging/build_executable.sh             # 自动选择构建方式
#   bash packaging/build_executable.sh --pyinstaller
#   bash packaging/build_executable.sh --zipapp
#
# 产物：dist/voicews-updater（单个可执行文件）
#   - PyInstaller onefile：真正的独立二进制，不依赖机器人上的 Python；
#     但二进制与构建机 glibc 绑定，机器人是 Ubuntu 22.04 时请在
#     Ubuntu 22.04 上构建（仓库的 GitHub Actions 正是这样做的），
#     在更新的系统上构建的二进制可能无法在 22.04 上运行。
#   - zipapp 回退：依赖机器人自带 python3（Ubuntu 22.04 为 3.10，
#     本项目代码保持 3.10 兼容），无需安装任何东西即可运行。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname -- "$SCRIPT_DIR")"
DIST_DIR="${PROJECT_DIR}/dist"
BUILD_DIR="${PROJECT_DIR}/build"
OUTPUT="${DIST_DIR}/voicews-updater"
MODE="auto"

err() {
    printf '错误：%s\n' "$*" >&2
}

case "${1-}" in
    "") ;;
    --pyinstaller) MODE="pyinstaller" ;;
    --zipapp) MODE="zipapp" ;;
    -h|--help)
        printf '用法：bash packaging/build_executable.sh [--pyinstaller|--zipapp]\n'
        exit 0
        ;;
    *)
        err "未知参数：$1"
        exit 1
        ;;
esac
if (( $# > 1 )); then
    err "参数过多"
    exit 1
fi

cd -- "$PROJECT_DIR"
mkdir -p -- "$DIST_DIR" "$BUILD_DIR"

have_pyinstaller() {
    command -v pyinstaller >/dev/null 2>&1 \
        || python3 -m PyInstaller --version >/dev/null 2>&1
}

build_pyinstaller() {
    local entry="${BUILD_DIR}/entrypoint.py"
    cat >"$entry" <<'EOF'
from voicews_updater.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
EOF
    printf '构建方式：PyInstaller onefile\n'
    python3 -m PyInstaller \
        --onefile \
        --name voicews-updater \
        --distpath "$DIST_DIR" \
        --workpath "${BUILD_DIR}/pyinstaller" \
        --specpath "$BUILD_DIR" \
        --add-data "${PROJECT_DIR}/packaging:packaging" \
        --paths "$PROJECT_DIR" \
        --noconfirm \
        "$entry"
    printf '注意：PyInstaller 二进制与构建机 glibc 绑定；'
    printf '给 Ubuntu 22.04 机器人用时请在 Ubuntu 22.04 上构建。\n'
}

build_zipapp() {
    local staging="${BUILD_DIR}/zipapp"
    printf '构建方式：Python zipapp（依赖机器人自带 python3）\n'
    rm -rf -- "$staging"
    mkdir -p -- "$staging"
    cp -R -- "${PROJECT_DIR}/voicews_updater" "$staging/"
    cp -R -- "${PROJECT_DIR}/packaging" "$staging/"
    find "$staging" -name '__pycache__' -type d -prune -exec rm -rf {} +
    find "$staging" -name '*.pyc' -delete
    cat >"${staging}/__main__.py" <<'EOF'
from voicews_updater.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
EOF
    rm -f -- "$OUTPUT"
    python3 -m zipapp "$staging" \
        --python "/usr/bin/env python3" \
        --output "$OUTPUT"
}

case "$MODE" in
    pyinstaller)
        if ! have_pyinstaller; then
            err "未找到 PyInstaller，请先 pip install pyinstaller，或改用 --zipapp"
            exit 1
        fi
        build_pyinstaller
        ;;
    zipapp)
        build_zipapp
        ;;
    auto)
        if have_pyinstaller; then
            build_pyinstaller
        else
            printf '未找到 PyInstaller，自动回退为 zipapp 构建。\n'
            build_zipapp
        fi
        ;;
esac

chmod +x -- "$OUTPUT"
printf '已生成单个可执行文件：%s（%s 字节）\n' \
    "$OUTPUT" "$(stat -c %s -- "$OUTPUT")"
printf '试运行：%s --help\n' "$OUTPUT"
printf '机器人安装：chmod +x voicews-updater && sudo ./voicews-updater --self-install\n'
