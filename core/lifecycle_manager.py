"""Reusable single-instance locks and the options lifecycle."""
import os
import socket
import sys
from threading import Thread

from core import option_lifecycle
from execution.option_execution import publish_trailing_results
from market_data.clock import log
from storage.trade_repository import read_log


def instance_lock(port, label):
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", port))
    except OSError as error:
        lock.close()
        raise SystemExit(f"{label} is already running") from error
    return lock


def option_lock():
    return instance_lock(47613, "The options paper engine")


def closing_lock():
    return instance_lock(47615, "Closing Strength")


def keep_awake():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    elif sys.platform == "darwin":
        import subprocess
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])


class OptionsLifecycle:
    def __init__(self, groww):
        self.groww = groww
        self.memo = option_lifecycle.Memo()
        self.listener = None

    def start(self):
        if sys.platform == "win32" and sys.stdin is not None and sys.stdin.isatty():
            self.listener = Thread(target=option_lifecycle.listen_for_quit,
                                   args=(self.memo,), daemon=True)
            self.listener.start()
            log("Type quit and press Enter, or press Ctrl+C to stop.")

    def tick(self):
        try:
            option_lifecycle.step(self.groww, self.memo)
        finally:
            self.memo.activity = None
        return 20

    def close(self):
        try:
            self.memo.trailing.close()
            quit_at = self.memo.trailing.manual_quit_at
            if quit_at is not None:
                publish_trailing_results(quit_at.date(), read_log())
        finally:
            if self.listener is not None:
                self.listener.join(timeout=0.5)
