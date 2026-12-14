"""Fresh option quotes from the shared stream or SmartAPI FULL batches."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

import redis

from trading_platform.data.angel_requests import AngelRateLimited, account_key, refresh_lease, shared_redis
from trading_platform.data.market_cache_store import exchange_time
from trading_platform.logging_safety import note_swallowed

_FEED_AGE_SECONDS = 15
_TRADE_AGE_SECONDS = 60
_REDIS_TTL_SECONDS = 30


@dataclass(frozen=True)
class OptionQuote:
    price: float
    trade_time: float
    feed_time: float
    volume: int
    source: str

    def fresh(self, now: float) -> bool:
        return (math.isfinite(self.price) and self.price > 0 and self.volume > 0
                and -2 <= now - self.feed_time <= _FEED_AGE_SECONDS
                and -2 <= now - self.trade_time <= _TRADE_AGE_SECONDS)


def _epoch(value: str) -> float:
    return exchange_time(datetime.strptime(value, "%d-%b-%Y %H:%M:%S")).timestamp()


class AngelQuotes:
    def __init__(self, history, live_feed):
        self._history = history
        self._feed = live_feed
        self._prefix = account_key(history.settings.angel_one_client_code)
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._pending: dict[tuple[str, str, str], OptionQuote] = {}
        self._cached: dict[tuple[str, str, str], OptionQuote] = {}
        self._remote_skips: dict[tuple[str, str, str], float] = {}
        self._metrics: Counter = Counter()

    @staticmethod
    def _identity(instrument) -> tuple[str, str, str]:
        return instrument.exchange.value, str(instrument.token), instrument.symbol

    def _key(self, identity: tuple) -> str:
        digest = hashlib.sha256("|".join(identity).encode()).hexdigest()
        return f"{self._prefix}:quote:{digest}"

    @staticmethod
    def _ws_quote(tick) -> OptionQuote | None:
        if tick is None or not tick.trade_timestamp:
            return None
        return OptionQuote(tick.last_price, tick.trade_timestamp.timestamp(), tick.timestamp.timestamp(), tick.volume, "websocket")

    def on_tick(self, tick) -> None:
        quote = self._ws_quote(tick)
        if quote and quote.fresh(time.time()):
            with self._lock:
                self._pending[(tick.exchange, tick.token, tick.symbol)] = quote

    def flush(self) -> None:
        with self._flush_lock:
            with self._lock:
                pending, self._pending = self._pending, {}
                now = time.time()
                self._cached = {key: q for key, q in self._cached.items() if q.fresh(now)}
                self._remote_skips = {key: expiry for key, expiry in self._remote_skips.items() if expiry > now}
            self._publish(pending)

    def _publish(self, quotes: dict) -> None:
        if not quotes:
            return
        with self._lock:
            for key, quote in quotes.items():
                current = self._cached.get(key)
                if current is None or quote.trade_time >= current.trade_time:
                    self._cached[key] = quote
        client = shared_redis()
        if client is not None:
            try:
                with client.pipeline(transaction=False) as pipeline:
                    for key, quote in quotes.items():
                        # Compare exchange trade times, so concurrent socket and
                        # REST producers cannot overwrite a more recent trade.
                        pipeline.eval("""local raw=redis.call('GET', KEYS[1]);
                            if not raw or cjson.decode(raw).trade_time <= tonumber(ARGV[2]) then
                                redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3]); end; return 1""",
                                      1, self._key(key), json.dumps(asdict(quote)), quote.trade_time, _REDIS_TTL_SECONDS)
                    pipeline.execute()
            except redis.RedisError as exc:
                note_swallowed("angel_quotes.cache_write", exc)

    def peek(self, instrument) -> OptionQuote | None:
        key = self._identity(instrument)
        tick = self._feed.latest_tick(instrument.symbol)
        quote = self._ws_quote(tick) if tick and (tick.exchange, tick.token, tick.symbol) == key else None
        with self._lock:
            cached = self._cached.get(key)
        now = time.time()
        valid = [item for item in (quote, cached) if item is not None and item.fresh(now)]
        return max(valid, key=lambda item: item.trade_time) if valid else None

    def _read(self, instruments: list) -> dict[tuple, OptionQuote]:
        found = {}
        missing = []
        for inst in instruments:
            key = self._identity(inst)
            quote = self.peek(inst)
            if quote:
                found[key] = quote
            else:
                missing.append(key)
        client = shared_redis()
        if missing and client is not None:
            try:
                for key, raw in zip(missing, client.mget([self._key(k) for k in missing])):
                    if raw:
                        quote = OptionQuote(**json.loads(raw))
                        if quote.fresh(time.time()):
                            found[key] = quote
            except (redis.RedisError, ValueError, TypeError) as exc:
                note_swallowed("angel_quotes.cache_read", exc)
        return found

    def get(self, instruments: list) -> dict[tuple, OptionQuote]:
        instruments = list({self._identity(inst): inst for inst in instruments if str(inst.token).isdigit()}.values())
        found = self._read(instruments)
        with self._lock:
            self._metrics["cache_hits"] += len(found)
        if len(found) == len(instruments):
            return found
        if not self._refresh_lock.acquire(timeout=2):
            return self._read(instruments)
        try:
            with refresh_lease(f"{self._prefix}:quote-refresh", seconds=25) as acquired:
                found = self._read(instruments)
                if not acquired:
                    return found
                now = time.monotonic()
                with self._lock:
                    missing = [inst for inst in instruments if self._identity(inst) not in found
                               and self._remote_skips.get(self._identity(inst), 0) <= now]
                    self._metrics["cache_misses"] += len(missing)
                for offset in range(0, len(missing), 50):
                    batch = missing[offset:offset + 50]
                    try:
                        pulled = self._fetch(batch)
                    except AngelRateLimited:
                        # Keep partial fresh results and let the shared limiter
                        # own cooldown for subsequent quote requests.
                        with self._lock:
                            self._metrics["deferred_batches"] += 1
                        break
                    self._publish(pulled)
                    found.update(pulled)
                    with self._lock:
                        for inst in batch:
                            key = self._identity(inst)
                            if key not in pulled:
                                self._remote_skips[key] = time.monotonic() + 15
                return found
        finally:
            self._refresh_lock.release()

    def _fetch(self, instruments: list) -> dict[tuple, OptionQuote]:
        exchange_tokens = defaultdict(list)
        by_token = {}
        for inst in instruments:
            key = self._identity(inst)
            exchange_tokens[key[0]].append(key[1])
            by_token[key[:2]] = key
        broker = self._history.session()
        payload = broker.getMarketData("FULL", dict(exchange_tokens))
        if self._history.session_expired(payload):
            payload = self._history.session(replace=broker).getMarketData("FULL", dict(exchange_tokens))
        if not isinstance(payload, dict) or not payload.get("status"):
            return {}
        found = {}
        for row in (payload.get("data") or {}).get("fetched", []):
            key = by_token.get((row.get("exchange"), str(row.get("symbolToken"))))
            if key is None:
                continue
            try:
                quote = OptionQuote(float(row["ltp"]), _epoch(row["exchTradeTime"]), _epoch(row["exchFeedTime"]),
                                    int(row["tradeVolume"]), "rest_quote")
            except (KeyError, TypeError, ValueError) as exc:
                note_swallowed("angel_quotes.invalid_payload", exc)
                continue
            if quote.fresh(time.time()):
                found[key] = quote
        return found

    def price(self, instrument) -> OptionQuote | None:
        return self.get([instrument]).get(self._identity(instrument))

    def status(self) -> dict:
        with self._lock:
            return dict(self._metrics)
