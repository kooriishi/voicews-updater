"""Service control, tour-state guard and post-update health checks."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import robot_env_value

CORE_NODES = (
    "wakeup_node",
    "asr_offline_record_node",
    "speech_recognition_node",
    "command_recognition_node",
    "subscribe_node",
    "playback_volume_node",
)


def user_systemd_env() -> dict:
    env = dict(os.environ)
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    env["XDG_RUNTIME_DIR"] = runtime
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    return env


def parse_ros_domain_id(bashrc_path):
    """ROS_DOMAIN_ID comes from the robot user's ~/.bashrc, never /etc."""
    try:
        text = Path(bashrc_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = None
    for match in re.finditer(
        r"^\s*(?:export\s+)?ROS_DOMAIN_ID=[^0-9\n]*([0-9]+)", text, re.MULTILINE
    ):
        found = match.group(1)
    return found


def parse_tour_status(text: str):
    """Extract a tour status integer from ros2 topic echo output."""
    if not text:
        return None
    match = re.search(r"data:\s*(-?\d+)", text)
    if match:
        return int(match.group(1))
    stripped = text.strip()
    if re.fullmatch(r"-?\d+", stripped):
        return int(stripped)
    return None


class HealthChecker:
    def __init__(self, config, runner=None, log=None):
        self.config = config
        self._runner = runner or self._default_runner
        self._log = log or (lambda line: None)

    @staticmethod
    def _default_runner(argv, timeout=30, env=None, cwd=None):
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            env=env, cwd=cwd, stdin=subprocess.DEVNULL,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _run(self, argv, timeout=30, env=None, cwd=None):
        try:
            return self._runner(argv, timeout=timeout, env=env, cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 255, "", str(exc)

    # -- service ----------------------------------------------------------
    def service_active(self) -> bool:
        rc, out, _ = self._run(
            ["systemctl", "--user", "is-active", self.config.service],
            timeout=10, env=user_systemd_env(),
        )
        return rc == 0 and out.strip() == "active"

    def service_exists(self) -> bool:
        rc, _, _ = self._run(
            ["systemctl", "--user", "cat", f"{self.config.service}.service"],
            timeout=10, env=user_systemd_env(),
        )
        return rc == 0

    def stop_service(self):
        env = user_systemd_env()
        self._run(
            ["systemctl", "--user", "stop", self.config.service],
            timeout=45, env=env,
        )
        stop_script = Path(self.config.install_dir) / "stop.sh"
        if stop_script.is_file():
            # Run via a relative path so our command line never carries the
            # substrings the stop script pattern-kills.
            self._run(
                ["bash", "./stop.sh"], timeout=45, env=env,
                cwd=str(self.config.install_dir),
            )

    def start_service(self) -> bool:
        env = user_systemd_env()
        if self.service_exists():
            rc, _, err = self._run(
                ["systemctl", "--user", "restart", self.config.service],
                timeout=45, env=env,
            )
            if rc != 0:
                self._log(f"重启 {self.config.service} 失败：{err.strip()}")
            return rc == 0
        # No unit installed: temporary start via a relative path (see above).
        start_script = Path(self.config.install_dir) / "start.sh"
        if start_script.is_file():
            try:
                subprocess.Popen(
                    ["bash", "./start.sh"], cwd=str(self.config.install_dir),
                    env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._log("未找到 systemd 服务，已临时启动语音系统（重启后不会自动运行）")
                return True
            except OSError as exc:
                self._log(f"临时启动语音系统失败：{exc}")
        return False

    # -- tour guard ---------------------------------------------------------
    def tour_status(self) -> dict:
        """Return {status: idle|busy|paused|unknown|stopped, value, label}.

        Unknown is reported honestly as unknown; it is never dressed up as
        idle.  A stopped voice service means no tour can be running.
        """
        if self.config.tour_check == "off":
            return {"status": "unknown", "value": None,
                    "label": "未检查（已在配置中关闭导览互斥检查）"}
        if not self.service_active():
            return {"status": "stopped", "value": None,
                    "label": "语音服务未运行（可安全更新）"}
        domain = parse_ros_domain_id(self.config.bashrc_path)
        env = user_systemd_env()
        if domain is not None:
            env["ROS_DOMAIN_ID"] = domain
        rc, out, _ = self._run(
            ["ros2", "topic", "echo", "--once", "/tour_status"],
            timeout=5, env=env,
        )
        value = parse_tour_status(out) if rc == 0 else None
        if value == 1:
            return {"status": "busy", "value": 1, "label": "正在导览中"}
        if value == 2:
            return {"status": "paused", "value": 2, "label": "导览暂停中"}
        if value is not None:
            return {"status": "idle", "value": value, "label": "空闲（可安全更新）"}
        return {"status": "unknown", "value": None,
                "label": "未知（未能确认导览状态，请确认机器人没有在导览）"}

    # -- runtime / nodes / audio -------------------------------------------
    def check_runtime(self, directory) -> tuple:
        """Run the release's own check_runtime.sh; return (ok, detail)."""
        directory = Path(directory)
        script = directory / "check_runtime.sh"
        if not script.is_file():
            return False, "安装包缺少 check_runtime.sh，无法校验运行环境"
        rc, out, err = self._run(
            ["bash", "./check_runtime.sh"], timeout=120, cwd=str(directory),
            env=user_systemd_env(),
        )
        payload = _extract_json(out) or _extract_json(err)
        if payload is not None:
            if payload.get("success") is True:
                return True, "运行环境校验通过"
            errors = payload.get("errors") or []
            return False, "运行环境校验未通过：" + ("；".join(map(str, errors)) or "未知错误")
        if rc == 0:
            return True, "运行环境校验通过"
        tail = (out or err or "").strip().splitlines()
        return False, "运行环境校验未通过：" + (tail[-1] if tail else f"退出码 {rc}")

    def running_nodes(self) -> set:
        """Core node names found in /proc cmdlines (no pgrep patterns)."""
        wanted = set(CORE_NODES) | {"tour_guide_node"}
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
            parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
            for part in parts:
                base = part.rsplit("/", 1)[-1]
                if base in wanted:
                    found.add(base)
        return found

    def required_nodes(self) -> tuple:
        if self.config.profile == "wheel":
            return CORE_NODES + ("tour_guide_node",)
        return CORE_NODES

    def audio_api_ok(self) -> tuple:
        """8091 audio upload API: a 404 JSON proves it is listening."""
        if robot_env_value(self.config, "VOICEWS_LAUNCH_AUDIO_API") != "1":
            return True, "未启用音频上传 API，跳过检查"
        url = "http://127.0.0.1:8091/api/tour_audio/uploads/test"
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                return False, f"音频上传 API 返回了意外的 {resp.status}"
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            if exc.code == 404 and _extract_json(body) is not None:
                return True, "音频上传 API 正常监听"
            return False, f"音频上传 API 返回 {exc.code}，不是预期的 404 JSON"
        except OSError as exc:
            return False, f"音频上传 API 无响应（{exc}）"

    # -- combined wait --------------------------------------------------------
    def wait_healthy(self, timeout=None, interval=None, sleep=time.sleep,
                     progress=None) -> tuple:
        """Wait until the voice system is healthy; return (ok, detail)."""
        timeout = self.config.health_timeout if timeout is None else timeout
        interval = self.config.health_interval if interval is None else interval
        deadline = time.monotonic() + timeout
        runtime_checked = False
        detail = "等待语音服务启动"
        while True:
            problems = []
            if not self.service_active():
                problems.append(f"{self.config.service} 服务未运行")
            else:
                if not runtime_checked:
                    ok, runtime_detail = self.check_runtime(self.config.install_dir)
                    runtime_checked = True
                    if not ok:
                        return False, runtime_detail
                missing = [n for n in self.required_nodes()
                           if n not in self.running_nodes()]
                if missing:
                    problems.append("核心进程未就绪：" + "、".join(missing))
                else:
                    audio_ok, audio_detail = self.audio_api_ok()
                    if not audio_ok:
                        problems.append(audio_detail)
            if not problems:
                return True, "语音系统运行正常"
            detail = "；".join(problems)
            if time.monotonic() >= deadline:
                return False, f"健康检查超时（{int(timeout)} 秒）：{detail}"
            if progress:
                progress(detail)
            sleep(interval)


def _extract_json(text):
    if not text:
        return None
    text = text.strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    return value
            except ValueError:
                continue
    return None
