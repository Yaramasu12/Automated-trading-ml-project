#!/usr/bin/env python3
"""Regime-gated LONG-vol validation (2026-11-13).

The 2026-09-08 long-vol test (scripts/validate_longvol_structures.py) entered
long straddles/strangles UNCONDITIONALLY (min_vrp=0, every eligible day) and
FAILED — it bled premium in the calm, rich-premium regimes that dominate the
sample. That never tested the real hypothesis.

This tests the MIRROR of the validated short-vol edge: short-vol SELLS vol only
when VRP is RICH (IV >> realized); the long-vol edge should BUY vol only when
VRP is CHEAP/NEGATIVE (IV < realized) — exactly the regime of Nov 2026. So here
a long straddle/strangle is entered ONLY on days where VRP = ATM-IV30 - realized20
<= theta (a negative/low ceiling), via the backtester's entry_filter. The
strategy's own min_vrp floor is set to -inf so it never blocks a cheap-VRP day;
the cheap-VRP CEILING is the whole edge.

Run through the SAME DSR/PBO/CPCV/Monte-Carlo/cost gates (evaluate_short_vol_gates)
that validated short-vol, jointly deflated over the full honest sweep. A PASS is
paper evidence (own-chain modeled IV, same LIMITATIONS as short_vol_backtest.py),
never auto-promoted.

    python scripts/validate_longvol_regime.py                 # default indices
    python scripts/validate_longvol_regime.py --only NIFTY
"""
from __future__ import annotations

import argparse
import math
import statistics
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
for p in (str(REPO), str(REPO / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import validate_index_strategies as v  # load_bars, SPECS, HIST, WING_PCT, TRADING_DAYS
from trading_platform.backtesting.short_vol_backtest import (  # noqa: E402
    ShortVolBacktester, ShortVolStrategy, evaluate_short_vol_gates,
)

TRADING_DAYS = 252
# Honest, genuinely-distinct sweep (NO degenerate padding): long_straddle is
# always ATM so sd does not change it -> straddle varies only (hold x theta);
# strangle's sd sets the OTM distance -> (hold x sd x theta). Union is the real
# search space the DSR deflates over.
HOLDS = (3, 5, 7, 10, 15, 20)
SDS = (0.75, 1.0, 1.25, 1.5)
THETAS = (0.0, -2.0, -4.0)   # enter only when VRP <= theta (cheap/negative vol)
DEFAULT_INDICES = ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX")


def realized_vol_by_day(bars, window: int = 20) -> dict:
    """Trailing annualised realised vol (%) per day — same basis as ATM-IV30."""
    out: dict = {}
    closes = [b.close for b in bars]
    days = [b.day for b in bars]
    for i in range(len(bars)):
        if i < window:
            continue
        rets = [math.log(closes[j] / closes[j - 1]) for j in range(i - window + 1, i + 1)
                if closes[j - 1] > 0 and closes[j] > 0]
        if len(rets) < window // 2:
            continue
        out[days[i]] = statistics.pstdev(rets) * math.sqrt(TRADING_DAYS) * 100.0
    return out


class CheapVrpFilter:
    """entry_filter: True only when VRP(day) <= theta. Top-level (picklable)."""
    def __init__(self, vrp_by_day: dict, theta: float):
        self.vrp_by_day = vrp_by_day
        self.theta = theta
    def __call__(self, day) -> bool:
        vrp = self.vrp_by_day.get(day)
        return vrp is not None and vrp <= self.theta


def _run(idx, bars, iv, structure, hold, sd, theta, vrp_by_day):
    spec = v.SPECS[idx]
    # min_vrp=-1e9 → the strategy's richness FLOOR never blocks; the CheapVrpFilter
    # is the sole regime gate (cheap-VRP ceiling). kelly/risk mirror short-vol.
    strat = ShortVolStrategy(sd=sd, min_vrp=-1e9, kelly_fraction=0.30, risk_budget=0.05)
    bt = ShortVolBacktester(underlying=idx, hold_days=hold, structure=structure,
                            spread_points=spec["spread"], strategy=strat, wing_pct=v.WING_PCT,
                            skew_per_10pct=0.25, entry_filter=CheapVrpFilter(vrp_by_day, theta))
    bt.lot_size, bt.strike_step = spec["lot"], spec["step"]
    res = bt.run(bars, iv)
    res.params.update({"structure": structure, "hold_days": hold, "sd": sd, "theta": theta})
    return res


def build_grid(idx, bars, iv, vrp_by_day):
    """Genuinely-distinct variants: straddle over (hold x theta); strangle over
    (hold x sd x theta)."""
    jobs = []
    for h in HOLDS:
        for th in THETAS:
            jobs.append((idx, bars, iv, "long_straddle", h, 1.0, th, vrp_by_day))
            for sd in SDS:
                jobs.append((idx, bars, iv, "strangle", h, sd, th, vrp_by_day))
    return jobs


def _entry_count(res) -> int:
    return len(getattr(res, "trades", []) or [])


def main() -> int:
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    log = logging.getLogger("longvol_regime")
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    indices = tuple(args.only) if args.only else DEFAULT_INDICES

    from trading_platform.data.market_store import MarketDataStore
    store = MarketDataStore()

    any_pass = False
    for idx in indices:
        bars = v.load_bars(idx)
        iv = store.iv30(idx)
        if not iv:
            iv = v.load_iv(v.HIST / f"{idx}__IV30_deep.csv")
        bars = [b for b in bars if b.day in iv]
        if len(bars) < 200:
            log.info("\n## %s: only %d usable bars — skipping", idx, len(bars)); continue
        vrp_by_day = {}
        rv = realized_vol_by_day(bars)
        for b in bars:
            if b.day in iv and b.day in rv:
                vrp_by_day[b.day] = iv[b.day] - rv[b.day]
        cheap_days = sum(1 for x in vrp_by_day.values() if x <= 0.0)
        log.info("\n## %s long-vol regime test | %d bars | %d days with VRP<=0 (cheap) of %d",
                 idx, len(bars), cheap_days, len(vrp_by_day))

        jobs = build_grid(idx, bars, iv, vrp_by_day)
        results = [_run(*j) for j in jobs]
        # keep only variants that actually traded enough to evaluate
        usable = [r for r in results if _entry_count(r) >= 5]
        log.info("  %d variants, %d with >=5 entries (cheap-VRP gate is selective)",
                 len(results), len(usable))
        if len(usable) < 2:
            log.info("  too few trading variants to deflate — no edge to test"); continue

        best = max(usable, key=lambda r: v.stats(r, 5)["sharpe"])
        res_eval = evaluate_short_vol_gates(usable, strategy_id=f"longvol_{idx.lower()}",
                                            backtest_id=f"longvol-regime-{idx}")
        bp = best.params
        s = v.stats(best, 5)   # cagr/mdd already in %
        log.info("  best: %s hold=%s sd=%s theta=%s -> CAGR %.2f%% maxDD %.1f%% Sharpe %.2f (%d trades, win %.0f%%)",
                 bp.get("structure"), bp.get("hold_days"), bp.get("sd"), bp.get("theta"),
                 s["cagr"], s["mdd"], s["sharpe"], _entry_count(best), s["win"])
        passed = True
        for g in (res_eval.dsr, res_eval.pbo, res_eval.cpcv, res_eval.monte_carlo, res_eval.cost_model):
            if g is not None:
                log.info("    %-16s %-5s %s", g.gate_name, g.result.value, g.message)
                passed = passed and (g.result.value == "pass")
        log.info("  => %s ALL GATES PASSED: %s", idx, res_eval.all_passed)
        any_pass = any_pass or res_eval.all_passed

    log.info("\nVERDICT: %s", "a regime-gated long-vol edge PASSED — worth building"
             if any_pass else "no regime-gated long-vol edge passed the gates on any index")
    return 0 if any_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
