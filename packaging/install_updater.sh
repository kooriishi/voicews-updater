#!/bin/bash
# voicews-updater 安装脚本（版本 0.2.0）
#
# 用法：sudo bash packaging/install_updater.sh [--executable <可执行文件路径>]
# 单个可执行文件自安装（sudo ./voicews-updater --self-install）时会以
# --executable 传入自身路径，本脚本把可执行文件装到
# /opt/robot/updater/voicews-updater；源码方式不带此参数，
# 启动脚本改用 python3 -m voicews_updater。
# 通过 /bin/bash 显式调用，因此即使分发时丢失了脚本执行位也能运行；
# 本脚本会给安装后的脚本补上执行位。
#
# 本脚本绝不覆盖：现有的 /opt/robot/state/robot.env、
# 现有的 /opt/robot/state/updater.env。
# 服务器密码在界面里连接时输入、不保存，本脚本不涉及任何密钥。
set -euo pipefail

UPDATER_DIR=/opt/robot/updater
STATE_DIR=/opt/robot/state
BACKUP_DIR=/opt/robot/backup
INSTALL_DIR=/opt/robot/current/voice_system
HELPER_DEST=/usr/local/libexec/voicews-updater-apply
SUDOERS_DEST=/etc/sudoers.d/voicews-updater
ENV_DEST="${STATE_DIR}/updater.env"
ROBOT_USER="${VOICEWS_ROBOT_USER:-hoson}"
EXECUTABLE_SRC=""

err() {
    printf '错误：%s\n' "$*" >&2
}

warn() {
    printf '警告：%s\n' "$*" >&2
}

parse_args() {
    while (( $# > 0 )); do
        case "$1" in
            --executable)
                if (( $# < 2 )); then
                    err "--executable 需要一个路径参数"
                    return 1
                fi
                EXECUTABLE_SRC="$2"
                shift 2
                ;;
            -h|--help)
                printf '用法：sudo bash install_updater.sh [--executable <路径>]\n'
                exit 0
                ;;
            *)
                err "未知参数：$1"
                return 1
                ;;
        esac
    done
}

main() {
    local script_dir project_dir packaging_dir
    local tmp_helper tmp_sudoers
    local user_exists=0 robot_home=""
    local profile_file profile_value candidate
    local desktop_dir dir required script

    parse_args "$@" || return 1

    if (( EUID != 0 )); then
        err "安装需要 root 权限，请运行：sudo bash install_updater.sh"
        return 1
    fi
    if [[ -n "$EXECUTABLE_SRC" && ! -f "$EXECUTABLE_SRC" ]]; then
        err "可执行文件不存在：$EXECUTABLE_SRC"
        return 1
    fi
    if [[ ! "$ROBOT_USER" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
        err "机器人用户名不合法：$ROBOT_USER"
        return 1
    fi

    script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
    if [[ -f "${script_dir}/voicews-updater-apply" \
          && ! -d "$(dirname -- "$script_dir")/voicews_updater" ]]; then
        # 单个可执行文件 --self-install 提取出的 packaging 目录。
        packaging_dir="$script_dir"
        project_dir="$script_dir"
    else
        project_dir="$(dirname -- "$script_dir")"
        packaging_dir="${project_dir}/packaging"
    fi

    for required in \
        "${packaging_dir}/voicews-updater-apply" \
        "${packaging_dir}/voicews-updater.sudoers" \
        "${packaging_dir}/voice-updater.desktop" \
        "${packaging_dir}/launch_ui.sh" \
        "${packaging_dir}/updater.env.example"; do
        if [[ ! -f "$required" ]]; then
            err "缺少打包文件：$required"
            return 1
        fi
    done

    if ! command -v rsync >/dev/null 2>&1; then
        err "未找到 rsync，请先安装 rsync 后再运行本脚本"
        return 1
    fi
    if ! command -v visudo >/dev/null 2>&1; then
        err "未找到 visudo，无法安全校验 sudoers，已中止"
        return 1
    fi

    if id -- "$ROBOT_USER" >/dev/null 2>&1; then
        user_exists=1
        robot_home="$(getent passwd "$ROBOT_USER" | cut -d: -f6)"
    else
        warn "机器人用户 $ROBOT_USER 不存在；目录属主与桌面图标将跳过，创建用户后请重跑本脚本"
    fi

    # 1. 把项目（源码方式）或 packaging 资源（可执行文件方式）复制到
    #    /opt/robot/updater。不带 --delete，避免误删运行期内容。
    mkdir -p -- "$UPDATER_DIR"
    if [[ "$project_dir" != "$UPDATER_DIR" && -d "${project_dir}/voicews_updater" ]]; then
        rsync -a \
            --exclude='__pycache__/' \
            --exclude='.git/' \
            --exclude='*.pyc' \
            --exclude='dist/' \
            --exclude='build/' \
            -- "${project_dir}/" "${UPDATER_DIR}/"
    else
        mkdir -p -- "${UPDATER_DIR}/packaging"
        rsync -a -- "${packaging_dir}/" "${UPDATER_DIR}/packaging/"
    fi
    if [[ -n "$EXECUTABLE_SRC" ]]; then
        install -m 0755 -- "$EXECUTABLE_SRC" "${UPDATER_DIR}/voicews-updater"
        printf '已安装单个可执行文件：%s\n' "${UPDATER_DIR}/voicews-updater"
    fi
    chmod 0755 -- "$UPDATER_DIR"
    chmod -R a+rX -- "$UPDATER_DIR"

    # 桌面图标的 Exec 指向 /opt/robot/updater/launch_ui.sh，
    # 因此把 packaging 中的启动脚本再复制一份到更新工具根目录。
    install -m 0755 -- "${packaging_dir}/launch_ui.sh" "${UPDATER_DIR}/launch_ui.sh"

    shopt -s nullglob
    for script in "${UPDATER_DIR}/packaging"/*.sh \
                  "${UPDATER_DIR}/packaging/voicews-updater-apply" \
                  "${UPDATER_DIR}/launch_ui.sh"; do
        if [[ -f "$script" ]]; then
            chmod +x -- "$script"
        fi
    done
    shopt -u nullglob

    # 2. 安装受限特权 helper（root:root 0755）。
    mkdir -p -- "$(dirname -- "$HELPER_DEST")"
    tmp_helper="$(mktemp)"
    # shellcheck disable=SC2064
    trap "rm -f -- '$tmp_helper'" EXIT
    sed "s/^ROBOT_USER=.*/ROBOT_USER=${ROBOT_USER}/" \
        "${packaging_dir}/voicews-updater-apply" >"$tmp_helper"
    install -o root -g root -m 0755 -- "$tmp_helper" "$HELPER_DEST"
    rm -f -- "$tmp_helper"
    trap - EXIT
    printf '已安装特权 helper：%s\n' "$HELPER_DEST"

    # 3. 安装 sudoers（0440），先校验临时文件，安装后再校验目标文件；
    #    校验失败则删除已安装文件并报错，绝不留下无效的 sudoers。
    tmp_sudoers="$(mktemp)"
    # shellcheck disable=SC2064
    trap "rm -f -- '$tmp_sudoers'" EXIT
    sed "s/^hoson /${ROBOT_USER} /" \
        "${packaging_dir}/voicews-updater.sudoers" >"$tmp_sudoers"
    if ! visudo -cf "$tmp_sudoers" >/dev/null; then
        err "sudoers 模板校验失败，未安装：$SUDOERS_DEST"
        rm -f -- "$tmp_sudoers"
        trap - EXIT
        return 1
    fi
    install -o root -g root -m 0440 -- "$tmp_sudoers" "$SUDOERS_DEST"
    rm -f -- "$tmp_sudoers"
    trap - EXIT
    if ! visudo -cf "$SUDOERS_DEST" >/dev/null; then
        rm -f -- "$SUDOERS_DEST"
        err "sudoers 安装后校验失败，已删除：$SUDOERS_DEST"
        return 1
    fi
    printf '已安装 sudoers：%s\n' "$SUDOERS_DEST"

    # 4. 创建状态与备份目录（0700，属主为机器人用户）。
    for dir in "$STATE_DIR" "$BACKUP_DIR"; do
        if [[ -L "$dir" ]]; then
            err "目录不得是符号链接：$dir"
            return 1
        fi
        mkdir -p -- "$dir"
        chmod 0700 -- "$dir"
        if (( user_exists == 1 )); then
            chown -- "${ROBOT_USER}:${ROBOT_USER}" "$dir"
        fi
    done
    printf '已准备目录：%s、%s\n' "$STATE_DIR" "$BACKUP_DIR"

    # 5. 生成 updater.env（已存在绝不覆盖；robot.env 永不触碰）。
    if [[ -e "$ENV_DEST" ]]; then
        printf '保留现有配置，未覆盖：%s\n' "$ENV_DEST"
    else
        install -m 0644 -- "${packaging_dir}/updater.env.example" "$ENV_DEST"
        profile_value=""
        for candidate in \
            "${INSTALL_DIR}/install/.voicews_profile" \
            "/opt/robot/current/install/.voicews_profile" \
            "${project_dir}/install/.voicews_profile"; do
            if [[ -f "$candidate" && ! -L "$candidate" ]]; then
                profile_file="$candidate"
                profile_value="$(tr -d '[:space:]' <"$profile_file")"
                break
            fi
        done
        case "$profile_value" in
            wheel|two_feet)
                sed -i "s/^VOICEWS_PROFILE=.*/VOICEWS_PROFILE=${profile_value}/" "$ENV_DEST"
                printf '已按 %s 自动填入 VOICEWS_PROFILE=%s\n' "$profile_file" "$profile_value"
                ;;
            "")
                printf '未找到 install/.voicews_profile，VOICEWS_PROFILE 保持示例默认值，请核对\n'
                ;;
            *)
                warn "install/.voicews_profile 内容不是已知 profile，已忽略，请手工核对 VOICEWS_PROFILE"
                ;;
        esac
        if [[ "$ROBOT_USER" != "hoson" ]]; then
            sed -i "s/^VOICEWS_ROBOT_USER=.*/VOICEWS_ROBOT_USER=${ROBOT_USER}/" "$ENV_DEST"
        fi
        if (( user_exists == 1 )); then
            chown -- "${ROBOT_USER}:${ROBOT_USER}" "$ENV_DEST"
        fi
        printf '已生成配置（请把预置服务器占位符换成实际 IP）：%s\n' "$ENV_DEST"
    fi

    # 6. 桌面图标：复制到机器人用户的桌面与应用目录并加执行位。
    if (( user_exists == 1 )) && [[ -n "$robot_home" && -d "$robot_home" ]]; then
        for desktop_dir in "${robot_home}/Desktop" \
                           "${robot_home}/.local/share/applications"; do
            mkdir -p -- "$desktop_dir"
            install -m 0755 -- "${packaging_dir}/voice-updater.desktop" \
                "${desktop_dir}/voice-updater.desktop"
            chown -- "${ROBOT_USER}:${ROBOT_USER}" \
                "${desktop_dir}/voice-updater.desktop"
            chmod +x -- "${desktop_dir}/voice-updater.desktop"
        done
        chown -- "${ROBOT_USER}:${ROBOT_USER}" \
            "${robot_home}/.local/share/applications" 2>/dev/null || true
        printf '已安装桌面图标「语音系统更新」\n'
    else
        warn "无法确定机器人用户主目录，跳过桌面图标安装"
    fi

    # 7. 收尾说明。
    printf '\n安装完成。后续步骤：\n'
    printf '  1. 核对配置：%s\n' "$ENV_DEST"
    printf '     把 VOICEWS_PULL_SERVERS 的占位符换成发布服务器 IP'
    printf '（也可以不填，现场在界面里手动输入 IP）。\n'
    printf '  2. 启动方式：双击桌面图标「语音系统更新」，或以普通用户运行：\n'
    printf '       /bin/bash /opt/robot/updater/launch_ui.sh\n'
    printf '     界面只监听 http://127.0.0.1:8765\n'
    printf '  3. 在界面里选择服务器 IP、输入服务器密码点「连接服务器」，\n'
    printf '     连接成功后点「一键更新到最新版本」即可；密码不保存、不需要配置密钥。\n'
}

main "$@"
