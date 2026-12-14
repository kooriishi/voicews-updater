import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voicews_updater.config import load_config
from voicews_updater.health import parse_ros_domain_id, parse_tour_status
from voicews_updater.util import (
    FORBIDDEN_CMDLINE_SUBSTRINGS,
    cmdline_is_safe,
    ensure_within,
    is_safe_backup_name,
    latest_from_listing,
    parse_key_value_info,
    parse_rsync_list_only,
    parse_rsync_progress,
    versions_from_listing,
)

LISTING = """\
drwxr-xr-x      4,096 2026/12/10 16:58:11 20261210_165748
drwxr-xr-x      4,096 2026/12/14 10:30:00 20261214_103000
lrwxrwxrwx         15 2026/12/14 10:30:01 latest -> 20261214_103000
-rw-r--r--        123 2026/12/14 10:30:01 notes with spaces.txt
receiving incremental file list
"""


class TestParsing(unittest.TestCase):
    def test_release_info(self):
        info = parse_key_value_info(
            "profile=wheel\ncommit=a7c9048\n# comment\n"
            "uploaded_at=2026-12-10 16:58:11\nexport FOO=\"bar baz\"\n\n"
        )
        self.assertEqual(info["profile"], "wheel")
        self.assertEqual(info["uploaded_at"], "2026-12-10 16:58:11")
        self.assertEqual(info["FOO"], "bar baz")

    def test_rsync_listing(self):
        entries = parse_rsync_list_only(LISTING)
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[2]["name"], "latest")
        self.assertEqual(entries[2]["link_target"], "20261214_103000")
        self.assertEqual(entries[3]["name"], "notes with spaces.txt")
        self.assertEqual(latest_from_listing(LISTING), "20261214_103000")
        self.assertEqual(
            versions_from_listing(LISTING),
            ["20261214_103000", "20261210_165748"],
        )

    def test_latest_fallback_and_empty(self):
        no_link = "drwxr-xr-x 4,096 2026/12/10 16:58:11 20261210_165748\n"
        self.assertEqual(latest_from_listing(no_link), "20261210_165748")
        self.assertIsNone(latest_from_listing(""))
        self.assertIsNone(latest_from_listing("garbage\n"))

    def test_rsync_progress(self):
        line = "  1,234,567  62%  123.45MB/s    0:00:07 (xfr#5, to-chk=10/100)"
        self.assertEqual(parse_rsync_progress(line), 62)
        self.assertIsNone(parse_rsync_progress("no percent here"))
        self.assertIsNone(parse_rsync_progress("999%"))

    def test_backup_names(self):
        self.assertTrue(is_safe_backup_name("voice_system_20261210_165748_20261214090000"))
        for bad in ("../etc", "a/b", ".hidden", "-rf", "a..b", "", "x" * 129, "a b"):
            self.assertFalse(is_safe_backup_name(bad), bad)

    def test_ensure_within(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            base.mkdir()
            (base / "ok").mkdir()
            self.assertEqual(ensure_within(base, "ok"), (base / "ok").resolve())
            with self.assertRaises(ValueError):
                ensure_within(base, "../outside")
            with self.assertRaises(ValueError):
                ensure_within(base, "/etc/passwd")
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (base / "link").symlink_to(outside)
            with self.assertRaises(ValueError):
                ensure_within(base, "link")

    def test_tour_and_domain_parsing(self):
        self.assertEqual(parse_tour_status("data: 1\n---\n"), 1)
        self.assertEqual(parse_tour_status("data: 2"), 2)
        self.assertIsNone(parse_tour_status(""))
        with TemporaryDirectory() as tmp:
            bashrc = Path(tmp) / ".bashrc"
            bashrc.write_text("# hi\nexport ROS_DOMAIN_ID=42\n")
            self.assertEqual(parse_ros_domain_id(bashrc), "42")
            self.assertIsNone(parse_ros_domain_id(Path(tmp) / "missing"))

    def test_forbidden_cmdline(self):
        self.assertTrue(cmdline_is_safe(
            ["python3", "-m", "voicews_updater", "serve",
             "--config", "/opt/robot/state/updater.env"]))
        self.assertTrue(cmdline_is_safe(["bash", "./stop.sh"]))
        for bad in FORBIDDEN_CMDLINE_SUBSTRINGS:
            self.assertFalse(cmdline_is_safe(["bash", f"/opt/robot/{bad}"]))

    def test_config_env_file(self):
        with TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "updater.env"
            env_file.write_text(
                "VOICEWS_PROFILE=two_feet\n"
                "VOICEWS_VARIANT=voicews-full\n"
                'VOICEWS_PULL_SERVERS="ubuntu@server-a ubuntu@server-b"\n'
                "VOICEWS_SERVER_PORT=2222\n"
            )
            cfg = load_config(str(env_file))
            self.assertEqual(cfg.profile, "two_feet")
            self.assertEqual(cfg.variant, "voicews-full")
            self.assertEqual(cfg.pull_servers, ["ubuntu@server-a", "ubuntu@server-b"])
            self.assertEqual(cfg.server_port, 2222)


if __name__ == "__main__":
    unittest.main()
