import json
import subprocess
import threading
import unittest
import urllib.request
from pathlib import Path

from voicews_updater.config import Config
from voicews_updater.engine import UpdaterEngine
from voicews_updater.web import UpdaterServer

ROOT = Path(__file__).resolve().parent.parent


class TestWebApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        engine = UpdaterEngine(Config(), mode="mock", mock_scenario="new_version",
                               sleep=lambda s: None, mock_delay=0)
        cls.server = UpdaterServer(engine, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}",
                                    timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def test_homepage_and_status(self):
        code, html = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn("一键更新到最新版本", html)
        self.assertIn("连接服务器", html)
        self.assertIn('type="password"', html)
        self.assertIn("conn-preset", html)
        self.assertIn(self.server.token, html)
        code, body = self._get("/api/status")
        status = json.loads(body)
        self.assertEqual(status["mode"], "mock")
        self.assertIn("state", status)

    def test_post_requires_token_and_check_works(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/check",
            data=b"{}", method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)

        req.add_header("X-Updater-Token", self.server.token)
        # Connect first (mock: any non-empty password), then check.
        conn_req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/connect",
            data=json.dumps({"host": "192.0.2.10", "user": "ubuntu",
                             "port": 22, "password": "topsecret-pw"}).encode(),
            method="POST",
            headers={"Content-Type": "application/json",
                     "X-Updater-Token": self.server.token},
        )
        with urllib.request.urlopen(conn_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
        self.assertTrue(json.loads(body)["connection"]["connected"])
        self.assertNotIn("topsecret-pw", body)
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 202)
        # check runs in a thread; poll until READY
        for _ in range(100):
            _, body = self._get("/api/status")
            if json.loads(body)["state"] == "READY":
                break
            threading.Event().wait(0.05)
        self.assertEqual(json.loads(body)["state"], "READY")
        self.assertTrue(json.loads(body)["update_available"])

    def test_sse_first_event(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/events")
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertIn("text/event-stream", resp.headers["Content-Type"])
            line = resp.readline().decode("utf-8")
            self.assertTrue(line.startswith("data: "))
            payload = json.loads(line[len("data: "):])
            self.assertIn("state", payload)

    def test_logs_export(self):
        code, body = self._get("/api/logs")
        self.assertEqual(code, 200)
        self.assertIn("诊断日志", body)
        self.assertNotIn("topsecret-pw", body)

    def test_connect_empty_password_and_disconnect(self):
        def post(path, payload):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}{path}",
                data=json.dumps(payload).encode(), method="POST",
                headers={"Content-Type": "application/json",
                         "X-Updater-Token": self.server.token})
            return urllib.request.urlopen(req, timeout=5)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post("/api/connect", {"host": "192.0.2.10", "user": "ubuntu",
                                  "port": 22, "password": ""})
        self.assertEqual(ctx.exception.code, 400)
        with post("/api/disconnect", {}) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        self.assertFalse(status["connection"]["connected"])
        code, body = self._get("/api/connection")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(body)["connected"])

    def test_non_loopback_bind_rejected(self):
        engine = UpdaterEngine(Config(), mode="mock", sleep=lambda s: None)
        with self.assertRaises(ValueError):
            UpdaterServer(engine, host="0.0.0.0", port=0)


class TestPackaging(unittest.TestCase):
    def test_shell_scripts_syntax(self):
        scripts = [
            "packaging/voicews-updater-apply",
            "packaging/launch_ui.sh",
            "packaging/install_updater.sh",
            "packaging/uninstall_updater.sh",
            "packaging/build_executable.sh",
        ]
        for script in scripts:
            proc = subprocess.run(["bash", "-n", str(ROOT / script)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{script}: {proc.stderr}")

    def test_helper_rejects_traversal(self):
        helper = ROOT / "packaging" / "voicews-updater-apply"
        for args in (["backup", "../etc"], ["backup", "-rf"],
                     ["apply", "/etc"], ["apply", "/tmp/../etc"],
                     ["rollback", "a/b"], ["prune-backups", "0"],
                     ["unknown-command"]):
            proc = subprocess.run(["bash", str(helper), *args],
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, args)

    def test_no_forbidden_substrings_in_launch_paths(self):
        from voicews_updater.util import FORBIDDEN_CMDLINE_SUBSTRINGS
        for rel in ("packaging/launch_ui.sh", "packaging/voice-updater.desktop",
                    "packaging/voicews-updater-apply",
                    "packaging/build_executable.sh",
                    "packaging/install_updater.sh"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for bad in FORBIDDEN_CMDLINE_SUBSTRINGS:
                self.assertNotIn(bad, text, f"{rel} contains forbidden substring")


if __name__ == "__main__":
    unittest.main()
