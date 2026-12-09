"""IST clock and the shared run log."""
import sys
from datetime import datetime
from threading import Lock

from config.settings import IST, OUT_DIR

_log_lock = Lock()


def now():
    return datetime.now(IST)


def print_status(message):
    with _log_lock:
        if sys.stdout.encoding:
            message = message.encode(sys.stdout.encoding, errors="replace").decode(sys.stdout.encoding)
        print(message, flush=True)


def log(message, *, terminal=True):
    line = f"{now():%Y-%m-%d %H:%M:%S} {message}"
    with _log_lock:
        if terminal:
            print(line, flush=True)
        OUT_DIR.mkdir(exist_ok=True)
        with (OUT_DIR / "run.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
