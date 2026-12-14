from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone

from trading_platform.api.auth import (
    _auth_disabled,
    check_login_password,
    is_authenticated,
    issue_session,
    login_secret,
    require_auth,
    verify_session,
    verify_token,
)
from trading_platform.api.runtime import TradingRuntime
from trading_platform.api.schemas import (
    AccountStatusResponse,
    AgentIntervalRequest,
    AgentTradeLogResponse,
    ArmLiveRequest,
    ComplianceStatusResponse,
    CountEventsResponse,
    DataHealthResponse,
    DataStatusResponse,
    DbDailyPnlResponse,
    DbEquityCurveResponse,
    DbRiskEventsResponse,
    DbTradesResponse,
    ExecutionModeRequest,
    HealthResponse,
    InstrumentRow,
    KillSwitchRequest,
    NewsEventsResponse,
    OrderRequest,
    PerformanceSummaryResponse,
    PortfolioPositionsResponse,
    RiskRejectionsResponse,
    SquareOffRequest,
    StateResponse,
    StrategyCatalogResponse,
)
from trading_platform.config import load_settings
from trading_platform.logging_safety import note_swallowed

try:
    from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
except ImportError as exc:  # pragma: no cover - exercised only without optional API deps
    raise RuntimeError("Install API dependencies with: pip install -r requirements.txt") from exc


runtime = TradingRuntime()
_settings = load_settings()

# audit_results/2026-09-13/AUDIT_REPORT.md finding #2 (high): the deployed
# container had API_AUTH_REQUIRED=false with no API_AUTH_TOKEN configured --
# an intentional, documented "development only" bypass (see auth.py's own
# docstring) that was silently running on a container with real trading
# positions, reachable on every host network interface
# (docker-compose.yml's `0.0.0.0:8100:8000` publish). require_auth()/
# verify_token() themselves are already correct (an explicit
# API_AUTH_REQUIRED=true with an empty token correctly fails closed with
# 503) — the gap was that NOTHING made the insecure bypass observable. This
# does not change behavior; it makes an already-dangerous configuration
# impossible to run unnoticed.
if _auth_disabled(_settings):
    logging.getLogger(__name__).critical(
        "SECURITY: API_AUTH_REQUIRED=false and API_AUTH_TOKEN unset — the control "
        "plane is running WITHOUT AUTHENTICATION. Every mutating endpoint (kill "
        "switch, execution mode, order placement, live arming) is reachable by "
        "anyone who can route to this host on any published interface. This is "
        "documented as development-only (trading_platform/api/auth.py). Set "
        "API_AUTH_REQUIRED=true and a real API_AUTH_TOKEN before running with "
        "real capital or on any network beyond localhost."
    )

def _ws_snapshot_content(authed: bool) -> dict:
    """Dashboard snapshot body, mirroring REST auth: fields whose REST
    endpoints require a Bearer token (portfolio, db summary, approvals,
    exit plans) are only included on authenticated connections."""
    content = {
        "authenticated": authed,
        "state": runtime.state_payload(),
        "monitoring": runtime.monitoring_metrics(),
        "live_feed": runtime.live_feed_snapshot(),
        "scheduler": runtime.scheduler_stats(),
        "event_bus": runtime.event_bus_summary(),
    }
    if authed:
        content.update({
            "db": runtime.db_summary(),
            "exit_plans": runtime.exit_manager.active_plan_count,
            "manual_approvals": runtime.manual_approval_status()["pending_count"],
            "portfolio": runtime.portfolio_positions(),
        })
    return content


@asynccontextmanager
async def lifespan(app: FastAPI):
    await runtime.start_async_services()
    yield
    await runtime.stop_async_services()


app = FastAPI(
    title="AI Trading Platform",
    description="Async event-driven trading platform with priority execution, exit management, and goal governance.",
    version="2.0.0",
    lifespan=lifespan,
)

_cors_origins = list(_settings.api_cors_origins) or ["http://localhost:5173", "http://127.0.0.1:5173"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


# Convenience: a Depends() handle for protected mutating endpoints.
_AuthDep = Depends(require_auth)


@app.get("/health", response_model=HealthResponse)
def health():
    return runtime.health()


@app.get("/state", response_model=StateResponse)
def state():
    return runtime.state_payload()


# --- Browser session login (public: these gate access, so cannot require it) ---
@app.get("/auth/session")
def auth_session(request: Request):
    """Lets the dashboard decide whether to show a login screen. Reports only
    booleans — never the token or password."""
    if _auth_disabled(_settings):
        return {"authenticated": True, "auth_required": False, "login_configured": False}
    authorization = request.headers.get("authorization")
    session_cookie = request.cookies.get(_settings.session_cookie_name)
    return {
        "authenticated": is_authenticated(authorization, session_cookie),
        "auth_required": True,
        "login_configured": bool(login_secret(_settings)),
    }


@app.post("/auth/login")
def auth_login(payload: dict, response: Response):
    """Exchange a password for a signed, HttpOnly session cookie. The raw
    control-plane token is never returned to the browser."""
    if _auth_disabled(_settings):
        return {"ok": True, "auth_required": False}
    if not login_secret(_settings):
        raise HTTPException(
            status_code=503,
            detail="No login secret configured (set DASHBOARD_PASSWORD or API_AUTH_TOKEN).",
        )
    if not check_login_password((payload or {}).get("password")):
        raise HTTPException(status_code=401, detail="Invalid password.")
    response.set_cookie(
        key=_settings.session_cookie_name,
        value=issue_session(),
        max_age=_settings.session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_settings.session_cookie_secure,
        path="/",
    )
    return {"ok": True, "ttl_seconds": _settings.session_ttl_seconds}


@app.post("/auth/logout")
def auth_logout(response: Response):
    response.delete_cookie(key=_settings.session_cookie_name, path="/")
    return {"ok": True}


@app.post("/live/arm", dependencies=[_AuthDep])
def arm_live(req: ArmLiveRequest):
    try:
        return runtime.arm_live(req.armed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/live/readiness")
def live_readiness():
    """Phase-1 seven-gate readiness check.

    Returns ``armed_eligible``, ``blocking_reasons``, and a per-gate
    breakdown (with evidence) so the dashboard can render the failures
    as a checklist.
    """
    return runtime.live_readiness_payload()


@app.get("/live/canary-readiness", dependencies=[_AuthDep])
def live_canary_readiness():
    return runtime.live_canary_readiness_payload()


@app.post("/execution-mode", dependencies=[_AuthDep])
def execution_mode(req: ExecutionModeRequest):
    try:
        return runtime.set_execution_mode(req.mode.value)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/kill-switch", dependencies=[_AuthDep])
def kill_switch(req: KillSwitchRequest):
    reason = req.reason.strip()
    if req.active and not reason:
        raise HTTPException(status_code=400, detail="kill_switch_reason_required")
    try:
        return runtime.set_kill_switch(req.active, reason=reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/universe", response_model=list[InstrumentRow])
def universe():
    return runtime.universe()


@app.get("/strategies/catalog", response_model=StrategyCatalogResponse)
def strategy_catalog():
    return runtime.strategy_catalog()


@app.post("/strategies/evaluate", dependencies=[_AuthDep])
def evaluate_strategies(payload: dict):
    try:
        return runtime.evaluate_strategies(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/signals/scan", dependencies=[_AuthDep])
def signal_scan(payload: dict):
    try:
        return runtime.signal_scan(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── Autonomous Agent ──────────────────────────────────────────────────────────

@app.get("/agent/status")
def agent_status():
    return runtime.agent_status()


@app.post("/agent/start", dependencies=[_AuthDep])
async def agent_start(payload: dict | None = None):
    interval = (payload or {}).get("scan_interval")
    return runtime.start_agent(scan_interval=int(interval) if interval else None)


@app.post("/agent/stop", dependencies=[_AuthDep])
def agent_stop():
    return runtime.stop_agent()


@app.post("/agent/interval", dependencies=[_AuthDep])
def agent_set_interval(req: AgentIntervalRequest):
    return runtime.set_agent_interval(req.seconds)


@app.get("/agent/trades", dependencies=[_AuthDep], response_model=AgentTradeLogResponse)
def agent_trade_log(limit: int = 100):
    return runtime.agent_trade_log(limit=limit)


@app.get("/portfolio/positions", dependencies=[_AuthDep], response_model=PortfolioPositionsResponse)
def portfolio_positions():
    return runtime.portfolio_positions()


@app.get("/risk/rejections", dependencies=[_AuthDep], response_model=RiskRejectionsResponse)
def risk_rejection_log(limit: int = 100):
    return runtime.risk_rejection_log(limit=limit)


@app.get("/risk/portfolio-greeks", dependencies=[_AuthDep])
def portfolio_greeks():
    """Net delta/gamma/theta/vega across the open options book — read-only
    diagnostic, does not gate order flow (see PortfolioGreeksCalculator)."""
    return runtime.portfolio_greeks_snapshot()


@app.get("/risk/portfolio-var", dependencies=[_AuthDep])
def portfolio_var():
    """95%/99% 1-day historical-simulation VaR across the open options
    book — read-only diagnostic (see HistoricalVarCalculator)."""
    return runtime.portfolio_var_snapshot()


@app.get("/governance")
def governance_dashboard():
    return runtime.governance_dashboard()


@app.get("/governance/regulatory-compliance", dependencies=[_AuthDep])
def governance_regulatory_compliance():
    """SEBI pre-trade compliance checklist (governance/regulatory_compliance.py)
    — wired into arm_live()'s gate, but had no read endpoint of its own, so
    there was no way to see the checklist's current pass/fail state without
    actually attempting to arm live trading."""
    return runtime.regulatory_compliance_payload()


@app.post("/shadow/run", dependencies=[_AuthDep])
def shadow_run(payload: dict):
    try:
        return runtime.shadow_run(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/derivatives/expiries/{underlying}")
def derivative_expiries(underlying: str):
    try:
        return runtime.expiries(underlying)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/derivatives/option-chain/{underlying}")
def option_chain(underlying: str, expiry: str | None = None, spot_price: float | None = None):
    try:
        return runtime.option_chain(underlying, expiry, spot_price)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/derivatives/chain-collection-status")
def options_chain_collection_status():
    """Progress of the daily options-chain forward-collection job (rows/days
    captured per underlying) — for tracking readiness toward eventually
    testing skew/term-structure/dispersion, which need real historical chains."""
    return runtime.options_chain_collection_status()


@app.get("/derivatives/vol-surface-diagnostics/{underlying}")
def vol_surface_diagnostics(underlying: str):
    """SVI smile fitted to the most recent real captured chain snapshot,
    with per-strike rich/cheap classification. Research/diagnostic only —
    see vol_surface_diagnostics.py's module docstring."""
    return runtime.vol_surface_diagnostics(underlying)


@app.post("/derivatives/greeks", dependencies=[_AuthDep])
def greeks(payload: dict):
    try:
        return runtime.calculate_greeks(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/data/status", response_model=DataStatusResponse)
def data_status():
    return runtime.data_status()


@app.get("/data/health", response_model=DataHealthResponse)
def data_health():
    # Phase-5 market-data freshness/gap monitor over the Phase-2 store. Read-only
    # except for the staleness->risk_events alert (the existing alert channel),
    # de-duped to one row per stale source per UTC day. Unauthenticated like
    # /health and /data/status so an external monitor can poll it.
    return runtime.data_health()


@app.get("/account/status", response_model=AccountStatusResponse)
def account_status():
    return runtime.account_status()


@app.get("/account/snapshot", dependencies=[_AuthDep])
def account_snapshot():
    try:
        return runtime.account_snapshot()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/data/instruments/refresh", dependencies=[_AuthDep])
def refresh_instruments():
    try:
        return runtime.refresh_angel_one_instruments()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/data/instruments/load-cache", dependencies=[_AuthDep])
def load_cached_instruments():
    try:
        return runtime.load_cached_angel_one_instruments()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/data/candles", dependencies=[_AuthDep])
def historical_candles(payload: dict):
    try:
        return runtime.historical_candles(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/data/market-cache", dependencies=[_AuthDep])
def market_cache_status():
    return runtime.market_cache_status()


@app.post("/backtests/run", dependencies=[_AuthDep])
def run_backtest(payload: dict):
    try:
        return runtime.run_backtest(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/orders/preview", dependencies=[_AuthDep])
def preview_order(req: OrderRequest):
    try:
        return runtime.preview_order(req.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/orders/paper", dependencies=[_AuthDep])
def simulate_order(req: OrderRequest):
    try:
        return runtime.simulate_order(req.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/models/retraining-decision", dependencies=[_AuthDep])
def retraining_decision(payload: dict):
    return runtime.retraining_decision(payload)


@app.get("/models/catalog")
def model_catalog():
    return runtime.model_catalog()


@app.post("/models/volatility-forecast", dependencies=[_AuthDep])
def volatility_forecast(payload: dict):
    try:
        return runtime.volatility_forecast(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/models/sentiment", dependencies=[_AuthDep])
def sentiment(payload: dict):
    try:
        return runtime.sentiment(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/models/select", dependencies=[_AuthDep])
def model_selection(payload: dict):
    return runtime.model_selection(payload)


@app.post("/portfolio/target-progress", dependencies=[_AuthDep])
def target_progress(payload: dict):
    try:
        return runtime.target_progress(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/portfolio/target-progress")
def target_progress_live() -> dict:
    """Read-only sibling of the POST route above, for a caller (a monitor, a
    dashboard) that just wants AnnualTargetTracker's current live state and
    has no reason to override any of its optional inputs. target_progress()
    already defaults every field from live state when the payload omits it
    (current_equity from self.portfolio.equity, etc.) and neither it nor
    AnnualTargetTracker.evaluate() mutate anything — this was reachable
    before only via POST with a body, which meant no GET-only tool (this
    platform's own /openapi.json-driven checks included) could ever read it."""
    return runtime.target_progress({})


@app.post("/risk/supervisor-decision", dependencies=[_AuthDep])
def supervisor_decision(payload: dict):
    return runtime.supervisor_decision(payload)


@app.get("/monitoring/metrics")
def monitoring_metrics():
    return runtime.monitoring_metrics()


@app.get("/monitoring/events", response_model=CountEventsResponse)
def monitoring_events(limit: int = 20):
    return runtime.monitoring_events(limit)


# ---------------------------------------------------------------------------
# GARCH(1,1) volatility forecast
# ---------------------------------------------------------------------------


@app.post("/models/garch-forecast", dependencies=[_AuthDep])
def garch_forecast(payload: dict):
    try:
        return runtime.garch_forecast(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Implied Volatility surface
# ---------------------------------------------------------------------------


@app.post("/derivatives/iv-surface", dependencies=[_AuthDep])
def iv_surface(payload: dict):
    try:
        return runtime.iv_surface_compute(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Walk-forward backtesting
# ---------------------------------------------------------------------------


@app.post("/backtests/walk-forward", dependencies=[_AuthDep])
def walk_forward(payload: dict):
    try:
        return runtime.walk_forward_backtest(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# ML regime classification
# ---------------------------------------------------------------------------


@app.post("/models/regime-classify", dependencies=[_AuthDep])
def regime_classify(payload: dict):
    try:
        return runtime.regime_classify(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Feature store
# ---------------------------------------------------------------------------


@app.post("/features/record", dependencies=[_AuthDep])
def feature_record(payload: dict):
    try:
        return runtime.feature_record(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/features/history/{symbol}")
def feature_history(symbol: str, limit: int = 100):
    return runtime.feature_history(symbol, limit)


# ---------------------------------------------------------------------------
# Meta-model strategy ranking
# ---------------------------------------------------------------------------


@app.post("/models/meta-rank", dependencies=[_AuthDep])
def meta_model_rank(payload: dict):
    try:
        return runtime.meta_model_rank(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/models/meta-update", dependencies=[_AuthDep])
def meta_model_update(payload: dict):
    try:
        return runtime.meta_model_update(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Database endpoints
# ---------------------------------------------------------------------------


@app.get("/db/summary", dependencies=[_AuthDep])
def db_summary():
    return runtime.db_summary()


@app.get("/db/trades", dependencies=[_AuthDep], response_model=DbTradesResponse)
def db_trades(symbol: str | None = None, execution_mode: str | None = None, limit: int = 100):
    return runtime.db_trades(symbol=symbol, execution_mode=execution_mode, limit=limit)


@app.get("/db/equity-curve", dependencies=[_AuthDep], response_model=DbEquityCurveResponse)
def db_equity_curve(execution_mode: str | None = None, limit: int = 200):
    return runtime.db_equity_curve(execution_mode=execution_mode, limit=limit)


@app.get("/db/daily-pnl", dependencies=[_AuthDep], response_model=DbDailyPnlResponse)
def db_daily_pnl(limit: int = 30):
    return runtime.db_daily_pnl(limit=limit)


@app.get("/db/risk-events", dependencies=[_AuthDep], response_model=DbRiskEventsResponse)
def db_risk_events(limit: int = 50):
    return runtime.db_risk_events(limit=limit)


@app.get("/db/outcomes", dependencies=[_AuthDep])
def db_outcomes(underlying: str | None = None, limit: int = 50):
    """Recent ProfitGuard trade outcomes (win/loss per underlying) from pgvector DB."""
    try:
        rows = runtime.db.load_recent_outcomes(underlying or "NIFTY", limit=limit) if underlying \
               else runtime.db.load_recent_outcomes("NIFTY", limit=limit)
        return {"outcomes": rows}
    except Exception as e:
        return {"outcomes": [], "error": str(e)}


@app.get("/db/reflections-history", dependencies=[_AuthDep])
def db_reflections_history(limit: int = 30):
    """Recent post-trade reflections persisted in pgvector DB (survive restarts)."""
    try:
        sql = "SELECT trace_id, underlying, won, pnl_pct, quality, regime, ts FROM reflections ORDER BY id DESC LIMIT ?"
        if runtime.db._mode == "postgres":
            sql = sql.replace("?", "%s")
        with runtime.db._cursor() as cur:
            cur.execute(sql, (limit,))
            from trading_platform.data.persistence import _row_to_dict
            rows = [_row_to_dict(cur, r) for r in cur.fetchall()]
        return {"reflections": list(reversed(rows))}
    except Exception as e:
        return {"reflections": [], "error": str(e)}


@app.post("/db/similar-patterns", dependencies=[_AuthDep])
def db_similar_patterns(payload: dict):
    """Find market patterns nearest to a query feature vector using pgvector cosine distance."""
    query_vec = payload.get("feature_vector", [])
    limit = int(payload.get("limit", 8))
    try:
        rows = runtime.db.search_similar_patterns(query_vec, limit=limit)
        return {"patterns": rows, "count": len(rows), "backend": runtime.db._mode}
    except Exception as e:
        return {"patterns": [], "error": str(e)}


# ---------------------------------------------------------------------------
# Live tick feed endpoints
# ---------------------------------------------------------------------------


@app.post("/feed/start", dependencies=[_AuthDep])
def feed_start(payload: dict):
    try:
        return runtime.start_live_feed(payload.get("symbols", []))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/feed/stop", dependencies=[_AuthDep])
def feed_stop():
    return runtime.stop_live_feed()


@app.get("/feed/snapshot")
def feed_snapshot():
    return runtime.live_feed_snapshot()


@app.get("/feed/tick/{symbol}")
def feed_tick(symbol: str):
    return runtime.latest_tick(symbol)


@app.get("/feed/ticks/batch")
def feed_ticks_batch(symbols: str = ""):
    """Return ticks for multiple symbols in one request.
    Pass symbols as comma-separated query param: ?symbols=NIFTY,BANKNIFTY,...
    """
    syms = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else []
    return {"ticks": {sym: runtime.latest_tick(sym) for sym in syms}}


_FEED_BATCH_MAX_SYMBOLS = 500


@app.post("/feed/ticks/batch", dependencies=[_AuthDep])
def feed_ticks_batch_post(payload: dict | None = None):
    """Return ticks for many symbols without relying on a very long URL."""
    payload = payload or {}
    symbols = payload.get("symbols") or []
    include_unavailable = bool(payload.get("include_unavailable", False))
    if isinstance(symbols, str):
        symbols = [s.strip() for s in symbols.split(",") if s.strip()]
    if len(symbols) > _FEED_BATCH_MAX_SYMBOLS:
        raise HTTPException(
            status_code=422,
            detail=f"Too many symbols ({len(symbols)}); max {_FEED_BATCH_MAX_SYMBOLS} per request.",
        )
    ticks = {
        str(sym).upper(): runtime.latest_tick(str(sym))
        for sym in symbols
    }
    if not include_unavailable:
        ticks = {sym: tick for sym, tick in ticks.items() if tick.get("available")}
    return {"ticks": ticks}


# ---------------------------------------------------------------------------
# Execution scheduler & OMS
# ---------------------------------------------------------------------------


@app.get("/execution/scheduler/stats")
def scheduler_stats():
    return runtime.scheduler_stats()


@app.get("/execution/oms/events", response_model=CountEventsResponse)
def oms_events(limit: int = 50):
    return runtime.oms_events(limit)


@app.get("/execution/oms/order/{order_id}")
def oms_order_events(order_id: str):
    return runtime.oms_order_events(order_id)


@app.post("/execution/enqueue", dependencies=[_AuthDep])
async def enqueue_order(req: OrderRequest):
    """Enqueue an OrderIntent directly (for testing / manual orders)."""
    try:
        return await runtime.enqueue_order(req.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/execution/options-canary", dependencies=[_AuthDep])
async def execution_options_canary(payload: dict | None = None):
    """Fire the options-pipeline heartbeat once: place one small defined-risk
    index-option structure (PAPER only) to prove the options path end-to-end.
    Optional body: {"underlying": "NIFTY"}."""
    underlying = (payload or {}).get("underlying")
    return await runtime.place_options_canary(underlying)


@app.get("/execution/manual-approvals", dependencies=[_AuthDep])
def manual_approvals():
    return runtime.manual_approval_status()


@app.post("/execution/manual-approvals/{request_id}/approve", dependencies=[_AuthDep])
async def approve_manual_order(request_id: str, payload: dict | None = None):
    try:
        return await runtime.approve_order(request_id, payload or {})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/execution/manual-approvals/{request_id}/reject", dependencies=[_AuthDep])
def reject_manual_order(request_id: str, payload: dict | None = None):
    try:
        return runtime.reject_order(request_id, payload or {})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/execution/multi-leg", dependencies=[_AuthDep])
async def submit_multi_leg(payload: dict):
    try:
        return await runtime.submit_multi_leg(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/execution/multi-leg", dependencies=[_AuthDep])
def multi_leg_orders():
    return {"orders": runtime.multi_leg_manager.all_orders()}


@app.get("/short-vol/preview")
def short_vol_preview(underlying: str = "NIFTY", structure: str = "condor"):
    """Read-only: the current short-vol decision (VRP, would-enter, legs) for a
    structure (condor = symmetric vol premium, put_spread = downside skew premium).
    Places NO order — used to observe the validated edge before enabling it."""
    try:
        return runtime.short_vol_executor.preview(underlying, structure)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/short-vol/vol-validation")
def short_vol_vol_validation(underlying: str = "NIFTY"):
    """Walk-forward validation: does the GARCH vol forecast beat the trailing-
    realized baseline on real history? Decides whether SHORTVOL_USE_VOL_FORECAST
    should be enabled (honest 'earn deployment' gate)."""
    try:
        return runtime.short_vol_executor.validate_vol_forecast(underlying)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/short-vol/enter", dependencies=[_AuthDep])
async def short_vol_enter(payload: dict | None = None):
    """Submit the defined-risk iron condor IF the VRP signal says enter. Gated."""
    underlying = str((payload or {}).get("underlying", "NIFTY"))
    try:
        return await runtime.short_vol_executor.enter(underlying)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/short-vol/exit-check", dependencies=[_AuthDep])
async def short_vol_exit_check(payload: dict | None = None):
    """Manually evaluate + close open short-vol structures against the same
    profit-target/stop-loss rule the agent's own exit loop uses
    (trading_agent._maybe_exit_short_vol) — reuses find_open_structures,
    evaluate_exit and close_structure unchanged, no new exit logic here.

    For explicit, human-confirmed intervention (e.g. a stop-loss that was
    silently blind because mark-to-market had no live tick and was breached
    for a while before anyone could see it — confirmed 2026-08-05). The
    autonomous scan loop still only runs this during equity market hours;
    this exists because a confirmed stop-loss breach shouldn't have to wait
    for the next session just because it was discovered pre-market.
    """
    underlying = (payload or {}).get("underlying")
    executor = runtime.short_vol_executor
    try:
        structures = executor.find_open_structures(underlying)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    results = []
    for s in structures:
        u, expiry, positions = s["underlying"], s["expiry"], s["positions"]
        entry: dict = {"underlying": u, "expiry": expiry.isoformat()}
        try:
            verdict = executor.evaluate_exit(u, expiry, positions)
        except Exception as exc:
            entry["error"] = str(exc)
            results.append(entry)
            continue
        entry["verdict"] = verdict
        if verdict.get("action") == "close":
            try:
                entry["close_result"] = await executor.close_structure(
                    u, expiry, positions, verdict.get("reason", "")
                )
            except Exception as exc:
                entry["close_error"] = str(exc)
        results.append(entry)
    return {"structures_checked": len(structures), "results": results}


@app.post("/execution/square-off", dependencies=[_AuthDep])
async def square_off(req: SquareOffRequest):
    try:
        return await runtime.square_off(req.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/execution/broker-capabilities")
def broker_capabilities():
    return runtime.broker_capability_status()


@app.get("/events/summary")
def event_summary():
    return runtime.event_bus_summary()


@app.get("/events/recent")
def event_recent(limit: int = 100, stream: str | None = None):
    return runtime.event_bus_events(limit, stream)


# ---------------------------------------------------------------------------
# Exit plans
# ---------------------------------------------------------------------------


@app.get("/execution/exit-plans", dependencies=[_AuthDep])
def active_exit_plans():
    return runtime.active_exit_plans()


@app.get("/execution/blocked-exits", dependencies=[_AuthDep])
def blocked_exit_plans():
    """Positions whose exit has repeatedly failed to confirm — the monitor
    loop already CRITICAL-logs these as possibly stuck open; this is the
    same signal as a real endpoint (Section 18 audit, 2026-09-16)."""
    return runtime.blocked_exit_plans()


@app.post("/execution/exit-marks", dependencies=[_AuthDep])
def update_exit_marks(payload: dict[str, float]):
    # dict[str, float] makes FastAPI reject non-numeric marks with a clean 422
    # at the edge instead of raising ValueError (an opaque 500) in the runtime.
    prices = {str(k): float(v) for k, v in payload.items()}
    return runtime.update_exit_marks(prices)


# ---------------------------------------------------------------------------
# Compliance & event risk
# ---------------------------------------------------------------------------


@app.get("/risk/compliance", dependencies=[_AuthDep], response_model=ComplianceStatusResponse)
def compliance_status():
    return runtime.compliance_status()


@app.get("/risk/event-risk")
def event_risk_check(as_of: str | None = None):
    return runtime.event_risk_check(as_of)


@app.get("/news/calendar")
def economic_calendar(from_date: str | None = None, days: int = 30):
    return runtime.economic_calendar_events(from_date, days)


@app.post("/news/analyze", dependencies=[_AuthDep])
def analyze_news(payload: dict):
    try:
        return runtime.news_analyze(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/news/events", response_model=NewsEventsResponse)
def news_events(limit: int = 50):
    return runtime.news_events(limit)


@app.get("/news/features")
def news_features():
    return runtime.news_features()


@app.get("/regime/current")
def current_regime(symbol: str = "NIFTY"):
    return runtime.current_regime(symbol)


# ---------------------------------------------------------------------------
# Goal governance
# ---------------------------------------------------------------------------


@app.post("/goal/state", dependencies=[_AuthDep])
def goal_state(payload: dict):
    try:
        return runtime.goal_state(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/goal/reset-baseline", dependencies=[_AuthDep])
def goal_reset_baseline():
    """Explicitly re-anchor GoalGovernance's annual tracking to today's real
    equity -- e.g. a new year, or to stop being judged against a drawdown
    that's already happened. Mutating (auth-required): this changes how
    hard live position sizing gets squeezed."""
    try:
        return runtime.reset_goal_governance_baseline()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/performance/summary", response_model=PerformanceSummaryResponse)
def performance_summary(days: int = 30):
    import traceback as _tb, logging as _log
    try:
        return runtime.performance_summary({"days": days})
    except Exception as exc:
        _log.getLogger(__name__).error("performance_summary error: %s\n%s", exc, _tb.format_exc())
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Position reconciliation
# ---------------------------------------------------------------------------


@app.post("/execution/reconcile", dependencies=[_AuthDep])
def reconcile_positions(payload: dict):
    broker_positions: dict[str, int] = {str(k): int(v) for k, v in payload.items()}
    return runtime.reconcile_positions(broker_positions)


@app.get("/execution/unresolved-orders", dependencies=[_AuthDep])
def unresolved_orders(hours: float = 24.0, limit: int = 200):
    """Orders whose broker-side fill state was never confirmed within the
    scheduler's tracking window (the orphan-order signal) — read-only."""
    return runtime.unresolved_orders(hours=hours, limit=limit)


@app.post("/execution/remediate-unresolved", dependencies=[_AuthDep])
def remediate_unresolved():
    """EXEC-1 (PAPER only): age out stale unresolved-order flags older than the
    grace window by appending a fill_resolved event, so a transient
    fill_unresolved/fill_price_missing no longer pins operational_status to
    DEGRADED. No-op outside PAPER; never fabricates a fill or moves a position.
    Also runs at startup and on the reconciliation loop."""
    return runtime.remediate_unresolved_orders()


# ---------------------------------------------------------------------------
# Versioned API aliases matching the implementation blueprint
# ---------------------------------------------------------------------------


@app.post("/api/v1/mode", dependencies=[_AuthDep])
def api_v1_mode(req: ExecutionModeRequest):
    return execution_mode(req)


@app.get("/api/v1/health")
def api_v1_health():
    return health()


@app.get("/api/v1/orders")
def api_v1_orders(limit: int = 100):
    return runtime.oms_events(limit)


@app.post("/api/v1/orders", dependencies=[_AuthDep])
async def api_v1_enqueue_order(req: OrderRequest):
    return await enqueue_order(req)


@app.post("/api/v1/orders/{request_id}/approve", dependencies=[_AuthDep])
async def api_v1_approve_order(request_id: str, payload: dict | None = None):
    return await approve_manual_order(request_id, payload or {})


@app.post("/api/v1/orders/{request_id}/reject", dependencies=[_AuthDep])
def api_v1_reject_order(request_id: str, payload: dict | None = None):
    return reject_manual_order(request_id, payload or {})


@app.post("/api/v1/square-off", dependencies=[_AuthDep])
async def api_v1_square_off(req: SquareOffRequest):
    return await square_off(req)


@app.get("/api/v1/news/events")
def api_v1_news_events(limit: int = 50):
    return news_events(limit)


@app.post("/api/v1/news/analyze", dependencies=[_AuthDep])
def api_v1_news_analyze(payload: dict):
    return analyze_news(payload)


@app.get("/api/v1/regime")
def api_v1_regime(symbol: str = "NIFTY"):
    return current_regime(symbol)


@app.get("/api/v1/performance")
def api_v1_performance(days: int = 30):
    return performance_summary(days)


@app.get("/api/v1/events")
def api_v1_events(limit: int = 100, stream: str | None = None):
    return event_recent(limit, stream)


# ---------------------------------------------------------------------------
# WebSocket — real-time dashboard push (updated with scheduler/exit data)
# ---------------------------------------------------------------------------


@app.websocket("/ws/dashboard")
async def ws_dashboard(websocket: WebSocket):
    # Token may be supplied as ?token=... query param, or via the first
    # JSON message {"action": "auth", "token": "..."}. Unauthenticated
    # connections receive only the public snapshot fields (same subset the
    # unauthenticated REST surface exposes); mutating commands are rejected
    # until the connection is authenticated.
    await websocket.accept()
    query_token = websocket.query_params.get("token")
    # Browsers send the signed session cookie automatically on same-origin WS;
    # scripts may still pass ?token=. Either authenticates the connection.
    session_cookie = websocket.cookies.get(_settings.session_cookie_name)
    authed = verify_token(query_token) or verify_session(session_cookie)
    _last_snapshot_hash: str = ""
    _push_interval = 5.0  # push at most every 5 seconds to reduce serialization load
    # Heartbeat: resend at least this often even when content is unchanged, so the
    # client always has a fresh receipt time and can distinguish "connection alive,
    # data simply calm" from "connection frozen / backend gone" — the ambiguity
    # that made the dashboard show stale data behind a green LIVE badge.
    _heartbeat_interval = 15.0
    _last_send_monotonic = 0.0
    try:
        while True:
            # Snapshot building hits SQLite and marks the portfolio — run it in
            # a worker thread so a slow query never stalls the event loop.
            content = await asyncio.to_thread(_ws_snapshot_content, authed)
            # Only send when content actually changed. The hash intentionally
            # excludes the timestamp — hashing it too would make every cycle
            # look "changed" and defeat the dedup entirely.
            content_text = json.dumps(content)
            snapshot_hash = hashlib.md5(content_text.encode(), usedforsecurity=False).hexdigest()
            now_mono = asyncio.get_event_loop().time()
            heartbeat_due = (now_mono - _last_send_monotonic) >= _heartbeat_interval
            if snapshot_hash != _last_snapshot_hash or heartbeat_due:
                snapshot = {
                    "type": "snapshot",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "heartbeat": snapshot_hash == _last_snapshot_hash,
                    **content,
                }
                await websocket.send_text(json.dumps(snapshot))
                _last_snapshot_hash = snapshot_hash
                _last_send_monotonic = now_mono
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=_push_interval)
            except asyncio.TimeoutError:
                continue
            # A malformed frame (bad JSON, non-numeric mark, unknown mode)
            # must produce an error reply, not tear down the connection.
            try:
                cmd = json.loads(raw)
                action = cmd.get("action")
                if action == "auth":
                    authed = verify_token(cmd.get("token"))
                    await websocket.send_text(json.dumps({"type": "auth_result", "authenticated": authed}))
                    continue
                if action in {"kill_switch", "execution_mode", "update_marks"} and not authed:
                    await websocket.send_text(json.dumps({"type": "error", "error": "unauthenticated", "action": action}))
                    continue
                if action == "kill_switch":
                    runtime.set_kill_switch(bool(cmd.get("active", True)))
                elif action == "execution_mode":
                    runtime.set_execution_mode(str(cmd.get("mode", "BACKTEST")))
                elif action == "update_marks":
                    marks = {str(k): float(v) for k, v in cmd.get("prices", {}).items()}
                    runtime.update_exit_marks(marks)
            except WebSocketDisconnect:
                raise
            except Exception as exc:
                await websocket.send_text(json.dumps({"type": "error", "error": str(exc)}))
    except WebSocketDisconnect:
        pass


# ── Phase 8: High-End AI / Quantum / Neural API endpoints ─────────────────────

@app.post("/high-end/scan", dependencies=[_AuthDep])
def high_end_scan(payload: dict):
    """Run full AI council + neural + quantum advisory scan."""
    return runtime.high_end_signal_scan(payload)


# ── Traces ─────────────────────────────────────────────────────────────────────

@app.get("/traces/{trace_id}", dependencies=[_AuthDep])
def get_trace(trace_id: str):
    trace = runtime.get_trace(trace_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="trace_not_found")
    return trace


@app.get("/traces/{trace_id}/replay", dependencies=[_AuthDep])
def get_trace_replay(trace_id: str):
    replay = runtime.trace_replay(trace_id)
    if replay is None:
        raise HTTPException(status_code=404, detail="trace_not_found")
    return replay


@app.get("/traces", dependencies=[_AuthDep])
def list_traces(limit: int = 50):
    return runtime.list_traces(max_traces=limit)


# ── AI Council ─────────────────────────────────────────────────────────────────

@app.get("/ai-council/status")
def ai_council_status():
    return runtime.ai_council_status()


@app.get("/ai-council/decisions", dependencies=[_AuthDep])
def ai_council_decisions(limit: int = 20):
    traces = list(runtime.trace_store.iter_recent(limit))
    decisions = [
        t.get("agent_outputs", [])
        for t in traces
        if t.get("agent_outputs")
    ]
    return {"count": len(decisions), "decisions": decisions[:limit]}


@app.post("/ai-council/preview", dependencies=[_AuthDep])
def ai_council_preview(payload: dict):
    return runtime.ai_council_preview(payload)


@app.get("/vector-memory/status", dependencies=[_AuthDep])
def vector_memory_status():
    """Is RAG memory (agents/vector_memory.py's VectorMemoryStore) actually
    persisted to Qdrant, or in-memory-only (wiped on every restart)? See
    trading_platform/agents/vector_memory.py's qdrant_status()."""
    return runtime.vector_memory_status()


@app.get("/ai-council/skill-eval", dependencies=[_AuthDep])
def ai_council_skill_eval(limit: int = 500):
    """Does the council's own confidence actually predict trade quality? Pure
    data correlation (trace_id join, no LLM calls), so unlike a RAG/agent
    generation eval this is fast enough to serve synchronously. See
    governance/eval_harness.py for the shared logic and why this currently
    reports a structural (not "insufficient data") finding on this
    deployment."""
    from trading_platform.governance.eval_harness import evaluate_council_skill

    traces = list(runtime.trace_store.iter_recent(limit))
    decisions_raw = [t.get("agent_outputs", []) for t in traces if t.get("agent_outputs")]
    try:
        sql = "SELECT trace_id, underlying, won, pnl_pct, quality, regime, ts FROM reflections ORDER BY id DESC LIMIT ?"
        if runtime.db._mode == "postgres":
            sql = sql.replace("?", "%s")
        with runtime.db._cursor() as cur:
            cur.execute(sql, (limit,))
            from trading_platform.data.persistence import _row_to_dict
            reflections = [_row_to_dict(cur, row) for row in cur.fetchall()]
    except Exception as exc:
        reflections = []
        note_swallowed("api.council_skill_eval_reflections", exc)
    return evaluate_council_skill(decisions_raw, reflections)


# ── Runtime monitor (24/7 local-model observability) ────────────────────────────

@app.get("/monitor/runtime-digest")
def monitor_runtime_digest(limit: int = 20):
    return {"digests": runtime.db.recent_monitor_digests(limit=limit)}


# ── Daily AI review & tuning advisor ─────────────────────────────────────────────

@app.get("/ai-council/daily-review")
def ai_council_daily_review(review_date: str | None = None):
    from datetime import date as _date
    parsed = _date.fromisoformat(review_date) if review_date else None
    review = runtime.daily_ai_review(parsed)
    if review is None:
        raise HTTPException(status_code=404, detail="no review recorded for that date")
    return review


@app.post("/ai-council/daily-review/run", dependencies=[_AuthDep])
def ai_council_daily_review_run():
    """Manually trigger the post-market review (normally run by daily_scheduler.py
    at 15:40 IST) — useful for testing without waiting for market close."""
    return runtime.run_daily_ai_review()


@app.get("/ai-council/tuning-suggestions")
def ai_council_tuning_suggestions(status: str | None = "pending", limit: int = 50):
    return {"suggestions": runtime.tuning_suggestions(status=status, limit=limit)}


@app.post("/ai-council/tuning-suggestions/{suggestion_id}/approve", dependencies=[_AuthDep])
def approve_tuning_suggestion(suggestion_id: int):
    if not runtime.set_tuning_suggestion_status(suggestion_id, "approved"):
        raise HTTPException(status_code=404, detail="suggestion not found")
    return {"id": suggestion_id, "status": "approved"}


@app.post("/ai-council/tuning-suggestions/{suggestion_id}/reject", dependencies=[_AuthDep])
def reject_tuning_suggestion(suggestion_id: int):
    if not runtime.set_tuning_suggestion_status(suggestion_id, "rejected"):
        raise HTTPException(status_code=404, detail="suggestion not found")
    return {"id": suggestion_id, "status": "rejected"}


# ── Strategy/edge research assistant (idea generation only — never self-validated) ──

@app.post("/research/generate-hypotheses", dependencies=[_AuthDep])
def research_generate_hypotheses():
    return runtime.generate_strategy_hypotheses()


@app.get("/research/hypotheses")
def research_hypotheses(status: str | None = "proposed", limit: int = 50):
    return {"hypotheses": runtime.strategy_hypotheses(status=status, limit=limit)}


@app.post("/research/hypotheses/{hypothesis_id}/mark-tested", dependencies=[_AuthDep])
def research_mark_hypothesis_tested(hypothesis_id: int, payload: dict):
    validation_run_id = str(payload.get("validation_run_id", ""))
    validation_verdict = str(payload.get("validation_verdict", ""))
    if not validation_verdict:
        raise HTTPException(status_code=400, detail="validation_verdict is required")
    if not runtime.mark_hypothesis_tested(hypothesis_id, validation_run_id, validation_verdict):
        raise HTTPException(status_code=404, detail="hypothesis not found")
    return {"id": hypothesis_id, "status": "tested", "validation_verdict": validation_verdict}


# ── Neural Lab ─────────────────────────────────────────────────────────────────

@app.get("/neural/status")
def neural_status():
    return runtime.neural_status()


@app.get("/neural/meta-labeler")
def meta_labeler_status():
    return runtime.meta_labeler_status()


@app.get("/paper/learning-journal", dependencies=[_AuthDep])
def paper_learning_journal(limit: int = 50, trace_id: str | None = None):
    return runtime.paper_learning_journal_status(limit=limit, trace_id=trace_id)


@app.post("/neural/predict-preview", dependencies=[_AuthDep])
def neural_predict_preview(payload: dict):
    return runtime.neural_predict_preview(payload)


@app.post("/neural/reload-models", dependencies=[_AuthDep])
def neural_reload_models():
    """Re-load return_forecaster / intraday_forecaster artifacts from disk
    into the running process, without a container restart. Called by
    scripts/daily_scheduler.py right after a nightly retrain saves a new
    validated artifact (see IMPLEMENTATION_STATUS.md, Section 21A)."""
    return runtime.reload_neural_models()


# ── Daily learning report (implementation prompt Section 21J) ──────────────────

@app.get("/learning/daily-report", dependencies=[_AuthDep])
def daily_learning_report(session_date: str | None = None):
    parsed = date.fromisoformat(session_date) if session_date else None
    return runtime.daily_learning_report(parsed)


@app.get("/learning/runs", dependencies=[_AuthDep])
def learning_runs(job_name: str | None = None, limit: int = 50):
    """Durable learning-run history (Section 21B) — one row per (job, IST
    trading session date), across multiple days (daily-report above only
    covers one)."""
    return runtime.learning_runs(job_name=job_name, limit=limit)


# ── Goal Governor ──────────────────────────────────────────────────────────────

@app.get("/goal-governor/status")
def goal_governor_status():
    return runtime.goal_governor_status()


# ── Policy management ──────────────────────────────────────────────────────────

@app.get("/policies", dependencies=[_AuthDep])
def list_policies():
    return runtime.list_policies()


@app.post("/policies/promote", dependencies=[_AuthDep])
def promote_policy(payload: dict):
    result = runtime.promote_policy(payload)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)
    return result


@app.post("/policies/rollback", dependencies=[_AuthDep])
def rollback_policy(payload: dict):
    result = runtime.rollback_policy(payload)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)
    return result


# ── Validation gates + strategy promotion ladder (REDESIGN §5) ────────────────

@app.get("/execution/tca", dependencies=[_AuthDep])
def execution_tca(limit: int = 100):
    """Transaction Cost Analysis over recent fills (REDESIGN §6.4)."""
    return runtime.transaction_cost_analysis(limit=limit)


@app.get("/backtests/gates", dependencies=[_AuthDep])
def backtest_gates(
    strategy_id: str | None = None,
    backtest_id: str | None = None,
    limit: int = 50,
):
    return runtime.backtest_gate_results(
        strategy_id=strategy_id, backtest_id=backtest_id, limit=limit,
    )


@app.get("/research/symbols", dependencies=[_AuthDep])
def research_symbols():
    """Symbols with cached deep daily history available for charting.

    The repo holds ~14 MB of real Angel One daily history (44 symbols x ~7yrs)
    in data/historical/*__ONE_DAY_deep.csv, fetched for the backtests. It had
    NO read endpoint, so the UI could not plot any of it — the dashboard was
    charting only live portfolio snapshots (a flat line, since paper trading
    has 0 fills) while the genuinely rich dataset sat unreachable on disk.
    """
    return runtime.research_symbols()


@app.get("/research/candles/{symbol}", dependencies=[_AuthDep])
def research_candles(symbol: str, limit: int = 500):
    """Daily OHLC for one cached symbol, oldest-first, capped at `limit`."""
    return runtime.research_candles(symbol, limit=limit)


@app.get("/research/premium-status")
def research_premium_status():
    """Each index's current vol-selling premium (implied - realized vol) and
    whether it's currently rich vs. the threshold the 2026-09-19 walk-forward
    research found useful. REPORTING ONLY — refreshed once daily by
    daily_scheduler.py's premium_monitor_update job; nothing on the order-
    submission path reads this. Public (no auth) like /health, since it
    carries no account data."""
    return runtime.premium_monitor_status()


@app.get("/strategies/promotions", dependencies=[_AuthDep])
def strategy_promotions():
    return runtime.strategy_promotions()


@app.post("/strategies/promote", dependencies=[_AuthDep])
def promote_strategy(payload: dict):
    result = runtime.promote_strategy(payload)
    if not result.get("promoted"):
        raise HTTPException(status_code=400, detail=result)
    return result


@app.post("/strategies/gate-waiver", dependencies=[_AuthDep])
def grant_strategy_gate_waiver(payload: dict):
    """Record an explicit, audited waiver letting a strategy onto the PAPER
    rung without backtest-gate evidence. Requires a reason; live rungs can
    never be waived. See StrategyPromotionService.grant_gate_waiver."""
    try:
        return runtime.grant_strategy_gate_waiver(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/strategies/gate-waiver/{strategy_id}", dependencies=[_AuthDep])
def revoke_strategy_gate_waiver(strategy_id: str):
    return runtime.revoke_strategy_gate_waiver(strategy_id)


@app.post("/strategies/rollback", dependencies=[_AuthDep])
def rollback_strategy(payload: dict):
    result = runtime.rollback_strategy(payload)
    if not result.get("rolled_back"):
        raise HTTPException(status_code=400, detail=result)
    return result


# ── MARL lab endpoints ─────────────────────────────────────────────────────────

@app.get("/marl/status")
def marl_status():
    return runtime.marl_status()


@app.post("/marl/advisory-preview", dependencies=[_AuthDep])
def marl_advisory_preview(payload: dict):
    return runtime.marl_advisory_preview(payload)


# ── Master Orchestrator endpoints ─────────────────────────────────────────────

@app.get("/orchestrator/stats")
def orchestrator_stats():
    """Overall orchestrator performance: RAG patterns, profit guard, reflection."""
    orch = getattr(runtime, "master_orchestrator", None)
    if orch is None:
        return {"error": "orchestrator_not_initialised"}
    return orch.stats()


@app.get("/orchestrator/profit-guard")
def orchestrator_profit_guard(underlying: str | None = None):
    """Rolling win rate and consecutive loss counts per underlying."""
    orch = getattr(runtime, "master_orchestrator", None)
    if orch is None:
        return {"error": "orchestrator_not_initialised"}
    return orch.profit_guard_stats(underlying)


@app.get("/orchestrator/reflections", dependencies=[_AuthDep])
def orchestrator_reflections(limit: int = 20):
    """Most recent post-trade reflection records with agent weight deltas."""
    orch = getattr(runtime, "master_orchestrator", None)
    if orch is None:
        return {"reflections": []}
    return {"reflections": orch.recent_reflections(limit)}


@app.post("/orchestrator/preview", dependencies=[_AuthDep])
async def orchestrator_preview(payload: dict):
    """Run the full orchestrator pipeline for one underlying (preview only — no order submission)."""
    orch = getattr(runtime, "master_orchestrator", None)
    if orch is None:
        raise HTTPException(status_code=503, detail="orchestrator_not_initialised")
    underlying = payload.get("underlying", "NIFTY")
    symbol_universe = payload.get("symbol_universe", [underlying])
    execution_mode = payload.get("execution_mode", runtime.execution_mode.value)
    state = await orch.run(
        underlying=underlying,
        symbol_universe=symbol_universe,
        execution_mode=execution_mode,
    )
    return state.to_summary()


@app.post("/orchestrator/reflect", dependencies=[_AuthDep])
async def orchestrator_reflect(payload: dict):
    """Feed a trade outcome into the reflection engine to update agent weights."""
    orch = getattr(runtime, "master_orchestrator", None)
    if orch is None:
        raise HTTPException(status_code=503, detail="orchestrator_not_initialised")
    from trading_platform.orchestrator.state import OrchestratorState, AgentVoteSummary
    # Reconstruct a minimal state for reflection
    crew_votes_raw = payload.get("crew_votes", [])
    crew_votes = [
        AgentVoteSummary(
            agent_name=v.get("agent_name", "unknown"),
            action=v.get("action", "HOLD"),
            confidence=float(v.get("confidence", 0.5)),
            reasoning=v.get("reasoning", ""),
            weight=float(v.get("weight", 1.0)),
        )
        for v in crew_votes_raw
    ]
    state = OrchestratorState(
        trace_id=payload.get("trace_id", "manual"),
        underlying=payload.get("underlying", ""),
        crew_votes=crew_votes,
        crew_consensus=float(payload.get("crew_consensus", 0.5)),
        regime=payload.get("regime", "unknown"),
        market_features=payload.get("market_features", {}),
    )
    reflection = await orch.reflect_on_outcome(
        state=state,
        pnl_pct=float(payload.get("pnl_pct", 0.0)),
        action_taken=payload.get("action_taken", "HOLD"),
    )
    return reflection
