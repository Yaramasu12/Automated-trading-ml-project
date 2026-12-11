from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from trading_platform.config import Settings
from trading_platform.data.angel_one_history import AngelOneHistoricalDataProvider
from trading_platform.data.angel_one_instruments import AngelOneInstrumentMasterProvider
from trading_platform.domain.enums import AssetClass, Exchange, ExecutionMode, InstrumentType, OptionType, Segment
from trading_platform.domain.models import Instrument


class FakeSmartApi:
    def __init__(self):
        self.last_params = None

    def getCandleData(self, params):
        self.last_params = params
        return {
            "status": True,
            "data": [
                ["2026-01-01T09:15:00+05:30", 100, 110, 95, 105, 1000],
                ["2026-01-02T09:15:00+05:30", 105, 112, 101, 108, 1200],
            ],
        }


class RateLimitedSmartApi:
    """Raises Angel One's rate-limit error for the first `fail_times` calls,
    then returns a valid candle payload. With fail_times=0 it is simply a
    call-counting always-success API."""

    def __init__(self, fail_times: int):
        self.calls = 0
        self.fail_times = fail_times

    def getCandleData(self, params):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise Exception("Access denied because of exceeding access rate")
        return {"status": True, "data": [["2026-01-01T09:15:00+05:30", 100, 110, 95, 105, 1000]]}


class EmptyThenFullSmartApi:
    """First call returns an empty (but status=True) payload; later calls
    return one bar. Lets a test prove an empty result is NOT cached."""

    def __init__(self):
        self.calls = 0

    def getCandleData(self, params):
        self.calls += 1
        if self.calls == 1:
            return {"status": True, "data": []}
        return {"status": True, "data": [["2026-01-01T09:15:00+05:30", 100, 110, 95, 105, 1000]]}


class RecordingSmartApi:
    """Counts calls, records the last from/to window, and returns daily bars
    for the requested [fromdate, todate] range from a date->close map — so a
    trailing-delta fetch returns realistically fewer bars than a deep fetch."""

    def __init__(self, bars_by_date: dict[str, float]):
        self.calls = 0
        self.last_fromdate = None
        self.last_todate = None
        self._bars_by_date = bars_by_date

    def getCandleData(self, params):
        self.calls += 1
        self.last_fromdate = params["fromdate"]
        self.last_todate = params["todate"]
        frm = params["fromdate"][:10]
        to = params["todate"][:10]
        data = []
        for d in sorted(self._bars_by_date):
            if frm <= d <= to:
                c = self._bars_by_date[d]
                data.append([f"{d}T09:15:00+05:30", c, c + 5, c - 5, c, 1000])
        return {"status": True, "data": data}


class RaisingSmartApi:
    """Fails loudly if the network is touched — used to prove a request is
    served entirely from the persistent L2 disk store."""

    def __init__(self):
        self.calls = 0

    def getCandleData(self, params):
        self.calls += 1
        raise AssertionError("network must not be called — should serve from L2 disk store")


class AngelOneDataTests(unittest.TestCase):
    def setUp(self):
        # The candle cache + throttle state are process-wide (class-level);
        # clear them so each test starts cold and nothing leaks between tests.
        AngelOneHistoricalDataProvider.clear_cache()
        # Give every test an isolated, throwaway L2 store directory so the
        # now-default-on persistent daily cache never pollutes the repo's
        # data/ dir or cross-contaminates tests that reuse a token.
        self._l2_dir = tempfile.mkdtemp(prefix="candle_l2_")
        self._saved_env = {"ANGEL_ONE_DAILY_CACHE_DIR": os.environ.get("ANGEL_ONE_DAILY_CACHE_DIR")}
        os.environ["ANGEL_ONE_DAILY_CACHE_DIR"] = self._l2_dir

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._l2_dir, ignore_errors=True)
        AngelOneHistoricalDataProvider.clear_cache()
    def test_parses_openapi_instrument_rows(self):
        provider = AngelOneInstrumentMasterProvider(_settings())
        master = provider.parse_rows(
            [
                {
                    "token": "3045",
                    "symbol": "SBIN-EQ",
                    "name": "SBIN",
                    "expiry": "",
                    "strike": "0.000000",
                    "lotsize": "1",
                    "instrumenttype": "",
                    "exch_seg": "NSE",
                    "tick_size": "5.000000",
                },
                {
                    "token": "35014",
                    "symbol": "BANKNIFTY29JAN26FUT",
                    "name": "BANKNIFTY",
                    "expiry": "29JAN2026",
                    "strike": "0.000000",
                    "lotsize": "15",
                    "instrumenttype": "FUTIDX",
                    "exch_seg": "NFO",
                    "tick_size": "5.000000",
                },
                {
                    "token": "99999",
                    "symbol": "NIFTY29JAN2622500CE",
                    "name": "NIFTY",
                    "expiry": "29JAN2026",
                    "strike": "2250000.000000",
                    "lotsize": "50",
                    "instrumenttype": "OPTIDX",
                    "exch_seg": "NFO",
                    "tick_size": "5.000000",
                },
            ]
        )

        equity = master.get("SBIN-EQ")
        future = master.get("BANKNIFTY29JAN26FUT")
        option = master.get("NIFTY29JAN2622500CE")

        self.assertEqual(equity.exchange, Exchange.NSE)
        self.assertEqual(equity.segment, Segment.CASH)
        self.assertEqual(equity.tick_size, 0.05)
        self.assertEqual(future.instrument_type, InstrumentType.FUTURE)
        self.assertEqual(future.asset_class, AssetClass.INDEX)
        self.assertEqual(future.expiry.isoformat(), "2026-01-29")
        self.assertEqual(option.option_type, OptionType.CE)
        self.assertEqual(option.strike, 22500)

    def test_historical_provider_maps_candle_response(self):
        provider = AngelOneInstrumentMasterProvider(_settings())
        master = provider.parse_rows(
            [
                {
                    "token": "3045",
                    "symbol": "SBIN-EQ",
                    "name": "SBIN",
                    "expiry": "",
                    "strike": "0",
                    "lotsize": "1",
                    "instrumenttype": "",
                    "exch_seg": "NSE",
                    "tick_size": "5",
                }
            ]
        )
        fake_api = FakeSmartApi()
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=fake_api)
        bars = history.get_candles(
            master.get("SBIN-EQ"),
            datetime(2026, 1, 1, 9, 15),
            datetime(2026, 1, 2, 15, 30),
            "ONE_DAY",
        )

        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0].symbol, "SBIN-EQ")
        self.assertEqual(bars[1].close, 108)
        self.assertEqual(fake_api.last_params["symboltoken"], "3045")
        self.assertEqual(fake_api.last_params["exchange"], "NSE")

    def test_historical_provider_skips_synthetic_tokens(self):
        fake_api = FakeSmartApi()
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=fake_api)
        instrument = Instrument(
            symbol="GOLD",
            name="GOLD MCX Synthetic",
            exchange=Exchange.MCX,
            segment=Segment.FUTURES,
            asset_class=AssetClass.COMMODITY,
            instrument_type=InstrumentType.FUTURE,
            token="MCX-GOLD",
        )

        with self.assertRaisesRegex(RuntimeError, "synthetic/non-numeric token"):
            history.get_candles(
                instrument,
                datetime(2026, 1, 1, 9, 15),
                datetime(2026, 1, 2, 15, 30),
                "ONE_DAY",
            )

        self.assertIsNone(fake_api.last_params)

    def _numeric_instrument(self) -> Instrument:
        return Instrument(
            symbol="SBIN-EQ", name="SBIN", exchange=Exchange.NSE,
            segment=Segment.FUTURES, asset_class=AssetClass.COMMODITY,
            instrument_type=InstrumentType.FUTURE, token="3045",
        )

    def test_rate_limit_retries_then_succeeds(self):
        import os
        from unittest import mock
        api = RateLimitedSmartApi(fail_times=1)
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0", "ANGEL_ONE_CANDLE_RETRIES": "3"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            bars = history.get_candles(self._numeric_instrument(),
                                       datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30))
        self.assertEqual(len(bars), 1)          # recovered instead of raising rate_limited
        self.assertEqual(api.calls, 2)

    def test_persistent_rate_limit_raises_after_retries(self):
        import os
        from unittest import mock
        api = RateLimitedSmartApi(fail_times=99)
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0", "ANGEL_ONE_CANDLE_RETRIES": "2"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "rate_limited"):
                history.get_candles(self._numeric_instrument(),
                                    datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30))
        self.assertEqual(api.calls, 2)          # tried exactly `retries` times, no re-login storm

    def test_cache_serves_repeat_window_without_second_network_call(self):
        import os
        from unittest import mock
        api = RateLimitedSmartApi(fail_times=0)   # counts calls, always succeeds
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        inst = self._numeric_instrument()
        frm, to = datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "90",
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "false"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            a = history.get_candles(inst, frm, to)
            b = history.get_candles(inst, frm, to)   # identical window — must hit cache
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 1)
        self.assertEqual(api.calls, 1)               # second served from cache, no network

    def test_cache_misses_on_deeper_history_window(self):
        import os
        from unittest import mock
        api = RateLimitedSmartApi(fail_times=0)
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        inst = self._numeric_instrument()
        to = datetime(2026, 1, 2, 15, 30)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "90",
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "false"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            history.get_candles(inst, datetime(2026, 1, 1, 9, 15), to)   # 1-day lookback
            history.get_candles(inst, datetime(2025, 1, 1, 9, 15), to)   # deeper lookback
        self.assertEqual(api.calls, 2)               # different from-date -> distinct key

    def test_cache_disabled_when_ttl_zero(self):
        import os
        from unittest import mock
        api = RateLimitedSmartApi(fail_times=0)
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        inst = self._numeric_instrument()
        frm, to = datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "0",
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "false"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            history.get_candles(inst, frm, to)
            history.get_candles(inst, frm, to)
        self.assertEqual(api.calls, 2)               # TTL=0 bypasses the cache entirely

    def test_empty_result_is_not_cached(self):
        import os
        from unittest import mock
        api = EmptyThenFullSmartApi()
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        inst = self._numeric_instrument()
        frm, to = datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "90",
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "false"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            first = history.get_candles(inst, frm, to)   # empty -> must NOT be cached
            second = history.get_candles(inst, frm, to)  # real fetch again
        self.assertEqual(first, [])
        self.assertEqual(len(second), 1)
        self.assertEqual(api.calls, 2)

    def test_throttle_spaces_calls(self):
        import os, time as _t
        from unittest import mock
        api = FakeSmartApi()
        history = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
        slept: list[float] = []
        # Force a recent last-call so the next call must wait the full interval.
        AngelOneHistoricalDataProvider._last_call_ts = _t.monotonic()
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0.5"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep", slept.append):
            history.get_candles(self._numeric_instrument(),
                                datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30))
        self.assertTrue(any(s > 0 for s in slept), slept)

    # ──────────────────────────────────────── L2 persistent daily store (disk)
    def test_l2_serves_daily_history_from_disk_across_restart(self):
        inst = self._numeric_instrument()
        api1 = RecordingSmartApi({"2026-01-01": 100, "2026-01-02": 108})
        frm, to = datetime(2026, 1, 1, 9, 15), datetime(2026, 1, 2, 15, 30)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "0",  # L1 off -> force L2
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "true",
                                          "ANGEL_ONE_DAILY_CACHE_FRESH_SEC": "3600"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            h1 = AngelOneHistoricalDataProvider(_settings(), smart_api=api1)
            a = h1.get_candles(inst, frm, to)
            self.assertEqual(len(a), 2)
            self.assertEqual(api1.calls, 1)              # cold fetch populated the disk store
            # Simulate a process restart: a brand-new provider whose network
            # MUST NOT be touched — the window is fully covered and fresh on disk.
            AngelOneHistoricalDataProvider.clear_cache()
            raising = RaisingSmartApi()
            h2 = AngelOneHistoricalDataProvider(_settings(), smart_api=raising)
            b = h2.get_candles(inst, frm, to)
        self.assertEqual(len(b), 2)
        self.assertEqual([bar.close for bar in b], [100, 108])
        self.assertEqual(raising.calls, 0)              # served entirely from L2 disk

    def test_l2_fetches_only_trailing_delta_not_deep_history(self):
        inst = self._numeric_instrument()
        api = RecordingSmartApi({"2025-12-01": 90, "2026-01-01": 100,
                                 "2026-01-02": 108, "2026-01-03": 110})
        deep_from = datetime(2025, 12, 1, 9, 15)
        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "0",     # L1 off
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "true",
                                          "ANGEL_ONE_DAILY_CACHE_FRESH_SEC": "0"}), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep"):
            h = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
            # 1) deep fetch populates L2 through 2026-01-02
            h.get_candles(inst, deep_from, datetime(2026, 1, 2, 15, 30))
            self.assertEqual(api.last_fromdate[:10], "2025-12-01")   # deep window
            first_calls = api.calls
            # 2) ask for a window ending one day LATER; must fetch ONLY the
            #    trailing delta from the last stored day, not re-pull from Dec-01
            result = h.get_candles(inst, deep_from, datetime(2026, 1, 3, 15, 30))
        self.assertEqual(api.last_fromdate[:10], "2026-01-02")       # delta, not deep
        self.assertEqual(api.calls, first_calls + 1)
        dates = sorted(bar.timestamp.date().isoformat() for bar in result)
        self.assertEqual(dates[0], "2025-12-01")                     # deep history from disk
        self.assertEqual(dates[-1], "2026-01-03")                    # + freshly-fetched day
        self.assertEqual(len(dates), 4)

    def test_per_minute_bucket_makes_burst_wait(self):
        inst = self._numeric_instrument()
        api = RateLimitedSmartApi(fail_times=0)          # always succeeds, counts calls
        clock = [1000.0]

        def fake_mono():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += max(0.0, seconds)

        with mock.patch.dict(os.environ, {"ANGEL_ONE_CANDLE_MIN_INTERVAL": "0",
                                          "ANGEL_ONE_CANDLE_MAX_PER_MIN": "3",
                                          "ANGEL_ONE_CANDLE_CACHE_TTL": "0",       # L1 off
                                          "ANGEL_ONE_DAILY_CACHE_ENABLED": "false"}), \
                mock.patch("trading_platform.data.angel_one_history.time.monotonic", fake_mono), \
                mock.patch("trading_platform.data.angel_one_history.time.sleep", fake_sleep):
            h = AngelOneHistoricalDataProvider(_settings(), smart_api=api)
            start = clock[0]
            for i in range(4):   # 4 calls, ceiling 3/min -> the 4th must wait ~60s
                h.get_candles(inst, datetime(2026, 1, 1, 9, 15),
                              datetime(2026, 1, 2 + i, 15, 30))
            elapsed = clock[0] - start
        self.assertEqual(api.calls, 4)
        self.assertGreaterEqual(elapsed, 60.0)           # bucket paced the burst, not failed it


def _settings() -> Settings:
    return Settings(
        execution_mode=ExecutionMode.BACKTEST,
        broker="ANGEL_ONE",
        live_trading_enabled=False,
        initial_capital=1_000_000,
        max_drawdown=0.10,
        max_daily_loss=0.02,
        max_position_pct=0.05,
        max_margin_utilization=0.60,
        live_order_confirmation="",
        angel_one_api_key="",
        angel_one_api_secret="",
        angel_one_client_code="",
        angel_one_pin="",
        angel_one_totp_secret="",
        angel_one_instrument_master_url="https://example.invalid/OpenAPIScripMaster.json",
        angel_one_instrument_cache_path="data/processed/test_angel_instruments.json",
        aws_region="ap-south-1",
    )


if __name__ == "__main__":
    unittest.main()
