"""DIR-BT-1 — Directional agent backtest.

Runs the REAL SpecialistCrew (the 6-role "agent" council) and the REAL
MovingAverageForecaster over point-in-time daily history, and measures whether
their up(CE)/down(PE) calls actually predict the forward move. This is the
missing measurement: the agents have never been scored on historical accuracy
because the directional path is suppressed in the live loop.

RECONSTRUCTED POINT-IN-TIME FROM PRICE (no lookahead):
    momentum_5, momentum_20, rsi_14, realized_volatility, a price-derived
    regime, and the moving-average neural direction probability.

HELD NEUTRAL (cannot be rebuilt from history, and disclosed as such):
    news_sentiment=0, event_risk=False, rag_win_rate=0.5, portfolio stress=0.
    So this scores the TECHNICAL prediction core of the agents — the part that
    is honestly backtestable. The news/RAG/portfolio-adaptive contributions are
    out of scope and would need a point-in-time news+trade archive to test.

HONESTY CONTROLS:
    * base rate (P(up)) and a "balanced accuracy" (avg of up-call and down-call
      precision) are reported alongside raw hit-rate, so a trending market
      cannot make a long-biased council look skilful.
    * net-of-cost directional expectancy on the UNDERLYING is reported as an
      UPPER BOUND — a real CE/PE trade pays theta + option spread on top, so the
      options P&L is strictly worse than these numbers.

Usage:
    .venv/Scripts/python.exe scripts/backtest_directional_agents.py
    .venv/Scripts/python.exe scripts/backtest_directional_agents.py --max-stocks 60
"""
from __future__ import annotations

import argparse
import math
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime

# repo root on path (script lives in scripts/) — this is first-party code.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from trading_platform.neural.forecasting import MovingAverageForecaster
from trading_platform.orchestrator.specialist_crew import SpecialistCrew
from trading_platform.orchestrator.state import OrchestratorState

HIST_DIR = os.path.join(_ROOT, "data", "historical")
NSE_DB = os.path.join(_ROOT, "data", "phase4_nse.db")
HORIZONS = (1, 5, 10)          # trading-day forward horizons to score
LOOKBACK = 25                  # bars of history required before the first call
UNDERLYING_ROUNDTRIP_COST = 0.0015   # 15 bps proxy; options cost is far higher
INDICES = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")


# ── data loading ────────────────────────────────────────────────────────────
def load_stock(symbol: str) -> list[float]:
    """Daily closes from data/historical/<SYM>__ONE_DAY.csv (ascending)."""
    path = os.path.join(HIST_DIR, f"{symbol}__ONE_DAY.csv")
    closes: list[float] = []
    with open(path, newline="", encoding="utf-8") as fh:
        header = fh.readline().strip().split(",")
        ci = header.index("close")
        for line in fh:
            parts = line.rstrip("\n").split(",")
            if len(parts) <= ci:
                continue
            try:
                closes.append(float(parts[ci]))
            except ValueError:
                continue
    return closes


def load_index_nearmonth(symbol: str) -> list[float]:
    """Continuous near-month futures close per date (highest OI contract),
    a clean directional proxy for the index spot (no spot in this DB)."""
    con = sqlite3.connect(NSE_DB)
    cur = con.cursor()
    rows = cur.execute(
        """
        SELECT e.trade_date, e.close, COALESCE(e.oi,0) oi, COALESCE(e.volume,0) vol
        FROM eod_ohlcv e JOIN instrument_master im ON e.instrument_id = im.instrument_id
        WHERE im.tckr_symbol = ? AND im.instrument_type = 'FUT'
        ORDER BY e.trade_date
        """,
        (symbol,),
    ).fetchall()
    con.close()
    best: dict[str, tuple[float, float]] = {}   # date -> (rank, close)
    for trade_date, close, oi, vol in rows:
        if close is None or close <= 0:
            continue
        rank = (oi, vol)
        if trade_date not in best or rank > best[trade_date][0]:
            best[trade_date] = (rank, float(close))
    return [best[d][1] for d in sorted(best)]


def discover_stocks(limit: int | None) -> list[str]:
    names: list[str] = []
    for fn in sorted(os.listdir(HIST_DIR)):
        if fn.endswith("__ONE_DAY.csv"):          # base series only, not _deep/_pipeline
            names.append(fn[: -len("__ONE_DAY.csv")])
    return names if limit is None else names[:limit]


# ── point-in-time features ────────────────────────────────────────────────────
def rsi_14(closes: list[float]) -> float:
    if len(closes) < 15:
        return 50.0
    gains = losses = 0.0
    for i in range(len(closes) - 14, len(closes)):
        ch = closes[i] - closes[i - 1]
        gains += max(ch, 0.0)
        losses += max(-ch, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / 14) / (losses / 14)
    return 100.0 - 100.0 / (1.0 + rs)


def realized_vol(closes: list[float]) -> float:
    rets = [
        (closes[i] - closes[i - 1]) / closes[i - 1]
        for i in range(max(1, len(closes) - 20), len(closes))
        if closes[i - 1] > 0
    ]
    if len(rets) < 2:
        return 0.20
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    return sd * math.sqrt(252)


def regime_of(mom20: float, vol: float) -> str:
    if vol > 0.45:
        return "HIGH_VOLATILITY"
    if mom20 > 0.03:
        return "TRENDING_UP"
    if mom20 < -0.03:
        return "TRENDING_DOWN"
    return "NEUTRAL"


# ── accumulator ────────────────────────────────────────────────────────────────
@dataclass
class Tally:
    n_eval: int = 0                              # days scored (per horizon)
    up_moves: int = 0                            # forward move > 0 (base rate)
    dir_calls: int = 0                           # non-HOLD directional calls
    dir_hits: int = 0                            # correct directional calls
    buy_calls: int = 0
    buy_hits: int = 0                            # BUY and fwd > 0
    sell_calls: int = 0
    sell_hits: int = 0                           # SELL and fwd < 0
    signed_ret_sum: float = 0.0                  # gross signed forward return

    def add(self, action: str, fwd: float) -> None:
        self.n_eval += 1
        if fwd > 0:
            self.up_moves += 1
        if action == "BUY":
            self.dir_calls += 1
            self.buy_calls += 1
            self.signed_ret_sum += fwd
            if fwd > 0:
                self.dir_hits += 1
                self.buy_hits += 1
        elif action == "SELL":
            self.dir_calls += 1
            self.sell_calls += 1
            self.signed_ret_sum += -fwd
            if fwd < 0:
                self.dir_hits += 1
                self.sell_hits += 1

    @property
    def base_rate_up(self) -> float:
        return self.up_moves / self.n_eval if self.n_eval else 0.0

    @property
    def coverage(self) -> float:
        return self.dir_calls / self.n_eval if self.n_eval else 0.0

    @property
    def hit_rate(self) -> float:
        return self.dir_hits / self.dir_calls if self.dir_calls else 0.0

    @property
    def balanced_acc(self) -> float:
        """Average of up-call precision and down-call precision. Immune to
        market drift: 0.50 means no directional skill regardless of base rate."""
        parts = []
        if self.buy_calls:
            parts.append(self.buy_hits / self.buy_calls)
        if self.sell_calls:
            parts.append(self.sell_hits / self.sell_calls)
        return sum(parts) / len(parts) if parts else 0.0

    @property
    def gross_exp(self) -> float:
        return self.signed_ret_sum / self.dir_calls if self.dir_calls else 0.0

    @property
    def net_exp(self) -> float:
        return self.gross_exp - UNDERLYING_ROUNDTRIP_COST if self.dir_calls else 0.0

    def ci95(self) -> float:
        n, p = self.dir_calls, self.hit_rate
        return 1.96 * math.sqrt(p * (1 - p) / n) if n else 0.0


# ── core evaluation ─────────────────────────────────────────────────────────────
def evaluate_series(symbol: str, closes: list[float], crew: SpecialistCrew,
                    fc: MovingAverageForecaster,
                    crew_tally: dict[int, Tally],
                    agent_tally: dict[int, dict[str, Tally]]) -> int:
    """Walk the series once; score the council and each agent at each horizon."""
    n = len(closes)
    last_i = n - 1 - max(HORIZONS)
    scored = 0
    for i in range(LOOKBACK, last_i + 1):
        window = closes[: i + 1]
        mom20 = window[-1] / window[-21] - 1 if window[-21] > 0 else 0.0
        mom5 = window[-1] / window[-6] - 1 if window[-6] > 0 else 0.0
        vol = realized_vol(window)
        rsi = rsi_14(window)
        pred = fc.predict(symbol, [{"close": c} for c in window[-60:]])

        state = OrchestratorState(
            underlying=symbol,
            regime=regime_of(mom20, vol),
            regime_confidence=0.6,
            news_sentiment=0.0,                 # NEUTRAL: no historical news
            event_risk_active=False,
            rag_win_rate=0.5,                   # NEUTRAL: no evolving memory
            market_features={
                "momentum_20": mom20, "momentum_5": mom5,
                "rsi_14": rsi, "realized_volatility": vol,
            },
            neural_direction_prob=pred.direction_probability,
            neural_uncertainty=pred.model_uncertainty,
            neural_tail_risk=0.0,
            neural_correlation_risk=0.0,
            drawdown_pct=0.0, daily_loss_pct=0.0, consecutive_losses=0,
            agent_weights={},                   # no reflection learning yet
        )
        res = crew.deliberate(state)
        crew_action = res.updates.get("crew_action", "HOLD")
        votes = res.updates.get("crew_votes", [])

        for h in HORIZONS:
            fwd = closes[i + h] / closes[i] - 1 if closes[i] > 0 else 0.0
            crew_tally[h].add(crew_action, fwd)
            for v in votes:
                agent_tally[h].setdefault(v.agent_name, Tally()).add(v.action, fwd)
        scored += 1
    return scored


# ── reporting ───────────────────────────────────────────────────────────────────
def verdict(t: Tally) -> str:
    ba = t.balanced_acc
    if t.dir_calls < 100:
        return "INSUFFICIENT SAMPLE"
    if ba >= 0.55 and t.net_exp > 0:
        return "EDGE — investigate further"
    if ba >= 0.525:
        return "MARGINAL — likely not tradable after real option costs"
    return "NO DIRECTIONAL EDGE"


def print_group(title: str, crew_tally: dict[int, Tally],
                agent_tally: dict[int, dict[str, Tally]]) -> None:
    print(f"\n{'='*78}\n{title}\n{'='*78}")
    for h in HORIZONS:
        t = crew_tally[h]
        if not t.n_eval:
            continue
        print(f"\n  Horizon = {h} trading day(s)   [{t.n_eval:,} days scored]")
        print(f"    base rate P(up)          : {t.base_rate_up:6.1%}   "
              f"(always-UP would hit this)")
        print(f"    council coverage (traded): {t.coverage:6.1%}   "
              f"({t.dir_calls:,} directional calls, rest HOLD)")
        print(f"    council hit-rate         : {t.hit_rate:6.1%}  +/-{t.ci95():.1%}")
        print(f"    balanced accuracy        : {t.balanced_acc:6.1%}   "
              f"<-- 50% = no skill, drift-immune")
        print(f"      up-calls  {t.buy_hits:>6,}/{t.buy_calls:<6,} "
              f"({(t.buy_hits/t.buy_calls if t.buy_calls else 0):.1%})   "
              f"down-calls {t.sell_hits:>6,}/{t.sell_calls:<6,} "
              f"({(t.sell_hits/t.sell_calls if t.sell_calls else 0):.1%})")
        print(f"    gross dir. expectancy    : {t.gross_exp:+7.3%} per trade")
        print(f"    net (underlying, -15bps) : {t.net_exp:+7.3%} per trade   "
              f"(UPPER BOUND; CE/PE pays theta+spread on top)")
        print(f"    VERDICT                  : {verdict(t)}")
    # per-agent at the 5-day horizon
    h = 5 if 5 in HORIZONS else HORIZONS[0]
    print(f"\n  Per-agent accuracy @ {h}d (balanced / hit-rate / coverage):")
    for name in sorted(agent_tally[h]):
        a = agent_tally[h][name]
        if a.dir_calls == 0:
            print(f"    {name:<24} (no directional calls — HOLD/REDUCE only)")
            continue
        print(f"    {name:<24} bal={a.balanced_acc:5.1%}  hit={a.hit_rate:5.1%}  "
              f"cov={a.coverage:5.1%}  (n={a.dir_calls:,})")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-stocks", type=int, default=120)
    ap.add_argument("--indices-only", action="store_true")
    args = ap.parse_args()

    crew, fc = SpecialistCrew(), MovingAverageForecaster()
    t0 = datetime.now()

    # fresh tallies per universe
    def tallies():
        return {h: Tally() for h in HORIZONS}, {h: {} for h in HORIZONS}

    idx_crew, idx_agent = tallies()
    stk_crew, stk_agent = tallies()
    per_index: dict[str, tuple] = {}

    print("Loading & scoring INDICES (near-month futures proxy)...")
    for sym in INDICES:
        try:
            closes = load_index_nearmonth(sym)
        except Exception as exc:                       # noqa: BLE001
            print(f"  {sym}: load failed ({exc})"); continue
        if len(closes) < LOOKBACK + max(HORIZONS) + 5:
            print(f"  {sym}: only {len(closes)} bars — skipped"); continue
        ic, ia = tallies()
        scored = evaluate_series(sym, closes, crew, fc, ic, ia)
        # fold into index aggregate
        for h in HORIZONS:
            _merge(idx_crew[h], ic[h])
            for nm, tl in ia[h].items():
                _merge(idx_agent[h].setdefault(nm, Tally()), tl)
        per_index[sym] = (ic, ia, len(closes), scored)
        print(f"  {sym}: {len(closes):,} bars, {scored:,} days scored")

    if not args.indices_only:
        stocks = discover_stocks(args.max_stocks)
        print(f"\nLoading & scoring {len(stocks)} STOCKS...")
        done = 0
        for sym in stocks:
            try:
                closes = load_stock(sym)
            except Exception:                           # noqa: BLE001
                continue
            if len(closes) < LOOKBACK + max(HORIZONS) + 5:
                continue
            evaluate_series(sym, closes, crew, fc, stk_crew, stk_agent)
            done += 1
            if done % 25 == 0:
                print(f"  ...{done} stocks scored")
        print(f"  {done} stocks scored")

    # ── report ──
    print(f"\n\n{'#'*78}\n# DIRECTIONAL AGENT BACKTEST — did the council predict direction?\n"
          f"# news/RAG/portfolio held NEUTRAL (not reconstructable); technical core only\n{'#'*78}")
    for sym, (ic, ia, nbars, scored) in per_index.items():
        print_group(f"INDEX: {sym}", ic, ia)
    print_group("ALL INDICES (aggregate)", idx_crew, idx_agent)
    if not args.indices_only:
        print_group(f"ALL STOCKS (aggregate)", stk_crew, stk_agent)

    print(f"\nDone in {(datetime.now()-t0).total_seconds():.1f}s. "
          f"Cost proxy = {UNDERLYING_ROUNDTRIP_COST:.2%} round-trip on the underlying; "
          f"a CE/PE options trade is strictly worse.")


def _merge(dst: Tally, src: Tally) -> None:
    dst.n_eval += src.n_eval; dst.up_moves += src.up_moves
    dst.dir_calls += src.dir_calls; dst.dir_hits += src.dir_hits
    dst.buy_calls += src.buy_calls; dst.buy_hits += src.buy_hits
    dst.sell_calls += src.sell_calls; dst.sell_hits += src.sell_hits
    dst.signed_ret_sum += src.signed_ret_sum


if __name__ == "__main__":
    main()
