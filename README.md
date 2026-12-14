# 语音系统一键更新工具（voicews-updater）

版本：0.2.0

机器人语音系统的一键更新工具：现场人员双击桌面图标「语音系统更新」，
在本地浏览器页面中**选择服务器 IP、输入服务器密码连接**，再点
「一键更新到最新版本」，工具自动完成下载校验、备份、停服务、
应用新版本、启动与健康检查；失败时自动回滚到更新前备份。

- **单个可执行文件**分发：下载 `voicews-updater` 一个文件，
  `chmod +x` 后运行即可（见「机器人安装」）。
- 纯 Python 3.10+ 标准库实现，无第三方依赖（PyInstaller 二进制版
  连 Python 都不需要；zipapp 版用机器人自带 python3）。
- **密码连接、连接复用**：密码只在连接时输入一次，后端用 OpenSSH
  ControlMaster 建立一条主连接，检查版本与 rsync 下载全部复用这条
  连接；**不需要在机器人上配置 SSH 密钥，密码不保存**。
- 本地 Web UI 只监听 `127.0.0.1:8765`，不对外开放。
- 语音系统默认安装目录：`/opt/robot/current/voice_system`
- 状态目录：`/opt/robot/state`；备份目录：`/opt/robot/backup`
- 下载暂存目录：`/tmp/voice_system_deploy_hoson`
- 语音服务：用户级 systemd 服务 `robot-voice`
- 机器人用户默认 `hoson`，可通过配置修改。

## 功能概览

- 服务器连接区：从预置列表下拉选择服务器 IP（或手动输入 IP/主机名），
  用户名（默认 `ubuntu`）与端口（默认 22）可改，输入密码点
  「连接服务器」；连接状态实时显示，可随时断开。
- 检查发布服务器上是否有新版本，并展示版本信息。
- 一键更新：下载到暂存目录并校验完整性后，才停止语音服务。
- 更新前自动备份当前语音系统，默认保留最近 2 份。
- 受保护文件白名单：日志、导览草稿/发布/检查点等文件在更新与回滚时
  不被覆盖、不被删除（见「安全机制」）。
- 更新后健康检查；不通过时自动回滚到更新前备份并重新拉起服务。
- **更新后验证与系统巡检**：界面「系统巡检」按钮随时只读检查
  基础环境、运行依赖、服务与核心进程、端口与 8091 音频接口、
  导览新链路与 ROS 服务、唤醒与云端连通、热点/驱动/内核防护
  共 A–G 七大类 21 项，逐项给出 PASS/WARN/FAIL 与修复建议，
  可导出 JSON 报告；更新完成后自动运行全量巡检（见下）。
- 导览互斥：导览进行中不允许更新；导览状态未知时明确提示，
  不会假装空闲。
- 离线兜底：不连接服务器也能用 U 盘/本地目录更新。
- 开发机 mock 模式与 dry-run 沙箱模式，便于无机器人环境联调。

## 架构

```text
桌面图标「语音系统更新」
  └─ /bin/bash /opt/robot/updater/launch_ui.sh（普通用户运行）
       ├─ 已有服务响应 127.0.0.1:8765/api/status → 直接打开浏览器复用
       └─ 否则后台启动已安装的单个可执行文件
            /opt/robot/updater/voicews-updater serve
              --config /opt/robot/state/updater.env
            （源码安装时改用 python3 -m voicews_updater serve）

本地 Web UI（只监听 127.0.0.1:8765）
  └─ Python 后端（标准库）
       ├─ 服务器连接：输入密码 → SSH_ASKPASS 建立 OpenSSH
       │    ControlMaster 主连接（socket 在用户私有 runtime 目录，
       │    ControlPersist 30 分钟），之后 ssh/rsync 全部复用
       ├─ 导览互斥检查、磁盘空间检查、下载完整性校验
       ├─ 停/启用户级 systemd 服务 robot-voice
       └─ 特权操作经 sudo 调用受限 helper：
            /usr/local/libexec/voicews-updater-apply
            （子命令与路径全部白名单，见 packaging/voicews-updater-apply）
```

特权边界：Web UI 与后端始终以普通用户运行；只有备份、应用、回滚、
清理旧备份四类文件同步操作经 sudo 交给 helper。sudoers 只放行
helper 这一个程序（见 `packaging/voicews-updater.sudoers`），
helper 内部写死安装/备份/状态目录并严格校验参数，
调用方无法借它读写白名单之外的路径。

## 机器人使用步骤（现场人员）

1. 双击桌面图标「语音系统更新」，浏览器打开更新界面。
2. 在「更新服务器」区选择服务器 IP（或手动输入），确认用户名/端口，
   输入服务器密码，点「连接服务器」。显示「已连接」后密码框自动清空。
3. 点「重新检查更新」确认有新版本，再点「一键更新到最新版本」，
   在确认弹窗点确定。更新约 1～3 分钟，期间语音暂时停止，
   完成后自动恢复；界面会报告成功或已自动回滚。
4. 用完可点「断开连接」；不点的话连接 30 分钟无活动后自动失效，
   下次重新输入密码连接即可。
5. 没有网络时：把 U 盘更新目录路径填到下方，
   点「从 U 盘/本地目录更新」，不需要连接服务器。

## 密码与连接安全说明

- **密码不保存**：密码只经本机回环地址（127.0.0.1）从页面传到后端，
  只在建立连接期间存在于后端内存；不写配置文件、不写日志、
  不进诊断导出、不出现在进程命令行或环境变量中。
- **传递方式**：后端通过 `SSH_ASKPASS` 辅助程序把密码交给 ssh；
  辅助程序本身不含密码，它从后端的一个私有 Unix socket
  （位于权限 0700 的用户 runtime 目录）取密码；连接建立或失败后
  该 socket 立即关闭、密码副本清除。
- **连接复用**：建立的是 OpenSSH ControlMaster 主连接
  （`ControlPersist=30m`）。之后查版本、拉取版本信息、rsync 下载
  都通过主连接的 socket 复用（`ssh -S <socket> -o ControlMaster=no`），
  不再重复要密码。点「断开连接」会立即销毁主连接；
  连接失效（超时/断网）时界面会明确提示重新输入密码连接。
- **主机密钥（TOFU）**：首次连接某台服务器时用
  `StrictHostKeyChecking=accept-new` 自动记录其主机密钥；
  之后若服务器主机密钥变化，连接会被拒绝并提示先向维护人员确认，
  防止连到冒充的服务器。首次连接请确保 IP 填的是真服务器。
- **服务器账号最小权限建议**：给更新用的服务器账号只开放发布目录
  的读取权限即可（例如专用账号、目录只读权限）；本工具只需要
  rsync 读取发布目录，不需要写服务器。
- 页面接口带随机令牌且校验 Host 只允许本机访问，防止其他网页
  冒充操作本机更新器。

## 机器人安装

### 方式一：单个可执行文件（推荐）

从 GitHub Release 下载 `voicews-updater`（Ubuntu 22.04 构建的
PyInstaller 二进制），拷到机器人后：

```bash
chmod +x voicews-updater
sudo ./voicews-updater --self-install
```

自安装会把可执行文件装到 `/opt/robot/updater/voicews-updater`，
并安装特权 helper、sudoers、桌面图标与默认配置。
（不带 sudo 运行 `--self-install` 时只提取安装资源并打印
下一步要执行的 sudo 命令。）

也可以不安装、直接运行单个文件打开界面（此时备份/应用等特权
操作仍需要已安装的 helper；正式部署请先自安装）：

```bash
./voicews-updater --config /opt/robot/state/updater.env
```

两种单文件形态：

- **PyInstaller 二进制**（Release 提供）：不依赖机器人上的 Python；
  与构建机 glibc 绑定，Release 由 GitHub Actions 在 Ubuntu 22.04
  上构建，适用于 Ubuntu 22.04 机器人。
- **zipapp 版**（`bash packaging/build_executable.sh --zipapp` 构建）：
  单个文件、依赖机器人自带 python3（Ubuntu 22.04 为 3.10，
  代码保持 3.10 兼容），适合自己快速打包。

### 方式二：源码安装（备选）

```bash
sudo bash packaging/install_updater.sh
```

机器人用户不是 `hoson` 时：

```bash
sudo VOICEWS_ROBOT_USER=<robot-user> bash packaging/install_updater.sh
```

安装脚本会：

- 把项目复制到 `/opt/robot/updater`（排除缓存、构建产物与 `.git`）；
  带 `--executable <路径>` 时同时把单个可执行文件装到
  `/opt/robot/updater/voicews-updater`，启动脚本优先用它；
- 安装特权 helper 到 `/usr/local/libexec/voicews-updater-apply`
  （root:root，0755）；
- 安装 sudoers 到 `/etc/sudoers.d/voicews-updater`（0440，
  并用 `visudo -cf` 校验，校验失败则删除并报错）；
- 创建 `/opt/robot/state`、`/opt/robot/backup`
  （0700，属主为机器人用户；用户不存在时警告但继续，
  创建用户后请重跑安装脚本）；
- 在 `/opt/robot/state/updater.env` 不存在时由
  `packaging/updater.env.example` 生成，并尝试按语音系统的
  `install/.voicews_profile` 自动填入 `VOICEWS_PROFILE`
  （`wheel` / `two_feet`）；已存在则不覆盖；
- 把桌面图标「语音系统更新」复制到机器人用户的 `~/Desktop` 与
  `~/.local/share/applications` 并加执行位。

安装脚本绝不覆盖：现有的 `robot.env`、现有的 `updater.env`。
**不需要再放置任何 SSH 密钥**，服务器密码由现场人员在界面输入。

### 填写 updater.env（可选预置）

编辑 `/opt/robot/state/updater.env`，至少核对：

- `VOICEWS_PROFILE`：机型 profile（`wheel` 或 `two_feet`）；
- `VOICEWS_VARIANT`：发布变体（默认 `voicews-cad`，
  固定在配置中，界面内不切换）；
- `VOICEWS_PULL_SERVERS`：预置服务器列表（界面下拉选择），
  格式 `[用户名@]服务器IP[:端口]`，空格分隔可写多个；
  把占位符 `<server-ip>` 换成实际 IP。不填也可以，
  现场在界面手动输入 IP；
- `VOICEWS_SERVER_USER` / `VOICEWS_SERVER_PORT`：默认用户名/端口；
- `VOICEWS_RELEASE_ROOT`：发布根目录
  （默认 `/media/ubuntu/DATA/voicews_release`）；
- `VOICEWS_ROBOT_USER` 及各目录路径。

### 启动

双击桌面图标「语音系统更新」，或以普通用户运行：

```bash
/bin/bash /opt/robot/updater/launch_ui.sh
```

启动脚本先探测 `127.0.0.1:8765/api/status`：已有服务则直接打开
浏览器复用；否则后台启动服务、等待最多 10 秒端口可用后打开浏览器
（优先 Chrome/Chromium 的 `--app` 窗口，回退 `xdg-open`）。
重复双击不会启动第二个服务。启动脚本拒绝以 root 运行。

### 卸载

```bash
sudo bash packaging/uninstall_updater.sh
```

删除 helper、sudoers、桌面图标与 `/opt/robot/updater`；
保留 `/opt/robot/state`（含 `updater.env`）、备份与语音系统本身。
只有加 `--purge-env` 时才删除 `updater.env`。

## 构建单个可执行文件

```bash
# 自动选择：有 PyInstaller 用 PyInstaller onefile，否则回退 zipapp
bash packaging/build_executable.sh

# 强制 zipapp（依赖目标机 python3，任意 Linux 可构建）
bash packaging/build_executable.sh --zipapp

# 强制 PyInstaller（需先 pip install pyinstaller；
# 给 Ubuntu 22.04 机器人用时请在 Ubuntu 22.04 上构建）
bash packaging/build_executable.sh --pyinstaller
```

产物为 `dist/voicews-updater`。仓库的 GitHub Actions
（`.github/workflows/build-executable.yml`）在 Ubuntu 22.04 +
Python 3.10 上跑测试、构建 PyInstaller 二进制、上传 artifact，
打 `v*` 标签时把二进制附到 GitHub Release。

## 开发机运行（mock / dry-run）

在项目根目录执行，无需机器人与发布服务器：

```bash
# mock 模式：模拟有新版本（连接区任意非空密码即可连接）
python3 -m voicews_updater --mock

# mock 场景：health_fail（更新后健康检查失败，走自动回滚演示）
python3 -m voicews_updater --mock-scenario=health_fail

# 其余 mock 场景：
#   --mock-scenario=new_version   有新版本
#   --mock-scenario=up_to_date    已是最新
#   --mock-scenario=tour_busy     导览进行中，更新被阻止
#   --mock-scenario=offline       发布服务器不可达
#   --mock-scenario=health_fail   健康检查失败

# dry-run 沙箱：全部文件操作落在沙箱目录内，不触碰真实安装目录
python3 -m voicews_updater --dry-run --sandbox-root /tmp/voicews-sandbox

# 运行测试
python3 -m unittest discover -s tests -v
```

mock 模式同样模拟连接流程：未连接时检查/更新会提示先连接，
空密码报错，断开后需重新连接；U 盘/本地目录更新不依赖连接。

## 更新流程与安全机制

1. **连接服务器**：选择 IP、输入密码建立 ControlMaster 主连接；
   未连接时检查/在线更新会被拦截并提示先连接（离线更新不受影响）。
2. **检查更新**：通过复用连接读取服务器版本信息；
   连接失效时明确提示重新输入密码连接。
3. **互斥与前置检查**：导览进行中（活动中或暂停中）阻止更新；
   语音服务未运行时视为可安全更新；导览状态无法确认时界面明确
   提示「状态未知」，不假装空闲（默认警告后可继续，把
   `VOICEWS_TOUR_CHECK=strict` 可改为未知时也阻止更新）。同时检查
   暂存/安装所在磁盘可用空间（默认至少 5 GB）。
4. **先下载校验，后停服务**：新版本先完整下载到暂存目录
   `/tmp/voice_system_deploy_hoson` 并校验完整性；
   下载或校验失败时语音服务保持运行、现行版本不受影响。
5. **停服务并备份**：校验通过后才停止用户级 systemd 服务
   `robot-voice`，再经 helper（或直接）把当前语音系统备份到
   `/opt/robot/backup`，并把
   `/opt/robot/state/robot.env` 与 `config/tour` 目录另存到
   对应的 `<backup_name>.meta/` 供核对；备份默认保留最近 2 份，
   更旧的由 helper 的 `prune-backups` 清理。
6. **应用新版本**：经 helper 把暂存内容同步到
   `/opt/robot/current/voice_system`，
   修正属主并给顶层脚本加执行位。
7. **启动与健康检查**：重新启动 `robot-voice`，在超时
   （默认 60 秒）内做核心健康检查，随后自动运行 A–G 全量巡检
   并在界面展示报告（核心项先在约 60 秒窗口内有限轮询再定论，
   避免刚重启的假阴性）。
8. **失败自动回滚**：应用失败、核心健康检查失败或巡检**核心项**
   失败时，经 helper 回滚到更新前备份并重新拉起服务，界面明确
   报告已回滚及失败原因。非核心巡检失败不回滚（见下节判定边界）。

受保护白名单（更新与回滚同步时既不覆盖也不删除）：

- `/logs/`、`/log/`、`/.rsync-partial/`
- `/voice_system_*.tar.gz`
- `/config/tour/tour_drafts.json`
- `/config/tour/tour_publications.json*`
- `/config/tour/tour_task_checkpoint.json*`

特权 helper 的参数校验：备份名只允许字母、数字、点、下划线、
连字符，长度不超过 128，不含 `..`，不以 `.` 或 `-` 开头；
暂存目录拒绝含 `..` 的参数，必须是已存在的非符号链接目录，
且 `realpath` 后位于白名单前缀
（`/tmp/voice_system_deploy_`、`/tmp/voicews-updater-stage`、
`/opt/robot/updater/stage`）之内；目标路径必须位于写死目录内，
符号链接目标一律拒绝；非 root 直接运行 helper 会报错退出。


## 更新后验证与系统巡检

界面点「系统巡检」或命令行运行即可，**只读无副作用**：不重启服务、
不修改配置；发现问题只给出 `fix_hint` 修复建议与是否需要 sudo，
由现场人员确认后处理。每项外部命令都有 5~10 秒严格超时，单项卡死
（如网卡驱动卡死导致 `nmcli` 无响应）只影响该项，不拖死巡检。

```bash
voicews-updater --verify            # 人类可读摘要
voicews-updater --verify --json     # JSON 报告（schema robot-updater-verify.v1）
voicews-updater --verify --expected-version 20261214_103000
# 退出码：总体 PASS/WARN 为 0，FAIL 非 0
# 开发机：--mock --verify --json / --dry-run --sandbox-root <dir> --verify
```

检查项（A–G 七大类 21 项；双足机型导览/热点等不适用项标 SKIPPED
且不计入总体判定）：

| 类 | 内容 |
| --- | --- |
| A 基础环境 | A1 架构/磁盘、A2 `/opt/robot/state` 与 `/var/lib/voicews` 目录权限、A3 `ROS_DOMAIN_ID` 从 `~/.bashrc` 最后一条 export 动态解析（不硬编码） |
| B 运行依赖 | B1 `check_runtime.sh` JSON success、B2 ffmpeg（缺失 WARN，MP3 上传 503） |
| C 版本/服务/进程 | C1 `.deployed_version` 与 manifest 核对、C2 `robot-voice` active+enabled、Linger、表情屏（WARN）、导航 `ros_session`、C3 核心进程存活（进程检测为准，不靠 `ros2 node list` 缓存；识别链路半双工/全双工二选一） |
| D 端口/音频接口 | D1 9090/8091/8092 监听（8091 须绑 `0.0.0.0` 才可跨机上传，仅回环判 FAIL 并提示改 `TOUR_AUDIO_API_HTTP_HOST`）、D2 8091 探活 404 `request_not_found` + `selected_catalog.json` |
| E 导览/ROS | E1 导览新链路 newlink + 4 个环境变量 + 任务检查点、E2 `bringup.sh` 含 `ASR_SRV_SETUP=`、E3 `/current_robot_status` 响应、E4 `/tour/state`（恢复锁 FAIL；受限联调模式下 `navigation_ready=false` 属正常，不误判）、E5 `/tour/control` query、E6 地图快照（WARN） |
| F 音频/云端 | F1 journal 唤醒就绪关键字 + 最近报错摘录、F2 云端大模型/TTS TCP 连通（WARN） |
| G 热点/内核 | G1 热点 AP 接口经 `iw dev` 动态反查（不硬编码网卡/连接名）+ 地址 `10.42.0.1/24`、G2 `nmcli` 5 秒不卡死 + 内核驱动卡死关键字、G3 内核 HWE 包 hold + 关闭自动升级（WARN） |

总体判定：任一 FAIL → FAIL；无 FAIL 有 WARN → WARN；全 PASS → PASS。

**回滚判定边界（重要）**：更新后自动巡检中，只有**核心项**失败才
触发自动回滚——B1 运行依赖、C2 语音服务、C3 核心进程、D2 8091
探活，这些与新版本直接相关。非核心 FAIL（如热点未广播、内核未锁、
导航未启动、地图快照缺失）**不回滚**，新版本保留，但结果页会明确
标红并提示「验收尚未全部通过」，逐项给出修复建议，不会误报全部通过。

**云端地址不硬编码**：F2 的云端 host:port 运行时从机器人本机配置
解析，优先级为 `updater.env` / `robot.env` 的
`VOICEWS_CLOUD_ENDPOINTS=host:port,host:port`，其次参数文件与启动
日志；解析不到时该项 WARN 说明未配置。报告中只显示端口，主机已隐藏。

**8091 上传返回 503 时看响应 `code`**：`audio_decoder_unavailable`
缺 ffmpeg；`audio_catalog_unavailable` 媒体目录未初始化；
`audio_api_disabled` 未启用或改后未重启；`audio_library_busy` /
`media_store_busy` 文件锁占用，等待或重启服务；
`reference_check_unavailable` 导览引用检查不可用（看 E4/E5）。

常见修复（巡检报告里也会逐项给出）：目录属主不对时
`sudo mkdir -p /var/lib/voicews /opt/robot/state && sudo chown -R hoson:hoson /var/lib/voicews /opt/robot/state`；
缺 Python 系统包时用 apt 装 `python3-jsonschema python3-websocket`
（pip 装在 `~/.local` 不算）；恢复锁长期不解除时确认机器人停稳后
重启 `robot-voice`，仍锁定则停服务、备份挪走
`config/tour/tour_task_checkpoint.json` 再启动。

## 验收清单

开发机：

- [ ] `python3 -m voicews_updater --mock` 能打开界面；
      未连接时提示先连接，任意非空密码可连接，空密码报错。
- [ ] 连接后检查显示有新版本；断开后更新被拦截并提示重连。
- [ ] `--mock-scenario=up_to_date` 显示已是最新。
- [ ] 界面点「系统巡检」能看到分组报告（mock 含 WARN 示例），
      可导出 JSON；`--mock --verify --json` 结构完整、退出码正确。
- [ ] `--mock-scenario=tour_busy` 时更新被阻止并说明原因。
- [ ] `--mock-scenario=offline` 时明确提示离线，服务不受影响。
- [ ] `--mock-scenario=health_fail` 时演示自动回滚并报告结果。
- [ ] `--dry-run --sandbox-root /tmp/voicews-sandbox` 的全部文件
      操作只落在沙箱内。
- [ ] `bash packaging/build_executable.sh --zipapp` 生成
      `dist/voicews-updater`，`./dist/voicews-updater --mock`
      能打开界面并走通连接流程。
- [ ] `python3 -m unittest discover -s tests -v` 全部通过。
- [ ] 所有 shell 脚本通过 `bash -n` 语法校验。

机器人实机：

- [ ] `sudo ./voicews-updater --self-install` 成功；
      `visudo -cf /etc/sudoers.d/voicews-updater` 通过；
      `/opt/robot/updater/voicews-updater` 存在且可执行。
- [ ] helper 为 root:root 0755；sudoers 为 0440；
      `/opt/robot/state`、`/opt/robot/backup`
      为 0700 且属主为机器人用户。
- [ ] `updater.env` 预置服务器 IP 已填（或确认现场手动输入）；
      重跑安装不覆盖已有 `updater.env` 与 `robot.env`。
- [ ] 双击桌面图标能打开界面；再次双击复用已有服务、不重复启动；
      界面只监听 `127.0.0.1:8765`（可用 `ss -ltn` 核对）。
- [ ] 选择服务器 IP、输入密码能连接；密码错误时有明确中文提示；
      连接成功后密码框清空，日志/诊断里不出现密码。
- [ ] 连接后完整走通：检查 → 下载校验 → 备份 → 停服务 → 应用 →
      启动 → 健康检查通过 → 界面报告新版本；全程只输一次密码。
- [ ] 断开连接后在线更新被拦截；重新输入密码连接后恢复。
- [ ] 更新后受保护白名单文件（日志、导览草稿/发布/检查点）
      内容与更新前一致。
- [ ] 备份目录只保留最近 2 份 `voice_system_*` 及其 `.meta`。
- [ ] 导览进行中点更新被阻止；导览状态未知时明确提示。
- [ ] 断网时连接失败有明确提示，且语音服务保持运行；
      U 盘/本地目录更新仍可用。
- [ ] 人为制造健康检查失败时自动回滚到更新前版本并恢复服务。
- [ ] 卸载脚本删除 helper/sudoers/图标/更新工具目录，
      且保留状态、备份与语音系统。

## 已知限制与实机联调需确认项

- 首版 profile 默认 `wheel`，并支持 `two_feet`（安装时可由
  `install/.voicews_profile` 自动识别）；实机需确认目标机器的
  profile 与发布包是否匹配。
- 发布变体固定在 `updater.env` 的 `VOICEWS_VARIANT` 中，
  界面内不提供变体切换；换变体需改配置后重启更新服务。
- 服务器账号需允许密码登录（`PasswordAuthentication yes`）；
  若服务器只允许密钥登录，需先在服务器端为更新账号开启密码登录
  或改用专用账号。建议该账号对发布目录只有读取权限。
- 首次连接自动记录服务器主机密钥（TOFU），首次连接前请确认
  IP 无误；服务器重装系统后主机密钥变化会被拒绝连接，
  需维护人员清理机器人 `~/.ssh/known_hosts` 中对应记录。
- 主连接 30 分钟无活动自动失效；下载大包时连接有流量不会失效，
  但长时间停留在界面不操作后需重新输入密码连接。
- PyInstaller 二进制与构建机 glibc 绑定：Release 二进制在
  Ubuntu 22.04 构建，适用于 Ubuntu 22.04 机器人；
  自己在更新系统上构建的二进制可能无法在 22.04 上运行，
  这种情况请用 zipapp 版（依赖机器人 python3.10）。
- 离线 U 盘更新方式保留为兜底；无网络现场仍可按 U 盘流程操作。
- `dog` 机型未纳入本版，不要在 dog 机型上使用本工具更新。
- 实机联调还需确认：用户级 systemd 服务名 `robot-voice` 与
  机器人用户一致；安装/状态/备份/暂存路径与现场布局一致；
  发布根目录的版本目录结构与变体命名与工具预期一致；
  健康检查判据与 60 秒超时是否足够；导览状态的判定来源可靠；
  桌面环境与浏览器（Chrome/Chromium 或 `xdg-open`）可用；
  机器人与发布服务器均已安装 rsync，机器人有 OpenSSH 客户端。

## 目录说明

```text
voicews_updater/            Python 源码（标准库实现）
  connection.py             密码连接 + ControlMaster 复用
  resources.py              打包资源读取（源码/PyInstaller/zipapp）
tests/                      单元测试
packaging/
  build_executable.sh       构建单个可执行文件（PyInstaller/zipapp）
  voicews-updater-apply     受限特权 helper（安装到 /usr/local/libexec/）
  voicews-updater.sudoers   sudoers 模板（安装到 /etc/sudoers.d/）
  voice-updater.desktop     桌面图标「语音系统更新」
  launch_ui.sh              界面启动脚本（普通用户运行）
  updater.env.example       配置示例
  install_updater.sh        安装脚本（sudo bash 调用）
  uninstall_updater.sh      卸载脚本（sudo bash 调用）
.github/workflows/
  build-executable.yml      Ubuntu 22.04 构建二进制并发布 Release
```
