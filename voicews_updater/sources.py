"""Update sources: release server over the reused SSH master connection,
and offline local / USB directories.

The server is reached through the password-authenticated ControlMaster
connection established in :mod:`voicews_updater.connection`; probing uses
rsync --list-only and rsync file fetches over that socket, so no SSH key
and no repeated password prompt are involved.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .fsync import RSYNC_EXCLUDES, sync_tree
from .util import (
    latest_from_listing,
    parse_key_value_info,
    parse_rsync_progress,
    versions_from_listing,
)


class SourceError(RuntimeError):
    pass


@dataclass
class Release:
    version: str
    info: dict = field(default_factory=dict)
    source: str = "remote"  # remote | local
    server: str = None
    base: str = None
    local_dir: Path = None
    versions: list = field(default_factory=list)

    @property
    def profile(self):
        return self.info.get("profile")

    def public(self) -> dict:
        return {
            "version": self.version,
            "profile": self.info.get("profile"),
            "commit": self.info.get("commit"),
            "branch": self.info.get("branch"),
            "wakeword": self.info.get("wakeword") or self.info.get("name"),
            "uploaded_at": self.info.get("uploaded_at"),
            "source": self.source,
            "versions": self.versions,
        }


def read_release_info(directory: Path) -> dict:
    info_file = Path(directory) / ".voicews_release_info"
    try:
        return parse_key_value_info(
            info_file.read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return {}


def resolve_local_release(path, version=None) -> Release:
    """Resolve a local/USB update directory.

    Accepts the version directory itself, a directory containing
    ``releases/<version|latest>``, or a fetched directory named
    ``<profile>-<version>`` containing the release files directly.
    """
    root = Path(path).expanduser()
    if not root.is_dir():
        raise SourceError(f"本地更新目录不存在：{path}")
    root = root.resolve()

    def looks_like_release(d: Path) -> bool:
        return (d / "start.sh").is_file() and (d / "install" / "setup.bash").is_file()

    candidate = None
    if looks_like_release(root):
        candidate = root
    else:
        releases = root / "releases"
        if releases.is_dir():
            wanted = version or "latest"
            target = releases / wanted
            if target.exists():
                candidate = target.resolve()
            elif version:
                raise SourceError(f"本地目录里没有版本 {version}：{releases}")
            else:
                dirs = sorted(
                    (d for d in releases.iterdir() if d.is_dir()),
                    key=lambda d: d.name,
                )
                if dirs:
                    candidate = dirs[-1].resolve()
    if candidate is None or not looks_like_release(candidate):
        raise SourceError(
            "所选目录不是完整的语音系统安装包（缺少 start.sh 或 install/setup.bash），"
            "请选择 U 盘中的版本目录，或包含 releases/ 的目录"
        )
    info = read_release_info(candidate)
    resolved_version = version or candidate.name
    if resolved_version == "latest":
        resolved_version = candidate.name
    return Release(
        version=resolved_version,
        info=info,
        source="local",
        local_dir=candidate,
    )


class RsyncSource:
    def __init__(self, config, connection=None, runner=None,
                 sleep=time.sleep, log=None):
        self.config = config
        self.connection = connection
        self._runner = runner or self._default_runner
        self._sleep = sleep
        self._log = log or (lambda line: None)

    # -- ssh / rsync plumbing -------------------------------------------
    def ssh_options(self) -> list:
        """Reuse the master connection; never prompt, never use a key."""
        if self.connection is None or not self.connection.connected:
            raise SourceError(
                "尚未连接更新服务器：请先在上方选择服务器 IP 并输入密码连接，"
                "或插入 U 盘使用离线更新")
        return self.connection.reuse_ssh_options()

    def _rsh(self) -> str:
        return "ssh " + " ".join(shlex.quote(o) for o in self.ssh_options())

    @staticmethod
    def _default_runner(argv, timeout=30):
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _run(self, argv, timeout=30):
        try:
            return self._runner(argv, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 255, "", str(exc)

    def _list_only(self, server: str, remote_path: str):
        argv = [
            "rsync", "-l", "--list-only", "-e", self._rsh(),
            f"{server}:{remote_path}",
        ]
        return self._run(argv, timeout=30)

    def _fetch_info(self, server: str, base: str, version: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="voicews-updater-info-") as tmp:
            dest = Path(tmp) / "info"
            argv = [
                "rsync", "-q", "-e", self._rsh(),
                f"{server}:{base}/releases/{version}/.voicews_release_info",
                str(dest),
            ]
            rc, _out, _err = self._run(argv, timeout=30)
            if rc != 0 or not dest.is_file():
                return {}
            return parse_key_value_info(
                dest.read_text(encoding="utf-8", errors="replace")
            )

    def candidate_bases(self) -> list:
        return [
            self.config.server_profile_root(),
            ".",
            f"./{self.config.profile}",
        ]

    # -- probing ----------------------------------------------------------
    def probe_latest(self, attempts=3, backoff=(2, 4, 6)):
        """Find the latest release on the connected server.

        Returns a Release or raises SourceError with a user-facing message.
        """
        if self.connection is None or not self.connection.is_alive():
            raise SourceError(
                "尚未连接更新服务器：请先在上方选择服务器 IP 并输入密码连接，"
                "或插入 U 盘使用离线更新")
        server = self.connection.host
        last_error = ""
        for attempt in range(attempts):
            for base in self.candidate_bases():
                rc, out, err = self._list_only(server, f"{base}/releases/")
                if rc == 0:
                    version = latest_from_listing(out)
                    if not version:
                        last_error = "服务器上还没有可用的版本"
                        continue
                    info = self._fetch_info(server, base, version)
                    return Release(
                        version=version,
                        info=info,
                        source="remote",
                        server=server,
                        base=base,
                        versions=versions_from_listing(out),
                    )
                last_error = (err or "").strip().splitlines()[-1] if err.strip() else f"rsync 退出码 {rc}"
                if rc == 255:
                    break
            if not self.connection.is_alive():
                raise SourceError(
                    "与服务器的连接已失效，请重新输入密码连接后再检查更新")
            if attempt < attempts - 1:
                delay = backoff[min(attempt, len(backoff) - 1)]
                self._log(f"读取服务器版本失败，{delay} 秒后重试（第 {attempt + 1} 次）")
                self._sleep(delay)
        raise SourceError(
            "无法读取服务器上的版本信息，请确认服务器 IP 和发布目录配置，"
            "或插入 U 盘使用离线更新"
            + (f"（{last_error}）" if last_error else "")
        )

    # -- download ---------------------------------------------------------
    def download(self, release: Release, stage_dir: Path, progress=None,
                 attempts=6, backoff=(3, 6, 9, 12, 15)):
        """Incrementally sync the release into the stage directory."""
        stage_dir = Path(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)
        if release.source == "local":
            return self._download_local(release, stage_dir, progress)
        if self.connection is None or not self.connection.is_alive():
            raise SourceError(
                "尚未连接更新服务器：请先选择服务器 IP 并输入密码连接后再更新")
        remote = f"{release.server}:{release.base}/releases/{release.version}/"
        argv = [
            "rsync", "-a", "--delete",
            "--partial", "--partial-dir=.rsync-partial",
            "--info=progress2", "--human-readable",
            *RSYNC_EXCLUDES,
            "-e", self._rsh(),
            remote, f"{stage_dir}/",
        ]
        last_error = ""
        for attempt in range(attempts):
            rc, last_error = self._stream(argv, progress)
            if rc == 0:
                return
            if attempt < attempts - 1:
                delay = backoff[min(attempt, len(backoff) - 1)]
                self._log(f"下载中断，{delay} 秒后断点续传（第 {attempt + 1} 次）")
                self._sleep(delay)
        if self.connection is not None and not self.connection.is_alive():
            raise SourceError(
                "下载过程中与服务器的连接已失效，请重新输入密码连接后重试"
                f"（{last_error}）")
        raise SourceError(f"下载新版本失败，请检查网络后重试（{last_error}）")

    def _download_local(self, release: Release, stage_dir: Path, progress=None):
        if shutil.which("rsync"):
            argv = [
                "rsync", "-a", "--delete",
                "--partial", "--partial-dir=.rsync-partial",
                "--info=progress2", "--human-readable",
                *RSYNC_EXCLUDES,
                f"{release.local_dir}/", f"{stage_dir}/",
            ]
            rc, err = self._stream(argv, progress)
            if rc != 0:
                raise SourceError(f"从本地目录复制安装包失败（{err}）")
        else:
            sync_tree(release.local_dir, stage_dir, delete=True)
            if progress:
                progress(100)

    def _stream(self, argv, progress=None):
        """Run rsync, streaming progress percentages to the callback."""
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            return 255, str(exc)
        tail = []
        assert proc.stdout is not None
        buffer = ""
        while True:
            chunk = proc.stdout.read(1)
            if not chunk:
                break
            if chunk in "\r\n":
                line = buffer.strip()
                buffer = ""
                if not line:
                    continue
                percent = parse_rsync_progress(line)
                if percent is not None and progress:
                    progress(percent)
                else:
                    tail.append(line)
                    tail = tail[-5:]
            else:
                buffer += chunk
        proc.wait()
        proc.stdout.close()
        return proc.returncode, tail[-1] if tail else f"rsync 退出码 {proc.returncode}"
