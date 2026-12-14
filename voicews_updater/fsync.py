"""Filesystem synchronisation with the protected-data whitelist.

The whitelist matches the existing deploy scripts exactly: tour drafts /
publications / checkpoints, logs and partial-transfer leftovers inside the
install directory must never be overwritten or deleted by an update.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
from pathlib import Path

from .util import is_safe_backup_name

# Root-anchored protected patterns (posix relative paths).
_PROTECTED_EXACT = {
    "config/tour/tour_drafts.json",
}
_PROTECTED_GLOBS = (
    "voice_system_*.tar.gz",  # root only
    "config/tour/tour_publications.json*",
    "config/tour/tour_task_checkpoint.json*",
)
_PROTECTED_DIRS = ("logs", "log", ".rsync-partial")


def is_protected(rel_posix: str) -> bool:
    rel = rel_posix.strip("/")
    if not rel:
        return False
    first = rel.split("/", 1)[0]
    if first in _PROTECTED_DIRS:
        return True
    if rel in _PROTECTED_EXACT:
        return True
    return any(fnmatch.fnmatchcase(rel, pattern) for pattern in _PROTECTED_GLOBS)


RSYNC_EXCLUDES = (
    "--exclude", "/logs/",
    "--exclude", "/log/",
    "--exclude", "/.rsync-partial/",
    "--exclude", "/voice_system_*.tar.gz",
    "--exclude", "/config/tour/tour_drafts.json",
    "--exclude", "/config/tour/tour_publications.json*",
    "--exclude", "/config/tour/tour_task_checkpoint.json*",
)


def _copy_file(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    shutil.copy2(src, dst)


def sync_tree(src, dst, delete=True, progress=None):
    """Copy ``src`` onto ``dst`` honouring the protected whitelist.

    Protected paths in ``dst`` are neither overwritten nor deleted, and
    protected paths in ``src`` are not copied over them.  Symlinks are
    recreated verbatim and never followed during deletion.
    """
    src = Path(src)
    dst = Path(dst)
    if not src.is_dir():
        raise FileNotFoundError(f"源目录不存在：{src}")
    dst.mkdir(parents=True, exist_ok=True)
    seen = set()
    total = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(src)
        # Do not descend into protected directories.
        dirs[:] = [
            d for d in dirs
            if not is_protected((rel_root / d).as_posix())
        ]
        for name in list(dirs):
            rel = rel_root / name
            seen.add(rel.as_posix())
            target = dst / rel
            source = src / rel
            if source.is_symlink():
                if target.is_symlink() or target.exists():
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(os.readlink(source), target)
                dirs.remove(name)
            else:
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    target.unlink()
                target.mkdir(parents=True, exist_ok=True)
        for name in files:
            rel = rel_root / name
            rel_posix = rel.as_posix()
            if is_protected(rel_posix):
                continue
            seen.add(rel_posix)
            source = src / rel
            target = dst / rel
            if source.is_symlink():
                if target.is_symlink() or target.exists():
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(os.readlink(source), target)
            else:
                _copy_file(source, target)
            total += 1
            if progress and total % 200 == 0:
                progress(total)
    if delete:
        for root, dirs, files in os.walk(dst, topdown=False, followlinks=False):
            root_path = Path(root)
            rel_root = root_path.relative_to(dst)
            for name in files:
                rel = (rel_root / name).as_posix()
                if rel not in seen and not is_protected(rel):
                    (dst / rel).unlink()
            for name in dirs:
                rel = (rel_root / name).as_posix()
                target = dst / rel
                if rel not in seen and not is_protected(rel):
                    if target.is_symlink():
                        target.unlink()
                    else:
                        try:
                            target.rmdir()
                        except OSError:
                            pass
    return total


def seed_stage(install_dir, stage_dir):
    """Seed an empty stage dir from the current install (hardlinks first).

    This keeps rsync downloads incremental.  Protected data is not seeded.
    """
    install_dir = Path(install_dir)
    stage_dir = Path(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)
    if any(stage_dir.iterdir()):
        return False
    if not (install_dir / "install").is_dir():
        return False
    for root, dirs, files in os.walk(install_dir, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(install_dir)
        dirs[:] = [d for d in dirs if not is_protected((rel_root / d).as_posix())]
        for name in dirs:
            (stage_dir / rel_root / name).mkdir(parents=True, exist_ok=True)
        for name in files:
            rel = rel_root / name
            if is_protected(rel.as_posix()):
                continue
            source = install_dir / rel
            target = stage_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                if not target.exists() and not target.is_symlink():
                    os.symlink(os.readlink(source), target)
                continue
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)
    return True


def make_backup(config, name: str) -> Path:
    """Back up the current install plus robot.env / config/tour sidecars."""
    if not is_safe_backup_name(name):
        raise ValueError(f"备份名称不合法：{name!r}")
    backup_root = Path(config.backup_dir)
    backup_root.mkdir(parents=True, exist_ok=True)
    target = backup_root / name
    if target.is_symlink():
        raise ValueError("备份目标是符号链接，已拒绝")
    if target.exists():
        raise ValueError(f"备份已存在：{name}")
    _hardlink_tree(config.install_dir, target)
    meta = backup_root / f"{name}.meta"
    meta.mkdir(parents=True, exist_ok=True)
    if config.robot_env_path.is_file():
        shutil.copy2(config.robot_env_path, meta / "robot.env")
    # Refresh mtime to backup completion time for prune ordering.
    os.utime(target, None)
    tour_dir = Path(config.install_dir) / "config" / "tour"
    if tour_dir.is_dir():
        sync_tree(tour_dir, meta / "config" / "tour", delete=False)
    return target


def list_backups(config) -> list:
    backup_root = Path(config.backup_dir)
    if not backup_root.is_dir():
        return []
    backups = []
    for entry in backup_root.iterdir():
        if entry.is_dir() and not entry.is_symlink() and entry.name.startswith("voice_system_") \
                and not entry.name.endswith(".meta"):
            version = None
            try:
                version = (entry / ".deployed_version").read_text(
                    encoding="utf-8", errors="replace"
                ).strip() or None
            except OSError:
                pass
            backups.append(
                {"name": entry.name, "version": version, "mtime": entry.stat().st_mtime}
            )
    backups.sort(key=lambda b: (b["mtime"], b["name"]), reverse=True)
    return backups


def prune_backups(config, keep=2):
    """Keep only the newest ``keep`` backups (and their .meta sidecars)."""
    keep = max(1, int(keep))
    removed = []
    for backup in list_backups(config)[keep:]:
        target = Path(config.backup_dir) / backup["name"]
        meta = Path(config.backup_dir) / f"{backup['name']}.meta"
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
            removed.append(backup["name"])
        if meta.is_dir() and not meta.is_symlink():
            shutil.rmtree(meta)
    return removed


def _hardlink_tree(src, dst):
    """Snapshot ``src`` into ``dst`` with hardlinks where possible.

    Logs / partial-transfer leftovers are skipped; everything else
    (including protected tour data) is included.  Callers must replace
    files rather than modify them in place afterwards, which sync_tree
    and the version writer both do.
    """
    src, dst = Path(src), Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(src)
        dirs[:] = [d for d in dirs
                   if (rel_root / d).as_posix().split("/", 1)[0]
                   not in ("logs", "log", ".rsync-partial")]
        for name in dirs:
            (dst / rel_root / name).mkdir(parents=True, exist_ok=True)
        for name in files:
            rel = rel_root / name
            if rel.as_posix().split("/", 1)[0] in ("logs", "log", ".rsync-partial"):
                continue
            if "/" not in rel.as_posix() and fnmatch.fnmatchcase(name, "voice_system_*.tar.gz"):
                continue
            source, target = src / rel, dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                if not target.exists() and not target.is_symlink():
                    os.symlink(os.readlink(source), target)
                continue
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)
