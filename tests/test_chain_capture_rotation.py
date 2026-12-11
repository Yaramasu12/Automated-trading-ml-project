"""Regression tests for the chain-capture round-robin fix (2026-12-11).

ROOT CAUSE this guards: `_periodic_chain_capture_loop` used to hand
`_run_chain_capture_tick` a FIXED-order underlyings list, and the tick RETURNS
EARLY on an Angel rate-limit. So once the per-sweep candle budget was exhausted,
the LAST underlyings were never reached and were systematically starved — which
silently froze FINNIFTY (3rd of NIFTY,BANKNIFTY,FINNIFTY) at 2026-10-08 while the
first two stayed current. The fix: the loop rotates the start offset, advancing
it ONLY on passes that actually sweep (never on cooldown-skipped ones), so
consecutive real sweeps use consecutive offsets and every underlying gets a turn.

These tests drive the REAL `TradingRuntime._run_chain_capture_tick` against a
collector that permits one capture per sweep then rate-limits, under a faithful
replica of the loop's cooldown + rotation bookkeeping.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from trading_platform.api import runtime as runtime_mod


class _OneThenRateLimitCollector:
    """Captures `per_sweep_budget` underlyings per sweep, then reports a
    rate-limit (exactly how a real cold-open budget exhaustion looks)."""

    def __init__(self) -> None:
        self.captured: dict[str, int] = {}
        self.budget = 0  # reset by the driver before each real sweep

    def capture(self, underlying: str) -> dict:
        if self.budget <= 0:
            return {"underlying": underlying, "rows": 0, "rate_limited": True}
        self.budget -= 1
        self.captured[underlying] = self.captured.get(underlying, 0) + 1
        return {"underlying": underlying, "rows": 10}


def _new_stub(collector):
    stub = SimpleNamespace(
        _chain_capture_skip_passes=0,
        _CHAIN_CAPTURE_COOLDOWN_PASSES=runtime_mod.TradingRuntime._CHAIN_CAPTURE_COOLDOWN_PASSES,
        options_chain_collector=collector,
    )
    tick = runtime_mod.TradingRuntime._run_chain_capture_tick.__get__(stub)
    return stub, tick


class ChainCaptureRotationTests(unittest.TestCase):
    def _run_loop(self, underlyings, passes, *, rotate, per_sweep_budget=1):
        """Faithful replica of _periodic_chain_capture_loop's cooldown +
        rotation bookkeeping (the only part not inside the tick), driving the
        REAL tick. `rotate=False` reproduces the old fixed-order behaviour."""
        coll = _OneThenRateLimitCollector()
        stub, tick = _new_stub(coll)
        rot = 0
        n = len(underlyings)
        for _ in range(passes):
            if stub._chain_capture_skip_passes > 0:
                stub._chain_capture_skip_passes -= 1
                continue
            start = (rot % n) if rotate else 0
            ordered = underlyings[start:] + underlyings[:start]
            rot += 1
            coll.budget = per_sweep_budget  # fresh per-sweep budget
            tick(ordered)
        return coll.captured

    def test_rotation_prevents_last_underlying_starvation(self):
        unders = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"]
        captured = self._run_loop(unders, passes=60, rotate=True, per_sweep_budget=1)
        for u in unders:
            self.assertGreaterEqual(
                captured.get(u, 0), 1,
                f"{u} was never captured — rotation failed to prevent starvation",
            )

    def test_fixed_order_starves_the_tail_regression_witness(self):
        """Without rotation, a one-success-per-sweep budget only ever captures
        the first underlying; everything behind the rate-limit point starves.
        This is the exact failure the rotation fixes."""
        unders = ["NIFTY", "BANKNIFTY", "FINNIFTY"]
        captured = self._run_loop(unders, passes=60, rotate=False, per_sweep_budget=1)
        self.assertGreaterEqual(captured.get("NIFTY", 0), 1)
        self.assertEqual(captured.get("FINNIFTY", 0), 0)
        self.assertEqual(captured.get("BANKNIFTY", 0), 0)

    def test_cooldown_is_still_respected(self):
        """A rate-limited sweep must still trigger the cooldown (the tick sets
        it; the loop consumes it), so capture does not hammer Angel."""
        unders = ["NIFTY", "BANKNIFTY", "FINNIFTY"]
        coll = _OneThenRateLimitCollector()
        stub, tick = _new_stub(coll)
        coll.budget = 0  # immediate rate-limit on the first underlying
        tick(list(unders))
        self.assertEqual(
            stub._chain_capture_skip_passes,
            runtime_mod.TradingRuntime._CHAIN_CAPTURE_COOLDOWN_PASSES,
        )


if __name__ == "__main__":
    unittest.main()
