"""Atomic audit files for independently resumable paper sessions."""
import json
import os
import socket
import time
from pathlib import Path
from tempfile import NamedTemporaryFile


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def replace_file(source, destination):
    """Allow a concurrent status read to release its Windows file handle."""
    for attempt in range(6):
        try:
            os.replace(source, destination)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32) or attempt == 5:
                raise
            time.sleep(0.02)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(value, handle, indent=2, default=str, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Journal:
    def __init__(self, directory):
        self.directory = directory

    def session_path(self, day):
        return self.directory / f"session_{day}.json"

    def read(self, day):
        return read_json(self.session_path(day))

    def save(self, record):
        write_json(self.session_path(record["trade_date"]), record)

    def records(self):
        for path in sorted(self.directory.glob("session_*.json")):
            yield read_json(path)

    def lock(self):
        lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            lock.bind(("127.0.0.1", 47614))
        except OSError as error:
            lock.close()
            raise SystemExit("The cash-equity paper engine is already running") from error
        return lock
