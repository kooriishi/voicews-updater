"""Post-update verification and read-only system inspection.

The checks mirror the wheel-robot field verification spec (categories
A-G).  Everything here is read-only: no service restarts, no config
writes.  Every external command runs with a strict timeout and a single
hung check can never stall the whole report.

Rollback boundary: only the core checks in ``CORE_CHECK_IDS`` (runtime
dependencies, the voice service, core processes and the 8091 audio API
probe) may trigger an automatic rollback after an update.  Non-core
failures (hotspot, kernel locks, navigation not up yet, ...) are
reported loudly with fix hints but never roll back a working voice
system.

Cloud endpoints for F2 are resolved at runtime from robot-local config
(updater.env / robot.env ``VOICEWS_CLOUD_ENDPOINTS``, profile params or
the voice service journal).  No cloud address is hard-coded here, and
endpoint hosts are masked in the report.
"""

from __future__ import annotations

import json
import os
import platform
import re
import signal
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from .config import current_version
from .health import user_systemd_env
from .util import parse_key_value_info

SCHEMA_VERSION = "robot-updater-verify.v1"

PASS, WARN, FAIL, SKIPPED = "PASS", "WARN", "FAIL", "SKIPPED"

# (id, category, name, status used when the check itself errors/times out)
CHECK_DEFS = (
    ("A1", "base_environment", "系统架构与磁盘空间", WARN),
    ("A2", "base_environment", "状态与媒体目录权限", FAIL),
    ("A3", "base_environment", "ROS_DOMAIN_ID 配置", FAIL),
    ("B1", "runtime_dependencies", "发布包运行依赖自检", FAIL),
    ("B2", "runtime_dependencies", "MP3 转码依赖 ffmpeg", WARN),
    ("C1", "version_service_process", "版本元数据核对", WARN),
    ("C2", "version_service_process", "服务运行、开机自启与导航会话", FAIL),
    ("C3", "version_service_process", "语音与导览核心进程存活", FAIL),
    ("D1", "ports_audio_api", "核心监听端口", FAIL),
    ("D2", "ports_audio_api", "8091 音频接口探活与媒体目录", FAIL),
    ("E1", "tour_ros", "导览新链路配置与任务检查点", FAIL),
    ("E2", "tour_ros", "bringup.sh 导览消息类型加载", FAIL),
    ("E3", "tour_ros", "导航在线状态", FAIL),
    ("E4", "tour_ros", "导览状态与恢复锁", FAIL),
    ("E5", "tour_ros", "/tour/control 服务可用性", FAIL),
    ("E6", "tour_ros", "地图点快照与路线迁移状态", WARN),
    ("F1", "audio_cloud", "唤醒节点与声卡日志验证", WARN),
    ("F2", "audio_cloud", "云端大模型与 TTS 连通性", WARN),
    ("G1", "network_kernel", "热点与 WiFi 激活状态", FAIL),
    ("G2", "network_kernel", "网卡驱动卡死与异常日志", FAIL),
    ("G3", "network_kernel", "内核版本与自动更新锁防护", WARN),
)
CHECK_IDS = tuple(d[0] for d in CHECK_DEFS)
_DEF_BY_ID = {d[0]: d for d in CHECK_DEFS}

# Failures in these checks are directly caused by a bad new release and
# may trigger automatic rollback; everything else is report-only.
CORE_CHECK_IDS = ("B1", "C2", "C3", "D2")

# Checks that need the real robot (systemd, ROS, network, journal...).
# In dry-run sandbox mode they report SKIPPED instead of touching the
# host; file-based checks still run against the sandbox tree.
SANDBOX_SKIP_IDS = frozenset(
    ("B2", "C2", "C3", "D1", "D2", "E3", "E4", "E5",
     "F1", "F2", "G1", "G2", "G3"))

# Tour/hotspot checks do not apply to the biped profile.
TWO_FEET_SKIP_IDS = frozenset(("E1", "E2", "E3", "E4", "E5", "E6", "G1"))

# D3: diagnosis map for HTTP 503 from POST /api/tour_audio/upload,
# surfaced in D2 fix hints and the README.
AUDIO_503_DIAGNOSIS = {
    "audio_decoder_unavailable":
        "上传了 MP3 但系统缺少 ffmpeg，请安装：sudo apt-get install -y ffmpeg",
    "audio_catalog_unavailable":
        "媒体目录未初始化（缺 selected_catalog.json）或属主不可写，"
        "请运行 setup_tour_media.sh 并检查 /var/lib/voicews 属主",
    "audio_api_disabled":
        "robot.env 中 VOICEWS_LAUNCH_AUDIO_API 非 true，或修改后未重启 robot-voice",
    "audio_library_busy":
        "音频库文件锁被占用（并发或残留写入），等待重试或重启 robot-voice",
    "media_store_busy":
        "音频库文件锁被占用（并发或残留写入），等待重试或重启 robot-voice",
    "reference_check_unavailable":
        "tour_guide_node 状态或引用检查不可用，请查看导览状态巡检（E4/E5）",
}

REQUIRED_PROCESSES = (
    "wakeup_node",
    "command_recognition_node",
    "subscribe_node",
    "playback_volume_node",
    "tour_guide_node",
    "tour_config_validator_node",
    "point_audio_options_domain_relay",
    "tour_map_snapshot_sync",
)
# Biped profile has no tour stack; only the voice basics are required.
REQUIRED_PROCESSES_TWO_FEET = (
    "wakeup_node",
    "command_recognition_node",
    "subscribe_node",
    "playback_volume_node",
)
HALF_DUPLEX_PROCESSES = ("asr_offline_record_node", "speech_recognition_node")
FULL_DUPLEX_PROCESS = "fullduplex_voice_node"
AUDIO_API_PROCESS = "tour_audio_api_node"

KERNEL_HOLD_PACKAGES = (
    "linux-generic-hwe-22.04",
    "linux-image-generic-hwe-22.04",
    "linux-headers-generic-hwe-22.04",
)
DRIVER_HANG_KEYWORDS = (
    "Microcode SW error",
    "Unable to remove station",
    "blocked for more",
    "Message too long",
)
TOUR_ENV_KEYS = (
    "TOUR_MAP_FILE",
    "TOUR_LEGACY_TOPIC_DEBUG",
    "TOUR_CAPABILITY_FILE",
    "TOUR_MAP_AUTHORITY",
)


# ----------------------------------------------------------------------
# pure parsing / judgement helpers (unit-tested with fake data)
# ----------------------------------------------------------------------
def parse_ros_domain_id_text(text):
    """Last effective ``export ROS_DOMAIN_ID=<n>`` in bashrc text."""
    found = None
    for match in re.finditer(
            r"^[ \t]*export[ \t]+ROS_DOMAIN_ID=([0-9]+)", text or "",
            re.MULTILINE):
        found = int(match.group(1))
    return found


def evaluate_processes(found, profile="wheel", audio_api_enabled=False):
    """Return (ok, missing, recognition_label) for the C3 process set."""
    found = set(found)
    required = (REQUIRED_PROCESSES_TWO_FEET if profile == "two_feet"
                else REQUIRED_PROCESSES)
    missing = [name for name in required if name not in found]
    if audio_api_enabled and AUDIO_API_PROCESS not in found:
        missing.append(AUDIO_API_PROCESS)
    if all(name in found for name in HALF_DUPLEX_PROCESSES):
        recognition = "半双工识别链路（asr_offline + speech_recognition）"
    elif FULL_DUPLEX_PROCESS in found:
        recognition = "全双工识别链路（fullduplex_voice_node）"
    else:
        recognition = "识别链路进程缺失"
        missing.append(
            "asr_offline_record_node+speech_recognition_node 或 "
            + FULL_DUPLEX_PROCESS)
    return (not missing), missing, recognition


def parse_ss_listeners(text):
    """Parse ``ss -ltn`` output into {port: [local_address, ...]}."""
    listeners = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        match = re.search(r":(\d+)$", local)
        if not match:
            continue
        port = int(match.group(1))
        addr = local[:match.start()].strip("[]")
        listeners.setdefault(port, [])
        if addr not in listeners[port]:
            listeners[port].append(addr)
    return listeners


def _extract_json_object(text):
    if not text:
        return None
    text = text.strip()
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start:end + 1])
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip().strip("'\"")
        if line.startswith("{"):
            candidates.append(line)
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                inner = json.loads(value)
            except ValueError:
                continue
            if isinstance(inner, dict):
                return inner
    return None


def parse_tour_state(text):
    """Parse /tour/state echo output into a dict or None."""
    return _extract_json_object(text)


def _truthy(value):
    return value is True or value == 1 or (
        isinstance(value, str) and value.strip().lower() in ("true", "1", "yes"))


def evaluate_tour_state(state):
    """Judge a /tour/state payload; return (status, summary, detail, fix)."""
    if not isinstance(state, dict):
        return FAIL, "未能解析 /tour/state 输出", "", \
            "确认 tour_guide_node 正常运行后重新巡检"
    problems = []
    status_value = state.get("status")
    phase = state.get("phase")
    if status_value != 0 or phase != "idle":
        problems.append(f"status={status_value}, phase={phase}（期望 0/idle）")
    recovery = state.get("recovery") or {}
    recovery_required = _truthy(recovery.get("required")) \
        if isinstance(recovery, dict) else False
    if recovery_required:
        problems.append("recovery.required=true（恢复锁，未关闭的导览任务）")
    config_error = state.get("configuration_error") or ""
    if config_error:
        problems.append(f"configuration_error={config_error}")
    if not _truthy(state.get("speech_ready")):
        problems.append("speech_ready=false")
    legacy = _truthy(state.get("legacy_topic_debug_enabled"))
    navigation_ready = state.get("navigation_ready")
    detail_parts = [
        f"legacy_topic_debug_enabled={str(legacy).lower()}",
        f"speech_ready={str(_truthy(state.get('speech_ready'))).lower()}",
    ]
    if navigation_ready is not None:
        note = ""
        if legacy and not _truthy(navigation_ready):
            # Restricted joint-debug mode: navigation goes over the
            # legacy topic, so navigation_ready=false is expected.
            note = "（受限联调模式下属正常预期，不判失败）"
        detail_parts.append(
            f"navigation_ready={str(_truthy(navigation_ready)).lower()}{note}")
        if not legacy and not _truthy(navigation_ready):
            problems.append("navigation_ready=false")
    summary = (f"status={status_value}, phase={phase}, "
               f"recovery={str(recovery_required).lower()}")
    if problems:
        fix = ""
        if recovery_required:
            fix = ("确认机器人物理停稳后重启 robot-voice；若仍锁定，停服务后"
                   "备份挪走 config/tour/tour_task_checkpoint.json 再启动"
                   "（开机最初 30 秒的任务核验阶段除外）")
        return FAIL, summary + "；" + "；".join(problems), \
            ", ".join(detail_parts), fix
    return PASS, summary, ", ".join(detail_parts), ""


def parse_iw_ap_interfaces(text):
    """Interface names in AP mode from ``iw dev`` output."""
    interfaces = []
    current = None
    for line in (text or "").splitlines():
        stripped = line.strip()
        match = re.match(r"Interface\s+(\S+)", stripped)
        if match:
            current = match.group(1)
            continue
        if current and re.match(r"type\s+AP\b", stripped):
            interfaces.append(current)
    return interfaces


def parse_nmcli_active(text):
    """Parse ``nmcli -t -f NAME,DEVICE,STATE con show --active``."""
    rows = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        fields = re.split(r"(?<!\\):", line)
        fields = [f.replace("\\:", ":") for f in fields]
        if len(fields) >= 2:
            rows.append({
                "name": fields[0],
                "device": fields[1],
                "state": fields[2] if len(fields) > 2 else "",
            })
    return rows


def parse_apt_hold(text):
    return {line.strip() for line in (text or "").splitlines() if line.strip()}


def parse_cloud_endpoints(text):
    """Parse 'host:port host:port' / comma separated endpoint lists."""
    endpoints = []
    for token in re.split(r"[\s,;]+", text or ""):
        token = token.strip().strip("'\"")
        match = re.fullmatch(r"([A-Za-z0-9_.\-]+):(\d{1,5})", token)
        if match and 1 <= int(match.group(2)) <= 65535:
            endpoint = (match.group(1), int(match.group(2)))
            if endpoint not in endpoints:
                endpoints.append(endpoint)
    return endpoints


def extract_cloud_endpoints_from_text(text):
    """Best-effort host:port extraction from params/log lines.

    Only lines that look like server configuration are considered, so
    unrelated addresses in a log do not become probe targets.
    """
    endpoints = []
    keywords = ("server", "host", "qwen", "tts", "cloud", "gateway",
                "服务器", "云端")
    for line in (text or "").splitlines():
        lowered = line.lower()
        if not any(word in lowered for word in keywords):
            continue
        for host, port in re.findall(
                r"([A-Za-z0-9_.\-]+\.[A-Za-z0-9_.\-]+|\d{1,3}(?:\.\d{1,3}){3})"
                r"[:\s]+(\d{2,5})\b", line):
            port = int(port)
            if 1 <= port <= 65535 and (host, port) not in endpoints:
                endpoints.append((host, port))
    return endpoints


def overall_status(checks):
    statuses = [c["status"] for c in checks]
    if FAIL in statuses:
        return FAIL
    if WARN in statuses:
        return WARN
    return PASS


def count_statuses(checks):
    counts = {"pass": 0, "warn": 0, "fail": 0, "skipped": 0}
    for check in checks:
        key = check["status"].lower()
        if key in counts:
            counts[key] += 1
    return counts


def core_failures(report):
    """Core-check failures that may trigger rollback."""
    return [c for c in report.get("checks", [])
            if c["id"] in CORE_CHECK_IDS and c["status"] == FAIL]


def render_text_summary(report) -> str:
    lines = [
        f"系统巡检报告（{report.get('checked_at', '')}）",
        f"主机：{report.get('hostname') or '-'}  "
        f"机型：{report.get('profile') or '-'}  "
        f"版本：{report.get('deployed_version') or '-'}"
        + (f"（commit {report['git_commit']}）"
           if report.get("git_commit") else ""),
        f"ROS_DOMAIN_ID：{report.get('ros_domain_id')}",
        f"总体：{report.get('overall_status')}  "
        f"PASS {report['counts']['pass']} / WARN {report['counts']['warn']}"
        f" / FAIL {report['counts']['fail']}"
        f" / SKIPPED {report['counts'].get('skipped', 0)}",
        "",
    ]
    category = None
    for check in report.get("checks", []):
        if check["category"] != category:
            category = check["category"]
            lines.append(f"[{category}]")
        lines.append(
            f"  {check['id']} {check['status']:<7} {check['name']}："
            f"{check['summary']}")
        if check.get("detail"):
            lines.append(f"      {check['detail']}")
        if check.get("fix_hint"):
            lines.append(f"      修复建议：{check['fix_hint']}")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# verification engine
# ----------------------------------------------------------------------
class VerifyEngine:
    """Run the A-G checks against one robot layout.

    ``runner(argv, timeout, env, cwd) -> (rc, stdout, stderr)`` and the
    probe callables are injectable so tests never touch a real robot.
    ``sandbox=True`` (dry-run) runs file checks against the sandbox
    tree and reports host-bound checks as SKIPPED.
    """

    def __init__(self, config, runner=None, sandbox=False,
                 proc_cmdlines=None, http_probe=None, tcp_probe=None,
                 machine=None, which=None, hostname=None, log=None,
                 disk_usage=None):
        self.config = config
        self.sandbox = sandbox
        self._runner = runner or self._default_runner
        self._proc_cmdlines = proc_cmdlines
        self._http_probe = http_probe or self._default_http_probe
        self._tcp_probe = tcp_probe or self._default_tcp_probe
        self._machine = machine or platform.machine
        self._which = which or shutil.which
        self._hostname = hostname or socket.gethostname
        self._log = log or (lambda line: None)
        self._disk_usage = disk_usage or shutil.disk_usage
        self._journal_cache = None
        self._robot_env_cache = None

    # -- plumbing -------------------------------------------------------
    @staticmethod
    def _default_runner(argv, timeout=10, env=None, cwd=None):
        # Own process group so a timeout kills children too (a hung
        # nmcli/ros2 must not leave orphans behind).
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                proc.kill()
            proc.communicate()
            raise
        return proc.returncode, (out or "")[-65536:], (err or "")[-65536:]

    def _run(self, argv, timeout=None, env=None, cwd=None):
        timeout = self._timeout() if timeout is None else timeout
        return self._runner(argv, timeout=timeout, env=env, cwd=cwd)

    def _timeout(self):
        value = getattr(self.config, "verify_command_timeout", 10.0)
        try:
            return max(1.0, min(10.0, float(value)))
        except (TypeError, ValueError):
            return 10.0

    @staticmethod
    def _default_http_probe(url, timeout=5):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            return exc.code, body

    @staticmethod
    def _default_tcp_probe(host, port, timeout=3):
        with socket.create_connection((host, port), timeout=timeout):
            return True

    def _result(self, check_id, status, summary, detail="", fix_hint="",
                requires_sudo=False):
        _, category, name, _ = _DEF_BY_ID[check_id]
        return {
            "id": check_id,
            "category": category,
            "name": name,
            "status": status,
            "summary": summary,
            "detail": detail,
            "fix_hint": fix_hint,
            "requires_sudo": bool(requires_sudo),
        }

    def _skipped(self, check_id, reason):
        return self._result(check_id, SKIPPED, reason)

    @property
    def _install(self) -> Path:
        return Path(self.config.install_dir)

    @property
    def _var_lib(self) -> Path:
        return Path(getattr(self.config, "var_lib_dir", "/var/lib/voicews"))

    @property
    def _home(self) -> Path:
        home = getattr(self.config, "home_dir", None)
        if home:
            return Path(home)
        if self.config.bashrc_path:
            return Path(self.config.bashrc_path).parent
        return Path.home()

    @property
    def _etc(self) -> Path:
        return Path(getattr(self.config, "etc_dir", "/etc"))

    def _robot_env(self) -> dict:
        if self._robot_env_cache is None:
            try:
                text = Path(self.config.robot_env_path).read_text(
                    encoding="utf-8", errors="replace")
                self._robot_env_cache = parse_key_value_info(text)
            except OSError:
                self._robot_env_cache = {}
        return self._robot_env_cache

    def _audio_api_enabled(self) -> bool:
        return self._robot_env().get("VOICEWS_LAUNCH_AUDIO_API") in ("1", "true")

    def _ros_domain_id(self):
        bashrc = self.config.bashrc_path or (self._home / ".bashrc")
        try:
            text = Path(bashrc).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return parse_ros_domain_id_text(text)

    def _ros_env(self):
        env = user_systemd_env()
        domain = self._ros_domain_id()
        if domain is not None:
            env["ROS_DOMAIN_ID"] = str(domain)
        env["VOICEWS_INSTALL_DIR"] = str(self._install)
        return env

    def _run_ros(self, argv, timeout=None):
        """Run a ros2 command with the voice message definitions loaded.

        Only the package local_setup is sourced (never the whole
        install/setup.bash).  The package name is assembled inside the
        shell script so this process's command line never contains the
        substrings the voice stop script pattern-kills.
        """
        script = (
            "source /opt/ros/humble/setup.bash 2>/dev/null || true; "
            "pkg=\"ros2_asr\"\"_service\"; "
            "f=\"$VOICEWS_INSTALL_DIR/install/$pkg/share/$pkg/"
            "local_setup.bash\"; "
            "[ -f \"$f\" ] && source \"$f\"; "
            "exec \"$@\""
        )
        return self._run(
            ["bash", "-c", script, "voicews-verify", *argv],
            timeout=timeout or 8, env=self._ros_env())

    # -- top level --------------------------------------------------------
    def verify(self, expected_version=None, only_ids=None) -> dict:
        self._journal_cache = None
        self._robot_env_cache = None
        wanted = [cid for cid in CHECK_IDS
                  if only_ids is None or cid in only_ids]
        budget = getattr(self.config, "verify_total_timeout", 180.0)
        started = time.monotonic()
        checks = []
        for cid in wanted:
            if budget and time.monotonic() - started > budget:
                checks.append(self._result(
                    cid, WARN,
                    f"巡检总时限（{budget:.0f} 秒）已到，该项未执行",
                    fix_hint="稍后单独重新巡检"))
                continue
            checks.append(self._run_check(cid, expected_version))
        version, commit = current_version(self._install)
        return {
            "schema_version": SCHEMA_VERSION,
            "checked_at": datetime.now().astimezone().isoformat(
                timespec="seconds"),
            "hostname": self._hostname(),
            "robot_hostname": self._hostname(),
            "profile": self.config.profile,
            "deployed_version": version,
            "git_commit": commit,
            "ros_domain_id": self._ros_domain_id(),
            "overall_status": overall_status(checks),
            "counts": count_statuses(checks),
            "checks": checks,
        }

    def _run_check(self, check_id, expected_version):
        if self.config.profile == "two_feet" \
                and check_id in TWO_FEET_SKIP_IDS:
            return self._skipped(
                check_id, "双足机型不适用（导览/热点链路为轮式专属），跳过")
        if self.sandbox and check_id in SANDBOX_SKIP_IDS:
            return self._skipped(
                check_id, "沙箱演练模式：该项需在真实机器人上检查，跳过")
        handler = getattr(self, f"_check_{check_id.lower()}")
        try:
            if check_id == "C1":
                return handler(expected_version)
            return handler()
        except subprocess.TimeoutExpired:
            level = _DEF_BY_ID[check_id][3]
            return self._result(
                check_id, level,
                f"检查超时（>{self._timeout():.0f} 秒），已跳过该项不阻塞巡检",
                detail="外部命令无响应，可能对应服务/驱动卡死",
                fix_hint="稍后重新巡检；若反复超时，查看该项对应服务日志")
        except Exception as exc:  # one bad check must not kill the report
            level = _DEF_BY_ID[check_id][3]
            return self._result(
                check_id, level, f"检查执行异常：{exc}",
                fix_hint="重新巡检；若持续异常请导出诊断日志联系维护人员")

    # -- A ----------------------------------------------------------------
    def _check_a1(self):
        arch = self._machine()
        root = self._install
        while not root.exists() and root.parent != root:
            root = root.parent
        try:
            free = self._disk_usage(root).free
        except OSError:
            free = None
        free_gb = free / 1024 ** 3 if free is not None else None
        detail = f"架构 {arch}；磁盘剩余 " + (
            f"{free_gb:.1f} GB" if free_gb is not None else "未知")
        if arch != "x86_64":
            return self._result(
                "A1", FAIL, f"架构为 {arch}，安装包只支持 x86_64", detail,
                "确认机型与安装包匹配，不要在错误架构上更新")
        if free_gb is not None and free_gb < 3:
            return self._result(
                "A1", WARN, f"磁盘剩余仅 {free_gb:.1f} GB（建议 > 8 GB）",
                detail,
                "清理旧备份或积压的 ~/.ros/log（勿删语音系统安装目录）")
        return self._result("A1", PASS, "架构与磁盘空间正常", detail)

    def _check_a2(self):
        problems = []
        for path in (Path(self.config.state_dir), self._var_lib):
            if not path.is_dir():
                problems.append(f"{path} 不存在")
            elif not os.access(path, os.W_OK):
                problems.append(f"{path} 当前用户不可写")
        if problems:
            user = self.config.robot_user
            return self._result(
                "A2", FAIL, "；".join(problems),
                fix_hint=(f"sudo mkdir -p {self._var_lib} "
                          f"{self.config.state_dir} && sudo chown -R "
                          f"{user}:{user} {self._var_lib} "
                          f"{self.config.state_dir}"),
                requires_sudo=True)
        return self._result(
            "A2", PASS, "状态与媒体目录存在且可写",
            f"{self.config.state_dir}、{self._var_lib}")

    def _check_a3(self):
        domain = self._ros_domain_id()
        if domain is None:
            return self._result(
                "A3", FAIL, "~/.bashrc 未解析到 export ROS_DOMAIN_ID=<数字>",
                fix_hint=("确认导航侧使用的 ROS_DOMAIN_ID 后写入 ~/.bashrc"
                          "（export ROS_DOMAIN_ID=<数字>）并重启 robot-voice，"
                          "否则语音与导航不在同一 ROS 域"))
        return self._result("A3", PASS, f"ROS_DOMAIN_ID={domain}",
                            "从 ~/.bashrc 最后一条生效 export 解析")

    # -- B ----------------------------------------------------------------
    def _check_b1(self):
        script = self._install / "check_runtime.sh"
        if not script.is_file():
            return self._result(
                "B1", FAIL, "安装目录缺少 check_runtime.sh",
                fix_hint="重新安装完整发布包后再巡检")
        rc, out, err = self._run(
            ["bash", "./check_runtime.sh"], cwd=str(self._install),
            env=user_systemd_env())
        payload = _extract_json_object(out) or _extract_json_object(err)
        if payload is not None:
            errors = payload.get("errors") or []
            if payload.get("success") is True and not errors and rc == 0:
                return self._result("B1", PASS, "运行依赖自检通过",
                                    "check_runtime.sh success=true")
            detail = "check_runtime.sh 返回 success=false"
            if errors:
                detail += "：" + "；".join(map(str, errors))[:400]
            return self._result(
                "B1", FAIL, "运行依赖自检未通过", detail,
                fix_hint=("sudo apt-get update && sudo apt-get install -y "
                          "python3-jsonschema python3-websocket"
                          "（必须用 apt 系统包，pip 装在 ~/.local 不算）"),
                requires_sudo=True)
        if rc == 0:
            return self._result("B1", PASS, "运行依赖自检通过",
                                "check_runtime.sh 退出码 0")
        tail = (out or err or "").strip().splitlines()
        return self._result(
            "B1", FAIL, "运行依赖自检未通过",
            tail[-1][:400] if tail else f"退出码 {rc}",
            fix_hint="查看 check_runtime.sh 输出补齐系统依赖",
            requires_sudo=True)

    def _check_b2(self):
        path = self._which("ffmpeg")
        if path:
            return self._result("B2", PASS, "ffmpeg 已安装", path)
        return self._result(
            "B2", WARN, "未找到 ffmpeg，App 上传 MP3 将返回 503",
            detail="503 code: audio_decoder_unavailable；WAV 上传不受影响",
            fix_hint="sudo apt-get update && sudo apt-get install -y ffmpeg",
            requires_sudo=True)

    # -- C ----------------------------------------------------------------
    def _check_c1(self, expected_version=None):
        version, commit = current_version(self._install)
        manifest_id = None
        build_time = None
        try:
            manifest = json.loads(
                (self._install / "manifest.json").read_text(
                    encoding="utf-8", errors="replace"))
            manifest_id = manifest.get("release_id")
            build_time = manifest.get("build_time")
        except (OSError, ValueError):
            pass
        detail = (f".deployed_version={version or '缺失'}；"
                  f"manifest release_id={manifest_id or '缺失'}；"
                  f"git_commit={commit or '-'}；build_time={build_time or '-'}")
        if not version or not manifest_id:
            return self._result(
                "C1", FAIL, "版本元数据缺失", detail,
                fix_hint="重新安装完整发布包，确认版本文件写入成功")
        if expected_version and version != expected_version:
            return self._result(
                "C1", FAIL,
                f"当前版本 {version} 与期望版本 {expected_version} 不一致",
                detail, fix_hint="确认更新是否真正完成，必要时重新更新")
        if version != manifest_id:
            return self._result(
                "C1", WARN,
                f".deployed_version（{version}）与 manifest（{manifest_id}）不一致",
                detail, fix_hint="可能是手工拷贝部署，建议用更新器重新安装一次")
        return self._result("C1", PASS, f"当前版本 {version}", detail)

    def _check_c2(self):
        env = user_systemd_env()
        service = self.config.service
        problems, warnings, notes = [], [], []
        rc, out, _ = self._run(
            ["systemctl", "--user", "is-active", service], env=env)
        active = rc == 0 and out.strip() == "active"
        notes.append(f"{service}={out.strip() or 'unknown'}")
        if not active:
            problems.append(f"{service} 未运行")
        rc, out, _ = self._run(
            ["systemctl", "--user", "is-enabled", service], env=env)
        enabled = out.strip() == "enabled"
        notes.append(f"enabled={out.strip() or 'unknown'}")
        if not enabled:
            problems.append(f"{service} 未设置开机自启")
        rc, out, _ = self._run(
            ["loginctl", "show-user", self.config.robot_user, "-p", "Linger"],
            env=env)
        linger = "Linger=yes" in out
        notes.append(out.strip() or "Linger=unknown")
        if rc == 0 and not linger:
            problems.append("Linger 未开启，无人登录时用户级服务无法开机自启")
        if self.config.profile == "wheel":
            rc, out, _ = self._run(
                ["systemctl", "is-active", "robot-eye-display"], env=env)
            eye = out.strip() or "not_installed_or_inactive"
            notes.append(f"robot-eye-display={eye}")
            if eye != "active":
                warnings.append("表情屏服务 robot-eye-display 未运行"
                                "（无屏机型可忽略）")
            rc, _, _ = self._run(
                ["tmux", "has-session", "-t", "ros_session"], env=env)
            notes.append("ros_session=" + ("running" if rc == 0 else "stopped"))
            if rc == 127:
                warnings.append("未找到 tmux，无法确认导航会话")
            elif rc != 0:
                problems.append("导航会话 ros_session 未启动")
        else:
            notes.append("robot-eye-display/ros_session：双足机型不检查")
        detail = "；".join(notes)
        if problems:
            return self._result(
                "C2", FAIL, "；".join(problems + warnings), detail,
                fix_hint=("bash /opt/robot/current/voice_system/"
                          "install_service.sh 后 systemctl --user restart "
                          "robot-voice；导航未起请检查 ros_session"))
        if warnings:
            return self._result("C2", WARN, "；".join(warnings), detail,
                                fix_hint="无屏机型可忽略表情屏提示")
        return self._result("C2", PASS, "服务运行与开机自启正常", detail)

    def _found_processes(self):
        if self._proc_cmdlines is not None:
            found = set()
            for entry in self._proc_cmdlines:
                if isinstance(entry, str) and "/" not in entry \
                        and " " not in entry:
                    found.add(entry)
                    continue
                parts = entry.split() if isinstance(entry, str) else entry
                for part in parts:
                    found.add(str(part).rsplit("/", 1)[-1])
            return found
        found = set()
        proc = Path("/proc")
        try:
            entries = list(proc.iterdir())
        except OSError:
            return found
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            for part in raw.split(b"\0"):
                if part:
                    found.add(part.decode("utf-8", "replace")
                              .rsplit("/", 1)[-1])
        return found

    def _check_c3(self):
        found = self._found_processes()
        ok, missing, recognition = evaluate_processes(
            found, profile=self.config.profile,
            audio_api_enabled=self._audio_api_enabled())
        detail = f"识别链路：{recognition}（以进程检测为准，不依赖节点列表缓存）"
        if ok and "半双工" in recognition and FULL_DUPLEX_PROCESS in found:
            return self._result(
                "C3", WARN, "核心进程存活，但半双工与全双工进程同时存在",
                detail, fix_hint="确认当前变体（voicews-cad/full）后重启服务，"
                                 "避免两套识别链路并行")
        if ok:
            return self._result("C3", PASS, "核心进程全部存活", detail)
        return self._result(
            "C3", FAIL, "核心进程缺失：" + "、".join(missing), detail,
            fix_hint=("查看 journalctl --user -u robot-voice -b 与 "
                      "logs/voice_system.log 定位未启动的节点"))

    # -- D ----------------------------------------------------------------
    def _check_d1(self):
        rc, out, err = self._run(["ss", "-ltn"])
        if rc != 0:
            return self._result(
                "D1", WARN if rc == 127 else FAIL,
                "无法读取监听端口（ss 执行失败）",
                (err or "").strip()[:200],
                fix_hint="确认 iproute2 已安装后重新巡检")
        listeners = parse_ss_listeners(out)
        problems, warnings, notes = [], [], []
        for port in (9090, 8091, 8092):
            addrs = listeners.get(port, [])
            notes.append(f"{port}={'/'.join(addrs) if addrs else '未监听'}")
        if 9090 not in listeners:
            problems.append("9090（rosbridge）未监听")
        audio_addrs = listeners.get(8091, [])
        if self._audio_api_enabled():
            if not audio_addrs:
                problems.append("8091（音频上传 API）未监听")
            elif not any(a in ("0.0.0.0", "*", "::") for a in audio_addrs):
                problems.append(
                    "8091 仅监听回环地址，手机/电脑无法跨机上传")
        elif not audio_addrs:
            warnings.append("8091 未监听（音频 API 未启用）")
        if self.config.profile == "wheel" and 8092 not in listeners:
            warnings.append("8092（表情屏）未监听，无屏机型可忽略")
        detail = "；".join(notes)
        fix = ""
        if any("8091" in p for p in problems):
            fix = ("在 robot.env 设置 TOUR_AUDIO_API_HTTP_HOST=0.0.0.0 "
                   "并 VOICEWS_LAUNCH_AUDIO_API=true 后重启 robot-voice")
        if problems:
            return self._result("D1", FAIL, "；".join(problems + warnings),
                                detail, fix_hint=fix)
        if warnings:
            return self._result("D1", WARN, "；".join(warnings), detail)
        return self._result("D1", PASS, "核心端口监听正常", detail)

    def _check_d2(self):
        catalog = self._var_lib / "tour-media" / "selected_catalog.json"
        catalog_ok = catalog.is_file()
        if not self._audio_api_enabled():
            if self.config.profile == "two_feet":
                return self._skipped("D2", "音频上传 API 未启用，双足机型跳过")
            return self._result(
                "D2", WARN, "音频上传 API 未启用",
                detail="503 code: audio_api_disabled",
                fix_hint=("robot.env 设置 VOICEWS_LAUNCH_AUDIO_API=true "
                          "后重启 robot-voice"))
        try:
            code, body = self._http_probe(
                "http://127.0.0.1:8091/api/tour_audio/uploads/test",
                timeout=5)
        except OSError as exc:
            return self._result(
                "D2", FAIL, f"8091 接口无响应（{exc}）",
                fix_hint=("bash /opt/robot/current/voice_system/"
                          "setup_tour_media.sh && systemctl --user restart "
                          "robot-voice"))
        payload = _extract_json_object(body) or {}
        probe_ok = code == 404 and payload.get("code") == "request_not_found"
        detail = (f"探活 HTTP {code} code={payload.get('code', '-')}；"
                  f"selected_catalog.json={'存在' if catalog_ok else '缺失'}")
        if probe_ok and catalog_ok:
            return self._result("D2", PASS, "8091 接口正常且媒体目录已初始化",
                                detail)
        problems = []
        if not probe_ok:
            problems.append("探活未返回预期的 404 request_not_found")
        if not catalog_ok:
            problems.append("selected_catalog.json 缺失（503 code: "
                            "audio_catalog_unavailable）")
        return self._result(
            "D2", FAIL, "；".join(problems), detail,
            fix_hint=("bash /opt/robot/current/voice_system/"
                      "setup_tour_media.sh && systemctl --user restart "
                      "robot-voice"))

    # -- E ----------------------------------------------------------------
    def _check_e1(self):
        script = self._install / "switch_tour_link.sh"
        problems, notes = [], []
        if not script.is_file():
            problems.append("缺少 switch_tour_link.sh")
        else:
            rc, out, err = self._run(
                ["bash", "./switch_tour_link.sh", "status"],
                cwd=str(self._install), env=user_systemd_env())
            text = (out or "") + (err or "")
            notes.append(text.strip().splitlines()[0][:120]
                         if text.strip() else f"退出码 {rc}")
            if "newlink" not in text:
                problems.append("当前导览链路不是 newlink")
        env_values = self._robot_env()
        for key in TOUR_ENV_KEYS:
            value = env_values.get(key)
            if not value:
                problems.append(f"robot.env 缺少 {key}")
            elif key in ("TOUR_LEGACY_TOPIC_DEBUG", "TOUR_MAP_AUTHORITY") \
                    and value not in ("true", "1"):
                problems.append(f"{key}={value}（期望 true）")
        checkpoint = (self._install / "config" / "tour"
                      / "tour_task_checkpoint.json")
        if checkpoint.is_file():
            try:
                data = json.loads(checkpoint.read_text(
                    encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                data = {}
            recovery = data.get("recovery") if isinstance(data, dict) else None
            if isinstance(data, dict) and (
                    _truthy(data.get("recovery_required"))
                    or (isinstance(recovery, dict)
                        and _truthy(recovery.get("required")))
                    or data.get("status") == 5):
                problems.append("导览任务检查点处于未关闭/恢复锁状态")
            else:
                notes.append("任务检查点存在且未见恢复锁标记")
        detail = "；".join(notes)
        if problems:
            return self._result(
                "E1", FAIL, "；".join(problems), detail,
                fix_hint=("bash /opt/robot/current/voice_system/"
                          "switch_tour_link.sh newlink"))
        return self._result("E1", PASS, "导览新链路配置齐全", detail)

    def _check_e2(self):
        bringup = self._home / "robot_public" / "bringup.sh"
        try:
            text = bringup.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return self._result(
                "E2", FAIL, f"未找到 {bringup}",
                fix_hint="确认导航启动脚本位置后重新巡检")
        count = text.count("ASR_SRV_SETUP=")
        if count >= 1:
            return self._result("E2", PASS,
                                f"bringup.sh 含 ASR_SRV_SETUP=（{count} 处）")
        return self._result(
            "E2", FAIL, "bringup.sh 未加载导览消息类型",
            detail="App 调用 /tour/control 可能报 service_unavailable",
            fix_hint=("bash /opt/robot/current/voice_system/"
                      "setup_rosbridge_env.sh（修改后需重启导航或机器人）"))

    def _check_e3(self):
        rc, out, err = self._run_ros(
            ["ros2", "topic", "echo", "--once", "/current_robot_status"],
            timeout=8)
        match = re.search(r"data:\s*(true|false)", out or "")
        if rc == 0 and match:
            return self._result(
                "E3", PASS, f"导航在线状态有响应（data: {match.group(1)}）")
        return self._result(
            "E3", FAIL, "6 秒内未收到 /current_robot_status",
            detail=(err or out or "").strip()[-300:],
            fix_hint=("检查导航是否启动完成、底盘里程计与 laser_mapping；"
                      "可用 tmux capture-pane 查看 ros_session 日志"))

    def _check_e4(self):
        rc, out, err = self._run_ros(
            ["ros2", "topic", "echo", "--once",
             "--qos-durability", "transient_local",
             "--field", "data", "/tour/state"], timeout=8)
        state = parse_tour_state(out) if rc == 0 else None
        if state is None:
            return self._result(
                "E4", FAIL, "未能收到或解析 /tour/state",
                detail=(err or out or "").strip()[-300:],
                fix_hint="确认 tour_guide_node 正常运行后重新巡检")
        status, summary, detail, fix = evaluate_tour_state(state)
        return self._result("E4", status, summary, detail, fix_hint=fix)

    def _check_e5(self):
        env = self._ros_env()
        env["VOICEWS_SRV_TYPE"] = "ros2_asr" + "_service/srv/JsonCommand"
        script = (
            "source /opt/ros/humble/setup.bash 2>/dev/null || true; "
            "pkg=\"ros2_asr\"\"_service\"; "
            "f=\"$VOICEWS_INSTALL_DIR/install/$pkg/share/$pkg/"
            "local_setup.bash\"; "
            "[ -f \"$f\" ] && source \"$f\"; "
            "exec ros2 service call /tour/control \"$VOICEWS_SRV_TYPE\" "
            "\"{data: '{\\\"operation\\\":\\\"query\\\","
            "\\\"request_id\\\":\\\"updater-check-1\\\"}'}\""
        )
        rc, out, err = self._run(
            ["bash", "-c", script], timeout=8, env=env)
        text = (out or "") + (err or "")
        success = bool(re.search(r"success\s*[:=]\s*(True|true)", text))
        accepted = bool(re.search(r'"accepted"\s*:\s*true', text)) \
            or "accepted=True" in text or "accepted: true" in text
        if rc == 0 and success and accepted:
            return self._result(
                "E5", PASS, "/tour/control query 成功（success/accepted）")
        return self._result(
            "E5", FAIL, "/tour/control query 未成功",
            detail=text.strip()[-300:],
            fix_hint="tour_guide_node 可能未正常启动或线程阻塞，查看其日志")

    def _check_e6(self):
        snapshot = self._var_lib / "tour-map" / "snapshot.json"
        types = self._var_lib / "tour-map" / "snapshot.json.types.json"
        missing = [p.name for p in (snapshot, types) if not p.is_file()]
        detail = ""
        if getattr(self.config, "verify_migrate_preview", False) \
                and not self.sandbox:
            pkg = "ros2_asr" + "_service"
            tool = (self._install / "install" / pkg / "share" / pkg
                    / "tools" / "tour_migrate_to_map.py")
            if tool.is_file():
                rc, out, err = self._run(
                    ["python3", str(tool)], timeout=self._timeout(),
                    env=user_systemd_env())
                tail = ((out or err or "").strip().splitlines() or [""])[-1]
                detail = f"迁移预览（只读）：{tail[:200]}"
        if missing:
            return self._result(
                "E6", WARN, "地图点快照缺失：" + "、".join(missing), detail,
                fix_hint="在 App 地图页选用一次当前地图即可触发生成快照")
        return self._result("E6", PASS, "地图点快照与类型映射存在", detail)

    # -- F ----------------------------------------------------------------
    def _journal(self):
        if self._journal_cache is None:
            rc, out, err = self._run(
                ["journalctl", "--user", "-u", self.config.service,
                 "-b", "--no-pager"], timeout=self._timeout(),
                env=user_systemd_env())
            self._journal_cache = (rc, out or "", err or "")
        return self._journal_cache

    def _check_f1(self):
        rc, out, err = self._journal()
        if rc != 0 or not out.strip():
            return self._result(
                "F1", WARN, "未能读取 robot-voice 本次启动日志",
                detail=(err or "").strip()[-200:],
                fix_hint="确认用户级 journal 可用后重新巡检")
        keywords = ("本机配置文件", "蓝牙麦克风", "USB 声卡", "叠加机型参数",
                    "关键词检测模型加载成功", "麦克风已打开，唤醒检测运行中")
        found = [word for word in keywords if word in out]
        errors = [line for line in out.splitlines()
                  if re.search(r"error|traceback|failed|died", line, re.I)]
        detail = "已见关键字：" + ("、".join(found) or "无")
        if errors:
            detail += "；最近报错：" + " | ".join(
                line.strip()[-160:] for line in errors[-3:])
        if "麦克风已打开，唤醒检测运行中" not in out:
            return self._result(
                "F1", FAIL, "日志未见「麦克风已打开，唤醒检测运行中」",
                detail,
                fix_hint="检查麦克风/声卡连接与 robot.env 音频配置后重启服务")
        if "关键词检测模型加载成功" not in out:
            return self._result(
                "F1", WARN, "唤醒检测运行中，但未见模型加载成功关键字",
                detail)
        return self._result("F1", PASS, "唤醒模型与麦克风就绪", detail)

    def _cloud_endpoints(self):
        endpoints = []
        configured = getattr(self.config, "cloud_endpoints", None) or []
        for item in configured:
            endpoints.extend(parse_cloud_endpoints(str(item)))
        for source in (self._robot_env(),):
            for key in ("VOICEWS_CLOUD_ENDPOINTS", "CLOUD_ENDPOINTS"):
                if source.get(key):
                    endpoints.extend(parse_cloud_endpoints(source[key]))
        if endpoints:
            return list(dict.fromkeys(endpoints))
        pkg = "ros2_asr" + "_service"
        candidates = (
            self._install / "config" / "profile_params.yaml",
            self._install / "install" / pkg / "share" / pkg
            / "config" / "profile_params.yaml",
        )
        for path in candidates:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            endpoints.extend(extract_cloud_endpoints_from_text(text))
        if not endpoints and not self.sandbox:
            _, journal, _ = self._journal()
            lines = [line for line in journal.splitlines()
                     if "服务器" in line or "[Qwen]" in line or "[TTS]" in line]
            endpoints.extend(
                extract_cloud_endpoints_from_text("\n".join(lines)))
        return list(dict.fromkeys(endpoints))

    def _check_f2(self):
        endpoints = self._cloud_endpoints()
        if not endpoints:
            return self._result(
                "F2", WARN, "未配置云端服务地址，跳过连通性探测",
                detail=("巡检不会硬编码云端地址；可在 robot.env 设置 "
                        "VOICEWS_CLOUD_ENDPOINTS=host:port,host:port"),
                fix_hint="如需联网对话/TTS，请在本机配置云端端点后重新巡检")
        results = []
        unreachable = 0
        for index, (host, port) in enumerate(endpoints, 1):
            try:
                self._tcp_probe(host, port, timeout=3)
                results.append(f"端点{index} :{port} 可达")
            except OSError:
                unreachable += 1
                results.append(f"端点{index} :{port} 不可达")
        detail = "；".join(results) + "（地址来自本机配置，报告中已隐藏主机）"
        if unreachable:
            return self._result(
                "F2", WARN,
                f"云端端点 {unreachable}/{len(endpoints)} 不可达", detail,
                fix_hint=("检查机器人外网/WiFi；开机瞬间偶发连接失败时，"
                          "网络恢复后可重启 robot-voice 刷新唤醒应答缓存"))
        return self._result("F2", PASS, "云端端点 TCP 连通", detail)

    # -- G ----------------------------------------------------------------
    def _check_g1(self):
        rc, out, err = self._run(["iw", "dev"])
        if rc != 0:
            return self._result(
                "G1", WARN if rc == 127 else FAIL,
                "无法读取无线接口（iw 执行失败）",
                detail=(err or "").strip()[-200:],
                fix_hint="确认 iw 已安装、无线网卡被系统识别")
        ap_interfaces = parse_iw_ap_interfaces(out)
        if not ap_interfaces:
            return self._result(
                "G1", FAIL, "未找到 type AP 的无线接口，热点未真正广播",
                fix_hint="检查热点连接是否激活、网卡驱动是否正常（见 G2）")
        rc, out, err = self._run(
            ["nmcli", "-t", "-f", "NAME,DEVICE,STATE",
             "con", "show", "--active"])
        if rc != 0:
            return self._result(
                "G1", FAIL, "nmcli 查询激活连接失败",
                detail=(err or "").strip()[-200:])
        active = parse_nmcli_active(out)
        problems, notes = [], []
        for iface in ap_interfaces:
            conn = next((row for row in active if row["device"] == iface),
                        None)
            if conn is None:
                problems.append(f"AP 接口 {iface} 无对应激活连接")
                continue
            rc, addr_out, _ = self._run(
                ["nmcli", "-g", "ipv4.addresses", "con", "show", conn["name"]])
            addresses = addr_out.strip()
            notes.append(f"{iface} 连接 {conn['name']} 地址 {addresses or '未知'}")
            if "10.42.0.1/24" not in addresses:
                problems.append(
                    f"热点连接 {conn['name']} 地址不是 10.42.0.1/24")
        detail = "；".join(notes)
        if problems:
            return self._result(
                "G1", FAIL, "；".join(problems), detail,
                fix_hint="把热点连接 IPv4 地址改为 10.42.0.1/24 后重新激活")
        return self._result("G1", PASS, "热点 AP 接口与地址正常", detail)

    def _check_g2(self):
        problems, notes = [], []
        try:
            rc, out, err = self._run(["nmcli", "dev", "status"], timeout=5)
            if rc != 0:
                problems.append("nmcli dev status 执行失败")
                notes.append((err or "").strip()[-160:])
            else:
                notes.append("nmcli 5 秒内正常返回")
        except subprocess.TimeoutExpired:
            problems.append("nmcli 5 秒内无响应，疑似网卡驱动卡死")
        rc, out, err = self._run(
            ["journalctl", "-k", "-b", "--no-pager"])
        hits = [line for line in (out or "").splitlines()
                if any(word.lower() in line.lower()
                       for word in DRIVER_HANG_KEYWORDS)]
        if hits:
            problems.append("内核日志出现驱动卡死/崩溃关键字")
            notes.append(" | ".join(line.strip()[-160:] for line in hits[-3:]))
        detail = "；".join(n for n in notes if n)
        if problems:
            return self._result(
                "G2", FAIL, "；".join(problems), detail,
                fix_hint=("检查无线网卡与当前内核兼容性；Message too long "
                          "通常说明热点网卡驱动与内核版本不兼容"))
        return self._result("G2", PASS, "网卡驱动无卡死迹象", detail)

    def _check_g3(self):
        problems, notes = [], []
        notes.append(f"内核 {platform.release()}")
        rc, out, _ = self._run(["apt-mark", "showhold"])
        holds = parse_apt_hold(out) if rc == 0 else set()
        missing = [pkg for pkg in KERNEL_HOLD_PACKAGES if pkg not in holds]
        if missing:
            problems.append("内核包未锁定：" + "、".join(missing))
        else:
            notes.append("内核 HWE 三包已 hold")
        auto = self._etc / "apt" / "apt.conf.d" / "20auto-upgrades"
        try:
            auto_text = auto.read_text(encoding="utf-8", errors="replace")
        except OSError:
            auto_text = ""
        if not re.search(r'Unattended-Upgrade\s+"0"', auto_text):
            problems.append("20auto-upgrades 未关闭自动升级")
        else:
            notes.append("自动升级已关闭")
        grub = self._etc / "default" / "grub"
        try:
            for line in grub.read_text(
                    encoding="utf-8", errors="replace").splitlines():
                if line.startswith("GRUB_DEFAULT="):
                    notes.append(line.strip())
                    break
        except OSError:
            pass
        detail = "；".join(notes)
        if problems:
            return self._result(
                "G3", WARN, "；".join(problems), detail,
                fix_hint=("sudo apt-mark hold " + " ".join(KERNEL_HOLD_PACKAGES)
                          + "；并把 20auto-upgrades 中 "
                            "Unattended-Upgrade 设为 \"0\"，"
                            "防止自动升级内核导致热点驱动失效"),
                requires_sudo=True)
        return self._result("G3", PASS, "内核与自动更新防护正常", detail)


def verify_with_core_poll(engine: VerifyEngine, expected_version=None,
                          timeout=60.0, interval=5.0, sleep=time.sleep,
                          progress=None) -> dict:
    """Poll core checks after an update, then run the full report.

    Core items get a bounded window to come up (nodes, WiFi, audio API)
    before a final judgement; the full report is always produced once
    at the end so non-core problems are visible either way.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        core_report = engine.verify(
            expected_version=expected_version, only_ids=CORE_CHECK_IDS)
        failures = core_failures(core_report)
        if not failures or time.monotonic() >= deadline:
            break
        if progress:
            progress("核心检查未就绪：" + "、".join(
                c["id"] for c in failures) + "，等待后复查…")
        sleep(min(interval, max(0.0, deadline - time.monotonic())))
    return engine.verify(expected_version=expected_version)


def mock_report(profile="wheel", scenario="new_version",
                deployed_version="20261214_103000") -> dict:
    """Simulated inspection report with a PASS/WARN/FAIL mix."""
    statuses = {cid: PASS for cid in CHECK_IDS}
    summaries = {}
    for cid in ("B2", "E6", "G3"):
        statuses[cid] = WARN
    summaries.update({
        "B2": "未找到 ffmpeg，App 上传 MP3 将返回 503（模拟）",
        "E6": "地图点快照缺失（模拟）",
        "G3": "内核包未锁定（模拟）",
        "F2": "云端端点 TCP 连通（模拟，地址已隐藏）",
    })
    if scenario == "health_fail":
        statuses["C3"] = FAIL
        summaries["C3"] = "核心进程缺失：wakeup_node（模拟）"
    if profile == "two_feet":
        for cid in TWO_FEET_SKIP_IDS:
            statuses[cid] = SKIPPED
            summaries[cid] = "双足机型不适用（模拟）"
    checks = []
    for cid, category, name, _ in CHECK_DEFS:
        checks.append({
            "id": cid,
            "category": category,
            "name": name,
            "status": statuses[cid],
            "summary": summaries.get(cid, f"{name}正常（模拟）"),
            "detail": "模拟巡检数据，未触碰真实机器人",
            "fix_hint": "见 README 巡检修复说明（模拟）"
            if statuses[cid] in (WARN, FAIL) else "",
            "requires_sudo": cid in ("B2", "G3"),
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "hostname": "mock-robot",
        "robot_hostname": "mock-robot",
        "profile": profile,
        "deployed_version": deployed_version,
        "git_commit": "b8d1059",
        "ros_domain_id": 42,
        "overall_status": overall_status(checks),
        "counts": count_statuses(checks),
        "checks": checks,
    }
