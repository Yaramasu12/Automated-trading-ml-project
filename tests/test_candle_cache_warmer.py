from __future__ import annotations

import os
import threading
import types
import unittest
from unittest import mock

from trading_platform.agent.market_hours import now_ist
from trading_platform.api.runtime import TradingRuntime


class _FakeHistory:
    """Stands in for angel_one_history: records get_candles calls and can raise
    (simulating an Angel rate-limit) for specific underlyings."""

    def __init__(self, fail: set[str] | None = None, nbars: int = 5):
        self.calls: list[str] = []
        self._fail = fail or set()
        self._nbars = nbars

    def get_candles(self, inst, from_dt, to_dt, interval):
        sym = getattr(inst, "symbol", inst)
        self.calls.append(sym)
        if sym in self._fail:
            raise RuntimeError("rate_limited: Access denied because of exceeding access rate")
        return ["bar"] * self._nbars


class _FakePipeline:
    def __init__(self, history_provider: object | None = object()):
        self.history_provider = history_provider
        self._real_bars_lock = threading.Lock()
        self._real_bars_cache: dict = {}
        self._last_fetch_synthetic: dict = {}
        self._MIN_FEATURE_BARS = 2
        self.saved: list[str] = []

    def resolve_candle_instrument(self, underlying: str, today):
        return types.SimpleNamespace(symbol=underlying, token="123")

    def _save_bars_to_disk(self, underlying: str, bars):
        self.saved.append(underlying)


def _fake_runtime(pipeline: _FakePipeline, history: _FakeHistory | None):
    rt = types.SimpleNamespace()
    rt.decision_pipeline = pipeline
    rt.angel_one_history = history
    rt.settings = types.SimpleNamespace(chain_capture_underlyings=("NIFTY", "BANKNIFTY"))
    return rt


class CandleCacheWarmerTests(unittest.TestCase):
    def test_warms_via_direct_get_candles_and_tolerates_failures(self):
        hist = _FakeHistory(fail={"ICICIBANK"})
        pipe = _FakePipeline()
        rt = _fake_runtime(pipe, hist)
        with mock.patch.dict(os.environ, {"AGENT_SCAN_UNDERLYINGS": "NIFTY,ICICIBANK,TCS",
                                          "CANDLE_CACHE_WARM_SPACING_SECONDS": "0"}):
            result = TradingRuntime._warm_candle_cache_once(rt)
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["warmed"], 2)                      # NIFTY + TCS
        self.assertEqual(result["failed"], 1)                      # ICICIBANK rate-limited, pass NOT aborted
        self.assertEqual(hist.calls, ["NIFTY", "ICICIBANK", "TCS"])
        # Warmed underlyings primed the pipeline's own cache + disk; the failed one did not.
        self.assertIn("NIFTY", pipe._real_bars_cache)
        self.assertIn("TCS", pipe._real_bars_cache)
        self.assertNotIn("ICICIBANK", pipe._real_bars_cache)
        self.assertEqual(sorted(pipe.saved), ["NIFTY", "TCS"])

    def test_skips_already_warm_underlyings(self):
        hist = _FakeHistory()
        pipe = _FakePipeline()
        today = now_ist().date()
        pipe._real_bars_cache["NIFTY"] = (today, ["bar", "bar", "bar"])   # already warm today
        rt = _fake_runtime(pipe, hist)
        with mock.patch.dict(os.environ, {"AGENT_SCAN_UNDERLYINGS": "NIFTY,TCS",
                                          "CANDLE_CACHE_WARM_SPACING_SECONDS": "0"}):
            result = TradingRuntime._warm_candle_cache_once(rt)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["warmed"], 1)
        self.assertEqual(hist.calls, ["TCS"])                      # NIFTY not re-fetched

    def test_falls_back_to_chain_underlyings_when_scan_env_absent(self):
        hist = _FakeHistory()
        pipe = _FakePipeline()
        rt = _fake_runtime(pipe, hist)
        with mock.patch.dict(os.environ, {"CANDLE_CACHE_WARM_SPACING_SECONDS": "0"}):
            os.environ.pop("AGENT_SCAN_UNDERLYINGS", None)
            result = TradingRuntime._warm_candle_cache_once(rt)
        self.assertEqual(result["total"], 2)
        self.assertEqual(hist.calls, ["NIFTY", "BANKNIFTY"])

    def test_no_history_provider_is_a_noop(self):
        hist = _FakeHistory()
        pipe = _FakePipeline(history_provider=None)
        rt = _fake_runtime(pipe, hist)
        with mock.patch.dict(os.environ, {"AGENT_SCAN_UNDERLYINGS": "NIFTY",
                                          "CANDLE_CACHE_WARM_SPACING_SECONDS": "0"}):
            result = TradingRuntime._warm_candle_cache_once(rt)
        self.assertEqual(result["total"], 0)
        self.assertEqual(hist.calls, [])                           # never touches Angel without a provider


if __name__ == "__main__":
    unittest.main()
