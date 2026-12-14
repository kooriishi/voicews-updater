import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voicews_updater import cli
from voicews_updater.config import Config, load_config
from voicews_updater.engine import UpdaterEngine
from voicews_updater.verify import (
    AUDIO_503_DIAGNOSIS, CHECK_IDS, CORE_CHECK_IDS, VerifyEngine,
    core_failures, count_statuses, evaluate_processes, evaluate_tour_state,
    extract_cloud_endpoints_from_text, mock_report, overall_status,
    parse_apt_hold, parse_cloud_endpoints, parse_iw_ap_interfaces,
    parse_nmcli_active, parse_ros_domain_id_text, parse_ss_listeners,
    parse_tour_state, verify_with_core_poll,
)


def make_config(tmp, profile="wheel"):
    root = Path(tmp)
    config = Config(profile=profile)
    config.install_dir = root / "opt/robot/current/voice_system"
    config.state_dir = root / "opt/robot/state"
    config.backup_dir = root / "opt/robot/backup"
    config.var_lib_dir = root / "var/lib/voicews"
    config.home_dir = root / "home/robot"
    config.etc_dir = root / "etc"
    config.bashrc_path = config.home_dir / ".bashrc"
    config.verify_poll_timeout = 0
    config.verify_poll_interval = 0
    return config


def write_robot_files(config, version="20261214_103000"):
    install = Path(config.install_dir)
    install.mkdir(parents=True, exist_ok=True)
    (install / ".deployed_version").write_text(version + "\n")
    (install / "manifest.json").write_text(json.dumps(
        {"release_id": version, "git_commit": "abc1234",
         "build_time": "2026-12-14T10:30:00+08:00"}))
    (install / "check_runtime.sh").write_text(
        "#!/bin/bash\necho '{\"success\": true, \"errors\": []}'\n")
    (install / "switch_tour_link.sh").write_text(
        "#!/bin/bash\necho '当前导览链路: newlink'\n")
    Path(config.state_dir).mkdir(parents=True, exist_ok=True)
    (Path(config.state_dir) / "robot.env").write_text(
        "VOICEWS_LAUNCH_AUDIO_API=true\n"
        "TOUR_AUDIO_API_HTTP_HOST=0.0.0.0\n"
        "TOUR_MAP_FILE=/var/lib/voicews/tour-map/snapshot.json\n"
        "TOUR_LEGACY_TOPIC_DEBUG=true\n"
        "TOUR_CAPABILITY_FILE=/var/lib/voicews/tour-config/capabilities.json\n"
        "TOUR_MAP_AUTHORITY=true\n")
    (Path(config.var_lib_dir) / "tour-media").mkdir(parents=True)
    (Path(config.var_lib_dir) / "tour-media" / "selected_catalog.json") \
        .write_text("{}")
    (Path(config.var_lib_dir) / "tour-map").mkdir(parents=True)
    (Path(config.var_lib_dir) / "tour-map" / "snapshot.json").write_text("{}")
    (Path(config.var_lib_dir) / "tour-map" / "snapshot.json.types.json") \
        .write_text("{}")
    bringup = Path(config.home_dir) / "robot_public" / "bringup.sh"
    bringup.parent.mkdir(parents=True, exist_ok=True)
    bringup.write_text("#!/bin/bash\nASR_SRV_SETUP=/x/local_setup.bash\n")
    Path(config.bashrc_path).parent.mkdir(parents=True, exist_ok=True)
    Path(config.bashrc_path).write_text(
        "export ROS_DOMAIN_ID=6\nexport ROS_DOMAIN_ID=20\n")
    apt = Path(config.etc_dir) / "apt" / "apt.conf.d"
    apt.mkdir(parents=True, exist_ok=True)
    (apt / "20auto-upgrades").write_text(
        'APT::Periodic::Unattended-Upgrade "0";\n')
    grub = Path(config.etc_dir) / "default"
    grub.mkdir(parents=True, exist_ok=True)
    (grub / "grub").write_text('GRUB_DEFAULT=0\n')


ALL_PROCESSES = [
    "wakeup_node", "command_recognition_node", "subscribe_node",
    "playback_volume_node", "tour_guide_node", "tour_config_validator_node",
    "point_audio_options_domain_relay", "tour_map_snapshot_sync",
    "tour_audio_api_node", "asr_offline_record_node",
    "speech_recognition_node",
]

TOUR_STATE_OK = {
    "status": 0, "phase": "idle",
    "recovery": {"required": False},
    "configuration_error": "", "speech_ready": True,
    "legacy_topic_debug_enabled": True, "navigation_ready": False,
}


def fake_runner_factory(overrides=None):
    overrides = overrides or {}

    def runner(argv, timeout=10, env=None, cwd=None):
        joined = " ".join(str(a) for a in argv)
        for key, value in overrides.items():
            if key in joined:
                if isinstance(value, Exception):
                    raise value
                return value
        if "check_runtime" in joined:
            return 0, '{"success": true, "errors": []}', ""
        if "switch_tour_link" in joined:
            return 0, "当前导览链路: newlink\n", ""
        if "is-active" in joined and "robot-eye" in joined:
            return 0, "active\n", ""
        if "is-active" in joined:
            return 0, "active\n", ""
        if "is-enabled" in joined:
            return 0, "enabled\n", ""
        if "loginctl" in joined:
            return 0, "Linger=yes\n", ""
        if "tmux" in joined:
            return 0, "", ""
        if argv[:2] == ["ss", "-ltn"]:
            return 0, (
                "State Recv-Q Send-Q Local Address:Port Peer Address:Port\n"
                "LISTEN 0 4096 0.0.0.0:9090 0.0.0.0:*\n"
                "LISTEN 0 4096 0.0.0.0:8091 0.0.0.0:*\n"
                "LISTEN 0 4096 0.0.0.0:8092 0.0.0.0:*\n"), ""
        if "/current_robot_status" in joined:
            return 0, "data: true\n---\n", ""
        if "/tour/state" in joined:
            return 0, json.dumps(TOUR_STATE_OK) + "\n", ""
        if "/tour/control" in joined or "service call" in joined:
            return 0, ('response:\n  success: True\n'
                       '  message: \'{"accepted": true}\'\n'), ""
        if "journalctl" in joined and "-k" in argv:
            return 0, "kernel: normal boot messages\n", ""
        if "journalctl" in joined:
            return 0, ("本机配置文件已加载\n关键词检测模型加载成功\n"
                       "麦克风已打开，唤醒检测运行中\n"), ""
        if argv[:2] == ["iw", "dev"]:
            return 0, ("phy#1\n\tInterface wlan-ap\n\t\ttype AP\n"
                       "\t\tchannel 6\nphy#0\n\tInterface wlan0\n"
                       "\t\ttype managed\n"), ""
        if "con" in argv and "show" in argv and "--active" in argv:
            return 0, "MyHotspot:wlan-ap:activated\nHomeWiFi:wlan0:activated\n", ""
        if "ipv4.addresses" in joined:
            return 0, "10.42.0.1/24\n", ""
        if argv[:3] == ["nmcli", "dev", "status"]:
            return 0, "wlan-ap wifi connected MyHotspot\n", ""
        if argv[:2] == ["apt-mark", "showhold"]:
            return 0, ("linux-generic-hwe-22.04\n"
                       "linux-image-generic-hwe-22.04\n"
                       "linux-headers-generic-hwe-22.04\n"), ""
        return 0, "", ""

    return runner


def make_engine(tmp, profile="wheel", overrides=None, **kwargs):
    config = make_config(tmp, profile=profile)
    write_robot_files(config)
    kwargs.setdefault("runner", fake_runner_factory(overrides))
    kwargs.setdefault("proc_cmdlines", ALL_PROCESSES)
    kwargs.setdefault("http_probe",
                      lambda url, timeout=5: (
                          404, '{"code": "request_not_found"}'))
    kwargs.setdefault("tcp_probe", lambda host, port, timeout=3: True)
    kwargs.setdefault("machine", lambda: "x86_64")
    kwargs.setdefault("which", lambda name: "/usr/bin/" + name)
    kwargs.setdefault("hostname", lambda: "test-robot")
    from collections import namedtuple
    usage = namedtuple("usage", "total used free")
    kwargs.setdefault("disk_usage",
                      lambda path: usage(100 * 1024 ** 3, 0, 42 * 1024 ** 3))
    return config, VerifyEngine(config, **kwargs)


class TestParsers(unittest.TestCase):
    def test_ros_domain_id_last_export_wins(self):
        text = ("ROS_DOMAIN_ID=99\n"
                "export ROS_DOMAIN_ID=6\n"
                "# export ROS_DOMAIN_ID=7\n"
                "  export ROS_DOMAIN_ID=20 # nav\n")
        self.assertEqual(parse_ros_domain_id_text(text), 20)
        self.assertIsNone(parse_ros_domain_id_text("ROS_DOMAIN_ID=5\n"))
        self.assertIsNone(parse_ros_domain_id_text(""))

    def test_tour_state_legacy_navigation_ready_false_is_ok(self):
        status, summary, detail, _ = evaluate_tour_state(TOUR_STATE_OK)
        self.assertEqual(status, "PASS")
        self.assertIn("正常预期", detail)

    def test_tour_state_recovery_lock_fails(self):
        state = dict(TOUR_STATE_OK, recovery={"required": True})
        status, summary, _, fix = evaluate_tour_state(state)
        self.assertEqual(status, "FAIL")
        self.assertIn("恢复锁", summary)
        self.assertIn("tour_task_checkpoint", fix)

    def test_tour_state_non_legacy_navigation_not_ready_fails(self):
        state = dict(TOUR_STATE_OK, legacy_topic_debug_enabled=False)
        status, _, _, _ = evaluate_tour_state(state)
        self.assertEqual(status, "FAIL")

    def test_parse_tour_state_from_echo_output(self):
        text = "data: '" + json.dumps(TOUR_STATE_OK) + "'\n---\n"
        self.assertEqual(parse_tour_state(text)["phase"], "idle")
        self.assertEqual(
            parse_tour_state(json.dumps(TOUR_STATE_OK))["status"], 0)
        self.assertIsNone(parse_tour_state("no json here"))

    def test_process_recognition_either_or(self):
        ok, missing, label = evaluate_processes(ALL_PROCESSES, "wheel", True)
        self.assertTrue(ok, missing)
        full = [p for p in ALL_PROCESSES
                if p not in ("asr_offline_record_node",
                             "speech_recognition_node")]
        full.append("fullduplex_voice_node")
        ok, missing, label = evaluate_processes(full, "wheel", True)
        self.assertTrue(ok, missing)
        self.assertIn("全双工", label)
        half = [p for p in ALL_PROCESSES if p != "speech_recognition_node"]
        ok, missing, _ = evaluate_processes(half, "wheel", True)
        self.assertFalse(ok)
        ok, missing, _ = evaluate_processes(
            [p for p in ALL_PROCESSES if p != "tour_audio_api_node"],
            "wheel", True)
        self.assertFalse(ok)
        self.assertIn("tour_audio_api_node", missing)
        # Audio API node only required when enabled.
        ok, _, _ = evaluate_processes(
            [p for p in ALL_PROCESSES if p != "tour_audio_api_node"],
            "wheel", False)
        self.assertTrue(ok)

    def test_ss_listeners(self):
        listeners = parse_ss_listeners(
            "LISTEN 0 4096 127.0.0.1:8091 0.0.0.0:*\n"
            "LISTEN 0 4096 0.0.0.0:9090 0.0.0.0:*\n"
            "LISTEN 0 4096 [::]:8092 [::]:*\n")
        self.assertEqual(listeners[8091], ["127.0.0.1"])
        self.assertEqual(listeners[9090], ["0.0.0.0"])
        self.assertEqual(listeners[8092], ["::"])

    def test_iw_and_nmcli_hotspot_discovery(self):
        iw = ("phy#0\n\tInterface wlp2s0\n\t\ttype managed\n"
              "phy#1\n\tInterface wlx001122\n\t\ttype AP\n\t\tchannel 1\n")
        self.assertEqual(parse_iw_ap_interfaces(iw), ["wlx001122"])
        rows = parse_nmcli_active(
            "ar9271wifi:wlx001122:activated\nHome\\:5G:wlp2s0:activated\n")
        self.assertEqual(rows[0]["name"], "ar9271wifi")
        self.assertEqual(rows[0]["device"], "wlx001122")
        self.assertEqual(rows[1]["name"], "Home:5G")

    def test_apt_hold_and_cloud_endpoints(self):
        holds = parse_apt_hold("linux-generic-hwe-22.04\n\nfoo\n")
        self.assertIn("linux-generic-hwe-22.04", holds)
        self.assertEqual(
            parse_cloud_endpoints("example.com:12345, 192.0.2.5:15000"),
            [("example.com", 12345), ("192.0.2.5", 15000)])
        extracted = extract_cloud_endpoints_from_text(
            "[TTS] 服务器 tts.example.com:15000 已连接\n"
            "unrelated 192.0.2.99:22 line\n")
        self.assertEqual(extracted, [("tts.example.com", 15000)])

    def test_overall_and_counts_ignore_skipped(self):
        checks = [{"status": s} for s in
                  ("PASS", "SKIPPED", "WARN")]
        self.assertEqual(overall_status(checks), "WARN")
        self.assertEqual(count_statuses(checks),
                         {"pass": 1, "warn": 1, "fail": 0, "skipped": 1})
        checks.append({"status": "FAIL"})
        self.assertEqual(overall_status(checks), "FAIL")
        self.assertEqual(overall_status([{"status": "SKIPPED"}]), "PASS")

    def test_audio_503_diagnosis_map(self):
        for code in ("audio_decoder_unavailable", "audio_catalog_unavailable",
                     "audio_api_disabled", "audio_library_busy",
                     "media_store_busy", "reference_check_unavailable"):
            self.assertIn(code, AUDIO_503_DIAGNOSIS)


class TestVerifyEngine(unittest.TestCase):
    def test_full_report_all_pass_with_cloud_config(self):
        with TemporaryDirectory() as tmp:
            config, engine = make_engine(tmp)
            config.cloud_endpoints = ["cloud.example.com:12345"]
            report = engine.verify(expected_version="20261214_103000")
            self.assertEqual(report["schema_version"],
                             "robot-updater-verify.v1")
            self.assertEqual(report["overall_status"], "PASS", report)
            self.assertEqual(report["ros_domain_id"], 20)
            self.assertEqual(report["deployed_version"], "20261214_103000")
            self.assertEqual(report["git_commit"], "abc1234")
            self.assertEqual([c["id"] for c in report["checks"]],
                             list(CHECK_IDS))
            self.assertEqual(report["counts"]["pass"], len(CHECK_IDS))
            for check in report["checks"]:
                for key in ("id", "category", "name", "status", "summary",
                            "detail", "fix_hint", "requires_sudo"):
                    self.assertIn(key, check)
            # Cloud host is masked in the report.
            self.assertNotIn("cloud.example.com", json.dumps(report))

    def test_unconfigured_cloud_is_warn_not_hardcoded(self):
        with TemporaryDirectory() as tmp:
            _, engine = make_engine(tmp)
            report = engine.verify(only_ids=("F2",))
            check = report["checks"][0]
            self.assertEqual(check["status"], "WARN")
            self.assertIn("VOICEWS_CLOUD_ENDPOINTS", check["detail"])

    def test_loopback_only_8091_fails(self):
        overrides = {"ss": (0, "LISTEN 0 4096 127.0.0.1:8091 0.0.0.0:*\n"
                               "LISTEN 0 4096 0.0.0.0:9090 0.0.0.0:*\n"
                               "LISTEN 0 4096 0.0.0.0:8092 0.0.0.0:*\n", "")}
        # ss argv has no literal "ss" join issue: argv[0] is "ss".
        with TemporaryDirectory() as tmp:
            _, engine = make_engine(tmp, overrides=overrides)
            report = engine.verify(only_ids=("D1",))
            check = report["checks"][0]
            self.assertEqual(check["status"], "FAIL")
            self.assertIn("TOUR_AUDIO_API_HTTP_HOST=0.0.0.0",
                          check["fix_hint"])

    def test_single_check_timeout_does_not_stall_report(self):
        overrides = {
            "nmcli": subprocess.TimeoutExpired(cmd="nmcli", timeout=5),
        }
        with TemporaryDirectory() as tmp:
            _, engine = make_engine(tmp, overrides=overrides)
            report = engine.verify()
            by_id = {c["id"]: c for c in report["checks"]}
            self.assertEqual(by_id["G2"]["status"], "FAIL")
            self.assertIn("卡死", by_id["G2"]["summary"])
            self.assertEqual(by_id["A1"]["status"], "PASS")
            self.assertEqual(len(report["checks"]), len(CHECK_IDS))

    def test_two_feet_skips_tour_and_hotspot(self):
        with TemporaryDirectory() as tmp:
            _, engine = make_engine(tmp, profile="two_feet")
            report = engine.verify()
            by_id = {c["id"]: c for c in report["checks"]}
            for cid in ("E1", "E2", "E3", "E4", "E5", "E6", "G1"):
                self.assertEqual(by_id[cid]["status"], "SKIPPED", cid)
            self.assertNotEqual(report["overall_status"], "FAIL")

    def test_expected_version_mismatch_fails_c1(self):
        with TemporaryDirectory() as tmp:
            _, engine = make_engine(tmp)
            report = engine.verify(expected_version="20990101_000000",
                                   only_ids=("C1",))
            self.assertEqual(report["checks"][0]["status"], "FAIL")

    def test_core_poll_retries_until_core_passes(self):
        with TemporaryDirectory() as tmp:
            config, engine = make_engine(tmp)
            config.cloud_endpoints = ["cloud.example.com:12345"]
            calls = {"n": 0}
            real_verify = engine.verify

            def flaky(expected_version=None, only_ids=None):
                calls["n"] += 1
                report = real_verify(expected_version, only_ids)
                if only_ids and calls["n"] == 1:
                    for check in report["checks"]:
                        if check["id"] == "C3":
                            check["status"] = "FAIL"
                    report["overall_status"] = "FAIL"
                return report

            engine.verify = flaky
            report = verify_with_core_poll(
                engine, timeout=10, interval=0, sleep=lambda s: None)
            self.assertEqual(core_failures(report), [])
            self.assertGreaterEqual(calls["n"], 3)


class TestIntegration(unittest.TestCase):
    def test_mock_report_mixed_and_cli_json(self):
        report = mock_report()
        self.assertEqual(report["overall_status"], "WARN")
        self.assertEqual(report["counts"]["warn"], 3)
        self.assertEqual(cli.main(["--mock", "--verify", "--json"]), 0)
        self.assertEqual(
            cli.main(["--mock", "--mock-scenario", "health_fail",
                      "--verify"]), 1)

    def test_mock_engine_verify_and_update_report(self):
        engine = UpdaterEngine(Config(), mode="mock",
                               sleep=lambda s: None, mock_delay=0)
        report = engine.verify()
        self.assertEqual(report["overall_status"], "WARN")
        self.assertIs(engine.verify_report, report)
        engine.connect_server("192.0.2.10", "ubuntu", 22, "pw")
        engine.check()
        status = engine.update()
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertIsNotNone(status["verify_report"])
        self.assertNotIn("pw", json.dumps(status["verify_report"]))

    def test_dry_run_verify_skips_host_checks(self):
        with TemporaryDirectory() as tmp:
            config = load_config(sandbox_root=tmp)
            engine = UpdaterEngine(config, mode="dry-run",
                                   sleep=lambda s: None)
            report = engine.verify()
            by_id = {c["id"]: c for c in report["checks"]}
            self.assertEqual(by_id["A3"]["status"], "PASS")
            self.assertEqual(by_id["B1"]["status"], "PASS")
            self.assertEqual(by_id["C2"]["status"], "SKIPPED")
            self.assertEqual(by_id["E4"]["status"], "SKIPPED")
            self.assertEqual(core_failures(report), [])
            status = engine.update()
            self.assertEqual(status["state"], "SUCCEEDED", status.get("error"))
            self.assertIsNotNone(status["verify_report"])

    def test_non_core_failure_does_not_roll_back(self):
        """Dry-run update + injected non-core FAIL still succeeds."""
        with TemporaryDirectory() as tmp:
            config = load_config(sandbox_root=tmp)
            engine = UpdaterEngine(config, mode="dry-run",
                                   sleep=lambda s: None)
            real_run_verify = engine._run_verify

            def patched(expected_version=None, poll_core=False):
                report = real_run_verify(expected_version, poll_core)
                for check in report["checks"]:
                    if check["id"] == "G1":
                        check["status"] = "FAIL"
                        check["summary"] = "热点未广播（注入）"
                report["overall_status"] = "FAIL"
                engine.verify_report = report
                return report

            engine._run_verify = patched
            status = engine.update()
            self.assertEqual(status["state"], "SUCCEEDED")
            self.assertIn("验收尚未全部通过", status["message"])
            self.assertEqual(status["current_version"], "20261214_103000")

    def test_core_failure_rolls_back(self):
        with TemporaryDirectory() as tmp:
            config = load_config(sandbox_root=tmp)
            engine = UpdaterEngine(config, mode="dry-run",
                                   sleep=lambda s: None)
            real_run_verify = engine._run_verify

            def patched(expected_version=None, poll_core=False):
                report = real_run_verify(expected_version, poll_core)
                for check in report["checks"]:
                    if check["id"] in CORE_CHECK_IDS:
                        check["status"] = "FAIL"
                        check["summary"] = "核心失败（注入）"
                report["overall_status"] = "FAIL"
                engine.verify_report = report
                return report

            engine._run_verify = patched
            status = engine.update()
            self.assertEqual(status["state"], "ROLLED_BACK")
            self.assertEqual(status["current_version"], "20261210_165748")


if __name__ == "__main__":
    unittest.main()
