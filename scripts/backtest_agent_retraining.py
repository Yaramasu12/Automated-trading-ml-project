"""DIR-BT-2 — Does the self-retraining loop create an edge?

This tests the exact idea: agents decide -> order resolves -> the REAL
ReflectionEngine scores each agent and retrains the council weights -> the next
decision uses the corrected weights. Walk-forward, causally honest (a trade's
outcome only moves weights for LATER decisions, never its own).

If "agents retrain and correct themselves into profit" is true, council
balanced accuracy must RISE over the stream and clear ~55% net of costs. If it
stays ~50%, retraining is reweighting among coin-flips — it cannot manufacture
signal that is not in the inputs.

Run:  .venv/Scripts/python.exe scripts/backtest_agent_retraining.py
"""
from __future__ import annotations

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (_ROOT, os.path.join(_ROOT, "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import backtest_directional_agents as bt   # reuse loaders + features
from trading_platform.neural.forecasting import MovingAverageForecaster
from trading_platform.orchestrator.reflection_engine import ReflectionEngine
from trading_platform.orchestrator.specialist_crew import SpecialistCrew
from trading_platform.orchestrator.state import OrchestratorState

H = 5                      # holding horizon (trading days)
COST = bt.UNDERLYING_ROUNDTRIP_COST


def balanced(buy_hits, buy_n, sell_hits, sell_n) -> float:
    parts = []
    if buy_n:
        parts.append(buy_hits / buy_n)
    if sell_n:
        parts.append(sell_hits / sell_n)
    return sum(parts) / len(parts) if parts else 0.0


def main() -> None:
    crew, fc = SpecialistCrew(), MovingAverageForecaster()
    engine = ReflectionEngine()          # one GLOBAL retraining brain, no DB

    # chronological-ish stream: all stocks (largest sample), each walked forward
    stocks = bt.discover_stocks(150)

    decisions = []   # (buy?, hit?, signed_ret) in stream order
    n_reflects = 0

    for sym in stocks:
        try:
            closes = bt.load_stock(sym)
        except Exception:                 # noqa: BLE001
            continue
        if len(closes) < bt.LOOKBACK + H + 5:
            continue
        last_i = len(closes) - 1 - H
        for i in range(bt.LOOKBACK, last_i + 1):
            w = closes[: i + 1]
            mom20 = w[-1] / w[-21] - 1 if w[-21] > 0 else 0.0
            mom5 = w[-1] / w[-6] - 1 if w[-6] > 0 else 0.0
            vol = bt.realized_vol(w)
            rsi = bt.rsi_14(w)
            pred = fc.predict(sym, [{"close": c} for c in w[-60:]])
            feats = {"momentum_20": mom20, "momentum_5": mom5,
                     "rsi_14": rsi, "realized_volatility": vol}

            state = OrchestratorState(
                underlying=sym, regime=bt.regime_of(mom20, vol), regime_confidence=0.6,
                news_sentiment=0.0, event_risk_active=False, rag_win_rate=0.5,
                market_features=feats,
                neural_direction_prob=pred.direction_probability,
                neural_uncertainty=pred.model_uncertainty,
                neural_tail_risk=0.0, neural_correlation_risk=0.0,
                drawdown_pct=0.0, daily_loss_pct=0.0, consecutive_losses=0,
                agent_weights=engine.get_weights(),      # <-- RETRAINED weights feed in
            )
            res = crew.deliberate(state)
            action = res.updates.get("crew_action", "HOLD")
            votes = res.updates.get("crew_votes", [])

            if action not in ("BUY", "SELL"):
                continue
            fwd = closes[i + H] / closes[i] - 1 if closes[i] > 0 else 0.0
            signed = fwd if action == "BUY" else -fwd
            decisions.append((action == "BUY", signed > 0, signed))

            # order resolved -> retrain the council on the outcome (affects LATER only)
            engine.reflect(
                trace_id=f"{sym}:{i}", underlying=sym, action_taken=action,
                pnl_pct=signed, crew_votes=votes, crew_consensus=res.updates.get("crew_consensus", 0.0),
                regime=state.regime, market_features=feats,
            )
            n_reflects += 1

    # ── learning curve: first quarter vs last quarter of the stream ──
    n = len(decisions)
    q = max(1, n // 4)

    def bucket(rows):
        bh = sum(1 for b, h, _ in rows if b and h)
        bn = sum(1 for b, _, _ in rows if b)
        sh = sum(1 for b, h, _ in rows if (not b) and h)
        sn = sum(1 for b, _, _ in rows if not b)
        hit = sum(1 for _, h, _ in rows if h) / len(rows)
        exp = sum(s for _, _, s in rows) / len(rows)
        return balanced(bh, bn, sh, sn), hit, exp

    print(f"\n{'#'*76}\n# DIR-BT-2  Self-retraining loop — can the council correct into an edge?\n"
          f"# {n:,} directional orders, {n_reflects:,} retrain updates, horizon={H}d\n{'#'*76}")

    for label, rows in (("FIRST quarter (weights ~fresh)", decisions[:q]),
                        ("LAST  quarter (fully retrained)", decisions[-q:]),
                        ("WHOLE stream", decisions)):
        ba, hit, exp = bucket(rows)
        print(f"\n  {label}  [{len(rows):,} orders]")
        print(f"    balanced accuracy : {ba:6.1%}   <-- 50% = no skill")
        print(f"    raw hit-rate      : {hit:6.1%}")
        print(f"    gross expectancy  : {exp:+7.3%}/order   "
              f"net(-{COST:.2%}) : {exp-COST:+7.3%}/order")

    print("\n  Final retrained agent weights (what the loop learned):")
    for name, wt in sorted(engine.get_weights().items(), key=lambda kv: -kv[1]):
        print(f"    {name:<24} {wt:.3f}")

    ba_last = bucket(decisions[-q:])[0]
    ba_first = bucket(decisions[:q])[0]
    print(f"\n  VERDICT: balanced accuracy moved {ba_first:.1%} -> {ba_last:.1%} after "
          f"{n_reflects:,} retrains.")
    print("  " + ("Retraining created a tradable edge." if ba_last >= 0.55
                  else "Retraining did NOT create an edge — it reweighted coin-flips."))


if __name__ == "__main__":
    main()
