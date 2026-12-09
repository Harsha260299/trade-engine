"""One renewable, read-only Groww connection for all paper portfolios."""
import json
import os
import time
from collections import deque
from datetime import datetime, timedelta
from functools import partial
from threading import Lock
from urllib.request import urlopen

from config.settings import BASE, TOKEN_FILE
from core.scheduler import check_stop, wait_or_stop
from market_data.clock import log, now


LIVE_METHODS = {"get_ltp", "get_quote", "get_ohlc"}
DATA_METHODS = LIVE_METHODS | {"get_historical_candles", "get_order_margin_details"}


def request_token():
    import pyotp
    from growwapi import GrowwAPI

    key = os.environ["GROWW_DATA_API_KEY"]
    secret = os.environ["GROWW_DATA_TOTP_SECRET"]
    return GrowwAPI.get_access_token(api_key=key, totp=pyotp.TOTP(secret).now())


def last_six_am():
    six = now().replace(hour=6, minute=0, second=0, microsecond=0)
    return six if now() >= six else six - timedelta(days=1)


def get_token(force=False):
    if not force and TOKEN_FILE.exists():
        try:
            saved = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            created = datetime.fromisoformat(saved["created"])
            if created >= last_six_am() and saved["token"]:
                return saved["token"], created
        except (ValueError, KeyError, TypeError):
            pass
    token, created = request_token(), now()
    TOKEN_FILE.write_text(json.dumps({"token": token, "created": created.isoformat()}), encoding="utf-8")
    os.chmod(TOKEN_FILE, 0o600)
    log("new access token generated")
    return token, created


class LiveRateLimiter:
    """Enforce both rolling Groww live-data limits across portfolios."""

    def __init__(self):
        self.calls = deque()
        self.recent = deque()
        self.lock = Lock()

    def acquire(self, *, background=False):
        while True:
            check_stop()
            with self.lock:
                tick = time.monotonic()
                while self.calls and tick - self.calls[0] >= 60:
                    self.calls.popleft()
                while self.recent and tick - self.recent[0] >= 1:
                    self.recent.popleft()
                if len(self.calls) < 300 and len(self.recent) < 10:
                    self.calls.append(tick)
                    self.recent.append(tick)
                    return True
            if background:
                return False
            wait_or_stop(0.05)


live_limiter = LiveRateLimiter()


class Client:
    def __init__(self):
        from dotenv import load_dotenv
        from market_data.live_feed import LiveFeed

        load_dotenv(BASE / ".env")
        self._static_token = None
        if not all(os.environ.get(key) for key in ("GROWW_DATA_API_KEY", "GROWW_DATA_TOTP_SECRET")):
            self._static_token = os.environ.get("GROWW_ACCESS_TOKEN", "").strip()
            if not self._static_token:
                raise ValueError("Configure the Groww data key and TOTP secret or GROWW_ACCESS_TOKEN in .env")
        self._auth_lock = Lock()
        self._limiter = live_limiter
        self._api = None
        self.refresh(force=False)
        self.feed = LiveFeed(self)

    def close(self):
        self.feed.close()

    def refresh(self, force=True):
        from growwapi import GrowwAPI

        with self._auth_lock:
            if self._static_token:
                if self._api is None:
                    self._api = GrowwAPI(self._static_token)
                return
            if self._api is not None and not force and self._token_time >= last_six_am():
                return
            token, self._token_time = get_token(force)
            self._api = GrowwAPI(token)

    @property
    def api(self):
        self.refresh(force=False)
        return self._api

    def __getattr__(self, name):
        if name in DATA_METHODS:
            return partial(self.request, name)
        if name.isupper():
            return getattr(self.api, name)
        raise AttributeError(name)

    def get_all_instruments(self):
        import pandas as pd
        from growwapi import GrowwAPI

        check_stop()
        with urlopen(GrowwAPI.INSTRUMENT_CSV_URL, timeout=10) as source:
            return pd.read_csv(source, dtype=str)

    def request(self, name, *, background=False, **params):
        if name not in DATA_METHODS:
            raise AttributeError(name)
        check_stop()
        api = self.api
        if name in LIVE_METHODS and not self._limiter.acquire(background=background):
            return None
        return getattr(api, name)(**params)


def is_auth_error(error):
    message = f"{type(error).__name__} {error}".lower()
    return any(word in message for word in ("authenti", "authoris", "authoriz", "token", "401"))


def connect():
    return Client()


def retry(call, label, attempts=4, *, client=None):
    for attempt in range(1, attempts + 1):
        check_stop()
        try:
            return call()
        except Exception as error:
            log(f"{label}: attempt {attempt} failed: {error}")
            if attempt == attempts:
                raise
            if isinstance(client, Client) and is_auth_error(error):
                try:
                    client.refresh()
                except Exception as failure:
                    log(f"token refresh failed: {failure}")
            wait_or_stop(2 ** attempt)
