from __future__ import annotations

"""Autonomous trading agent — runs the full pipeline every scan_interval seconds.

Pipeline per cycle:
  1. Market hours check — skip if closed / entry not allowed
  2. Sync live tick prices → exit manager marks
  3. Decision pipeline scan for all underlyings
  4. Auto-enqueue every approved, non-duplicate candidate
  5. Publish activity summary to event bus → WebSocket → dashboard

Pre-market (09:00 IST):  refresh instruments + start live feed
EOD (15:25 IST):         square-off all open positions
"""

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, timedelta
from typing import TYPE_CHECKING

from trading_platform.agent.market_hours import (
    is_chain_snapshot_window,
    is_entry_allowed,
    is_eod_squareoff,
    is_mcx_entry_allowed,
    is_mcx_eod_squareoff,
    is_premarket,
    is_trading_day,
    market_status,
    now_ist,
    seconds_to_mcx_open,
    seconds_to_next_open,
)
from trading_platform.data.live_feed import resolve_underlying_reference_tick
from trading_platform.domain.enums import OrderPriority, OrderType, ProductType, Segment
from trading_platform.domain.models import OrderIntent

if TYPE_CHECKING:
    from trading_platform.api.runtime import TradingRuntime

logger = logging.getLogger(__name__)

# ── Equity underlyings (NSE/BSE F&O) — session 09:15–15:20 IST ───────────────
EQUITY_UNDERLYINGS = [
    # NSE Indices (F&O on NFO — weekly expiry Thursday)
    "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY",
    # BSE Indices (F&O on BFO — SENSEX weekly Friday, BANKEX weekly Monday)
    "SENSEX", "BANKEX",
    # ── Nifty 50 equities with F&O ───────────────────────────────────────────
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "SBIN",
    "WIPRO", "KOTAKBANK", "AXISBANK", "MARUTI", "SUNPHARMA",
    # TATAMOTORS demerged (Oct 2025) into TMPV (passenger vehicles, keeps the
    # original NSE token 3456) and TMCV (commercial vehicles) — "TATAMOTORS"
    # no longer exists as a listing. Confirmed 2026-07-29: absent from the
    # entire 115k-instrument Angel One master (cash/futures/options all
    # empty), which was silently degrading every scan to a synthetic-data
    # fallback. Using TMPV to match LIVE_FEED_DEFAULT_SYMBOLS' existing choice.
    "TMPV", "BAJFINANCE", "HINDUNILVR", "BHARTIARTL", "NTPC",
    # LTIM removed 2026-07-29: confirmed absent from the raw Angel One
    # instrument master under this or any related name (LTI/MINDTREE/INDTREE
    # all checked) — genuinely no tradeable contract upstream right now, not
    # a lookup bug in this codebase. Re-add if/when Angel One's feed lists it
    # again; scanning it meanwhile only produced synthetic-data-only decisions.
    "ASIANPAINT", "ONGC", "POWERGRID", "TITAN",
    "ITC", "LT", "HCLTECH", "M&M", "COALINDIA",
    "HEROMOTOCO", "HINDALCO", "JSWSTEEL", "ULTRACEMCO", "GRASIM",
    "BPCL", "CIPLA", "DRREDDY", "EICHERMOT",
    # ── Nifty 100 additions ───────────────────────────────────────────────────
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "TATACONSUM", "TRENT",
    "BAJAJFINSV", "DIVISLAB", "SHRIRAMFIN",
]

# ── MCX commodity underlyings — session 09:00–23:25 IST ──────────────────────
COMMODITY_UNDERLYINGS = [
    "GOLD", "GOLDM",            # precious metals
    "SILVER", "SILVERMIC",
    "CRUDEOIL", "CRUDEOILM",    # energy
    "NATURALGAS",
    "COPPER", "ZINC", "NICKEL", # base metals
]

# Optional env override to narrow the scan universe (comma-separated symbols).
# Focuses the agent where the edge actually is (index options) and slashes the
# Angel One candle rate-limit pressure that otherwise forces synthetic-data
# fallbacks. Unset => full default universe (backward compatible). Symbols are
# partitioned into equity/commodity by the known commodity set so session hours
# still apply correctly; a symbol not in the commodity set is treated as equity.
_scan_override = os.getenv("AGENT_SCAN_UNDERLYINGS", "").strip()
if _scan_override:
    _wanted = [s.strip().upper() for s in _scan_override.split(",") if s.strip()]
    _commodity_set = set(COMMODITY_UNDERLYINGS)
    COMMODITY_UNDERLYINGS = [s for s in _wanted if s in _commodity_set]
    EQUITY_UNDERLYINGS = [s for s in _wanted if s not in _commodity_set]

SCAN_UNDERLYINGS = EQUITY_UNDERLYINGS + COMMODITY_UNDERLYINGS
COMMODITY_SET = set(COMMODITY_UNDERLYINGS)

# Options-chain snapshot: NIFTY + BANKNIFTY only (the two liquid weekly-options
# indices short-vol already trades) — FINNIFTY's ATM IV already fails to
# compute in the live short-vol path ("illiquid ATM"), so its chain would be
# mostly empty rows, not worth the extra rate-limited calls.
CHAIN_SNAPSHOT_UNDERLYINGS = ["NIFTY", "BANKNIFTY"]
DEFAULT_SCAN_INTERVAL = 300   # 5 minutes
MIN_SCAN_INTERVAL = 30        # 30 seconds (frontend can lower for demo)
LOOKBACK_DAYS = 60


@dataclass
class AgentCycleResult:
    ts: str
    market_status: str
    underlyings_scanned: list[str]
    total_candidates: int
    approved: int
    rejected: int
    enqueued: int
    skipped_existing: int
    regimes: dict[str, str]
    signals: list[dict]
    errors: list[str]
    duration_ms: int
    suppressed_policy: int = 0


@dataclass
class AgentState:
    running: bool = False
    scan_interval: int = DEFAULT_SCAN_INTERVAL
    scan_count: int = 0
    enqueued_total: int = 0
    last_cycle: AgentCycleResult | None = None
    last_cycle_ts: str | None = None
    premarket_done: bool = False
    premarket_date: date | None = None
    eod_done: bool = False
    mcx_eod_done: bool = False
    chain_snapshot_done: bool = False
    chain_snapshot_date: date | None = None
    shortvol_entry_date: date | None = None
    canary_date: date | None = None
    # Per-index options-canary completion: underlying -> date it last fired, so
    # the heartbeat covers EVERY configured index once a day (options in all
    # indices) and a transient early-session failure for one index retries later.
    canary_done_underlyings: dict[str, date] = field(default_factory=dict)
    commodity_canary_date: date | None = None
    started_at: str | None = None
    activity_log: list[dict] = field(default_factory=list)
    last_shortvol_entry: dict | None = None


class TradingAgent:
    """Fully autonomous trading agent running inside the FastAPI event loop."""

    def __init__(self, runtime: "TradingRuntime", scan_interval: int = DEFAULT_SCAN_INTERVAL) -> None:
        self._runtime = runtime
        self._state = AgentState(scan_interval=max(scan_interval, MIN_SCAN_INTERVAL))
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    # ──────────────────────────────────────────────────────────────── lifecycle

    def start(self, scan_interval: int | None = None) -> dict:
        if self._state.running:
            return self.status()
        if scan_interval is not None:
            self._state.scan_interval = max(scan_interval, MIN_SCAN_INTERVAL)
        self._state.running = True
        self._state.premarket_done = False
        self._state.eod_done = False
        self._state.mcx_eod_done = False
        self._state.started_at = datetime.now(timezone.utc).isoformat()
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name="trading-agent")
        logger.info("TradingAgent started (interval=%ds)", self._state.scan_interval)
        self._publish("agent.started", {"scan_interval": self._state.scan_interval})
        return self.status()

    def stop(self) -> dict:
        if not self._state.running:
            return self.status()
        self._state.running = False
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("TradingAgent stopped")
        self._publish("agent.stopped", {})
        return self.status()

    def set_interval(self, seconds: int) -> dict:
        self._state.scan_interval = max(seconds, MIN_SCAN_INTERVAL)
        return self.status()

    def status(self) -> dict:
        now = now_ist()
        s = self._state
        return {
            "running": s.running,
            "scan_interval": s.scan_interval,
            "scan_count": s.scan_count,
            "enqueued_total": s.enqueued_total,
            "directional_execution_enabled": os.getenv("AGENT_DIRECTIONAL_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"},
            "last_shortvol_entry": s.last_shortvol_entry,
            "started_at": s.started_at,
            "market_status": market_status(now),
            "ist_time": now.strftime("%H:%M:%S"),
            "is_trading_day": is_trading_day(now.date()),
            "last_cycle": self._cycle_to_dict(s.last_cycle) if s.last_cycle else None,
            "activity_log": s.activity_log[-30:],
        }

    # ──────────────────────────────────────────────────────────────── main loop

    async def _run(self) -> None:
        try:
            while self._state.running:
                await self._tick()
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._state.scan_interval,
                    )
                    break  # stop event fired
                except asyncio.TimeoutError:
                    pass   # normal — next scan cycle
        except asyncio.CancelledError:
            raise  # must propagate so the task is correctly marked cancelled
        except Exception as exc:
            logger.error("TradingAgent fatal error: %s", exc, exc_info=True)
        finally:
            self._state.running = False

    async def _tick(self) -> None:
        now = now_ist()
        ms = market_status(now)
        self._log_activity(f"Tick — market: {ms}")

        # Reset premarket flag on a new trading day so the routine re-runs each morning
        today = now.date()
        if self._state.premarket_date != today:
            self._state.premarket_done = False
            self._state.premarket_date = today
        if self._state.chain_snapshot_date != today:
            self._state.chain_snapshot_done = False
            self._state.chain_snapshot_date = today

        # Pre-market routine
        if is_premarket(now) and not self._state.premarket_done:
            await self._premarket_routine()
            self._state.premarket_done = True
            return

        # Equity EOD square-off (15:25–15:30 IST)
        if is_eod_squareoff(now) and not self._state.eod_done:
            await self._eod_routine()
            self._state.eod_done = True
            return

        # Reset equity EOD flag once the window passes
        if not is_eod_squareoff(now):
            self._state.eod_done = False

        # MCX commodity EOD square-off (23:25–23:30 IST)
        if is_mcx_eod_squareoff(now) and not self._state.mcx_eod_done:
            await self._mcx_eod_routine()
            self._state.mcx_eod_done = True
            return

        if not is_mcx_eod_squareoff(now):
            self._state.mcx_eod_done = False

        # Options-chain EOD snapshot (15:10-15:20 IST) — forward data collection
        # for strategies not testable yet (skew, term structure, dispersion).
        # Best-effort only: never allowed to affect the money-path scan below.
        if is_chain_snapshot_window(now) and not self._state.chain_snapshot_done:
            await self._chain_snapshot_routine()
            self._state.chain_snapshot_done = True
            return

        # Determine which markets are open right now
        equity_open = is_entry_allowed(now)
        mcx_open = is_mcx_entry_allowed(now)

        if not equity_open and not mcx_open:
            # Wake for 09:00 (pre-market routine and MCX open), not 09:15: aiming
            # at the equity open slept straight through the 15-minute pre-market
            # window on most days, so its routine rarely ran (found 2026-12-24).
            wait = min(seconds_to_mcx_open(now), seconds_to_next_open(now))
            self._log_activity(f"Market {ms} — sleeping until next open ({wait/3600:.1f}h)")
            # Sleep inside _tick() for up to 30 minutes so the outer _run() loop
            # does not wake every scan_interval (5 min) over weekends and holidays.
            # We still wake at least every 30 min to check for stop events and MCX opens.
            _closed_sleep = min(wait, 1800.0)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=_closed_sleep)
            except asyncio.TimeoutError:
                pass
            return

        # ── Feed watchdog: the tick feed does not survive container restarts
        # (it lives in-process) and a dead feed silently starves every decision
        # of prices. If a session is open and the feed is not running, restart
        # it here instead of waiting for a human to notice.
        try:
            if not bool(self._runtime.live_feed.snapshot().get("running", False)):
                self._runtime.start_live_feed()
                self._log_activity("FEED WATCHDOG: live feed was down — restarted")
        except Exception as _feed_err:
            logger.warning("Feed watchdog error: %s", _feed_err)

        # Filter underlyings to whichever session(s) are active
        active_underlyings = []
        if equity_open:
            active_underlyings.extend(EQUITY_UNDERLYINGS)
        if mcx_open:
            active_underlyings.extend(COMMODITY_UNDERLYINGS)

        # Ensure all scan underlyings are subscribed to the live feed.
        # The pre-market routine expands subscriptions at 09:00 IST, but if
        # the agent started after market open that expansion was skipped.
        try:
            subscribed = set(self._runtime.live_feed.subscribed_symbols())
            missing = [s for s in active_underlyings if s not in subscribed]
            if missing:
                # Resolve through the same logic /feed/start uses, not a bare
                # add_subscriptions(missing) — a bare commodity name like "GOLD"
                # can match a non-tradable reference entry in the instrument
                # master (NCDEX COMDTY, fake non-numeric token) instead of the
                # real MCX futures contract, subscribing a symbol that never
                # ticks while "missing" keeps re-triggering every cycle
                # (confirmed 2026-07-28: GOLD/GOLDM/CRUDEOIL/CRUDEOILM/
                # NATURALGAS all did this).
                resolved = self._runtime._live_feed_service._resolve_feed_symbols(missing)
                if resolved:
                    self._runtime.live_feed.add_subscriptions(resolved)
                    self._log_activity(f"Live feed expanded: +{len(resolved)} symbols subscribed")
        except Exception as _expand_err:
            logger.warning("Live feed expansion error: %s", _expand_err)

        active_underlyings = self._filter_stale_underlyings(active_underlyings)
        if not active_underlyings:
            self._log_activity("No fresh live ticks available for active session — scan skipped", level="error")
            return

        # Weekly short-vol condor auto-entry (opt-in; VRP + chain-width gated).
        # Runs at most once per trading day when the entry window is open.
        if equity_open:
            await self._maybe_enter_short_vol(now)
            await self._maybe_fire_options_canary(now)

        # MCX commodity options path (session 09:00–23:25 IST). The index
        # short-vol/canary above are gated on equity hours; commodities trade
        # far later, so the commodity heartbeat fires on the MCX session instead.
        if mcx_open:
            await self._maybe_fire_commodity_canary(now)

        # Exit management for ANY open option structure (index + commodity) runs
        # once whenever a market is open — find_open_structures() is
        # underlying-agnostic, so this covers both without double-evaluating.
        if equity_open or mcx_open:
            await self._maybe_exit_short_vol(now)

        # Main trading cycle — orchestrated (profit-first) path
        await self._orchestrated_scan_and_execute(active_underlyings)

    async def _maybe_enter_short_vol(self, now: datetime) -> None:
        executor = getattr(self._runtime, "short_vol_executor", None)
        if executor is None:
            self._state.last_shortvol_entry = {"at": now.isoformat(), "ran": False, "reason": "short-vol executor unavailable"}
            return
        # Continuous mode: the vol edge (condor/put-spread/call-spread) is the
        # profitable trade source, so enter it whenever VRP is rich and a slot is
        # free — auto-rolling the validated weekly structures rather than firing
        # only on Mondays. The per-(underlying,expiry) open guard + min-DTE filter
        # keep quality; the VRP + Kelly + final risk gate still decide each order.
        continuous = os.getenv("SHORTVOL_CONTINUOUS", "false").strip().lower() in {"1", "true", "yes", "on"}
        today = now.date()
        if not continuous:
            if self._state.shortvol_entry_date == today:
                return
            if not executor.is_entry_window(now):
                return
        try:
            result = await executor.auto_enter(now)
        except Exception as exc:
            logger.warning("short-vol auto-entry error: %s", exc)
            self._state.last_shortvol_entry = {"at": now.isoformat(), "ran": False, "reason": f"error: {exc}"}
            return
        self._state.last_shortvol_entry = {
            "at": now.isoformat(),
            "ran": bool(result.get("ran")),
            "reason": result.get("reason"),
            "results": result.get("results", [])[:20],
        }
        if not result.get("ran"):
            return
        if not continuous:
            self._state.shortvol_entry_date = today
        submitted = [r for r in result.get("results", []) if r.get("submitted")]
        if not submitted and continuous:
            # logger.warning here previously relied on Python's logging
            # last-resort stderr handler for visibility, but nothing in this
            # package calls logging.basicConfig and no handler was actually
            # attached — confirmed 2026-08-03 by grepping a full live session's
            # container logs for this exact message: zero matches across 4
            # scan cycles despite the code running every time. Route through
            # _log_activity instead — the same mechanism "Scan #N" and
            # "ORCHESTRATOR SKIP" already use, proven to surface in
            # /agent/status — so each cycle's short-vol verdict (and why) is
            # actually visible without querying /short-vol/preview separately.
            reasons = "; ".join(
                f"{r.get('underlying', '?')}:{r.get('structure', '?')} {r.get('reason', 'no reason given')}"
                for r in result.get("results", [])
            )
            self._log_activity(f"SHORT-VOL: no entry this cycle — {reasons}")
            return   # nothing new to enter this scan — stay quiet
        self._log_activity(
            f"SHORT-VOL auto-entry: {len(submitted)} structure(s) submitted "
            f"of {len(result.get('results', []))} slot(s)"
        )
        self._publish("agent.short_vol_auto_entry", {
            "ts": now_ist().isoformat(), "result": result,
        })

    def _options_canary_underlyings(self) -> list[str]:
        """The indices the options canary covers each day. OPTIONS_CANARY_UNDERLYINGS
        (CSV) lists them so the heartbeat proves the options path across ALL indices;
        falls back to the single OPTIONS_CANARY_UNDERLYING for back-compat."""
        import os as _os
        raw = _os.getenv("OPTIONS_CANARY_UNDERLYINGS", "").strip()
        if raw:
            return [u.strip().upper() for u in raw.split(",") if u.strip()]
        return [_os.getenv("OPTIONS_CANARY_UNDERLYING", "NIFTY").strip().upper()]

    async def _maybe_fire_options_canary(self, now: datetime) -> None:
        """Once-a-day options-pipeline heartbeat (OPTIONS_CANARY_ENABLED) across
        EVERY configured index. Places one small, defined-risk long straddle per
        index per trading day so the full options path (chain -> multi-leg -> OMS
        -> fill -> exit -> dashboard) is proven live for options in ALL indices.
        Each index is tracked independently, with a no-stack guard, so a transient
        early-session failure for one index still retries later today and an index
        with a structure already open is skipped. Isolated from the ML learning
        loop and from short_vol's stats (see runtime.place_options_canary +
        _on_fill). Not a strategy, not edge — a deliberate plumbing test."""
        import os as _os
        if _os.getenv("OPTIONS_CANARY_ENABLED", "false").strip().lower() not in {"1", "true", "yes", "on"}:
            return
        today = now.date()
        ex = getattr(self._runtime, "short_vol_executor", None)
        for underlying in self._options_canary_underlyings():
            if self._state.canary_done_underlyings.get(underlying) == today:
                continue
            # No-stack guard: skip if a prior defined-risk structure for this
            # underlying is still open (e.g. placed manually, or yesterday's that
            # has not yet expired/closed). Mark done for today so we don't re-check
            # every cycle; it re-fires once that structure closes on a later day.
            try:
                if ex is not None and ex.has_open_condor(underlying):
                    self._state.canary_done_underlyings[underlying] = today
                    self._log_activity(
                        f"OPTIONS CANARY: standing down for {underlying} — a prior "
                        f"defined-risk structure is still open (no-stack guard)"
                    )
                    continue
            except Exception as exc:
                logger.warning("options-canary open-position check failed (%s): %s", underlying, exc)
            try:
                result = await self._runtime.place_options_canary(underlying)
            except Exception as exc:
                logger.warning("options-canary error (%s): %s", underlying, exc)
                continue
            # Only mark done once it actually submitted, so a transient
            # chain-unavailable early in the session can still fire later today.
            if result.get("submitted"):
                self._state.canary_done_underlyings[underlying] = today
                self._log_activity(
                    f"OPTIONS CANARY: {result.get('structure')} {result.get('underlying')} "
                    f"submitted ({result.get('lots')} lot) — plumbing heartbeat"
                )
            else:
                self._log_activity(
                    f"OPTIONS CANARY: {underlying} not placed this cycle — "
                    f"{result.get('reason', 'unknown')}",
                    level="error",
                )

    async def _maybe_fire_commodity_canary(self, now: datetime) -> None:
        """Once-a-day MCX commodity options heartbeat (COMMODITY_CANARY_ENABLED).
        The index canary above is gated on equity hours; commodities trade the
        full MCX session (09:00–23:25 IST), so this fires there instead. Places
        one small defined-risk commodity-option structure (long straddle: BUY
        call + BUY put at ATM, max loss = premium paid, NO short leg) so the whole
        commodity options path (chain -> multi-leg -> OMS -> fill -> exit ->
        dashboard) is proven live each trading day. Reuses place_options_canary
        (underlying-agnostic build). Labelled 'commodity_canary' -> excluded from
        the ML learning loop and from short_vol stats (runtime._on_fill). It is
        NOT a strategy and NOT edge — a deliberate plumbing test. PAPER only."""
        import os as _os
        if _os.getenv("COMMODITY_CANARY_ENABLED", "false").strip().lower() not in {"1", "true", "yes", "on"}:
            return
        if self._state.commodity_canary_date == now.date():
            return
        underlying = _os.getenv("COMMODITY_CANARY_UNDERLYING", "CRUDEOILM").strip().upper()
        # Never stack on an existing open position for this underlying (e.g. one
        # placed manually via POST /execution/options-canary earlier today).
        ex = getattr(self._runtime, "short_vol_executor", None)
        try:
            if ex is not None and ex.has_open_condor(underlying):
                self._state.commodity_canary_date = now.date()
                self._log_activity(
                    f"COMMODITY CANARY: standing down for {underlying} — a prior "
                    f"defined-risk structure is still open (no-stack guard); "
                    f"plumbing already proven, will re-fire once it closes"
                )
                return
        except Exception as exc:
            logger.warning("commodity-canary open-position check failed: %s", exc)
        lots = max(1, int(_os.getenv("COMMODITY_CANARY_LOTS", "1")))
        try:
            result = await self._runtime.place_options_canary(
                underlying, strategy_name="commodity_canary", lots=lots,
            )
        except Exception as exc:
            logger.warning("commodity-canary error: %s", exc)
            return
        # Only mark done once it actually submitted, so a transient
        # chain-unavailable early in the session can still fire later today.
        if result.get("submitted"):
            self._state.commodity_canary_date = now.date()
            self._log_activity(
                f"COMMODITY CANARY: {result.get('structure')} {result.get('underlying')} "
                f"submitted ({result.get('lots')} lot) — MCX plumbing heartbeat"
            )
        else:
            self._log_activity(
                f"COMMODITY CANARY: not placed this cycle — {result.get('reason', 'unknown')}",
                level="error",
            )

    async def _maybe_exit_short_vol(self, now: datetime) -> None:
        """Active profit-target/stop-loss exit for open short-vol structures,
        evaluated every cycle. The per-leg ExitPlan's EXPIRY trigger (see the
        multi-leg branch in runtime._on_fill) is the backstop if this never
        fires — holding to expiry is safe for a defined-risk, cash-settled
        index condor either way."""
        executor = getattr(self._runtime, "short_vol_executor", None)
        if executor is None:
            return
        try:
            structures = executor.find_open_structures()
        except Exception as exc:
            logger.warning("short-vol exit-evaluation error: %s", exc)
            return
        if not structures:
            return
        holding: list[str] = []
        for s in structures:
            underlying, expiry, positions = s["underlying"], s["expiry"], s["positions"]
            try:
                verdict = executor.evaluate_exit(underlying, expiry, positions)
            except Exception as exc:
                logger.warning("short-vol exit evaluation failed for %s %s: %s", underlying, expiry, exc)
                continue
            if verdict.get("action") != "close":
                holding.append(f"{underlying}:{expiry.isoformat()} {verdict.get('reason', 'holding')}")
                continue
            try:
                await executor.close_structure(underlying, expiry, positions, verdict.get("reason", ""))
            except Exception as exc:
                logger.warning("short-vol close failed for %s %s: %s", underlying, expiry, exc)
                continue
            self._log_activity(
                f"SHORT-VOL EXIT: {underlying} {expiry.isoformat()} closed — {verdict.get('reason', '')}"
            )
        if holding:
            self._log_activity(f"SHORT-VOL EXIT: holding — {'; '.join(holding)}")

    # ──────────────────────────────────────────────────────────────── routines

    async def _premarket_routine(self) -> None:
        self._log_activity("PRE-MARKET: preparing instruments + starting live feed")
        # Reset the session-start equity baseline each morning so the daily-loss
        # circuit breaker measures today's loss, not cumulative multi-day loss.
        # force_fresh=True: this genuinely is the start of a new trading day,
        # so always compute (and persist) a fresh MARKED baseline rather than
        # cost-basis equity — audit_results/2026-09-13/AUDIT_REPORT.md
        # finding #7; see TradingRuntime._establish_session_baseline.
        try:
            self._runtime._establish_session_baseline(force_fresh=True)
        except Exception as _exc:
            logger.warning("Could not reset session_start_equity: %s", _exc)
        try:
            if self._runtime.settings.angel_one_configured:
                if self._runtime.settings.premarket_refresh_instruments:
                    await asyncio.to_thread(self._runtime.refresh_angel_one_instruments)
                else:
                    try:
                        await asyncio.to_thread(self._runtime.load_cached_angel_one_instruments)
                    except FileNotFoundError:
                        await asyncio.to_thread(self._runtime.refresh_angel_one_instruments)
                count = len(self._runtime.instrument_master.instruments)
                source = "Angel One refresh" if self._runtime.settings.premarket_refresh_instruments else "cached Angel One master"
                self._log_activity(f"Instruments loaded from {source} ({count} instruments loaded)")

            # Stop existing feed so we can resubscribe with fresh tokens
            self._runtime.live_feed.stop()
            await asyncio.sleep(1)

            requested_symbols = list(self._runtime.settings.live_feed_default_symbols) or SCAN_UNDERLYINGS[:10]
            result = self._runtime.start_live_feed(symbols=requested_symbols)
            # Expand live feed to cover ALL scan underlyings so price sanity checks
            # and mark-price validation work for every symbol the agent trades.
            try:
                extra = [s for s in SCAN_UNDERLYINGS if s not in set(requested_symbols)]
                if extra:
                    self._runtime.live_feed.add_subscriptions(extra)
                    self._log_activity(
                        f"Live feed expanded: +{len(extra)} symbols ({len(SCAN_UNDERLYINGS)} total)"
                    )
            except Exception as _exc:
                logger.warning("Live feed expansion failed: %s", _exc)
            self._log_activity(
                f"Live feed started: {result.get('symbol_count', 0)} paper-market symbols"
            )
            self._publish("agent.premarket_done", {
                "ts": now_ist().isoformat(),
                "symbols": result.get("symbols", []),
                "symbol_count": result.get("symbol_count", 0),
            })
        except Exception as exc:
            logger.error("Pre-market routine error: %s", exc)
            self._log_activity(f"Pre-market error: {exc}", level="error")

    def _intraday_equity_positions(self) -> list[str]:
        """Symbols the daily EOD sweep should square off: not a commodity, and
        not an options position. Options (short-vol condor legs) are held for
        days on their own expiry-based ExitPlan, not squared off intraday —
        see ShortVolExecutor / the multi-leg ExitPlan branch in runtime._on_fill."""
        out = []
        for s in self._runtime.portfolio.position_symbols():
            if s in COMMODITY_SET:
                continue
            pos = self._runtime.portfolio.positions.get(s)
            if pos is not None and pos.instrument.segment == Segment.OPTIONS:
                continue
            out.append(s)
        return out

    async def _eod_routine(self) -> None:
        self._log_activity("EOD: squaring off all equity positions (15:25 IST)")
        try:
            # Retry until flat (or attempts exhausted). A single square-off can
            # leave positions open if a close order is rejected/interrupted;
            # carrying an intraday position overnight is the failure we must avoid.
            squared_total = 0
            for attempt in range(1, 4):
                equity_positions = self._intraday_equity_positions()
                if not equity_positions:
                    break
                result = await self._runtime.square_off_manager.square_off(
                    symbols=equity_positions,
                    reason=f"eod_squareoff_15:25_ist_attempt{attempt}",
                )
                enq = int(result.get("intents_enqueued", 0))
                squared_total += enq
                self._log_activity(
                    f"EOD square-off attempt {attempt}: {result.get('positions_targeted', 0)} targeted, "
                    f"{enq} enqueued, {len(result.get('errors', []))} unpriced"
                )
                # Give the closes time to fill before re-checking.
                await asyncio.sleep(6)
            remaining = self._intraday_equity_positions()
            if remaining:
                logger.critical(
                    "EOD: %d equity position(s) STILL OPEN after 3 square-off attempts: %s "
                    "— will carry overnight unless closed manually", len(remaining), remaining[:20],
                )
                self._log_activity(
                    f"EOD WARNING: {len(remaining)} position(s) could not be flattened — {remaining[:8]}",
                    level="error",
                )
            else:
                self._log_activity("EOD: all equity positions flat")
            self._publish("agent.eod_done", {"positions_squared": squared_total,
                                              "remaining": len(remaining)})
        except Exception as exc:
            logger.error("EOD routine error: %s", exc)
            self._log_activity(f"EOD error: {exc}", level="error")

    async def _mcx_eod_routine(self) -> None:
        self._log_activity("MCX EOD: squaring off all commodity positions (23:25 IST)")
        try:
            positions = self._runtime.portfolio.position_symbols()
            commodity_positions = [s for s in positions if s in COMMODITY_SET]
            if commodity_positions:
                result = await self._runtime.square_off_manager.square_off(
                    symbols=commodity_positions,
                    reason="mcx_eod_squareoff_23:25_ist",
                )
                self._log_activity(
                    f"MCX EOD square-off issued for {result.get('positions_targeted', 0)} positions "
                    f"({result.get('intents_enqueued', 0)} enqueued)"
                )
            else:
                self._log_activity("MCX EOD: no open commodity positions to square off")
                result = {}
            self._publish("agent.mcx_eod_done", {"positions_squared": len(commodity_positions)})
        except Exception as exc:
            logger.error("MCX EOD routine error: %s", exc)
            self._log_activity(f"MCX EOD error: {exc}", level="error")

    async def _chain_snapshot_routine(self) -> None:
        """Best-effort daily options-chain capture. Never allowed to raise —
        a failed or slow snapshot must not delay the entry-cutoff/EOD checks
        that follow it on later ticks."""
        collector = getattr(self._runtime, "options_chain_collector", None)
        if collector is None:
            return
        self._log_activity("Options-chain snapshot (15:10 IST)")
        try:
            for underlying in CHAIN_SNAPSHOT_UNDERLYINGS:
                result = await asyncio.to_thread(collector.capture, underlying)
                if result.get("rows"):
                    self._log_activity(
                        f"Chain snapshot {underlying}: {result['rows']} strikes captured "
                        f"(expiry {result.get('expiry')})"
                    )
                else:
                    self._log_activity(
                        f"Chain snapshot {underlying}: 0 rows ({result.get('error', 'unknown')})",
                        level="error",
                    )
        except Exception as exc:
            logger.error("Chain snapshot routine error: %s", exc)
            self._log_activity(f"Chain snapshot error: {exc}", level="error")

    async def _scan_and_execute(self, active_underlyings: list[str] | None = None) -> None:
        now = now_ist()
        underlyings = active_underlyings or SCAN_UNDERLYINGS
        start_ms = _now_ms()
        cycle = AgentCycleResult(
            ts=now.strftime("%H:%M:%S"),
            market_status=market_status(now),
            underlyings_scanned=underlyings,
            total_candidates=0,
            approved=0,
            rejected=0,
            enqueued=0,
            skipped_existing=0,
            regimes={},
            signals=[],
            errors=[],
            duration_ms=0,
        )

        # Sync live prices to exit manager
        self._sync_marks_to_exit_manager()

        # Scan decision pipeline
        try:
            scan_start = now_ist().date() - timedelta(days=LOOKBACK_DAYS)
            scans = await asyncio.to_thread(
                self._runtime.signal_scan,
                {
                    "underlyings": underlyings,
                    "start": scan_start.isoformat(),
                    "days": LOOKBACK_DAYS,
                },
            )
        except Exception as exc:
            cycle.errors.append(f"Scan error: {exc}")
            logger.error("Agent scan error: %s", exc)
            self._finish_cycle(cycle, start_ms)
            return

        # Current open positions — don't double-enter
        open_positions = set(self._runtime.portfolio.position_symbols())

        # Directional momentum (Path A) has no proven edge and trades index FUTURES
        # (full-notional cash, no positive expectancy). When disabled, the 8-node
        # pipeline still runs for analysis/regime, but places NO directional orders
        # — the profitable vol edge (condor/put-spread/call-spread) is the trade
        # source. Kept env-tunable so the analysis pipeline is never lost.
        directional_on = os.getenv("AGENT_DIRECTIONAL_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}

        for scan in scans.get("scans", []):
            underlying = scan.get("underlying", "")
            cycle.regimes[underlying] = scan.get("regime", "unknown")
            if scan.get("error"):
                cycle.errors.append(f"{underlying}: {scan['error']}")

            for candidate in scan.get("candidates", []):
                cycle.total_candidates += 1
                if not directional_on:
                    cycle.suppressed_policy += 1
                    continue   # analysis only — vol edge is the trade source
                rd = candidate.get("risk_decision") or {}
                if not rd.get("approved"):
                    cycle.rejected += 1
                    continue
                cycle.approved += 1

                sig = candidate.get("signal") or {}
                inst = candidate.get("instrument") or {}
                symbol = inst.get("symbol", underlying)

                # Skip if already in this position
                if symbol in open_positions or underlying in open_positions:
                    cycle.skipped_existing += 1
                    self._log_activity(f"Skip {symbol} — position already open")
                    continue

                # Auto-enqueue
                try:
                    enqueued = await self._enqueue_candidate(candidate, scan.get("regime", "UNKNOWN"))
                    if enqueued:
                        cycle.enqueued += 1
                        open_positions.add(symbol)
                        self._state.enqueued_total += 1
                        signal_info = {
                            "underlying": underlying,
                            "symbol": symbol,
                            "strategy": candidate.get("strategy_name", ""),
                            "side": sig.get("side", ""),
                            "confidence": sig.get("confidence", 0),
                            "price": sig.get("price", 0),
                            "reason": candidate.get("reason", ""),
                        }
                        cycle.signals.append(signal_info)
                        self._log_activity(
                            f"ENQUEUED {sig.get('side','')} {symbol} "
                            f"via {candidate.get('strategy_name','')} "
                            f"conf={sig.get('confidence',0):.0%}"
                        )
                except Exception as exc:
                    cycle.errors.append(f"Enqueue {symbol}: {exc}")
                    logger.error("Enqueue error for %s: %s", symbol, exc)

        self._finish_cycle(cycle, start_ms)

        # Periodically attempt to train the ML regime classifier from accumulated data
        if self._state.scan_count > 0 and self._state.scan_count % 10 == 0:
            await asyncio.to_thread(self._try_train_regime_classifier)

    async def _enqueue_candidate(self, candidate: dict, regime: str) -> bool:
        """Build OrderIntent from candidate dict and enqueue it."""
        sig_d = candidate.get("signal")
        inst_d = candidate.get("instrument")
        if not sig_d or not inst_d:
            return False

        # Look up the live Instrument object from the instrument master
        symbol = inst_d.get("symbol", "")
        try:
            instrument = self._runtime.instrument_master.get(symbol)
        except KeyError:
            logger.warning("Agent: instrument %s not found in master — skipping", symbol)
            return False

        # Resolve the REAL entry price. The orchestrator's execution_plan node
        # emits candidates with price=0.0 (placeholder), so without this every
        # orchestrated order was rejected by the zero-price gate (no_valid_price).
        # Live tick → Black-Scholes premium (options) → last real bar close.
        from trading_platform.domain.enums import InstrumentType
        is_option = instrument.instrument_type == InstrumentType.OPTION
        signal_price = float(sig_d.get("price", 0) or 0)
        if signal_price <= 0:
            signal_price = self._resolve_entry_price(instrument, symbol)
            if signal_price <= 0:
                self._log_activity(f"SKIP {symbol}: could not resolve a real entry price")
                return False

        # Stale-price guard: only meaningful for equity/index/futures, where the
        # signal price and the underlying mark are the same scale. Skip for
        # options — an option premium (~50) vs the underlying spot (~24000) is
        # not a valid comparison and would wrongly reject every option.
        if signal_price > 0 and not is_option:
            current_mark = self._runtime.exit_manager.current_mark(symbol)
            if current_mark is None:
                underlying = inst_d.get("underlying") or symbol
                current_mark = self._runtime.exit_manager.current_mark(underlying)
            if current_mark and current_mark > 0:
                entry_mark_gap = (signal_price - current_mark) / signal_price
                if abs(entry_mark_gap) > 0.05:
                    self._log_activity(
                        f"SKIP {symbol}: signal {signal_price:.0f} vs mark {current_mark:.0f} "
                        f"({entry_mark_gap:.1%} gap) — would immediate-stop"
                    )
                    return False

        from trading_platform.domain.enums import Side
        from trading_platform.domain.models import Signal

        metadata = dict(sig_d.get("metadata") or {})
        metadata.update({
            "regime": regime,
            "agent_auto": True,
            "neural_direction_probability": getattr(self._runtime, "_latest_neural_probs", {}).get(symbol, 0.5),
        })
        signal = Signal(
            strategy_name=sig_d.get("strategy_name", "agent"),
            symbol=symbol,
            side=Side(sig_d.get("side", "BUY")),
            confidence=float(sig_d.get("confidence", 0.5)),
            price=signal_price,
            reason=sig_d.get("reason", "agent_auto"),
            created_at=datetime.now(timezone.utc),
            metadata=metadata,
        )
        intent = OrderIntent(
            signal=signal,
            instrument=instrument,
            quantity=int(candidate.get("quantity", 1)),
            order_type=OrderType.MARKET,
            product_type=ProductType.INTRADAY,
            priority=OrderPriority.ENTRY,
        )
        result = await self._runtime._enqueue_intent_with_controls(intent)
        return result.get("enqueued", False)

    def _spot_for(self, underlying: str) -> float:
        """Best spot/last price for an underlying: live tick → last real bar close."""
        rt = self._runtime
        try:
            tick = resolve_underlying_reference_tick(rt.live_feed, rt.instrument_master, underlying)
            if tick and getattr(tick, "last_price", 0) and tick.last_price > 0:
                return float(tick.last_price)
        except Exception:
            pass
        try:
            bars = rt.decision_pipeline._fetch_bars(underlying, date.today() - timedelta(days=10), 5)
            if bars:
                return float(bars[-1].close)
        except Exception:
            pass
        return 0.0

    def _resolve_entry_price(self, instrument, symbol: str) -> float:
        """Resolve a real entry price for an order whose candidate price is 0.

        Priority: live tick for the exact symbol (equity/futures/subscribed
        options) → Black-Scholes premium for options → underlying last close.
        """
        from trading_platform.domain.enums import InstrumentType
        rt = self._runtime
        # 1. Live tick for the exact tradable symbol.
        try:
            tick = rt.live_feed.latest_tick(symbol)
            if tick and getattr(tick, "last_price", 0) and tick.last_price > 0:
                return float(tick.last_price)
        except Exception:
            pass
        underlying = getattr(instrument, "underlying", None) or symbol
        # 2. Options with no live premium: theoretical Black-Scholes value.
        if (instrument.instrument_type == InstrumentType.OPTION
                and getattr(instrument, "strike", 0) and getattr(instrument, "expiry", None)
                and getattr(instrument, "option_type", None)):
            spot = self._spot_for(underlying)
            if spot > 0:
                try:
                    from trading_platform.derivatives.engine import ImpliedVolatilityCalculator
                    t = max((instrument.expiry - date.today()).days, 1) / 365.0
                    # Default IV by underlying class; index vols run lower than single stocks.
                    sigma = 0.15 if underlying in {"NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"} else 0.28
                    premium = ImpliedVolatilityCalculator()._bs_price(
                        spot, float(instrument.strike), t, sigma, instrument.option_type, 0.065
                    )
                    if premium and premium > 0:
                        return float(premium)
                except Exception as exc:
                    logger.debug("option BS pricing failed for %s: %s", symbol, exc)
            return 0.0
        # 3. Equity / index / futures: underlying last price.
        return self._spot_for(underlying)

    # ──────────────────────────────────────────────────────────────── helpers

    def _try_train_regime_classifier(self) -> None:
        """Derive forward-return labels from feature store and train RegimeClassifier.

        Uses momentum_5 of record[i+FORWARD_STEPS] as a proxy for what the
        market actually did after record[i], giving externally-derived labels
        that the RegimeClassifier accepts (label_source != "rule_based").
        """
        try:
            fs = self._runtime.feature_store
            classifier = self._runtime.regime_classifier
            if fs is None or classifier is None:
                return

            FORWARD_STEPS = 5
            BULLISH_THRESHOLD = 0.02
            BEARISH_THRESHOLD = -0.015
            LOW_VOL_THRESHOLD = 0.01
            HIGH_VOL_THRESHOLD = 0.03

            records_by_symbol: dict[str, list[dict]] = {}
            for r in fs.all_records():
                sym = r.get("symbol", "")
                records_by_symbol.setdefault(sym, []).append(r)

            labeled: list[dict] = []
            for recs in records_by_symbol.values():
                recs.sort(key=lambda r: r.get("date", ""))
                for i, rec in enumerate(recs):
                    if i + FORWARD_STEPS >= len(recs):
                        continue
                    future_mom = recs[i + FORWARD_STEPS].get("momentum_5", 0.0)
                    vol = rec.get("realized_volatility", 0.0)
                    bb_width = rec.get("bb_width", 0.0)
                    momentum_5 = rec.get("momentum_5", 0.0)

                    # Label assignment — each regime has explicit criteria so the
                    # classifier is not forced to learn "BREAKOUT = everything else".
                    if future_mom > BULLISH_THRESHOLD or future_mom < BEARISH_THRESHOLD:
                        label = "TRENDING"
                    elif vol > HIGH_VOL_THRESHOLD:
                        label = "HIGH_VOLATILITY"
                    elif abs(vol) < LOW_VOL_THRESHOLD:
                        label = "MEAN_REVERTING"
                    elif bb_width > 0.0 and bb_width < 0.02 and abs(momentum_5) > 0.01:
                        # Tight Bollinger Bands + price starting to move = compression breakout
                        label = "BREAKOUT"
                    else:
                        # Mid-range vol, mid-range momentum — no clear edge; do not trade
                        label = "CHOPPY"
                    labeled.append({**rec, "regime": label})

            if len(labeled) < 8:
                logger.debug("Regime classifier: only %d labeled records — skipping", len(labeled))
                return

            accepted = classifier.train(labeled, label_source="forward_return")
            if accepted:
                self._log_activity(
                    f"RegimeClassifier trained on {len(labeled)} forward-return records — "
                    f"acc={classifier.last_train_metrics.get('holdout_accuracy', 0):.0%}"
                )
                logger.info("RegimeClassifier accepted — holdout %s", classifier.last_train_metrics)
            else:
                logger.debug("RegimeClassifier training rejected: %s", classifier.last_train_metrics)
        except Exception as exc:
            logger.warning("_try_train_regime_classifier: %s", exc)

    def _sync_marks_to_exit_manager(self) -> None:
        """Push latest live tick prices into the exit manager."""
        try:
            marks: dict[str, float] = {}
            for sym in self._runtime.instrument_master.instruments:
                tick = self._runtime.live_feed.latest_tick(sym)
                if tick and tick.last_price > 0:
                    marks[sym] = tick.last_price
            if marks:
                self._runtime.exit_manager.update_marks(marks)
        except Exception as exc:
            logger.warning("mark sync error: %s", exc)

    def _filter_stale_underlyings(self, underlyings: list[str]) -> list[str]:
        if not getattr(self._runtime.settings, "angel_one_configured", False):
            return underlyings
        feed = self._runtime.live_feed
        if not feed.is_running:
            return underlyings
        fresh: list[str] = []
        stale: list[str] = []
        for symbol in underlyings:
            # age_seconds() returns None when the symbol has NEVER received a tick,
            # which happens for symbols not yet in the live feed subscription list.
            # Never-subscribed ≠ stale: only filter symbols that WERE receiving ticks
            # but have since gone silent (genuine feed disruption).
            age = feed.staleness_tracker.age_seconds(symbol)
            if age is not None and age > feed.staleness_tracker.hard_seconds:
                stale.append(symbol)
            else:
                fresh.append(symbol)
        if stale:
            logger.warning("Agent skipped stale symbols: %s", ",".join(stale[:20]))
            self._log_activity(f"Skipped {len(stale)} stale symbol(s)", level="error")
        return fresh

    async def _orchestrated_scan_and_execute(self, active_underlyings: list[str]) -> None:
        """Orchestrator-driven scan: replaces _scan_and_execute when master_orchestrator is available.

        Runs the full LangGraph-style pipeline (RAG → Crew → Neural → Quantum →
        Risk → ProfitGuard → Fusion → GoalGovernor → ExecutionPlan) per underlying,
        then enqueues only the candidates that passed every profit gate.
        """
        now = now_ist()
        start_ms = _now_ms()
        orchestrator = getattr(self._runtime, "master_orchestrator", None)
        if orchestrator is None:
            return await self._scan_and_execute(active_underlyings)

        cycle = AgentCycleResult(
            ts=now.strftime("%H:%M:%S"),
            market_status=market_status(now),
            underlyings_scanned=active_underlyings,
            total_candidates=0,
            approved=0,
            rejected=0,
            enqueued=0,
            skipped_existing=0,
            regimes={},
            signals=[],
            errors=[],
            duration_ms=0,
        )

        self._sync_marks_to_exit_manager()
        open_positions = set(self._runtime.portfolio.position_symbols())

        # Phase 1: run all orchestrator pipelines concurrently. The semaphore caps
        # how many heavy pipelines (neural/quantum/crew nodes, each using
        # asyncio.to_thread) run at once — this is the peak-memory lever. On a
        # 2 GB host, 8 concurrent pipelines OOM-kill the process; AGENT_SCAN_CONCURRENCY
        # (default 2) keeps peak RSS safe while still sweeping every underlying each
        # cycle (coverage is unchanged — only fewer run simultaneously). Raise it on
        # a larger host for faster sweeps.
        import os as _os
        _sem = asyncio.Semaphore(max(1, int(_os.getenv("AGENT_SCAN_CONCURRENCY", "2"))))

        async def _scan_one(underlying: str) -> dict:
            partial: dict = {
                "errors": [], "regimes": {}, "total_candidates": 0,
                "approved": 0, "rejected": 0, "candidates_for_enqueue": [],
            }
            async with _sem:
                try:
                    # Tradable instruments for THIS underlying only — its real
                    # near-month future and its cash/equity. The old code matched
                    # by 4-char name prefix, which traded unrelated instruments
                    # (GOLD -> GOLDBEES/GOLDTECH ETFs, SILVER -> SILVERBND, etc.).
                    symbol_universe = []
                    im = self._runtime.instrument_master
                    today = now_ist().date()
                    try:
                        fut = im.select_future(underlying, today)
                        if fut:
                            symbol_universe.append(fut.symbol)
                    except Exception:
                        pass
                    for cash in (underlying, f"{underlying}-EQ"):
                        try:
                            inst = im.get(cash)
                            if inst and inst.symbol not in symbol_universe:
                                symbol_universe.append(inst.symbol)
                                break
                        except Exception:
                            continue
                    if not symbol_universe:
                        symbol_universe = [underlying]

                    state = await orchestrator.run(
                        underlying=underlying,
                        symbol_universe=symbol_universe,
                        execution_mode=self._runtime.execution_mode.value,
                    )
                    partial["regimes"][underlying] = state.regime

                    if state.halted:
                        partial["rejected"] += len(symbol_universe)
                        self._log_activity(f"ORCHESTRATOR SKIP {underlying}: {state.halt_reason}")
                        return partial

                    for candidate in state.order_candidates:
                        partial["total_candidates"] += 1
                        partial["approved"] += 1
                        partial["candidates_for_enqueue"].append(
                            (candidate.get("symbol", underlying), underlying, state, candidate)
                        )
                except Exception as exc:
                    partial["errors"].append(f"{underlying}: {exc}")
                    logger.error("Orchestrator scan error for %s: %s", underlying, exc, exc_info=True)
            return partial

        raw_results = await asyncio.gather(
            *[_scan_one(u) for u in active_underlyings],
            return_exceptions=True,
        )

        # Phase 2: enqueue serially to prevent double-entry races on open_positions.
        for raw in raw_results:
            if isinstance(raw, BaseException):
                cycle.errors.append(str(raw))
                continue
            cycle.total_candidates += raw["total_candidates"]
            cycle.approved += raw["approved"]
            cycle.rejected += raw.get("rejected", 0)
            cycle.errors.extend(raw["errors"])
            cycle.regimes.update(raw["regimes"])

            # Directional momentum (Path A) has no proven edge and trades index
            # FUTURES (full-notional cash). When off, the 8-node pipeline still
            # runs for analysis but places NO directional orders — the vol edge is
            # the trade source. (This is the ACTIVE scan path; the flag must live
            # here, not only in _scan_and_execute.)
            directional_on = os.getenv("AGENT_DIRECTIONAL_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}

            for symbol, underlying, state, candidate in raw["candidates_for_enqueue"]:
                if not directional_on:
                    cycle.suppressed_policy += 1
                    continue
                if symbol in open_positions or underlying in open_positions:
                    cycle.skipped_existing += 1
                    continue

                sig = candidate.get("signal", {})
                candidate_compat = {
                    "signal": {
                        "side": sig.get("side", state.fusion_action),
                        "confidence": sig.get("confidence", state.fusion_confidence),
                        "price": sig.get("price", 0.0),
                        "reason": sig.get("reason", "orchestrator"),
                        "metadata": candidate.get("orchestrator_metadata", {}),
                    },
                    "instrument": {"symbol": symbol, "underlying": underlying, "segment": "EQ", "type": "EQ"},
                    "strategy_name": candidate.get("strategy_name", "orchestrator"),
                    "quantity": max(1, int(
                        getattr(self._runtime.settings, "default_quantity", 1)
                        * state.position_size_multiplier
                    )),
                    "reason": (
                        f"orchestrator|ev={state.profit_gate.expected_value:.4f}|fusion={state.fusion_score:.3f}"
                        if state.profit_gate else "orchestrator"
                    ),
                }

                enqueued = await self._enqueue_candidate(candidate_compat, state.regime)
                if enqueued:
                    cycle.enqueued += 1
                    open_positions.add(symbol)
                    self._state.enqueued_total += 1
                    try:
                        self._runtime._orchestrator_trade_states[symbol] = state
                    except Exception:
                        pass
                    meta = candidate.get("orchestrator_metadata", {})
                    cycle.signals.append({
                        "underlying": underlying,
                        "symbol": symbol,
                        "strategy": candidate.get("strategy_name", "orchestrator"),
                        "side": sig.get("side", state.fusion_action),
                        "confidence": state.fusion_confidence,
                        "fusion_score": state.fusion_score,
                        "expected_value": meta.get("expected_value", 0.0),
                        "kelly_fraction": meta.get("kelly_fraction", 0.0),
                        "rag_win_rate": meta.get("rag_win_rate", 0.0),
                        "regime": state.regime,
                    })
                    self._log_activity(
                        f"ORCHESTRATOR ENQUEUE {sig.get('side', '')} {symbol} | "
                        f"fusion={state.fusion_score:.3f} EV={meta.get('expected_value', 0):.4f} "
                        f"Kelly={meta.get('kelly_fraction', 0):.4f}"
                    )
                else:
                    cycle.rejected += 1

        self._finish_cycle(cycle, start_ms)

        if self._state.scan_count > 0 and self._state.scan_count % 10 == 0:
            await asyncio.to_thread(self._try_train_regime_classifier)

    def _finish_cycle(self, cycle: AgentCycleResult, start_ms: int) -> None:
        cycle.duration_ms = _now_ms() - start_ms
        self._state.last_cycle = cycle
        self._state.last_cycle_ts = cycle.ts
        self._state.scan_count += 1
        self._log_activity(
            f"Scan #{self._state.scan_count}: "
            f"{cycle.approved} approved, {cycle.enqueued} enqueued, "
            f"{cycle.rejected} rejected, {cycle.suppressed_policy} policy-suppressed — {cycle.duration_ms}ms"
        )
        self._publish("agent.cycle_done", self._cycle_to_dict(cycle))

    def _log_activity(self, msg: str, level: str = "info") -> None:
        entry = {
            "ts": now_ist().strftime("%H:%M:%S"),
            "msg": msg,
            "level": level,
        }
        self._state.activity_log.append(entry)
        if len(self._state.activity_log) > 200:
            self._state.activity_log = self._state.activity_log[-200:]
        if level == "error":
            logger.error("Agent: %s", msg)
        else:
            logger.info("Agent: %s", msg)

    def _publish(self, event_name: str, payload: dict) -> None:
        try:
            self._runtime.event_bus.publish(event_name, payload, "agent")
        except Exception:
            pass

    @staticmethod
    def _cycle_to_dict(cycle: AgentCycleResult | None) -> dict | None:
        if cycle is None:
            return None
        return {
            "ts": cycle.ts,
            "market_status": cycle.market_status,
            "underlyings_scanned": cycle.underlyings_scanned,
            "total_candidates": cycle.total_candidates,
            "approved": cycle.approved,
            "rejected": cycle.rejected,
            "enqueued": cycle.enqueued,
            "skipped_existing": cycle.skipped_existing,
            "suppressed_policy": cycle.suppressed_policy,
            "regimes": cycle.regimes,
            "signals": cycle.signals,
            "errors": cycle.errors,
            "duration_ms": cycle.duration_ms,
        }


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)
