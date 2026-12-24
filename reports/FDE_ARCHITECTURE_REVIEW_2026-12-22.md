# Forward-Deployed-Engineer Architecture & Design Review
### Automated Trading ML Platform — as of 2026-12-22 (HEAD `91adfb6`)

**Written for:** the platform owner/operator (you) and any engineer you bring in to work on it. Technical, blunt, prioritized.
**Scope:** whole system — architecture, data layer, execution/risk, persistence, reliability, test strategy, and the one question that matters: *can this earn the money?*
**Method:** read of the live code at HEAD (71.6k LOC Python across 26 packages), the Postgres + SQLite stores, the running containers, and the agent's own decision traces from the last live session. Claims below cite real files/lines and real live numbers, not assumptions.

---

## 0. The one-paragraph verdict

**This is not a broken platform. It is a well-engineered, unusually *honest* platform that has correctly concluded it has almost nothing to trade.** The architecture is sound and getting better (the Dec-14 data-layer and test-isolation commits are genuinely good work). The operational failures you have hit — "nothing trades", "data not coming", zero orders — have every time turned out to be either (a) an **honest no-edge market state**, or (b) an **operational fault** (expired Angel TOTP, candle rate-limits, feed-staleness mislabelling) — *never* a fundamental design defect. The gap between where you are and "earn the money" is **not closable by fixing code.** It is an **edge problem**: 7 years of data and months of disciplined research say the only validated edge here is worth ~3%/yr, and your 25–40%/yr target is not supported by the evidence. The most valuable things I can build make the platform *trustworthy and reliable* so it captures whatever edge exists — they do not manufacture edge, and I will not pretend otherwise.

---

## 1. Architecture as-built (what you actually have)

A mature, multi-layer autonomous trading system. 71,680 lines of Python, 26 packages, 137 test files (~640 tests), FastAPI backend + React/TS frontend, Dockerised with Postgres/TimescaleDB, Redis, MLflow, ClickHouse, Qdrant.

**The money path (the part that can lose real money):**
```
TradingAgent loop (agent/trading_agent.py, 1,314 LOC, async scan every 300s)
  → MasterOrchestrator.run() (orchestrator/, 1,283 LOC) — 9 advisory nodes
  → runtime.enqueue_order → RiskEngine final gate
  → manual-approval queue (if needed) → ExecutionScheduler → broker adapter
  → on_fill → ExitPlan persisted + ML feedback
Exit management (exit/) monitors marks vs persisted exit plans, emits square-offs.
```

**The honest-core design (your best asset):** safety lives *only* in deterministic gates — `RiskEngine`, `ProfitGuard`, `EventRiskGuard`, kill switch, daily-P&L breaker. The "AI" layers (LLM council, quantum portfolio, neural forecast) are **advisory and cannot block or force a trade**, and the startup `ai_capabilities` report says so truthfully (`llm_council: degraded_stub_fallback`, `neural_forecast: validated_model`, `news: real`). Models must *earn deployment* via walk-forward validation beating a noise threshold; a model that fails is not served. This is the single most important design decision in the codebase and it is correct — keep it.

**Execution modes** (`BACKTEST`/`PAPER`/`LIVE`) swap only the broker adapter; strategy, risk and exit logic are shared, so PAPER is a faithful rehearsal of LIVE. LIVE is gated behind 7 independent conditions + a typed confirmation phrase. Good.

**Recent direction (Dec-14 commits `856b633`, `91adfb6`) — credit where due.** These are not noise; they attack the right problems:
- A **shared, Redis-coordinated SmartAPI request budget** at the HTTP boundary (`data/angel_requests.py`) with per-category caps (candle/quote/order/login) — moves rate-limiting from per-process to *account-wide* across trading-api + scheduler. Fails open when Redis is down (`shared_redis() -> … | None`, every op wrapped in `except RedisError`).
- **Websocket-derived 1-min bars + fresh-quote path** (`data/market_stream_bars.py`, `data/angel_quotes.py`) — reduces dependence on the single rate-limited candle REST artery.
- **Durable market cache in Postgres** (`data/market_cache_store.py`: `broker_market_bar`, `broker_candle_coverage`, `broker_option_snapshot`).
- **Real test isolation** (`tests/__init__.py`) — redirects every persistence path to a temp dir and blanks creds/`DATABASE_URL` before the API singleton loads. This is the fix for the recurring "tests pollute the live DB" landmine, and it is implemented correctly (paths are read lazily at construction, so the reassignment takes effect).

---

## 2. The money question — the honest answer (read this twice)

Your goal is to earn money, and the platform's own evidence is unambiguous. I am giving you the numbers, not an opinion.

**2.1 The only validated edge is small.** NIFTY short-volatility (defined-risk iron condor / long-vol by VRP regime) clears real gates — DSR 0.9997, PBO 0.10 on a 7-year backtest — but the realised edge is **~3–3.5%/yr**, and **only NIFTY passes**; BANKNIFTY and FINNIFTY *lost* money historically (−8.2k, −50.7k attribution). Everything else you've tested has been honestly rejected: trend-following (PBO 0.57), cross-sectional factors (no alpha + a 2.5× survivorship trap), directional momentum (coin-flip, OOS AUC 0.52), the full 19-strategy catalog, and long straddle/strangle (58–100% drawdown).

**2.2 The market is confirming it live, right now.** From the agent's own trace, last live session (2026-12-18 15:07 IST):

| Index | VRP | Decision | Why |
|---|---|---|---|
| NIFTY | 1.24 | no trade | sell-vol needs VRP ≥ 2.0; buy-vol needs ≤ 0.0 → neutral |
| SENSEX | 1.13 | no trade | neutral |
| BANKNIFTY / FINNIFTY | — | — | position already open |

VRP ~1.1–1.24 is the dead zone: implied vol is neither rich enough to sell nor cheap enough to buy. **The engine standing aside is correct.** There is simply no edge to harvest this week.

**2.3 The 25–40%/yr target is not supported by the data.** Backtests: even at a reckless 50% risk-per-trade, CAGR tops out ~27% with a **69% drawdown**; bootstrap peaks ~33%; hitting the target needs a Sharpe ~1 that no strategy here achieves. Context: a Nifty index fund returns ~12%/yr for zero effort; a PutWrite benchmark ~9%/yr; SEBI reports **88–91% of F&O retail traders lose money.**

**2.4 What this means.** More code does not create alpha. The three honest levers are: (A) accept and reliably capture the small real edge, (B) fund genuine new-edge research knowing the base rate of success is low, or (C) re-benchmark the goal against an index fund. Anything that *looks* like it beats this — a shiny backtest, a "fixed" strategy that suddenly prints money — is almost certainly the fake-edge failure mode this codebase was explicitly built to prevent. Treat such results as bugs until proven otherwise.

---

## 3. Findings register (severity-ranked)

| # | Severity | Area | Finding | Status / Fix |
|---|---|---|---|---|
| F1 | ~~High~~ → **Resolved (verify)** | Data integrity | Test suite wrote into the **live** `data/trading.db` (phantom exit plans; prior feature-store corruption) | `tests/__init__.py` now isolates persistence. Verify under `unittest discover` and keep a guard test. `active_exit_plans` is now clean (0 rows). |
| F2 | **High** | Reliability | **Angel TOTP is a silent single point of failure.** AB1050 has halted *all* trading twice (Dec 6, Dec 14); the pipeline fails closed on no real data and nobody is paged — you discover it days later. | Add health→alert (the `broker_auth.ok=false` + `consecutive_auth_failures` signal already exists); a documented runbook; serialise login windows (partly done in `auth_health.unique_totp`). |
| F3 | **High** | Trust | **CI is chronically red** (shared-SQLite/singleton pollution under `unittest discover`); you cannot tell a real regression from noise. | The F1 isolation fix is the lever — confirm `discover` is deterministically green, then treat red as a real stop. |
| F4 | **Medium** | New surface | The +1,240-line Dec-14 data layer (Redis budget, stream bars, Postgres cache) is **good direction but recent and lightly proven in production.** New hard-ish dependency on Redis (fails open — good). | Targeted correctness review: stream-bar vs real-candle accuracy, `broker_candle_coverage` range math, Redis-down fallback path, quote-staleness bounds. Load/soak over a cold market open. |
| F5 | **Medium** | Tech debt | **`runtime.py` is a 6,282-line god-object** (doubled from the "~3k, being decomposed" note). Hard to test or change safely; most incidents touch it. | Continue extraction into `api/*_service.py`; move the money path behind a thin, unit-testable façade. |
| F6 | **Medium** | Reporting | **Post-recap reporting split:** `daily_pnl.ending_equity` lagged the ₹3M deposit (~₹975k vs ₹2.93M portfolio), and two realised-P&L trackers disagree (−₹18.8k vs −₹28.7k). | Reconcile the trackers to one source; backfill/annotate the recap as a capital event (not P&L). Verify `856b633` ("dashboard reporting") closed this. |
| F7 | **Medium** | Ops trap | **Persistence split-brain**: money ledger in Postgres, but `risk_events`/`decision_traces`/`active_exit_plans`/OMS in SQLite regardless of `DATABASE_URL`. Easy to audit the wrong store. | Document the boundary (done in CLAUDE.md); plan to consolidate ops tables into Postgres — `market_cache_store` already shows the path. |
| F8 | **Low–Med** | Supply chain | 18 Dependabot alerts (3 high) on the default branch. | Triage + bump; add to CI. |
| F9 | **Low (keep honest)** | Design integrity | Advisory "AI" (council stub, quantum fallback) is correctly non-blocking and truthfully reported today. | This is a *discipline*, not a one-time fix — every new component must keep the DEGRADED/ADVISORY report truthful. |

**Not findings (verified healthy):** Angel auth (233 successes, 0 failures), kill switch off, risk limits intact, PAPER mode, event-risk clear, scheduler running, neural model validated-and-serving, exit-plan table clean, no clock skew.

---

## 4. Design recommendations

1. **Make reliability observable.** The platform already *computes* the right health signals (`broker_auth`, `operational_status`, `swallowed_by_component`, feed staleness); it just doesn't *page* you. One alerting path (email/Telegram/webhook on `broker_auth.ok=false`, kill-switch trip, feed stale during market hours, agent `enqueued_total` flat for N sessions while edge exists) converts every past multi-day outage into a 5-minute fix.
2. **Finish the `runtime.py` decomposition** behind a money-path façade so the critical ~500 lines are unit-testable in isolation, independent of the 6k-line singleton.
3. **Promote data-integrity to an invariant with a test.** You've been bitten 3× by tests/synthetic data touching live stores. Keep the `tests/__init__.py` guard, and add a CI assertion that no test process can open the real `data/` or `DATABASE_URL`.
4. **Consolidate persistence** gradually onto Postgres (ops tables last), so "audit the live P&L" is one query against one store.
5. **Treat the new data layer as production infra**: a soak test across a cold 09:15 open proving stream-bars + Redis budget keep you under Angel's caps *and* serve real quotes, with an explicit Redis-down drill.

---

## 5. Roadmap to money (honest, three tracks)

**Track A — Reliability & trust (2–4 days, high certainty, no alpha).** Verify F1/F3 (CI green under discover), ship F2 alerting + runbook, review F4, reconcile F6. Outcome: a platform you can *trust* and leave running unattended. Prerequisite for any live trading.

**Track B — Genuine edge research (open-ended, low base rate, the only real upside).** Use the existing `research/hypothesis_harness.py` + LLM research loop (holdout + attempt-counting guard against false positives). Hunt where you *haven't* looked: intraday/microstructure, options **term-structure and dispersion** (you now capture per-index chains), event-vol, cross-asset. Be disciplined: most hypotheses will fail the gates — that is the system working, not failing. A single uncorrelated Sharpe-~0.8 sleeve would change the economics more than any amount of refactoring.

**Track C — Deploy the edge you *have* (1–2 days + live discipline).** Run NIFTY short-vol forward with strict risk caps and monitoring, compound its honest ~3–9%/yr, and let the canaries keep proving the plumbing. Modest, real, and it *starts the clock* on a live track record instead of another month of paper.

**The uncomfortable reframe:** if, after Track B, no second edge appears, the rational move is to benchmark against a Nifty index fund (~12%/yr) and run this platform as a **research lab + execution engine for the small edge**, not as a 40%/yr money machine. That is not failure — it is the 9–11% of F&O participants who don't lose.

---

## 6. Prioritized action plan

| Order | Action | Track | Effort | Earns money? |
|---|---|---|---|---|
| 1 | Verify test isolation makes `unittest discover` deterministically green; lock it with a guard | A | S | No (enables trust) |
| 2 | Broker-auth + feed + kill-switch **alerting** and a one-page runbook | A | S | No (prevents silent outages) |
| 3 | Correctness review of the Dec-14 data layer (Redis-down, stream-bar accuracy, coverage math) | A | M | No |
| 4 | Reconcile P&L/equity reporting (F6) to one source | A | S | No (truthful numbers) |
| 5 | Decide: deploy NIFTY short-vol forward (Track C) **or** start an edge-research sprint (Track B) | B/C | — | **This is the money fork** |
| 6 | `runtime.py` decomposition behind a money-path façade | A | L | No (safety/velocity) |
| 7 | Dependabot triage | A | S | No |

---

## 7. Bottom line

You have built something most retail quants never do: an honest system that refuses to lie to you about edge. Don't let frustration push it into the fake-edge trap it was designed to avoid. **Harden it (Track A) so it's trustworthy, decide the money fork (Track B vs C) with eyes open, and hold the line on the honesty discipline.** The code is not what's standing between you and money — the absence of a large validated edge is, and that is a market fact, not a bug you can patch.

*If you want, I'll execute Track A top-to-bottom next — it's the highest-certainty value and the prerequisite for trusting a live run.*
