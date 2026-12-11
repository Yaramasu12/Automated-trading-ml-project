"""The options canary covers options in ALL indices.

`TradingAgent._maybe_fire_options_canary` fires one defined-risk heartbeat per
configured index (OPTIONS_CANARY_UNDERLYINGS) per trading day, tracking each
index independently so a transient failure for one retries later and an index
with a structure already open is skipped (no-stack guard). These are agent-level
tests that drive the method directly against a lightweight fake runtime — no
event loop, broker or feed needed.
"""
from __future__ import annotations

import asyncio
import os
import unittest
from datetime import datetime
from unittest.mock import patch

from trading_platform.agent.market_hours import now_ist
from trading_platform.agent.trading_agent import TradingAgent


class _FakeExec:
    def __init__(self, open_underlyings=None):
        self._open = set(open_underlyings or [])

    def has_open_condor(self, underlying, expiry=None):
        return underlying.upper() in self._open


class _FakeRuntime:
    def __init__(self, open_underlyings=None, submitted=True):
        self.short_vol_executor = _FakeExec(open_underlyings)
        self.calls: list[str] = []
        self._submitted = submitted

    async def place_options_canary(self, underlying=None, strategy_name="options_canary", lots=None):
        self.calls.append((underlying or "").upper())
        return {
            "submitted": self._submitted,
            "structure": "long_straddle",
            "underlying": underlying,
            "lots": 1,
            "reason": None if self._submitted else "no real quote",
        }


def _run(coro):
    return asyncio.run(coro)


class MultiIndexCanaryTests(unittest.TestCase):
    def _agent(self, rt):
        return TradingAgent(rt)  # __init__ only wires state; no loop started

    def test_fires_one_per_index_across_all_configured_indices(self):
        rt = _FakeRuntime()
        agent = self._agent(rt)
        now = now_ist()
        with patch.dict(os.environ, {
            "OPTIONS_CANARY_ENABLED": "true",
            "OPTIONS_CANARY_UNDERLYINGS": "NIFTY,BANKNIFTY,FINNIFTY,SENSEX",
        }):
            _run(agent._maybe_fire_options_canary(now))
        self.assertEqual(rt.calls, ["NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"])
        for u in ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"):
            self.assertEqual(agent._state.canary_done_underlyings[u], now.date())

    def test_does_not_refire_same_index_same_day(self):
        rt = _FakeRuntime()
        agent = self._agent(rt)
        now = now_ist()
        with patch.dict(os.environ, {
            "OPTIONS_CANARY_ENABLED": "true",
            "OPTIONS_CANARY_UNDERLYINGS": "NIFTY,BANKNIFTY",
        }):
            _run(agent._maybe_fire_options_canary(now))
            _run(agent._maybe_fire_options_canary(now))  # second cycle, same day
        self.assertEqual(rt.calls, ["NIFTY", "BANKNIFTY"])  # not doubled

    def test_no_stack_guard_skips_index_with_open_structure(self):
        rt = _FakeRuntime(open_underlyings={"BANKNIFTY"})
        agent = self._agent(rt)
        now = now_ist()
        with patch.dict(os.environ, {
            "OPTIONS_CANARY_ENABLED": "true",
            "OPTIONS_CANARY_UNDERLYINGS": "NIFTY,BANKNIFTY,SENSEX",
        }):
            _run(agent._maybe_fire_options_canary(now))
        # BANKNIFTY already has an open structure → skipped, but still marked done.
        self.assertEqual(rt.calls, ["NIFTY", "SENSEX"])
        self.assertEqual(agent._state.canary_done_underlyings["BANKNIFTY"], now.date())

    def test_transient_failure_leaves_index_unmarked_for_retry(self):
        rt = _FakeRuntime(submitted=False)  # every placement fails this cycle
        agent = self._agent(rt)
        now = now_ist()
        with patch.dict(os.environ, {
            "OPTIONS_CANARY_ENABLED": "true",
            "OPTIONS_CANARY_UNDERLYINGS": "NIFTY,BANKNIFTY",
        }):
            _run(agent._maybe_fire_options_canary(now))
        # Nothing submitted → nothing marked done → a later cycle retries.
        self.assertEqual(agent._state.canary_done_underlyings, {})

    def test_disabled_fires_nothing(self):
        rt = _FakeRuntime()
        agent = self._agent(rt)
        with patch.dict(os.environ, {"OPTIONS_CANARY_ENABLED": "false",
                                     "OPTIONS_CANARY_UNDERLYINGS": "NIFTY"}):
            _run(agent._maybe_fire_options_canary(now_ist()))
        self.assertEqual(rt.calls, [])

    def test_falls_back_to_single_underlying_when_list_absent(self):
        rt = _FakeRuntime()
        agent = self._agent(rt)
        env = {k: v for k, v in os.environ.items()
               if k not in ("OPTIONS_CANARY_UNDERLYINGS",)}
        env.update({"OPTIONS_CANARY_ENABLED": "true", "OPTIONS_CANARY_UNDERLYING": "NIFTY"})
        with patch.dict(os.environ, env, clear=True):
            _run(agent._maybe_fire_options_canary(now_ist()))
        self.assertEqual(rt.calls, ["NIFTY"])


if __name__ == "__main__":
    unittest.main()
