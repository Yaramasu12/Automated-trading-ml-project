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
import os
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
        runtime = TradingRuntime()
        # Pin PAPER explicitly: place_options_canary's first guard refuses in any
        # non-PAPER mode, and a full-suite `unittest discover` run can leave a
        # non-PAPER execution mode on shared state by the time this test builds
        # its runtime (green in isolation, flaky under discover). This keeps the
        # canary tests deterministic regardless of ordering.
        runtime.set_execution_mode("PAPER")
        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.has_open_condor.return_value = False
        runtime.short_vol_executor.build = Mock(return_value=_straddle_plan())
        captured: dict = {}

        async def _fake_submit(payload):
            captured.update(payload)
            return {"multi_leg_order": {"all_filled": True}}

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

    def test_commodity_canary_labels_order_and_legs(self):
        """The same path serves MCX commodities: pass strategy_name=
        'commodity_canary' and the order, every leg and the group_id carry that
        label (so _on_fill's '*canary*' exclusion keeps it out of ML learning and
        it is distinguishable from the index canary on the dashboard)."""
        runtime = TradingRuntime()
        # Pin PAPER explicitly: place_options_canary's first guard refuses in any
        # non-PAPER mode, and a full-suite `unittest discover` run can leave a
        # non-PAPER execution mode on shared state by the time this test builds
        # its runtime (green in isolation, flaky under discover). This keeps the
        # canary tests deterministic regardless of ordering.
        runtime.set_execution_mode("PAPER")
        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.has_open_condor.return_value = False
        runtime.short_vol_executor.build = Mock(return_value=_straddle_plan())
        captured: dict = {}

        async def _fake_submit(payload):
            captured.update(payload)
            return {"multi_leg_order": {"all_filled": True}}

        runtime.submit_multi_leg = _fake_submit  # type: ignore[assignment]

        out = asyncio.run(runtime.place_options_canary(
            "CRUDEOILM", strategy_name="commodity_canary", lots=1))

        self.assertTrue(out["submitted"])
        self.assertEqual(out["underlying"], "CRUDEOILM")
        self.assertEqual(out["structure"], "long_straddle")
        self.assertEqual(captured["strategy_name"], "commodity_canary")
        self.assertTrue(captured["group_id"].startswith("commodity_canary_CRUDEOILM_"))
        self.assertTrue(captured["legs"])
        for leg in captured["legs"]:
            self.assertEqual(leg["strategy_name"], "commodity_canary")
            self.assertTrue(leg["metadata"]["canary"])

    def test_forced_canary_builds_long_straddle_only(self):
        """Option A (default, OPTIONS_CANARY_FORCE_ENTRY=true): the canary FORCES
        a defined-risk long straddle — build() is called exactly once, for
        long_straddle, with force_entry=True, and a condor is never attempted
        (even though the straddle's VRP gate would normally decline)."""
        runtime = TradingRuntime()
        runtime.set_execution_mode("PAPER")  # see note in test_builds_isolated_*
        calls: list[tuple[str, bool]] = []

        def _build(underlying, expiry, structure, force_entry=False):
            calls.append((structure, force_entry))
            return _straddle_plan()

        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.has_open_condor.return_value = False
        runtime.short_vol_executor.build = _build
        captured: dict = {}

        async def _fake_submit(payload):
            captured.update(payload)
            return {"multi_leg_order": {"all_filled": True}}

        runtime.submit_multi_leg = _fake_submit  # type: ignore[assignment]

        with patch.dict(os.environ, {"OPTIONS_CANARY_FORCE_ENTRY": "true"}):
            out = asyncio.run(runtime.place_options_canary("NIFTY"))

        self.assertTrue(out["submitted"])
        self.assertEqual(out["structure"], "long_straddle")
        self.assertEqual(calls, [("long_straddle", True)])
        self.assertEqual(captured["strategy_name"], "options_canary")

    def test_falls_back_to_condor_when_straddle_has_no_legs_edge_gated(self):
        """Option B (OPTIONS_CANARY_FORCE_ENTRY=false): the canary is edge-gated —
        it tries a long straddle, never forces entry, and falls back to a condor
        when the straddle can't build in the current regime."""
        runtime = TradingRuntime()
        runtime.set_execution_mode("PAPER")  # see note in test_builds_isolated_*
        condor = {"enter": True, "lots": 1, "expiry": "2026-12-11", "vrp": 3.0,
                  "legs": [
                      {"symbol": "NIFTY11DEC2625600PE", "side": "SELL", "price": 60.0,
                       "quantity": 75, "is_wing": False},
                      {"symbol": "NIFTY11DEC2625400PE", "side": "BUY", "price": 30.0,
                       "quantity": 75, "is_wing": True},
                  ]}
        calls: list[tuple[str, bool]] = []

        def _build(underlying, expiry, structure, force_entry=False):
            calls.append((structure, force_entry))
            return {"enter": False, "legs": []} if structure == "long_straddle" else condor

        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.has_open_condor.return_value = False
        runtime.short_vol_executor.build = _build
        runtime.submit_multi_leg = AsyncMock(return_value={"multi_leg_order": {"all_filled": True}})

        with patch.dict(os.environ, {"OPTIONS_CANARY_FORCE_ENTRY": "false"}):
            out = asyncio.run(runtime.place_options_canary("NIFTY"))
        self.assertTrue(out["submitted"])
        self.assertEqual(out["structure"], "condor")
        # edge-gated: force_entry never passed as True
        self.assertTrue(all(f is False for _, f in calls), calls)

    def test_concurrent_submissions_cannot_stack_and_failed_legs_are_reported(self):
        runtime = TradingRuntime()
        runtime.set_execution_mode("PAPER")
        executor = runtime.short_vol_executor = Mock()
        executor.has_open_condor.side_effect = [False, True, False]
        executor.build.return_value = _straddle_plan()
        runtime.submit_multi_leg = AsyncMock(side_effect=[
            {"multi_leg_order": {"all_filled": True}},
            {"multi_leg_order": {"all_filled": False, "rolled_back": True}},
        ])

        async def run():
            first, second = await asyncio.gather(
                runtime.place_options_canary("NIFTY"), runtime.place_options_canary("NIFTY"),
            )
            self.assertTrue(first["submitted"])
            self.assertFalse(second["submitted"])
            self.assertIn("already open", second["reason"])
            failed = await runtime.place_options_canary("SENSEX")
            self.assertFalse(failed["submitted"])
            self.assertIn("did not fill", failed["reason"])

        asyncio.run(run())
        self.assertEqual(runtime.submit_multi_leg.await_count, 2)

    def test_reports_when_nothing_buildable(self):
        runtime = TradingRuntime()
        runtime.short_vol_executor = Mock()
        runtime.short_vol_executor.has_open_condor.return_value = False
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
            # Commodity canary uses a different label but must also be excluded.
            await runtime._on_fill(_trade("TCS", "commodity_canary"),
                                   _entry_intent("TCS", "commodity_canary"))

        asyncio.run(_run())

        self.assertIn("RELIANCE", runtime._entry_fill_context)
        self.assertNotIn("INFY", runtime._entry_fill_context)
        self.assertNotIn("TCS", runtime._entry_fill_context)


if __name__ == "__main__":
    unittest.main()
