# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Automated trading platform for Indian markets (NSE/BSE equities, futures, options) via Angel One SmartAPI. Python 3.12 / FastAPI backend, React + TypeScript + Vite frontend. The platform normally runs in PAPER mode; LIVE trading is heavily gated (see Safety invariants).

## Commands

```bash
# Install (use the lock for reproducibility)
pip install -r requirements.txt -c constraints.lock

# Backend tests (pytest wrapper over unittest-style tests; ~640 tests, ~1-6 min)
python -m pytest tests/ -q
python -m pytest tests/test_runtime.py -q                 # one file
python -m pytest tests/ -q -k "kill_switch"               # by keyword
python -m unittest discover -s tests                      # exact CI invocation

# Run the API (port 8000)
uvicorn trading_platform.api.app:app --reload

# Frontend (in hft_frontend/; dev server on port 3000, proxies /api and /ws to :8000)
npm run dev
npm test              # vitest
npm run build         # tsc --noEmit && vite build — run this to typecheck

# Demo backtest (synthetic data, no credentials needed)
python3 scripts/run_backtest.py

# Train the return forecaster on real Angel One candles (needs .env credentials)
python scripts/train_return_forecaster.py --sweep --save
```

CI (`.github/workflows/ci.yml`) runs backend tests with `API_AUTH_REQUIRED=false`, `AUTO_START_AGENT=false`, `AUTO_START_LIVE_FEED=false`, and all `ENABLE_*_LAB` flags false. All config comes from env vars parsed in `trading_platform/config.py` (`Settings` dataclass); real credentials live in `.env` (gitignored), never in code.

## Architecture

**Composition root:** `trading_platform/api/runtime.py` — `TradingRuntime` (~3k lines) constructs and wires every subsystem. It is being incrementally decomposed into `api/*_service.py` (options, policy, quantum lab, live feed, db queries, …). When extracting more services, note that `instrument_master` is **replaced** on instrument refresh, so `_rebuild_market_engines` reconstructs dependent services; `execution_mode` / `live_armed` change without a rebuild, so services read them through injected callables.

**Decision flow (the money path):**
```
TradingAgent loop (agent/trading_agent.py, async scan cycle)
  → MasterOrchestrator.run() (orchestrator/master_orchestrator.py)
      9 nodes in order: market_intelligence → specialist_crew → neural_forecast
      → quantum_portfolio → risk_critic → profit_guard → consensus_fusion
      → goal_governor → execution_plan
      (heavy nodes run via asyncio.to_thread; failures degrade, not abort)
  → runtime.enqueue_order → final execution gate (RiskEngine re-check)
  → manual approval queue (if required) → ExecutionScheduler → broker adapter
  → on_fill: exit plan persisted to SQLite, ML feedback (meta-labeler, RAG
    reflection, champion/challenger) recorded
```
Exit management is separate: `exit/` monitors marks against persisted exit plans (restored from DB on restart) and emits square-offs. Execution mode (`BACKTEST`/`PAPER`/`LIVE`) only swaps the broker adapter — strategy, risk, and exit logic are shared.

**Two similarly-named packages:** `agent/` is the autonomous trading loop + IST market-hours logic (`now_ist()` — always use this, never naive `datetime.now()`); `agents/` is the AI-council layer (specialists, supervisor, voting, model gateway).

**Frontend:** single Zustand store (`src/store.ts`), typed API client (`src/api.ts`, all paths relative to `/api` which Vite/nginx rewrites to the backend), WebSocket hook (`src/ws.ts`) feeding the store from `/ws/dashboard` snapshots. Backend route ↔ frontend contract is tested in `tests/test_frontend_backend_contract.py`.

## Honesty discipline (the project's core rule)

This codebase repeatedly suffered from fake edge and inert components presented as intelligence. Maintain these properties:

- **Models must earn deployment.** `neural/return_forecaster.py` only activates after walk-forward validation beats a statistical noise threshold (`0.5 + max(0.02, 2·SE_null)` AUC). `RegimeClassifier.train()` refuses rule-based labels. A model that fails validation must not be saved, loaded, or served — falling back to the MA baseline is correct behavior, not a bug. As of 2026-07: daily-bar TA features showed **zero** OOS edge on real data (AUC ≈ 0.50 on 2500 days), so no `models/return_forecaster` artifact exists — deliberately.
- **Advisory ≠ safety.** LLM council is a stub, quantum is a classical fallback, and neither blocks trades. Real safety = RiskEngine, ProfitGuard, EventRiskGuard, kill switch, daily P&L circuit breaker. `api/ai_capabilities.py` logs the DEGRADED/ADVISORY status at startup — keep that report truthful when adding components.
- **Never swallow exceptions silently.** Use `note_swallowed(key, exc)` from `trading_platform/logging_safety.py` in every `except` that intentionally continues; the count is surfaced in health output.
- **The options/commodity canary is a labelled plumbing heartbeat, not edge.** `runtime.place_options_canary` places one tiny *defined-risk* ATM long straddle (max loss = premium paid, no short leg) per configured index (`OPTIONS_CANARY_UNDERLYINGS`) + MCX commodity, once per trading day, to prove the whole options path live (chain → multi-leg → OMS → fill → ExitPlan → dashboard). With `OPTIONS_CANARY_FORCE_ENTRY=true` (Option A, 2026-12-11) it bypasses the short-vol **VRP edge gate** so options flow daily even with no edge — this is honest *only* because every fill is labelled `*canary*` and **excluded from all ML / short_vol stats** (`_on_fill`), and because `force_entry` bypasses *only* the edge gate: the synthetic-data refusal, the real-quote requirement (`SHORTVOL_REQUIRE_REAL_QUOTES`) and the debit-vs-charges floor still apply, so it still fails closed on bad data. `force_entry` is honoured ONLY for the defined-risk long-vol (debit) structures, never for a credit structure (never force-sells cheap premium). PAPER only. Set `OPTIONS_CANARY_FORCE_ENTRY=false` for the edge-gated variant (Option B). As of 2026-12-11 the canary runs across the **full liquid NSE+BSE index-option universe** (`OPTIONS_CANARY_UNDERLYINGS=NIFTY,BANKNIFTY,FINNIFTY,MIDCPNIFTY,SENSEX,BANKEX`) + MCX. To make every index fit the **5% per-position risk cap honestly** (BANKNIFTY/FINNIFTY/MIDCPNIFTY/BANKEX trade monthly-only straddles costing ₹40–61k — ~5% of a ₹1M account, which the sizing gate `risk budget too small for one lot` correctly refused), the paper account was **recapitalized to ₹3,000,000** (`INITIAL_CAPITAL`, synced in `.env` + both services). The canary still self-caps to exactly `OPTIONS_CANARY_LOTS` (1) — higher capital unblocks the *build*, it never scales the heartbeat. No risk control is bypassed by the recapitalization (both the short-vol `risk_budget` and `RiskEngine.max_position_pct` 5% caps stay in force; the straddles are now genuinely ≤2.5% of equity).

## Safety invariants

- LIVE orders require ALL of: `EXECUTION_MODE=LIVE`, `LIVE_TRADING_ENABLED=true`, Angel One credentials, an authenticated arming request, healthy risk engine, no kill switch, fresh market data, and the confirmation phrase `I_ACCEPT_REAL_MONEY_LIVE_ORDERS`. Never weaken any link.
- Auth fails closed: `API_AUTH_REQUIRED=true` with empty `API_AUTH_TOKEN` → 503 on protected routes. The `/ws/dashboard` snapshot only includes portfolio/db/approvals fields after the connection authenticates — mirror REST auth when adding WS fields.
- Closing/square-off orders bypass position-*growth* checks (they reduce risk) but still go through the final gate.

## Landmines

- `sklearn HistGradientBoostingClassifier` deadlocks (OpenMP) on this macOS Python.framework build — use plain `GradientBoostingClassifier`.
- Runtime state persistence is **split** (confirmed 2026-12-08). When `DATABASE_URL` is set (the Docker stack points it at the `timescaledb` Postgres service, db `trading`), the **money ledger — `trades` (time column is `ts`), `daily_pnl`, `open_positions`, `portfolio_snapshots` — lives in Postgres**, and the SQLite `data/trading.db` is a legacy fallback whose money tables are stale (frozen 2026-11-20). Audit live P&L against Postgres, not that file (`docker exec -i trading-api python -` → `psycopg2.connect(os.environ["DATABASE_URL"])`). **Corrected 2026-12-23 — `risk_events` and `active_exit_plans` are ALSO in Postgres now, not SQLite.** They route through the single `self.db = TradingDatabase(database_url=…)` (unified by the fail-closed single-backend guard, commit `41a69ba` PERSIST-1 2026-11-20; `active_exit_plans` carried onto `self.db` by exit-reconciliation commit `856b633`, live since the ~2026-12-15 restart), so with `DATABASE_URL` set BOTH go to Postgres. The `data/trading.db` copies of these two are now a legacy audit trap exactly like the money tables (`risk_events` frozen 2026-12-14, `active_exit_plans` empty) — reading them for the kill-switch trail or live exit plans will mislead you (it did, on 2026-12-23). Audit the kill-switch audit trail and open exit plans against **Postgres** (`risk_events`, `active_exit_plans`). Restart-safety of the kill switch still holds: `_restore_kill_switch_from_db()` reads `self.db.latest_kill_switch_state()` from that same Postgres. Only `decision_traces` (a separate `TraceStore`, in `data/trading.db`) and OMS lifecycle events (`data/oms_events.db`) still write to SQLite regardless of `DATABASE_URL`. All of `data/` is gitignored, never commit; exit plans are restored on startup, so schema changes need migration thought.
- `backtesting/` fills at next-bar open and models slippage (half-spread + √-impact); don't introduce close-of-bar lookahead when touching it.
- Angel One API is rate-limited. `getCandleData` is the **single rate-limited REST artery** every instrument type shares (indices, equities, options, futures, commodities), reached through `AngelOneHistoricalDataProvider.get_candles()`. Four process-wide governors keep the whole app under Angel's limit (all in `data/angel_one_history.py`): **(a)** a min-interval throttle (`ANGEL_ONE_CANDLE_MIN_INTERVAL`, default 0.4s) + backoff-retry; **(b)** a **per-minute token bucket** (`ANGEL_ONE_CANDLE_MAX_PER_MIN`, default 150) that makes an over-budget burst *wait* rather than trip — Angel caps per-minute, and a stream under the per-second limit can still breach it; **(c)** **L1**, an in-memory TTL result cache (`ANGEL_ONE_CANDLE_CACHE_TTL`, default 90s; keyed exchange/token/interval/from-date/to-bucket; successful non-empty only) that collapses repeat windows; **(d)** **L2**, a *persistent* on-disk daily store (`data/candle_cache/<exch>_<token>_ONE_DAY.json`, on the shared `./data` mount → survives restarts and spans days; `ANGEL_ONE_DAILY_CACHE_ENABLED`, `ANGEL_ONE_DAILY_CACHE_FRESH_SEC`, `ANGEL_ONE_DAILY_CACHE_DIR`). L1 alone can't pre-fill the **cold market-open burst** — hundreds of DISTINCT first-time daily windows (17 underlyings + 4 index chains × ~22 strikes + 246-day IV-rank history) that tripped Angel every scan at 09:15 (confirmed 2026-12-09: 36 sweeps → 0 options; re-observed 2026-12-10). L2 fixes it structurally: daily history is immutable, so L2 serves the frozen history from disk and fetches **only today's trailing bar**, cutting day-2+ cold open from ~100×250-bar fetches to ~100×1-bar. **Honesty:** L2 stores/serves REAL Angel bars only — a required trailing fetch that is rate-limited still **fails closed** (caller skips the underlying), never synthetic. Chain-sweep width = `OPTIONS_CHAIN_STRIKES_EACH_SIDE` (default 5; each strike = 2 candle calls). The training script separately caches historical candles to `data/historical/*.csv`.
- **Chain capture rotates; don't reintroduce fixed-order starvation.** `_periodic_chain_capture_loop` (runtime.py) sweeps `CHAIN_CAPTURE_UNDERLYINGS` in a **round-robin** whose offset advances only on a pass that actually runs (not on cooldown-skipped ones). This exists because `_run_chain_capture_tick` **returns early on an Angel rate-limit** — with a fixed order the *last* underlying is systematically starved (froze FINNIFTY at 2026-10-08 while NIFTY/BANKNIFTY stayed current; found 2026-12-11). The loop OWNS the cooldown (`_chain_capture_skip_passes`) + rotation; the tick only SETS the cooldown and sweeps what it is handed. If you touch either, keep that split and the advance-only-on-real-sweep rule (a fixed step-per-interval can alias with the skip cadence and re-starve half the list).
