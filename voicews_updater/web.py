"""Local HTTP API + SSE progress stream.  Binds 127.0.0.1 only."""

from __future__ import annotations

import json
import queue
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import __version__
from .connection import ServerConnectionError
from .state import BusyError
from .ui import render_html

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class UpdaterServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, engine, host="127.0.0.1", port=8765):
        if host not in LOOPBACK_HOSTS:
            raise ValueError("更新器只允许监听本机回环地址（127.0.0.1）")
        self.engine = engine
        self.token = secrets.token_urlsafe(24)
        super().__init__((host, port), _Handler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"


class _Handler(BaseHTTPRequestHandler):
    server_version = f"voicews-updater/{__version__}"
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------
    @property
    def engine(self):
        return self.server.engine

    def log_message(self, fmt, *args):  # keep console quiet
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in LOOPBACK_HOSTS

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _run_async(self, fn):
        def target():
            try:
                fn()
            except BusyError:
                pass
            except Exception as exc:  # engine already reports via state
                self.engine.machine.log(f"后台操作异常：{exc}")
        threading.Thread(target=target, daemon=True).start()

    # -- routes ------------------------------------------------------------
    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "只允许本机访问"})
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, render_html(self.server.token),
                              "text/html; charset=utf-8")
        if path == "/api/status":
            return self._send(200, self.engine.status())
        if path == "/api/verify":
            report = self.engine.verify_report
            if report is None:
                return self._send(404, {"error": "尚未运行巡检"})
            return self._send(200, report)
        if path == "/api/connection":
            status = self.engine.status()
            return self._send(200, status["connection"])
        if path == "/api/logs":
            status = self.engine.status()
            lines = [
                f"voicews-updater {__version__} 诊断日志",
                f"模式：{status['mode']} 机型：{status['profile_label']}",
                f"当前版本：{status['current_version']} 状态：{status['state']}",
                f"服务：{status['service']['label']} 导览：{status['tour']['label']}",
                f"服务器连接：{status['connection']['label']}",
                "",
                *status["logs"],
            ]
            return self._send(200, "\n".join(lines) + "\n",
                              "text/plain; charset=utf-8")
        if path == "/api/events":
            return self._events()
        return self._send(404, {"error": "不存在的页面"})

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "只允许本机访问"})
        if self.headers.get("X-Updater-Token") != self.server.token:
            return self._send(403, {"error": "令牌校验失败，请刷新页面后重试"})
        path = urlparse(self.path).path
        body = self._read_json()
        engine = self.engine
        if engine.machine.busy and path in (
                "/api/check", "/api/update", "/api/rollback",
                "/api/connect", "/api/disconnect", "/api/verify"):
            return self._send(409, {"error": "已有操作正在进行，请等待完成后再试",
                                    **engine.status()})
        if path == "/api/connect":
            # Synchronous: establishing the master connection takes a
            # moment and the UI needs the result (and any password error)
            # right away.  The password is only in this request body and
            # backend memory during connect; it is never logged/stored.
            password = body.get("password")
            try:
                result = engine.connect_server(
                    body.get("host"), body.get("user"),
                    body.get("port"), password)
            except ServerConnectionError as exc:
                return self._send(400, {"error": str(exc), **engine.status()})
            finally:
                password = None
                body.pop("password", None)
            return self._send(200, result)
        elif path == "/api/disconnect":
            return self._send(200, engine.disconnect_server())
        elif path == "/api/verify":
            # Read-only inspection; runs in background, report arrives
            # via SSE status (verify_report) and GET /api/verify.
            self._run_async(lambda: engine.verify(
                expected_version=body.get("expected_version")))
        elif path == "/api/check":
            self._run_async(engine.check)
        elif path == "/api/update":
            source = body.get("source") or "remote"
            if source not in ("remote", "local"):
                return self._send(400, {"error": "更新来源不合法"})
            self._run_async(lambda: engine.update(
                source_type=source,
                local_path=body.get("local_path"),
                version=body.get("version"),
            ))
        elif path == "/api/rollback":
            self._run_async(lambda: engine.rollback(body.get("backup")))
        else:
            return self._send(404, {"error": "不存在的操作"})
        return self._send(202, engine.status())

    def _events(self):
        q = self.engine.machine.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            def send_status():
                payload = json.dumps(self.engine.status(), ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()

            send_status()
            while True:
                try:
                    q.get(timeout=15)
                    send_status()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.engine.machine.unsubscribe(q)
