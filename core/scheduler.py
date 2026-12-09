"""Coordinate independent strategy ticks and a common graceful stop."""
import signal
from threading import Event, Thread

from market_data.clock import log, now

_stop = Event()


def request_stop(*_):
    _stop.set()


def stopped():
    return _stop.is_set()


def check_stop():
    if stopped():
        raise KeyboardInterrupt


def wait_or_stop(seconds):
    _stop.wait(max(0, seconds))
    check_stop()


def clock():
    return f"{now():%H:%M:%S}"


def wait_until(hhmmss):
    check_stop()
    while clock() < hhmmss:
        wait_or_stop(0.5)


def wait_until_time(target):
    check_stop()
    seconds = (target - now()).total_seconds()
    if seconds > 0:
        wait_or_stop(seconds)


def _serve(name, tick):
    while not stopped():
        try:
            wait_or_stop(tick())
        except KeyboardInterrupt:
            return
        except (Exception, SystemExit) as error:
            log(f"{name}: {error!r}. Retrying in 40 seconds.")
            _stop.wait(40)


def run_workers(workers, *, on_start=None):
    """Run one worker per portfolio so a blocking market window stays local."""
    _stop.clear()
    previous_handler = signal.signal(signal.SIGINT, request_stop)
    threads = []
    try:
        if on_start is not None:
            on_start()
        for name, tick in workers.items():
            worker = Thread(target=_serve, args=(name, tick), name=name)
            worker.start()
            threads.append(worker)
        while any(worker.is_alive() for worker in threads) and not _stop.wait(0.5):
            pass
    finally:
        request_stop()
        for worker in threads:
            worker.join()
        signal.signal(signal.SIGINT, previous_handler)
