"""Command line entry point.

Examples:
    python3 -m voicews_updater --mock
    python3 -m voicews_updater --mock --mock-scenario=health_fail
    python3 -m voicews_updater --dry-run --sandbox-root /tmp/voicews-sandbox
    voicews-updater --self-install     # 单个可执行文件自安装
    python3 -m voicews_updater serve --config /opt/robot/state/updater.env
    python3 -m voicews_updater check
    python3 -m voicews_updater update --local /media/hoson/USB/release
    python3 -m voicews_updater rollback
    voicews-updater --verify            # 只读系统巡检（人类可读摘要）
    voicews-updater --verify --json     # JSON 巡检报告，FAIL 时退出码非 0
    voicews-updater --mock --verify --json
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__
from .config import load_config
from .engine import MOCK_SCENARIOS, UpdaterEngine
from .resources import extract_resources, self_executable_path
from .state import BusyError
from .verify import render_text_summary
from .web import UpdaterServer

DEFAULT_PORT = 8765


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="voicews-updater",
        description="机器人语音系统一键更新工具",
    )
    parser.add_argument("--version", action="version",
                        version=f"voicews-updater {__version__}")
    parser.add_argument("action", nargs="?", default="serve",
                        choices=("serve", "check", "update", "rollback", "status", "verify"),
                        help="serve=打开更新界面（默认）")
    parser.add_argument("--config", help="updater.env 配置文件路径")
    parser.add_argument("--profile", choices=("wheel", "two_feet"),
                        help="机器人机型（默认从配置/已安装版本识别）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"本地界面端口（默认 {DEFAULT_PORT}，仅监听 127.0.0.1）")
    parser.add_argument("--mock", action="store_true",
                        help="模拟模式：不触碰真实机器人，演示完整流程")
    parser.add_argument("--mock-scenario", default="new_version",
                        choices=MOCK_SCENARIOS, help="模拟场景")
    parser.add_argument("--dry-run", action="store_true",
                        help="沙箱演练：在指定目录内真实做文件备份/同步/回滚")
    parser.add_argument("--sandbox-root",
                        help="dry-run 沙箱目录（默认 /tmp/voicews-updater-sandbox）")
    parser.add_argument("--local", metavar="DIR",
                        help="update 时从本地/U盘目录更新")
    parser.add_argument("--backup", metavar="NAME",
                        help="rollback 时指定备份名称（默认最新一份）")
    parser.add_argument("--self-install", action="store_true",
                        help="自安装：提取打包资源并安装到机器人"
                             "（以 sudo 运行时直接安装，普通用户运行时"
                             "给出下一步命令）")
    parser.add_argument("--verify", action="store_true",
                        help="只读系统巡检：更新后验证与健康检查报告"
                             "（不重启服务、不改配置）")
    parser.add_argument("--json", action="store_true",
                        help="--verify 时输出 JSON 报告")
    parser.add_argument("--expected-version", metavar="VERSION",
                        help="--verify 时核对期望的部署版本")
    parser.add_argument("--lock-file",
                        help="单实例锁文件（默认运行时目录下 voicews-updater.lock）")
    return parser


def _lock_path(args) -> Path:
    if args.lock_file:
        return Path(args.lock_file)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime and Path(runtime).is_dir() else Path("/tmp")
    return base / "voicews-updater.lock"


class SingleInstance:
    """flock-based single-instance guard."""

    def __init__(self, path: Path):
        self.path = path
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "w")
        try:
            fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            self._handle = None
            return False
        self._handle.write(str(os.getpid()))
        self._handle.flush()
        return True

    def release(self):
        if self._handle:
            try:
                fcntl.flock(self._handle, fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None


def self_install() -> int:
    """Install from the single-file executable.

    Extracts the bundled packaging resources; as root it runs the
    installer directly, as a normal user it prints the sudo command.
    """
    exe = self_executable_path()
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if is_root:
        dest = Path("/tmp/voicews-updater-packaging")
    else:
        data_home = os.environ.get("XDG_DATA_HOME") or str(
            Path.home() / ".local" / "share")
        dest = Path(data_home) / "voicews-updater" / "packaging"
    try:
        extract_resources(dest)
    except (OSError, ValueError) as exc:
        print(f"提取打包资源失败：{exc}", file=sys.stderr)
        return 1
    install_script = dest / "install_updater.sh"
    if exe is None:
        print("当前是源码运行方式，请直接运行：")
        print(f"  sudo bash {install_script}")
        return 0
    if is_root:
        print(f"正在安装 voicews-updater {__version__} …")
        proc = subprocess.run(
            ["/bin/bash", str(install_script), "--executable", str(exe)])
        return proc.returncode
    print("已提取安装资源到：" + str(dest))
    print("请运行下面这条命令完成安装（会安装桌面图标与特权 helper）：")
    print(f"  sudo bash {install_script} --executable {exe}")
    print("安装后双击桌面图标「语音系统更新」，选择服务器 IP、"
          "输入密码连接即可一键更新。")
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_install:
        return self_install()
    mode = "mock" if args.mock else ("dry-run" if args.dry_run else "normal")

    if mode == "normal" and hasattr(os, "geteuid") and os.geteuid() == 0:
        print("请不要以 root 运行更新器：界面和语音服务都以普通用户运行，"
              "特权操作由受限 helper 完成。", file=sys.stderr)
        return 2

    sandbox_root = None
    if mode == "dry-run":
        sandbox_root = args.sandbox_root or "/tmp/voicews-updater-sandbox"
    overrides = {}
    if args.profile:
        overrides["VOICEWS_PROFILE"] = args.profile
    config = load_config(args.config, overrides=overrides, sandbox_root=sandbox_root)
    engine = UpdaterEngine(config, mode=mode, mock_scenario=args.mock_scenario)

    if args.action == "status":
        print(json.dumps(engine.status(), ensure_ascii=False, indent=2))
        return 0

    if args.verify or args.action == "verify":
        # Read-only: no single-instance lock, so it can run while the
        # UI is open.
        try:
            report = engine.verify(expected_version=args.expected_version)
        except BusyError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(render_text_summary(report))
        return 0 if report["overall_status"] in ("PASS", "WARN") else 1

    lock = SingleInstance(_lock_path(args))
    if not lock.acquire():
        print("语音系统更新工具已经在运行，请切换到已打开的窗口。", file=sys.stderr)
        return 2
    try:
        if args.action == "serve":
            server = UpdaterServer(engine, host="127.0.0.1", port=args.port)
            print(f"机器人语音系统更新工具 {__version__}（{mode} 模式）")
            print(f"请在浏览器打开：{server.url}")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\n已退出。")
            finally:
                server.server_close()
            return 0
        try:
            if args.action == "check":
                result = engine.check()
            elif args.action == "update":
                result = engine.update(
                    source_type="local" if args.local else "remote",
                    local_path=args.local,
                )
            elif args.action == "rollback":
                result = engine.rollback(args.backup)
            else:  # pragma: no cover - argparse restricts choices
                return 2
        except BusyError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["state"] not in ("FAILED",) else 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
