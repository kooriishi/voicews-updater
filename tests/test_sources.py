import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voicews_updater.config import Config
from voicews_updater.connection import MockServerConnection
from voicews_updater.sources import RsyncSource, SourceError, resolve_local_release

LISTING = (
    "drwxr-xr-x 4,096 2026/12/14 10:30:00 20261214_103000\n"
    "lrwxrwxrwx 15 2026/12/14 10:30:01 latest -> 20261214_103000\n"
)


def make_release(directory: Path, profile="wheel"):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "install").mkdir(exist_ok=True)
    (directory / "start.sh").write_text("#!/bin/bash\n")
    (directory / "install" / "setup.bash").write_text("# setup\n")
    (directory / ".voicews_release_info").write_text(f"profile={profile}\ncommit=abc\n")
    return directory


class TestLocalSource(unittest.TestCase):
    def test_version_dir_itself(self):
        with TemporaryDirectory() as tmp:
            release_dir = make_release(Path(tmp) / "20261214_103000")
            release = resolve_local_release(release_dir)
            self.assertEqual(release.version, "20261214_103000")
            self.assertEqual(release.profile, "wheel")

    def test_releases_latest_symlink(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "usb"
            make_release(root / "releases" / "20261214_103000")
            (root / "releases" / "latest").symlink_to("20261214_103000")
            release = resolve_local_release(root)
            self.assertEqual(release.version, "20261214_103000")

    def test_rejects_incomplete(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(SourceError):
                resolve_local_release(tmp)
            with self.assertRaises(SourceError):
                resolve_local_release(Path(tmp) / "missing")


class TestRsyncProbe(unittest.TestCase):
    def _connected(self):
        conn = MockServerConnection()
        conn.connect("192.0.2.10", "ubuntu", 22, "any-password")
        return conn

    def test_probe_over_reused_connection(self):
        calls = []

        def runner(argv, timeout=30):
            calls.append(argv)
            target = argv[-1]
            if target.endswith(":/media/ubuntu/DATA/voicews_release/voicews-cad/wheel/releases/"):
                return 0, LISTING, ""
            if ".voicews_release_info" in argv[-2]:
                dest = Path(argv[-1])
                dest.write_text("profile=wheel\ncommit=abc123\n")
                return 0, "", ""
            return 23, "", "unexpected"

        source = RsyncSource(Config(), connection=self._connected(),
                             runner=runner, sleep=lambda s: None)
        release = source.probe_latest(attempts=1)
        self.assertEqual(release.version, "20261214_103000")
        self.assertEqual(release.server, "192.0.2.10")
        self.assertEqual(release.info["commit"], "abc123")
        for argv in calls:
            self.assertEqual(argv[0], "rsync")
            rsh = argv[argv.index("-e") + 1]
            # Reuses the master socket, never prompts, never uses a key.
            self.assertIn("-S ", rsh)
            self.assertIn("ControlMaster=no", rsh)
            self.assertIn("BatchMode=yes", rsh)
            self.assertNotIn(" -i ", rsh)

    def test_relative_base_still_compatible(self):
        def runner(argv, timeout=30):
            target = argv[-1]
            if target.endswith(":./releases/"):
                return 0, LISTING, ""
            if ".voicews_release_info" in argv[-2]:
                Path(argv[-1]).write_text("profile=wheel\ncommit=abc123\n")
                return 0, "", ""
            return 23, "", "change_dir failed"

        source = RsyncSource(Config(), connection=self._connected(),
                             runner=runner, sleep=lambda s: None)
        release = source.probe_latest(attempts=1)
        self.assertEqual(release.base, ".")

    def test_unconnected_probe_prompts_to_connect(self):
        source = RsyncSource(Config(), connection=MockServerConnection(),
                             runner=lambda a, timeout=30: (0, "", ""),
                             sleep=lambda s: None)
        with self.assertRaises(SourceError) as ctx:
            source.probe_latest(attempts=1)
        self.assertIn("尚未连接", str(ctx.exception))

    def test_server_error_friendly(self):
        def runner(argv, timeout=30):
            return 23, "", "change_dir failed"

        source = RsyncSource(Config(), connection=self._connected(),
                             runner=runner, sleep=lambda s: None)
        with self.assertRaises(SourceError) as ctx:
            source.probe_latest(attempts=1)
        self.assertIn("无法读取服务器", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
