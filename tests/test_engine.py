import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voicews_updater.config import Config, load_config
from voicews_updater.engine import UpdaterEngine
from voicews_updater.state import BusyError


def mock_engine(scenario, connect=True):
    engine = UpdaterEngine(Config(), mode="mock", mock_scenario=scenario,
                           sleep=lambda s: None, mock_delay=0)
    if connect:
        engine.connect_server("192.0.2.10", "ubuntu", 22, "any-password")
    return engine


class TestMockScenarios(unittest.TestCase):
    def test_new_version_success(self):
        engine = mock_engine("new_version")
        status = engine.check()
        self.assertEqual(status["state"], "READY")
        self.assertTrue(status["update_available"])
        status = engine.update()
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertEqual(status["current_version"], "20261214_103000")
        self.assertEqual(status["progress"], 100)

    def test_up_to_date(self):
        engine = mock_engine("up_to_date")
        status = engine.check()
        self.assertFalse(status["update_available"])
        self.assertIn("最新版本", status["message"])

    def test_tour_busy_blocks_update(self):
        engine = mock_engine("tour_busy")
        status = engine.check()
        self.assertEqual(status["tour"]["status"], "busy")
        self.assertFalse(status["can_update"])
        status = engine.update()
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("导览", status["error"])

    def test_offline_local_update_still_works(self):
        engine = mock_engine("offline")
        status = engine.check()
        self.assertIsNone(status["latest"])
        self.assertIn("无法连接", status["latest_error"])
        status = engine.update(source_type="local", local_path="/media/usb/release")
        self.assertEqual(status["state"], "SUCCEEDED")

    def test_health_fail_auto_rollback(self):
        engine = mock_engine("health_fail")
        engine.check()
        status = engine.update()
        self.assertEqual(status["state"], "ROLLED_BACK")
        self.assertEqual(status["current_version"], "20261210_165748")
        self.assertIn("自动回滚", status["error"])

    def test_manual_rollback(self):
        engine = mock_engine("new_version")
        engine.check()
        engine.update()
        status = engine.rollback()
        self.assertEqual(status["state"], "ROLLED_BACK")
        self.assertEqual(status["current_version"], "20261210_165748")

    def test_unconnected_check_and_update_prompt_to_connect(self):
        engine = mock_engine("new_version", connect=False)
        status = engine.check()
        self.assertIsNone(status["latest"])
        self.assertIn("尚未连接", status["latest_error"])
        self.assertFalse(status["connection"]["connected"])
        status = engine.update()
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("尚未连接", status["error"])
        # Local/USB update does not need a server connection.
        status = engine.update(source_type="local", local_path="/media/usb/release")
        self.assertEqual(status["state"], "SUCCEEDED")

    def test_mock_connect_disconnect_reconnect(self):
        from voicews_updater.connection import ServerConnectionError
        engine = mock_engine("new_version", connect=False)
        with self.assertRaises(ServerConnectionError):
            engine.connect_server("192.0.2.10", "ubuntu", 22, "")
        status = engine.connect_server("192.0.2.10", "ubuntu", 22, "secret-pw")
        self.assertTrue(status["connection"]["connected"])
        self.assertEqual(status["connection"]["host"], "192.0.2.10")
        self.assertNotIn("secret-pw", str(status))
        status = engine.check()
        self.assertTrue(status["update_available"])
        status = engine.disconnect_server()
        self.assertFalse(status["connection"]["connected"])
        status = engine.update()
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("尚未连接", status["error"])

    def test_reentry_guard(self):
        engine = mock_engine("new_version")
        with engine.machine.begin_operation():
            with self.assertRaises(BusyError):
                engine.check()


class TestDryRunSandbox(unittest.TestCase):
    def _engine(self, tmp):
        config = load_config(sandbox_root=tmp)
        return UpdaterEngine(config, mode="dry-run", sleep=lambda s: None)

    def test_full_update_preserves_user_data_and_rollback(self):
        with TemporaryDirectory() as tmp:
            engine = self._engine(tmp)
            install = Path(engine.config.install_dir)
            status = engine.check()
            self.assertEqual(status["current_version"], "20261210_165748")
            self.assertEqual(status["latest"]["version"], "20261214_103000")

            status = engine.update()
            self.assertEqual(status["state"], "SUCCEEDED", status.get("error"))
            self.assertEqual(status["current_version"], "20261214_103000")
            self.assertEqual((install / "VERSION_MARKER").read_text().strip(), "new")
            # Protected data survived the update untouched.
            self.assertIn("keep-me",
                          (install / "config/tour/tour_drafts.json").read_text())
            self.assertIn("published",
                          (install / "config/tour/tour_publications.json").read_text())
            self.assertIn("old log", (install / "logs/voice_system.log").read_text())
            self.assertIn("VOICEWS_LAUNCH_AUDIO_API=0",
                          Path(engine.config.robot_env_path).read_text())
            # Backup of the old version exists with sidecars.
            self.assertEqual(len(status["backups"]), 1)
            backup = Path(engine.config.backup_dir) / status["backups"][0]["name"]
            self.assertEqual((backup / "VERSION_MARKER").read_text().strip(), "old")
            self.assertTrue((Path(str(backup) + ".meta") / "robot.env").is_file())

            status = engine.rollback()
            self.assertEqual(status["state"], "ROLLED_BACK", status.get("error"))
            self.assertEqual(status["current_version"], "20261210_165748")
            self.assertEqual((install / "VERSION_MARKER").read_text().strip(), "old")
            self.assertIn("keep-me",
                          (install / "config/tour/tour_drafts.json").read_text())

    def test_wrong_profile_package_rejected_before_touching_install(self):
        with TemporaryDirectory() as tmp:
            engine = self._engine(tmp)
            release = Path(tmp) / "wrong" / "releases" / "20261215_000000"
            (release / "install").mkdir(parents=True)
            (release / "start.sh").write_text("#!/bin/bash\n")
            (release / "install" / "setup.bash").write_text("#\n")
            (release / ".voicews_release_info").write_text("profile=two_feet\n")
            status = engine.update(source_type="local",
                                   local_path=str(Path(tmp) / "wrong"))
            self.assertEqual(status["state"], "FAILED")
            self.assertIn("two_feet", status["error"])
            self.assertEqual(status["current_version"], "20261210_165748")


class TestHealthFailRealRollback(unittest.TestCase):
    """Dry-run filesystem flow with a health checker that fails once."""

    def test_auto_rollback_restores_old_version(self):
        with TemporaryDirectory() as tmp:
            config = load_config(sandbox_root=tmp)
            engine = UpdaterEngine(config, mode="dry-run", sleep=lambda s: None)
            calls = {"n": 0}

            def flaky_health():
                calls["n"] += 1
                if calls["n"] == 1:
                    return False, "健康检查超时（注入失败）"
                return True, "ok"

            engine._wait_healthy = flaky_health
            status = engine.update()
            self.assertEqual(status["state"], "ROLLED_BACK", status.get("error"))
            self.assertEqual(status["current_version"], "20261210_165748")
            install = Path(config.install_dir)
            self.assertEqual((install / "VERSION_MARKER").read_text().strip(), "old")


if __name__ == "__main__":
    unittest.main()
