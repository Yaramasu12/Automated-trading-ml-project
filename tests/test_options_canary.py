"""Tests for the options-pipeline canary (OPTIONS_CANARY).

The canary places ONE small defined-risk index-option structure to prove the
options path end-to-end. Invariants it must keep:
  * PAPER only — refused in any other execution mode.
  * Prefers a (defined-risk, no-tail) long straddle; falls back to a condor.
  * Every leg + the order is labelled "options_canary", sized to one lot.
  * It is ISOLATED from the ML learning loop: _on_fill records NO entry-fill
    context for an options_canary fill, so its exit never teaches the models and
    it never pollutes short_vol's stats.
"""
from __future__ import annotations

import asyncio
import unittest
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from trading_platform.api.runtime import TradingRuntime
from trading_platform.data.instrument_master import build_default_universe
from trading_platform.domain.enums import OrderPriority, OrderType, ProductType, Side
from trading_platform.domain.models import OrderIntent, Signal, Trade

_MASTER = build_default_universe(date(2026, 1, 5))


def _straddle_plan() -> dict:
    """A built long-straddle plan with two BUY legs at 2 lots (so the canary must
    divide back down to 1 lot)."""
    return {
        "enter": True,
        "lots": 2,
        "expiry": "2026-12-11",
        "vrp": -2.4,
        "legs": [
            {"symbol": "NIFTY11DEC2625800CE", "side": "BUY", "price": 120.0,
             "quantity": 150, "is_wing": False},
            {"symbol": "NIFTY11DEC2625800PE", "side": "BUY", "price": 110.0,
             "quantity": 150, "is_wing": False},
        ],
    }


class OptionsCanaryTests(unittest.TestCase):
    def test_refused_outside_paper_mode(self):
        runtime = TradingRuntime()
        runtime.set_execution_mode("LIVE")
        out = asyncio.run(runtime.place_options_canary("NIFTY"))
        self.assertFalse(out["submitted"])
        self.assertIn("PAPER-only", out["reason"])

    def test_builds_isolated_one_lot_long_straddle(self):
        runtime = TradingRuntime()  # PAPER by default
        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.build = Mock(return_value=_straddle_plan())
        captured: dict = {}

        async def _fake_submit(payload):
            captured.update(payload)
            return {"ok": True}

        runtime.submit_multi_leg = _fake_submit  # type: ignore[assignment]

        out = asyncio.run(runtime.place_options_canary("NIFTY"))

        self.assertTrue(out["submitted"])
        self.assertEqual(out["structure"], "long_straddle")
        # order + every leg labelled options_canary
        self.assertEqual(captured["strategy_name"], "options_canary")
        self.assertTrue(captured["legs"])
        for leg in captured["legs"]:
            self.assertEqual(leg["strategy_name"], "options_canary")
            self.assertTrue(leg["metadata"]["canary"])
            # 2-lot plan (qty 150) divided back to one lot (75)
            self.assertEqual(leg["quantity"], 75)

    def test_falls_back_to_condor_when_straddle_has_no_legs(self):
        runtime = TradingRuntime()
        condor = {"enter": True, "lots": 1, "expiry": "2026-12-11", "vrp": 3.0,
                  "legs": [
                      {"symbol": "NIFTY11DEC2625600PE", "side": "SELL", "price": 60.0,
                       "quantity": 75, "is_wing": False},
                      {"symbol": "NIFTY11DEC2625400PE", "side": "BUY", "price": 30.0,
                       "quantity": 75, "is_wing": True},
                  ]}

        def _build(underlying, expiry, structure):
            return {"enter": False, "legs": []} if structure == "long_straddle" else condor

        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.build = _build
        runtime.submit_multi_leg = AsyncMock(return_value={"ok": True})  # type: ignore[assignment]

        out = asyncio.run(runtime.place_options_canary("NIFTY"))
        self.assertTrue(out["submitted"])
        self.assertEqual(out["structure"], "condor")

    def test_reports_when_nothing_buildable(self):
        runtime = TradingRuntime()
        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.build = Mock(return_value={"enter": False, "legs": []})
        runtime.submit_multi_leg = AsyncMock()  # type: ignore[assignment]
        out = asyncio.run(runtime.place_options_canary("NIFTY"))
        self.assertFalse(out["submitted"])
        runtime.submit_multi_leg.assert_not_called()

    def test_on_fill_excludes_canary_from_learning_loop(self):
        """A canary ENTRY fill must NOT record an _entry_fill_context (that dict is
        what feeds the meta-labeler / reflection on the later exit). A normal
        strategy fill still records it."""
        runtime = TradingRuntime()
        # Silence the heavy I/O side-effects of _on_fill; we only assert the
        # learning-loop isolation, which is pure in-memory bookkeeping.
        runtime._record_tca_fill = Mock()
        runtime._append_trace_event_for_intent = Mock()
        runtime._record_paper_fill = Mock(return_value={"expected_slippage_pct": 0.001})
        runtime.live_feed.add_subscriptions = Mock()
        runtime.monitor.record_order = Mock()
        runtime.db.save_trade = Mock()
        runtime.db.save_snapshot = Mock()
        runtime.db.save_positions = Mock()

        def _entry_intent(symbol: str, strategy: str) -> OrderIntent:
            sig = Signal(strategy, symbol, Side.BUY, 0.9, 100.0, "test",
                         datetime.now(timezone.utc), metadata={})
            return OrderIntent(sig, _MASTER.get(symbol), 1, OrderType.MARKET,
                               ProductType.INTRADAY, priority=OrderPriority.ENTRY)

        def _trade(symbol: str, strategy: str) -> Trade:
            return Trade(trade_id=f"t_{symbol}", order_id=f"o_{symbol}", symbol=symbol,
                         side=Side.BUY, quantity=1, price=100.0, charges=1.0,
                         timestamp=datetime.now(timezone.utc), strategy_name=strategy)

        async def _run():
            await runtime._on_fill(_trade("RELIANCE", "test_strategy"),
                                   _entry_intent("RELIANCE", "test_strategy"))
            await runtime._on_fill(_trade("INFY", "options_canary"),
                                   _entry_intent("INFY", "options_canary"))

        asyncio.run(_run())

        self.assertIn("RELIANCE", runtime._entry_fill_context)
        self.assertNotIn("INFY", runtime._entry_fill_context)


if __name__ == "__main__":
    unittest.main()
