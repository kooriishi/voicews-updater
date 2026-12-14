"""Password-based SSH connection to the release server, reused via
OpenSSH ControlMaster multiplexing.

Flow: the user picks a server IP, enters the SSH password once in the
local UI, and the backend establishes a single master connection
(``ssh -M -S <socket> -f -N``).  Every later ssh/rsync invocation reuses
that socket (``-S <socket> -o ControlMaster=no``), so the password is
never asked again and no SSH key needs to be provisioned on the robot.

Password handling rules (enforced here and covered by tests):

* The password is only ever held in backend memory during ``connect``.
* It is handed to ``ssh`` through an SSH_ASKPASS helper that fetches it
  from a private Unix socket served by this process; the helper script
  itself contains no password, and the password never appears in argv,
  environment variables, files, logs or diagnostics.
* As soon as the master connection is up (or has failed) the socket
  server is shut down and the password copy is wiped.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import threading
from pathlib import Path

CONTROL_PERSIST = "30m"
CONNECT_TIMEOUT = 10

_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]*$")

# The askpass helper is generated at runtime into a private (0700)
# directory.  It contains no secret: it connects to the backend's
# private Unix socket (path passed via environment) and prints whatever
# the backend serves, which is the password, exactly as ssh expects.
ASKPASS_HELPER = """#!/usr/bin/env python3
import os
import socket
import sys

path = os.environ.get("VOICEWS_ASKPASS_SOCKET", "")
if not path:
    sys.exit(1)
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(path)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
except OSError:
    sys.exit(1)
sys.stdout.buffer.write(b"".join(chunks))
sys.stdout.buffer.write(b"\\n")
"""


class ServerConnectionError(RuntimeError):
    """User-facing connection failure (Chinese message, no secrets)."""

    def __init__(self, message, kind="failed"):
        super().__init__(message)
        self.kind = kind


def validate_host(host) -> str:
    host = (host or "").strip()
    if not host:
        raise ServerConnectionError("请先填写服务器 IP 或主机名", kind="invalid")
    if len(host) > 253 or host.startswith("-") or any(c in host for c in " \t\r\n\0/@:"):
        raise ServerConnectionError(f"服务器地址不合法：{host!r}", kind="invalid")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not _HOST_RE.match(host) or ".." in host:
        raise ServerConnectionError(f"服务器地址不合法：{host!r}", kind="invalid")
    return host


def validate_username(user) -> str:
    user = (user or "").strip()
    if not _USER_RE.match(user) or len(user) > 64:
        raise ServerConnectionError(f"SSH 用户名不合法：{user!r}", kind="invalid")
    return user


def validate_port(port) -> int:
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise ServerConnectionError(f"SSH 端口不合法：{port!r}", kind="invalid")
    if not 1 <= value <= 65535:
        raise ServerConnectionError(f"SSH 端口超出范围（1-65535）：{value}", kind="invalid")
    return value


def parse_server_entry(entry, default_user="ubuntu", default_port=22):
    """Parse a preset entry like ``ubuntu@192.0.2.10``, ``192.0.2.10`` or
    ``ubuntu@host:2222`` into ``{host, user, port}``; None if unusable
    (e.g. still a ``<placeholder>``)."""
    text = (entry or "").strip().strip("\"'")
    if not text or "<" in text or ">" in text:
        return None
    user = default_user
    port = default_port
    host = text
    if "@" in text:
        user, host = text.rsplit("@", 1)
    if host.count(":") == 1:
        host, _, port_text = host.partition(":")
        try:
            port = int(port_text)
        except ValueError:
            return None
    try:
        return {
            "host": validate_host(host),
            "user": validate_username(user),
            "port": validate_port(port),
        }
    except ServerConnectionError:
        return None


def classify_ssh_error(stderr: str, returncode=None) -> ServerConnectionError:
    text = (stderr or "").lower()
    if "permission denied" in text:
        return ServerConnectionError(
            "密码错误，或该账号不允许密码登录，请核对用户名和密码后重试",
            kind="auth")
    if "host key verification failed" in text or "remote host identification has changed" in text:
        return ServerConnectionError(
            "服务器的 SSH 主机密钥与之前记录的不一致，为安全起见已停止连接，"
            "请先向维护人员确认服务器是否更换过", kind="host_key")
    if "could not resolve hostname" in text or "name or service not known" in text:
        return ServerConnectionError(
            "无法解析服务器地址，请检查 IP/主机名是否填对", kind="dns")
    if "connection refused" in text:
        return ServerConnectionError(
            "连接被拒绝：服务器的 SSH 服务可能未开启，或端口填错了",
            kind="refused")
    if "timed out" in text or "timeout" in text:
        return ServerConnectionError(
            "连接服务器超时，请检查机器人网络和服务器 IP 是否正确",
            kind="timeout")
    if "network is unreachable" in text or "no route to host" in text:
        return ServerConnectionError(
            "网络不通：机器人暂时连不到服务器，请检查 WiFi/网线", kind="network")
    detail = (stderr or "").strip().splitlines()
    suffix = f"（{detail[-1].strip()}）" if detail else ""
    return ServerConnectionError(f"连接服务器失败{suffix}", kind="failed")


class _AskpassServer:
    """Serves the password over a private Unix socket during connect.

    Each askpass invocation gets the password once; the server is shut
    down and the password wiped as soon as connecting finishes.
    """

    def __init__(self, socket_path: Path, password: bytes):
        self.socket_path = Path(socket_path)
        self._password = bytearray(password)
        self._sock = None
        self._thread = None
        self._stop = threading.Event()
        self.served = 0

    def start(self):
        try:
            self.socket_path.unlink()
        except OSError:
            pass
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        self._sock.listen(4)
        self._sock.settimeout(0.5)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.sendall(bytes(self._password))
                    self.served += 1
                except OSError:
                    pass

    def stop(self):
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        for i in range(len(self._password)):
            self._password[i] = 0
        self._password = bytearray()
        try:
            self.socket_path.unlink()
        except OSError:
            pass


def _private_runtime_dir() -> Path:
    """A short, private (0700) directory for the control socket.

    Unix socket paths are limited (~107 chars), so fall back to /tmp
    when XDG_RUNTIME_DIR is unusually long.
    """
    uid = os.getuid() if hasattr(os, "getuid") else 0
    candidates = []
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime).is_dir():
        candidates.append(Path(runtime) / "voicews-updater")
    candidates.append(Path(f"/tmp/voicews-updater-{uid}"))
    for directory in candidates:
        if len(str(directory / "ctl.sock")) > 100:
            continue
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        return directory
    directory = candidates[-1]
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


class ServerConnection:
    """One reusable SSH master connection to the release server."""

    def __init__(self, runner=None, runtime_dir=None, log=None):
        self._runner = runner or self._default_runner
        self._runtime_dir = Path(runtime_dir) if runtime_dir else None
        self._log = log or (lambda line: None)
        self._lock = threading.Lock()
        self.host = None
        self.user = None
        self.port = None
        self._connected = False
        self._control_path = None
        self.last_error = None

    # -- plumbing ---------------------------------------------------------
    @staticmethod
    def _default_runner(argv, env=None, timeout=30):
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL, env=env, start_new_session=True,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _run(self, argv, env=None, timeout=30):
        try:
            return self._runner(argv, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 255, "", "Connection timed out"
        except OSError as exc:
            return 255, "", str(exc)

    def _dir(self) -> Path:
        if self._runtime_dir is None:
            self._runtime_dir = _private_runtime_dir()
        else:
            self._runtime_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self._runtime_dir, 0o700)
        return self._runtime_dir

    @property
    def control_path(self):
        return self._control_path

    @property
    def connected(self) -> bool:
        return self._connected

    # -- command construction (kept pure for tests) -----------------------
    def master_argv(self, host, user, port, control_path) -> list:
        return [
            "ssh", "-M", "-S", str(control_path), "-f", "-N",
            "-p", str(port), "-l", user,
            "-o", "ControlMaster=yes",
            "-o", f"ControlPersist={CONTROL_PERSIST}",
            "-o", "BatchMode=no",
            "-o", "PreferredAuthentications=password",
            "-o", "PubkeyAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "NumberOfPasswordPrompts=1",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            host,
        ]

    def control_argv(self, action) -> list:
        return [
            "ssh", "-S", str(self._control_path), "-O", action,
            "-p", str(self.port), "-l", self.user,
            "-o", "BatchMode=yes",
            self.host,
        ]

    def reuse_ssh_options(self) -> list:
        """ssh options for rsync -e: reuse the master, never prompt."""
        return [
            "-S", str(self._control_path),
            "-o", "ControlMaster=no",
            "-o", "BatchMode=yes",
            "-p", str(self.port),
            "-l", self.user,
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
        ]

    def askpass_env(self, helper_path, socket_path) -> dict:
        env = dict(os.environ)
        env["SSH_ASKPASS"] = str(helper_path)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["VOICEWS_ASKPASS_SOCKET"] = str(socket_path)
        env.pop("SSH_AUTH_SOCK", None)
        return env

    # -- lifecycle ----------------------------------------------------------
    def connect(self, host, user, port, password) -> dict:
        host = validate_host(host)
        user = validate_username(user or "ubuntu")
        port = validate_port(port if port not in (None, "") else 22)
        if not password:
            raise ServerConnectionError("请输入服务器密码", kind="empty_password")
        with self._lock:
            if self._connected:
                self._disconnect_locked()
            directory = self._dir()
            control_path = directory / "ctl.sock"
            helper_path = directory / "askpass.py"
            helper_path.write_text(ASKPASS_HELPER, encoding="utf-8")
            os.chmod(helper_path, 0o700)
            try:
                control_path.unlink()
            except OSError:
                pass
            server = _AskpassServer(
                directory / "askpass.sock", password.encode("utf-8")).start()
            try:
                argv = self.master_argv(host, user, port, control_path)
                env = self.askpass_env(helper_path, server.socket_path)
                rc, _out, err = self._run(argv, env=env, timeout=40)
            finally:
                server.stop()
                password = None
            if rc != 0:
                self._connected = False
                error = classify_ssh_error(err, rc)
                self.last_error = str(error)
                raise error
            self.host, self.user, self.port = host, user, port
            self._control_path = control_path
            self._connected = True
            if not self._check_locked():
                self._connected = False
                error = ServerConnectionError(
                    "连接建立后立即失效，请重新输入密码连接", kind="failed")
                self.last_error = str(error)
                raise error
            self.last_error = None
            self._log(f"已连接更新服务器 {user}@{host}:{port}（密码未保存，连接将复用）")
            return self.status()

    def _check_locked(self) -> bool:
        if not self._connected or not self._control_path:
            return False
        rc, _out, _err = self._run(self.control_argv("check"), timeout=10)
        return rc == 0

    def is_alive(self) -> bool:
        with self._lock:
            if not self._connected:
                return False
            if self._check_locked():
                return True
            self._connected = False
            self.last_error = "与服务器的连接已失效，请重新输入密码连接"
            self._log(self.last_error)
            return False

    def _disconnect_locked(self):
        if self._connected and self._control_path:
            self._run(self.control_argv("exit"), timeout=10)
        self._connected = False
        if self._control_path:
            try:
                Path(self._control_path).unlink()
            except OSError:
                pass

    def disconnect(self) -> dict:
        with self._lock:
            was = self._connected
            self._disconnect_locked()
            if was:
                self._log("已断开与更新服务器的连接")
            return self.status()

    def status(self) -> dict:
        if self._connected:
            label = f"已连接 {self.user}@{self.host}:{self.port}"
        elif self.host:
            label = "未连接（连接已断开，请重新输入密码连接）"
        else:
            label = "未连接"
        return {
            "connected": self._connected,
            "host": self.host,
            "user": self.user,
            "port": self.port,
            "label": label,
            "error": self.last_error,
        }


class MockServerConnection(ServerConnection):
    """Simulated connection for --mock: any non-empty password works."""

    def connect(self, host, user, port, password) -> dict:
        host = validate_host(host or "192.0.2.10")
        user = validate_username(user or "ubuntu")
        port = validate_port(port if port not in (None, "") else 22)
        if not password:
            raise ServerConnectionError("请输入服务器密码", kind="empty_password")
        password = None
        with self._lock:
            self.host, self.user, self.port = host, user, port
            self._control_path = Path("/tmp/voicews-updater-mock.sock")
            self._connected = True
            self.last_error = None
            self._log(f"已连接更新服务器 {user}@{host}:{port}（模拟）")
            return self.status()

    def is_alive(self) -> bool:
        return self._connected

    def disconnect(self) -> dict:
        with self._lock:
            self._connected = False
            self._log("已断开与更新服务器的连接（模拟）")
            return self.status()
