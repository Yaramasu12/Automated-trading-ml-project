from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from trading_platform.data.angel_one_history import AngelOneHistoricalDataProvider
from trading_platform.data.angel_quotes import AngelQuotes
from trading_platform.data.angel_requests import AngelRateLimited, _local_reservation, limit_sdk_requests
from trading_platform.data.market_cache_store import IST, missing_ranges
from trading_platform.domain.enums import Exchange
from trading_platform.domain.models import MarketBar


def instrument(number):
    return SimpleNamespace(exchange=Exchange.NFO, token=str(number), symbol=f"NIFTY{number}CE")


def test_budget_counts_auth_recovery_and_endpoint_attempts_at_sdk_boundary():
    sdk = Mock()
    sdk._request.side_effect = [{"status": False, "errorcode": "AB1021"}, {"status": True}]
    with patch("trading_platform.data.angel_requests._reserve") as reserve:
        wrapper = limit_sdk_requests(sdk, uuid4().hex)
        with pytest.raises(AngelRateLimited):
            wrapper._request("api.candle.data", "POST", {})
        assert wrapper._request("api.market.data", "POST", {})["status"]
        assert [call.args[1] for call in reserve.call_args_list] == ["candle", "quote"]


def test_background_reservations_count_against_foreground_budget():
    account = uuid4().hex
    shared, background = f"{account}:shared", f"{account}:background"
    with patch("trading_platform.data.angel_requests.time.monotonic", return_value=100.0):
        assert _local_reservation(account, [shared, background], [(2, 30, 50), (1, 12, 25)]) == 0
        assert _local_reservation(account, [shared, background], [(2, 30, 50), (1, 12, 25)]) == 1000
        assert _local_reservation(account, [shared], [(2, 30, 50)]) == 0
        assert _local_reservation(account, [shared], [(2, 30, 50)]) == 1000


def test_quote_service_batches_contracts_and_reuses_fresh_quotes():
    now = datetime.now(IST)
    opts = [instrument(number) for number in range(1000, 1132)]
    broker = Mock()

    def batch(mode, exchanges):
        assert mode == "FULL"
        return {"status": True, "data": {"fetched": [
            {"exchange": exchange, "symbolToken": token, "ltp": 13.5, "tradeVolume": 250,
             "exchTradeTime": (now - timedelta(minutes=20) if token == "1000" else now).strftime("%d-%b-%Y %H:%M:%S"),
             "exchFeedTime": now.strftime("%d-%b-%Y %H:%M:%S")}
            for exchange, tokens in exchanges.items() for token in tokens
        ]}}

    broker.getMarketData.side_effect = batch
    history = SimpleNamespace(settings=SimpleNamespace(angel_one_client_code="TEST"),
                              session=lambda: broker, session_expired=lambda _: False)
    service = AngelQuotes(history, SimpleNamespace(latest_tick=lambda _: None))
    assert len(service.get(opts)) == 131
    assert [len(call.args[1]["NFO"]) for call in broker.getMarketData.call_args_list] == [50, 50, 32]
    assert len(service.get(opts)) == 131
    assert broker.getMarketData.call_count == 3


def test_history_restart_and_overlapping_window_fetch_only_uncovered_range():
    start = datetime(2026, 11, 30, 9, 15, tzinfo=IST)
    boundary = start + timedelta(minutes=4)
    end = boundary + timedelta(minutes=3)
    opt = instrument(1000)
    windows = []
    saved = {}

    class Store:
        def coverage(self, key, left, right):
            return sorted((a, b) for a, b in windows if a < right and b > left)

        def bars(self, key, left, right):
            return [bar for ts, bar in sorted(saved.items()) if left <= ts < right]

        def save_history(self, key, left, right, bars, valid_until=None):
            windows.append((left, right))
            saved.update((bar.timestamp, bar) for bar in bars)

    assert missing_ranges(start, end, [(start, boundary)]) == [(boundary, end)]
    store = Store()
    settings = SimpleNamespace(angel_one_client_code="TEST")
    first = AngelOneHistoricalDataProvider(settings)
    first.market_store = store
    historical_bar = MarketBar(start, opt.symbol, 1.0, 2.0, 1.0, 2.0, 10)
    first._fetch_network = Mock(return_value=[historical_bar])
    assert first._get_durable(opt, start, boundary - timedelta(minutes=1), "ONE_MINUTE") == [historical_bar]
    second = AngelOneHistoricalDataProvider(settings)
    second.market_store = store
    second._fetch_network = Mock(return_value=[MarketBar(boundary, opt.symbol, 2.0, 2.0, 2.0, 2.0, 12)])
    assert len(second._get_durable(opt, start, end - timedelta(minutes=1), "ONE_MINUTE")) == 2
    second._fetch_network.assert_called_once_with(opt, boundary, end - timedelta(minutes=1), "ONE_MINUTE")
