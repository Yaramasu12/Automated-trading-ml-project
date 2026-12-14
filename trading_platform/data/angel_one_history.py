from __future__ import annotations

import json
import hashlib
import os
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from trading_platform.broker import auth_health
from trading_platform.agent.market_hours import is_trading_day
from trading_platform.config import Settings
from trading_platform.data.angel_requests import AngelRateLimited, account_key, is_rate_limit, limit_sdk_requests, refresh_lease
from trading_platform.data.market_cache_store import MINUTE, exchange_time, instrument_key, missing_ranges
from trading_platform.domain.models import Instrument, MarketBar
from trading_platform.logging_safety import note_swallowed

# Angel One only serves ONE_DAY as an immutable-history interval: every past
# daily bar is frozen; only the current session's bar keeps updating. That is
# exactly what makes the persistent L2 store below sound — we keep the frozen
# history on disk forever and only ever re-fetch the moving trailing edge.
_PERSISTABLE_INTERVALS = {"ONE_DAY"}
_FETCH_DAYS = {"ONE_MINUTE": 29, "THREE_MINUTE": 59, "FIVE_MINUTE": 99, "TEN_MINUTE": 99,
               "FIFTEEN_MINUTE": 199, "THIRTY_MINUTE": 199, "ONE_HOUR": 399, "ONE_DAY": 365}


def _rate_limited(err_text: str) -> bool:
    return is_rate_limit(err_text)


def _bar_to_row(b: MarketBar) -> list:
    return [b.timestamp.isoformat(), b.open, b.high, b.low, b.close, b.volume]


def _row_to_bar(symbol: str, row: list) -> MarketBar:
    return MarketBar(
        timestamp=datetime.fromisoformat(str(row[0])),
        symbol=symbol,
        open=float(row[1]),
        high=float(row[2]),
        low=float(row[3]),
        close=float(row[4]),
        volume=int(float(row[5] or 0)),
    )


def _merge_daily(old: list[MarketBar], new: list[MarketBar]) -> list[MarketBar]:
    """Merge two daily-bar lists, deduping by calendar date. A bar from `new`
    for the same date WINS — that is how today's still-forming bar (and any
    late correction to a recent bar) overwrites the frozen copy on disk."""
    by_date: dict[date, MarketBar] = {b.timestamp.date(): b for b in old}
    for b in new:
        by_date[b.timestamp.date()] = b
    return [by_date[d] for d in sorted(by_date)]


class AngelOneHistoricalDataProvider:
    """Historical candles via Angel One SmartConnect.getCandleData()."""

    # Process-wide candle-call pacing. Angel One throttles the candle endpoint
    # hard, and it is hit from MANY paths (decision-pipeline bars, short-vol ATM
    # option prices, the options-chain collector's per-strike prices, IV-rank
    # history, previews). Per-caller throttles are not enough — the paths race
    # each other and trip "exceeding access rate", which forces the decision
    # pipeline to skip underlyings (fail-closed, never synthetic). TWO shared
    # governors keep the aggregate under Angel's limit no matter who calls:
    #   1. a min-interval between calls (ANGEL_ONE_CANDLE_MIN_INTERVAL), and
    #   2. a rolling PER-MINUTE ceiling (ANGEL_ONE_CANDLE_MAX_PER_MIN) — Angel
    #      caps the historical API per minute, and a steady stream under the
    #      per-second limit can still breach the per-minute cap during the cold
    #      market-open burst. The bucket makes an over-budget burst WAIT rather
    #      than fail.
    _rate_lock = threading.Lock()
    _last_call_ts: float = 0.0
    _call_times: "deque[float]" = deque()

    # ── L1: process-wide in-memory candle RESULT cache ──────────────────────
    # getCandleData is the single rate-limited artery EVERY instrument type
    # shares — indices, equities, options, futures and commodities all resolve
    # history and fallback prices through get_candles() below. Repeated
    # identical windows (dashboard /short-vol/preview polling, multi-underlying
    # decision scans, the options-chain collector, the canary's price fallback)
    # used to each hit the network and race one another into "exceeding access
    # rate", starving the entire options path (observed 2026-12-09: 36 sweeps,
    # zero options placed). A short-TTL cache keyed by
    # (exchange, token, interval, from-date, to-bucket) collapses them to ONE
    # network call per instrument-window per TTL. Only successful, non-empty
    # results are cached; a failure keeps the throttle+backoff+retry so an
    # outage is never frozen in as "no data".
    _cache_lock = threading.Lock()
    _cache: "OrderedDict[tuple, list]" = OrderedDict()
    _CACHE_MAX = 4096

    # ── L2: persistent on-disk DAILY store ──────────────────────────────────
    # L1 only survives within one TTL and one process. The dominant load is the
    # cold market-OPEN burst: hundreds of DISTINCT first-time daily windows
    # (17 underlyings + 4 index chains x ~22 strikes + 246-day IV-rank history)
    # that L1 cannot pre-fill. Because daily history is immutable, we persist it
    # to disk (shared ./data mount, so it survives restarts AND spans days) and
    # on each request serve the frozen history from disk, fetching from Angel
    # ONLY the moving trailing edge (today's bar). This turns the day-2+ cold
    # open from ~100 x 250-bar network fetches into ~100 x 1-bar fetches, each
    # then collapsed by L1 — the burst that CAUSES the rate-limit trips is gone.
    # Honesty: L2 stores and serves REAL Angel bars only. It never fabricates a
    # bar; a required trailing fetch that is rate-limited still fails closed
    # (the caller skips the underlying this scan), exactly as before.
    _l2_lock = threading.Lock()
    _series_locks = tuple(threading.Lock() for _ in range(64))

    @classmethod
    def _cache_ttl(cls) -> float:
        return float(os.getenv("ANGEL_ONE_CANDLE_CACHE_TTL", "90"))

    @classmethod
    def _max_per_min(cls) -> int:
        return int(os.getenv("ANGEL_ONE_CANDLE_MAX_PER_MIN", "150"))

    @classmethod
    def _make_cache_key(cls, instrument: Instrument, interval: str,
                        from_dt: datetime, to_dt: datetime, ttl: float) -> tuple:
        # from_dt is a stable per-day lower bound (how far back the caller wants);
        # to_dt tracks "now", so bucket it by TTL. Repeated "last N days ending
        # now" calls inside one TTL window share a key; a deeper-history request
        # (earlier from-date) keeps its own key; freshness is bounded by one
        # bucket (<= TTL seconds stale).
        to_bucket = (
            int(exchange_time(to_dt).timestamp() // ttl) if interval == "ONE_DAY"
            else exchange_time(to_dt).strftime("%Y-%m-%d %H:%M")
        )
        return (
            instrument.exchange.value,
            str(instrument.token),
            interval,
            from_dt.strftime("%Y-%m-%d" if interval == "ONE_DAY" else "%Y-%m-%d %H:%M"),
            to_bucket,
        )

    @classmethod
    def _cache_get(cls, key: tuple) -> list | None:
        with cls._cache_lock:
            bars = cls._cache.get(key)
            if bars is None:
                return None
            cls._cache.move_to_end(key)
            return list(bars)   # shallow copy so a caller can never corrupt the cache

    @classmethod
    def _cache_put(cls, key: tuple, bars: list) -> None:
        with cls._cache_lock:
            cls._cache[key] = list(bars)
            cls._cache.move_to_end(key)
            while len(cls._cache) > cls._CACHE_MAX:
                cls._cache.popitem(last=False)

    @classmethod
    def clear_cache(cls) -> None:
        """Drop every cached candle window (e.g. after an instrument refresh).
        Clears L1 only — the persistent L2 store holds immutable daily history
        and is keyed by token, so an instrument refresh never invalidates it."""
        with cls._cache_lock:
            cls._cache.clear()
        with cls._rate_lock:
            cls._call_times.clear()
            cls._last_call_ts = 0.0

    # ──────────────────────────────────────────── L2 persistent daily store
    @classmethod
    def _l2_enabled(cls) -> bool:
        return os.getenv("ANGEL_ONE_DAILY_CACHE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}

    @classmethod
    def _l2_fresh_sec(cls) -> float:
        # How stale today's daily bar may be before we re-fetch it. This is the
        # lever that cuts Angel request COUNT (not just size): Angel rate-limits
        # by number of requests, so if this is shorter than the scan cadence
        # (~300s) EVERY instrument re-fetches EVERY scan and the cold-open burst
        # still trips (observed 2026-12-10/11). A daily bar does NOT need 90s
        # freshness — realized-vol/IV-rank use COMPLETED days, and live ENTRY
        # pricing goes through the live tick (PriceResolutionService), not this
        # fallback. So we default to 30 MINUTES: each instrument's daily bar is
        # fetched at most ~twice a session; every scan in between is served from
        # disk with ZERO network calls. Overridable per deploy.
        return float(os.getenv("ANGEL_ONE_DAILY_CACHE_FRESH_SEC", "1800"))

    @classmethod
    def _l2_dir(cls) -> Path:
        return Path(os.getenv("ANGEL_ONE_DAILY_CACHE_DIR", "data/candle_cache"))

    @classmethod
    def _l2_file(cls, exchange: str, token: str, interval: str) -> Path:
        return cls._l2_dir() / f"{exchange}_{token}_{interval}.json"

    @classmethod
    def _l2_load(cls, path: Path, symbol: str) -> tuple[list[MarketBar], float]:
        """Return (sorted bars, fetched_at epoch). Any problem → ([], 0.0) so the
        network path takes over; a bad file never breaks a scan."""
        try:
            with cls._l2_lock:
                if not path.exists():
                    return [], 0.0
                raw = path.read_text(encoding="utf-8")
            doc = json.loads(raw)
            bars = [_row_to_bar(symbol, r) for r in doc.get("bars", [])]
            bars.sort(key=lambda b: b.timestamp)
            return bars, float(doc.get("fetched_at", 0.0))
        except Exception as exc:
            note_swallowed("angel_history.l2_load", exc)
            return [], 0.0

    @classmethod
    def _l2_store(cls, path: Path, bars: list[MarketBar], fetched_at: float) -> None:
        """Atomically persist merged daily bars. Best-effort: a disk problem is
        swallowed (the fetched result is still served to the caller)."""
        if not bars:
            return
        try:
            doc = {"fetched_at": fetched_at, "bars": [_bar_to_row(b) for b in bars]}
            payload = json.dumps(doc, separators=(",", ":"))
            with cls._l2_lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, path)   # atomic on the same filesystem
        except Exception as exc:
            note_swallowed("angel_history.l2_store", exc)

    def __init__(self, settings: Settings, smart_api: Any | None = None):
        self.settings = settings
        self._smart_api = smart_api
        self._injected_api = smart_api is not None
        self._session_lock = threading.Lock()
        self.market_store = None
        # When the current cached session was established (time.monotonic()).
        # Used to proactively re-login before Angel One expires the token
        # server-side (AG8001 "Invalid Token"), rather than hit-and-recover.
        self._session_started_at: float | None = None

    def _throttle(self) -> None:
        interval = float(os.getenv("ANGEL_ONE_CANDLE_MIN_INTERVAL", "0.4"))
        cap = self._max_per_min()
        with AngelOneHistoricalDataProvider._rate_lock:
            now = time.monotonic()
            # Per-minute rolling ceiling: if the last 60s already hold `cap`
            # calls, wait until the oldest falls out of the window. Holding the
            # lock while we wait serialises all candle callers behind the budget.
            if cap > 0:
                ct = AngelOneHistoricalDataProvider._call_times
                while True:
                    while ct and now - ct[0] > 60.0:
                        ct.popleft()
                    if len(ct) < cap:
                        break
                    sleep_for = 60.0 - (now - ct[0]) + 0.005
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    now = time.monotonic()
            # Min-interval between consecutive calls.
            wait = interval - (now - AngelOneHistoricalDataProvider._last_call_ts)
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            AngelOneHistoricalDataProvider._last_call_ts = now
            if cap > 0:
                AngelOneHistoricalDataProvider._call_times.append(now)

    def _fetch_network(
        self,
        instrument: Instrument,
        from_dt: datetime,
        to_dt: datetime,
        interval: str,
    ) -> list[MarketBar]:
        """One throttled, rate-limit-aware round-trip to Angel's candle endpoint.
        Raises RuntimeError on a rate-limit (after bounded backoff) or any other
        failure — callers must NOT substitute synthetic bars."""
        params = {
            "exchange": instrument.exchange.value,
            "symboltoken": instrument.token,
            "interval": interval,
            "fromdate": exchange_time(from_dt).strftime("%Y-%m-%d %H:%M"),
            "todate": exchange_time(to_dt).strftime("%Y-%m-%d %H:%M"),
        }
        if not self._injected_api:
            # The SDK boundary reserves each actual request. A broker throttle
            # opens its shared cooldown, so requests never retry it locally.
            smart_api = self.session()
            response = smart_api.getCandleData(params)
            if self.session_expired(response):
                response = self.session(replace=smart_api).getCandleData(params)
            if not response or not response.get("status"):
                code = response.get("errorcode") if isinstance(response, dict) else None
                raise RuntimeError(f"Angel One candle request failed for {instrument.symbol} ({code})")
            return [_parse_candle(instrument.symbol, row) for row in response.get("data") or []]
        # P3: proactively drop a long-lived session so a server-side token
        # expiry (AG8001 "Invalid Token") is pre-empted rather than hit and
        # recovered. The re-login path below still handles an unexpected expiry.
        max_age = float(os.getenv("ANGEL_ONE_SESSION_MAX_AGE_SEC", "21600"))  # 6h
        if (
            self._smart_api is not None
            and self._session_started_at is not None
            and max_age > 0
            and time.monotonic() - self._session_started_at > max_age
        ):
            self._smart_api = None
        last_response = None
        last_exc: Exception | None = None
        retries = max(1, int(os.getenv("ANGEL_ONE_CANDLE_RETRIES", "3")))
        for rl_attempt in range(retries):
            self._throttle()
            # Try with cached session first; re-authenticate once ONLY for auth-like
            # failures. Rate-limit responses must NOT reset the session: the login
            # endpoint has a far stricter quota, so re-login on every rate-limited
            # candle call snowballs into a full API lockout (observed 2026-07-14).
            for attempt in range(2):
                smart_api = self._smart_api or self._login()
                try:
                    last_response = smart_api.getCandleData(params)
                    last_exc = None
                except Exception as exc:
                    last_response = None
                    last_exc = exc
                if last_response and last_response.get("status"):
                    return [_parse_candle(instrument.symbol, candle) for candle in last_response.get("data") or []]
                if _rate_limited(str(last_exc or last_response or "")):
                    break  # rate-limited: do NOT re-login; fall through to backoff
                # Session likely expired — force re-login on next attempt
                self._smart_api = None
            # Rate-limited: back off and retry the whole call (throttle re-paces it)
            if _rate_limited(str(last_exc or last_response or "")):
                if rl_attempt < retries - 1:
                    time.sleep(min(4.0, 0.8 * (2 ** rl_attempt)))
                    continue
                raise RuntimeError(f"rate_limited: {str(last_exc or last_response)[:100]}")
            break  # non-rate-limit failure — stop retrying
        if last_exc is not None:
            raise RuntimeError(
                f"Angel One candle request failed after re-auth for {instrument.symbol}: {last_exc}"
            ) from last_exc
        raise RuntimeError(f"Angel One candle request failed after re-auth: {last_response}")

    def get_candles(
        self,
        instrument: Instrument,
        from_dt: datetime,
        to_dt: datetime,
        interval: str = "ONE_DAY",
    ) -> list[MarketBar]:
        if not _is_angel_one_token(instrument.token):
            raise RuntimeError(
                f"Angel One candle request skipped for {instrument.symbol}: synthetic/non-numeric token"
            )
        shared_api = os.getenv("ANGEL_ONE_HISTORY_API_URL", "").rstrip("/")
        if shared_api and self.market_store is None and not self._injected_api:
            request = urllib.request.Request(
                shared_api + "/data/candles",
                data=json.dumps({"symbol": instrument.symbol, "interval": interval,
                                 "from": exchange_time(from_dt).isoformat(), "to": exchange_time(to_dt).isoformat()}).encode(),
                headers={"Authorization": f"Bearer {self.settings.api_auth_token}", "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    rows = json.load(response)["bars"]
            except urllib.error.HTTPError as exc:
                if is_rate_limit(exc.read(4096).decode(errors="replace")):
                    raise AngelRateLimited("rate_limited: shared trading API candle budget") from None
                raise RuntimeError(f"Trading API candle request failed ({exc.code})") from None
            return [MarketBar(datetime.fromisoformat(row["timestamp"]), instrument.symbol, row["open"], row["high"],
                              row["low"], row["close"], row["volume"]) for row in rows]
        # L1: serve a recent identical window from memory before anything else.
        ttl = self._cache_ttl()
        cache_key = self._make_cache_key(instrument, interval, from_dt, to_dt, ttl) if ttl > 0 else None
        if cache_key is not None:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        # L2: persistent daily store — serve frozen history from disk, fetch
        # only the moving trailing edge. This is what kills the cold-open burst.
        if self.market_store is not None and interval in _FETCH_DAYS:
            bars = self._get_durable(instrument, from_dt, to_dt, interval)
        elif interval in _PERSISTABLE_INTERVALS and self._l2_enabled():
            bars = self._get_daily_with_l2(instrument, from_dt, to_dt, interval)
        else:
            bars = self._fetch_network(instrument, from_dt, to_dt, interval)

        if cache_key is not None and bars:
            self._cache_put(cache_key, bars)
        return bars

    def _get_durable(self, instrument, from_dt: datetime, to_dt: datetime, interval: str) -> list[MarketBar]:
        store = self.market_store
        key = instrument_key(instrument, interval)
        start = exchange_time(from_dt).replace(second=0, microsecond=0)
        end = exchange_time(to_dt).replace(second=0, microsecond=0) + MINUTE
        today = exchange_time(datetime.now(timezone.utc)).replace(hour=0, minute=0, second=0, microsecond=0)
        if interval == "ONE_DAY":
            start = start.replace(hour=0, minute=0)
            end = exchange_time(to_dt).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        if end <= start:
            return []
        rollup_minutes = {"FIVE_MINUTE": 5, "FIFTEEN_MINUTE": 15}.get(interval)
        if rollup_minutes and end - start <= timedelta(days=31):
            minute_key = instrument_key(instrument, "ONE_MINUTE")
            aligned = start - timedelta(minutes=start.minute % rollup_minutes)
            if not missing_ranges(aligned, end, store.coverage(minute_key, aligned, end)):
                return [bar for bar in store.rollup(minute_key, aligned, end, rollup_minutes) if bar.timestamp >= start]
        if not missing_ranges(start, end, store.coverage(key, start, end)):
            return store.bars(key, start, end)
        lock = self._series_locks[hash(key) % len(self._series_locks)]
        lease = f"{account_key(self.settings.angel_one_client_code)}:candle-refresh:{hashlib.sha256(repr(key).encode()).hexdigest()}"
        if not lock.acquire(timeout=5):
            raise AngelRateLimited("rate_limited: candle refresh still in progress")
        try:
            with refresh_lease(lease) as acquired:
                gaps = missing_ranges(start, end, store.coverage(key, start, end))
                if gaps and not acquired:
                    raise AngelRateLimited("rate_limited: candle refresh already in progress")
                if gaps and interval == "ONE_DAY" and self._l2_enabled():
                    # Seed the new store from the existing cache. Cover only
                    # days with a known bar, leaving gaps for broker backfill.
                    legacy, _ = self._l2_load(self._l2_file(*key[:2], interval), key[2])
                    imported = []
                    for bar in legacy:
                        day = exchange_time(bar.timestamp).replace(hour=0, minute=0, second=0, microsecond=0)
                        if day < today and any(left <= day < right for left, right in gaps):
                            imported.append((day, bar))
                    store.seed_daily(key, imported)
                    gaps = missing_ranges(start, end, store.coverage(key, start, end))
                for left, right in gaps:
                    while left < right:
                        stop = min(right, left + timedelta(days=_FETCH_DAYS[interval]))
                        now = exchange_time(datetime.now(timezone.utc))
                        if left > now:
                            break
                        day = left.replace(hour=0, minute=0)
                        if left.weekday() >= 5 or (key[0] != "MCX" and not is_trading_day(left.date())):
                            end_of_closure = min(stop, day + timedelta(days=max(1, 7 - left.weekday()) if left.weekday() >= 5 else 1))
                            store.save_history(key, left, end_of_closure, [])
                            left = end_of_closure
                            continue
                        request_end = min(stop - MINUTE, now)
                        coverage_end = min(stop, now.replace(second=0, microsecond=0) + MINUTE)
                        if interval == "ONE_DAY" and left >= today:
                            coverage_end = stop
                        fetched = [b for b in self._fetch_network(instrument, left, request_end, interval)
                                   if left <= exchange_time(b.timestamp) < coverage_end]
                        # Historical empty results expire so a broker data
                        # outage cannot permanently mark a range as complete.
                        refresh = self._l2_fresh_sec() if interval == "ONE_DAY" else 90
                        if interval == "ONE_DAY":
                            stable = today
                        else:
                            minutes = {"ONE_MINUTE": 1, "THREE_MINUTE": 3, "FIVE_MINUTE": 5, "TEN_MINUTE": 10,
                                       "FIFTEEN_MINUTE": 15, "THIRTY_MINUTE": 30, "ONE_HOUR": 60}[interval]
                            stable = now.replace(second=0, microsecond=0) - timedelta(minutes=2 * minutes)
                        boundary = max(left, min(coverage_end, stable))
                        if boundary > left:
                            settled = [bar for bar in fetched if exchange_time(bar.timestamp) < boundary]
                            store.save_history(key, left, boundary, settled, None if settled else now + timedelta(minutes=2))
                        if coverage_end > boundary:
                            current = [bar for bar in fetched if exchange_time(bar.timestamp) >= boundary]
                            store.save_history(key, boundary, coverage_end, current, now + timedelta(seconds=refresh if current else 40))
                        left = stop
                return store.bars(key, start, end)
        finally:
            lock.release()

    @staticmethod
    def session_expired(response) -> bool:
        return isinstance(response, dict) and str(response.get("errorcode")) in {"AG8001", "AG8002", "AG8003", "AB1010", "AB1011"}

    def session(self, replace=None):
        with self._session_lock:
            if replace is not None and self._smart_api is replace:
                self._smart_api = None
            return self._smart_api or self._login()

    def _get_daily_with_l2(
        self,
        instrument: Instrument,
        from_dt: datetime,
        to_dt: datetime,
        interval: str,
    ) -> list[MarketBar]:
        exchange = instrument.exchange.value
        token = str(instrument.token)
        path = self._l2_file(exchange, token, interval)
        stored, fetched_at = self._l2_load(path, instrument.symbol)
        from_d, to_d = from_dt.date(), to_dt.date()
        fresh_sec = self._l2_fresh_sec()

        def _subset(bars: list[MarketBar]) -> list[MarketBar]:
            return [b for b in bars if from_d <= b.timestamp.date() <= to_d]

        if stored:
            earliest = stored[0].timestamp.date()
            latest = stored[-1].timestamp.date()
            have_deep = earliest <= from_d           # disk reaches far enough back
            reach_end = latest >= to_d               # disk reaches the requested end
            fresh = (time.time() - fetched_at) <= fresh_sec
            if have_deep and reach_end and fresh:
                return _subset(stored)               # fully served from disk, no network
            # Decide the SMALLEST network window that fills the gap.
            if not have_deep:
                fetch_from = from_dt                 # caller wants deeper history than we hold
            else:
                # Re-fetch only from the last stored day forward (captures today's
                # updated bar and any new sessions) — a 1-2 bar request, not 250.
                fetch_from = datetime.combine(latest, datetime.min.time())
        else:
            fetch_from = from_dt

        fresh_bars = self._fetch_network(instrument, fetch_from, to_dt, interval)
        merged = _merge_daily(stored, fresh_bars)
        # We only get here after a real network fetch, so refresh the file (and
        # its fetched_at stamp) whenever we actually hold bars.
        if merged:
            self._l2_store(path, merged, time.time())
        return _subset(merged)

    def _login(self):
        if not self.settings.angel_one_configured:
            raise RuntimeError("Angel One credentials are required for historical candle downloads")
        # Short-circuit if the shared auth breaker is open — a known-bad
        # credential must not keep hammering Angel One's strict login quota.
        auth_health.before_login_attempt()
        try:
            import pyotp
            from SmartApi import SmartConnect
        except ImportError as exc:
            raise RuntimeError("smartapi-python and pyotp are required for Angel One historical data") from exc

        smart_api = limit_sdk_requests(SmartConnect(self.settings.angel_one_api_key), self.settings.angel_one_client_code)
        # Serialized, distinct-window TOTP so concurrent logins never replay the
        # same code (which Angel rejects as AB1050). See auth_health.unique_totp.
        totp = auth_health.unique_totp(self.settings.angel_one_totp_secret, self.settings.angel_one_client_code)
        session = smart_api.generateSession(
            self.settings.angel_one_client_code,
            self.settings.angel_one_pin,
            totp,
        )
        if not session.get("status"):
            auth_health.record_failure(f"login: {session}")
            raise RuntimeError(f"Angel One login failed: {session}")
        auth_health.record_success()
        self._smart_api = smart_api
        self._session_started_at = time.monotonic()
        return smart_api


def _is_angel_one_token(token: str) -> bool:
    return bool(str(token).strip().isdigit())


def _parse_candle(symbol: str, candle: list[Any]) -> MarketBar:
    if len(candle) < 6:
        raise ValueError(f"Unexpected candle payload for {symbol}: {candle}")
    timestamp = datetime.fromisoformat(str(candle[0]).replace("Z", "+00:00"))
    return MarketBar(
        timestamp=timestamp,
        symbol=symbol,
        open=float(candle[1]),
        high=float(candle[2]),
        low=float(candle[3]),
        close=float(candle[4]),
        volume=int(float(candle[5] or 0)),
    )
