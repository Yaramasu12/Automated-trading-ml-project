"""Shared SmartAPI request budgets at the SDK's HTTP boundary."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache, wraps

import redis

from trading_platform.logging_safety import note_swallowed


class AngelRateLimited(RuntimeError):
    pass


_CAPS = {
    "candle": (1, 30, 1500),
    "quote": (1, 45, 2000),
    "order": (8, 450, 900),
    "login": (1, 30, 500),
    "token": (1, 50, 900),
    "profile": (2, 100, 900),
}
_GROUPS = {
    "api.candle.data": "candle", "api.market.data": "quote",
    "api.order.place": "order", "api.order.placefullresponse": "order",
    "api.order.modify": "order", "api.order.cancel": "order",
    "api.login": "login", "api.token": "token", "api.refresh": "token",
    "api.user.profile": "profile",
}
_BACKGROUND_CAPS = {"candle": (1, 12, 600), "quote": (1, 18, 800)}
_WINDOWS = (1000, 60_000, 3_600_000)
_background = ContextVar("angel_background", default=False)
_lock = threading.Lock()
_events = defaultdict(deque)
_cooldowns: dict[str, int] = {}
_metrics: Counter = Counter()

# Reserve against every applicable window in one operation. The background
# lane also debits the shared budget, with a smaller cap of its own.
_RESERVE = """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local cooldown = redis.call('PTTL', KEYS[1])
if cooldown > 0 then return cooldown end
local windows = {1000, 60000, 3600000}
local delay = 0
for i=2,#KEYS do
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now - windows[3])
    for j,window in ipairs(windows) do
        local cap = tonumber(ARGV[(i-2)*3+j+1])
        local cutoff = '(' .. (now-window)
        local count = redis.call('ZCOUNT', KEYS[i], cutoff, '+inf')
        if count >= cap then
            local row = redis.call('ZRANGEBYSCORE', KEYS[i], cutoff, '+inf', 'WITHSCORES', 'LIMIT', count-cap, 1)
            delay = math.max(delay, tonumber(row[2])+window-now)
        end
    end
end
if delay > 0 then return delay end
for i=2,#KEYS do
    redis.call('ZADD', KEYS[i], now, ARGV[1])
    redis.call('PEXPIRE', KEYS[i], windows[3]+1000)
end
return 0
"""


@lru_cache(maxsize=4)
def _redis(url: str) -> redis.Redis:
    return redis.Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=0.7, decode_responses=True)


def shared_redis() -> redis.Redis | None:
    url = os.getenv("ANGEL_ONE_REDIS_URL", "").strip()
    return _redis(url) if url else None


def account_key(client_code: str) -> str:
    return "angel:{" + hashlib.sha256(client_code.strip().upper().encode()).hexdigest()[:20] + "}"


@contextmanager
def refresh_lease(key: str, *, seconds: int = 120):
    client = shared_redis()
    if client is None:
        yield True
        return
    token = uuid.uuid4().hex
    try:
        acquired = client.set(key, token, nx=True, ex=seconds)
    except redis.RedisError as exc:
        raise AngelRateLimited("rate_limited: shared refresh lease unavailable") from exc
    try:
        yield bool(acquired)
    finally:
        if acquired:
            try:
                client.eval("if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end", 1, key, token)
            except redis.RedisError as exc:
                note_swallowed("angel_requests.release_lease", exc)


@contextmanager
def background_requests():
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


def request_metrics() -> dict:
    with _lock:
        return {"shared_budget_configured": shared_redis() is not None, "counters": dict(_metrics)}


def _count(group: str, event: str) -> None:
    with _lock:
        _metrics[f"{group}.{event}"] += 1


def is_rate_limit(value: object) -> bool:
    text = str(value).lower()
    return isinstance(value, AngelRateLimited) or any(s in text for s in (
        "ab1021", "access rate", "exceeding", "too many requests", "rate_limited", "rate limit",
    ))


def _local_reservation(account: str, keys: list[str], caps: list[tuple[int, int, int]]) -> int:
    now = int(time.monotonic() * 1000)
    with _lock:
        delay = max(0, _cooldowns.get(account, 0) - now)
        for key, limits in zip(keys, caps):
            calls = _events[key]
            while calls and now - calls[0] >= _WINDOWS[-1]:
                calls.popleft()
            for window, cap in zip(_WINDOWS, limits):
                if len(calls) >= cap:
                    delay = max(delay, calls[-cap] + window - now)
        if not delay:
            for key in keys:
                _events[key].append(now)
        return delay


def _reserve(account: str, group: str, *, critical: bool) -> None:
    lane = (_background.get() or os.getenv("ANGEL_ONE_BACKGROUND_REQUESTS") == "true") and group in _BACKGROUND_CAPS
    keys = [f"{account}:requests:{group}"]
    caps = [_CAPS.get(group, (1, 40, 900))]
    if lane:
        keys.append(keys[0] + ":background")
        caps.append(_BACKGROUND_CAPS[group])
    client = shared_redis()
    deadline = time.monotonic() + (0 if group == "login" else 5)
    while True:
        try:
            delay = int(client.eval(
                _RESERVE, len(keys) + 1, f"{account}:cooldown:{group}", *keys,
                uuid.uuid4().hex, *(limit for policy in caps for limit in policy),
            )) if client is not None else _local_reservation(f"{account}:{group}", keys, caps)
        except redis.RedisError as exc:
            _count(group, "budget_unavailable")
            note_swallowed("angel_requests.redis", exc)
            if not critical:
                raise AngelRateLimited(f"rate_limited: shared {group} budget unavailable") from exc
            # Risk-reducing broker operations retain the local safety budget
            # if Redis is unavailable. Research and market-data reads yield.
            client = None
            delay = _local_reservation(f"{account}:{group}", keys, caps)
        if delay <= 0:
            return
        if time.monotonic() + delay / 1000 > deadline:
            _count(group, "deferred")
            raise AngelRateLimited(f"rate_limited: shared {group} budget, retry in {delay / 1000:.1f}s")
        time.sleep(max(delay / 1000, 0.002))


def _cooldown(account: str, group: str, delay_seconds: int = 30) -> None:
    with _lock:
        _cooldowns[f"{account}:{group}"] = int(time.monotonic() * 1000) + delay_seconds * 1000
    client = shared_redis()
    if client is not None:
        try:
            client.set(f"{account}:cooldown:{group}", "1", ex=delay_seconds)
        except redis.RedisError as exc:
            note_swallowed("angel_requests.cooldown", exc)


def limit_sdk_requests(connection, client_code: str, *, critical: bool = False):
    """Pace each actual request, including SDK-internal profile and token calls."""
    request = getattr(connection, "_request", None)
    if request is None:
        return connection
    account = account_key(client_code)

    @wraps(request)
    def limited(route, method, parameters=None):
        group = _GROUPS.get(route, route)
        _reserve(account, group, critical=critical)
        _count(group, "requests")
        try:
            result = request(route, method, parameters)
        except Exception as exc:
            if is_rate_limit(exc):
                _cooldown(account, group)
                _count(group, "throttled")
                raise AngelRateLimited(f"rate_limited: Angel One throttled {group}") from None
            raise
        if isinstance(result, dict) and not result.get("status") and is_rate_limit(result):
            _cooldown(account, group)
            _count(group, "throttled")
            raise AngelRateLimited(f"rate_limited: Angel One throttled {group}")
        return result

    connection._request = limited
    return connection
