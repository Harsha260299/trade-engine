"""Process-wide market-data subscriptions and timestamped snapshots."""
import asyncio
import math
import time
from collections import defaultdict
from contextlib import AbstractContextManager
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from queue import SimpleQueue
from threading import Condition, Thread

from config.settings import IST
from market_data.clock import log, now


MAX_SUBSCRIPTIONS = 1000
PRICE_MAX_AGE = 30
DEPTH_MAX_AGE = 5
FIELDS = ("exchange", "segment", "exchange_token")
METHODS = {"depth": "market_depth", "index": "index_value", "ltp": "ltp"}


@dataclass(frozen=True)
class Instrument:
    key: tuple[str, str, str]
    index: bool = False

    @property
    def price_topic(self):
        return ("index" if self.index else "ltp", self.key)


@dataclass(frozen=True)
class Reading:
    value: object = None
    stamp: datetime | None = None
    status: str = "missing"

    def price_fields(self):
        return {"ltp": self.value, "tsInMillis": round(self.stamp.timestamp() * 1000) if self.stamp else None,
                "status": self.status}


class FeedWatch(AbstractContextManager):
    def __init__(self, service, prices, depth, events, since):
        self.service = service
        self.price_topics = {symbol: item.price_topic for symbol, item in prices.items()}
        self.depth_topics = {symbol: ("depth", item.key) for symbol, item in depth.items()}
        self.events = SimpleQueue() if events else None
        self.since = since

    def prices(self, symbols, *, max_age=PRICE_MAX_AGE, as_of=None):
        return self.service.snapshot(self.price_topics, symbols, max_age, as_of)

    def depth(self, symbols, *, max_age=DEPTH_MAX_AGE, as_of=None):
        return self.service.snapshot(self.depth_topics, symbols, max_age, as_of)

    def get_market_depth(self):
        result = {}
        for symbol, record in self.depth(self.depth_topics, max_age=30).items():
            if record.status == "fresh":
                _, (exchange, segment, token) = self.depth_topics[symbol]
                result.setdefault(exchange, {}).setdefault(segment, {})[token] = record.value
        return result

    @property
    def connected(self):
        return self.service.connected

    def close(self):
        self.service.remove(self)

    def __exit__(self, *exc):
        self.close()


class LiveFeed:
    """Own one SDK connection and cache for all workers using the Groww client."""

    def __init__(self, client, *, open_feed=None):
        self.client = client
        self.open_feed = open_feed or SdkFeed
        self.changed = Condition()
        self.worker = None
        self.stopping = False
        self.watches = set()
        self.wanted = set()
        self.listeners = {}
        self.prices = {}
        self.books = {}
        self.transport = None
        self.active = set()
        self.overflow = 0

    def watch(self, *, prices=None, depth=None, events=False, since=None):
        watch = FeedWatch(self, prices or {}, depth or {}, events, since)
        with self.changed:
            if self.stopping:
                raise RuntimeError("Groww feed has stopped")
            self.watches.add(watch)
            self._update_watchlist()
            if self.worker is None and self.wanted:
                self.worker = Thread(target=self._run, name="groww-feed", daemon=True)
                self.worker.start()
        return watch

    def remove(self, watch):
        with self.changed:
            self.watches.discard(watch)
            self._update_watchlist()

    def _update_watchlist(self):
        listeners = defaultdict(list)
        requested = set()
        for watch in self.watches:
            for topics in (watch.price_topics, watch.depth_topics):
                requested.update(topics.values())
                if watch.events is not None:
                    for symbol, topic in topics.items():
                        listeners[topic].append((watch, symbol))
        # Count every SDK subscription conservatively. Keep prices first when
        # the combined price/depth watchlist exceeds the account's limit.
        wanted = set(sorted(requested, key=lambda topic: (topic[0] == "depth", topic))[:MAX_SUBSCRIPTIONS])
        for kind, key in self.wanted - wanted:
            self._cache_for(kind).pop(key, None)
        self.wanted = wanted
        self.listeners = listeners
        self.overflow = len(requested) - len(wanted)
        self.changed.notify_all()

    @property
    def connected(self):
        transport = self.transport
        return transport is not None and transport.connected

    def _cache_for(self, kind):
        return self.books if kind == "depth" else self.prices

    def snapshot(self, topics, symbols, max_age, as_of):
        with self.changed:
            stamp = as_of if as_of is not None else now()
            connected = self.connected
            limit = timedelta(seconds=max_age)
            result = {}
            for symbol in symbols:
                kind, key = topics.get(symbol, (None, None))
                reading = self._cache_for(kind).get(key)
                if reading is None:
                    result[symbol] = Reading()
                else:
                    fresh = (connected and reading.status == "fresh"
                             and timedelta(0) <= stamp - reading.stamp <= limit)
                    result[symbol] = Reading(reading.value, reading.stamp, "fresh" if fresh else "stale")
            return result

    def _receive(self, transport, kind, meta):
        try:
            key = (meta["exchange"], meta["segment"], str(meta["feed_key"]))
            raw = transport.read(kind, key)
            epoch = float(raw["tsInMillis"])
            if kind == "depth" and epoch < 1e11:
                epoch *= 1000
            if epoch <= 0:
                return
            stamp = datetime.fromtimestamp(epoch / 1000, IST)
            if kind == "depth":
                value = raw
            else:
                value = float(raw["value" if kind == "index" else "ltp"])
                if not math.isfinite(value) or value <= 0:
                    return
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return
        topic = kind, key
        with self.changed:
            if transport is not self.transport or topic not in self.wanted or self.stopping:
                return
            cache = self._cache_for(kind)
            previous = cache.get(key)
            if previous is not None and (stamp < previous.stamp or
                    (previous.status == "fresh" and stamp == previous.stamp and value == previous.value)):
                return
            cache[key] = Reading(value, stamp, "fresh")
            for watch, symbol in self.listeners.get(topic, ()):
                if watch.since is None or stamp >= watch.since:
                    watch.events.put((symbol, stamp, kind, value))

    def _sync(self, transport, wanted):
        for subscribe, topics in ((False, self.active - wanted), (True, wanted - self.active)):
            for kind in METHODS:
                keys = [key for topic_kind, key in sorted(topics) if topic_kind == kind]
                if keys:
                    transport.change(kind, keys, subscribe,
                                     lambda meta, kind=kind: self._receive(transport, kind, meta))
        self.active = wanted

    def _disconnect(self):
        with self.changed:
            transport, self.transport = self.transport, None
            self.active = set()
            self._mark_stale()
        if transport is not None:
            transport.close()

    def _mark_stale(self):
        for cache in (self.prices, self.books):
            for key, reading in cache.items():
                cache[key] = Reading(reading.value, reading.stamp, "stale")

    def _run(self):
        from market_data.groww_client import is_auth_error

        backoff, retry_at = 1, 0
        disconnected_since = None
        last_overflow = 0
        try:
            while True:
                with self.changed:
                    if self.stopping:
                        return
                    wanted, overflow = self.wanted, self.overflow
                if overflow != last_overflow:
                    log(f"Groww feed subscription cap: {overflow} requested streams are outside the limit")
                    last_overflow = overflow
                tick = time.monotonic()
                if tick >= retry_at:
                    try:
                        if self.transport is None and wanted:
                            self.transport = self.open_feed(self.client)
                        transport = self.transport
                        if transport is not None:
                            if transport.connected:
                                if wanted != self.active:
                                    self._sync(transport, wanted)
                                    log(f"Groww feed has {len(wanted)} active subscriptions")
                                disconnected_since = None
                                backoff = 1
                            else:
                                # NATS replays subscriptions on a transient reconnect.
                                # Recreate a closed or stuck transport and reapply the union.
                                if disconnected_since is None:
                                    disconnected_since = tick
                                    with self.changed:
                                        self._mark_stale()
                                if transport.closed or tick - disconnected_since >= 15:
                                    raise ConnectionError("Groww feed disconnected")
                    except Exception as error:
                        self._disconnect()
                        if is_auth_error(error):
                            try:
                                self.client.refresh()
                            except Exception as failure:
                                log(f"Groww feed authentication refresh failed ({type(failure).__name__})")
                        log(f"Groww feed unavailable ({type(error).__name__}); retry in {backoff}s")
                        retry_at = time.monotonic() + backoff
                        backoff = min(30, backoff * 2)
                        disconnected_since = None
                with self.changed:
                    if not self.stopping and self.wanted == wanted:
                        self.changed.wait(0.25)
        finally:
            self._disconnect()

    def close(self):
        with self.changed:
            self.stopping = True
            self.changed.notify_all()
        if self.worker is not None:
            self.worker.join(timeout=15)


class SdkFeed:
    """Isolate SDK 1.5 transport lifecycle and single-topic reads."""

    def __init__(self, client):
        from growwapi import GrowwFeed

        api = copy(client.api)
        # Bound the SDK's socket-token HTTP request without affecting REST calls.
        api._request_post = partial(api._request_post, timeout=5)
        self.feed = GrowwFeed(api)
        self.transport = self.feed._nats_client

    @property
    def connected(self):
        return self.transport._socket.is_connected

    @property
    def closed(self):
        return self.transport._socket.is_closed or not self.transport.consume_thread.is_alive()

    @staticmethod
    def _topic(kind, key):
        from growwapi.groww.constants import FeedConstants

        exchange, segment, token = key
        factory = {"ltp": FeedConstants.get_live_price_topic, "index": FeedConstants.get_live_index_topic,
                   "depth": FeedConstants.get_market_depth}[kind]
        return factory(segment, exchange, token)

    def read(self, kind, key):
        from google.protobuf.message import DecodeError
        from growwapi.groww.proto.proto_parser import get_data_dict

        # The public SDK getters decode every subscription. The callback only
        # needs the message for its own topic.
        topic = self._topic(kind, key)
        current = self.feed._feed_station.get_feed(topic.get_topic())
        if current is not None:
            try:
                return get_data_dict(current.get_data(), topic.get_meta()["feed_type"])
            except DecodeError:
                return None

    def change(self, kind, keys, subscribe, callback):
        instruments = [dict(zip(FIELDS, key)) for key in keys]
        prefix = "subscribe" if subscribe else "unsubscribe"
        method = getattr(self.feed, f"{prefix}_{METHODS[kind]}")
        topics = {self._topic(kind, key).get_topic() for key in keys}
        if subscribe:
            method(instruments, on_data_received=callback)
        else:
            method(instruments)
        # The SDK schedules NATS operations asynchronously. Wait for removals
        # before adding topics so a watchlist replacement cannot exceed the cap.
        end = time.monotonic() + 11
        while True:
            pending = any(self.transport.is_subscribed(topic) != subscribe for topic in topics)
            if not pending:
                return
            if not self.connected or time.monotonic() >= end:
                raise ConnectionError(f"Groww feed {prefix} not acknowledged")
            time.sleep(0.02)

    def close(self):
        transport = self.transport
        try:
            if transport.consume_thread.is_alive():
                closed = asyncio.run_coroutine_threadsafe(transport._socket.close(), transport._loop)
                try:
                    closed.result(timeout=5)
                finally:
                    transport._loop.call_soon_threadsafe(transport._loop.stop)
                    transport.consume_thread.join(timeout=5)
            if not transport.consume_thread.is_alive():
                transport._loop.close()
        except Exception as error:
            log(f"Groww feed cleanup failed ({type(error).__name__})")
        finally:
            type(self.feed)._nats_clients.pop(self.feed._client_key, None)
