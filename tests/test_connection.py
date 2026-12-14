import os
import stat
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from voicews_updater.config import Config
from voicews_updater.connection import (
    ASKPASS_HELPER,
    MockServerConnection,
    ServerConnection,
    ServerConnectionError,
    _AskpassServer,
    classify_ssh_error,
    parse_server_entry,
    validate_host,
    validate_port,
    validate_username,
)
from voicews_updater.resources import (
    PACKAGING_FILES,
    extract_resources,
    read_resource,
)

ROOT = Path(__file__).resolve().parent.parent
SECRET = "do-not-leak-this-password"


class TestValidation(unittest.TestCase):
    def test_host(self):
        self.assertEqual(validate_host("192.0.2.10"), "192.0.2.10")
        self.assertEqual(validate_host("release-server.local"),
                         "release-server.local")
        for bad in ("", "-oProxyCommand=evil", "a b", "user@host",
                    "host:22", "a..b", "host/path", "ho\nst"):
            with self.assertRaises(ServerConnectionError, msg=bad):
                validate_host(bad)

    def test_username_and_port(self):
        self.assertEqual(validate_username("ubuntu"), "ubuntu")
        for bad in ("", "-root", "a b", "user@host", "9user"):
            with self.assertRaises(ServerConnectionError, msg=bad):
                validate_username(bad)
        self.assertEqual(validate_port(22), 22)
        self.assertEqual(validate_port("2222"), 2222)
        for bad in (0, 65536, "ssh", None, -1):
            with self.assertRaises(ServerConnectionError, msg=str(bad)):
                validate_port(bad)

    def test_parse_server_entry(self):
        self.assertEqual(
            parse_server_entry("ubuntu@192.0.2.10"),
            {"host": "192.0.2.10", "user": "ubuntu", "port": 22})
        self.assertEqual(
            parse_server_entry("192.0.2.10"),
            {"host": "192.0.2.10", "user": "ubuntu", "port": 22})
        self.assertEqual(
            parse_server_entry("deploy@host.local:2222"),
            {"host": "host.local", "user": "deploy", "port": 2222})
        self.assertIsNone(parse_server_entry("ubuntu@<server-ip>"))
        self.assertIsNone(parse_server_entry(""))

    def test_config_presets_skip_placeholders(self):
        cfg = Config()
        cfg.pull_servers = ["ubuntu@<server-ip>", "ubuntu@192.0.2.10",
                            "192.0.2.11"]
        presets = cfg.server_presets()
        self.assertEqual([p["host"] for p in presets],
                         ["192.0.2.10", "192.0.2.11"])


class TestCommandConstruction(unittest.TestCase):
    def test_master_argv(self):
        conn = ServerConnection()
        argv = conn.master_argv("192.0.2.10", "ubuntu", 22, "/tmp/x/ctl.sock")
        joined = " ".join(argv)
        for token in ("-M", "-S /tmp/x/ctl.sock", "-f", "-N", "-p 22",
                      "-l ubuntu", "ControlMaster=yes", "ControlPersist=30m",
                      "PreferredAuthentications=password",
                      "PubkeyAuthentication=no", "NumberOfPasswordPrompts=1",
                      "StrictHostKeyChecking=accept-new"):
            self.assertIn(token, joined)
        self.assertEqual(argv[-1], "192.0.2.10")
        self.assertNotIn(SECRET, joined)

    def test_reuse_options_and_control_argv(self):
        conn = MockServerConnection()
        conn.connect("192.0.2.10", "ubuntu", 2222, SECRET)
        opts = conn.reuse_ssh_options()
        joined = " ".join(opts)
        self.assertIn("-S ", joined)
        self.assertIn("ControlMaster=no", joined)
        self.assertIn("BatchMode=yes", joined)
        self.assertIn("-p 2222", joined)
        self.assertNotIn(" -i ", joined)
        self.assertNotIn(SECRET, joined)
        self.assertNotIn(SECRET, str(conn.status()))

    def test_askpass_env_has_no_password(self):
        conn = ServerConnection()
        env = conn.askpass_env("/tmp/x/askpass.py", "/tmp/x/askpass.sock")
        self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
        self.assertEqual(env["SSH_ASKPASS"], "/tmp/x/askpass.py")
        self.assertNotIn(SECRET, str(env))
        self.assertNotIn(SECRET, ASKPASS_HELPER)

    def test_classify_errors(self):
        self.assertEqual(
            classify_ssh_error("Permission denied, please try again.").kind,
            "auth")
        self.assertIn("密码错误", str(classify_ssh_error("Permission denied")))
        self.assertEqual(
            classify_ssh_error("connect to host x port 22: Connection timed out").kind,
            "timeout")
        self.assertEqual(
            classify_ssh_error("ssh: connect to host x port 22: Connection refused").kind,
            "refused")
        self.assertEqual(
            classify_ssh_error("Could not resolve hostname x").kind, "dns")


class FakeRunner:
    """Simulates ssh: master connect consumes askpass like real ssh."""

    def __init__(self, fail_with=None):
        self.calls = []
        self.fail_with = fail_with
        self.alive = False

    def __call__(self, argv, env=None, timeout=30):
        self.calls.append((list(argv), dict(env or {})))
        if "-O" in argv:
            action = argv[argv.index("-O") + 1]
            if action == "check":
                return (0, "Master running", "") if self.alive else (255, "", "no master")
            if action == "exit":
                self.alive = False
                return 0, "", ""
        # Master connect: invoke the askpass helper the way ssh would.
        if env and env.get("SSH_ASKPASS"):
            proc = subprocess.run(
                [sys.executable, env["SSH_ASKPASS"], "ubuntu@192.0.2.10's password:"],
                capture_output=True, text=True, env=env, timeout=10)
            self.askpass_output = proc.stdout
        if self.fail_with:
            return 255, "", self.fail_with
        self.alive = True
        return 0, "", ""


class TestConnectFlow(unittest.TestCase):
    def test_connect_reuse_disconnect_and_password_hygiene(self):
        with TemporaryDirectory() as tmp:
            runner = FakeRunner()
            logs = []
            conn = ServerConnection(runner=runner, runtime_dir=Path(tmp) / "rt",
                                    log=logs.append)
            status = conn.connect("192.0.2.10", "ubuntu", 22, SECRET)
            self.assertTrue(status["connected"])
            self.assertEqual(status["host"], "192.0.2.10")
            # askpass helper received the password via the private socket.
            self.assertEqual(runner.askpass_output.strip(), SECRET)
            # Password appears nowhere in argv, env, status, logs or files.
            for argv, env in runner.calls:
                self.assertNotIn(SECRET, " ".join(argv))
                self.assertNotIn(SECRET, str(env))
            self.assertNotIn(SECRET, str(status))
            self.assertNotIn(SECRET, "\n".join(logs))
            for path in Path(tmp).rglob("*"):
                if path.is_file():
                    self.assertNotIn(SECRET.encode(), path.read_bytes(),
                                     f"password leaked into {path}")
            # Private dir is 0700, helper 0700, askpass socket cleaned up.
            runtime = Path(tmp) / "rt"
            self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE((runtime / "askpass.py").stat().st_mode), 0o700)
            self.assertFalse((runtime / "askpass.sock").exists())
            # Reuse + liveness + disconnect.
            self.assertTrue(conn.is_alive())
            status = conn.disconnect()
            self.assertFalse(status["connected"])
            self.assertFalse(conn.is_alive())

    def test_auth_failure_message_and_no_password_leak(self):
        with TemporaryDirectory() as tmp:
            runner = FakeRunner(
                fail_with="ubuntu@192.0.2.10: Permission denied (password).")
            conn = ServerConnection(runner=runner, runtime_dir=Path(tmp) / "rt")
            with self.assertRaises(ServerConnectionError) as ctx:
                conn.connect("192.0.2.10", "ubuntu", 22, SECRET)
            self.assertIn("密码错误", str(ctx.exception))
            self.assertNotIn(SECRET, str(ctx.exception))
            self.assertFalse(conn.connected)
            self.assertFalse((Path(tmp) / "rt" / "askpass.sock").exists())

    def test_empty_password_rejected_before_ssh(self):
        runner = FakeRunner()
        conn = ServerConnection(runner=runner)
        with self.assertRaises(ServerConnectionError):
            conn.connect("192.0.2.10", "ubuntu", 22, "")
        self.assertEqual(runner.calls, [])

    def test_askpass_server_serves_repeatedly_then_wipes(self):
        with TemporaryDirectory() as tmp:
            sock = Path(tmp) / "askpass.sock"
            server = _AskpassServer(sock, SECRET.encode()).start()
            try:
                import socket as socket_module
                for _ in range(2):
                    with socket_module.socket(
                            socket_module.AF_UNIX,
                            socket_module.SOCK_STREAM) as client:
                        client.connect(str(sock))
                        data = b""
                        while True:
                            chunk = client.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                    self.assertEqual(data.decode(), SECRET)
            finally:
                server.stop()
            self.assertFalse(sock.exists())
            self.assertEqual(bytes(server._password), b"")


class TestResources(unittest.TestCase):
    def test_read_and_extract_packaging_resources(self):
        for name in PACKAGING_FILES:
            self.assertTrue(read_resource(name), name)
        with TemporaryDirectory() as tmp:
            dest = extract_resources(Path(tmp) / "packaging")
            for name in PACKAGING_FILES:
                self.assertTrue((dest / name).is_file(), name)
            self.assertTrue(os.access(dest / "install_updater.sh", os.X_OK))

    def test_resources_inside_zipapp_archive(self):
        # Simulate the zipapp layout: packaging/ next to the package
        # inside a zip, read back through the archive path.
        with TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "voicews-updater"
            with zipfile.ZipFile(archive_path, "w") as archive:
                for name in PACKAGING_FILES:
                    archive.writestr(f"packaging/{name}",
                                     read_resource(name))
            with zipfile.ZipFile(archive_path) as archive:
                self.assertIn("packaging/install_updater.sh",
                              archive.namelist())
                self.assertTrue(archive.read("packaging/launch_ui.sh"))

    def test_no_key_requirement_left_in_packaging(self):
        for name in PACKAGING_FILES:
            text = read_resource(name).decode("utf-8", errors="replace")
            self.assertNotIn("VOICEWS_PULL_KEY", text, name)
            self.assertNotIn("voicews_pull_key", text, name)


if __name__ == "__main__":
    unittest.main()
