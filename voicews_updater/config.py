"""Configuration loading.

The updater reads the same ``release.env`` style key=value format the
existing publish/pull tooling uses, plus a few updater-specific keys.
Preset server addresses live only in the robot-local config file
(default ``/opt/robot/state/updater.env``), never in this repo.  The SSH
password is entered in the UI at connect time and is never stored.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .connection import parse_server_entry
from .util import parse_key_value_info

PROFILES = ("wheel", "two_feet")
PROFILE_LABELS = {"wheel": "轮式 wheel", "two_feet": "双足 two_feet", "dog": "机器狗 dog"}

DEFAULT_CONFIG_PATH = "/opt/robot/state/updater.env"


@dataclass
class Config:
    profile: str = "wheel"
    variant: str = "voicews-cad"
    release_root: str = "/media/ubuntu/DATA/voicews_release"
    pull_servers: list = field(default_factory=list)
    server_port: int = 22
    server_user: str = "ubuntu"
    robot_user: str = "hoson"
    install_dir: Path = Path("/opt/robot/current/voice_system")
    state_dir: Path = Path("/opt/robot/state")
    backup_dir: Path = Path("/opt/robot/backup")
    stage_dir: Path = Path("/tmp/voice_system_deploy_hoson")
    service: str = "robot-voice"
    min_free_bytes: int = 5 * 1024 ** 3
    health_timeout: float = 60.0
    health_interval: float = 2.0
    tour_check: str = "warn"  # warn | strict | off
    helper_path: str = "/usr/local/libexec/voicews-updater-apply"
    bashrc_path: Path = None  # defaults to ~/.bashrc of the running user
    sandbox_root: Path = None
    # -- post-update verification / inspection (verify.py) -------------
    var_lib_dir: Path = Path("/var/lib/voicews")
    home_dir: Path = None  # defaults to the running user's home
    etc_dir: Path = Path("/etc")
    # Cloud LLM/TTS endpoints for the F2 probe, resolved only from
    # robot-local config (never hard-coded): "host:port,host:port".
    cloud_endpoints: list = field(default_factory=list)
    verify_command_timeout: float = 10.0
    verify_poll_timeout: float = 60.0
    verify_poll_interval: float = 5.0
    verify_migrate_preview: bool = False
    verify_total_timeout: float = 180.0

    @property
    def profile_label(self) -> str:
        return PROFILE_LABELS.get(self.profile, self.profile)

    @property
    def robot_env_path(self) -> Path:
        return self.state_dir / "robot.env"

    def server_profile_root(self) -> str:
        return f"{self.release_root.rstrip('/')}/{self.variant}/{self.profile}"

    def server_presets(self) -> list:
        """Preset servers from VOICEWS_PULL_SERVERS for the UI dropdown."""
        presets = []
        for entry in self.pull_servers:
            parsed = parse_server_entry(
                entry, default_user=self.server_user,
                default_port=self.server_port)
            if parsed and parsed not in presets:
                presets.append(parsed)
        return presets


def _read_env_file(path):
    try:
        return parse_key_value_info(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


def detect_profile(install_dir: Path):
    """Best-effort profile detection from an existing installation."""
    marker = Path(install_dir) / "install" / ".voicews_profile"
    try:
        value = marker.read_text(encoding="utf-8", errors="replace").strip()
        if value in PROFILES:
            return value
    except OSError:
        pass
    info_file = Path(install_dir) / ".voicews_release_info"
    try:
        info = parse_key_value_info(info_file.read_text(encoding="utf-8", errors="replace"))
        if info.get("profile") in PROFILES:
            return info["profile"]
    except OSError:
        pass
    return None


def current_version(install_dir: Path):
    """Return (version, commit) of the installed release, either may be None."""
    install_dir = Path(install_dir)
    version = None
    commit = None
    try:
        version = (install_dir / ".deployed_version").read_text(
            encoding="utf-8", errors="replace"
        ).strip() or None
    except OSError:
        pass
    try:
        manifest = json.loads(
            (install_dir / "manifest.json").read_text(encoding="utf-8", errors="replace")
        )
        version = version or manifest.get("release_id") or None
        commit = manifest.get("git_commit") or None
    except (OSError, ValueError):
        pass
    try:
        info = parse_key_value_info(
            (install_dir / ".voicews_release_info").read_text(
                encoding="utf-8", errors="replace"
            )
        )
        commit = commit or info.get("commit") or None
    except OSError:
        pass
    return version, commit


def robot_env_value(config: Config, key: str):
    values = _read_env_file(config.robot_env_path)
    return values.get(key)


def load_config(config_path=None, overrides=None, sandbox_root=None) -> Config:
    """Load config from file + environment + explicit overrides.

    Precedence: overrides > environment > config file > defaults.
    With ``sandbox_root`` every robot path is remapped under the sandbox so
    dry-run mode can never touch the real installation.
    """
    values = {}
    path = config_path or os.environ.get("VOICEWS_UPDATER_CONFIG") or DEFAULT_CONFIG_PATH
    values.update(_read_env_file(path))
    for key in list(values) + [
        "VOICEWS_PROFILE", "VOICEWS_VARIANT", "VOICEWS_RELEASE_ROOT",
        "VOICEWS_PULL_SERVERS", "VOICEWS_SERVER_PORT", "VOICEWS_SERVER_USER",
        "VOICEWS_ROBOT_USER", "VOICEWS_INSTALL_DIR", "VOICEWS_STATE_DIR",
        "VOICEWS_BACKUP_DIR", "VOICEWS_STAGE_DIR", "VOICEWS_MIN_FREE_GB",
        "VOICEWS_HEALTH_TIMEOUT", "VOICEWS_TOUR_CHECK",
        "VOICEWS_VAR_LIB_DIR", "VOICEWS_CLOUD_ENDPOINTS",
        "VOICEWS_VERIFY_TIMEOUT", "VOICEWS_VERIFY_POLL_TIMEOUT",
        "VOICEWS_VERIFY_MIGRATE_PREVIEW",
    ]:
        if os.environ.get(key):
            values[key] = os.environ[key]
    if overrides:
        values.update({k: v for k, v in overrides.items() if v is not None})

    cfg = Config()
    if values.get("VOICEWS_VARIANT"):
        cfg.variant = values["VOICEWS_VARIANT"]
    if values.get("VOICEWS_RELEASE_ROOT"):
        cfg.release_root = values["VOICEWS_RELEASE_ROOT"]
    if values.get("VOICEWS_PULL_SERVERS"):
        cfg.pull_servers = values["VOICEWS_PULL_SERVERS"].split()
    if values.get("VOICEWS_SERVER_PORT"):
        try:
            cfg.server_port = int(values["VOICEWS_SERVER_PORT"])
        except ValueError:
            pass
    if values.get("VOICEWS_SERVER_USER"):
        cfg.server_user = values["VOICEWS_SERVER_USER"]
    if values.get("VOICEWS_ROBOT_USER"):
        cfg.robot_user = values["VOICEWS_ROBOT_USER"]
    for key, attr in (
        ("VOICEWS_INSTALL_DIR", "install_dir"),
        ("VOICEWS_STATE_DIR", "state_dir"),
        ("VOICEWS_BACKUP_DIR", "backup_dir"),
        ("VOICEWS_STAGE_DIR", "stage_dir"),
    ):
        if values.get(key):
            setattr(cfg, attr, Path(values[key]))
    if values.get("VOICEWS_MIN_FREE_GB"):
        try:
            cfg.min_free_bytes = int(float(values["VOICEWS_MIN_FREE_GB"]) * 1024 ** 3)
        except ValueError:
            pass
    if values.get("VOICEWS_HEALTH_TIMEOUT"):
        try:
            cfg.health_timeout = float(values["VOICEWS_HEALTH_TIMEOUT"])
        except ValueError:
            pass
    if values.get("VOICEWS_TOUR_CHECK") in ("warn", "strict", "off"):
        cfg.tour_check = values["VOICEWS_TOUR_CHECK"]
    if values.get("VOICEWS_VAR_LIB_DIR"):
        cfg.var_lib_dir = Path(values["VOICEWS_VAR_LIB_DIR"])
    if values.get("VOICEWS_CLOUD_ENDPOINTS"):
        cfg.cloud_endpoints = [values["VOICEWS_CLOUD_ENDPOINTS"]]
    for key, attr in (
        ("VOICEWS_VERIFY_TIMEOUT", "verify_command_timeout"),
        ("VOICEWS_VERIFY_POLL_TIMEOUT", "verify_poll_timeout"),
    ):
        if values.get(key):
            try:
                setattr(cfg, attr, float(values[key]))
            except ValueError:
                pass
    if values.get("VOICEWS_VERIFY_MIGRATE_PREVIEW") in ("1", "true"):
        cfg.verify_migrate_preview = True
    cfg.home_dir = Path.home()
    cfg.bashrc_path = cfg.home_dir / ".bashrc"

    if sandbox_root:
        root = Path(sandbox_root).expanduser().resolve()
        cfg.sandbox_root = root
        cfg.install_dir = root / "opt/robot/current/voice_system"
        cfg.state_dir = root / "opt/robot/state"
        cfg.backup_dir = root / "opt/robot/backup"
        cfg.stage_dir = root / "tmp/voice_system_deploy_hoson"
        cfg.var_lib_dir = root / "var/lib/voicews"
        cfg.home_dir = root / "home/robot"
        cfg.etc_dir = root / "etc"
        cfg.bashrc_path = cfg.home_dir / ".bashrc"
        if not values.get("VOICEWS_MIN_FREE_GB"):
            cfg.min_free_bytes = 1 * 1024 ** 2

    profile = values.get("VOICEWS_PROFILE")
    if profile in PROFILES:
        cfg.profile = profile
    else:
        detected = detect_profile(cfg.install_dir)
        if detected:
            cfg.profile = detected
    return cfg
