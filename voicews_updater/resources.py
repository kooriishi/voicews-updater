"""Access to the bundled ``packaging/`` resources.

Works in every distribution form:

* source checkout / installed package: ``<project>/packaging/<name>``
* PyInstaller onefile: ``sys._MEIPASS/packaging/<name>``
* zipapp single file: ``packaging/<name>`` inside the .pyz archive
  (``sys.argv[0]`` is the archive)
"""

from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path

PACKAGING_FILES = (
    "voicews-updater-apply",
    "voicews-updater.sudoers",
    "voice-updater.desktop",
    "launch_ui.sh",
    "updater.env.example",
    "install_updater.sh",
    "uninstall_updater.sh",
    "build_executable.sh",
)

EXECUTABLE_FILES = {
    "voicews-updater-apply",
    "launch_ui.sh",
    "install_updater.sh",
    "uninstall_updater.sh",
    "build_executable.sh",
}


def _candidate_dirs():
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        yield Path(meipass) / "packaging"
    package_dir = Path(__file__).resolve().parent
    yield package_dir.parent / "packaging"
    yield package_dir / "packaging"


def read_resource(name: str) -> bytes:
    if name not in PACKAGING_FILES:
        raise ValueError(f"未知打包资源：{name}")
    for directory in _candidate_dirs():
        candidate = directory / name
        try:
            if candidate.is_file():
                return candidate.read_bytes()
        except OSError:
            continue
    # zipapp: packaging/ lives inside the archive next to the package.
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and zipfile.is_zipfile(argv0):
        with zipfile.ZipFile(argv0) as archive:
            return archive.read(f"packaging/{name}")
    raise FileNotFoundError(f"找不到打包资源：packaging/{name}")


def extract_resources(dest) -> Path:
    """Write all packaging resources into ``dest`` and return it."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for name in PACKAGING_FILES:
        target = dest / name
        target.write_bytes(read_resource(name))
        os.chmod(target, 0o755 if name in EXECUTABLE_FILES else 0o644)
    return dest


def self_executable_path():
    """Path of the running single-file executable, or None in source mode."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and zipfile.is_zipfile(argv0):
        return Path(argv0).resolve()
    return None
