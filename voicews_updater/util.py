"""Parsing and path-safety helpers (standard library only).

The rsync / key=value parsers here were drafted with the help of an external
coding model on redacted, generic prompts and then verified by the local
test suite.
"""

from __future__ import annotations

import re
from pathlib import Path

# Substrings that the voice system's stop script pattern-kills.  The updater
# must never carry any of them in its own process command line, otherwise
# stopping the voice service would kill the updater itself.  They are built
# by concatenation so the literals never appear in this source file either.
FORBIDDEN_CMDLINE_SUBSTRINGS = (
    "chat." + "launch.py",
    "ros2_" + "asr_service",
    "voice_system/" + "start.sh",
)


def cmdline_is_safe(argv) -> bool:
    joined = " ".join(str(a) for a in argv)
    return not any(s in joined for s in FORBIDDEN_CMDLINE_SUBSTRINGS)


def parse_key_value_info(text: str) -> dict:
    """Parse ``key=value`` lines (release info / env files).

    Blank lines and ``#`` comments are ignored, a leading ``export`` is
    tolerated and surrounding quotes on the value are stripped.
    """
    result = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key] = value
    return result


_RSYNC_ENTRY = re.compile(
    r"^(?P<mode>[bcdlps-][rwxStTs-]{9})\s+"
    r"(?P<size>\d[\d,]*)\s+"
    r"\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+"
    r"(?P<name>.*)$"
)


def parse_rsync_list_only(text: str) -> list:
    """Parse ``rsync --list-only`` output into entry dicts.

    Each entry: ``{mode, name, link_target, size}``.  Header / malformed
    lines are ignored; names may contain spaces.
    """
    entries = []
    for line in (text or "").splitlines():
        match = _RSYNC_ENTRY.match(line.rstrip("\r\n"))
        if not match:
            continue
        mode = match.group("mode")
        name = match.group("name").rstrip()
        if not name:
            continue
        link_target = None
        if mode.startswith("l") and " -> " in name:
            name, link_target = name.split(" -> ", 1)
            link_target = link_target.strip()
        entries.append(
            {
                "mode": mode,
                "name": name.strip(),
                "link_target": link_target,
                "size": int(match.group("size").replace(",", "")),
            }
        )
    return entries


_VERSION_RE = re.compile(r"^\d{8}_\d{6}$")


def latest_from_listing(text: str):
    """Return the version the ``latest`` symlink points at, or None.

    Falls back to the newest version-shaped directory name only when the
    listing has no ``latest`` symlink at all.
    """
    entries = parse_rsync_list_only(text)
    for entry in entries:
        if entry["name"] == "latest" and entry["link_target"]:
            target = entry["link_target"].rstrip("/")
            return target.rsplit("/", 1)[-1] or None
    versions = [
        e["name"].rstrip("/")
        for e in entries
        if e["mode"].startswith("d") and _VERSION_RE.match(e["name"].rstrip("/"))
    ]
    return max(versions) if versions else None


def versions_from_listing(text: str) -> list:
    """All version-shaped directory names in a listing, newest first."""
    versions = [
        e["name"].rstrip("/")
        for e in parse_rsync_list_only(text)
        if e["mode"].startswith("d") and _VERSION_RE.match(e["name"].rstrip("/"))
    ]
    return sorted(set(versions), reverse=True)


def parse_rsync_progress(line: str):
    """Extract a whole-number percentage from an rsync progress line."""
    for match in re.finditer(r"(?<!\S)(\d{1,3})%(?=\s|$)", line or ""):
        percent = int(match.group(1))
        if 0 <= percent <= 100:
            return percent
    return None


def is_safe_backup_name(name: str) -> bool:
    """A backup name is a plain, bounded file name without traversal."""
    return (
        isinstance(name, str)
        and 1 <= len(name) <= 128
        and re.fullmatch(r"[A-Za-z0-9._-]+", name) is not None
        and ".." not in name
        and not name.startswith((".", "-"))
    )


def ensure_within(base, candidate) -> Path:
    """Resolve ``candidate`` and raise ValueError if it escapes ``base``.

    Rejects ``..`` components outright and resolves symlinks, so a symlinked
    path that points outside ``base`` is refused too.
    """
    base_path = Path(base).resolve()
    candidate_path = Path(candidate)
    if ".." in candidate_path.parts:
        raise ValueError("路径包含 ..，已拒绝")
    if candidate_path.is_absolute():
        resolved = candidate_path.resolve()
    else:
        resolved = (base_path / candidate_path).resolve()
    try:
        resolved.relative_to(base_path)
    except ValueError as exc:
        raise ValueError("路径超出允许目录，已拒绝") from exc
    return resolved
