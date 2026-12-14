"""Updater state machine, progress and log fan-out for SSE subscribers."""

from __future__ import annotations

import queue
import threading
import time
from enum import Enum


class State(str, Enum):
    IDLE = "IDLE"
    CHECKING = "CHECKING"
    READY = "READY"
    PREFLIGHT = "PREFLIGHT"
    DOWNLOADING = "DOWNLOADING"
    VERIFYING_STAGE = "VERIFYING_STAGE"
    BACKING_UP = "BACKING_UP"
    APPLYING = "APPLYING"
    HEALTH_CHECKING = "HEALTH_CHECKING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"


BUSY_STATES = {
    State.CHECKING, State.PREFLIGHT, State.DOWNLOADING, State.VERIFYING_STAGE,
    State.BACKING_UP, State.APPLYING, State.HEALTH_CHECKING, State.ROLLING_BACK,
}

STAGE_LABELS = {
    State.IDLE: "待命",
    State.CHECKING: "正在检查状态与版本",
    State.READY: "已就绪",
    State.PREFLIGHT: "正在做更新前安全检查",
    State.DOWNLOADING: "正在下载新版本（语音服务仍在运行）",
    State.VERIFYING_STAGE: "正在校验新版本运行环境",
    State.BACKING_UP: "正在停止语音服务并备份当前版本",
    State.APPLYING: "正在安装新版本",
    State.HEALTH_CHECKING: "正在重启语音服务并健康检查",
    State.SUCCEEDED: "更新成功",
    State.FAILED: "更新失败",
    State.ROLLING_BACK: "正在回滚到上一版本",
    State.ROLLED_BACK: "已回滚到上一版本",
}

# Rough progress anchors per stage; download reports real rsync percentages
# mapped into its band.
STAGE_PROGRESS = {
    State.IDLE: 0,
    State.CHECKING: 5,
    State.READY: 0,
    State.PREFLIGHT: 10,
    State.DOWNLOADING: 20,
    State.VERIFYING_STAGE: 65,
    State.BACKING_UP: 75,
    State.APPLYING: 85,
    State.HEALTH_CHECKING: 93,
    State.SUCCEEDED: 100,
    State.FAILED: 100,
    State.ROLLING_BACK: 95,
    State.ROLLED_BACK: 100,
}


class BusyError(RuntimeError):
    """Raised when an operation is attempted while another is running."""


class StateMachine:
    def __init__(self):
        self._lock = threading.Lock()
        self._op_lock = threading.Lock()
        self.state = State.IDLE
        self.progress = 0
        self.message = ""
        self.error = None
        self.logs = []
        self._subscribers = []
        self.updated_at = time.time()

    # -- operation guard -------------------------------------------------
    def begin_operation(self):
        if not self._op_lock.acquire(blocking=False):
            raise BusyError("已有操作正在进行，请等待完成后再试")
        return _OperationGuard(self)

    @property
    def busy(self) -> bool:
        return self.state in BUSY_STATES

    # -- mutation --------------------------------------------------------
    def transition(self, state: State, message=None, progress=None):
        with self._lock:
            self.state = state
            self.progress = STAGE_PROGRESS[state] if progress is None else progress
            if message is not None:
                self.message = message
            if state not in (State.FAILED, State.ROLLED_BACK):
                self.error = None
            self.updated_at = time.time()
        self._publish()

    def set_progress(self, progress: int, message=None):
        with self._lock:
            self.progress = max(0, min(100, int(progress)))
            if message is not None:
                self.message = message
            self.updated_at = time.time()
        self._publish()

    def fail(self, error: str, state: State = State.FAILED):
        with self._lock:
            self.state = state
            self.progress = 100
            self.error = error
            self.message = error
            self.updated_at = time.time()
        self.log(f"[错误] {error}")
        self._publish()

    def log(self, line: str):
        stamp = time.strftime("%H:%M:%S")
        entry = f"[{stamp}] {line}"
        with self._lock:
            self.logs.append(entry)
            if len(self.logs) > 500:
                self.logs = self.logs[-500:]
        self._publish()

    # -- subscription ----------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _publish(self):
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(True)
            except queue.Full:
                pass

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state.value,
                "stage_label": STAGE_LABELS[self.state],
                "busy": self.state in BUSY_STATES,
                "progress": self.progress,
                "message": self.message,
                "error": self.error,
                "logs": list(self.logs[-200:]),
                "updated_at": self.updated_at,
            }


class _OperationGuard:
    def __init__(self, machine: StateMachine):
        self._machine = machine

    def __enter__(self):
        return self._machine

    def __exit__(self, *exc):
        self._machine._op_lock.release()
        return False
