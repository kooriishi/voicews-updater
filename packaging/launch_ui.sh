#!/bin/bash
# 语音系统更新本地 Web UI 启动脚本（版本 0.2.0）
#
# 以普通用户（机器人用户）运行：若 127.0.0.1:8765 已有服务响应，
# 直接打开浏览器复用现有服务；否则在后台启动服务，等待端口可用后
# 再打开浏览器。桌面图标通过 /bin/bash 调用本脚本，因此即使通过
# snapshot 方式分发丢失了执行位也能启动。
set -euo pipefail

UPDATER_DIR=/opt/robot/updater
EXECUTABLE="${UPDATER_DIR}/voicews-updater"
CONFIG_FILE=/opt/robot/state/updater.env
UI_URL=http://127.0.0.1:8765
STATUS_URL=http://127.0.0.1:8765/api/status
LOG_DIR="${HOME}/.cache/voicews-updater"
LOG_FILE="${LOG_DIR}/launch.log"

err() {
    printf '错误：%s\n' "$*" >&2
}

# 探测状态接口（不依赖 curl）。收到任意 HTTP 响应（含错误状态码）
# 都说明已有服务在监听。没有 python3 时退回 bash 的 /dev/tcp。
service_responding() {
    if ! command -v python3 >/dev/null 2>&1; then
        (exec 3<>/dev/tcp/127.0.0.1/8765) 2>/dev/null
        return $?
    fi
    python3 -c '
import sys
import urllib.error
import urllib.request

try:
    with urllib.request.urlopen(sys.argv[1], timeout=1) as resp:
        sys.exit(0 if resp.status < 500 else 1)
except urllib.error.HTTPError:
    sys.exit(0)
except Exception:
    sys.exit(1)
' "$STATUS_URL" >/dev/null 2>&1
}

open_browser() {
    local browser
    for browser in google-chrome chromium chromium-browser; do
        if command -v "$browser" >/dev/null 2>&1; then
            "$browser" --app="$UI_URL" >/dev/null 2>&1 &
            return 0
        fi
    done
    if command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$UI_URL" >/dev/null 2>&1 &
        return 0
    fi
    err "未找到可用的浏览器，请手工打开 $UI_URL"
    return 1
}

main() {
    local attempt

    if (( EUID == 0 )); then
        err "请以普通用户运行，不要以 root 启动更新界面"
        return 1
    fi
    if [[ ! -x "$EXECUTABLE" ]] && ! command -v python3 >/dev/null 2>&1; then
        err "未找到可执行文件 $EXECUTABLE，也没有 python3，无法启动更新界面"
        return 1
    fi

    if service_responding; then
        open_browser
        return 0
    fi

    if [[ ! -d "$UPDATER_DIR" ]]; then
        err "更新工具目录不存在：$UPDATER_DIR（请先运行安装脚本）"
        return 1
    fi
    if [[ ! -f "$CONFIG_FILE" ]]; then
        err "配置文件不存在：$CONFIG_FILE（请先运行安装脚本并填写配置）"
        return 1
    fi

    mkdir -p -- "$LOG_DIR"
    if [[ -x "$EXECUTABLE" ]]; then
        # 单个可执行文件形态（PyInstaller 二进制或 zipapp）。
        nohup "$EXECUTABLE" serve \
            --config "$CONFIG_FILE" >>"$LOG_FILE" 2>&1 &
    else
        (
            cd -- "$UPDATER_DIR"
            PYTHONPATH="$UPDATER_DIR" nohup python3 -m voicews_updater serve \
                --config "$CONFIG_FILE" >>"$LOG_FILE" 2>&1 &
        )
    fi

    # 最多等待约 10 秒（20 次 × 0.5 秒）。
    for (( attempt = 1; attempt <= 20; attempt++ )); do
        if service_responding; then
            open_browser
            return 0
        fi
        sleep 0.5
    done

    err "更新服务在 10 秒内未就绪，请查看日志：$LOG_FILE"
    if command -v notify-send >/dev/null 2>&1; then
        notify-send "语音系统更新" "更新服务启动失败，请查看日志：$LOG_FILE" || true
    fi
    return 1
}

main "$@"
