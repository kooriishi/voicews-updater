"""Update engine: state machine orchestration, mock and dry-run drivers.

Safety order is fixed: preflight -> download to stage -> verify stage ->
only then stop the service, back up, apply, restart and health-check.
Failures before APPLYING leave the running version untouched; failures in
APPLYING / HEALTH_CHECKING trigger an automatic rollback.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .config import current_version
from .connection import MockServerConnection, ServerConnection, ServerConnectionError
from .fsync import list_backups, make_backup, prune_backups, seed_stage, sync_tree
from .health import HealthChecker
from .sources import Release, RsyncSource, SourceError, resolve_local_release
from .state import BusyError, State, StateMachine
from .verify import (VerifyEngine, core_failures, mock_report,
                     verify_with_core_poll)
from .util import is_safe_backup_name

MOCK_SCENARIOS = ("new_version", "up_to_date", "tour_busy", "offline", "health_fail")


class UpdateError(RuntimeError):
    """User-facing failure with a Chinese explanation."""


class UpdaterEngine:
    def __init__(self, config, mode="normal", mock_scenario="new_version",
                 sleep=time.sleep, mock_delay=0.15, health=None, source=None,
                 connection=None, verifier=None):
        if mode not in ("normal", "mock", "dry-run"):
            raise ValueError(f"未知模式：{mode}")
        if mock_scenario not in MOCK_SCENARIOS:
            raise ValueError(f"未知 mock 场景：{mock_scenario}")
        self.config = config
        self.mode = mode
        self.mock_scenario = mock_scenario
        self._sleep = sleep
        self._mock_delay = mock_delay
        self.machine = StateMachine()
        self.health = health or HealthChecker(config, log=self.machine.log)
        if connection is not None:
            self.connection = connection
        elif mode == "mock":
            self.connection = MockServerConnection(log=self.machine.log)
        else:
            self.connection = ServerConnection(log=self.machine.log)
        self.source = source or RsyncSource(
            config, connection=self.connection, log=self.machine.log)
        self.verifier = verifier or VerifyEngine(
            config, sandbox=(mode == "dry-run"), log=self.machine.log)
        self.verify_report = None
        self._verify_running = False
        self.latest = None          # Release or None
        self.latest_error = None
        self._service = {"active": False, "label": "未知"}
        self._tour = {"status": "unknown", "value": None, "label": "尚未检查"}
        self._mock_current = "20261210_165748"
        self._mock_latest = "20261214_103000"
        if mode == "dry-run":
            self._ensure_sandbox_fixture()

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------
    def status(self) -> dict:
        snap = self.machine.snapshot()
        if self.mode == "mock":
            current, commit = self._mock_current, "a7c9048"
            backups = [{"name": f"voice_system_{self._mock_current}_20261214090000",
                        "version": self._mock_current, "mtime": 0}]
            disk_free = 42 * 1024 ** 3
        else:
            current, commit = current_version(self.config.install_dir)
            backups = list_backups(self.config)
            disk_free = self._disk_free()
        latest = self.latest.public() if self.latest else None
        update_available = bool(
            latest and current and latest["version"] != current
        ) or bool(latest and not current)
        tour_busy = self._tour["status"] in ("busy", "paused")
        snap.update({
            "mode": self.mode,
            "mock_scenario": self.mock_scenario if self.mode == "mock" else None,
            "profile": self.config.profile,
            "profile_label": self.config.profile_label,
            "variant": self.config.variant,
            "current_version": current,
            "current_commit": commit,
            "service": self._service,
            "tour": self._tour,
            "latest": latest,
            "latest_error": self.latest_error,
            "update_available": update_available,
            "disk_free_bytes": disk_free,
            "backups": backups,
            "connection": {
                **self.connection.status(),
                "presets": self.config.server_presets(),
                "default_user": self.config.server_user,
                "default_port": self.config.server_port,
                "required": self.mode != "dry-run",
            },
            "can_update": bool(latest) and not tour_busy and not snap["busy"]
            and (self.mode == "dry-run" or self.connection.connected
                 or (latest and latest.get("source") == "local")),
            "can_rollback": bool(backups) and not snap["busy"],
            "verify_report": self.verify_report,
            "verify_running": self._verify_running,
        })
        return snap

    def _disk_free(self):
        for path in (self.config.install_dir, self.config.backup_dir,
                     self.config.stage_dir, Path("/tmp")):
            try:
                return shutil.disk_usage(path).free
            except OSError:
                continue
        return None

    # ------------------------------------------------------------------
    # server connection (password once, then ControlMaster reuse)
    # ------------------------------------------------------------------
    def connect_server(self, host, user, port, password) -> dict:
        """Connect to the release server; password is never stored."""
        try:
            self.connection.connect(host, user, port, password)
        finally:
            password = None
        self.machine.log("服务器连接已建立，可以检查更新了")
        return self.status()

    def disconnect_server(self) -> dict:
        self.connection.disconnect()
        return self.status()

    # ------------------------------------------------------------------
    # post-update verification / system inspection (read-only)
    # ------------------------------------------------------------------
    def verify(self, expected_version=None) -> dict:
        """Manual inspection; never changes services or config."""
        with self.machine.begin_operation():
            report = self._run_verify(expected_version=expected_version)
            return report

    def _run_verify(self, expected_version=None, poll_core=False) -> dict:
        self._verify_running = True
        self.machine.log("正在运行系统巡检（只读检查，不重启服务）…")
        try:
            if self.mode == "mock":
                self._sleep(self._mock_delay)
                report = mock_report(
                    profile=self.config.profile,
                    scenario=self.mock_scenario,
                    deployed_version=self._mock_current)
            elif poll_core and self.mode == "normal":
                report = verify_with_core_poll(
                    self.verifier,
                    expected_version=expected_version,
                    timeout=self.config.verify_poll_timeout,
                    interval=self.config.verify_poll_interval,
                    sleep=self._sleep,
                    progress=lambda msg: self.machine.set_progress(95, msg))
            else:
                report = self.verifier.verify(
                    expected_version=expected_version)
            self.verify_report = report
            counts = report["counts"]
            self.machine.log(
                f"系统巡检完成：总体 {report['overall_status']}"
                f"（PASS {counts['pass']} / WARN {counts['warn']}"
                f" / FAIL {counts['fail']}"
                f" / SKIPPED {counts.get('skipped', 0)}）")
            return report
        finally:
            self._verify_running = False

    # ------------------------------------------------------------------
    # check
    # ------------------------------------------------------------------
    def check(self) -> dict:
        with self.machine.begin_operation():
            self.machine.transition(State.CHECKING, "正在检查当前版本与服务器最新版本…")
            try:
                if self.mode == "mock":
                    self._refresh_mock_local_state()
                    if not self.connection.connected:
                        self.latest = None
                        self.latest_error = (
                            "尚未连接更新服务器：请先在上方选择服务器 IP "
                            "并输入密码连接（模拟：任意非空密码），"
                            "或使用 U 盘/本地目录更新")
                        self.machine.log(self.latest_error)
                    else:
                        self._mock_check()
                elif self.mode == "dry-run":
                    self._refresh_local_state(simulated=True)
                    release = resolve_local_release(self._sandbox_release_root())
                    self.latest = release
                    self.latest_error = None
                    self.machine.log(f"沙箱最新版本：{release.version}")
                else:
                    self._refresh_local_state()
                    if not self.connection.is_alive():
                        self.latest = None
                        self.latest_error = (
                            "尚未连接更新服务器：请先在上方选择服务器 IP "
                            "并输入密码连接，或插入 U 盘使用离线更新")
                        self.machine.log(self.latest_error)
                    else:
                        try:
                            self.latest = self.source.probe_latest()
                            self.latest_error = None
                            self.machine.log(f"服务器最新版本：{self.latest.version}")
                        except SourceError as exc:
                            self.latest = None
                            self.latest_error = str(exc)
                            self.machine.log(f"检查服务器版本失败：{exc}")
                self.machine.transition(State.READY, self._ready_message())
            except Exception as exc:  # keep UI alive with a clear message
                self.machine.fail(f"检查失败：{exc}")
            return self.status()

    def _ready_message(self) -> str:
        if self._tour["status"] in ("busy", "paused"):
            return "机器人正在导览中，请先结束导览后再更新"
        if self.latest is None:
            return self.latest_error or "暂时无法确认服务器最新版本，可使用 U 盘/本地目录更新"
        current, _ = (self._mock_current, None) if self.mode == "mock" \
            else current_version(self.config.install_dir)
        if current == self.latest.version:
            return "当前已是最新版本"
        return f"发现新版本 {self.latest.version}，可以一键更新"

    def _refresh_local_state(self, simulated=False):
        if simulated:
            self._service = {"active": True, "label": "正常运行中（沙箱模拟）"}
            self._tour = {"status": "idle", "value": 0, "label": "空闲（沙箱模拟）"}
            return
        active = self.health.service_active()
        self._service = {
            "active": active,
            "label": "正常运行中" if active else "未运行",
        }
        self._tour = self.health.tour_status()

    def _refresh_mock_local_state(self):
        self._service = {"active": True, "label": "正常运行中（模拟）"}
        if self.mock_scenario == "tour_busy":
            self._tour = {"status": "busy", "value": 1, "label": "正在导览中（模拟）"}
        else:
            self._tour = {"status": "idle", "value": 0, "label": "空闲（模拟）"}

    def _mock_check(self):
        self._sleep(self._mock_delay)
        scenario = self.mock_scenario
        self._refresh_mock_local_state()
        if scenario == "offline":
            self.latest = None
            self.latest_error = "无法连接更新服务器，请检查 WiFi 或插入 U 盘使用离线更新（模拟）"
            return
        version = self._mock_current if scenario == "up_to_date" else self._mock_latest
        self.latest = Release(
            version=version,
            info={"profile": self.config.profile, "commit": "b8d1059",
                  "branch": "main", "wakeword": "模拟唤醒词",
                  "uploaded_at": "2026-12-14 10:30:00"},
            source="remote",
            versions=[version, self._mock_current],
        )
        self.latest_error = None

    # ------------------------------------------------------------------
    # update
    # ------------------------------------------------------------------
    def update(self, source_type="remote", local_path=None, version=None) -> dict:
        with self.machine.begin_operation():
            if source_type == "remote" and self.mode != "dry-run" \
                    and not self.connection.connected:
                self.machine.fail(
                    "尚未连接更新服务器：请先在上方选择服务器 IP 并输入密码"
                    "连接后再更新，或使用 U 盘/本地目录更新")
                return self.status()
            if self.mode == "mock":
                self._mock_update(source_type)
                return self.status()
            phase = State.PREFLIGHT
            backup_name = None
            old_version, _ = current_version(self.config.install_dir)
            service_stopped = False
            try:
                release = self._resolve_release(source_type, local_path, version)
                phase = State.PREFLIGHT
                self.machine.transition(State.PREFLIGHT, "正在做更新前安全检查…")
                self._preflight(release)

                phase = State.DOWNLOADING
                self.machine.transition(
                    State.DOWNLOADING, "正在下载新版本，语音服务仍在运行…")
                seed_stage(self.config.install_dir, self.config.stage_dir)
                self.source.download(
                    release, self.config.stage_dir,
                    progress=lambda pct: self.machine.set_progress(
                        20 + int(pct * 0.4), f"正在下载新版本… {pct}%"),
                )
                self.machine.log(f"新版本 {release.version} 已下载到暂存区")

                phase = State.VERIFYING_STAGE
                self.machine.transition(State.VERIFYING_STAGE, "正在校验新版本运行环境…")
                self._verify_stage(release)

                phase = State.BACKING_UP
                self.machine.transition(State.BACKING_UP, "正在停止语音服务并备份当前版本…")
                self._stop_service()
                service_stopped = True
                backup_name = self._backup_current(old_version)
                self.machine.log(f"已备份当前版本到 {backup_name}")

                phase = State.APPLYING
                self.machine.transition(State.APPLYING, "正在安装新版本…")
                self._apply_stage()
                self._write_deployed_version(release.version)

                phase = State.HEALTH_CHECKING
                self.machine.transition(
                    State.HEALTH_CHECKING, "正在重启语音服务并健康检查…")
                self._start_service()
                service_stopped = False
                ok, detail = self._wait_healthy()
                if not ok:
                    raise UpdateError(detail)

                # Full inspection after the core health gate.  Only
                # core-check failures (runtime deps, service, core
                # processes, 8091 probe) roll back; non-core failures
                # are reported in red but keep the new version.
                self.machine.set_progress(
                    96, "语音已恢复，正在运行更新后全量巡检…")
                report = self._run_verify(
                    expected_version=release.version, poll_core=True)
                failures = core_failures(report)
                if failures:
                    raise UpdateError(
                        "更新后核心巡检未通过：" + "；".join(
                            f"{c['id']} {c['summary']}" for c in failures))

                self.latest = release
                self._refresh_after_change()
                if report["overall_status"] == "FAIL":
                    message = (
                        f"更新完成，已升级到 {release.version}，语音核心功能"
                        "正常；但巡检发现非核心问题（见下方巡检报告标红项），"
                        "验收尚未全部通过，请按修复建议处理")
                elif report["overall_status"] == "WARN":
                    message = (
                        f"更新成功！已升级到 {release.version}，语音系统已恢复"
                        "正常；巡检有非阻断提醒（见巡检报告），"
                        "可以对机器人说唤醒词测试")
                else:
                    message = (
                        f"更新成功！已升级到 {release.version}，语音系统已恢复"
                        "正常，巡检全部通过，可以对机器人说唤醒词测试")
                self.machine.transition(State.SUCCEEDED, message)
                self.machine.log(f"更新成功：{old_version} -> {release.version}")
            except Exception as exc:
                message = str(exc) or exc.__class__.__name__
                if phase in (State.APPLYING, State.HEALTH_CHECKING) and backup_name:
                    self._auto_rollback(backup_name, old_version, message)
                else:
                    if service_stopped:
                        self.machine.log("更新未完成，正在恢复原语音服务…")
                        self._start_service()
                    self.machine.fail(f"更新失败，未改动当前版本：{message}")
            return self.status()

    def _resolve_release(self, source_type, local_path, version) -> Release:
        if source_type == "local":
            if self.mode == "dry-run" and not local_path:
                local_path = str(self._sandbox_release_root())
            if not local_path:
                raise UpdateError("请先填写 U 盘/本地更新目录的路径")
            release = resolve_local_release(local_path, version=version)
            self.latest = release
            self.latest_error = None
            return release
        if self.mode == "dry-run":
            release = resolve_local_release(self._sandbox_release_root(), version=version)
            self.latest = release
            return release
        if self.latest is None or (version and self.latest.version != version):
            self.latest = self.source.probe_latest()
            self.latest_error = None
        return self.latest

    def _preflight(self, release: Release):
        if self.mode == "normal":
            arch = platform.machine()
            if arch != "x86_64":
                raise UpdateError(
                    f"这台机器的架构是 {arch}，{self.config.profile} 安装包只支持 x86_64，已停止更新")
            self._refresh_local_state()
        if release.profile and release.profile != self.config.profile:
            raise UpdateError(
                f"这个安装包是 {release.profile} 机型的，当前机器人是 "
                f"{self.config.profile}，为防止装错已停止更新")
        if self._tour["status"] in ("busy", "paused"):
            raise UpdateError("机器人当前正在执行导览任务，请先结束导览后再更新")
        if self._tour["status"] == "unknown" and self.config.tour_check == "strict" \
                and self.mode == "normal":
            raise UpdateError(
                "未能确认导览状态（严格模式），请确认机器人没有在导览后重试，"
                "或在配置中把 VOICEWS_TOUR_CHECK 改为 warn")
        if self._tour["status"] == "unknown":
            self.machine.log("警告：未能确认导览状态，请确保机器人没有正在导览")
        free = self._disk_free()
        if free is not None and free < self.config.min_free_bytes:
            need_gb = self.config.min_free_bytes / 1024 ** 3
            free_gb = free / 1024 ** 3
            raise UpdateError(
                f"磁盘空间不足：剩余 {free_gb:.1f}GB，更新至少需要保留 {need_gb:.1f}GB，"
                "请清理磁盘或删除旧备份后重试")
        self.machine.log("更新前安全检查通过（机型、磁盘、导览状态）")

    def _verify_stage(self, release: Release):
        stage = Path(self.config.stage_dir)
        for required in ("start.sh", "install/setup.bash", ".voicews_release_info"):
            if not (stage / required).is_file():
                raise UpdateError(f"下载的安装包不完整（缺少 {required}），未改动当前版本")
        from .sources import read_release_info
        info = read_release_info(stage)
        if info.get("profile") and info["profile"] != self.config.profile:
            raise UpdateError(
                f"安装包机型是 {info['profile']}，与当前机器人 {self.config.profile} 不一致，已停止更新")
        ok, detail = self._check_runtime(stage)
        if not ok:
            raise UpdateError(detail + "，未改动当前版本")
        self.machine.log("新版本完整性与运行环境校验通过")

    # ------------------------------------------------------------------
    # rollback
    # ------------------------------------------------------------------
    def rollback(self, backup_name=None) -> dict:
        with self.machine.begin_operation():
            if self.mode == "mock":
                self._mock_rollback()
                return self.status()
            try:
                backups = list_backups(self.config)
                if not backups:
                    raise UpdateError("没有可用的备份，无法回滚")
                name = backup_name or backups[0]["name"]
                if not is_safe_backup_name(name):
                    raise UpdateError(f"备份名称不合法：{name!r}")
                target = Path(self.config.backup_dir) / name
                if not target.is_dir() or target.is_symlink():
                    raise UpdateError(f"找不到备份：{name}")
                self._do_rollback(name)
                self._refresh_after_change()
                self._run_verify()
                version, _ = current_version(self.config.install_dir)
                self.machine.transition(
                    State.ROLLED_BACK,
                    f"已回滚到上一版本 {version or ''}，语音系统已恢复运行")
            except Exception as exc:
                self.machine.fail(f"回滚失败：{exc}")
            return self.status()

    def _auto_rollback(self, backup_name, old_version, cause):
        self.machine.transition(
            State.ROLLING_BACK, "新版本未通过检查，正在自动回滚到上一版本…")
        self.machine.log(f"自动回滚原因：{cause}")
        try:
            self._do_rollback(backup_name)
            self._refresh_after_change()
            self.machine.fail(
                f"更新失败，已自动回滚至旧版本 {old_version or ''} 并恢复运行。原因：{cause}",
                state=State.ROLLED_BACK,
            )
        except Exception as exc:
            self.machine.fail(
                f"更新失败且自动回滚也失败，请联系维护人员。更新错误：{cause}；回滚错误：{exc}")

    def _do_rollback(self, backup_name):
        self.machine.transition(State.ROLLING_BACK, "正在停止语音服务并恢复备份…")
        self._stop_service()
        self._restore_backup(backup_name)
        self.machine.transition(State.HEALTH_CHECKING, "正在重启语音服务并验证旧版本…")
        self._start_service()
        ok, detail = self._wait_healthy()
        if not ok:
            raise UpdateError(f"回滚后健康检查未通过：{detail}")

    # ------------------------------------------------------------------
    # filesystem / service primitives (mode-aware)
    # ------------------------------------------------------------------
    def _stop_service(self):
        if self.mode == "dry-run":
            self.machine.log("（沙箱）模拟停止语音服务")
            return
        self.health.stop_service()

    def _start_service(self):
        if self.mode == "dry-run":
            self.machine.log("（沙箱）模拟启动语音服务")
            return True
        return self.health.start_service()

    def _wait_healthy(self):
        if self.mode == "dry-run":
            self.machine.log("（沙箱）模拟健康检查通过")
            return True, "沙箱模拟健康检查通过"
        return self.health.wait_healthy(
            progress=lambda detail: self.machine.set_progress(93, f"健康检查中：{detail}"))

    def _check_runtime(self, directory):
        return self.health.check_runtime(directory)

    def _install_writable(self) -> bool:
        install = Path(self.config.install_dir)
        return os.access(install, os.W_OK) and os.access(
            Path(self.config.backup_dir).parent, os.W_OK)

    def _run_helper(self, args) -> tuple:
        """Run the restricted privileged helper via sudo -n, then pkexec."""
        helper = self.config.helper_path
        attempts = [["sudo", "-n", helper, *args]]
        if shutil.which("pkexec"):
            attempts.append(["pkexec", helper, *args])
        last = ""
        for argv in attempts:
            try:
                proc = subprocess.run(
                    argv, capture_output=True, text=True, timeout=900,
                    stdin=subprocess.DEVNULL,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                last = str(exc)
                continue
            if proc.returncode == 0:
                return True, ""
            last = (proc.stderr or proc.stdout or "").strip().splitlines()
            last = last[-1] if last else f"退出码 {proc.returncode}"
        return False, last

    def _backup_current(self, old_version) -> str:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        name = f"voice_system_{old_version or 'unknown'}_{stamp}"
        if self.mode == "dry-run" or self._install_writable():
            make_backup(self.config, name)
            prune_backups(self.config, keep=2)
        else:
            ok, err = self._run_helper(["backup", name])
            if not ok:
                raise UpdateError(
                    "备份当前版本失败，可能是免密权限未配置。"
                    "请先运行 install_updater.sh 安装更新器，或联系维护人员"
                    f"（{err}）")
            self._run_helper(["prune-backups", "2"])
        return name

    def _apply_stage(self):
        if self.mode == "dry-run" or self._install_writable():
            sync_tree(self.config.stage_dir, self.config.install_dir, delete=True)
            self._chmod_scripts()
        else:
            ok, err = self._run_helper(["apply", str(self.config.stage_dir)])
            if not ok:
                raise UpdateError(
                    "安装新版本失败，可能是免密权限未配置。"
                    "请先运行 install_updater.sh 安装更新器，或联系维护人员"
                    f"（{err}）")

    def _restore_backup(self, backup_name):
        if self.mode == "dry-run" or self._install_writable():
            source = Path(self.config.backup_dir) / backup_name
            sync_tree(source, self.config.install_dir, delete=True)
            self._chmod_scripts()
        else:
            ok, err = self._run_helper(["rollback", backup_name])
            if not ok:
                raise UpdateError(f"恢复备份失败（{err}）")

    def _chmod_scripts(self):
        for script in Path(self.config.install_dir).glob("*.sh"):
            try:
                script.chmod(script.stat().st_mode | 0o111)
            except OSError:
                pass

    def _write_deployed_version(self, version):
        target = Path(self.config.install_dir) / ".deployed_version"
        try:
            # Replace, never truncate in place: the backup may hardlink
            # this file and must keep the old version marker.
            tmp = target.with_name(".deployed_version.tmp")
            tmp.write_text(version + "\n", encoding="utf-8")
            os.replace(tmp, target)
        except OSError as exc:
            raise UpdateError(f"写入版本标识失败：{exc}")

    def _refresh_after_change(self):
        if self.mode == "dry-run":
            self._refresh_local_state(simulated=True)
        elif self.mode == "normal":
            self._refresh_local_state()

    # ------------------------------------------------------------------
    # mock driver
    # ------------------------------------------------------------------
    def _mock_step(self, state, message, progress=None):
        self.machine.transition(state, message, progress=progress)
        self.machine.log(message)
        self._sleep(self._mock_delay)

    def _mock_update(self, source_type):
        if self.latest is None and source_type != "local":
            self._mock_check()
        if self._tour["status"] in ("busy", "paused"):
            self.machine.transition(State.PREFLIGHT, "正在做更新前安全检查…")
            self.machine.fail("机器人当前正在执行导览任务，请先结束导览后再更新（模拟）")
            return
        if self.latest is None and source_type != "local":
            self.machine.fail(self.latest_error or "无法连接更新服务器（模拟）")
            return
        target = self._mock_latest
        self._mock_step(State.PREFLIGHT, "更新前安全检查通过（模拟）")
        self.machine.transition(State.DOWNLOADING, "正在下载新版本（模拟）…")
        for pct in (25, 55, 85, 100):
            self.machine.set_progress(20 + int(pct * 0.4), f"正在下载新版本… {pct}%（模拟）")
            self._sleep(self._mock_delay)
        self._mock_step(State.VERIFYING_STAGE, "新版本校验通过（模拟）")
        self._mock_step(State.BACKING_UP, "已停止语音服务并备份当前版本（模拟）")
        self._mock_step(State.APPLYING, "正在安装新版本（模拟）…")
        self._mock_step(State.HEALTH_CHECKING, "正在重启语音服务并健康检查（模拟）…")
        if self.mock_scenario == "health_fail":
            self.verify_report = mock_report(
                profile=self.config.profile, scenario="health_fail",
                deployed_version=target)
            self._mock_step(State.ROLLING_BACK, "健康检查未通过，正在自动回滚（模拟）…")
            self.machine.fail(
                f"更新失败，已自动回滚至旧版本 {self._mock_current} 并恢复运行。"
                "原因：健康检查超时（模拟）",
                state=State.ROLLED_BACK,
            )
            return
        self._mock_current = target
        self.verify_report = mock_report(
            profile=self.config.profile, scenario=self.mock_scenario,
            deployed_version=target)
        self.latest = Release(
            version=target,
            info={"profile": self.config.profile, "commit": "b8d1059"},
            source="local" if source_type == "local" else "remote",
        )
        self.machine.transition(
            State.SUCCEEDED,
            f"更新成功！已升级到 {target}（模拟）；巡检有非阻断提醒"
            "（见巡检报告），可以对机器人说唤醒词测试")
        self.machine.log(f"更新成功（模拟）：-> {target}")

    def _mock_rollback(self):
        self._mock_step(State.ROLLING_BACK, "正在回滚到上一版本（模拟）…")
        self._mock_current = "20261210_165748"
        self.machine.transition(
            State.ROLLED_BACK, f"已回滚到上一版本 {self._mock_current}（模拟）")

    # ------------------------------------------------------------------
    # dry-run sandbox fixture
    # ------------------------------------------------------------------
    def _sandbox_release_root(self) -> Path:
        root = self.config.sandbox_root or Path("/tmp/voicews-updater-sandbox")
        return root / "release"

    def _ensure_sandbox_fixture(self):
        """Create a fake robot + release package inside the sandbox."""
        cfg = self.config
        install = Path(cfg.install_dir)
        if (install / "start.sh").is_file():
            self._ensure_sandbox_verify_fixture()
            return
        old_version, new_version = "20261210_165748", "20261214_103000"
        self._write_fixture_release(install, old_version, "old")
        (install / ".deployed_version").write_text(old_version + "\n", encoding="utf-8")
        # Protected user data that an update must preserve.
        tour = install / "config" / "tour"
        tour.mkdir(parents=True, exist_ok=True)
        (tour / "tour_drafts.json").write_text('{"draft": "keep-me"}', encoding="utf-8")
        (tour / "tour_publications.json").write_text('{"published": true}', encoding="utf-8")
        (tour / "tour_task_checkpoint.json").write_text('{"step": 3}', encoding="utf-8")
        logs = install / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "voice_system.log").write_text("old log line\n", encoding="utf-8")
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        (cfg.state_dir / "robot.env").write_text(
            "VOICEWS_LAUNCH_AUDIO_API=0\n"
            "TOUR_MAP_FILE=/var/lib/voicews/tour-map/snapshot.json\n"
            "TOUR_LEGACY_TOPIC_DEBUG=true\n"
            "TOUR_CAPABILITY_FILE=/var/lib/voicews/tour-config/capabilities.json\n"
            "TOUR_MAP_AUTHORITY=true\n", encoding="utf-8")
        cfg.backup_dir.mkdir(parents=True, exist_ok=True)
        if cfg.bashrc_path:
            cfg.bashrc_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.bashrc_path.write_text("export ROS_DOMAIN_ID=42\n", encoding="utf-8")
        release_dir = self._sandbox_release_root() / "releases" / new_version
        self._write_fixture_release(release_dir, new_version, "new")
        latest = self._sandbox_release_root() / "releases" / "latest"
        if not latest.exists() and not latest.is_symlink():
            latest.symlink_to(new_version)
        self._ensure_sandbox_verify_fixture()
        self.machine.log(f"已在沙箱构造模拟机器人与发布包：{cfg.sandbox_root}")

    def _ensure_sandbox_verify_fixture(self):
        """Files the inspection checks look for, inside the sandbox."""
        cfg = self.config
        media = Path(cfg.var_lib_dir) / "tour-media"
        tour_map = Path(cfg.var_lib_dir) / "tour-map"
        media.mkdir(parents=True, exist_ok=True)
        tour_map.mkdir(parents=True, exist_ok=True)
        catalog = media / "selected_catalog.json"
        if not catalog.is_file():
            catalog.write_text('{"selected": "fixture"}', encoding="utf-8")
        for name in ("snapshot.json", "snapshot.json.types.json"):
            target = tour_map / name
            if not target.is_file():
                target.write_text("{}", encoding="utf-8")
        bringup = Path(cfg.home_dir) / "robot_public" / "bringup.sh"
        bringup.parent.mkdir(parents=True, exist_ok=True)
        if not bringup.is_file():
            bringup.write_text(
                "#!/bin/bash\nASR_SRV_SETUP=/fixture/local_setup.bash\n",
                encoding="utf-8")

    def _write_fixture_release(self, directory: Path, version: str, marker: str):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "install").mkdir(exist_ok=True)
        (directory / "config" / "tour").mkdir(parents=True, exist_ok=True)
        (directory / "start.sh").write_text(
            "#!/bin/bash\necho fixture voice system\n", encoding="utf-8")
        (directory / "stop.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        (directory / "switch_tour_link.sh").write_text(
            "#!/bin/bash\necho '当前导览链路: newlink'\n", encoding="utf-8")
        (directory / "check_runtime.sh").write_text(
            "#!/bin/bash\n"
            "echo '{\"success\": true, \"errors\": []}'\n",
            encoding="utf-8")
        (directory / "install" / "setup.bash").write_text(
            "# fixture setup\n", encoding="utf-8")
        (directory / "install" / ".voicews_profile").write_text(
            self.config.profile + "\n", encoding="utf-8")
        (directory / ".voicews_release_info").write_text(
            f"profile={self.config.profile}\ncommit=fixture{marker}\n"
            f"branch=main\nuploaded_at=2026-12-14 10:30:00\n",
            encoding="utf-8")
        (directory / "manifest.json").write_text(
            '{"release_id": "%s", "git_commit": "fixture%s"}\n' % (version, marker),
            encoding="utf-8")
        (directory / "VERSION_MARKER").write_text(marker + "\n", encoding="utf-8")
        for script in directory.glob("*.sh"):
            script.chmod(0o755)
        # Distinct mtimes so rsync's size+mtime quick check notices the
        # changed files, exactly as with real dated releases.
        stamp = 1765350000 if marker == "old" else 1765690000
        for path in directory.rglob("*"):
            if path.is_file() and not path.is_symlink():
                os.utime(path, (stamp, stamp))
