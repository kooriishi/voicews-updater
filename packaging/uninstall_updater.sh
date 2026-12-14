#!/bin/bash
# voicews-updater 卸载脚本（版本 0.1.0）
#
# 用法：sudo bash packaging/uninstall_updater.sh [--purge-env]
#
# 删除：特权 helper、sudoers、桌面图标、/opt/robot/updater。
# 保留：/opt/robot/state（含 updater.env 与 robot.env）、
#       /opt/robot/backup 中的备份、语音系统本身、只读拉取密钥。
# 仅在显式传入 --purge-env 时才删除 updater.env。
set -euo pipefail

UPDATER_DIR=/opt/robot/updater
STATE_DIR=/opt/robot/state
ENV_DEST="${STATE_DIR}/updater.env"
HELPER_DEST=/usr/local/libexec/voicews-updater-apply
SUDOERS_DEST=/etc/sudoers.d/voicews-updater
ROBOT_USER="${VOICEWS_ROBOT_USER:-hoson}"

err() {
    printf '错误：%s\n' "$*" >&2
}

warn() {
    printf '警告：%s\n' "$*" >&2
}

usage() {
    cat >&2 <<'EOF'
用法：sudo bash uninstall_updater.sh [--purge-env]
  --purge-env  同时删除 /opt/robot/state/updater.env（默认保留）
EOF
}

main() {
    local purge_env=0
    local robot_home="" desktop_file

    case "${1-}" in
        "")
            ;;
        --purge-env)
            purge_env=1
            ;;
        -h|--help)
            usage
            return 0
            ;;
        *)
            err "未知参数：$1"
            usage
            return 1
            ;;
    esac
    if (( $# > 1 )); then
        err "参数过多"
        usage
        return 1
    fi

    if (( EUID != 0 )); then
        err "卸载需要 root 权限，请运行：sudo bash uninstall_updater.sh"
        return 1
    fi
    if [[ ! "$ROBOT_USER" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
        err "机器人用户名不合法：$ROBOT_USER"
        return 1
    fi

    # 特权 helper 与 sudoers（固定路径，只删文件本身）。
    rm -f -- "$HELPER_DEST"
    printf '已删除特权 helper：%s\n' "$HELPER_DEST"
    rm -f -- "$SUDOERS_DEST"
    printf '已删除 sudoers：%s\n' "$SUDOERS_DEST"

    # 桌面图标：按机器人用户主目录定位；用户不存在时警告并跳过。
    if id -- "$ROBOT_USER" >/dev/null 2>&1; then
        robot_home="$(getent passwd "$ROBOT_USER" | cut -d: -f6)"
    fi
    if [[ -n "$robot_home" && -d "$robot_home" ]]; then
        for desktop_file in \
            "${robot_home}/Desktop/voice-updater.desktop" \
            "${robot_home}/.local/share/applications/voice-updater.desktop"; do
            rm -f -- "$desktop_file"
            printf '已删除桌面图标：%s\n' "$desktop_file"
        done
    else
        warn "无法确定机器人用户 $ROBOT_USER 的主目录，桌面图标未清理，请手工检查"
    fi

    # 更新工具目录：若是符号链接只删链接，绝不跟随删除目标。
    if [[ -L "$UPDATER_DIR" ]]; then
        rm -f -- "$UPDATER_DIR"
        warn "$UPDATER_DIR 是符号链接，已只删除链接本身"
    elif [[ -d "$UPDATER_DIR" ]]; then
        rm -rf -- "$UPDATER_DIR"
        printf '已删除更新工具目录：%s\n' "$UPDATER_DIR"
    else
        printf '更新工具目录不存在，跳过：%s\n' "$UPDATER_DIR"
    fi

    if (( purge_env == 1 )); then
        rm -f -- "$ENV_DEST"
        printf '已删除配置：%s\n' "$ENV_DEST"
    else
        printf '保留配置：%s（如需删除请加 --purge-env）\n' "$ENV_DEST"
    fi

    printf '保留未动：%s（状态）、/opt/robot/backup（备份）、语音系统本身、只读拉取密钥\n' \
        "$STATE_DIR"
}

main "$@"
