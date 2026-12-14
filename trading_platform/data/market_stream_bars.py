"""Capture observed one-minute trade bars without doing I/O on the feed thread."""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from trading_platform.agent.market_hours import is_market_open, is_mcx_session_live
from trading_platform.domain.models import MarketBar
from trading_platform.logging_safety import note_swallowed


@dataclass
class _Minute:
    start: datetime
    opening: float
    high: float
    low: float
    close: float
    volume: int
    last_daily_volume: int
    last_trade: datetime
    complete: bool


class MarketStreamBars:
    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        self._active: dict[tuple, _Minute] = {}
        self._ready: deque = deque(maxlen=20_000)

    def on_tick(self, tick) -> None:
        when = tick.trade_timestamp
        if not when or tick.volume <= 0 or not 0 <= (datetime.now(timezone.utc) - when).total_seconds() <= 15:
            return
        if not (is_mcx_session_live(when) if tick.exchange == "MCX" else is_market_open(when)):
            return
        key = (tick.exchange, tick.token, tick.symbol, "ONE_MINUTE")
        minute = when.replace(second=0, microsecond=0)
        price = tick.last_price
        with self._lock:
            prior = self._active.get(key)
            if prior is not None and (when < prior.last_trade or (when == prior.last_trade and tick.volume <= prior.last_daily_volume)):
                return
            if prior is not None and prior.start == minute:
                prior.high, prior.low, prior.close = max(prior.high, price), min(prior.low, price), price
                prior.volume += max(0, tick.volume - prior.last_daily_volume)
                prior.last_daily_volume, prior.last_trade = tick.volume, when
                return
            sequential = prior is not None and minute == prior.start + timedelta(minutes=1)
            if sequential and prior.complete:
                bar = MarketBar(prior.start, tick.symbol, prior.opening, prior.high, prior.low, prior.close, prior.volume)
                self._ready.append((key, bar))
            volume = max(0, tick.volume - prior.last_daily_volume) if sequential else 0
            self._active[key] = _Minute(minute, price, price, price, price, volume, tick.volume, when, sequential)

    def flush(self) -> None:
        with self._lock:
            batch = list(self._ready)
            self._ready.clear()
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
            self._active = {key: bar for key, bar in self._active.items() if bar.last_trade >= cutoff}
        if batch:
            try:
                self.store.save_stream_bars(batch)
            except Exception as exc:
                note_swallowed("market_stream_bars.persist", exc)
                with self._lock:
                    self._ready.extendleft(reversed(batch))
