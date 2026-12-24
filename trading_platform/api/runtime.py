from __future__ import annotations

import asyncio
import collections
import json
import logging
import math
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)


def _attach_executed_value(trades) -> None:
    """Add `value` = the real rupee value of each trade (2026-10-13 UI fix).

    Trade rows carry `quantity` in LOTS and `price` as the per-unit premium/
    price, with the contract multiplier in `lot_size` — so quantity*price alone
    (what the UI showed) is ~lot_size× too small versus the book/P&L, which the
    ledger computes WITH lot_size. Expose one authoritative executed value so
    every trade table reconciles with realised/unrealised P&L. Mutates in place.
    """
    if not trades:
        return
    for t in trades:
        try:
            qty = float(t.get("quantity") or 0)
            price = float(t.get("price") or 0)
            lot = float(t.get("lot_size") or 1) or 1.0
            t["value"] = round(qty * price * lot, 2)
        except (TypeError, ValueError):
            t["value"] = None


from trading_platform.ai.agents import ModelPerformance, RetrainingAgent, RiskSupervisorAgent
from trading_platform.ai.feature_store import FeatureStore
from trading_platform.ai.models import GARCHForecaster, MetaModel, ModelRegistry, RegimeClassifier, SentimentAnalyzer, VolatilityForecaster
from trading_platform.data.live_feed import LiveTickFeed, resolve_underlying_reference_tick
from trading_platform.data.persistence import TradingDatabase
from trading_platform.backtesting.charges import ChargesModel
from trading_platform.backtesting.engine import BacktestConfig, BacktestEngine
from trading_platform.backtesting.evaluator import StrategyEvaluator, WalkForwardEvaluator
from trading_platform.broker import auth_health
from trading_platform.broker.angel_one import AngelOneBrokerClient
from trading_platform.broker.base import BrokerResult
from trading_platform.broker.capability_registry import BrokerCapabilityRegistry
from trading_platform.broker.simulated import SimulatedBrokerClient
from trading_platform.config import Settings, load_settings
from trading_platform.data.angel_one_history import AngelOneHistoricalDataProvider
from trading_platform.data.angel_quotes import AngelQuotes
from trading_platform.data.angel_requests import background_requests, request_metrics, shared_redis
from trading_platform.data.market_cache_store import MarketCacheStore
from trading_platform.data.market_stream_bars import MarketStreamBars
from trading_platform.data.angel_one_instruments import AngelOneInstrumentMasterProvider
from trading_platform.data.instrument_master import build_default_universe
from trading_platform.data.market_data import SyntheticDataProvider
from trading_platform.data.options_chain_collector import OptionsChainCollector
from trading_platform.decision.orchestrator import DecisionCycleOrchestrator
from trading_platform.decision.pipeline import DecisionPipeline, MarketDataUnavailable
from trading_platform.derivatives.engine import ContractSelector, ExpiryCalendar, GreeksCalculator, IVSurfaceBuilder, OptionChainBuilder, RolloverPlanner
from trading_platform.risk.historical_var import HistoricalVarCalculator
from trading_platform.risk.portfolio_greeks import PortfolioGreeksCalculator
from pathlib import Path

from trading_platform.domain.enums import ExecutionMode, InstrumentType, OptionType, OrderPriority, OrderType, ProductType, Segment, Side
from trading_platform.domain.models import OrderIntent, Signal
from trading_platform.domain.order_classification import derive_true_opens_position
from trading_platform.event_bus import InMemoryEventBus
from trading_platform.execution.emergency_square_off import EmergencySquareOff
from trading_platform.execution.fill_processor import FillProcessor
from trading_platform.execution.final_gate import FinalGateDecision
from trading_platform.execution.lock_manager import InstrumentLockManager
from trading_platform.execution.multi_leg_manager import MultiLegOrderManager
from trading_platform.execution.oms_store import OMSEventStore
from trading_platform.execution.rate_limiter import TokenBucketRateLimiter
from trading_platform.execution.reconciliation import PositionReconciliation
from trading_platform.execution.router import ExecutionRouter
from trading_platform.execution.scheduler import ExecutionScheduler
from trading_platform.exit.exit_manager import ExitManager
from trading_platform.exit.exit_plan import ExitPlan
from trading_platform.goal.governance import GoalGovernance
from trading_platform.goal.scaling import PositionScaler
from trading_platform.governance.live_readiness import (
    InstrumentFreshnessTracker,
    LiveReadinessAggregator,
)
from trading_platform.governance.regulatory_compliance import (
    Jurisdiction,
    RegulatoryComplianceFramework,
)
from trading_platform.monitoring.metrics import OperationalEventLogHandler, OperationalMonitor
from trading_platform.news.calendar import EconomicCalendar
from trading_platform.news.feed import NewsFeedFetcher
from trading_platform.news.intelligence import NewsIntelligence
from trading_platform.portfolio.target import AnnualTargetTracker
from trading_platform.portfolio.ledger import PortfolioLedger, PortfolioSnapshot
from trading_platform.risk.capital_protection import CapitalProtection
from trading_platform.risk.compliance import ComplianceGuard
from trading_platform.risk.engine import RiskEngine, RiskLimits
from trading_platform.risk.edge_gate import EdgeGate, PremiumSnapshot, underlying_of
from trading_platform.risk.event_risk import EventRiskGuard
from trading_platform.risk.manual_approval import ManualApprovalGate
from trading_platform.strategies.factory import StrategyFactory
from trading_platform.agent.trading_agent import TradingAgent, SCAN_UNDERLYINGS
from trading_platform.agent.market_hours import is_trading_day, now_ist, to_ist

# ── Phase 1–9: new components (lazy-safe imports) ─────────────────────────────
from trading_platform.trace.ids import new_trace_id
from trading_platform.trace.models import DecisionTrace
from trading_platform.trace.store import TraceStore
from trading_platform.trace.label_factory import OutcomeFactory
from trading_platform.trace.learning_journal import PaperLearningJournal
from trading_platform.api.trace_replay_service import TraceReplayService, decode_oms_event
from trading_platform.api.model_research_service import ModelResearchService
from trading_platform.api.db_query_service import DbQueryService
from trading_platform.api.news_service import NewsService
from trading_platform.api.policy_service import PolicyService
from trading_platform.api.strategy_promotion_service import StrategyPromotionService
from trading_platform.api.options_service import OptionsService
from trading_platform.api.regime_meta_service import RegimeMetaService
from trading_platform.api.live_feed_service import LiveFeedService
from trading_platform.api.price_service import PriceResolution, PriceResolutionService
from trading_platform.api.ai_capabilities import ai_capabilities, log_capabilities_at_startup
from trading_platform.logging_safety import (
    note_swallowed,
    swallowed_errors_by_component,
    swallowed_error_count,
    critical_swallowed_error_count,
)
from trading_platform.ai.meta_labeler import MetaLabeler
from trading_platform.agents.model_gateway import LocalModelGateway
from trading_platform.agents.supervisor import AgentCouncilSupervisor
from trading_platform.agents.schemas import AgentInputContext
from trading_platform.agents.vector_memory import RAGRetriever, VectorMemoryStore
from trading_platform.neural.serving import NeuralPredictionService
from trading_platform.decision_fusion.fusion import EnsembleDecisionEngine
from trading_platform.decision_fusion.goal_governor import GoalGovernor
from trading_platform.rl.policies import MockPolicy, PolicyRecord, PolicyRegistry, SimpleMomentumPolicy
from trading_platform.rl.evaluator import EvalResult, RLEvaluator
from trading_platform.streaming.topics import (
    BusTopic, TypedTopicBus,
    publish_tick, publish_features, publish_order_event, publish_risk_veto,
)


@dataclass
class RuntimeState:
    execution_mode: ExecutionMode
    live_armed: bool
    kill_switch_active: bool
    broker: str
    angel_one_configured: bool



class TradingRuntime:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or load_settings()
        self.execution_mode = self.settings.execution_mode
        self.instrument_master = build_default_universe()
        self.angel_one_instruments = AngelOneInstrumentMasterProvider(self.settings)
        self.angel_one_history = AngelOneHistoricalDataProvider(self.settings)
        self.backtest_engine = BacktestEngine(self.instrument_master)
        self.strategy_evaluator = StrategyEvaluator(self.backtest_engine)
        self.strategy_factory = StrategyFactory()
        self.expiry_calendar = ExpiryCalendar(self.instrument_master)
        self.contract_selector = ContractSelector(self.instrument_master)
        self.option_chain_builder = OptionChainBuilder(self.instrument_master)
        self.greeks_calculator = GreeksCalculator()
        self.portfolio_greeks_calculator = PortfolioGreeksCalculator()
        self.historical_var_calculator = HistoricalVarCalculator()
        self.rollover_planner = RolloverPlanner(self.instrument_master)
        # 2026-09-18: AnnualTargetTracker's and GoalGovernor's own defaults
        # (both YEARLY_PROFIT_TARGET / 50_000_000) are a hardcoded absolute
        # rupee figure completely disconnected from the real initial_capital
        # (typically 1,000,000 here) -- a 50x/year target, unreachable by
        # construction. goal/governance.py's GoalGovernance (the one that
        # actually sizes real short-vol entries) was already fixed to derive
        # its target from annual_target_pct x initial_capital instead of a
        # hardcoded constant; these two dashboard-facing trackers (GET
        # /goal-governor/status, GET /portfolio/target-progress) were missed
        # in that pass and still show a permanently "off track" / massive-gap
        # picture that has nothing to do with real performance -- Section 19
        # (2026-09-14) already made sure this target can't drive automatic
        # risk escalation, but a misleadingly impossible number is still a
        # real, user-visible honesty gap on its own. An explicit
        # YEARLY_PROFIT_TARGET env var, if genuinely set, still wins.
        _env_yearly_target = os.getenv("YEARLY_PROFIT_TARGET")
        self._yearly_target = (
            float(_env_yearly_target) if _env_yearly_target
            else self.settings.initial_capital * self.settings.annual_target_pct
        )
        self.target_tracker = AnnualTargetTracker(annual_target=self._yearly_target)
        self.portfolio = PortfolioLedger(self.settings.initial_capital)
        self.paper_broker = SimulatedBrokerClient()
        self.broker_capabilities = BrokerCapabilityRegistry()
        # Block opening index-futures at the risk layer whenever directional
        # trading is disabled (the default). This is defence-in-depth behind the
        # agent's directional gate: the 2026-07-20 open showed 3 momentum futures
        # fill and drive cash to -2.7M before the gate engaged. Reducing/closing
        # futures orders are still allowed (see is_opening check in evaluate).
        _directional_on = os.getenv("AGENT_DIRECTIONAL_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
        self.risk_engine = RiskEngine(
            RiskLimits(
                max_drawdown=self.settings.max_drawdown,
                max_daily_loss=self.settings.max_daily_loss,
                max_position_pct=self.settings.max_position_pct,
                max_margin_utilization=self.settings.max_margin_utilization,
                block_futures_opening=not _directional_on,
            )
        )
        self.live_armed = False
        self.kill_switch_active = False
        # Debounce for _run_reconciliation_tick: a drift must show up on 2
        # consecutive ticks before tripping the kill switch, so a same-tick
        # fill-timing race (local books it a moment before/after the broker
        # reflects it) can't false-trip a brand-new automated safety check.
        self._consecutive_reconciliation_mismatches = 0
        self.retraining_agent = RetrainingAgent()
        self.risk_supervisor = RiskSupervisorAgent()
        self.volatility_forecaster = VolatilityForecaster()
        self.garch_forecaster = GARCHForecaster()
        self.sentiment_analyzer = SentimentAnalyzer()
        self.model_registry = ModelRegistry()
        self.regime_classifier = RegimeClassifier()
        self.meta_model = MetaModel()
        self._model_dir = "models"
        if self.settings.auto_load_models:
            self.regime_classifier.load(f"{self._model_dir}/regime_classifier")
            self.meta_model.load(f"{self._model_dir}/meta_model.json")
        self.feature_store = FeatureStore()
        self.iv_surface_builder = IVSurfaceBuilder()
        # In-memory logs for dashboard visibility
        self._risk_rejection_log: collections.deque[dict] = collections.deque(maxlen=500)
        self._agent_trade_log: collections.deque[dict] = collections.deque(maxlen=500)
        self._entry_fill_context: dict[str, dict] = {}  # symbol -> {strategy, regime, entry_price}
        # Stores the last OrchestratorState per symbol so post-trade reflection can update
        # SpecialistCrew agent weights, MarketRAG win rates, and ProfitGuard rolling stats.
        self._orchestrator_trade_states: dict[str, Any] = {}
        self.walk_forward_evaluator = WalkForwardEvaluator(self.backtest_engine)
        self.synthetic_data = SyntheticDataProvider()
        self.charges_model = ChargesModel()
        self.monitor = OperationalMonitor()
        # Bridge real WARNING+ log records into THIS instance's monitor event
        # ring buffer, so the 24/7 runtime monitor loop (below) can read
        # recent log lines from in-process state. Unlike
        # install_secret_redaction()'s stateless "attach once ever" guard,
        # this handler carries a reference to self.monitor — an "attach only
        # if none exists" guard would leave the root logger forwarding to a
        # STALE monitor from a previously-constructed TradingRuntime instance
        # (confirmed 2026-07-28: exactly this, in a test that built a second
        # TradingRuntime — its monitor silently never received any forwarded
        # warnings). Remove any prior instance's handler first so the root
        # logger always forwards to the current TradingRuntime's monitor.
        root_logger = logging.getLogger()
        for h in [h for h in root_logger.handlers if isinstance(h, OperationalEventLogHandler)]:
            root_logger.removeHandler(h)
        root_logger.addHandler(OperationalEventLogHandler(self.monitor))
        self.db = TradingDatabase(
            database_url=self.settings.database_url or None
        )
        # Single-source P&L (2026-10-13 audit #5). The dashboard/API read
        # trades + portfolio snapshots through self.db. If DATABASE_URL is unset
        # this silently falls back to the local SQLite file, which in the real
        # deployment is a stale artifact (its trades froze 2026-09-09 while the
        # live stack wrote to TimescaleDB) — so the UI would show frozen/zero
        # P&L while trading continued. When REQUIRE_POSTGRES is set (it is in the
        # docker api/scheduler services) a SQLite fallback is a misconfiguration,
        # not a soft default: fail loudly at startup rather than serve stale P&L.
        if self.settings.REQUIRE_POSTGRES and self.db.backend != "postgres":
            raise RuntimeError(
                "REQUIRE_POSTGRES is set but TradingDatabase resolved to SQLite "
                "(DATABASE_URL missing/invalid). Refusing to start: the local "
                "SQLite store is stale and would serve frozen P&L. Set "
                "DATABASE_URL=postgresql://... or unset REQUIRE_POSTGRES for a "
                "deliberately local/dev run."
            )
        logger.info("TradingDatabase backend=%s", self.db.backend)
        self.market_quotes = None
        self._stream_bars = None
        self._chain_coverage: dict[str, dict] = {}
        if self.db.backend == "postgres":
            self.angel_one_history.market_store = MarketCacheStore(self.db)
        self.live_feed = LiveTickFeed(
            self.settings,
            get_protected_symbols=lambda: {
                s for s, p in self.portfolio.positions.items() if p.quantity != 0
            },
        )
        # Wire live Angel One prices into the paper broker so fills use real market prices
        self.paper_broker.set_live_feed(self.live_feed)
        if self.settings.angel_one_configured and shared_redis() is not None:
            self.market_quotes = AngelQuotes(self.angel_one_history, self.live_feed)
            self.live_feed.add_handler(self.market_quotes.on_tick)
        if self.settings.angel_one_configured and self.angel_one_history.market_store is not None:
            self._stream_bars = MarketStreamBars(self.angel_one_history.market_store)
            self.live_feed.add_handler(self._stream_bars.on_tick)
        # Holds `self` and reads instrument_master/decision_pipeline off it lazily
        # (both are REPLACED on instrument refresh) — constructed once, never
        # needs rebuilding in _rebuild_market_engines.
        self.options_chain_collector = OptionsChainCollector(self)
        # TCA (REDESIGN §6.4). `_tca_arrivals` holds the pre-trade mark per
        # in-flight intent, keyed symbol|side|strategy — the arrival price is
        # only observable at submission and is gone by fill time.
        self._tca_arrivals: dict[str, tuple[float, datetime]] = {}
        self.tca = None
        if self.settings.enable_tca:
            try:
                from trading_platform.execution.tca import TransactionCostAnalyzer

                self.tca = TransactionCostAnalyzer()
            except Exception as exc:
                note_swallowed("tca_init", exc)
        self.event_bus = InMemoryEventBus()
        self.news_intelligence = NewsIntelligence()
        # Constructed once (not per-tick) so its seen-link dedup state
        # persists across _periodic_news_fetch_loop ticks.
        self._news_fetcher = NewsFeedFetcher()
        # Live-readiness scaffolding: freshness tracker tells the gate
        # whether the instrument master is real, staleness tracker
        # tells the gate whether subscribed symbols are ticking.
        self.instrument_freshness = InstrumentFreshnessTracker()
        # Boot loaded synthetic universe — record it so the gate fails
        # until refresh_angel_one_instruments() succeeds.
        self.instrument_freshness.mark_synthetic(
            parsed_count=len(self.instrument_master.instruments)
        )
        self.live_readiness = LiveReadinessAggregator(
            instrument_freshness=self.instrument_freshness,
            feed_staleness=self.live_feed.staleness_tracker,
        )
        # governance/regulatory_compliance.py's checklist is a stateless
        # constructor (no runtime deps) -- see arm_live() for how its
        # results get mapped from real system state and enforced.
        self.regulatory_compliance = RegulatoryComplianceFramework()

        # Async execution layer
        self.oms = OMSEventStore(algo_id=self.settings.angel_one_algo_id or None)
        self.lock_manager = InstrumentLockManager()
        self.rate_limiter = TokenBucketRateLimiter()
        self.fill_processor = FillProcessor(self.portfolio, self.oms)
        self.reconciliation = PositionReconciliation(self.portfolio, self.oms)

        # Daily order cap. Env-configurable because high-throughput postures
        # (continuous short-vol rolling across several underlyings/expiries emits
        # 4-leg structures + their exits) legitimately need a higher ceiling than
        # the conservative default. Exits and exempt strategies still bypass this.
        self.compliance = ComplianceGuard(
            max_orders_per_day=max(1, int(os.getenv("MAX_ORDERS_PER_DAY", "200")))
        )
        self.manual_approval = ManualApprovalGate(
            approval_threshold_notional=max(250_000.0, self.settings.initial_capital * 0.10)
        )
        self.capital_protection = CapitalProtection(
            max_position_pct=self.settings.max_position_pct,
            max_futures_margin_pct=RiskLimits().max_futures_margin_pct,
            daily_loss_limit_pct=self.settings.max_daily_loss,
            drawdown_halt_pct=self.settings.max_drawdown,
        )
        self.economic_calendar = EconomicCalendar()
        self.event_risk = EventRiskGuard(buffer_days=1)
        self.event_risk.load_from_calendar(self.economic_calendar)

        # Disciplined entry gate (audit findings #2/#3): only open a position on
        # an approved (family, underlying) edge, and only when that underlying's
        # trailing-60d VRP clears theta. Consumed in _evaluate_final_execution_gate.
        self.edge_gate = EdgeGate.from_spec(
            self.settings.APPROVED_EDGES,
            enabled=self.settings.EDGE_GATE_ENABLED,
            require_regime_data=self.settings.EDGE_GATE_REQUIRE_REGIME_DATA,
        )
        logger.info(
            "EdgeGate %s — approved edges: %s",
            "enabled" if self.settings.EDGE_GATE_ENABLED else "DISABLED",
            ", ".join(f"{f}/{u}" for f, u in self.edge_gate.approved_pairs) or "none",
        )

        self.scheduler = ExecutionScheduler(
            broker=self.paper_broker,
            oms=self.oms,
            fill_processor=self.fill_processor,
            lock_manager=self.lock_manager,
            rate_limiter=self.rate_limiter,
            compliance=self.compliance,
            capital_protection=self.capital_protection,
            event_risk=self.event_risk,
            portfolio=self.portfolio,
            event_bus=self.event_bus,
            charges_model=self.charges_model,
            final_gate=self._evaluate_final_execution_gate,
            # Audit fix H3: intents are stamped with the mode they were created
            # under and rejected at dequeue if the runtime has since switched.
            get_execution_mode=lambda: self.execution_mode.value,
        )

        self._restore_kill_switch_from_db()

        self.exit_manager = ExitManager(
            enqueue_fn=self.scheduler.enqueue,
            poll_interval=1.0,
            portfolio=self.portfolio,
        )
        self.multi_leg_manager = MultiLegOrderManager(self.scheduler.enqueue)
        # Short-vol strategy executor (the one validated-edge strategy). Built here
        # because it uses submit_multi_leg + decision_pipeline + instrument_master.
        from trading_platform.strategies.short_vol_executor import ShortVolExecutor
        self.short_vol_executor = ShortVolExecutor(self)
        self.square_off_manager = EmergencySquareOff(
            self.portfolio,
            self.scheduler.enqueue,
            # Exit pricing: live tick first, then exit-manager sticky mark.
            # Never price a square-off at entry price when the market is known.
            mark_source=self._best_mark_for_symbol,
        )

        # Register fill callbacks
        self.scheduler.register_fill_callback(self._on_fill)
        # Wire multi-leg fill notifications so spread legs don't time out and roll back
        self.scheduler.register_fill_callback(
            lambda trade, intent: self.multi_leg_manager.notify_fill(intent.idempotency_key, trade)
        )

        # Goal governance — annual_target_pct now comes from Settings (see its
        # docstring in config.py) instead of a hardcoded 0.40 disconnected
        # from everything else.
        self.goal_governance = GoalGovernance(
            annual_target_pct=self.settings.annual_target_pct,
            start_capital=self.settings.initial_capital,
            drawdown_halt_pct=self.settings.max_drawdown,
        )
        self.position_scaler = PositionScaler()

        self.monitor.record_event(
            "runtime_started",
            "Trading runtime initialized",
            metadata={"execution_mode": self.execution_mode.value, "broker": self.settings.broker},
        )
        self.event_bus.publish(
            "runtime.started.v1",
            {"execution_mode": self.execution_mode.value, "broker": self.settings.broker},
            "control",
        )
        self.decision_pipeline = DecisionPipeline(
            self.instrument_master,
            self.strategy_factory,
            self.risk_engine,
            self.portfolio,
            self.synthetic_data,
            live_feed=self.live_feed,
            history_provider=self.angel_one_history if self.settings.angel_one_configured else None,
            feature_store=self.feature_store,
            regime_classifier=self.regime_classifier,
            meta_model=self.meta_model,
        )
        self.agent = TradingAgent(self)

        # ── Phase 1–9 components (all disabled by default; flags guard activation) ──
        self.trace_store = TraceStore()

        # ── Gap 1: Label / Outcome Factory + MetaLabeler ─────────────────────
        self._outcome_factory = OutcomeFactory()
        self._meta_labeler = MetaLabeler()
        self.paper_learning_journal = PaperLearningJournal()
        # Per-symbol neural direction probabilities refreshed by high_end_signal_scan
        self._latest_neural_probs: dict[str, float] = {}
        if self.settings.auto_load_models:
            try:
                self._meta_labeler.load(f"{self._model_dir}/meta_labeler.json")
            except Exception as exc:
                note_swallowed("init.meta_labeler_load", exc)

        # ── Gap 3: Typed streaming bus ────────────────────────────────────────
        # Wraps existing InMemoryEventBus; backward-compat — all existing
        # callers of self.event_bus continue to work unchanged.
        self.typed_bus = TypedTopicBus(self.event_bus)

        # Register live-feed tick handler → publishes BusTopic.TICK_RAW
        self.live_feed.add_handler(self._on_tick)

        # Register feature-store publish hook → publishes BusTopic.FEATURES
        self.feature_store.set_publish_hook(
            lambda sym, rec: publish_features(self.typed_bus, sym, rec)
        )

        # ── Gap 2: VectorMemory + RAG (only needed when AI council is active) ──
        if self.settings.enable_ai_council:
            self._vector_store = VectorMemoryStore(
                qdrant_url=self.settings.qdrant_url if self.settings.QDRANT_ENABLED else None,
            )
            # Restore whatever survived from a prior process (if Qdrant is
            # reachable) BEFORE seeding — seed_defaults() is idempotent by
            # doc_id (add() overwrites), so calling it after a successful
            # restore is a safe no-op for those ids and guarantees the
            # baseline knowledge base exists even against a brand-new,
            # empty collection.
            self._vector_store.load_from_qdrant()
            self._vector_store.seed_defaults()
            self._rag_retriever = RAGRetriever(self._vector_store)
            self._llm_gateway = LocalModelGateway(
                runtime=self.settings.local_llm_runtime,
                base_url=self.settings.local_llm_base_url,
                timeout=self.settings.local_llm_timeout_seconds,
                max_tokens=self.settings.local_llm_max_output_tokens,
                rag_retriever=self._rag_retriever,
                primary_model=self.settings.local_llm_primary_model,
                fast_model=self.settings.local_llm_fast_model,
                coordinator_model=self.settings.local_llm_coordinator_model,
                secondary_model=self.settings.local_llm_secondary_model,
                max_concurrent_calls=self.settings.local_llm_max_concurrent_calls,
                embedding_model=self.settings.local_llm_embedding_model,
                sentiment_model=self.settings.local_llm_sentiment_model,
            )
            # Backfill real embeddings for the seed docs now that the gateway
            # (and its embed() method) exists. Stub runtime -> embed() always
            # returns None -> store transparently stays on Jaccard, so this
            # is always safe to call.
            self._vector_store.set_embedder(self._llm_gateway.embed)
            # Same pattern: stub runtime -> score_sentiment() always returns
            # None -> NewsIntelligence transparently stays on its lexicon
            # fallback, so this is always safe to call.
            self.news_intelligence.set_sentiment_scorer(self._llm_gateway.score_sentiment)
            self._agent_council = AgentCouncilSupervisor(
                gateway=self._llm_gateway,
                trace_store=self.trace_store,
                # Supervisor's own default (10s) is shorter than a live local-LLM
                # cold load can take (measured 14-16s for llama3.1:8b) — every
                # first call after model unload would time out here before the
                # gateway's own timeout ever got a chance. Reuse one setting so
                # the outer per-agent budget is never tighter than the inner call
                # it wraps.
                per_agent_timeout_s=self.settings.local_llm_timeout_seconds,
            )
        else:
            self._vector_store = None
            self._rag_retriever = None
            self._llm_gateway = None
            self._agent_council = None

        if self.settings.enable_neural_lab:
            self._neural_service = NeuralPredictionService(
                trace_store=self.trace_store,
                model_dir=self._model_dir,   # loads models/return_forecaster if validated
            )
        else:
            self._neural_service = None

        # Ensemble engine and goal governor are lightweight; always instantiate.
        self._ensemble_engine = EnsembleDecisionEngine()
        self._goal_governor = GoalGovernor(
            # See the target_tracker note near this runtime's construction
            # for why this is no longer the raw, capital-disconnected
            # settings.yearly_profit_target default.
            yearly_target=self._yearly_target,
            initial_capital=self.settings.initial_capital,
        )

        # Phase 5 (MARL): policy registry + RL evaluator — seeded with built-in policies
        self._policy_registry = PolicyRegistry()
        self._rl_evaluator = RLEvaluator()
        self._policy_promotion_requirements = {
            "min_paper_trading_days": 5,
            "min_paper_fills": 20,
            "min_paper_labels": 20,
            "min_slippage_records": 20,
            "min_learning_updates": 20,
            "min_complete_replays": 1,
            "min_profit_factor": 1.10,
            "min_sharpe": 0.50,
            "max_drawdown_pct": self.settings.max_drawdown,
            "max_avg_slippage_surprise": 0.0015,
        }
        _seed_policies = [
            (PolicyRecord("momentum_v1", role="entry", status="paper", version=1),     SimpleMomentumPolicy()),
            (PolicyRecord("noop_baseline", role="exit",  status="shadow", version=1),  MockPolicy()),
        ]
        for record, policy in _seed_policies:
            self._policy_registry.register(record, policy)

        # Canonical scan/orchestration path: baseline first, advisory systems second.
        self._decision_orchestrator = DecisionCycleOrchestrator(self)

        # ── Master Orchestrator (LangGraph-style profit-first pipeline) ───────
        from trading_platform.orchestrator.master_orchestrator import MasterOrchestrator
        self.master_orchestrator = MasterOrchestrator(self)
        # Wire pgvector DB into all learning components so state survives restarts
        self.master_orchestrator._market_rag.set_db(self.db)
        self.master_orchestrator._market_rag.load_from_db()
        self.master_orchestrator._profit_guard.set_db(self.db)
        self.master_orchestrator._profit_guard.load_from_db()
        self.master_orchestrator._reflection_engine.set_db(self.db)
        self.master_orchestrator._reflection_engine.load_weights_from_db()

        # Extracted read-only services (Phase 2 runtime decomposition).
        self._trace_replay_service = TraceReplayService(
            trace_store=self.trace_store,
            oms=self.oms,
            portfolio=self.portfolio,
            journal_getter=lambda: self.paper_learning_journal,
            outcome_factory=self._outcome_factory,
            serialize_trade=self._serialize_trade,
        )
        self._model_research_service = ModelResearchService(
            retraining_agent=self.retraining_agent,
            model_registry=self.model_registry,
            volatility_forecaster=self.volatility_forecaster,
            sentiment_analyzer=self.sentiment_analyzer,
            garch_forecaster=self.garch_forecaster,
            synthetic_data=self.synthetic_data,
        )
        self._db_query_service = DbQueryService(
            db=self.db,
            paper_deposit_at=os.getenv("PAPER_EQUITY_DEPOSIT_AT", ""),
            paper_deposit_amount=float(os.getenv("PAPER_EQUITY_DEPOSIT_AMOUNT", "0")),
        )
        self._options_canary_lock = asyncio.Lock()
        self._news_service = NewsService(
            news_intelligence=self.news_intelligence,
            event_risk=self.event_risk,
            monitor=self.monitor,
            event_bus=self.event_bus,
        )
        self._policy_service = PolicyService(
            policy_registry=self._policy_registry,
            policy_promotion_requirements=self._policy_promotion_requirements,
            journal_getter=lambda: self.paper_learning_journal,
            trace_replay=self.trace_replay,
            float_or_none=self._float_or_none,
        )
        # REDESIGN §5: rule-based strategies get their own promotion ladder,
        # gated on the backtest validation gates (CPCV/DSR/PBO/MC-DD/costs).
        # audit_results/2026-09-13/AUDIT_REPORT.md finding #11 (medium): no
        # paper_days_lookup was ever passed, so this always fell back to
        # record.metadata.get("paper_days", 0) — nothing in this codebase
        # ever writes that key, so the gate reported 0 paper days despite
        # months of real fills. distinct_paper_trading_days derives it from
        # the immutable trades table instead.
        self._strategy_promotion_service = StrategyPromotionService(
            db=self.db,
            min_paper_days=getattr(self.settings, "PROMOTION_PAPER_DAYS", 30),
            paper_days_lookup=self.db.distinct_paper_trading_days,
        )
        self._options_service = self._build_options_service()
        self._live_feed_service = self._build_live_feed_service()
        # The ledger's last real price per open position, stored in position_marks
        # so a restart outside market hours does not fall back to entry prices.
        self._last_known_marks = self.portfolio.last_known_marks
        # IST date the daily-loss baseline belongs to (None until first set).
        self._session_baseline_date: date | None = None
        # live_feed and exit_manager are both constructed once and never
        # reassigned (unlike instrument_master), so this needs no rebuild
        # hook the way _options_service/_live_feed_service do.
        self.price_service = PriceResolutionService(
            live_feed=self.live_feed,
            exit_manager=self.exit_manager,
            theoretical_option_mark=self._theoretical_option_mark,
            last_known_mark=self._last_known_marks.get,
        )
        self._regime_meta_service = RegimeMetaService(
            regime_classifier=self.regime_classifier,
            synthetic_data=self.synthetic_data,
            news_intelligence=self.news_intelligence,
            meta_model=self.meta_model,
            strategy_factory=self.strategy_factory,
        )
        # Honest startup banner: which "advanced" AI layers are inert/advisory.
        log_capabilities_at_startup(self)

    def _build_options_service(self) -> OptionsService:
        """Build the OptionsService from the current market engines.

        Re-invoked by _rebuild_market_engines because expiry_calendar and
        option_chain_builder are replaced on instrument refresh.
        """
        return OptionsService(
            expiry_calendar=self.expiry_calendar,
            option_chain_builder=self.option_chain_builder,
            live_feed=self.live_feed,
            greeks_calculator=self.greeks_calculator,
            iv_surface_builder=self.iv_surface_builder,
            instrument_master=self.instrument_master,
        )

    def _build_live_feed_service(self) -> LiveFeedService:
        """Build the LiveFeedService from the current instrument master.

        Re-invoked by _rebuild_market_engines because instrument_master is
        replaced on instrument refresh. execution_mode and live-order eligibility
        change without a rebuild, so they are injected as callables that read the
        live runtime state.
        """
        return LiveFeedService(
            live_feed=self.live_feed,
            instrument_master=self.instrument_master,
            instrument_freshness=self.instrument_freshness,
            monitor=self.monitor,
            settings=self.settings,
            can_submit_live_orders=self._can_submit_live_orders,
            load_cached_instruments=self._load_cached_instruments_if_available,
            get_execution_mode=lambda: self.execution_mode,
        )

    # ── Orchestrator-facing property shortcuts ────────────────────────────────

    @property
    def neural_service(self):
        return self._neural_service

    @property
    def goal_governor(self):
        return self._goal_governor

    @property
    def event_risk_guard(self):
        return self.event_risk

    @property
    def agent_council(self):
        return self._agent_council

    @property
    def policy_registry(self):
        return self._policy_registry

    # ── Gap 3: Live-feed tick → TICK_RAW ─────────────────────────────────────

    def _on_tick(self, tick) -> None:
        """Tick handler registered with LiveTickFeed → publishes BusTopic.TICK_RAW.

        Runs in the WebSocket thread; must never block or raise.
        """
        try:
            # Audit fix C3: exit protection must see every tick, not just the
            # agent's scan-cycle sync. Stop-losses now evaluate against prices
            # at most one exit-manager poll (1s) old instead of up to 5 minutes.
            if tick.last_price and tick.last_price > 0:
                self.exit_manager.update_marks({tick.symbol: float(tick.last_price)})
            publish_tick(
                self.typed_bus,
                symbol=tick.symbol,
                last_price=tick.last_price,
                open=tick.open,
                high=tick.high,
                low=tick.low,
                close=tick.close,
                volume=tick.volume,
                exchange=tick.exchange,
                ts=tick.timestamp.isoformat(),
            )
        except Exception as exc:
            note_swallowed("on_tick.publish", exc)  # never disrupt the tick stream

    def state(self) -> RuntimeState:
        return RuntimeState(
            execution_mode=self.execution_mode,
            live_armed=self.live_armed,
            kill_switch_active=self.kill_switch_active,
            broker=self.settings.broker,
            angel_one_configured=self.settings.angel_one_configured,
        )

    def state_payload(self) -> dict:
        state = self.state()
        return {
            "execution_mode": state.execution_mode.value,
            "live_armed": state.live_armed,
            "kill_switch_active": state.kill_switch_active,
            "broker": state.broker,
            "angel_one_configured": state.angel_one_configured,
            "live_order_confirmation_ready": self._can_submit_live_orders(),
        }

    def broker_client(self):
        if self.execution_mode.value.startswith("LIVE"):
            return AngelOneBrokerClient(self.settings)
        return self.paper_broker

    def set_execution_mode(self, mode: str) -> dict:
        next_mode = ExecutionMode(mode.upper())
        self.execution_mode = next_mode
        if not next_mode.value.startswith("LIVE"):
            self.live_armed = False
        # Hot-swap broker in the scheduler so it uses the right client
        self.scheduler.update_broker(self.broker_client())
        self.monitor.record_event("execution_mode_changed", f"Runtime mode set to {next_mode.value}")
        self.event_bus.publish("runtime.mode_changed.v1", self.state_payload(), "control")
        return self.state_payload()

    def arm_live(self, armed: bool) -> dict:
        if armed:
            readiness = self.live_readiness_payload()
            if not readiness["armed_eligible"]:
                reasons = ", ".join(readiness["blocking_reasons"]) or "unknown"
                raise ValueError(f"live_readiness_blocked: {reasons}")
            canary_readiness = self.live_canary_readiness_payload()
            if not canary_readiness.get("can_consider_live_canary", False):
                blockers = canary_readiness.get("blocking_reasons") or ["not_ready"]
                reasons = ", ".join(str(reason) for reason in blockers)
                raise ValueError(f"live_canary_readiness_blocked: {reasons}")
            compliance = self.regulatory_compliance_payload()
            # Of the SEBI checklist's 4 controls, only these 3 are things this
            # runtime can actually satisfy today. sebi_compliance (a real,
            # exchange-issued Algo-ID) is genuinely not configured on any
            # deployment yet (see angel_one.py's algoID comment) — treating
            # it as a hard blocker would make LIVE arming permanently
            # impossible rather than gate on something actionable. It is
            # still computed and surfaced (payload + /governance) so arming
            # starts blocking on it automatically the moment an Algo-ID is
            # configured, without another code change.
            _BLOCKING_COMPLIANCE_CONTROLS = ("pre_trade_risk_gate", "kill_switch", "exchange_conformance")
            checks = compliance.get("checks", {})
            failed = [name for name in _BLOCKING_COMPLIANCE_CONTROLS if not checks.get(name, True)]
            if failed:
                raise ValueError(f"regulatory_compliance_blocked: {', '.join(failed)}")
        self.live_armed = armed
        self.monitor.record_event(
            "live_arm_changed",
            f"Live armed set to {armed}",
            severity="WARN" if armed else "INFO",
        )
        return self.state_payload()

    def live_readiness_payload(self) -> dict:
        """Evaluates the seven readiness gates and returns a dict
        suitable for ``GET /live/readiness``.
        """
        feed_snap = self.live_feed.snapshot()
        readiness = self.live_readiness.evaluate(
            execution_mode=self.execution_mode.value,
            live_trading_enabled=bool(self.settings.live_trading_enabled),
            real_money_confirmation=self.settings.live_order_confirmation or "",
            broker_configured=bool(self.settings.angel_one_configured),
            broker_name="angel_one" if self.settings.angel_one_configured else "simulated",
            kill_switch_active=self.kill_switch_active,
            feed_running=bool(feed_snap.get("running", False)),
            subscribed_symbols=feed_snap.get("subscribed_symbols", []),
        )
        return readiness.to_dict()

    def regulatory_compliance_payload(self) -> dict:
        """Evaluates the SEBI (India, this platform's only live jurisdiction)
        pre-trade compliance checklist from governance/regulatory_compliance.py
        and returns a dict suitable for arm_live()'s gate and the
        /governance dashboard.

        Every control below maps to a real, currently-observable runtime
        signal — RegulatoryComplianceFramework.check_pre_trade() treats any
        control NOT passed as a kwarg as automatically passing, which would
        be exactly the kind of fabricated-pass this codebase's honesty
        discipline exists to prevent, so none are left implicit.
        """
        result = self.regulatory_compliance.check_pre_trade(
            Jurisdiction.INSEI_SEBI,
            # SEBI retail-algo Algo-ID (REDESIGN_PROMPT.md §6.2) — configured
            # per angel_one.py's _to_angel_order comment; empty by default.
            sebi_compliance=bool(self.settings.angel_one_algo_id),
            pre_trade_risk_gate=self.risk_engine is not None,
            kill_switch=not self.kill_switch_active,
            exchange_conformance=bool(self.settings.angel_one_configured),
        )
        payload = result.to_dict()
        payload["all_mandatory_passed"] = result.all_mandatory_passed
        return payload

    def _restore_kill_switch_from_db(self) -> None:
        """Called once from __init__. Found 2026-09-13 investigating the
        2026-09-11 kill-switch trip (a real 6.7% daily loss, correctly
        triggering portfolio_guardian's 2% breaker): kill_switch_active had
        only ever been an in-memory flag defaulting to False in __init__, so
        a routine redeploy silently discarded an unresolved trip with no
        audit trail — unlike every prior trip, which was explicitly
        kill_switch_cleared. Reading the same risk_events audit trail
        set_kill_switch() already writes means a restart restores the
        correct state instead of quietly defaulting back to "safe to trade".
        A separate method (not inlined in __init__) so tests can call it
        directly against an isolated self.db without depending on how
        Settings/DATABASE_URL happens to route the real sqlite file."""
        try:
            last_event = self.db.latest_kill_switch_state()
        except Exception as exc:
            last_event = None
            note_swallowed("runtime.init.kill_switch_restore", exc)
        if last_event and last_event["event_type"] == "kill_switch_activated":
            self.kill_switch_active = True
            self.scheduler.kill_switch_active = True
            logger.warning(
                "Kill switch restored ACTIVE on startup — last trip (%s) was never cleared: %s",
                last_event.get("occurred_at"), last_event.get("reason"),
            )

    def set_kill_switch(self, active: bool, reason: str = "") -> dict:
        reason = reason.strip() or ("runtime_direct_activation" if active else "manual_clear")
        self.kill_switch_active = active
        self.scheduler.kill_switch_active = active
        if active:
            self.live_armed = False
            # FREEZE semantics (audit fix C2): the kill switch blocks new entries
            # (enforced in scheduler.enqueue and RiskEngine) but exit plans stay
            # registered and stop-loss/target exits continue to flow — position-
            # reducing orders are explicitly allowed during kill switch. Flattening
            # everything is a separate explicit action: POST /execution/square-off.
        self.monitor.record_event(
            "kill_switch_changed",
            f"Kill switch set to {active}: {reason}",
            severity="CRITICAL" if active else "INFO",
        )
        try:
            self.db.save_risk_event(
                event_type="kill_switch_activated" if active else "kill_switch_cleared",
                reason=reason,
                approved=not active,
            )
        except Exception as exc:
            note_swallowed("kill_switch.audit_emit", exc)
        self.event_bus.publish(
            "kill_switch.triggered.v1" if active else "kill_switch.cleared.v1",
            {"active": active, "reason": reason},
            "control",
        )
        return self.state_payload()

    @staticmethod
    async def _persist_async(component: str, fn, *args, **kwargs) -> None:
        """Run a blocking DB write off the event loop without blocking the
        fill-processing hot path, but still observe a failure.

        Section 18 audit (2026-09-16): _on_fill's DB persistence used bare
        `asyncio.ensure_future(asyncio.to_thread(...))` — fire-and-forget
        with nothing ever awaiting the resulting Task or checking
        `task.exception()`. The fill itself was never at risk (the ledger
        is already updated in-memory by the scheduler before _on_fill even
        runs), but a real DB failure during save_trade/save_snapshot/
        save_positions would silently vanish: not logged, not counted via
        note_swallowed, not visible in /health's swallowed-error counter —
        a genuine "database failure" blind spot the fault-injection
        checklist asks about. Keeps the same non-blocking shape (the
        caller still doesn't await this), just makes a failure observable.
        """
        import asyncio as _aio
        try:
            await _aio.to_thread(fn, *args, **kwargs)
        except Exception as exc:
            note_swallowed(component, exc)

    async def _on_fill(self, trade, intent: OrderIntent) -> None:
        """Fill callback: creates ExitPlan on entry fills; records ML feedback on exit fills."""
        now_ts = datetime.now(timezone.utc).isoformat()
        symbol = intent.instrument.symbol
        strategy_name = intent.signal.strategy_name
        fill_price = getattr(trade, "price", None) or intent.signal.price
        side = intent.signal.side.value
        # ExitManager tags trigger-based exits with "exit_trigger"; EmergencySquareOff
        # (EOD/manual/kill-switch square-offs) tags its own reason string as
        # "square_off_reason" instead — neither path has both, so this is not a
        # priority order, just picking whichever this fill actually carries.
        exit_reason: str | None = None
        if intent.priority != OrderPriority.ENTRY:
            _sig_meta = intent.signal.metadata
            exit_reason = _sig_meta.get("exit_trigger") or _sig_meta.get("square_off_reason")
        # Option legs only get a live tick if something already asked for their
        # chain (options_service's chain endpoint) or the agent's scan universe
        # happens to include them — neither is guaranteed for an arbitrary
        # strike. Without a live tick, portfolio_positions() marks the position
        # from a flat MARK_IV Black-Scholes approximation, which can diverge
        # sharply from the real premium once actual implied vol departs from
        # that flat assumption (confirmed 2026-08-05: a FINNIFTY leg marked at
        # ~44 by the model was quoted ~417 on the real broker feed — the flat
        # 14% MARK_IV vs. an implied ~31-32% for that strike). Subscribing the
        # traded symbol here means every position gets real marks from its very
        # first fill onward, entry or exit.
        try:
            self.live_feed.add_subscriptions([symbol])
        except Exception as exc:
            note_swallowed("live_feed_subscribe_on_fill", exc)
        # Score this fill against the mark captured at submission (§6.4).
        self._record_tca_fill(trade, intent, float(fill_price or 0.0))
        self._append_trace_event_for_intent(
            intent,
            "broker_filled",
            "ExecutionScheduler",
            {
                "trade_id": getattr(trade, "trade_id", ""),
                "fill_price": fill_price,
                "quantity": intent.quantity,
                "side": side,
            },
        )
        slippage_payload = self._record_paper_fill(
            intent,
            trade,
            source="ExecutionScheduler",
        )

        # ── Persist fill to DB + update monitor (both entry and exit) ──────
        exec_mode = self.execution_mode.value
        try:
            import asyncio as _aio
            # Compute market feature_vector for pgvector similarity queries (non-fatal)
            _fv: list | None = None
            try:
                _ctx_for_fv = self._entry_fill_context.get(symbol, {})
                _feats_for_fv = self.feature_store.get_features(
                    getattr(intent.instrument, "underlying", None) or symbol
                ) or {}
                if _feats_for_fv:
                    from trading_platform.orchestrator.market_rag import _feature_vector as _mkfv
                    _fv = _mkfv(
                        regime=_ctx_for_fv.get("regime", "NEUTRAL"),
                        news_sentiment=_feats_for_fv.get("news_sentiment", 0.0),
                        volatility=_feats_for_fv.get("realized_volatility",
                                    _feats_for_fv.get("predicted_volatility", 0.20)),
                        momentum=_feats_for_fv.get("momentum_20",
                                  _feats_for_fv.get("momentum_5", 0.0)),
                        rsi=_feats_for_fv.get("rsi_14", 50.0),
                        neural_direction_prob=float(_ctx_for_fv.get("neural_direction_probability", 0.5)),
                        neural_uncertainty=0.5,
                    )
            except Exception as exc:
                note_swallowed("trade_feature_vector", exc)
            _aio.ensure_future(self._persist_async(
                "on_fill.save_trade", self.db.save_trade, trade,
                execution_mode=exec_mode, feature_vector=_fv, exit_reason=exit_reason,
            ))
            snap = self.portfolio.mark_to_market(datetime.now(timezone.utc), self._position_marks())
            self._goal_governor.set_realized(self.portfolio.realized_pnl, snap.equity)
            _aio.ensure_future(self._persist_async(
                "on_fill.save_snapshot", self.db.save_snapshot, snap, execution_mode=exec_mode,
            ))
            _aio.ensure_future(self._persist_async(
                "on_fill.save_positions", self.db.save_positions,
                dict(self.portfolio.positions), execution_mode=exec_mode,
            ))
            self.monitor.record_order({"status": "FILLED"})
        except Exception as _persist_err:
            logger.warning("_on_fill DB persist error: %s", _persist_err)

        # ── Exit fill: compute P&L-based score → update MetaModel + OutcomeLabel ─
        if intent.priority != OrderPriority.ENTRY:
            ctx = self._entry_fill_context.pop(symbol, None)
            if ctx:
                entry_price = ctx.get("entry_price", fill_price)
                regime = ctx.get("regime", "MEAN_REVERTING")
                strat = ctx.get("strategy", strategy_name)
                direction = 1 if ctx.get("side", "BUY") == "BUY" else -1
                pnl_pct = direction * (fill_price - entry_price) / max(entry_price, 1)
                # Normalise to [0,1] score: fallback used only when OutcomeFactory returns None
                score = min(1.0, max(0.0, 0.5 + pnl_pct * 10))

                # ── Gap 1: compute full outcome label from OutcomeFactory ──
                outcome_label = None
                try:
                    trace_id = ctx.get("trace_id", "")
                    outcome_label = self._outcome_factory.compute_exit_label(
                        symbol=symbol,
                        exit_price=fill_price,
                        bars_held=1,
                        realized_slippage_pct=float(slippage_payload.get("realized_slippage_pct", 0.0)),
                        trace_id=trace_id,
                    )
                    if outcome_label:
                        self._append_trace_event_for_intent(
                            intent,
                            "outcome_label_created",
                            "OutcomeFactory",
                            outcome_label.to_dict(),
                        )
                        # Champion/challenger: update with richer label score + neural quality
                        try:
                            neural_dir_prob = ctx.get("neural_direction_probability", 0.5)
                            champion_record = self._meta_labeler.record_outcome(
                                strategy_name=strat,
                                regime=regime,
                                label=outcome_label,
                                neural_direction_probability=neural_dir_prob,
                            )
                            # Upgrade meta_model with the label-derived score (replaces simple P&L score)
                            self.meta_model.update(regime, strat, outcome_label.meta_label_score)
                            learning_payload = {
                                "strategy_name": strat,
                                "regime": regime,
                                "meta_label_score": outcome_label.meta_label_score,
                                "neural_direction_probability": neural_dir_prob,
                                "champion_record": champion_record.to_dict(),
                            }
                            self._append_trace_event_for_intent(
                                intent,
                                "post_trade_learning_updated",
                                "MetaLabeler",
                                learning_payload,
                            )
                            self._record_paper_learning_update(
                                intent,
                                learning_payload,
                                source="MetaLabeler",
                                trade_id=getattr(trade, "trade_id", ""),
                            )
                        except Exception as _ml_err:
                            logger.debug("_on_fill: meta_labeler error: %s", _ml_err)
                        self._record_paper_label(intent, outcome_label)
                        # Publish label to typed bus
                        self.typed_bus.publish(
                            BusTopic.LABEL_OUTCOME,
                            outcome_label.to_dict(),
                            source="outcome_factory",
                        )
                except Exception as _lf_err:
                    logger.debug("_on_fill: outcome_factory error: %s", _lf_err)

                # Fallback: if OutcomeFactory returned nothing, still update meta_model with simple score
                if not outcome_label:
                    try:
                        self.meta_model.update(regime, strat, score)
                        learning_payload = {"strategy_name": strat, "regime": regime, "score": score}
                        self._append_trace_event_for_intent(
                            intent,
                            "post_trade_learning_updated",
                            "MetaModel",
                            learning_payload,
                        )
                        self._record_paper_learning_update(
                            intent,
                            learning_payload,
                            source="MetaModel",
                            trade_id=getattr(trade, "trade_id", ""),
                        )
                    except Exception as exc:
                        note_swallowed("on_fill.meta_model_trace", exc)

                # Wire MasterOrchestrator reflection: update RAG patterns + ProfitGuard
                # rolling window so future cycles benefit from this trade's outcome.
                try:
                    orch = getattr(self, "master_orchestrator", None)
                    if orch is not None:
                        underlying_sym = getattr(intent.instrument, "underlying", None) or symbol
                        crew_consensus = float(ctx.get("crew_consensus",
                            intent.signal.metadata.get("crew_consensus", 0.5)))
                        market_feats: dict = {}
                        try:
                            market_feats = self.feature_store.get_features(underlying_sym) or {}
                        except Exception as exc:
                            note_swallowed("on_fill.feature_store_lookup", exc)
                        orch._reflection_engine.reflect(
                            trace_id=ctx.get("trace_id", ""),
                            underlying=underlying_sym,
                            action_taken=ctx.get("side", "BUY"),
                            pnl_pct=pnl_pct,
                            crew_votes=[],   # vote objects not stored at entry; weight updates skipped
                            crew_consensus=crew_consensus,
                            regime=regime,
                            market_features=market_feats,
                            market_rag=orch._market_rag,
                            profit_guard=orch._profit_guard,
                        )
                except Exception as _refl_err:
                    logger.debug("_on_fill: reflection error: %s", _refl_err)

                self._agent_trade_log.append({
                    "ts": now_ts, "type": "EXIT", "symbol": symbol,
                    "strategy": strat, "regime": regime, "side": side,
                    "entry_price": entry_price, "exit_price": fill_price,
                    "pnl_pct": round(pnl_pct * 100, 2), "ml_score": round(score, 3),
                    "barrier_outcome": outcome_label.barrier_outcome if outcome_label else None,
                    "forward_bucket": outcome_label.forward_bucket if outcome_label else None,
                    "meta_label_score": outcome_label.meta_label_score if outcome_label else None,
                })

                # ── Orchestrator reflection: update SpecialistCrew weights +
                #    MarketRAG win rates + ProfitGuard rolling window ─────────
                orch_state = (
                    self._orchestrator_trade_states.pop(symbol, None)
                    or self._orchestrator_trade_states.pop(ctx.get("underlying", ""), None)
                )
                if orch_state is not None and hasattr(self, "master_orchestrator"):
                    import asyncio as _asyncio
                    _action_taken = ctx.get("side", "BUY")
                    try:
                        _asyncio.ensure_future(
                            self.master_orchestrator.reflect_on_outcome(
                                state=orch_state,
                                pnl_pct=pnl_pct,
                                action_taken=_action_taken,
                            )
                        )
                    except Exception as _ref_err:
                        logger.debug("orchestrator reflection failed (non-critical): %s", _ref_err)
            else:
                self._agent_trade_log.append({
                    "ts": now_ts, "type": "EXIT", "symbol": symbol,
                    "strategy": strategy_name, "side": side, "exit_price": fill_price,
                })
            # Confirmed exit fill: this is the ONLY event that releases the
            # exit plan (audit fix H1 — emitting an exit order is not being flat).
            exit_trigger = intent.signal.metadata.get("exit_trigger")
            exit_plan_id = intent.signal.metadata.get("exit_plan_id")
            try:
                position = self.portfolio.positions.get(symbol)
                if position is None or not position.quantity:
                    self.exit_manager.on_exit_fill(
                        symbol, trigger=None if exit_trigger == "PARTIAL_TARGET" else exit_trigger,
                    )
                    self.db.delete_exit_plans_for_symbol(symbol, execution_mode=exec_mode)
                else:
                    previous_plans = {
                        plan["plan_id"]: plan for plan in self.exit_manager.active_plans()
                        if plan["symbol"] == symbol
                    }
                    self.exit_manager.on_exit_fill(
                        symbol, plan_id=exit_plan_id, trigger=exit_trigger, filled_quantity=trade.quantity,
                    )
                    for plan in self.exit_manager.active_plans():
                        if plan["symbol"] == symbol:
                            previous = previous_plans.pop(plan["plan_id"], None)
                            if previous is None or previous["quantity"] != plan["quantity"]:
                                self.db.save_exit_plan(plan, execution_mode=exec_mode)
                    for plan_id in previous_plans:
                        self.db.delete_exit_plan(plan_id)
            except Exception as exc:
                note_swallowed("on_fill.delete_exit_plans", exc)

            # Gap 3: publish ORDER_EVENT fill to typed bus
            try:
                publish_order_event(
                    self.typed_bus, event="filled",
                    symbol=symbol, side=side,
                    price=fill_price, quantity=intent.quantity,
                    strategy=strategy_name,
                    intent_id=intent.idempotency_key,
                )
            except Exception as exc:
                note_swallowed("on_fill.publish_exit_order_event", exc)
            return

        # ── Entry fill: record context for ML feedback later ────────────────
        trace_id = intent.signal.metadata.get("trace_id", "")
        entry_regime = intent.signal.metadata.get("regime", "MEAN_REVERTING")
        # neural_direction_probability is injected by signal scan when a
        # NeuralPredictionBundle was available; default 0.5 = neutral.
        neural_dir_prob = float(
            intent.signal.metadata.get("neural_direction_probability", 0.5)
        )
        # The options canary (plumbing heartbeat — see place_options_canary) is
        # deliberately isolated from the ML learning loop. By NOT recording an
        # entry context here, its exit fill finds ctx=None above and skips the
        # meta-labeler / champion-challenger / reflection updates, and
        # OutcomeFactory never labels it. It still persists, marks-to-market and
        # gets an ExitPlan like any other order, so the full execution path is
        # still exercised — it just never teaches the models anything.
        if "canary" in strategy_name:
            logger.info("_on_fill: %s (canary) entry %s — excluded from ML learning loop", strategy_name, symbol)
        else:
            self._entry_fill_context[symbol] = {
                "strategy": strategy_name,
                "regime": entry_regime,
                "entry_price": fill_price,
                "side": side,
                "trace_id": trace_id,
                "neural_direction_probability": neural_dir_prob,
                "crew_consensus": float(intent.signal.metadata.get("crew_consensus", 0.5)),
                "underlying": intent.signal.metadata.get("underlying", symbol),
            }

            # ── Gap 1: register entry in OutcomeFactory for later label computation ──
            try:
                predicted_return = float(intent.signal.metadata.get(
                    "predicted_return", intent.signal.confidence * 0.03
                ))
                self._outcome_factory.record_entry(
                    symbol=symbol,
                    side=side,
                    entry_price=fill_price,
                    predicted_return=predicted_return,
                    expected_slippage_pct=float(slippage_payload.get("expected_slippage_pct", 0.001)),
                    trace_id=trace_id,
                    metadata={
                        "strategy": strategy_name,
                        "regime": entry_regime,
                        "neural_direction_probability": neural_dir_prob,
                    },
                )
            except Exception as _of_err:
                logger.debug("_on_fill: outcome_factory.record_entry error: %s", _of_err)

        # Gap 3: publish ORDER_EVENT entry fill to typed bus
        try:
            publish_order_event(
                self.typed_bus, event="filled",
                symbol=symbol, side=side,
                price=fill_price, quantity=intent.quantity,
                strategy=strategy_name,
                intent_id=intent.idempotency_key,
            )
        except Exception as exc:
            note_swallowed("on_fill.publish_entry_order_event", exc)
        self._agent_trade_log.append({
            "ts": now_ts, "type": "ENTRY", "symbol": symbol,
            "strategy": strategy_name, "side": side, "entry_price": fill_price,
            "quantity": intent.quantity,
        })

        # ── Create ExitPlan — use strategy-specific exit rules and ATR stops ──
        expiry_date = intent.instrument.expiry
        # Read exit rules from the strategy that generated this signal
        strategy_name_raw = intent.signal.strategy_name.replace("exit_manager:", "")
        try:
            _strat = self.strategy_factory.get(strategy_name_raw)
            _rules = _strat.exit_rules()
            sl_pct = _rules.stop_loss_pct
            tgt_pct = _rules.target_pct
            trail_pct = sl_pct * 0.7   # trail at 70% of stop — locks in gains as price moves
        except Exception:
            sl_pct, tgt_pct, trail_pct = 0.015, 0.038, 0.010
        # ATR-based stop overrides percentage stop when available: 2× ATR is
        # adaptive to current volatility and avoids noise-induced exits
        atr_value = float(intent.signal.metadata.get("atr_14", 0.0))
        plan = ExitPlan.from_trade(
            trade,
            instrument=intent.instrument,
            stop_loss_pct=sl_pct,
            target_pct=tgt_pct,
            trailing_pct=trail_pct,
            expiry_date=expiry_date,
            atr=atr_value if atr_value > 0 else None,
            atr_stop_multiplier=2.0,
            partial_exit=True,   # book 50% at target, trail the rest for extended gains
        )
        plan.trace_id = trace_id
        # Defined-risk multi-leg structures (e.g. the short-vol iron condor) must
        # be held as a whole to expiry — a per-leg SL/TP would stop out one leg on
        # a normal premium swing and unbalance the condor into naked risk. For
        # these legs, disable price-based exits and rely on expiry only (the wings
        # cap the loss by construction).
        _is_multi_leg = bool(intent.signal.metadata.get("multi_leg_group")) or "condor" in strategy_name_raw.lower()
        if _is_multi_leg and expiry_date is not None:
            plan.stop_loss_price = None
            plan.target_price = None
            plan.trailing_pct = None
            plan.partial_exit_enabled = False
        elif intent.instrument.option_type is None and plan.entry_price > 0:
            # Realistic intraday profit-taking. The default ATR/3.8% targets are
            # far too wide for index/futures intraday moves, so positions never
            # hit target and got dumped at the EOD square-off at a random price
            # (Friday: FINNIFTY was +0.9% intraday but only booked at EOD). Cap
            # target/stop/trail to achievable intraday distances so winners are
            # booked green and losers are cut during the session. Env-tunable;
            # options are skipped (premium scale differs). This improves exit
            # QUALITY — it does not manufacture edge on a no-edge signal.
            ep = plan.entry_price
            tgt = ep * float(os.getenv("EXIT_TARGET_PCT", "0.008"))   # 0.8%
            stp = ep * float(os.getenv("EXIT_STOP_PCT", "0.005"))     # 0.5%
            trail = float(os.getenv("EXIT_TRAIL_PCT", "0.004"))       # 0.4%
            if plan.side == "BUY":
                plan.target_price = min(plan.target_price or (ep + tgt), ep + tgt)
                plan.stop_loss_price = max(plan.stop_loss_price or (ep - stp), ep - stp)
            else:  # short
                plan.target_price = max(plan.target_price or (ep - tgt), ep - tgt)
                plan.stop_loss_price = min(plan.stop_loss_price or (ep + stp), ep + stp)
            plan.trailing_pct = min(plan.trailing_pct or trail, trail)
            plan.partial_exit_enabled = True
        self.exit_manager.register(plan)
        self._append_trace_event_for_intent(
            intent,
            "exit_plan_created",
            "ExitManager",
            {
                "plan_id": plan.plan_id,
                "stop_loss_price": plan.stop_loss_price,
                "target_price": plan.target_price,
                "trailing_pct": plan.trailing_pct,
                "broker_side_available": False,
            },
        )
        try:
            self.db.save_exit_plan(plan.to_dict(), execution_mode=exec_mode)
        except Exception as exc:
            # A lost exit-plan persist means no SL/TP protection survives a restart —
            # must not vanish silently. Log + count (still non-fatal to the fill).
            note_swallowed("save_exit_plan", exc)
        broker_name = getattr(self.broker_client(), "name", self.settings.broker)
        capabilities = self.broker_capabilities.get(broker_name)
        self.oms.append(
            event_type="exit_plan_created",
            order_id=intent.idempotency_key,
            symbol=symbol,
            metadata={
                **plan.to_dict(),
                "broker": broker_name,
                "gtt_mode": "broker_side" if capabilities.supports_gtt else "system_side",
                "oco_mode": "broker_side" if capabilities.supports_oco else "system_side",
                "trailing_stop_mode": "broker_side" if capabilities.supports_trailing_stop else "system_side",
            },
        )
        self.event_bus.publish(
            "position.protection_created.v1",
            {
                "symbol": plan.symbol,
                "strategy_name": plan.strategy_name,
                "gtt_supported": capabilities.supports_gtt,
                "oco_supported": capabilities.supports_oco,
            },
            "positions",
        )

    async def restore_state(self) -> None:
        """Reconstruct portfolio positions and exit plans from DB after a restart.

        Called once during lifespan startup so open positions and their
        stop-loss/target watches survive container restarts and redeployments.
        """
        exec_mode = self.execution_mode.value
        restored_positions = 0
        restored_plans = 0

        # 2026-09-18: _agent_trade_log (backs GET /agent/trades, the "Recent
        # Agent Trades" dashboard panel) is an in-memory-only deque, appended
        # to solely by _on_fill() -- it is never persisted or restored, so
        # every restart/redeploy wiped it back to empty even though the real
        # trade history survives untouched in the DB (GET /db/trades). A user
        # would see a genuinely populated trade book go blank in the UI for
        # no reason connected to their own trading activity, right after any
        # deploy. Unlike positions/exit plans below, this doesn't need the
        # instrument master to be real, so it runs unconditionally and first.
        try:
            db_trades = list(reversed(self.db.trades(execution_mode=exec_mode, limit=self._agent_trade_log.maxlen or 500)))
            for row in db_trades:
                self._agent_trade_log.append(row)
        except Exception as exc:
            note_swallowed("restore_state.hydrate_agent_trade_log", exc)

        # Audit fix M9: restoring against a synthetic instrument master would
        # skip real contract symbols and DISCARD their exit plans. Try the real
        # cache first; if the master is still synthetic, defer restore entirely
        # (leave the DB untouched) so a later restart can recover cleanly.
        if self.instrument_freshness.status()["is_synthetic"]:
            self._load_cached_instruments_if_available()
        if self.instrument_freshness.status()["is_synthetic"]:
            logger.critical(
                "restore_state DEFERRED: instrument master is synthetic — positions/exit plans "
                "left in DB untouched. Refresh instruments and restart to restore state."
            )
            self.monitor.record_event(
                "state_restore_deferred",
                "Instrument master is synthetic; position/exit-plan restore deferred to protect DB state",
                severity="CRITICAL",
            )
            return

        # ── Restore portfolio positions ────────────────────────────────────
        snapshot = self.db.latest_snapshot(execution_mode=exec_mode)
        if snapshot:
            self.portfolio.cash = snapshot["cash"]
            self.portfolio.peak_equity = max(self.portfolio.peak_equity, snapshot["equity"])
            # Found 2026-09-08: load_positions() below only restores OPEN
            # positions ("WHERE quantity != 0"), so a fully-closed position's
            # realized_pnl was silently lost from PortfolioLedger.realized_pnl
            # on every restart before this line existed — see that field's
            # own comment in portfolio/ledger.py. The persisted snapshot
            # already has the correct cumulative figure; restore it directly,
            # the same way `cash` is on the line above.
            self.portfolio.realized_pnl = snapshot.get("realized_pnl", 0.0) or 0.0

        from trading_platform.domain.models import Position
        for pos_data in self.db.load_positions(execution_mode=exec_mode):
            symbol = pos_data["symbol"]
            # instrument_master.get() RAISES KeyError for unknown symbols (it is
            # not a dict.get). Expired option contracts are dropped from the
            # master, so a persisted position/plan for one would crash startup —
            # catch it and skip, matching the is-None guard's intent.
            try:
                instrument = self.instrument_master.get(symbol)
            except KeyError:
                instrument = None
            if instrument is None:
                logger.warning("restore_state: unknown instrument %s — position skipped", symbol)
                continue
            self.portfolio.positions[symbol] = Position(
                instrument=instrument,
                quantity=pos_data["quantity"],
                average_price=pos_data["average_price"],
                realized_pnl=pos_data["realized_pnl"],
            )
            restored_positions += 1

        try:
            self._last_known_marks.update({
                s: p for s, p in self.db.load_position_marks(execution_mode=exec_mode).items()
                if s in self.portfolio.positions
            })
        except Exception as exc:
            note_swallowed("restore_state.position_marks", exc)

        # ── Restore active exit plans ──────────────────────────────────────
        for plan_data in self.db.load_exit_plans(execution_mode=exec_mode):
            symbol = plan_data["symbol"]
            try:
                instrument = self.instrument_master.get(symbol)
            except KeyError:
                instrument = None
            if instrument is None:
                logger.warning("restore_state: unknown instrument %s — exit plan skipped", symbol)
                # Expired/delisted contract lingering in the DB: drop its stale
                # plan so it can't resurface every restart.
                try:
                    self.db.delete_exit_plans_for_symbol(symbol, execution_mode=exec_mode)
                except Exception as exc:
                    note_swallowed("restore_state.delete_unknown_exit_plan", exc)
                continue
            # Guard: skip exit plans for positions that are no longer open.
            # Stale plans from previous sessions cause phantom sells against flat positions.
            live_pos = self.portfolio.positions.get(symbol)
            if live_pos is None or live_pos.quantity == 0:
                logger.info(
                    "restore_state: exit plan for %s has no matching open position — discarding stale plan",
                    symbol,
                )
                try:
                    self.db.delete_exit_plans_for_symbol(symbol, execution_mode=exec_mode)
                except Exception as exc:
                    note_swallowed("restore_state.delete_stale_exit_plans", exc)
                continue
            # SQLite returns DATE columns as ISO strings; Postgres returns date
            # objects. Handle both — a str-only parse crash-loops startup.
            _raw_expiry = plan_data.get("expiry_date")
            if not _raw_expiry:
                expiry = None
            elif isinstance(_raw_expiry, date):
                expiry = _raw_expiry
            else:
                expiry = date.fromisoformat(str(_raw_expiry)[:10])
            plan = ExitPlan(
                plan_id=plan_data["plan_id"],
                instrument=instrument,
                symbol=symbol,
                entry_price=plan_data["entry_price"],
                quantity=plan_data["quantity"],
                strategy_name=plan_data["strategy_name"],
                side=plan_data["side"],
                stop_loss_price=plan_data.get("stop_loss_price"),
                target_price=plan_data.get("target_price"),
                trailing_pct=plan_data.get("trailing_pct"),
                expiry_date=expiry,
                partial_exit_enabled=bool(plan_data.get("partial_exit_enabled", 0)),
            )
            self.exit_manager.register(plan)
            restored_plans += 1

        # ── Re-arm exit plans for orphaned option positions ─────────────────
        # Exit plans are created on FILL. Positions restored from DB after a
        # restart do NOT re-fire the fill event, and if the DB held no saved
        # plans (a persistence gap), the restored legs end up with NO exit plan
        # — so the monitor never squares them off and they linger past expiry.
        # For every restored defined-risk option leg lacking a plan, rebuild an
        # EXPIRY-ONLY plan (no price triggers — the wings cap the loss; this
        # mirrors the multi-leg exit design in _on_fill) so it settles at expiry.
        rearmed = 0
        _planned = {p.get("symbol") for p in self.exit_manager.active_plans()}
        for symbol, pos in list(self.portfolio.positions.items()):
            if pos.quantity == 0 or symbol in _planned:
                continue
            inst = pos.instrument
            if inst is None or getattr(inst, "option_type", None) is None or inst.expiry is None:
                continue
            plan = ExitPlan(
                plan_id=f"rearm_{symbol}",
                instrument=inst,
                symbol=symbol,
                entry_price=pos.average_price,
                quantity=abs(pos.quantity),
                strategy_name="short_vol",
                side="SELL" if pos.quantity < 0 else "BUY",
                stop_loss_price=None,
                target_price=None,
                trailing_pct=None,
                expiry_date=inst.expiry,
                partial_exit_enabled=False,
            )
            self.exit_manager.register(plan)
            try:
                self.db.save_exit_plan(plan.to_dict(), execution_mode=exec_mode)
            except Exception as exc:
                note_swallowed("restore_state.rearm_exit_plan", exc)
            restored_plans += 1
            rearmed += 1
        if rearmed:
            logger.warning(
                "restore_state: re-armed %d expiry-only exit plan(s) for orphaned option "
                "position(s) that had no plan (persistence gap) — they will now settle at expiry",
                rearmed,
            )

        # Any restored position whose contract already EXPIRED can't be traded out
        # — cash-settle it to intrinsic and remove it (else it stays stuck open).
        try:
            self._settle_expired_positions()
        except Exception as exc:
            note_swallowed("restore_state.settle_expired", exc)

        # Live-feed subscriptions are in-memory only (no DB persistence), so a
        # restart drops them regardless of _on_fill's own subscribe-on-fill fix
        # (2026-08-05) — a position filled in a *previous* process's lifetime
        # gets no benefit from that fix until it is re-subscribed here. Without
        # this, every restart falls back to the flat-MARK_IV Black-Scholes
        # approximation (or worse, raw entry price) for every already-open
        # option leg, same root cause as the FINNIFTY mispricing this was
        # written to fix.
        try:
            open_symbols = [s for s, p in self.portfolio.positions.items() if p.quantity != 0]
            if open_symbols:
                self.live_feed.add_subscriptions(open_symbols)
        except Exception as exc:
            note_swallowed("restore_state.subscribe_open_positions", exc)

        if restored_positions or restored_plans:
            logger.info(
                "restore_state: recovered %d position(s) and %d exit plan(s) for mode=%s",
                restored_positions, restored_plans, exec_mode,
            )
            self.monitor.record_event(
                "state_restored",
                f"Recovered {restored_positions} position(s) and {restored_plans} exit plan(s) from DB",
            )

    def _marked_equity_now(self) -> float:
        """Best-effort MARKED (not cost-basis) equity, using the same price
        chain /portfolio/positions relies on (live tick -> theoretical
        Black-Scholes -> ExitManager's sticky last-known -> entry price).
        Used for the session-start baseline and the equity value in target
        progress. Falls back to entry price per
        position when nothing better is available (e.g. pre-market, no
        feed yet), which degrades to cost-basis equity in the worst case,
        never worse than the old behavior."""
        return self.portfolio.mark_to_market(datetime.now(timezone.utc), self._position_marks()).equity

    def _position_marks(self) -> dict[str, float]:
        """Current price of every open position, through the one shared price
        chain. The equity curve, the daily-loss baseline and the portfolio
        guardian all use this, so they can never disagree about what the
        account is worth. Real prices are remembered for `_last_known_marks`."""
        marks: dict[str, float] = {}
        held: set[str] = set()
        for symbol, pos in list(self.portfolio.positions.items()):
            if pos.quantity == 0:
                continue
            held.add(symbol)
            resolution = self.price_service.resolve(
                symbol, instrument=getattr(pos, "instrument", None), entry_price=pos.average_price
            )
            if resolution.price is None:
                continue
            marks[symbol] = resolution.price
            if resolution.source in ("live", "model"):
                self._last_known_marks[symbol] = resolution.price
        for symbol in set(self._last_known_marks) - held:
            self._last_known_marks.pop(symbol, None)
        return marks

    def _roll_session_baseline(self) -> None:
        """Start a new daily-loss baseline when the IST date has changed.

        Found 2026-12-24: only the agent's 09:00-09:15 pre-market routine did
        this, and the agent usually slept through that window. The baseline
        stayed at 15 December's value, so on 23 December an eight-day change
        was judged against the ONE-day loss limit and tripped the kill switch.
        A stale baseline also works the other way: it can hide a real loss
        after a good week. Callers that are about to judge today's loss call
        this first. MCX closes at 23:30 IST, so the first call after midnight
        marks positions at the previous close."""
        if self._session_baseline_date is None or self._session_baseline_date == now_ist().date():
            return
        try:
            self._establish_session_baseline(force_fresh=False)
            self._sync_goal_governor()
        except Exception as exc:
            note_swallowed("runtime.session_baseline.roll", exc)

    def _sync_goal_governor(self) -> None:
        """Give GoalGovernor the ledger's day-by-day realized P&L."""
        try:
            rows = self.db.daily_pnl_history(limit=252)
            self._goal_governor.load_ledger([float(r["realized_pnl"] or 0.0) for r in rows])
            self._goal_governor.set_realized(self.portfolio.realized_pnl, self._marked_equity_now())
        except Exception as exc:
            note_swallowed("runtime.goal_governor.sync", exc)

    def _establish_session_baseline(self, *, force_fresh: bool = False) -> None:
        """Set the daily-loss circuit breaker's session-start equity.

        audit_results/2026-09-13/AUDIT_REPORT.md finding #7 (high): this
        used to be `self.scheduler.set_session_start_equity(self.portfolio.
        equity)` — COST-BASIS equity (cash + entry cost of open positions),
        recomputed from scratch on every process start including a mid-
        session restart. Cost basis never reflects unrealized P&L, so any
        already-existing unrealized gain/loss on a position carried from a
        prior session (short_vol condors are routinely held for days)
        contaminated every later "today's loss" comparison — and a mid-day
        restart (a routine redeploy, a crash) recomputed the SAME wrong
        cost-basis value instead of preserving whatever this morning's
        premarket routine had already captured.

        Fix: persist one baseline per IST trading date. force_fresh=True
        (the premarket routine — this genuinely IS the start of a new
        trading day) always computes a fresh MARKED equity and overwrites
        today's row. force_fresh=False (process startup, which may be a
        first boot or a mid-session restart) restores today's persisted
        value if one already exists, so a restart can never silently reset
        or corrupt the baseline the day already started with; only when
        nothing is persisted yet for today does it compute fresh (covers a
        cold boot before premarket has run) and persist that.
        """
        today = now_ist().date()
        if not force_fresh:
            try:
                persisted = self.db.get_session_baseline(today)
            except Exception as exc:
                persisted = None
                note_swallowed("runtime.session_baseline.restore", exc)
            if persisted is not None:
                self.scheduler.set_session_start_equity(persisted)
                self._session_baseline_date = today
                return
        equity = self._marked_equity_now()
        self.scheduler.set_session_start_equity(equity)
        self._session_baseline_date = today
        try:
            self.db.save_session_baseline(today, equity)
        except Exception as exc:
            note_swallowed("runtime.session_baseline.persist", exc)

    def _restore_or_seed_goal_governance_baseline(self) -> None:
        """Restore GoalGovernance's persisted annual-tracking anchor, or
        seed one from today's real (post-restore) equity if none exists yet.

        2026-09-19: user-directed reset — GoalGovernance's Jan-1 default
        anchor meant the account's year-to-date loss alone triggered its
        AT_RISK 40% size cut regardless of annual_target_pct (any positive
        target looks unreachable when actual_run_rate is already negative).
        Must run AFTER restore_state() so self.portfolio.equity reflects the
        real, persisted equity rather than a fresh initial_capital. Must
        persist the seeded anchor so a LATER restart restores the SAME
        anchor instead of re-seeding to a new "today" every time — an
        anchor that keeps sliding forward would never accumulate enough
        history for the annual tracking to mean anything."""
        try:
            existing = self.db.get_goal_governance_baseline()
        except Exception as exc:
            note_swallowed("runtime.goal_governance_baseline.load", exc)
            return
        if existing is not None:
            self.goal_governance.reset_baseline(
                start_capital=existing["start_capital"], start_date=existing["start_date"],
            )
            return
        equity = self._marked_equity_now()
        today = now_ist().date()
        self.goal_governance.reset_baseline(start_capital=equity, start_date=today)
        try:
            self.db.save_goal_governance_baseline(today, equity)
        except Exception as exc:
            note_swallowed("runtime.goal_governance_baseline.persist", exc)

    def reset_goal_governance_baseline(self) -> dict:
        """Explicitly re-anchor GoalGovernance to today's real equity —
        for a future deliberate reset (e.g. a new year, or after a large
        drawdown the operator wants to stop being judged against). Not
        called automatically after the first seed; see
        _restore_or_seed_goal_governance_baseline for that one-time path."""
        equity = self._marked_equity_now()
        today = now_ist().date()
        self.goal_governance.reset_baseline(start_capital=equity, start_date=today)
        self.db.save_goal_governance_baseline(today, equity)
        return {"start_date": today.isoformat(), "start_capital": equity}

    async def start_async_services(self) -> None:
        """Start core async services and optional broker-facing loops."""
        await self.scheduler.start()
        await self.exit_manager.start()

        if self.settings.auto_load_instrument_cache:
            self._load_cached_instruments_if_available()

        # Restore state BEFORE starting the feed/agent so the agent sees
        # already-open positions and doesn't create duplicates on its first tick.
        await self.restore_state()
        # Seed the session-start equity so the daily-loss circuit breaker has
        # a baseline. Must be called after restore_state() so portfolio cash
        # is accurate. force_fresh=False: restore today's persisted baseline
        # if this is a mid-session restart, rather than recomputing (finding #7).
        self._establish_session_baseline(force_fresh=False)
        # Must also run after restore_state() so self.portfolio.equity is the
        # real, persisted figure -- see the method's own comment.
        self._restore_or_seed_goal_governance_baseline()
        self._sync_goal_governor()

        # EXEC-1 restart-recovery (PAPER only, self-gated): clear any stale
        # unresolved-order flags left pinning health DEGRADED from before the
        # restart, now that positions are restored for the had_open_position
        # context. No-op in LIVE/BACKTEST.
        try:
            self._run_unresolved_remediation_tick()
        except Exception as exc:
            note_swallowed("startup.unresolved_remediation", exc)

        # Found 2026-09-14 live: on Ganesh Chaturthi (a real exchange holiday
        # the calendar had misclassified as a trading day — since fixed,
        # see agent/market_hours.py's _HOLIDAYS), a routine redeploy for an
        # unrelated fix restarted this process, which unconditionally
        # restarted the live feed with no calendar check at all — unlike
        # daily_scheduler.py's own start_feed/stop_feed jobs, which already
        # skip non-trading days. The agent's own scan loop already checks
        # is_trading_day() and correctly stayed idle, but the feed came up
        # anyway and produced at least one wildly wrong quote for an
        # illiquid holiday instrument (an 18x jump in ~20s), which a
        # concurrent exit's "prefer the live price over the strategy's own
        # estimate" logic then used verbatim — a real, if paper-only, loss
        # that tripped the daily-loss kill switch. Gating auto-start on
        # is_trading_day() here closes the actual gap: a restart on a
        # holiday no longer starts the feed at all.
        live_feed_started = False
        agent_started = False
        if self.settings.auto_start_live_feed and not is_trading_day():
            logger.info("Live feed auto-start requested but today is not a trading day — not starting")
        elif self.settings.auto_start_live_feed and self.settings.angel_one_configured:
            self.start_live_feed()
            live_feed_started = True
        elif self.settings.auto_start_live_feed:
            logger.info("Live feed auto-start requested but Angel One credentials are incomplete")

        if self.settings.auto_start_agent:
            self.agent.start()
            agent_started = True
        self._market_cache_task = (
            asyncio.create_task(self._flush_market_cache()) if self.market_quotes or self._stream_bars else None
        )
        # Continuously sample equity to the DB so the equity curve is never blank
        # (previously written only on fills — empty whenever no new trade fills).
        import asyncio as _aio
        self._snapshot_task = _aio.create_task(self._periodic_snapshot_loop())
        # Runs 24/7 regardless of market hours — unlike the trading agent's
        # scan loop, this is pure observability with nothing to gate on NSE
        # being open.
        self._runtime_monitor_task = (
            _aio.create_task(self._periodic_runtime_monitor_loop())
            if self.settings.enable_runtime_monitor else None
        )
        # Also 24/7 — news is relevant outside trading hours too (after-hours
        # earnings, gap risk for tomorrow's open).
        self._news_fetch_task = (
            _aio.create_task(self._periodic_news_fetch_loop())
            if self.settings.enable_news_feed else None
        )
        # Also 24/7, and independent of any one strategy's own exit logic —
        # see _periodic_portfolio_guardian_loop's own docstring for why.
        self._portfolio_guardian_task = (
            _aio.create_task(self._periodic_portfolio_guardian_loop())
            if self.settings.enable_portfolio_guardian else None
        )
        # Also always started — the tick itself is a no-op outside LIVE mode
        # (PAPER/BACKTEST have no separate broker to reconcile against), same
        # gating style as _can_submit_live_orders elsewhere.
        self._reconciliation_task = (
            _aio.create_task(self._periodic_reconciliation_loop())
            if self.settings.enable_reconciliation else None
        )
        # Market-hours-gated option-chain snapshots, so per-underlying ATM IV
        # history accumulates for the VRP signal (see the loop's docstring —
        # this history cannot be back-filled, so it only exists if recorded).
        self._chain_capture_skip_passes = 0
        self._chain_capture_task = (
            _aio.create_task(self._periodic_chain_capture_loop())
            if self.settings.enable_chain_capture else None
        )
        # Patient, out-of-band candle-cache warmer: fills the per-underlying
        # daily-bar cache in the background so the cold market open never forces
        # the decision scan to storm Angel's rate-limited candle API (2026-12-11).
        self._candle_cache_warmer_task = (
            _aio.create_task(self._candle_cache_warmer_loop())
            if os.getenv("CANDLE_CACHE_WARM_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
            else None
        )
        self.monitor.record_event(
            "async_services_started",
            (
                "Scheduler and ExitManager started; "
                f"agent_auto_started={agent_started}; live_feed_auto_started={live_feed_started}"
            ),
        )

    def _load_cached_instruments_if_available(self) -> bool:
        cache_path = self.angel_one_instruments.cache_path
        if not cache_path.exists():
            logger.info("Angel One instrument cache not found; using synthetic universe")
            return False
        try:
            self.load_cached_angel_one_instruments()
            logger.info("Loaded Angel One instrument cache from %s", cache_path)
            return True
        except Exception as exc:
            logger.warning("Could not load Angel One instrument cache %s: %s", cache_path, exc)
            return False

    async def stop_async_services(self) -> None:
        """Stop scheduler and exit manager gracefully, then persist ML model state."""
        self.agent.stop()
        snap_task = getattr(self, "_snapshot_task", None)
        if snap_task is not None:
            snap_task.cancel()
        monitor_task = getattr(self, "_runtime_monitor_task", None)
        if monitor_task is not None:
            monitor_task.cancel()
        news_task = getattr(self, "_news_fetch_task", None)
        if news_task is not None:
            news_task.cancel()
        guardian_task = getattr(self, "_portfolio_guardian_task", None)
        if guardian_task is not None:
            guardian_task.cancel()
        reconciliation_task = getattr(self, "_reconciliation_task", None)
        if reconciliation_task is not None:
            reconciliation_task.cancel()
        warmer_task = getattr(self, "_candle_cache_warmer_task", None)
        if warmer_task is not None:
            warmer_task.cancel()
        await self.scheduler.stop()
        await self.exit_manager.stop()
        self.live_feed.stop()
        cache_task = getattr(self, "_market_cache_task", None)
        if cache_task is not None:
            cache_task.cancel()
            await asyncio.gather(cache_task, return_exceptions=True)
            await asyncio.to_thread(self._flush_market_cache_once)
        try:
            import os as _os
            _os.makedirs(self._model_dir, exist_ok=True)
            self.meta_model.save(f"{self._model_dir}/meta_model.json")
            self._meta_labeler.save(f"{self._model_dir}/meta_labeler.json")
            if self.regime_classifier.is_trained:
                self.regime_classifier.save(f"{self._model_dir}/regime_classifier")
        except Exception as _save_err:
            import logging as _log
            _log.getLogger(__name__).warning("Failed to persist ML models: %s", _save_err)
        self.monitor.record_event("async_services_stopped", "Scheduler and ExitManager stopped")

    # ------------------------------------------------------------------
    # Autonomous trading agent
    # ------------------------------------------------------------------

    def start_agent(self, scan_interval: int | None = None) -> dict:
        return self.agent.start(scan_interval=scan_interval)

    def stop_agent(self) -> dict:
        return self.agent.stop()

    def agent_status(self) -> dict:
        return self.agent.status()

    def set_agent_interval(self, seconds: int) -> dict:
        return self.agent.set_interval(seconds)

    def run_backtest(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        underlyings = tuple(payload.get("underlyings") or SCAN_UNDERLYINGS)
        start_raw = payload.get("start", "2026-01-01")
        start = date.fromisoformat(start_raw) if isinstance(start_raw, str) else start_raw
        config = BacktestConfig(
            starting_capital=float(payload.get("starting_capital", self.settings.initial_capital)),
            start=start,
            days=int(payload.get("days", 30)),
            underlyings=underlyings,
            max_drawdown=float(payload.get("max_drawdown", self.settings.max_drawdown)),
            strategy_names=tuple(payload["strategy_names"]) if payload.get("strategy_names") else None,
        )
        result = self.backtest_engine.run(config)
        return result.to_dict()

    def universe(self) -> list[dict]:
        return self._serialize_universe(self.instrument_master)

    def data_status(self) -> dict:
        cache_path = self.angel_one_instruments.cache_path
        freshness = self.instrument_freshness.status()
        return {
            "instrument_source": "angel_one",
            "instrument_cache_path": str(cache_path),
            "instrument_cache_exists": cache_path.exists(),
            "current_universe_count": len(self.instrument_master.instruments),
            "current_universe_source": "runtime",
            "instrument_master_is_synthetic": freshness["is_synthetic"],
            "instrument_last_refresh_at": freshness["last_refresh_at"],
            "instrument_refresh_source": freshness["source"],
            "auto_load_instrument_cache": self.settings.auto_load_instrument_cache,
            "historical_data_requires_credentials": True,
            "angel_one_configured": self.settings.angel_one_configured,
        }

    def account_status(self) -> dict:
        # audit_results/2026-09-13/AUDIT_REPORT.md finding #2 (high): whether
        # the control plane is running with auth enabled was not visible
        # anywhere an operator would see it (only a startup log line — see
        # api/app.py). This endpoint is itself unauthenticated, but that
        # doesn't change the actual exposure: anyone probing without a
        # token already discovers auth is off on the very first mutating
        # call they try; naming it here is for the legitimate operator's
        # own visibility, not new information for an attacker.
        from trading_platform.api.auth import _auth_disabled
        return {
            "broker": self.settings.broker,
            "angel_one_configured": self.settings.angel_one_configured,
            "read_only_available": self.settings.angel_one_configured,
            "live_orders_possible": self._can_submit_live_orders(),
            "live_armed": self.live_armed,
            "kill_switch_active": self.kill_switch_active,
            "api_auth_enabled": not _auth_disabled(self.settings),
        }

    def account_snapshot(self) -> dict:
        if not self.settings.angel_one_configured:
            raise ValueError("Angel One credentials are required for account snapshot")
        snapshot = AngelOneBrokerClient(self.settings).read_only_snapshot()
        return {
            "broker": "ANGEL_ONE",
            "execution_mode": self.execution_mode.value,
            "live_orders_possible": self._can_submit_live_orders(),
            "live_armed": self.live_armed,
            "snapshot": snapshot,
        }

    def refresh_angel_one_instruments(self) -> dict:
        result = self.angel_one_instruments.refresh()
        # Guard against a partial/truncated download silently replacing a good
        # chain (the full Angel One master is ~120k instruments). A tiny parse
        # means the download was cut short — keep the existing master.
        if result.parsed_count < 50_000:
            logger.critical(
                "Instrument refresh returned only %d parsed (<50k) — likely a truncated "
                "download; keeping existing master (%d instruments).",
                result.parsed_count, len(self.instrument_master.instruments),
            )
            self.monitor.record_event(
                "instrument_refresh_truncated",
                f"Refresh parsed only {result.parsed_count}; kept existing master",
                severity="CRITICAL",
            )
            return {"source": result.source, "parsed_count": result.parsed_count,
                    "kept_existing": True}
        self.instrument_master = self.angel_one_instruments.load_cached()
        self._rebuild_market_engines()
        # Record this as a real refresh so the readiness gate flips
        # from "synthetic" to "fresh".
        self.instrument_freshness.record_refresh(
            source=result.source,
            parsed_count=result.parsed_count,
        )
        return {
            "source": result.source,
            "cache_path": result.cache_path,
            "raw_count": result.raw_count,
            "parsed_count": result.parsed_count,
            "skipped_count": result.skipped_count,
        }

    def load_cached_angel_one_instruments(self) -> dict:
        self.instrument_master = self.angel_one_instruments.load_cached()
        self._rebuild_market_engines()
        parsed = len(self.instrument_master.instruments)
        # Cached load counts as a real refresh — the cache file came
        # from a real Angel One pull. Source stamps the cache path so
        # operators can tell which file was loaded.
        self.instrument_freshness.record_refresh(
            source=f"cache:{self.angel_one_instruments.cache_path}",
            parsed_count=parsed,
        )
        return {
            "cache_path": str(self.angel_one_instruments.cache_path),
            "parsed_count": parsed,
        }

    def historical_candles(self, payload: dict) -> dict:
        symbol = str(payload["symbol"])
        instrument = self.instrument_master.get(symbol)
        from_dt = datetime.fromisoformat(str(payload["from"]).replace("Z", "+00:00"))
        to_dt = datetime.fromisoformat(str(payload["to"]).replace("Z", "+00:00"))
        interval = str(payload.get("interval", "ONE_DAY"))
        with background_requests():
            bars = self.angel_one_history.get_candles(instrument, from_dt, to_dt, interval)
        return {
            "symbol": symbol,
            "interval": interval,
            "count": len(bars),
            "bars": [
                {
                    "timestamp": bar.timestamp.isoformat(),
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                }
                for bar in bars
            ],
        }

    def _serialize_universe(self, instrument_master) -> list[dict]:
        return [
            {
                "symbol": instrument.symbol,
                "exchange": instrument.exchange.value,
                "segment": instrument.segment.value,
                "type": instrument.instrument_type.value,
                "underlying": instrument.underlying,
                "expiry": instrument.expiry.isoformat() if instrument.expiry else None,
                "strike": instrument.strike,
                "option_type": instrument.option_type.value if instrument.option_type else None,
                "lot_size": instrument.lot_size,
            }
            for instrument in instrument_master.all()
        ]

    def _rebuild_market_engines(self) -> None:
        self.backtest_engine = BacktestEngine(self.instrument_master)
        self.strategy_evaluator = StrategyEvaluator(self.backtest_engine, self.strategy_factory)
        self.walk_forward_evaluator = WalkForwardEvaluator(self.backtest_engine)
        self.expiry_calendar = ExpiryCalendar(self.instrument_master)
        self.contract_selector = ContractSelector(self.instrument_master)
        self.option_chain_builder = OptionChainBuilder(self.instrument_master)
        self.rollover_planner = RolloverPlanner(self.instrument_master)
        # Note: options_chain_collector holds `self` and reads instrument_master
        # lazily, so it needs no reconstruction here despite the rebuild above.
        # Rebuild the options service so it uses the fresh calendar/chain builder.
        if hasattr(self, "_options_service"):
            self._options_service = self._build_options_service()
        # Rebuild the live-feed service so it resolves symbols against the fresh master.
        if hasattr(self, "_live_feed_service"):
            self._live_feed_service = self._build_live_feed_service()
        self.decision_pipeline = DecisionPipeline(
            self.instrument_master,
            self.strategy_factory,
            self.risk_engine,
            self.portfolio,
            self.synthetic_data,
            live_feed=self.live_feed,
            history_provider=self.angel_one_history if self.settings.angel_one_configured else None,
            feature_store=self.feature_store,
            regime_classifier=self.regime_classifier,
            meta_model=self.meta_model,
        )

    def preview_order(self, payload: dict) -> dict:
        intent = self._intent_from_payload(payload)
        now = datetime.now(timezone.utc)
        mark_prices = self._mark_prices_for_intent(intent, payload)
        snapshot = self.portfolio.mark_to_market(now, mark_prices)
        preview_payload = {**payload, "_gate_phase": "preview", "_trace_side_effects": False}
        decision = self._evaluate_final_execution_gate(intent, now, mark_prices, preview_payload)
        return {
            "mode": self.execution_mode.value,
            "approved": decision.approved,
            "reason": decision.reason,
            "risk_score": decision.risk_score,
            "final_gate": decision.to_dict(),
            "intent": self._serialize_intent(intent),
            "portfolio": asdict(snapshot),
            "live_orders_possible": self._can_submit_live_orders(),
        }

    def simulate_order(self, payload: dict) -> dict:
        if self.execution_mode != ExecutionMode.PAPER:
            raise ValueError("Paper simulation requires runtime mode PAPER")
        intent = self._intent_from_payload(payload)
        now = datetime.now(timezone.utc)
        mark_prices = self._mark_prices_for_intent(intent, payload)
        router = ExecutionRouter(
            broker=self.paper_broker,
            risk_engine=self.risk_engine,
            portfolio=self.portfolio,
            execution_mode=self.execution_mode,
            live_armed=False,
            kill_switch_active=self.kill_switch_active,
            final_gate=self._evaluate_final_execution_gate,
        )
        report = router.submit(intent, now, mark_prices)
        if report.trade:
            raw = report.broker_result.raw if report.broker_result and report.broker_result.raw else {}
            self._append_trace_event_for_intent(
                intent,
                "broker_filled",
                "ExecutionRouter",
                {
                    "trade_id": report.trade.trade_id,
                    "fill_price": report.trade.price,
                    "quantity": report.trade.quantity,
                    "side": report.trade.side.value,
                    "slippage_pct": raw.get("slippage_pct"),
                    "reference_price": raw.get("reference_price"),
                },
            )
            self._record_paper_fill(
                intent,
                report.trade,
                source="paper_order",
                broker_result=report.broker_result,
            )
        self.monitor.record_order(self._serialize_order(report.order))
        self.monitor.record_event("paper_order", f"Paper order {report.order.status.value}", metadata={"symbol": intent.instrument.symbol})
        if report.trade:
            self.db.save_trade(report.trade, execution_mode="PAPER")
        snapshot = self.portfolio.mark_to_market(now, mark_prices)
        self.db.save_snapshot(snapshot, execution_mode="PAPER")
        self.db.save_risk_event(
            event_type="order_evaluated",
            reason=report.risk_decision.reason,
            symbol=intent.instrument.symbol,
            risk_score=report.risk_decision.risk_score,
            approved=report.risk_decision.approved,
        )
        return {
            "mode": self.execution_mode.value,
            "order": self._serialize_order(report.order),
            "risk_decision": asdict(report.risk_decision),
            "trade": self._serialize_trade(report.trade) if report.trade else None,
            "trace_id": intent.signal.metadata.get("trace_id", ""),
            "portfolio": asdict(snapshot),
        }

    async def enqueue_order(self, payload: dict) -> dict:
        intent = self._intent_from_payload(payload)
        return await self._enqueue_intent_with_controls(intent, payload)

    async def _enqueue_intent_with_controls(self, intent: OrderIntent, payload: dict | None = None) -> dict:
        payload = payload or {}
        trace_id = self._ensure_trace_for_intent(intent, source="runtime_enqueue")
        # TCA arrival price (REDESIGN §6.4): the mark AT SUBMISSION is the
        # benchmark implementation shortfall is measured against, and it is
        # only observable here — by fill time the market has moved and the
        # original reference is gone forever. Captured before any gate can
        # reject, so a rejected order simply never produces a TCA record.
        self._record_tca_arrival(intent)
        gate_payload = {**payload}
        gate_payload.setdefault("_gate_phase", "enqueue_preflight")
        final_decision = self._evaluate_final_execution_gate(intent, payload=gate_payload)
        if not final_decision.approved:
            self._record_final_gate_rejection(intent, final_decision)
            return {
                "enqueued": False,
                "approval_required": False,
                "risk_rejected": True,
                "final_gate": final_decision.to_dict(),
                "trace_id": trace_id,
                "idempotency_key": intent.idempotency_key,
            }

        if self._requires_manual_approval(intent) and not bool(payload.get("manual_approved", False)):
            expiry_seconds = int(payload.get("approval_expiry_seconds", 300))
            request = self.manual_approval.submit(intent, expiry_seconds=expiry_seconds)
            self.oms.append(
                event_type="manual_approval_requested",
                order_id=intent.idempotency_key,
                idempotency_key=intent.idempotency_key,
                symbol=intent.instrument.symbol,
                strategy_name=intent.signal.strategy_name,
                side=intent.signal.side.value,
                quantity=intent.quantity,
                price=intent.limit_price or intent.signal.price,
                priority=int(intent.priority),
                metadata={
                    "trace_id": intent.signal.metadata.get("trace_id", ""),
                    "request_id": request.request_id,
                    "expires_at": request.expires_at.isoformat(),
                },
            )
            self._append_trace_event_for_intent(
                intent,
                "manual_approval_requested",
                "ManualApprovalGate",
                {"request_id": request.request_id, "expires_at": request.expires_at.isoformat()},
            )
            self.event_bus.publish(
                "order.manual_approval_requested.v1",
                {
                    "request_id": request.request_id,
                    "idempotency_key": intent.idempotency_key,
                    "symbol": intent.instrument.symbol,
                    "notional_value": intent.notional_value,
                },
                "control",
            )
            return {
                "enqueued": False,
                "approval_required": True,
                "approval_request": request.to_dict(),
                "trace_id": trace_id,
                "idempotency_key": intent.idempotency_key,
            }

        event_id = await self.scheduler.enqueue(intent)
        self._append_trace_event_for_intent(
            intent,
            "order_queued",
            "ExecutionScheduler",
            {"event_id": event_id},
        )
        return {
            "enqueued": True,
            "approval_required": False,
            "event_id": event_id,
            "trace_id": trace_id,
            "idempotency_key": intent.idempotency_key,
        }

    def _requires_manual_approval(self, intent: OrderIntent) -> bool:
        if intent.priority < OrderPriority.ENTRY:
            return False
        event_risk_state = self.event_risk.check()
        # LIVE_MANUAL_APPROVAL always gates every order through human review.
        if self.execution_mode == ExecutionMode.LIVE_MANUAL_APPROVAL:
            return True
        # Event-risk escalation requires approval regardless of source.
        if event_risk_state.recommended_action == "MANUAL_APPROVAL":
            return True
        # PAPER mode: agent-generated orders bypass notional threshold — no human
        # is available to approve paper trades and blocking them means the system
        # never generates fills, making the paper run useless.
        is_agent_auto = bool(intent.signal.metadata.get("agent_auto", False))
        if self.execution_mode == ExecutionMode.PAPER and is_agent_auto:
            return False
        # Notional-threshold check (applies to PAPER manual orders and all LIVE orders).
        if self.manual_approval.requires_approval(intent):
            return True
        # Plain LIVE mode: agent-generated orders bypass the blanket manual gate.
        if self.execution_mode == ExecutionMode.LIVE:
            return not is_agent_auto
        return False

    def manual_approval_status(self) -> dict:
        pending = self.manual_approval.pending_requests()
        return {
            "pending_count": len(pending),
            "approval_threshold_notional": self.manual_approval.approval_threshold_notional,
            "pending": pending,
        }

    # Max drift between the price the order was decided at and the live price
    # at approval time. Beyond this, "approve" would execute a materially
    # different trade than the one the human reviewed (audit fix M8).
    _APPROVAL_MAX_PRICE_DRIFT_PCT = 0.01

    async def approve_order(self, request_id: str, payload: dict | None = None) -> dict:
        payload = payload or {}
        pending = self.manual_approval._pending.get(request_id)
        if pending is not None and pending.intent is not None:
            decided_price = float(pending.intent.signal.price or 0.0)
            tick = self.live_feed.latest_tick(pending.intent.instrument.symbol)
            live_price = float(getattr(tick, "last_price", 0.0) or 0.0) if tick else 0.0
            if decided_price > 0 and live_price > 0:
                drift = abs(live_price - decided_price) / decided_price
                if drift > self._APPROVAL_MAX_PRICE_DRIFT_PCT:
                    self.manual_approval.reject(
                        request_id,
                        note=f"auto-rejected: price drifted {drift:.2%} during approval "
                             f"(decided {decided_price:.2f}, now {live_price:.2f})",
                    )
                    raise ValueError(
                        f"price_drift_rejected: market moved {drift:.2%} since this order was "
                        f"submitted for approval (limit {self._APPROVAL_MAX_PRICE_DRIFT_PCT:.0%}). "
                        "Re-run the scan to generate a fresh order."
                    )
        request = self.manual_approval.approve(request_id, str(payload.get("approval_reason", "")))
        if request.intent is None:
            raise ValueError("Approval request has no order intent")
        self.oms.append(
            event_type="manual_approval_approved",
            order_id=request.intent.idempotency_key,
            idempotency_key=request.intent.idempotency_key,
            symbol=request.intent.instrument.symbol,
            strategy_name=request.intent.signal.strategy_name,
            metadata={
                "trace_id": request.intent.signal.metadata.get("trace_id", ""),
                "request_id": request.request_id,
                "reviewer_note": request.reviewer_note,
            },
        )
        self._append_trace_event_for_intent(
            request.intent,
            "manual_approval_approved",
            "ManualApprovalGate",
            {"request_id": request.request_id, "reviewer_note": request.reviewer_note},
        )
        self.event_bus.publish(
            "order.manual_approval_approved.v1",
            {"request_id": request.request_id, "idempotency_key": request.intent.idempotency_key},
            "control",
        )
        enqueued = await self._enqueue_intent_with_controls(
            request.intent,
            {"manual_approved": True, "_gate_phase": "manual_approval_enqueue"},
        )
        return {"approved": True, "request": request.to_dict(), "enqueue": enqueued}

    def reject_order(self, request_id: str, payload: dict | None = None) -> dict:
        payload = payload or {}
        request = self.manual_approval.reject(request_id, str(payload.get("reason", "")))
        if request.intent is not None:
            self.oms.append(
                event_type="manual_approval_rejected",
                order_id=request.intent.idempotency_key,
                idempotency_key=request.intent.idempotency_key,
                symbol=request.intent.instrument.symbol,
                strategy_name=request.intent.signal.strategy_name,
                rejection_reason=request.reviewer_note,
                metadata={
                    "trace_id": request.intent.signal.metadata.get("trace_id", ""),
                    "request_id": request.request_id,
                },
            )
            self._append_trace_event_for_intent(
                request.intent,
                "manual_approval_rejected",
                "ManualApprovalGate",
                {"request_id": request.request_id, "reason": request.reviewer_note},
            )
        self.event_bus.publish(
            "order.manual_approval_rejected.v1",
            {"request_id": request.request_id},
            "control",
        )
        return {"rejected": True, "request": request.to_dict()}

    async def place_options_canary(self, underlying: str | None = None,
                                    strategy_name: str = "options_canary",
                                    lots: int | None = None) -> dict:
        """Options-pipeline heartbeat (OPTIONS_CANARY / COMMODITY_CANARY). Places
        ONE small, defined-risk option multi-leg order to prove the whole options
        path works end-to-end: chain -> multi-leg build -> OMS -> fill -> ExitPlan
        -> dashboard. Prefers a long straddle (BUY call + BUY put at ATM: max loss =
        premium paid, NO short leg, no tail risk) and falls back to a condor only
        if the straddle can't build in the current regime. Works for any underlying
        whose own option chain is listed — index (NIFTY, SENSEX, …) or MCX
        commodity (CRUDEOILM, …) — because the build path prices off the
        underlying's own chain/strike-step/lot. Fills are labelled with
        `strategy_name` (default 'options_canary'; 'commodity_canary' for MCX),
        and _on_fill excludes any '*canary*' strategy from the ML learning loop,
        so this never pollutes the validated short_vol stats. It is NOT a strategy
        and NOT edge — a deliberate plumbing test. PAPER only: refused in any other
        mode."""
        underlying = (underlying or os.getenv("OPTIONS_CANARY_UNDERLYING", "NIFTY")).strip().upper()
        async with self._options_canary_lock:
            return await self._place_options_canary(underlying, strategy_name, lots)

    async def _place_options_canary(self, underlying: str, strategy_name: str, lots: int | None) -> dict:
        if self.execution_mode != ExecutionMode.PAPER:
            return {"submitted": False,
                    "reason": f"options canary is PAPER-only; refused in {self.execution_mode.value} mode"}
        ex = getattr(self, "short_vol_executor", None)
        if ex is None:
            return {"submitted": False, "reason": "short_vol_executor unavailable"}
        if ex.has_open_condor(underlying):
            return {"submitted": False, "reason": "An option position is already open", "underlying": underlying}
        if lots is None:
            lots = int(os.getenv("OPTIONS_CANARY_LOTS", "1"))
        lots = max(1, int(lots))
        # CANARY heartbeat mode (Option A, user-chosen 2026-12-11). By default the
        # canary FORCES one tiny defined-risk ATM long straddle regardless of the
        # VRP edge gate, so the options path (chain -> build -> OMS -> fill ->
        # ExitPlan -> dashboard) is PROVEN live every trading day even when no vol
        # edge exists. Forced entry is long_straddle ONLY — a pure debit (max loss
        # = premium paid, no short leg), never a forced credit structure. The fill
        # is labelled '*canary*' and excluded from every ML / short_vol stat, so
        # this is a plumbing proof, never an edge claim. Set
        # OPTIONS_CANARY_FORCE_ENTRY=false for Option B (edge-gated: fires only
        # when VRP actually permits a trade).
        force = os.getenv("OPTIONS_CANARY_FORCE_ENTRY", "true").strip().lower() in {"1", "true", "yes", "on"}
        structures = ("long_straddle",) if force else ("long_straddle", "condor")
        plan = None
        plan_structure = ""
        build_reasons = []
        for structure in structures:
            try:
                built = await asyncio.to_thread(
                    ex.build, underlying, None, structure,
                    force and structure == "long_straddle",
                )
            except Exception as exc:
                return {"submitted": False, "reason": f"build error ({structure}): {exc}"}
            if built.get("legs"):
                plan, plan_structure = built, structure
                break
            # Surface WHY each structure failed to build (real-quote missing,
            # strike unresolved, chain too narrow, …) instead of a generic
            # "chain unavailable" — this opacity is why a stuck canary looked
            # identical to "no edge" for weeks. With force on, the VRP gate is
            # no longer a possible reason — only genuine data/chain/cost reasons.
            build_reasons.append(f"{structure}: {built.get('reason') or 'no legs'}")
        if plan is None:
            return {"submitted": False,
                    "reason": "no defined-risk option structure buildable right now — "
                              + " | ".join(build_reasons)}
        built_lots = max(1, int(plan.get("lots", 1) or 1))
        exp = plan.get("expiry", "")
        group_id = f"{strategy_name}_{underlying}_{exp}_{datetime.now(timezone.utc).timestamp():.0f}"
        legs_payload = []
        for leg in plan["legs"]:
            one_lot_qty = max(1, int(leg["quantity"]) // built_lots)
            legs_payload.append({
                "symbol": leg["symbol"], "side": leg["side"], "price": leg["price"],
                "quantity": one_lot_qty * lots,
                "strategy_name": strategy_name,
                "product_type": "CARRYFORWARD",
                "metadata": {"canary": True, "structure": plan_structure,
                             "expiry": exp, "is_wing": leg.get("is_wing", False)},
            })
        result = await self.submit_multi_leg({
            "legs": legs_payload, "strategy_name": strategy_name, "group_id": group_id,
        })
        if not result.get("multi_leg_order", {}).get("all_filled"):
            return {"submitted": False, "reason": "Canary did not fill all legs",
                    "underlying": underlying, "execution": result}
        logger.info("%s: submitted %s %s (%d legs, %d lot[s])",
                    strategy_name.upper(), plan_structure, underlying, len(legs_payload), lots)
        return {"submitted": True, "structure": plan_structure, "underlying": underlying,
                "lots": lots, "expiry": exp, "plan": plan, "execution": result}

    async def submit_multi_leg(self, payload: dict) -> dict:
        raw_legs = payload.get("legs") or []
        if len(raw_legs) < 2:
            raise ValueError("multi-leg order requires at least two legs")
        strategy_name = str(payload.get("strategy_name", "multi_leg_strategy"))
        intents = []
        group_id = str(payload.get("group_id") or f"ml_{datetime.now(timezone.utc).timestamp():.0f}")
        for index, raw_leg in enumerate(raw_legs, start=1):
            leg_payload = dict(raw_leg)
            leg_payload.setdefault("strategy_name", strategy_name)
            # ENTRY, not PROTECTIVE_MULTI_LEG/HEDGE: _on_fill (api/runtime.py,
            # `if intent.priority != OrderPriority.ENTRY`), the event-risk gate,
            # and the capital-protection gate (execution/scheduler.py) all use
            # priority-relative-to-ENTRY as an entry/exit classifier. The old
            # defaults collided with that and silently (a) skipped ExitPlan
            # registration for every multi-leg entry, (b) bypassed event-risk
            # and capital-protection checks. Callers that submit a CLOSING
            # multi-leg order must explicitly pass a non-ENTRY priority (e.g.
            # "TARGET"/"STOP_LOSS") plus metadata={"opens_position": False}.
            leg_payload.setdefault("priority", "ENTRY")
            metadata = dict(leg_payload.get("metadata") or {})
            metadata.update({"multi_leg_group": group_id, "leg_index": index})
            leg_payload["metadata"] = metadata
            intents.append(self._intent_from_payload(leg_payload))

        # HEDGE-FIRST SEQUENCING (REDESIGN_PROMPT.md §6.3).
        #
        # MultiLegManager.submit() fills legs SEQUENTIALLY, awaiting each broker
        # fill before sending the next. ShortVolStrategy builds a condor as
        # (SELL call, BUY call wing, SELL put, BUY put wing) — so submitting in
        # construction order sold a short option and only THEN bought its
        # protection, leaving the account holding a genuinely naked short option
        # for the duration of that round trip. That is exactly the exposure
        # `block_naked_option_selling` exists to forbid; the manager's rollback
        # covers a leg *failing*, not the open window during normal operation.
        #
        # Ordering BUY legs before SELL legs is correct for BOTH directions,
        # which is why it can be applied unconditionally:
        #   opening — buy the protective wings, then sell the short strikes;
        #   closing — buy back the short strikes (removing the risk), then
        #             sell the wings.
        # Buying can only reduce short exposure or add protection; selling can
        # only create or increase it. Stable sort, so relative order within the
        # buy group and within the sell group is untouched.
        intents.sort(key=lambda i: 0 if i.signal.side == Side.BUY else 1)

        combined_notional = sum(intent.notional_value for intent in intents)
        if self.execution_mode.value.startswith("LIVE") and not bool(payload.get("manual_approved", False)):
            requests = [
                self.manual_approval.submit(intent, expiry_seconds=int(payload.get("approval_expiry_seconds", 300)))
                for intent in intents
            ]
            for request in requests:
                if request.intent:
                    self.oms.append(
                        event_type="manual_approval_requested",
                        order_id=request.intent.idempotency_key,
                        idempotency_key=request.intent.idempotency_key,
                        symbol=request.intent.instrument.symbol,
                        strategy_name=request.intent.signal.strategy_name,
                        metadata={"request_id": request.request_id, "multi_leg_group": group_id},
                    )
            return {
                "submitted": False,
                "approval_required": True,
                "group_id": group_id,
                "combined_notional": combined_notional,
                "approval_requests": [request.to_dict() for request in requests],
            }

        self.oms.append(
            event_type="multi_leg_created",
            order_id=group_id,
            metadata={"strategy_name": strategy_name, "leg_count": len(intents), "combined_notional": combined_notional},
        )
        result = await self.multi_leg_manager.submit(intents, strategy_name=strategy_name)
        self.oms.append(
            event_type="multi_leg_rolled_back" if result.rolled_back else "multi_leg_completed",
            order_id=result.order_id,
            metadata=result.to_dict(),
        )
        self.event_bus.publish(
            "multi_leg.completed.v1",
            result.to_dict(),
            "execution",
        )
        return {"submitted": True, "approval_required": False, "multi_leg_order": result.to_dict()}

    async def square_off(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        from trading_platform.domain.enums import SquareOffScope

        scope = SquareOffScope(str(payload.get("scope", "GLOBAL")).upper())
        # exclude_segments lets a scheduled sweep (e.g. the daily 15:20 IST EOD
        # job) skip position types it shouldn't touch — options/short-vol legs
        # are held for days on their own expiry-based ExitPlan, not squared off
        # intraday. A genuine manual/kill-switch GLOBAL square-off (no
        # exclude_segments passed) still flattens everything, options included.
        exclude_segments = payload.get("exclude_segments")
        symbols = None
        if exclude_segments:
            excluded = {str(s).upper() for s in exclude_segments}
            symbols = [
                sym for sym, pos in self.portfolio.positions.items()
                if pos.quantity != 0 and pos.instrument.segment.value not in excluded
            ]
        result = await self.square_off_manager.square_off(
            scope=scope,
            strategy_name=payload.get("strategy_id") or payload.get("strategy_name"),
            symbol=str(payload["symbol"]).upper() if payload.get("symbol") else None,
            symbols=symbols,
            reason=str(payload.get("reason") or "manual_square_off"),
        )
        self.oms.append(
            event_type="square_off_requested",
            order_id=f"square_off:{result['timestamp']}",
            metadata={**result, "reason": payload.get("reason", "")},
        )
        try:
            self.db.save_risk_event(
                event_type="square_off_requested",
                reason=str(payload.get("reason") or "manual_square_off"),
                symbol=str(payload["symbol"]).upper() if payload.get("symbol") else None,
                approved=True,
            )
        except Exception as exc:
            note_swallowed("square_off.save_risk_event", exc)
        if self.execution_mode == ExecutionMode.PAPER:
            try:
                self.paper_learning_journal.append(
                    "emergency_square_off",
                    trace_id=str(payload.get("trace_id") or ""),
                    symbol=str(payload.get("symbol") or ""),
                    strategy_name=str(payload.get("strategy_name") or payload.get("strategy_id") or ""),
                    execution_mode=self.execution_mode.value,
                    source="runtime.square_off",
                    payload={**result, "reason": payload.get("reason", "")},
                )
            except Exception as exc:
                note_swallowed("square_off.paper_learning_journal", exc)
        self.event_bus.publish("square_off.requested.v1", result, "control")
        return result

    def broker_capability_status(self) -> dict:
        broker_name = getattr(self.broker_client(), "name", self.settings.broker)
        return {
            "active_broker": broker_name,
            "active_capabilities": self.broker_capabilities.get(broker_name).__dict__,
            "brokers": self.broker_capabilities.all_brokers(),
        }

    def event_bus_summary(self) -> dict:
        return self.event_bus.summary()

    def event_bus_events(self, limit: int = 100, stream: str | None = None) -> dict:
        events = self.event_bus.recent(limit=limit, stream=stream)
        return {"count": len(events), "events": events, "stream": stream}

    def _intent_from_payload(self, payload: dict) -> OrderIntent:
        symbol = str(payload["symbol"]).upper()
        instrument = self.instrument_master.get(symbol)
        # Accept side as a Side enum (Pydantic model_dump passes the enum) or a
        # raw string; str(Side.BUY) yields "Side.BUY", so normalise via .value.
        _raw_side = payload.get("side", "BUY")
        side = _raw_side if isinstance(_raw_side, Side) else Side(str(_raw_side).upper())
        price = float(payload.get("price") or payload.get("limit_price") or 0)
        if price <= 0:
            raise ValueError("price must be positive")
        quantity = int(payload.get("quantity", 1))
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        metadata = dict(payload.get("metadata") or {})
        signal = Signal(
            strategy_name=str(payload.get("strategy_name", "manual_preview")),
            symbol=instrument.symbol,
            side=side,
            confidence=float(payload.get("confidence", 1.0)),
            price=price,
            reason=str(payload.get("reason", "manual order preview")),
            created_at=datetime.now(timezone.utc),
            metadata=metadata,
        )
        priority = payload.get("priority", OrderPriority.ENTRY)
        if isinstance(priority, str):
            priority = OrderPriority[priority.upper()] if not priority.isdigit() else OrderPriority(int(priority))
        elif isinstance(priority, int):
            priority = OrderPriority(priority)
        return OrderIntent(
            signal=signal,
            instrument=instrument,
            quantity=quantity,
            order_type=OrderType(str(payload.get("order_type", "MARKET")).upper()),
            product_type=ProductType(str(payload.get("product_type", "INTRADAY")).upper()),
            limit_price=float(payload["limit_price"]) if payload.get("limit_price") is not None else None,
            stop_loss=float(payload["stop_loss"]) if payload.get("stop_loss") is not None else None,
            target=float(payload["target"]) if payload.get("target") is not None else None,
            priority=priority,
        )

    def _serialize_intent(self, intent: OrderIntent) -> dict:
        return {
            "symbol": intent.instrument.symbol,
            "exchange": intent.instrument.exchange.value,
            "segment": intent.instrument.segment.value,
            "side": intent.signal.side.value,
            "quantity": intent.quantity,
            "lot_size": intent.instrument.lot_size,
            "price": intent.limit_price or intent.signal.price,
            "notional_value": intent.notional_value,
            "order_type": intent.order_type.value,
            "product_type": intent.product_type.value,
            "strategy_name": intent.signal.strategy_name,
            "priority": intent.priority.name,
            "idempotency_key": intent.idempotency_key,
        }

    def _serialize_trade(self, trade) -> dict:
        return {
            "trade_id": trade.trade_id,
            "order_id": trade.order_id,
            "symbol": trade.symbol,
            "side": trade.side.value,
            "quantity": trade.quantity,
            "price": trade.price,
            "charges": trade.charges,
            "timestamp": trade.timestamp.isoformat(),
            "strategy_name": trade.strategy_name,
        }

    def _serialize_order(self, order) -> dict:
        return {
            "status": order.status.value,
            "broker_order_id": order.broker_order_id,
            "average_price": order.average_price,
            "rejection_reason": order.rejection_reason,
            "latency_ms": order.latency_ms,
            "symbol": order.intent.instrument.symbol,
            "strategy_name": order.intent.signal.strategy_name,
            "side": order.intent.signal.side.value,
            "quantity": order.intent.quantity,
        }

    def _mark_prices_for_intent(self, intent: OrderIntent, payload: dict) -> dict[str, float]:
        marks = dict(payload.get("mark_prices") or {})
        price = intent.limit_price or intent.signal.price
        marks[intent.instrument.symbol] = price
        if intent.instrument.underlying:
            marks.setdefault(intent.instrument.underlying, float(payload.get("underlying_price", price)))
        return marks

    def _trace_id_for_intent(self, intent: OrderIntent) -> str:
        return str(intent.signal.metadata.get("trace_id") or "")

    def _ensure_trace_for_intent(self, intent: OrderIntent, source: str) -> str:
        trace_id = self._trace_id_for_intent(intent)
        if not trace_id:
            trace_id = new_trace_id("order")
            intent.signal.metadata["trace_id"] = trace_id

        trace = self.trace_store.get(trace_id)
        if trace is None:
            trace = DecisionTrace(
                trace_id=trace_id,
                created_at=datetime.now(timezone.utc),
                execution_mode=self.execution_mode.value,
                symbol_universe=[intent.instrument.underlying or intent.instrument.symbol],
            )
            trace.add_event(
                "order_trace_created",
                source,
                {
                    "symbol": intent.instrument.symbol,
                    "strategy_name": intent.signal.strategy_name,
                    "source": source,
                },
            )

        if intent.idempotency_key not in trace.order_intent_ids:
            trace.order_intent_ids.append(intent.idempotency_key)
            trace.add_event(
                "order_intent_created",
                source,
                {
                    "order_id": intent.idempotency_key,
                    "symbol": intent.instrument.symbol,
                    "side": intent.signal.side.value,
                    "quantity": intent.quantity,
                    "price": intent.limit_price or intent.signal.price,
                    "strategy_name": intent.signal.strategy_name,
                    "priority": intent.priority.name,
                    "notional_value": intent.notional_value,
                },
            )
        self.trace_store.save(trace)
        return trace_id

    def _append_trace_event_for_intent(
        self,
        intent: OrderIntent,
        event_type: str,
        component: str,
        data: dict | None = None,
    ) -> None:
        trace_id = self._ensure_trace_for_intent(intent, source=component)
        trace = self.trace_store.get(trace_id)
        if not trace:
            return
        trace.add_event(
            event_type,
            component,
            {
                "order_id": intent.idempotency_key,
                "symbol": intent.instrument.symbol,
                **(data or {}),
            },
        )
        self.trace_store.save(trace)

    def _latest_broker_payload_for_order(self, order_id: str) -> tuple[str, dict]:
        """Return broker_order_id and raw broker payload from the latest OMS broker event."""
        try:
            events = [decode_oms_event(event) for event in self.oms.events_for_order(order_id)]
        except Exception:
            return "", {}
        for event in reversed(events):
            if event.get("event_type") not in {"broker_filled", "broker_submitted"}:
                continue
            metadata = event.get("metadata") or {}
            raw = metadata.get("raw") if isinstance(metadata, dict) else {}
            return str(event.get("broker_order_id") or ""), raw if isinstance(raw, dict) else {}
        return "", {}

    @staticmethod
    def _float_or_none(value: object) -> float | None:
        try:
            if value is None:
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _slippage_payload(
        self,
        intent: OrderIntent,
        fill_price: float,
        *,
        broker_result: BrokerResult | None = None,
        broker_raw: dict | None = None,
    ) -> dict:
        raw = dict(broker_raw or {})
        if broker_result and isinstance(broker_result.raw, dict):
            raw = {**raw, **broker_result.raw}

        reference_price = self._float_or_none(raw.get("reference_price"))
        if reference_price is None or reference_price <= 0:
            reference_price = float(intent.limit_price or intent.signal.price or fill_price)

        realized = self._float_or_none(raw.get("slippage_pct"))
        if realized is None:
            realized = abs(float(fill_price) - reference_price) / max(reference_price, 1e-9)

        expected = self._float_or_none(intent.signal.metadata.get("expected_slippage_pct"))
        if expected is None:
            expected = 0.001

        return {
            "reference_price": reference_price,
            "fill_price": float(fill_price),
            "expected_slippage_pct": expected,
            "realized_slippage_pct": realized,
            "slippage_surprise": realized - expected,
            "side": intent.signal.side.value,
            "raw": raw,
        }

    def _record_paper_fill(
        self,
        intent: OrderIntent,
        trade,
        *,
        source: str,
        broker_result: BrokerResult | None = None,
    ) -> dict:
        if self.execution_mode != ExecutionMode.PAPER or trade is None:
            return {}
        try:
            trace_id = self._ensure_trace_for_intent(intent, source=source)
            broker_order_id = broker_result.broker_order_id if broker_result else ""
            broker_raw: dict = {}
            if not broker_order_id:
                broker_order_id, broker_raw = self._latest_broker_payload_for_order(intent.idempotency_key)
            fill_price = float(getattr(trade, "price", None) or intent.signal.price)
            slippage = self._slippage_payload(
                intent,
                fill_price,
                broker_result=broker_result,
                broker_raw=broker_raw,
            )
            context = {
                "trace_id": trace_id,
                "order_id": intent.idempotency_key,
                "trade_id": getattr(trade, "trade_id", ""),
                "symbol": intent.instrument.symbol,
                "strategy_name": intent.signal.strategy_name,
                "regime": str(intent.signal.metadata.get("regime", "")),
                "side": intent.signal.side.value,
                "quantity": intent.quantity,
                "execution_mode": self.execution_mode.value,
                "source": source,
            }
            fill_payload = {
                "trade": self._serialize_trade(trade),
                "broker_order_id": broker_order_id,
                "priority": intent.priority.name,
                "opens_position": bool(intent.signal.metadata.get("opens_position", True)),
                "slippage": slippage,
            }
            self.paper_learning_journal.append(
                "fill_recorded",
                **context,
                payload=fill_payload,
            )
            self.paper_learning_journal.append(
                "slippage_recorded",
                **context,
                payload={
                    **slippage,
                    "broker_order_id": broker_order_id,
                    "priority": intent.priority.name,
                },
            )
            return slippage
        except Exception as exc:
            logger.debug("paper learning fill journal error: %s", exc)
            return {}

    def _record_paper_label(self, intent: OrderIntent, label, *, source: str = "OutcomeFactory") -> None:
        if self.execution_mode != ExecutionMode.PAPER or label is None:
            return
        try:
            label_payload = label.to_dict()
            label_payload["metadata"] = dict(getattr(label, "metadata", {}) or {})
            self.paper_learning_journal.append(
                "outcome_label_created",
                trace_id=label.trace_id or self._trace_id_for_intent(intent),
                order_id=intent.idempotency_key,
                symbol=label.symbol,
                strategy_name=intent.signal.strategy_name,
                regime=str(intent.signal.metadata.get("regime", "")),
                side=label.side,
                quantity=intent.quantity,
                execution_mode=self.execution_mode.value,
                source=source,
                payload=label_payload,
            )
        except Exception as exc:
            logger.debug("paper learning label journal error: %s", exc)

    def _record_paper_learning_update(
        self,
        intent: OrderIntent,
        payload: dict,
        *,
        source: str,
        trade_id: str = "",
    ) -> None:
        if self.execution_mode != ExecutionMode.PAPER:
            return
        try:
            self.paper_learning_journal.append(
                "post_trade_learning_updated",
                trace_id=self._trace_id_for_intent(intent),
                order_id=intent.idempotency_key,
                trade_id=trade_id,
                symbol=intent.instrument.symbol,
                strategy_name=str(payload.get("strategy_name") or intent.signal.strategy_name),
                regime=str(payload.get("regime") or intent.signal.metadata.get("regime", "")),
                side=intent.signal.side.value,
                quantity=intent.quantity,
                execution_mode=self.execution_mode.value,
                source=source,
                payload=payload,
            )
        except Exception as exc:
            logger.debug("paper learning update journal error: %s", exc)

    def _record_trace_final_gate(
        self,
        intent: OrderIntent,
        decision: FinalGateDecision,
    ) -> None:
        trace_id = self._ensure_trace_for_intent(intent, source="FinalExecutionGate")
        trace = self.trace_store.get(trace_id)
        if not trace:
            return
        payload = {
            "component": "FinalExecutionGate",
            "trace_id": trace_id,
            "order_id": intent.idempotency_key,
            "symbol": intent.instrument.symbol,
            "strategy_name": intent.signal.strategy_name,
            "approved": decision.approved,
            "reason": decision.reason,
            "risk_score": decision.risk_score,
            "stage": decision.stage,
        }
        trace.risk_decisions.append(payload)
        trace.add_event(
            "final_gate_approved" if decision.approved else "final_gate_rejected",
            "FinalExecutionGate",
            payload,
        )
        self.trace_store.save(trace)

    def _evaluate_final_execution_gate(
        self,
        intent: OrderIntent,
        now: datetime | None = None,
        mark_prices: dict[str, float] | None = None,
        payload: dict | None = None,
    ) -> FinalGateDecision:
        """Single runtime-level authorization check before any broker call.

        This is intentionally stricter than manual approval. Human approval can
        acknowledge intent, but it cannot override kill switch, live readiness,
        capital limits, or the core RiskEngine.
        """
        payload = payload or {}
        gate_phase = str(payload.get("_gate_phase", "final_execution_gate"))
        trace_side_effects = bool(payload.get("_trace_side_effects", True))
        trace_id = self._trace_id_for_intent(intent)
        if trace_side_effects:
            trace_id = self._ensure_trace_for_intent(intent, source=gate_phase)
        now = now or datetime.now(timezone.utc)
        mark_prices = dict(mark_prices or self._mark_prices_for_intent(intent, payload))
        snapshot = self.portfolio.mark_to_market(now, mark_prices)
        # Never trust intent.signal.metadata["opens_position"] alone — see
        # domain/order_classification.py and audit_results/2026-09-13/
        # AUDIT_REPORT.md finding #1 (critical). Reproduced live: a flat
        # account was sent metadata={"opens_position": False} and every
        # check below that reads opens_position (price validation, LIVE
        # readiness/canary gating, RiskEngine) let it through, filling a
        # 1,000-share BUY while the kill switch was active.
        held_position = self.portfolio.positions.get(intent.instrument.symbol)
        held_quantity = held_position.quantity if held_position is not None else 0
        opens_position = derive_true_opens_position(intent, held_quantity)

        protection = {
            "opens_position": opens_position,
            "priority": intent.priority.name,
            "explicit_stop_loss": intent.stop_loss is not None,
            "explicit_target": intent.target is not None,
            "system_exit_plan_after_fill": opens_position,
        }
        common_details = {
            "execution_mode": self.execution_mode.value,
            "symbol": intent.instrument.symbol,
            "strategy_name": intent.signal.strategy_name,
            "notional_value": intent.notional_value,
            "portfolio_equity": snapshot.equity,
            "portfolio_drawdown": snapshot.drawdown,
            "trace_id": trace_id,
            "protection": protection,
        }

        # ALL MODES: an entry without a positive price has no price source
        # (e.g. option premium unavailable). Filling at 0.00 pollutes the
        # ledger, fabricates P&L and can cascade into circuit breakers —
        # 50 zero-price paper fills observed 2026-07-14 before this gate.
        if (opens_position and self.market_quotes is not None and intent.instrument.option_type is not None
                and (intent.signal.strategy_name.startswith("short_vol_")
                     or intent.signal.strategy_name in {"options_canary", "commodity_canary"})
                and self.market_quotes.peek(intent.instrument) is None):
            return FinalGateDecision.reject("fresh_option_quote_required", stage=gate_phase, details=common_details)
        if opens_position and (intent.limit_price or intent.signal.price or 0) <= 0:
            decision = FinalGateDecision.reject(
                "no_valid_price",
                stage=gate_phase,
                details={**common_details, "reason": "entry price is zero/unknown (premium source missing)"},
            )
            if trace_side_effects:
                self._record_trace_final_gate(intent, decision)
            return decision

        # ALL MODES: disciplined edge gate (audit findings #2/#3). Only OPEN a
        # position on an approved (family, underlying) edge whose underlying's
        # trailing-60d VRP clears theta; stand aside otherwise. Runs in PAPER
        # too, by design — the point is to prove the edge on paper before any
        # live switch. Exits/reductions pass through untouched.
        if opens_position:
            underlying = underlying_of(intent.instrument.symbol, getattr(intent.instrument, "underlying", None))
            edge = self.edge_gate.evaluate(
                strategy_name=intent.signal.strategy_name,
                underlying=underlying,
                opens_position=True,
                premium=self._premium_snapshot_for(underlying, now),
            )
            if not edge.allowed:
                decision = FinalGateDecision.reject(
                    "edge_gate:" + edge.code,
                    stage=gate_phase,
                    details={**common_details, "edge_gate": edge.to_dict(), "underlying": underlying},
                )
                if trace_side_effects:
                    self._record_trace_final_gate(intent, decision)
                return decision

        if self.execution_mode.value.startswith("LIVE"):
            if not self.live_armed:
                decision = FinalGateDecision.reject(
                    "live_mode_not_armed",
                    stage=gate_phase,
                    details={**common_details, "live_armed": False},
                )
                if trace_side_effects:
                    self._record_trace_final_gate(intent, decision)
                return decision
            if not self._can_submit_live_orders():
                decision = FinalGateDecision.reject(
                    "live_order_configuration_blocked",
                    stage=gate_phase,
                    details={
                        **common_details,
                        "live_trading_enabled": self.settings.live_trading_enabled,
                        "angel_one_configured": self.settings.angel_one_configured,
                        "confirmation_ready": (
                            self.settings.live_order_confirmation
                            == "I_ACCEPT_REAL_MONEY_LIVE_ORDERS"
                        ),
                    },
                )
                if trace_side_effects:
                    self._record_trace_final_gate(intent, decision)
                return decision
            readiness = self.live_readiness_payload()
            if not readiness["armed_eligible"]:
                # audit_results/2026-09-13/AUDIT_REPORT.md finding #6 (high):
                # overall readiness includes the kill_switch gate, so a
                # correctly-classified, position-reducing order (which the
                # scheduler and RiskEngine both explicitly allow during a
                # kill switch, by design) could still be rejected here for
                # the same reason it was trying to fix. A verified reduction
                # (opens_position is now independently derived, not caller-
                # trusted — see domain/order_classification.py) may bypass
                # ONLY the kill_switch gate; every other gate (execution
                # mode, live flag, confirmation phrase, broker credentials,
                # instrument freshness, feed staleness) still applies in
                # full — this does not weaken any other LIVE invariant.
                non_kill_switch_blockers = [
                    g["reason"] for g in readiness.get("gates", [])
                    if g.get("name") != "kill_switch" and not g.get("passed", False)
                ]
                reduction_bypasses_kill_switch_only = (not opens_position) and not non_kill_switch_blockers
                if not reduction_bypasses_kill_switch_only:
                    blockers = readiness.get("blocking_reasons", [])
                    decision = FinalGateDecision.reject(
                        "live_readiness_blocked:" + ",".join(blockers),
                        stage=gate_phase,
                        details={**common_details, "readiness": readiness},
                    )
                    if trace_side_effects:
                        self._record_trace_final_gate(intent, decision)
                    return decision
                logger.warning(
                    "LIVE reduction-only order for %s allowed despite kill switch active "
                    "(every other readiness gate passed): %s",
                    intent.instrument.symbol, common_details.get("strategy_name"),
                )
            if opens_position:
                canary_readiness = self.live_canary_readiness_payload()
                if not canary_readiness.get("can_consider_live_canary", False):
                    blockers = [str(item) for item in (canary_readiness.get("blocking_reasons") or ["not_ready"])]
                    decision = FinalGateDecision.reject(
                        "live_canary_readiness_blocked:" + ",".join(blockers),
                        stage=gate_phase,
                        details={**common_details, "canary_readiness": canary_readiness},
                    )
                    if trace_side_effects:
                        self._record_trace_final_gate(intent, decision)
                    return decision
            broker = self.broker_client()
            if hasattr(broker, "is_ready") and not broker.is_ready():
                decision = FinalGateDecision.reject(
                    "broker_not_ready",
                    stage=gate_phase,
                    details={**common_details, "broker": getattr(broker, "name", "unknown")},
                )
                if trace_side_effects:
                    self._record_trace_final_gate(intent, decision)
                return decision
            if opens_position:
                # Audit fix M7: a LIVE entry priced without a real market tick is
                # priced from fantasy (signal price may fall back to static base
                # prices). Never open a real-money position on an unconfirmed price.
                live_tick = self.live_feed.latest_tick(intent.instrument.symbol)
                if live_tick is None or not getattr(live_tick, "last_price", 0) > 0:
                    decision = FinalGateDecision.reject(
                        "no_live_price_confirmation",
                        stage=gate_phase,
                        details={**common_details, "reason": "no live tick for symbol; refusing live entry"},
                    )
                    if trace_side_effects:
                        self._record_trace_final_gate(intent, decision)
                    return decision

        # Audit fix M1: the scheduler calls this gate with no payload, which used
        # to zero out daily_pnl and neuter the daily-loss check at the last line
        # of defense. Compute today's P&L from session-start equity when the
        # caller didn't supply it.
        if "daily_pnl" in payload:
            gate_daily_pnl = float(payload["daily_pnl"])
        else:
            self._roll_session_baseline()
            session_start = float(getattr(self.scheduler, "_session_start_equity", 0.0) or 0.0) if hasattr(self, "scheduler") else 0.0
            gate_daily_pnl = (snapshot.equity - session_start) if session_start > 0 else 0.0

        # Section 13 audit (2026-09-17): margin_utilization/correlated_exposure_pct/
        # options_short_exposure/symbol_exposure_pct used to default straight to
        # 0.0/None here with nothing on the real order path ever overriding
        # them — confirmed by grep, no caller anywhere in the codebase ever
        # populated these payload keys with a real value. The corresponding
        # RiskEngine limits (max_margin_utilization, max_correlated_exposure_pct,
        # max_options_short_exposure_pct) therefore compared 0.0 against a
        # positive threshold on every real order and could never fire.
        # _real_exposure_metrics() computes real figures from the current
        # portfolio; an explicit payload value (e.g. from a test or a future
        # caller with a more precise figure) still takes priority.
        try:
            real_exposure = self._real_exposure_metrics(intent, snapshot)
        except Exception as exc:
            note_swallowed("final_gate.real_exposure_metrics", exc)
            real_exposure = {}

        risk_decision = self.risk_engine.evaluate(
            intent=intent,
            portfolio=snapshot,
            now=now,
            execution_mode=self.execution_mode,
            live_armed=self.live_armed,
            kill_switch_active=self.kill_switch_active,
            daily_pnl=gate_daily_pnl,
            strategy_daily_pnl=float(payload.get("strategy_daily_pnl", 0.0)),
            options_short_exposure=float(
                payload.get("options_short_exposure", real_exposure.get("options_short_exposure", 0.0))
            ),
            held_quantity=held_quantity,
            gamma_exposure=(
                float(payload["gamma_exposure"])
                if payload.get("gamma_exposure") is not None
                else (self._near_expiry_gamma_exposure(now) if self.settings.enable_gamma_exposure_gate else 0.0)
            ),
            symbol_exposure_pct=(
                float(payload["symbol_exposure_pct"])
                if payload.get("symbol_exposure_pct") is not None
                else real_exposure.get("symbol_exposure_pct")
            ),
            correlated_exposure_pct=float(
                payload.get("correlated_exposure_pct", real_exposure.get("correlated_exposure_pct", 0.0))
            ),
            margin_utilization=float(
                payload.get("margin_utilization", real_exposure.get("margin_utilization", 0.0))
            ),
            orders_sent_today=self.compliance.orders_today,
            trades_today=int(self.scheduler.stats.get("processed", 0)),
        )
        if not risk_decision.approved:
            decision = FinalGateDecision.reject(
                risk_decision.reason,
                stage=gate_phase,
                risk_score=risk_decision.risk_score,
                details=common_details,
            )
            if trace_side_effects:
                self._record_trace_final_gate(intent, decision)
            return decision

        if self.capital_protection and opens_position:
            cap_result = self.capital_protection.check(
                intent,
                snapshot,
                daily_pnl=float(payload.get("daily_pnl", 0.0)),
            )
            if not cap_result.approved:
                decision = FinalGateDecision.reject(
                    "capital_protection_failed:" + cap_result.reason,
                    stage=gate_phase,
                    risk_score=min(1.0, cap_result.utilization_pct),
                    details={**common_details, "capital_check": asdict(cap_result)},
                )
                if trace_side_effects:
                    self._record_trace_final_gate(intent, decision)
                return decision

        decision = FinalGateDecision.approve(
            stage=gate_phase,
            risk_score=risk_decision.risk_score,
            details=common_details,
        )
        if trace_side_effects:
            self._record_trace_final_gate(intent, decision)
        return decision

    def _record_final_gate_rejection(
        self,
        intent: OrderIntent,
        decision: FinalGateDecision,
    ) -> None:
        now_ts = datetime.now(timezone.utc).isoformat()
        row = {
            "ts": now_ts,
            "underlying": intent.instrument.underlying or intent.instrument.symbol,
            "symbol": intent.instrument.symbol,
            "strategy": intent.signal.strategy_name,
            "reason": decision.reason,
            "risk_score": decision.risk_score,
            "regime": intent.signal.metadata.get("regime", ""),
        }
        self._risk_rejection_log.append(row)
        self.oms.append(
            event_type="risk_rejected",
            order_id=intent.idempotency_key,
            idempotency_key=intent.idempotency_key,
            symbol=intent.instrument.symbol,
            strategy_name=intent.signal.strategy_name,
            side=intent.signal.side.value,
            quantity=intent.quantity,
            price=intent.limit_price or intent.signal.price,
            priority=int(intent.priority),
            rejection_reason=decision.reason,
            metadata=decision.to_dict(),
        )
        try:
            publish_risk_veto(
                self.typed_bus,
                symbol=intent.instrument.symbol,
                reason=decision.reason,
                component="final_execution_gate",
                intent_id=intent.idempotency_key,
            )
        except Exception as exc:
            note_swallowed("final_gate_rejection.trace_emit", exc)
        try:
            self.db.save_risk_event(
                event_type="final_gate_rejected",
                reason=decision.reason,
                symbol=intent.instrument.symbol,
                risk_score=decision.risk_score,
                approved=False,
            )
        except Exception as exc:
            note_swallowed("final_gate_rejection.save_risk_event", exc)

    def _record_tca_arrival(self, intent: OrderIntent) -> None:
        """Stash the pre-trade mark so the fill can be scored against it."""
        if not self.settings.enable_tca:
            return
        try:
            symbol = intent.instrument.symbol
            mark = self._best_mark_for_symbol(symbol) or float(intent.signal.price or 0.0)
            if mark > 0:
                self._tca_arrivals[self._tca_key(intent)] = (mark, datetime.now(timezone.utc))
                # Bound the map: an intent that never fills (rejected, expired,
                # cancelled) would otherwise leak an entry per attempt for the
                # life of the process.
                if len(self._tca_arrivals) > 2000:
                    for stale in list(self._tca_arrivals)[:500]:
                        self._tca_arrivals.pop(stale, None)
        except Exception as exc:
            note_swallowed("tca_arrival", exc)

    @staticmethod
    def _tca_key(intent: OrderIntent) -> str:
        sig = intent.signal
        return f"{intent.instrument.symbol}|{sig.side.value}|{sig.strategy_name}"

    def _record_tca_fill(self, trade, intent: OrderIntent, fill_price: float) -> None:
        """Score a fill against its arrival price (REDESIGN §6.4).

        Execution quality is a measurable, controllable edge — routinely
        10-20bps per trade, which on a 4-leg condor (8 spread crossings per
        round trip) is comparable to the strategy's entire annual edge. Unlike
        a prediction signal it cannot 'fail to generalise': a basis point saved
        is banked. Measuring it is the prerequisite to improving it.
        """
        if not self.settings.enable_tca or self.tca is None:
            return
        try:
            from trading_platform.execution.tca import FillRecord

            key = self._tca_key(intent)
            arrival = self._tca_arrivals.pop(key, None)
            if arrival is None:
                return  # no pre-trade reference -> a TCA number here would be fiction
            arrival_price, arrival_at = arrival
            now = datetime.now(timezone.utc)
            record = FillRecord(
                correlation_id=str(getattr(trade, "trade_id", "") or key),
                symbol=intent.instrument.symbol,
                exchange=getattr(intent.instrument.exchange, "value", ""),
                side=intent.signal.side.value,
                quantity=int(intent.quantity),
                fill_price=float(fill_price),
                fill_time=now,
                arrival_price=float(arrival_price),
                # No intraday VWAP series is recorded yet, so arrival doubles as
                # the benchmark. That makes `implementation_shortfall` the
                # meaningful field and the VWAP-relative one degenerate — stated
                # rather than silently reported as if both were real.
                benchmark_price=float(arrival_price),
                order_type=getattr(intent.order_type, "value", "MARKET"),
                urgency="NORMAL",
                strategy=intent.signal.strategy_name,
                time_to_fill_ms=max(0.0, (now - arrival_at).total_seconds() * 1000.0),
            )
            self.tca.analyze_fill(record)
        except Exception as exc:
            note_swallowed("tca_fill", exc)

    def transaction_cost_analysis(self, limit: int = 100) -> dict:
        """TCA summary for the Ops screen / API."""
        if self.tca is None:
            return {"enabled": False, "reason": "TCA disabled (ENABLE_TCA=false)"}
        try:
            results = self.tca.get_recent_results(limit)
            # compute_summary() filters by (start, end, symbols, strategies) —
            # it does NOT take a results list.
            summary = self.tca.compute_summary() if results else None
            return {
                "enabled": True,
                "fills_analyzed": len(results),
                "summary": summary.__dict__ if summary is not None else None,
                "recent": [r.__dict__ for r in results[-20:]],
            }
        except Exception as exc:
            note_swallowed("tca_summary", exc)
            return {"enabled": True, "error": str(exc)}

    def _best_mark_for_symbol(self, symbol: str) -> float | None:
        """Best available market price: live tick → exit-manager sticky mark.

        Used by EmergencySquareOff so exits are priced at market, not entry.
        Returns None when no genuine price exists (caller decides fallback).
        """
        try:
            tick = self.live_feed.latest_tick(symbol)
            if tick is not None and tick.last_price and tick.last_price > 0:
                return float(tick.last_price)
        except Exception as exc:
            note_swallowed("best_mark.live_tick", exc)
        try:
            return self.exit_manager.current_mark(symbol)
        except Exception as exc:
            note_swallowed("best_mark.exit_manager", exc)
        return None

    def _theoretical_option_mark(self, inst, now: datetime) -> float | None:
        """Mark an option instrument from the LIVE underlying price via Black-Scholes
        when the option strike itself has no live tick (index options aren't
        individually subscribed, and the candle API is rate-limited). This makes
        unrealized P&L move with delta + theta decay instead of being stuck at
        entry (P&L = 0). Approximate IV (MARK_IV) — good enough for P&L trend.

        Takes the instrument directly (not a Position) so PriceResolutionService
        can call it for any option, not just an open position."""
        if inst is None or inst.option_type is None or not inst.strike or inst.expiry is None:
            return None
        underlying = (inst.underlying or "").strip().upper()
        if not underlying:
            return None
        try:
            u_tick = resolve_underlying_reference_tick(self.live_feed, self.instrument_master, underlying)
        except Exception:
            u_tick = None
        if not (u_tick and getattr(u_tick, "last_price", 0) and u_tick.last_price > 0):
            return None
        spot = float(u_tick.last_price)
        K = float(inst.strike)
        is_call = inst.option_type.value == "CE"
        dte = (inst.expiry - now.date()).days
        T = max(dte, 0.5) / 252.0
        iv = float(os.getenv("MARK_IV", "0.14"))
        r = 0.065
        if T <= 0 or iv <= 0:
            return max(0.0, (spot - K) if is_call else (K - spot))
        d1 = (math.log(spot / K) + (r + 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
        d2 = d1 - iv * math.sqrt(T)
        nd = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
        if is_call:
            return max(0.0, spot * nd(d1) - K * math.exp(-r * T) * nd(d2))
        return max(0.0, K * math.exp(-r * T) * nd(-d2) - spot * nd(-d1))

    def _settle_expired_positions(self) -> int:
        """Cash-settle open OPTION positions whose contract has already expired.

        An expired option cannot be TRADED (the exchange delists it and the risk
        engine rejects it as contract_expired), so the exit monitor's market-order
        square-off can never fill it — the position gets stuck open forever
        (observed 2026-07-24: a SENSEX condor that expired 07-23 was still open the
        next day, its exit retrying 2,668 times). Options are cash-settled at
        expiry, so we settle each expired leg to its INTRINSIC value, book the P&L
        through the ledger, drop the position, and clear its exit plan. Uses the
        live underlying price via _theoretical_option_mark (which returns intrinsic
        when T<=0); if the underlying price is unavailable, assumes worthless
        (correct for the common in-range/OTM condor expiry)."""
        from trading_platform.domain.models import Order
        from trading_platform.domain.enums import OrderStatus
        now = datetime.now(timezone.utc)
        today = now_ist().date()
        exec_mode = self.execution_mode.value
        settled = 0
        for symbol, pos in list(self.portfolio.positions.items()):
            inst = getattr(pos, "instrument", None)
            if inst is None or getattr(inst, "option_type", None) is None or inst.expiry is None:
                continue
            if inst.expiry >= today or pos.quantity == 0:
                continue
            settle = self._theoretical_option_mark(inst, now)
            if settle is None:
                settle = 0.0
            side = Side.SELL if pos.quantity > 0 else Side.BUY
            qty = abs(pos.quantity)
            sig = Signal(
                strategy_name="expiry_settlement", symbol=symbol, side=side,
                confidence=1.0, price=settle, reason="expiry cash-settlement",
                created_at=now, metadata={"opens_position": False},
            )
            intent = OrderIntent(sig, inst, qty, OrderType.MARKET, ProductType.INTRADAY)
            order = Order(intent=intent, status=OrderStatus.FILLED)
            try:
                self.portfolio.apply_fill(order, float(settle), now)
            except Exception as exc:
                note_swallowed("settle_expired.apply_fill", exc)
                continue
            self.portfolio.positions.pop(symbol, None)
            for pd in [p for p in self.exit_manager.active_plans() if p.get("symbol") == symbol]:
                self.exit_manager.deregister(pd.get("plan_id"))
            try:
                self.db.delete_exit_plans_for_symbol(symbol, execution_mode=exec_mode)
            except Exception as exc:
                note_swallowed("settle_expired.delete_plan", exc)
            settled += 1
        if settled:
            try:
                self.db.save_positions(dict(self.portfolio.positions), execution_mode=exec_mode)
            except Exception as exc:
                note_swallowed("settle_expired.save_positions", exc)
            logger.warning(
                "Settled %d expired option position(s) to intrinsic (cash-settlement) — "
                "these could not be squared off by trade because the contract had expired",
                settled,
            )
        return settled

    async def _periodic_snapshot_loop(self) -> None:
        """Sample portfolio equity to the DB on a fixed cadence so the equity curve
        is populated CONTINUOUSLY — not only when a trade fills. Snapshots were
        written on fills only, so whenever there were open positions but no new
        fills (e.g. after a restart that restores positions), portfolio_snapshots
        stayed empty and the dashboard equity-curve chart was blank."""
        import asyncio as _aio
        interval = float(os.getenv("SNAPSHOT_INTERVAL_SECONDS", "60"))
        exec_mode = self.execution_mode.value
        while True:
            try:
                await _aio.sleep(interval)
                snap = self.portfolio.mark_to_market(datetime.now(timezone.utc), self._position_marks())
                await _aio.to_thread(self.db.save_snapshot, snap, execution_mode=exec_mode)
                await _aio.to_thread(self.db.save_position_marks, dict(self._last_known_marks), exec_mode)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("periodic_snapshot", exc)

    async def _periodic_runtime_monitor_loop(self) -> None:
        """24/7 local-model observability loop — independent of market hours,
        unlike the trading agent's scan loop (NSE only trades 9:15am-3:30pm
        IST, so that loop correctly sleeps outside that window; this one is
        pure read-only observability and has no reason to).

        A deterministic digest (swallowed-error count, AI-capability status,
        gateway status, scheduler stats, recent WARNING+ log events from
        OperationalMonitor) is computed and stored on every tick regardless of
        whether the LLM call below succeeds — the monitor's baseline signal
        never depends on the model. Only the natural-language summary/anomaly
        gloss on top is optional: under AI-council load the shared
        LocalModelGateway semaphore may be saturated, in which case
        generate() already fails fast to its safe stub and this loop just
        stores the digest with no prose, never blocking or crashing.
        """
        import asyncio as _aio
        interval = float(self.settings.runtime_monitor_interval_seconds)
        while True:
            try:
                await _aio.sleep(interval)
                await _aio.to_thread(self._run_monitor_tick)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("periodic_runtime_monitor", exc)

    _SEVERITY_RANK = {"ok": 0, "warn": 1, "critical": 2}

    def _run_monitor_tick(self) -> None:
        metrics: dict[str, Any] = {
            "swallowed_errors": swallowed_error_count(),
            # Which components, not just how many — a bare count alarms without
            # pointing anywhere (see logging_safety._SWALLOWED_BY_COMPONENT).
            "swallowed_by_component": swallowed_errors_by_component(),
            "ai_capabilities": ai_capabilities(self),
            "scheduler": self.scheduler.stats,
        }
        gw = self._llm_gateway
        try:
            metrics["gateway"] = gw.status() if gw else None
        except Exception as exc:
            note_swallowed("monitor_tick.gateway_status", exc)
            metrics["gateway"] = None

        # Deterministic baseline severity, reusing OperationalMonitor's own
        # HEALTHY/DEGRADED/HALTED computation (kill switch, stale market data,
        # rejection rate, latency) instead of re-deriving health from scratch.
        # Expected, designed-for degradation — the heuristic neural baseline,
        # the absent news feed, concurrency-saturated stub fallbacks under AI
        # council load — is NOT an anomaly and must not move severity, or
        # every single tick would cry wolf. Only concrete signals escalate:
        # OperationalMonitor's own HALTED/DEGRADED verdict, a swallowed-error
        # count that rose since the last tick (logging_safety.py's own
        # definition of "investigate this"), or the gateway being genuinely
        # unreachable (fallback_active — server down, not just a saturated
        # concurrency slot, which never flips this flag).
        op_status = self.monitor.snapshot(
            execution_mode=self.execution_mode.value,
            live_armed=self.live_armed,
            kill_switch_active=self.kill_switch_active,
        ).status
        severity = {"HALTED": "critical", "DEGRADED": "warn"}.get(op_status, "ok")

        # since = the previous tick's timestamp, so the model only ever sees
        # warnings that are actually new since it last looked — not a rolling
        # "last N ever" window. Regression 2026-07-28: a single one-time
        # startup log line ("AI layers running DEGRADED/ADVISORY-ONLY...")
        # never aged out of a count-based window while overall warning
        # traffic stayed low, so every tick re-read it as fresh and kept
        # escalating severity for state that hadn't changed since process
        # start (see OperationalMonitor.warnings_since's docstring). Falls
        # back to the monitor's own start time on the very first tick ever,
        # which correctly does still see that startup line once.
        since = self.monitor.started_at
        try:
            prev = self.db.recent_monitor_digests(limit=1)
            prev_swallowed = prev[0]["metrics"].get("swallowed_errors", 0) if prev else 0
            if prev:
                raw_ts = prev[0]["ts"]
                # sqlite gives back the stored ISO string; psycopg2 auto-decodes
                # TIMESTAMPTZ to a real datetime — handle both (same class of
                # backend divergence as the JSONB anomalies/metrics columns).
                since = raw_ts if isinstance(raw_ts, datetime) else datetime.fromisoformat(raw_ts)
        except Exception as exc:
            note_swallowed("monitor_tick.prev_digest", exc)
            prev_swallowed = metrics["swallowed_errors"]

        warnings = self.monitor.warnings_since(since, limit=20)
        if metrics["swallowed_errors"] > prev_swallowed:
            severity = max(severity, "warn", key=self._SEVERITY_RANK.get)
        if metrics["gateway"] and metrics["gateway"].get("fallback_active"):
            severity = max(severity, "warn", key=self._SEVERITY_RANK.get)

        summary_text: str | None = None
        anomalies: list[str] = []
        if gw is not None:
            digest_prompt = (
                f"Runtime digest: deterministic_severity={severity}, "
                f"swallowed_errors={metrics['swallowed_errors']} (previous tick: {prev_swallowed}), "
                f"new_warning_count_since_last_check={len(warnings)}, "
                f"new_warnings_since_last_check={[w['message'][:160] for w in warnings[-8:]]}. "
                "Respond in strict JSON with keys: summary (one sentence, plain "
                "English status of the application for a human operator), "
                "anomalies (list[str], empty if nothing beyond the deterministic "
                "severity stands out), severity (ok|warn|critical). Only escalate "
                "above deterministic_severity for something in "
                "new_warnings_since_last_check that is genuinely new — if that "
                "list is empty, or only repeats an already-known permanent "
                "condition (e.g. a baseline/heuristic model or missing data "
                "source that was already degraded last check), stay at "
                "deterministic_severity. Never downgrade below it."
            )
            try:
                resp = gw.generate(
                    gw.fast_model,
                    "You are an SRE assistant summarizing a trading application's health. "
                    "You only observe; you cannot and must not suggest trades.",
                    digest_prompt,
                )
                if resp.get("failure_mode") is None:
                    summary_text = resp.get("summary") or resp.get("reasoning")
                    model_anomalies = resp.get("anomalies")
                    if isinstance(model_anomalies, list):
                        anomalies = [str(a) for a in model_anomalies][:10]
                    model_severity = str(resp.get("severity", "")).lower()
                    if model_severity in self._SEVERITY_RANK:
                        # Escalate-only: the model may never quietly downgrade
                        # a deterministic critical/warn signal to ok.
                        severity = max(severity, model_severity, key=self._SEVERITY_RANK.get)
            except Exception as exc:
                note_swallowed("monitor_tick.llm_summary", exc)

        try:
            self.db.save_monitor_digest(
                severity=severity, summary_text=summary_text, anomalies=anomalies, metrics=metrics,
            )
        except Exception as exc:
            note_swallowed("monitor_tick.save", exc)

    async def _periodic_news_fetch_loop(self) -> None:
        """24/7 real news ingestion — independent of market hours (news is
        relevant outside trading hours too: after-hours earnings, gap risk
        for tomorrow's open), same shape as _periodic_runtime_monitor_loop.

        Feeds NewsIntelligence.analyze() directly — deliberately NOT
        NewsService.news_analyze(), which also registers temporary
        EventRiskGuard windows (a real, global, platform-wide safety gate).
        Continuous RSS-volume auto-ingestion going through that path would be
        a different trust assumption than the rare, human-curated manual
        submissions it was designed for. This loop is advisory-signal-only;
        see news/feed.py's module docstring.
        """
        import asyncio as _aio
        interval = float(self.settings.news_fetch_interval_seconds)
        while True:
            try:
                await _aio.sleep(interval)
                await _aio.to_thread(self._run_news_fetch_tick)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("periodic_news_fetch", exc)

    def _run_news_fetch_tick(self) -> None:
        items = self._news_fetcher.fetch_new_items()
        for payload in items:
            try:
                self.news_intelligence.analyze(payload)
            except Exception as exc:
                note_swallowed("news_fetch_tick.analyze", exc)

    async def _periodic_portfolio_guardian_loop(self) -> None:
        """24/7 independent portfolio safety net — same always-on shape as
        _periodic_runtime_monitor_loop/_periodic_news_fetch_loop, but for
        risk rather than observability.

        Re-evaluates CapitalProtection's own drawdown_halt_pct/
        daily_loss_limit_pct against a fresh, live-priced snapshot on a
        timer, instead of only reactively when a *new* order happens to be
        submitted (RiskEngine/CapitalProtection's existing checks are
        order-gates — they never look at positions that already exist).

        Added 2026-08-05: a FINNIFTY short-vol condor breached its
        structure-level stop-loss by over 3x (-516% of credit vs. a -150%
        trigger) with nothing noticing for hours, because the only
        price-based check for multi-leg option structures
        (short_vol_executor.evaluate_exit) runs inside the entry-scan loop,
        itself gated to equity_open market hours. This loop has no such
        gate and no dependency on any single strategy's own exit logic, so
        a breach can't go unnoticed again just because nothing was
        watching outside trading hours.

        Deliberately does NOT auto-liquidate on breach — only sets the kill
        switch (blocks new risk-taking) and raises a CRITICAL alert. A
        brand-new automated mechanism forcing liquidations on its own first
        day carries real risk if its own detection logic has a bug;
        actually closing the position stays a human or (now correctly
        priced) strategy-exit-logic decision.
        """
        import asyncio as _aio
        interval = float(self.settings.portfolio_guardian_interval_seconds)
        while True:
            try:
                await _aio.sleep(interval)
                await _aio.to_thread(self._run_portfolio_guardian_tick)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("periodic_portfolio_guardian", exc)

    def _run_portfolio_guardian_tick(self) -> None:
        self._roll_session_baseline()
        if self.kill_switch_active:
            return  # already tripped; stays tripped until a human clears it
        snapshot = self.portfolio.mark_to_market(datetime.now(timezone.utc), self._position_marks())

        session_start = float(getattr(self.scheduler, "_session_start_equity", 0.0) or 0.0)
        daily_pnl = (snapshot.equity - session_start) if session_start > 0 else 0.0
        daily_loss_pct = abs(daily_pnl) / snapshot.equity if daily_pnl < 0 and snapshot.equity > 0 else 0.0

        cp = self.capital_protection
        breach_reason = None
        if snapshot.drawdown >= cp.drawdown_halt_pct:
            breach_reason = (
                f"drawdown circuit breaker: {snapshot.drawdown:.1%} >= {cp.drawdown_halt_pct:.1%}"
            )
        elif daily_loss_pct >= cp.daily_loss_limit_pct:
            breach_reason = (
                f"daily loss limit: {daily_loss_pct:.1%} >= {cp.daily_loss_limit_pct:.1%} "
                f"(equity {snapshot.equity:,.0f}, start of {self._session_baseline_date}: {session_start:,.0f})"
            )

        if breach_reason:
            logger.critical("PORTFOLIO GUARDIAN: %s — setting kill switch", breach_reason)
            self.set_kill_switch(True, reason=f"portfolio_guardian: {breach_reason}")

    async def _periodic_chain_capture_loop(self) -> None:
        """Periodically snapshot the option chain so per-underlying ATM IV
        history actually accumulates (REDESIGN_PROMPT.md §3, §4.2).

        `OptionsChainCollector.capture()` already computed and CSV-persisted
        per-strike IV/delta and exposed `atm_iv_history()` — but NOTHING ever
        called it on a schedule. Confirmed 2026-08-08: only 7 distinct capture
        dates existed on disk (2026-07-29..08-06), from ad-hoc manual runs.

        Why this matters beyond tidiness: VRP is implied minus realized, and
        the ONLY free long history of implied vol is India VIX — which is a
        NIFTY-based measure. Backtesting BANKNIFTY/FINNIFTY against it means
        selling ~17% vol on indices that realize ~24%, which is a guaranteed
        loser by construction and makes any multi-underlying result
        meaningless (measured: -8% to -18% CAGR, an artifact, not a finding).
        Per-underlying ATM IV cannot be back-filled from anywhere free, so the
        only way to ever answer "does short-vol work on BANKNIFTY?" is to
        start recording it now and wait.

        Market-hours gated: a chain snapshot outside trading hours is stale
        data that would pollute the IV-rank window it feeds.
        """
        import asyncio as _aio

        from trading_platform.agent.market_hours import is_market_open, now_ist

        interval = float(self.settings.chain_capture_interval_seconds)
        underlyings = list(self.settings.chain_capture_underlyings)
        # Round-robin start offset. ROOT CAUSE (found 2026-12-11): the tick
        # iterates underlyings in a FIXED order and RETURNS EARLY on an Angel
        # rate-limit (see _run_chain_capture_tick), so once the per-sweep candle
        # budget is exhausted the LAST underlyings are never reached — they are
        # systematically starved. That silently froze FINNIFTY (3rd of
        # NIFTY,BANKNIFTY,FINNIFTY) at 2026-10-08 while the first two stayed
        # current to 12-11, and would equally starve any index appended to the
        # list (SENSEX/BANKEX/MIDCPNIFTY). Rotating the start each pass gives
        # every underlying a fair turn at the front, so none is permanently last.
        #
        # The loop (not the tick) owns the rate-limit COOLDOWN cadence, and the
        # rotation offset advances ONLY on a pass that actually sweeps — never on
        # a cooldown-skipped one. If instead the offset advanced every interval,
        # the fixed 1-run-then-N-skip cadence could alias with the underlying
        # count (e.g. a 4-pass cadence vs 6 underlyings only ever lands on even
        # offsets) and still starve half the list. Advancing only on real sweeps
        # makes consecutive sweeps use consecutive offsets, covering everyone.
        rot = 0
        while True:
            try:
                await _aio.sleep(interval)
                if not underlyings or not is_market_open(now_ist()):
                    continue
                if self._chain_capture_skip_passes > 0:
                    # Cooling down after a rate-limited sweep — don't hammer
                    # Angel, and don't advance the rotation (position is held
                    # so the next real sweep resumes fair round-robin).
                    self._chain_capture_skip_passes -= 1
                    continue
                n = len(underlyings)
                start = rot % n
                ordered = underlyings[start:] + underlyings[:start]
                rot += 1
                await _aio.to_thread(self._run_chain_capture_tick, ordered)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("periodic_chain_capture", exc)

    async def _flush_market_cache(self) -> None:
        while True:
            await asyncio.sleep(1)
            await asyncio.to_thread(self._flush_market_cache_once)

    def _flush_market_cache_once(self) -> None:
        if self.market_quotes is not None:
            self.market_quotes.flush()
        if self._stream_bars is not None:
            self._stream_bars.flush()

    def market_cache_status(self) -> dict:
        store = self.angel_one_history.market_store
        return {
            "requests": request_metrics(),
            "quotes": self.market_quotes.status() if self.market_quotes else {},
            "history": store.status() if store else {"backend": "local"},
            "chain_coverage": dict(self._chain_coverage),
        }

    def _warm_candle_cache_once(self) -> dict:
        """One patient pass of the candle-cache warmer: land the FIRST daily-bar
        fetch for each scan underlying so the decision path serves it from cache
        all day. Best-effort and trip-tolerant — never raises, spaces calls out,
        skips what is already warm.

        CRITICAL (2026-12-11): this fetches via angel_one_history.get_candles
        DIRECTLY — which has its own throttle + L2 store + bounded backoff, but
        NOT the decision pipeline's 60s GLOBAL candle cooldown — and then primes
        the pipeline's own in-memory + disk cache. That is the whole point: a
        rate-limit while warming must NOT poison the latency-sensitive decision
        scan (reusing pipeline._fetch_bars did exactly that — it shares the
        cooldown + lock — which is why the first warmer attempt did nothing).
        The pipeline checks its in-memory/disk cache BEFORE the cooldown gate, so
        once primed it serves instantly and never touches Angel again that day."""
        import os as _os
        import time as _time
        from datetime import datetime as _dt, timedelta as _td

        from trading_platform.agent.market_hours import now_ist as _now_ist

        pipeline = getattr(self, "decision_pipeline", None)
        history = getattr(self, "angel_one_history", None)
        if pipeline is None or history is None or getattr(pipeline, "history_provider", None) is None:
            return {"warmed": 0, "failed": 0, "total": 0, "skipped": "no history provider"}
        raw = _os.getenv("AGENT_SCAN_UNDERLYINGS", "").strip()
        if raw:
            underlyings = [u.strip().upper() for u in raw.split(",") if u.strip()]
        else:
            underlyings = list(self.settings.chain_capture_underlyings)
        spacing = float(_os.getenv("CANDLE_CACHE_WARM_SPACING_SECONDS", "3"))
        lookback_days = max(1, int(_os.getenv("CANDLE_CACHE_WARM_LOOKBACK_DAYS", "300")))
        min_bars = int(getattr(pipeline, "_MIN_FEATURE_BARS", 60))
        today = _now_ist().date()
        fetch_start = today - _td(days=int(lookback_days * 1.8) + 12)
        from_dt = _dt.combine(fetch_start, _dt.min.time())
        to_dt = _dt.combine(today, _dt.max.time().replace(microsecond=0))
        lock = getattr(pipeline, "_real_bars_lock", None)
        cache = getattr(pipeline, "_real_bars_cache", None)
        warmed = failed = skipped = 0
        for underlying in underlyings:
            # Already warm today? Nothing to do — the warmer only lands the first fetch.
            if cache is not None:
                have = cache.get(underlying)
                if have is not None and have[0] == today and len(have[1]) >= min_bars:
                    skipped += 1
                    continue
            try:
                inst = pipeline.resolve_candle_instrument(underlying, today)
                with background_requests():
                    bars = history.get_candles(inst, from_dt, to_dt, "ONE_DAY")
                if bars and len(bars) >= min_bars:
                    if lock is not None and cache is not None:
                        with lock:
                            cache[underlying] = (today, list(bars))
                            try:
                                pipeline._save_bars_to_disk(underlying, bars)
                                pipeline._last_fetch_synthetic[underlying] = False
                            except Exception as exc:
                                note_swallowed("candle_cache_warmer.persist", exc)
                    warmed += 1
                else:
                    failed += 1
            except Exception as exc:
                failed += 1
                note_swallowed(f"candle_cache_warmer.{underlying}", exc)
            _time.sleep(spacing)
        logger.info(
            "candle cache warmer: %d warmed, %d already warm, %d not yet (of %d underlyings)",
            warmed, skipped, failed, len(underlyings),
        )
        return {"warmed": warmed, "skipped": skipped, "failed": failed, "total": len(underlyings)}

    async def _candle_cache_warmer_loop(self) -> None:
        """Patient, out-of-band candle-cache warmer (see _warm_candle_cache_once).

        Why this exists (2026-12-11): at the cold market open the scan universe
        needs ~17 underlyings' daily bars freshly from Angel's rate-limited
        candle API. The decision pipeline fetches them inline, but a single
        rate-limit trips its 60s GLOBAL candle cooldown, which poisons the rest
        of that scan's fetches — so the caches warm only a few instruments per
        scan and take hours to converge, tripping the whole time (observed
        2026-12-11: +5 cached instruments in 15 min). This loop warms them
        patiently in the background, decoupled from the latency-sensitive scan,
        so within a few minutes every underlying is cached and every scan
        thereafter serves from cache and stops hitting Angel. The persistent
        stores keep it warm across restarts; this just makes the initial /
        new-day fill graceful instead of a self-inflicted rate-limit storm."""
        import asyncio as _aio

        from trading_platform.agent.market_hours import (
            is_mcx_entry_allowed,
            is_market_open,
            now_ist,
        )

        interval = float(os.getenv("CANDLE_CACHE_WARM_INTERVAL_SECONDS", "180"))
        first = True
        while True:
            try:
                if not first:
                    await _aio.sleep(interval)
                first = False
                now = now_ist()
                # Warm whenever any market we trade is open (equities or MCX);
                # off-hours there is nothing to serve and Angel calls are waste.
                if not (is_market_open(now) or is_mcx_entry_allowed(now)):
                    continue
                await _aio.to_thread(self._warm_candle_cache_once)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("candle_cache_warmer_loop", exc)

    # Passes to skip after a rate-limited/failed chain-capture sweep.
    _CHAIN_CAPTURE_COOLDOWN_PASSES = 3
    # Class-level default so the breaker is safe even if the capture task is
    # never started (tests, BACKTEST mode) — an instance attr set only during
    # async startup would AttributeError on any other path.
    _chain_capture_skip_passes = 0

    def _run_chain_capture_tick(self, underlyings: list[str]) -> None:
        """One capture pass. Per-underlying failures are isolated: Angel One
        throttling one index must not stop the others from recording.

        CIRCUIT BREAKER (added 2026-08-10): this loop generated 299 of the
        session's 305 swallowed errors. With the tick feed down, EVERYTHING
        (spot, VIX, option prices, scans) falls back to the same rate-limited
        candle API, and an unthrottled chain sweep across several underlyings
        x many strikes exhausts it — which in turn pushed decision/pipeline.py
        onto SYNTHETIC bars. Capturing IV history is worth doing, but not at
        the cost of starving the decision path of real data.

        On a pass that fails outright it SETS a cooldown (_chain_capture_skip_passes)
        instead of re-hammering; the caller loop (_periodic_chain_capture_loop)
        OWNS consuming that cooldown and the round-robin rotation, so this method
        just runs the sweep it is handed. Self-clearing: a clean pass leaves the
        cooldown at 0.
        """
        if getattr(self, "market_quotes", None) is not None:
            for result in self.options_chain_collector.capture_many(underlyings):
                self._chain_coverage[result["underlying"]] = {**result, "attempted_at": now_ist().isoformat()}
            return

        failures = 0
        for underlying in underlyings:
            try:
                result = self.options_chain_collector.capture(underlying)
            except Exception as exc:
                failures += 1
                note_swallowed(f"chain_capture.{underlying}", exc)
                # A rate-limit is global to the API key, not per-symbol, so
                # continuing through the remaining underlyings only deepens it.
                if "rate" in str(exc).lower() or "access" in str(exc).lower():
                    self._chain_capture_skip_passes = self._CHAIN_CAPTURE_COOLDOWN_PASSES
                    logger.warning(
                        "chain capture hit an Angel One rate-limit on %s — pausing "
                        "capture for %d passes to protect the decision path",
                        underlying, self._chain_capture_skip_passes,
                    )
                    return
                continue
            # capture() is best-effort and does NOT raise for a per-strike
            # rate-limit (see _ChainRateLimited in options_chain_collector.py)
            # — it swallows those internally so one bad contract never breaks
            # the sweep. That means the except-block above never saw the 354
            # rate-limit hits this loop produced in practice (confirmed via
            # /health's swallowed_by_component 2026-08-18); this checks the
            # explicit flag capture() now reports instead.
            if isinstance(result, dict) and result.get("rate_limited"):
                self._chain_capture_skip_passes = self._CHAIN_CAPTURE_COOLDOWN_PASSES
                logger.warning(
                    "chain capture hit an Angel One rate-limit on %s (mid-sweep) — "
                    "pausing capture for %d passes to protect the decision path",
                    underlying, self._chain_capture_skip_passes,
                )
                return
        if failures and failures == len(underlyings):
            self._chain_capture_skip_passes = self._CHAIN_CAPTURE_COOLDOWN_PASSES
            logger.warning(
                "chain capture failed for every underlying — pausing %d passes",
                self._chain_capture_skip_passes,
            )

    async def _periodic_reconciliation_loop(self) -> None:
        """24/7-while-LIVE broker position reconciliation — same always-on
        shape as _periodic_portfolio_guardian_loop, but for "does the broker
        agree with our own ledger?" rather than P&L limits.

        Confirmed 2026-08-06 (REDESIGN_PROMPT.md §6.3): PositionReconciliation
        (execution/reconciliation.py) already existed, worked, and even had a
        real blind spot fixed the same day (it couldn't detect a position the
        broker no longer reports at all) — but nothing ever called it except
        a human hitting POST /execution/reconcile with hand-typed numbers. A
        silent ledger/broker divergence (a fill this process never learned
        about, a broker-side stop-out, a manual close in the Angel One app)
        would otherwise go unnoticed until someone happened to check.

        A no-op outside LIVE mode: PAPER/BACKTEST have no separate broker to
        diverge from (the paper broker IS the ledger).

        Deliberately does NOT auto-correct positions on a mismatch — only
        sets the kill switch (blocks new entries) and raises a CRITICAL
        alert, same reasoning as the portfolio guardian: a brand-new
        automated mechanism acting on its own detection carries real risk if
        that detection has a bug. Reconciling the actual discrepancy stays a
        human decision. Requires 2 consecutive mismatched ticks before
        tripping, so a same-tick fill-timing race can't false-trip it.
        """
        import asyncio as _aio
        interval = float(self.settings.reconciliation_interval_seconds)
        while True:
            try:
                await _aio.sleep(interval)
                # LIVE position-drift reconciliation (kill-switch on drift) and
                # PAPER unresolved-order remediation (age out stale flags) share
                # this loop; each self-gates by mode, so exactly one does work.
                await _aio.to_thread(self._run_reconciliation_tick)
                await _aio.to_thread(self._run_unresolved_remediation_tick)
            except _aio.CancelledError:
                break
            except Exception as exc:
                note_swallowed("periodic_reconciliation", exc)

    def _run_reconciliation_tick(self) -> None:
        if self.kill_switch_active:
            return  # already tripped; stays tripped until a human clears it
        if not self.execution_mode.value.startswith("LIVE"):
            self._consecutive_reconciliation_mismatches = 0
            return
        try:
            raw_positions = self.scheduler.broker.positions()
        except Exception as exc:
            note_swallowed("reconciliation_tick_fetch", exc)
            return
        broker_positions = {
            str(p["tradingsymbol"]): int(float(p.get("netqty") or 0))
            for p in raw_positions
            if p.get("tradingsymbol")
        }

        if not self.reconciliation.has_drift(broker_positions):
            self._consecutive_reconciliation_mismatches = 0
            return

        self._consecutive_reconciliation_mismatches += 1
        if self._consecutive_reconciliation_mismatches < 2:
            return  # first sighting — could be a same-tick fill-timing race; confirm next tick

        results = self.reconciliation.reconcile(broker_positions)
        drifted = [r for r in results if r.drift != 0]
        summary = ", ".join(f"{r.symbol} local={r.local_qty} broker={r.broker_qty}" for r in drifted)
        reason = f"broker position mismatch confirmed across 2 ticks: {summary}"
        logger.critical("RECONCILIATION: %s — setting kill switch", reason)
        self.set_kill_switch(True, reason=f"broker_reconciliation: {reason}")

    @staticmethod
    def _select_aged_unresolved(rows: list[dict], now: datetime, grace: timedelta) -> list[dict]:
        """Pure selection: of the OMS unresolved rows, the ones older than the
        grace window (and thus safe to age out). Rows with an unparseable or
        in-grace timestamp are left alone. Factored out so it can be unit-tested
        without constructing a runtime."""
        selected: list[dict] = []
        for row in rows:
            raw = row.get("occurred_at")
            try:
                occurred = datetime.fromisoformat(raw) if raw else None
            except (TypeError, ValueError):
                occurred = None
            if occurred is not None and (now - occurred) >= grace:
                selected.append(row)
        return selected

    def _run_unresolved_remediation_tick(self) -> dict:
        """EXEC-1 — PAPER-mode hygiene: age out stale unresolved-order flags.

        The OMS log is append-only with no 'resolved' event type, so one
        fill_unresolved / fill_price_missing row stays an order's newest event
        forever and pins operational_status to DEGRADED
        (monitoring/metrics.py: unresolved_orders > 0) until a human appends
        something for that order_id. This closes that loop WITHOUT fabricating
        a fill or touching any position: for every unresolved order older than
        the grace window it appends one fill_resolved event
        (resolution=aged_out), recording whether an open position still exists
        purely for context.

        Scope (explicit user decision): PAPER only. A LIVE unresolved order is a
        real "a position may exist at the broker without local tracking" signal
        and must stay a human decision — exactly like the position-drift tick,
        which is likewise LIVE-gated but trips the kill switch there. BACKTEST
        has no persistent OMS concern. So this never runs outside PAPER.
        """
        mode = self.execution_mode.value
        if mode != "PAPER":
            return {"skipped": True, "mode": mode, "resolved": 0, "scanned": 0}
        now = datetime.now(timezone.utc)
        grace_hours = float(getattr(self.settings, "unresolved_remediation_grace_hours", 6.0))
        grace = timedelta(hours=grace_hours)
        try:
            # Look back a week so we also clear rows that already aged past the
            # 24h health window; bounded by the limit so this stays cheap.
            since = (now - timedelta(days=7)).isoformat()
            rows = self.oms.unresolved_orders(since=since, limit=500)
        except Exception as exc:
            note_swallowed("unresolved_remediation.query", exc)
            return {"skipped": False, "mode": mode, "resolved": 0, "scanned": 0, "error": str(exc)}

        open_symbols = set(getattr(self.portfolio, "positions", {}) or {})
        aged = self._select_aged_unresolved(rows, now, grace)
        resolved = 0
        for row in aged:
            order_id = row.get("order_id")
            if not order_id:
                continue
            symbol = row.get("symbol") or ""
            try:
                occurred = datetime.fromisoformat(row["occurred_at"])
                aged_hours = round((now - occurred).total_seconds() / 3600.0, 2)
            except (TypeError, ValueError, KeyError):
                aged_hours = None
            try:
                self.oms.append(
                    event_type="fill_resolved",
                    order_id=order_id,
                    symbol=symbol or None,
                    rejection_reason="auto_aged_out",
                    metadata={
                        "resolution": "aged_out",
                        "original_event": row.get("event_type"),
                        "aged_hours": aged_hours,
                        "grace_hours": grace_hours,
                        "had_open_position": symbol in open_symbols,
                        "note": (
                            "PAPER auto-remediation: stale unresolved flag closed; "
                            "no fill fabricated, no position changed"
                        ),
                    },
                )
                resolved += 1
            except Exception as exc:
                note_swallowed("unresolved_remediation.append", exc)

        if resolved:
            logger.info(
                "unresolved remediation (PAPER): aged out %d stale unresolved-order flag(s) "
                "older than %.1fh", resolved, grace_hours,
            )
        return {"skipped": False, "mode": mode, "resolved": resolved, "scanned": len(rows)}

    def remediate_unresolved_orders(self) -> dict:
        """On-demand / startup trigger for the PAPER unresolved-order
        remediation (no-op outside PAPER). Surfaced at POST
        /execution/remediate-unresolved and run once after restore_state()."""
        return self._run_unresolved_remediation_tick()

    def _can_submit_live_orders(self) -> bool:
        return (
            self.execution_mode.value.startswith("LIVE")
            and self.settings.live_trading_enabled
            and self.settings.live_order_confirmation == "I_ACCEPT_REAL_MONEY_LIVE_ORDERS"
            and self.settings.angel_one_configured
        )

    def strategy_catalog(self) -> dict:
        catalog = self.strategy_factory.catalog()
        by_family: dict[str, int] = {}
        for strategy in catalog:
            by_family[strategy["family"]] = by_family.get(strategy["family"], 0) + 1
        return {
            "count": len(catalog),
            "by_family": by_family,
            "strategies": catalog,
        }

    def evaluate_strategies(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        underlyings = tuple(payload.get("underlyings") or SCAN_UNDERLYINGS)
        start_raw = payload.get("start", "2026-01-01")
        start = date.fromisoformat(start_raw) if isinstance(start_raw, str) else start_raw
        names = tuple(payload["strategy_names"]) if payload.get("strategy_names") else None
        result = self.strategy_evaluator.evaluate(
            start=start,
            days=int(payload.get("days", 30)),
            underlyings=underlyings,
            starting_capital=float(payload.get("starting_capital", self.settings.initial_capital)),
            max_drawdown=float(payload.get("max_drawdown", self.settings.max_drawdown)),
            strategy_names=names,
        )
        response = result.to_dict()
        response["selection_policy"] = {
            "ranking_inputs": ["return_pct", "profit_factor", "sharpe_like", "max_drawdown"],
            "live_rule": "Only candidates with stable paper/live shadow metrics may progress to controlled live.",
        }
        # REDESIGN §5 gates — opt-in (CSCV over the leaderboard is not free, and
        # every existing caller expects the unchanged response shape by default).
        if payload.get("evaluate_gates"):
            from trading_platform.backtesting.evaluator import evaluate_sweep_gates

            gate_results = evaluate_sweep_gates(result, self.settings)
            backtest_id = str(payload.get("backtest_id") or f"sweep-{uuid.uuid4().hex[:12]}")
            gate_results.backtest_id = backtest_id
            try:
                self.db.save_gate_results_batch(
                    backtest_id, gate_results.strategy_id, gate_results,
                )
            except Exception as exc:  # persistence must never break the API response
                note_swallowed("runtime.save_gate_results_sweep", exc)
            response["gates"] = gate_results.summary()
        return response

    def signal_scan(self, payload: dict | None = None) -> dict:
        return self._decision_orchestrator.run_signal_scan(payload).baseline_payload

    def shadow_run(self, payload: dict | None = None) -> dict:
        if self.execution_mode != ExecutionMode.PAPER:
            raise ValueError("Shadow paper run requires runtime mode PAPER")
        payload = payload or {}
        underlyings = [str(item).upper() for item in payload.get("underlyings", SCAN_UNDERLYINGS)]
        # Keep the default shadow-paper demo deterministic for tests and CI.
        # Callers that want a rolling or live-history paper run can pass
        # ``start`` and optionally ``use_live_history=true`` explicitly.
        _default_start = "2026-01-01"
        start = date.fromisoformat(str(payload.get("start", _default_start)))
        days = int(payload.get("days", 60))
        strategy_names = [str(item) for item in payload["strategy_names"]] if payload.get("strategy_names") else None
        use_live_history = bool(payload.get("use_live_history", False))
        history_provider = self.decision_pipeline.history_provider
        if not use_live_history:
            self.decision_pipeline.history_provider = None
        try:
            # Per-underlying try/except, not a list comprehension: a symbol
            # that fails closed with MarketDataUnavailable (real data was
            # expected and every real attempt failed) must not abort the
            # whole shadow run — skip that underlying and keep going, mirroring
            # how the live scan loop's _scan_symbol() already isolates
            # per-symbol failures. Any OTHER exception still propagates, so a
            # genuinely unexpected bug surfaces via the route's existing
            # except Exception -> HTTPException(400) rather than being
            # silently absorbed here.
            scans = []
            for underlying in underlyings:
                try:
                    scans.append(self.decision_pipeline.scan(
                        underlying=underlying,
                        start=start,
                        days=days,
                        execution_mode=ExecutionMode.PAPER,
                        live_armed=False,
                        kill_switch_active=self.kill_switch_active,
                        strategy_names=strategy_names,
                    ))
                except MarketDataUnavailable as exc:
                    note_swallowed("shadow_run.scan_skipped", exc)
                    logger.warning("shadow_run: skipping %s after real-data failure: %s", underlying, exc)
        finally:
            self.decision_pipeline.history_provider = history_provider
        # Section 19 audit (2026-09-16): this used to route through
        # self.portfolio — the SAME ledger real forward-PAPER trading uses,
        # and the one /portfolio/positions, /db/trades and /db/equity-curve
        # all read from. shadow_run's own default window (2026-01-01, often
        # with synthetic bars) has nothing to do with "today" — a demo/test
        # run against the live dashboard would have silently injected
        # backdated fills into the real paper track record, the same class
        # of production-state contamination already found once before in
        # this codebase's feature store (see the shadow_run test-suite
        # incident memory). A scratch ledger keeps the exercise — real order/
        # risk/broker logic, a genuine fill/reject outcome — without
        # touching production state.
        shadow_portfolio = PortfolioLedger(self.settings.initial_capital)
        router = ExecutionRouter(
            broker=self.paper_broker,
            risk_engine=self.risk_engine,
            portfolio=shadow_portfolio,
            execution_mode=ExecutionMode.PAPER,
            live_armed=False,
            kill_switch_active=self.kill_switch_active,
            final_gate=self._evaluate_final_execution_gate,
        )
        executions = []
        for scan in scans:
            for candidate in scan.candidates:
                if not candidate.signal or not candidate.risk_decision or not candidate.risk_decision.approved:
                    continue
                base_intent = OrderIntent(
                    signal=candidate.signal,
                    instrument=candidate.instrument,
                    quantity=candidate.quantity,
                    order_type=OrderType.MARKET,
                    product_type=ProductType.INTRADAY,
                    priority=OrderPriority.ENTRY,
                )
                snapshot_for_scale = self.portfolio.mark_to_market(
                    scan.as_of, {candidate.instrument.symbol: candidate.signal.price}
                )
                goal_state = self.goal_governance.evaluate(
                    current_equity=snapshot_for_scale.equity,
                    drawdown=snapshot_for_scale.drawdown,
                    as_of=scan.as_of.date() if hasattr(scan.as_of, "date") else scan.as_of,
                )
                intent = self.position_scaler.scale(base_intent, goal_state)
                mark_prices = {
                    scan.underlying: candidate.signal.price,
                    candidate.instrument.symbol: candidate.signal.price,
                }
                charges = self.charges_model.estimate(
                    intent, candidate.signal.price,
                    as_of=scan.as_of.date() if hasattr(scan.as_of, "date") else scan.as_of,
                )
                report = router.submit(intent, scan.as_of, mark_prices, charges)
                if report.trade:
                    raw = report.broker_result.raw if report.broker_result and report.broker_result.raw else {}
                    self._append_trace_event_for_intent(
                        intent,
                        "broker_filled",
                        "ExecutionRouter",
                        {
                            "trade_id": report.trade.trade_id,
                            "fill_price": report.trade.price,
                            "quantity": report.trade.quantity,
                            "side": report.trade.side.value,
                            "slippage_pct": raw.get("slippage_pct"),
                            "reference_price": raw.get("reference_price"),
                        },
                    )
                    self._record_paper_fill(
                        intent,
                        report.trade,
                        source="shadow_run",
                        broker_result=report.broker_result,
                    )
                executions.append(
                    {
                        "underlying": scan.underlying,
                        "trace_id": intent.signal.metadata.get("trace_id", ""),
                        "order": self._serialize_order(report.order),
                        "risk_decision": asdict(report.risk_decision),
                        "trade": self._serialize_trade(report.trade) if report.trade else None,
                    }
                )
        self.monitor.record_orders([item["order"] for item in executions])
        self.monitor.record_event(
            "shadow_run",
            "Shadow paper run completed",
            metadata={"submitted_orders": len(executions), "underlyings": underlyings},
        )
        filled = sum(1 for item in executions if item["order"]["status"] == "FILLED")
        rejected = sum(1 for item in executions if item["order"]["status"] in {"REJECTED", "RISK_REJECTED"})
        latencies = [
            item["order"]["latency_ms"]
            for item in executions
            if item["order"]["latency_ms"] is not None
        ]
        snapshot = shadow_portfolio.mark_to_market(datetime.now(timezone.utc), self._shadow_marks(scans))
        return {
            "mode": self.execution_mode.value,
            "is_shadow": True,
            "shadow_window": {"start": start.isoformat(), "days": days, "used_live_history": use_live_history},
            "submitted_orders": len(executions),
            "filled_orders": filled,
            "rejected_orders": rejected,
            "rejection_rate": rejected / len(executions) if executions else 0.0,
            "average_latency_ms": sum(latencies) / len(latencies) if latencies else 0.0,
            "scans": [scan.to_dict() for scan in scans],
            "executions": executions,
            "portfolio": asdict(snapshot),
        }

    def monitoring_metrics(self) -> dict:
        # Section 18 audit (2026-09-16): this hardcoded stale_market_data=False
        # unconditionally, so /monitoring/metrics' own DEGRADED-on-staleness
        # rule (monitoring/metrics.py) could never fire no matter how stale
        # the feed actually was — a real "track feed health" gap, separate
        # from the live order-path's own staleness rejection (SimulatedBroker
        # Client's tick-age check), which was never affected by this. Reuses
        # the same freshness computation the dashboard's own live feed
        # snapshot already relies on, so the two surfaces cannot disagree.
        stale_market_data = False
        try:
            stale_market_data = bool(self.live_feed_snapshot().get("freshness", {}).get("stale", False))
        except Exception as exc:
            note_swallowed("monitoring_metrics.freshness", exc)
        # unresolved_orders: real detection already existed (scheduler.py's
        # fill_unresolved/fill_price_missing OMS events, surfaced via
        # GET /execution/unresolved-orders) but nothing periodic ever read
        # it — an order could sit unresolved indefinitely without moving
        # /monitoring/metrics off HEALTHY (Section 18 audit, 2026-09-16).
        unresolved_count = 0
        try:
            unresolved_count = int(self.unresolved_orders().get("count", 0))
        except Exception as exc:
            note_swallowed("monitoring_metrics.unresolved_orders", exc)
        # blocked_exits: a position whose exit has failed to confirm
        # MAX_EXIT_RETRIES+ times — ExitManager's monitor loop already
        # CRITICAL-logs this as possibly stuck open, but had no dedicated
        # counter the way unresolved_orders now does (Section 18 follow-up).
        blocked_exits_count = 0
        try:
            blocked_exits_count = int(self.blocked_exit_plans().get("count", 0))
        except Exception as exc:
            note_swallowed("monitoring_metrics.blocked_exits", exc)
        # critical_write_failures (OBS-2): swallows from money-path WRITE
        # components (a position/exit/fill that failed to persist, failed
        # remediation, lost kill-switch restore) — these degrade the top-line
        # status, unlike the benign background swallows. Curated set lives in
        # logging_safety.MONEY_PATH_CRITICAL_SWALLOW_COMPONENTS.
        critical_write_failures = 0
        try:
            critical_write_failures = critical_swallowed_error_count()
        except Exception as exc:
            note_swallowed("monitoring_metrics.critical_swallows", exc)
        return self.monitor.snapshot(
            execution_mode=self.execution_mode.value,
            live_armed=self.live_armed,
            kill_switch_active=self.kill_switch_active,
            unresolved_orders=unresolved_count,
            blocked_exits=blocked_exits_count,
            stale_market_data=stale_market_data,
            critical_write_failures=critical_write_failures,
        ).to_dict()

    def monitoring_events(self, limit: int = 20) -> dict:
        return {
            "count": len(self.monitor.events),
            "events": self.monitor.recent_events(limit),
        }

    def _shadow_marks(self, scans) -> dict[str, float]:
        marks = {}
        for scan in scans:
            marks[scan.underlying] = scan.features.close
            for candidate in scan.candidates:
                if candidate.signal:
                    marks[candidate.instrument.symbol] = candidate.signal.price
        return marks

    def expiries(self, underlying: str) -> dict:
        return self._options_service.expiries(underlying)

    def option_chain(self, underlying: str, expiry: str | None = None, spot_price: float | None = None) -> dict:
        return self._options_service.option_chain(underlying, expiry, spot_price)

    def options_chain_collection_status(self) -> dict:
        return self.options_chain_collector.status()

    def vol_surface_diagnostics(self, underlying: str) -> dict:
        """Fit strategies/svi_surface.py's SVI model to the most recent real
        chain snapshot options_chain_collector has captured for `underlying`
        and classify each strike rich/cheap against it. Section 11 audit
        (2026-09-16): this fitter existed, tested, with zero production
        callers — the smile fits per-day-across-strikes, not across many
        days of history like the IV-rank signal, so it has been fittable
        since the first successful capture. Research/diagnostic only; see
        vol_surface_diagnostics.py's own module docstring for why this must
        not influence live strike selection without its own backtest.
        """
        from trading_platform.research.vol_surface_diagnostics import fit_latest_smile
        return fit_latest_smile(self.options_chain_collector, underlying.strip().upper())

    def calculate_greeks(self, payload: dict) -> dict:
        return self._options_service.calculate_greeks(payload)

    def target_progress(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        start_raw = payload.get("start_date", "2026-01-01")
        as_of_raw = payload.get("as_of", now_ist().date().isoformat())
        current_equity = float(payload["current_equity"]) if "current_equity" in payload else self._marked_equity_now()
        progress = self.target_tracker.evaluate(
            start_date=date.fromisoformat(start_raw),
            as_of=date.fromisoformat(as_of_raw),
            start_capital=float(payload.get("start_capital", self.settings.initial_capital)),
            current_equity=current_equity,
            drawdown=float(payload.get("drawdown", 0.0)),
            profit_factor=float(payload.get("profit_factor", 1.0)),
            sharpe=float(payload.get("sharpe", 0.0)),
            realized_pnl=self.portfolio.realized_pnl,
        )
        return asdict(progress)

    def supervisor_decision(self, payload: dict) -> dict:
        performance = None
        if payload.get("model_performance"):
            model_payload = payload["model_performance"]
            performance = ModelPerformance(
                model_name=model_payload.get("model_name", "candidate"),
                profit_factor=float(model_payload.get("profit_factor", 1.0)),
                sharpe=float(model_payload.get("sharpe", 0.0)),
                drawdown=float(model_payload.get("drawdown", 0.0)),
                iv_interval_coverage=float(model_payload.get("iv_interval_coverage", 0.95)),
                sentiment_precision=float(model_payload.get("sentiment_precision", 0.90)),
                sample_size=int(model_payload.get("sample_size", 0)),
                feature_drift_score=float(model_payload.get("feature_drift_score", 0.0)),
            )
        decision = self.risk_supervisor.decide(
            drawdown=float(payload.get("drawdown", 0.0)),
            daily_loss_pct=float(payload.get("daily_loss_pct", 0.0)),
            rejection_rate=float(payload.get("rejection_rate", 0.0)),
            stale_market_data=bool(payload.get("stale_market_data", False)),
            model_performance=performance,
        )
        return asdict(decision)

    def option_chain_live(self, underlying: str, expiry: str | None = None, spot_price: float | None = None) -> dict:
        return self._options_service.option_chain_live(underlying, expiry, spot_price)

    def retraining_decision(self, payload: dict) -> dict:
        return self._model_research_service.retraining_decision(payload)

    def model_catalog(self) -> dict:
        return self._model_research_service.model_catalog()

    def volatility_forecast(self, payload: dict | None = None) -> dict:
        return self._model_research_service.volatility_forecast(payload)

    def sentiment(self, payload: dict) -> dict:
        return self._model_research_service.sentiment(payload)

    def model_selection(self, payload: dict) -> dict:
        return self._model_research_service.model_selection(payload)

    def garch_forecast(self, payload: dict | None = None) -> dict:
        return self._model_research_service.garch_forecast(payload)


    # ------------------------------------------------------------------
    # IV surface
    # ------------------------------------------------------------------

    def iv_surface_compute(self, payload: dict) -> dict:
        return self._options_service.iv_surface_compute(payload)

    def walk_forward_backtest(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        strategy_name = str(payload.get("strategy_name", "futures_trend"))
        underlyings = tuple(payload.get("underlyings") or SCAN_UNDERLYINGS)
        start_raw = payload.get("start", "2026-01-01")
        start = date.fromisoformat(start_raw) if isinstance(start_raw, str) else start_raw
        result = self.walk_forward_evaluator.evaluate(
            strategy_name=strategy_name,
            start=start,
            total_days=int(payload.get("total_days", 60)),
            underlyings=underlyings,
            starting_capital=float(payload.get("starting_capital", self.settings.initial_capital)),
            max_drawdown=float(payload.get("max_drawdown", self.settings.max_drawdown)),
            train_days=int(payload.get("train_days", 20)),
            test_days=int(payload.get("test_days", 10)),
        )
        wf_dict = result.to_dict()
        wf_dict["retraining_recommended"] = result.degradation_detected
        # REDESIGN §5 walk-forward gate — opt-in, wraps the REAL evaluator result.
        if payload.get("evaluate_gates"):
            from trading_platform.validation.gates import GateEvaluator

            evaluator = GateEvaluator(settings=self.settings)
            evaluator.evaluate_walk_forward(result)
            gate_results = evaluator.finalize(
                str(payload.get("backtest_id") or f"wf-{uuid.uuid4().hex[:12]}"), strategy_name,
            )
            evaluator.evaluate_promotion_ladder(gate_results.all_passed)
            try:
                self.db.save_gate_results_batch(
                    gate_results.backtest_id, strategy_name, gate_results,
                )
            except Exception as exc:  # persistence must never break the API response
                note_swallowed("runtime.save_gate_results_walk_forward", exc)
            wf_dict["gates"] = gate_results.summary()
        return wf_dict

    # ------------------------------------------------------------------
    # REDESIGN §5: validation gate results + strategy promotion ladder
    # ------------------------------------------------------------------

    def backtest_gate_results(
        self,
        strategy_id: str | None = None,
        backtest_id: str | None = None,
        limit: int = 50,
    ) -> dict:
        rows = self.db.recent_gate_results(
            backtest_id=backtest_id, strategy_id=strategy_id, limit=limit,
        )
        return {"count": len(rows), "results": rows}

    def strategy_promotions(self) -> dict:
        items = self._strategy_promotion_service.list_promotions()
        return {"count": len(items), "promotions": items}

    # ── Research data (cached deep history) ──────────────────────────────────
    # ~14 MB of real Angel One daily bars (44 symbols x ~7yrs) live in
    # data/historical/*__ONE_DAY_deep.csv, fetched for the backtests. Nothing
    # exposed them, so the UI charted only live portfolio snapshots — a flat
    # line, since paper trading has 0 fills — while the actually-interesting
    # dataset was unreachable. Read-only, filesystem-backed: no DB round trip.

    _RESEARCH_DIR = Path("data/historical")
    _RESEARCH_SUFFIX = "__ONE_DAY_deep.csv"

    def research_symbols(self) -> dict:
        try:
            paths = sorted(self._RESEARCH_DIR.glob(f"*{self._RESEARCH_SUFFIX}"))
        except OSError as exc:
            note_swallowed("research_symbols.glob", exc)
            return {"count": 0, "symbols": []}
        symbols = [p.name[: -len(self._RESEARCH_SUFFIX)] for p in paths]
        return {"count": len(symbols), "symbols": symbols}

    def research_candles(self, symbol: str, limit: int = 500) -> dict:
        import csv as _csv

        # Reject path separators/traversal — `symbol` lands in a filesystem path.
        safe = "".join(ch for ch in str(symbol) if ch.isalnum() or ch in {"-", "_", "&"})
        if not safe:
            return {"symbol": symbol, "count": 0, "candles": []}
        path = self._RESEARCH_DIR / f"{safe}{self._RESEARCH_SUFFIX}"
        if not path.exists():
            return {"symbol": safe, "count": 0, "candles": [], "reason": "no cached history"}
        rows: list[dict] = []
        try:
            with open(path, encoding="utf-8") as fh:
                for r in _csv.DictReader(fh):
                    try:
                        rows.append({
                            "t": r["timestamp"][:10],
                            "open": float(r["open"]), "high": float(r["high"]),
                            "low": float(r["low"]), "close": float(r["close"]),
                            "volume": float(r.get("volume") or 0.0),
                        })
                    except (KeyError, ValueError):
                        continue        # skip malformed rows, don't fail the request
        except OSError as exc:
            note_swallowed(f"research_candles.{safe}", exc)
            return {"symbol": safe, "count": 0, "candles": []}
        tail = rows[-max(1, int(limit)):]
        return {"symbol": safe, "count": len(tail), "total_available": len(rows), "candles": tail}

    # Pre-committed on the walk-forward test (audit_results/2026-09-19/
    # premium_regime_filter.md): theta chosen on 2019-22 data, judged once on
    # 2023-26. These are REPORTING thresholds only — nothing reads them to
    # gate a real order. MIDCPNIFTY has no validated strategy at all (its own
    # option-derived price series is too noisy to backtest), so it always
    # reports "no validated strategy" rather than a fabricated threshold.
    _PREMIUM_SIGNAL_THETA: dict[str, float] = {"NIFTY": 2.0, "BANKNIFTY": 1.0, "FINNIFTY": 4.0}

    def _premium_snapshot_for(self, underlying: str, now: datetime) -> PremiumSnapshot | None:
        """Latest VRP reading for `underlying`, shaped for the EdgeGate.

        Reads the same index_vol_premium row premium_monitor_status reports.
        Returns None on any error or when the underlying has no row — the gate
        then fails closed (stands aside), which is the intended safe default.
        """
        try:
            for r in self.db.latest_index_premium():
                if r.get("index_symbol") != underlying:
                    continue
                td = r.get("trade_date")
                if hasattr(td, "isoformat"):
                    stale_days = max(0, (now.date() - td).days)
                else:
                    td, stale_days = None, 0
                return PremiumSnapshot(
                    underlying=underlying,
                    trade_date=td,
                    premium=r.get("premium"),
                    trailing_median_60d=r.get("trailing_median_60d"),
                    stale_days=stale_days,
                )
        except Exception as exc:
            note_swallowed(f"premium_snapshot_for.{underlying}", exc)
        return None

    def premium_monitor_status(self) -> dict:
        """Today's (or most recently recorded) per-index vol-selling premium,
        and whether it's currently above the threshold the walk-forward
        research found useful for that index. The EdgeGate now consumes this
        same reading on the entry path (see _premium_snapshot_for); the per-
        index theta here stays REPORTING-only (the gate's own thetas come from
        settings.APPROVED_EDGES)."""
        try:
            latest = self.db.latest_index_premium()
        except Exception as exc:
            note_swallowed("premium_monitor_status.query", exc)
            return {"indices": [], "note": "premium history unavailable"}
        out = []
        for r in sorted(latest, key=lambda x: x["index_symbol"]):
            theta = self._PREMIUM_SIGNAL_THETA.get(r["index_symbol"])
            trailing = r.get("trailing_median_60d")
            signal = (
                "no validated strategy" if theta is None else
                "building history" if trailing is None else
                "premium rich (trade)" if trailing >= theta else
                "premium thin (stand aside)"
            )
            out.append({
                "index": r["index_symbol"],
                "as_of": r["trade_date"].isoformat() if hasattr(r["trade_date"], "isoformat") else r["trade_date"],
                "spot": r["spot"],
                "atm_iv30_pct": round(r["atm_iv30"], 2),
                "realized_vol20_pct": round(r["realized_vol20"], 2) if r.get("realized_vol20") is not None else None,
                "premium_pts": round(r["premium"], 2) if r.get("premium") is not None else None,
                "trailing_median_60d_pts": round(trailing, 2) if trailing is not None else None,
                "signal_theta_pts": theta,
                "signal": signal,
            })
        return {"indices": out, "note": "Reporting only — does not gate or affect any real order."}

    def grant_strategy_gate_waiver(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        strategy_id = str(payload.get("strategy_id") or "")
        if not strategy_id:
            raise ValueError("strategy_id is required")
        return self._strategy_promotion_service.grant_gate_waiver(
            strategy_id,
            str(payload.get("rung") or "paper"),
            str(payload.get("reason") or ""),
        )

    def revoke_strategy_gate_waiver(self, strategy_id: str) -> dict:
        return self._strategy_promotion_service.revoke_gate_waiver(str(strategy_id))

    def promote_strategy(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        strategy_id = str(payload.get("strategy_id") or "")
        if not strategy_id:
            return {"promoted": False, "reason": "strategy_id_required"}
        record = self._strategy_promotion_service.get_record(strategy_id)
        target = str(
            payload.get("target_status")
            or self._strategy_promotion_service._next_status(record.status)
            or ""
        )
        if not target:
            return {"promoted": False, "reason": "no_next_status", "status": record.status}
        return self._strategy_promotion_service.promote(strategy_id, target, payload)

    def rollback_strategy(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        strategy_id = str(payload.get("strategy_id") or "")
        if not strategy_id:
            return {"rolled_back": False, "reason": "strategy_id_required"}
        return self._strategy_promotion_service.rollback(
            strategy_id, payload.get("target_status"),
        )

    # ------------------------------------------------------------------
    # ML regime classification
    # ------------------------------------------------------------------

    def regime_classify(self, payload: dict) -> dict:
        return self._regime_meta_service.regime_classify(payload)

    # ------------------------------------------------------------------
    # Feature store
    # ------------------------------------------------------------------

    def feature_record(self, payload: dict) -> dict:
        from trading_platform.ai.features import FeatureEngine, FeatureSnapshot
        symbol = str(payload.get("symbol", "")).upper()
        if not symbol:
            raise ValueError("symbol is required")
        as_of_raw = str(payload.get("as_of", now_ist().date().isoformat()))
        as_of = date.fromisoformat(as_of_raw)
        regime = str(payload.get("regime", "UNKNOWN"))

        if payload.get("features"):
            f = payload["features"]
            features = FeatureSnapshot(
                symbol=symbol,
                close=float(f.get("close", 0)),
                momentum_5=float(f.get("momentum_5", 0)),
                momentum_20=float(f.get("momentum_20", 0)),
                realized_volatility=float(f.get("realized_volatility", 0)),
                volume_ratio=float(f.get("volume_ratio", 1)),
                trend_strength=float(f.get("trend_strength", 0)),
            )
        else:
            start_raw = str(payload.get("start", "2026-01-01"))
            days = int(payload.get("days", 30))
            bars = self.synthetic_data.generate_daily_bars(symbol, date.fromisoformat(start_raw), days)
            features = FeatureEngine().compute(bars)
            if regime == "UNKNOWN":
                from trading_platform.ai.agents import MarketRegimeAgent
                regime = MarketRegimeAgent().classify(features)

        self.feature_store.append(symbol, as_of, features, regime)
        return {
            "recorded": True,
            "symbol": symbol,
            "as_of": as_of.isoformat(),
            "regime": regime,
            "total_records": self.feature_store.count(symbol),
        }

    def feature_history(self, symbol: str, limit: int = 100) -> dict:
        symbol = symbol.upper()
        records = self.feature_store.load(symbol, limit=limit)
        drift = self.feature_store.feature_drift_score(symbol)
        dist = self.feature_store.regime_distribution(symbol)
        return {
            "symbol": symbol,
            "record_count": len(records),
            "feature_drift_score": drift,
            "drift_alert": drift > 0.25,
            "regime_distribution": dist,
            "records": records,
        }

    # ------------------------------------------------------------------
    # Meta-model strategy ranking
    # ------------------------------------------------------------------

    def meta_model_rank(self, payload: dict) -> dict:
        return self._regime_meta_service.meta_model_rank(payload)

    def meta_model_update(self, payload: dict) -> dict:
        return self._regime_meta_service.meta_model_update(payload)

    # ------------------------------------------------------------------
    # Live tick feed
    # ------------------------------------------------------------------

    def start_live_feed(self, symbols: list[str] | None = None) -> dict:
        return self._live_feed_service.start_live_feed(symbols)

    def stop_live_feed(self) -> dict:
        return self._live_feed_service.stop_live_feed()

    def live_feed_snapshot(self) -> dict:
        return self._live_feed_service.live_feed_snapshot()

    def latest_tick(self, symbol: str) -> dict:
        tick = self._live_feed_service.latest_tick(symbol)
        if tick.get("available") or self.market_quotes is None:
            return tick
        try:
            instrument = self.instrument_master.get(symbol.upper())
        except KeyError:
            return tick
        quote = self.market_quotes.peek(instrument)
        if quote is None:
            return tick
        return {
            "available": True, "symbol": instrument.symbol, "last_price": quote.price, "volume": quote.volume,
            "timestamp": datetime.fromtimestamp(quote.feed_time, timezone.utc).isoformat(), "source": quote.source,
        }

    # ------------------------------------------------------------------
    # Database
    # ------------------------------------------------------------------

    def db_summary(self) -> dict:
        return self._db_query_service.db_summary()

    def db_trades(self, symbol: str | None = None, execution_mode: str | None = None, limit: int = 100) -> dict:
        res = self._db_query_service.db_trades(symbol=symbol, execution_mode=execution_mode, limit=limit)
        _attach_executed_value(res.get("trades") if isinstance(res, dict) else None)
        return res

    def db_equity_curve(self, execution_mode: str | None = None, limit: int = 200) -> dict:
        return self._db_query_service.db_equity_curve(execution_mode=execution_mode, limit=limit)

    def db_daily_pnl(self, limit: int = 30) -> dict:
        return self._db_query_service.db_daily_pnl(limit=limit, execution_mode=self.execution_mode.value)

    def db_risk_events(self, limit: int = 50) -> dict:
        return self._db_query_service.db_risk_events(limit=limit)


    def health(self) -> dict:
        # Broker-auth health: before this existed, /health reported "healthy"
        # through a 10-day broker-login outage (2026-10-17). Surface it, and
        # degrade the top-level status when the auth breaker has tripped so the
        # endpoint stops lying. HTTP stays 200 (the compose healthcheck only
        # checks reachability), so this never restart-loops the container.
        broker_auth = auth_health.snapshot()
        return {
            "status": "healthy" if broker_auth["ok"] else "degraded",
            "state": self.state_payload(),
            "broker_auth": broker_auth,
            "risk_limits": asdict(self.risk_engine.limits),
            # OBS-2: reuse /monitoring/metrics' full status computation so the
            # two surfaces can't disagree. The old inline snapshot() here
            # passed no signals, so operational_status could only ever read
            # HALTED (kill switch) or HEALTHY — it never went DEGRADED on
            # stale data, unresolved orders, blocked exits or money-path write
            # failures the way /monitoring/metrics already did. Guarded: a
            # failure computing the rich status must not break /health (the
            # compose healthcheck polls it), so fall back to the cheap one.
            "operational_status": self._operational_status_for_health(),
            "scheduler": self.scheduler.stats,
            "event_bus": self.event_bus.summary(),
            "manual_approval": self.manual_approval_status(),
            "broker_capabilities": self.broker_capability_status(),
            "exit_manager": {
                "active_plans": self.exit_manager.active_plan_count,
            },
            # Honest report of which "advanced" AI layers are real vs stub/heuristic.
            "ai_capabilities": ai_capabilities(self),
            # Count of deliberately-swallowed exceptions — a rising number means
            # hot-path failures are being silently absorbed; investigate.
            "swallowed_errors": swallowed_error_count(),
            # WHICH components, not just how many — a bare count alarms without
            # pointing anywhere. (Added to the metrics dict first by mistake;
            # /health builds this separate payload.)
            "swallowed_by_component": swallowed_errors_by_component(),
            # OBS-2: the money-path-critical subset that drives operational_status
            # to DEGRADED — points the operator straight at persistence/exec faults.
            "critical_swallowed_errors": critical_swallowed_error_count(),
            "runtime_monitor": self.latest_monitor_digest(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def _operational_status_for_health(self) -> str:
        """Full (money-path-aware) operational status for /health, reusing the
        same computation /monitoring/metrics uses. Falls back to the cheap
        kill-switch-only snapshot if the rich computation raises, so /health
        (polled by the compose healthcheck) never fails on this field."""
        try:
            return self.monitoring_metrics()["status"]
        except Exception as exc:
            note_swallowed("health.operational_status", exc)
            return self.monitor.snapshot(
                execution_mode=self.execution_mode.value,
                live_armed=self.live_armed,
                kill_switch_active=self.kill_switch_active,
            ).status

    def data_health(self) -> dict:
        """Phase-5 market-data freshness/gap report over the Phase-2 store, per
        (source, asset_class). READ-ONLY apart from the EXISTING alert channel:
        when a source is stale beyond DATA_STALENESS_MAX_DAYS trading days it
        writes a `risk_events` row (de-duped to one per source per UTC day), so
        staleness surfaces where every other platform alert already does. Never
        fetches, never backfills, never fabricates a reading."""
        from trading_platform.data.data_health import compute_data_health
        try:
            return compute_data_health(self.db, write_alert=True)
        except Exception as exc:
            note_swallowed("data_health", exc)
            # Shape-complete so the typed response model still serializes.
            return {
                "as_of": datetime.now(timezone.utc).date().isoformat(),
                "max_stale_trading_days": 0,
                "stale": False,
                "stale_sources": {},
                "alerts_written": [],
                "entries": [],
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "status": "error",
                "error": str(exc)[:200],
            }

    def latest_monitor_digest(self) -> dict | None:
        """Most recent entry from the 24/7 runtime monitor loop, or None before
        the first tick / when the monitor is disabled."""
        try:
            recent = self.db.recent_monitor_digests(limit=1)
            return recent[0] if recent else None
        except Exception as exc:
            note_swallowed("latest_monitor_digest", exc)
            return None

    # ------------------------------------------------------------------
    # Execution scheduler
    # ------------------------------------------------------------------

    def scheduler_stats(self) -> dict:
        return self.scheduler.stats

    def oms_events(self, limit: int = 50) -> dict:
        events = self.oms.recent_events(limit)
        return {"count": len(events), "events": events}

    def oms_order_events(self, order_id: str) -> dict:
        events = self.oms.events_for_order(order_id)
        return {"order_id": order_id, "count": len(events), "events": events}

    # ------------------------------------------------------------------
    # Exit plans
    # ------------------------------------------------------------------

    def active_exit_plans(self) -> dict:
        plans = self.exit_manager.active_plans()
        return {"count": len(plans), "plans": plans}

    def blocked_exit_plans(self) -> dict:
        """Positions whose exit has repeatedly failed to confirm — a plan
        the monitor loop already CRITICAL-logs as possibly stuck open,
        exposed as a real endpoint (Section 18 audit, 2026-09-16)."""
        plans = self.exit_manager.blocked_exit_plans()
        return {"count": len(plans), "plans": plans}

    def update_exit_marks(self, prices: dict[str, float]) -> dict:
        self.exit_manager.update_marks(prices)
        return {"updated": True, "symbol_count": len(prices)}

    def portfolio_positions(self) -> dict:
        """All open positions with live mark-to-market P&L.

        Marks come from PriceResolutionService (live tick -> theoretical
        Black-Scholes -> ExitManager's sticky last-known -> entry price),
        the same fallback chain every other real-time price read in the
        platform now shares — see price_service.py's module docstring.
        """
        now = datetime.now(timezone.utc)
        resolutions: dict[str, PriceResolution] = {}
        for symbol, pos in self.portfolio.positions.items():
            if pos.quantity == 0:
                continue
            resolutions[symbol] = self.price_service.resolve(
                symbol, instrument=getattr(pos, "instrument", None), entry_price=pos.average_price
            )
        mark_prices = {
            symbol: round(r.price, 2) for symbol, r in resolutions.items() if r.price is not None
        }
        snapshot = self.portfolio.mark_to_market(now, mark_prices)
        positions = []
        for symbol, pos in self.portfolio.positions.items():
            if pos.quantity == 0:
                continue
            resolution = resolutions[symbol]
            mark = mark_prices.get(symbol, pos.average_price)
            lot_size = getattr(pos.instrument, "lot_size", 1) if hasattr(pos, "instrument") else 1
            unrealized = pos.unrealized_pnl(mark)
            pnl_pct = unrealized / max(pos.average_price * abs(pos.quantity) * lot_size, 1)
            positions.append({
                "symbol": symbol,
                "quantity": pos.quantity,
                "side": "BUY" if pos.quantity > 0 else "SELL",
                "average_price": round(pos.average_price, 2),
                "mark_price": round(mark, 2),
                "unrealized_pnl": round(unrealized, 2),
                "realized_pnl": round(pos.realized_pnl, 2),
                "pnl_pct": round(pnl_pct * 100, 2),
                "live": resolution.source == "live",
                "price_source": resolution.source or "entry",
                "price_is_stale": resolution.is_stale,
            })
        return {
            "count": len(positions),
            "positions": positions,
            "portfolio": {
                "cash": round(snapshot.cash, 2),
                "equity": round(snapshot.equity, 2),
                "unrealized_pnl": round(snapshot.unrealized_pnl, 2),
                "realized_pnl": round(snapshot.realized_pnl, 2),
                "drawdown": round(snapshot.drawdown * 100, 2),
                "peak_equity": round(snapshot.peak_equity, 2),
                "open_positions": snapshot.open_positions,
            },
        }

    def _position_spot_price(self, underlying: str) -> float | None:
        """Shared spot-price source for PortfolioGreeksCalculator and
        HistoricalVarCalculator — both need "the underlying's current
        price," not the option's own mark."""
        tick = resolve_underlying_reference_tick(self.live_feed, self.instrument_master, underlying)
        if tick and getattr(tick, "last_price", 0) and tick.last_price > 0:
            return float(tick.last_price)
        return None

    def _position_mark_price(self, pos) -> float | None:
        """Shared option-mark source for PortfolioGreeksCalculator and
        HistoricalVarCalculator — both invert implied vol from each
        position's OWN current mark rather than assume a constant."""
        resolution = self.price_service.resolve(
            pos.instrument.symbol, instrument=pos.instrument, entry_price=pos.average_price
        )
        return resolution.price if resolution.price and resolution.price > 0 else None

    def _near_expiry_gamma_exposure(self, now: datetime) -> float:
        """Net gamma (lot-weighted, signed by position direction — the same
        net_gamma PortfolioGreeksCalculator reports elsewhere) across
        currently held option positions expiring within 1 day of `now`.
        Feeds RiskEngine's near_expiry_gamma_exceeds_limit check — see
        Settings.enable_gamma_exposure_gate's docstring for why that check
        is opt-in rather than always wired to this.

        Deliberately does NOT include the prospective new order's own
        gamma — this answers "is the EXISTING near-expiry book already too
        risky to add to," not "would this specific order push it over,"
        which would need pricing an order that may not have a resolved
        market price yet. Only currently-held positions are considered.
        """
        today = to_ist(now).date()
        near_expiry_positions = {
            symbol: pos for symbol, pos in self.portfolio.positions.items()
            if pos.quantity != 0
            and pos.instrument.segment == Segment.OPTIONS
            and pos.instrument.expiry is not None
            and (pos.instrument.expiry - today).days <= 1
        }
        if not near_expiry_positions:
            return 0.0
        snapshot = self.portfolio_greeks_calculator.compute(
            near_expiry_positions, self._position_spot_price, self._position_mark_price, as_of=today
        )
        return snapshot.net_gamma

    def _real_exposure_metrics(self, intent: OrderIntent, snapshot: PortfolioSnapshot) -> dict:
        """Real, computed-from-current-positions values for the final risk
        gate's margin_utilization / correlated_exposure_pct /
        options_short_exposure / symbol_exposure_pct parameters.

        Section 13 audit (2026-09-17): these four RiskEngine parameters all
        default to 0.0 (or fall back to a single-order estimate for
        symbol_exposure_pct) and NOTHING on the real order path — confirmed
        by grep across the whole codebase — ever supplied a real computed
        value in the final-gate payload. max_margin_utilization (0.60),
        max_correlated_exposure_pct (0.25), and max_options_short_exposure_pct
        (0.10) therefore compared 0.0 against their thresholds on every real
        order and could never fire; symbol_exposure_pct silently ignored the
        portfolio's EXISTING exposure to that symbol, checking only the new
        order's own size. This computes real figures directly from
        self.portfolio.positions, reusing the exact margin-proxy convention
        CapitalProtection.check() already uses for a single order (futures:
        notional * futures_margin_pct; options/equity: notional /
        margin_multiplier) so the two do not disagree about what "margin"
        means, and the exact notional formula OrderIntent.notional_value
        already uses (abs(quantity * mark_price * lot_size)).

        "Correlated" is scoped conservatively to positions sharing the same
        underlying as `intent` — a true subset of any broader cross-index
        correlation (e.g. NIFTY/BANKNIFTY moving together), not a complete
        model of it, but a real, defensible, easily-audited figure instead
        of the previous permanent zero.
        """
        equity = max(snapshot.equity, 1.0)
        symbol = intent.instrument.symbol
        underlying = intent.instrument.underlying or symbol

        symbol_notional = 0.0
        underlying_notional = 0.0
        short_options_notional = 0.0
        margin_used = 0.0

        for pos in self.portfolio.positions.values():
            if pos.quantity == 0:
                continue
            mark = self._position_mark_price(pos) or pos.average_price
            if not mark or mark <= 0:
                continue
            inst = pos.instrument
            notional = abs(pos.quantity * mark * inst.lot_size)

            if inst.symbol == symbol:
                symbol_notional += notional
            if (inst.underlying or inst.symbol) == underlying:
                underlying_notional += notional
            if inst.instrument_type == InstrumentType.OPTION and pos.quantity < 0:
                short_options_notional += notional

            if inst.instrument_type == InstrumentType.FUTURE:
                margin_used += notional * self.capital_protection.futures_margin_pct if self.capital_protection else notional * 0.12
            else:
                margin_used += notional / self.capital_protection.margin_multiplier if self.capital_protection else notional / 5.0

        # Include the prospective new order itself — margin_utilization and
        # correlated_exposure_pct both ask "would allowing this push the
        # book over the limit," not just "is the book already over," the
        # same framing max_position_pct/max_symbol_exposure_pct already use.
        new_notional = intent.notional_value
        new_is_future = intent.instrument.instrument_type == InstrumentType.FUTURE
        new_margin = (
            new_notional * (self.capital_protection.futures_margin_pct if self.capital_protection else 0.12)
            if new_is_future
            else new_notional / (self.capital_protection.margin_multiplier if self.capital_protection else 5.0)
        )

        return {
            "margin_utilization": (margin_used + new_margin) / equity,
            "correlated_exposure_pct": (underlying_notional + new_notional) / equity,
            "options_short_exposure": short_options_notional,  # absolute Rs, matches RiskEngine's own comparison
            "symbol_exposure_pct": (symbol_notional + new_notional) / equity,
        }

    def portfolio_greeks_snapshot(self) -> dict:
        """Net delta/gamma/theta/vega across every open OPTION position —
        see PortfolioGreeksCalculator's module docstring for the gap this
        closes (REDESIGN_PROMPT.md §6.1). This full-book view is read-only/
        diagnostic and does not gate order flow; a narrower near-expiry-only
        net gamma (see _near_expiry_gamma_exposure) optionally does, behind
        Settings.enable_gamma_exposure_gate (default off).
        """
        snapshot = self.portfolio_greeks_calculator.compute(
            self.portfolio.positions, self._position_spot_price, self._position_mark_price
        )
        return snapshot.to_dict()

    def portfolio_var_snapshot(self) -> dict:
        """95%/99% 1-day historical-simulation VaR across the open options
        book — see HistoricalVarCalculator's module docstring for
        methodology (REDESIGN_PROMPT.md §6.1's remaining explicit gap).
        Read-only/diagnostic, same as portfolio_greeks_snapshot.
        """
        def historical_returns(underlying: str) -> list[float]:
            try:
                bars = self.decision_pipeline._fetch_bars(
                    underlying, date.today() - timedelta(days=400), 300
                )
            except MarketDataUnavailable as exc:
                # Fails closed like the live scan path: no real bars for this
                # underlying this cycle -> exclude it from the VaR computation
                # rather than fabricate a return series. HistoricalVarCalculator
                # already tolerates individual underlyings coming back empty
                # (filters them out of usable_lengths) and only reports the
                # whole book unavailable if EVERY underlying is empty.
                note_swallowed("portfolio_var.bars_unavailable", exc)
                logger.warning("portfolio_var: skipping %s after real-data failure: %s", underlying, exc)
                return []
            closes = [b.close for b in bars] if bars else []
            if len(closes) < 2:
                return []
            return [
                math.log(closes[i] / closes[i - 1])
                for i in range(1, len(closes))
                if closes[i - 1] > 0 and closes[i] > 0
            ]

        result = self.historical_var_calculator.compute(
            self.portfolio.positions, self._position_spot_price, self._position_mark_price,
            historical_returns,
        )
        if result is None:
            return {
                "available": False,
                "reason": "no priceable option positions or insufficient underlying price history",
            }
        return result.to_dict()

    def agent_trade_log(self, limit: int = 100) -> dict:
        """History of every entry/exit fill the agent processed."""
        import itertools
        log = [dict(t) for t in itertools.islice(reversed(self._agent_trade_log), limit)]
        _attach_executed_value(log)
        return {"count": len(log), "trades": log}

    def risk_rejection_log(self, limit: int = 100) -> dict:
        """Recent risk engine rejections with reason codes."""
        import itertools
        log = list(itertools.islice(reversed(self._risk_rejection_log), limit))
        return {"count": len(log), "rejections": log}

    def unresolved_orders(self, hours: float = 24.0, limit: int = 200) -> dict:
        """Orders whose broker-side fill state was never confirmed within
        the scheduler's tracking window — the orphan-order signal
        REDESIGN_PROMPT.md §6.3 asks for (see OMSEventStore.unresolved_orders's
        docstring: this was already being recorded via fill_unresolved/
        fill_price_missing, just with no query to surface it). Read-only;
        does not itself take any corrective action — POST /execution/reconcile
        or manual review is still how a flagged order gets resolved.

        `hours` bounds the lookback since the OMS log has no "resolved"
        marker — without a cutoff, an old already-handled order would show
        up forever.
        """
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        orders = self.oms.unresolved_orders(since=since, limit=limit)
        return {"count": len(orders), "lookback_hours": hours, "orders": orders}

    def governance_dashboard(self) -> dict:
        """Full governance state: goal phase, ML model health, risk supervisor, feature drift."""
        snapshot = self.portfolio.mark_to_market(datetime.now(timezone.utc), {})
        goal = self.goal_governance.evaluate(snapshot.equity, snapshot.drawdown)
        # Feature drift across scan underlyings
        drift_scores = {}
        for sym in list(self.feature_store.all_symbols())[:20]:
            drift_scores[sym] = round(self.feature_store.feature_drift_score(sym), 4)
        # MetaModel summary
        meta_summary = self.meta_model.summary()
        # Regime distribution per symbol
        regime_dist = {sym: self.feature_store.regime_distribution(sym) for sym in list(self.feature_store.all_symbols())[:10]}
        return {
            "goal": {
                "phase": goal.phase.value,
                "annual_target_pct": round(goal.annual_target_pct * 100, 1),
                "actual_run_rate": round(goal.actual_run_rate * 100, 2),
                "required_run_rate": round(goal.required_run_rate * 100, 2),
                "scaling_factor": goal.scaling_factor,
                "gap_pct": round(goal.gap_pct * 100, 2),
                "current_equity": round(goal.current_equity, 2),
                "target_equity": round(goal.target_equity, 2),
                "days_elapsed": goal.days_elapsed,
                "days_remaining": goal.days_remaining,
                "message": goal.message,
            },
            "portfolio": {
                "equity": round(snapshot.equity, 2),
                "drawdown_pct": round(snapshot.drawdown * 100, 2),
                "unrealized_pnl": round(snapshot.unrealized_pnl, 2),
                "realized_pnl": round(snapshot.realized_pnl, 2),
                "open_positions": snapshot.open_positions,
            },
            "ml_models": {
                "meta_model_summary": meta_summary,
                "regime_classifier_trained": self.regime_classifier.is_trained,
                "regime_classifier_metrics": self.regime_classifier.last_train_metrics,
                "feature_store_symbols": self.feature_store.all_symbols(),
                "feature_drift_scores": drift_scores,
                "regime_distribution": regime_dist,
            },
            "risk": {
                "kill_switch": self.kill_switch_active,
                "live_armed": self.live_armed,
                "compliance_orders_today": self.compliance.orders_today,
                "compliance_max_orders": self.compliance.max_orders_per_day,
                "rejection_count_session": len(self._risk_rejection_log),
            },
            # governance/regulatory_compliance.py's SEBI checklist — read-only
            # here (also enforced as a blocking gate in arm_live()).
            "regulatory_compliance": self.regulatory_compliance_payload(),
        }

    # ------------------------------------------------------------------
    # Compliance / event risk
    # ------------------------------------------------------------------

    def compliance_status(self) -> dict:
        return {
            "orders_today": self.compliance.orders_today,
            "max_orders_per_day": self.compliance.max_orders_per_day,
            "banned_symbols": list(self.compliance.banned_symbols),
        }

    def event_risk_check(self, as_of: str | None = None) -> dict:
        from datetime import date as _date
        as_of_date = _date.fromisoformat(as_of) if as_of else None
        result = self.event_risk.check(as_of_date)
        return {
            "blocked": result.blocked,
            "reason": result.reason,
            "nearest_event": result.nearest_event,
            "days_to_event": result.days_to_event,
            "recommended_action": result.recommended_action,
        }

    def economic_calendar_events(self, from_date: str | None = None, days: int = 30) -> dict:
        from datetime import date as _date
        start = _date.fromisoformat(from_date) if from_date else now_ist().date()
        events = self.economic_calendar.upcoming(start, days)
        return {
            "from_date": start.isoformat(),
            "days": days,
            "count": len(events),
            "events": [
                {"date": e.event_date.isoformat(), "name": e.name, "impact": e.impact, "country": e.country}
                for e in events
            ],
        }

    def news_analyze(self, payload: dict) -> dict:
        return self._news_service.news_analyze(payload)

    def news_events(self, limit: int = 50) -> dict:
        return self._news_service.news_events(limit=limit)

    def news_features(self) -> dict:
        return self._news_service.news_features()


    def current_regime(self, symbol: str = "NIFTY") -> dict:
        return self._regime_meta_service.current_regime(symbol)

    # /performance/summary (and /api/v1/performance, same code) evaluates
    # every strategy against the full default scan universe via real
    # backtests — genuinely heavy (~50-60 symbols x N strategies), not a
    # bug. Found 2026-09-06 (TradingQA's own continuous checks) timing out
    # at a 15s client budget every call. Caching just the backtest
    # evaluation (not the whole response) fixes the repeat-call case
    # honestly — same numbers, computed once per TTL window — while
    # execution_quality/goal below stay live every call since they're cheap
    # and genuinely time-sensitive. The FIRST call in a window is still
    # slow; there's no way around a real backtest sweep completing at least
    # once. 1800s (30 min), not a short TTL: TradingQA's own check cycle
    # runs every 30 min, so a shorter TTL would mean every single check
    # hits a cold cache and pays the full sweep cost anyway — same reasoning
    # as policy_service.py's canary-readiness cache.
    _PERFORMANCE_EVALUATION_CACHE_TTL_SECONDS = 1800

    # Found 2026-09-09 (TradingQA + Agent Sai's own failed attempt at this —
    # the real fix lives in api/runtime.py, a protected path Agent Sai
    # refuses to touch, so the item just sat "no changes made" every hour):
    # a COLD cache (first call ever, or first call after a container
    # restart) had no fallback at all — it ran the full sweep inline and
    # simply blocked past the client's 15s budget, surfacing as a hard
    # "request failed — Read timed out" on /performance/summary,
    # /api/v1/performance. The TTL-cache above already made every call
    # AFTER the first one fast; this fixes the first one too, using the
    # same "stale-but-fast beats blocking" idiom already used for prices
    # (see /portfolio/positions' price_source="sticky"/price_is_stale):
    # a stale cache entry (however old) is always returned immediately
    # while a background thread refreshes it for next time; only a true
    # first-ever call (nothing cached yet) waits, and only up to a small
    # bounded budget, before returning an honest "still computing" shape
    # instead of hanging — the leaderboard is simply empty until the
    # background sweep finishes, which performance_summary() already
    # handles gracefully (empty quality_scores, best_strategy=None).
    _PERFORMANCE_EVALUATION_COLD_START_BUDGET_SECONDS = 3.0

    def _cached_strategy_evaluation(
        self, start: date, days: int, underlyings: tuple[str, ...],
        starting_capital: float, max_drawdown: float, strategy_names: tuple[str, ...] | None,
    ) -> dict:
        import threading
        import time as _time

        if not hasattr(self, "_performance_evaluation_cache"):
            self._performance_evaluation_cache: dict[tuple, tuple[float, dict]] = {}
        if not hasattr(self, "_performance_evaluation_inflight"):
            self._performance_evaluation_inflight: dict[tuple, threading.Thread] = {}
        if not hasattr(self, "_performance_evaluation_lock"):
            self._performance_evaluation_lock = threading.Lock()

        key = (start.isoformat(), days, underlyings, starting_capital, max_drawdown, strategy_names)
        cached = self._performance_evaluation_cache.get(key)
        now_ts = _time.monotonic()
        if cached is not None and (now_ts - cached[0]) < self._PERFORMANCE_EVALUATION_CACHE_TTL_SECONDS:
            return cached[1]

        def _compute_and_cache() -> None:
            try:
                result = self.strategy_evaluator.evaluate(
                    start=start, days=days, underlyings=underlyings, starting_capital=starting_capital,
                    max_drawdown=max_drawdown, strategy_names=strategy_names,
                ).to_dict()
                self._performance_evaluation_cache[key] = (_time.monotonic(), result)
            except Exception as exc:
                note_swallowed("runtime._cached_strategy_evaluation.background_refresh", exc)
            finally:
                with self._performance_evaluation_lock:
                    self._performance_evaluation_inflight.pop(key, None)

        with self._performance_evaluation_lock:
            thread = self._performance_evaluation_inflight.get(key)
            if thread is None:
                thread = threading.Thread(
                    target=_compute_and_cache, name="perf-eval-refresh", daemon=True,
                )
                self._performance_evaluation_inflight[key] = thread
                thread.start()

        if cached is not None:
            # Stale beats blocking: serve last-known data now, refresh runs
            # in the background for the next call.
            return cached[1]

        # True cold start — nothing cached yet. Give the background sweep a
        # short bounded chance to land a real answer before falling back to
        # an honest "still computing" empty leaderboard. join() (not just
        # waiting on a completion flag) so a fast finish also guarantees the
        # thread's own resources — e.g. any DB connections it touched — are
        # fully released before this call returns, not just "logically done".
        thread.join(timeout=self._PERFORMANCE_EVALUATION_COLD_START_BUDGET_SECONDS)
        fresh = self._performance_evaluation_cache.get(key)
        if fresh is not None:
            return fresh[1]
        return {
            "start": start.isoformat(), "days": days, "underlyings": list(underlyings),
            "leaderboard": [], "best_strategy": None,
            "evaluation_status": "warming_up",
        }

    def performance_summary(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        days = int(payload.get("days", 30))
        underlyings = tuple(payload.get("underlyings") or SCAN_UNDERLYINGS)
        evaluation = self._cached_strategy_evaluation(
            start=date.fromisoformat(str(payload.get("start", "2026-01-01"))),
            days=days,
            underlyings=underlyings,
            starting_capital=float(payload.get("starting_capital", self.settings.initial_capital)),
            max_drawdown=float(payload.get("max_drawdown", self.settings.max_drawdown)),
            strategy_names=tuple(payload["strategy_names"]) if payload.get("strategy_names") else None,
        )
        quality_scores = []
        for row in evaluation["leaderboard"]:
            metrics = row["metrics"]
            score = float(row["score"])
            scaling_eligible = (
                metrics["profit_factor"] >= 1.15
                and metrics["sharpe_like"] >= 0.25
                and metrics["max_drawdown"] <= self.settings.max_drawdown
                and row["rejected_orders"] == 0
            )
            quality_scores.append(
                {
                    "strategy_id": row["strategy_name"],
                    "mode": self.execution_mode.value,
                    "lookback_days": days,
                    "profit_factor": metrics["profit_factor"],
                    "sharpe": metrics["sharpe_like"],
                    "max_drawdown": metrics["max_drawdown"],
                    "win_rate": metrics["win_rate"],
                    "score": score,
                    "scaling_eligible": scaling_eligible,
                }
            )

        oms_events = self.oms.recent_events(500)
        submitted = [event for event in oms_events if event["event_type"] == "broker_submitted"]
        fills = [event for event in oms_events if event["event_type"] == "broker_filled"]
        rejects = [event for event in oms_events if event["event_type"] in {"broker_rejected", "compliance_rejected", "capital_check_failed"}]
        return {
            "mode": self.execution_mode.value,
            "lookback_days": days,
            "best_strategy": evaluation["best_strategy"],
            "strategy_quality_scores": quality_scores,
            "execution_quality": {
                "submitted_orders": len(submitted),
                "filled_orders": len(fills),
                "rejected_orders": len(rejects),
                "rejection_rate": len(rejects) / max(1, len(submitted) + len(rejects)),
                "oms_event_count": self.oms.event_count(),
            },
            "goal": self.goal_state({}),
            "policy": {
                "scaling_rule": "Scale only when strategy and execution quality are stable; target gap never overrides risk.",
            },
        }

    # ------------------------------------------------------------------
    # Goal governance
    # ------------------------------------------------------------------

    def goal_state(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        from datetime import date as _date
        as_of_raw = payload.get("as_of")
        as_of = _date.fromisoformat(as_of_raw) if as_of_raw else None
        snapshot = self.portfolio.mark_to_market(datetime.now(timezone.utc), {})
        state = self.goal_governance.evaluate(
            current_equity=float(payload.get("current_equity", snapshot.equity)),
            drawdown=float(payload.get("drawdown", snapshot.drawdown)),
            as_of=as_of,
        )
        return asdict(state)

    # ------------------------------------------------------------------
    # Position reconciliation
    # ------------------------------------------------------------------

    def reconcile_positions(self, broker_positions: dict[str, int]) -> dict:
        results = self.reconciliation.reconcile(broker_positions)
        return {
            "count": len(results),
            "has_drift": any(r.drift != 0 for r in results),
            "results": [
                {
                    "symbol": r.symbol,
                    "local_qty": r.local_qty,
                    "broker_qty": r.broker_qty,
                    "drift": r.drift,
                    "action_taken": r.action_taken,
                }
                for r in results
            ],
        }

    # ------------------------------------------------------------------
    # Phase 7: High-end quantum / AI multi-agent signal scan
    # ------------------------------------------------------------------

    def high_end_signal_scan(self, payload: dict) -> dict:
        """Run the canonical baseline-first advisory decision cycle."""
        return self._decision_orchestrator.run_high_end_scan(payload).high_end_payload

    # ------------------------------------------------------------------
    # Phase 1: Trace API helpers
    # ------------------------------------------------------------------

    def get_trace(self, trace_id: str) -> dict | None:
        return self._trace_replay_service.get_trace(trace_id)

    def list_traces(self, max_traces: int = 50) -> dict:
        return self._trace_replay_service.list_traces(max_traces)

    def trace_replay(self, trace_id: str) -> dict | None:
        return self._trace_replay_service.trace_replay(trace_id)


    # ------------------------------------------------------------------
    # Phase 2: AI Council API helpers
    # ------------------------------------------------------------------

    def ai_council_status(self) -> dict:
        if self._llm_gateway is None:
            return {
                "enabled": self.settings.enable_ai_council,
                "gateway_runtime": self.settings.local_llm_runtime,
                "primary_model": self.settings.local_llm_primary_model,
                "gateway_available": False,
                "fallback_active": True,
                "gateway_note": "AI Council is disabled; manual previews use the deterministic stub gateway.",
                "models": {
                    "primary": self.settings.local_llm_primary_model,
                    "coordinator": self.settings.local_llm_coordinator_model,
                    "fast": self.settings.local_llm_fast_model,
                    "secondary": self.settings.local_llm_secondary_model,
                },
                "rag": {"enabled": False},
            }
        gw = self._llm_gateway.status()
        return {
            "enabled": self.settings.enable_ai_council,
            "gateway_runtime": self.settings.local_llm_runtime,
            "primary_model": self.settings.local_llm_primary_model,
            "gateway_available": gw["available"],
            "fallback_active": gw["fallback_active"],
            "gateway_note": gw["note"],
            "models": gw["models"],
            "rag": gw.get("rag", {"enabled": False}),
        }

    def label_factory_status(self) -> dict:
        """Return OutcomeFactory statistics for dashboard/monitoring."""
        return {
            "label_count": self._outcome_factory.count(),
            "pending_symbols": self._outcome_factory.pending_symbols(),
            "barrier_distribution": self._outcome_factory.barrier_distribution(),
            "bucket_distribution": self._outcome_factory.bucket_distribution(),
            "average_meta_score": round(self._outcome_factory.average_meta_score(), 4),
            "slippage_surprise_mean": round(self._outcome_factory.slippage_surprise_mean(), 6),
            "recent_labels": self._outcome_factory.recent_labels(n=10),
            "durable_journal": self.paper_learning_journal.summary(limit=10),
        }

    def paper_learning_journal_status(self, limit: int = 50, trace_id: str | None = None) -> dict:
        """Return durable paper/shadow fill, slippage, label, and learning records."""
        return self.paper_learning_journal.summary(limit=limit, trace_id=trace_id)

    def live_canary_readiness_payload(self) -> dict:
        return self._policy_service.live_canary_readiness_payload()

    def streaming_bus_status(self) -> dict:
        """Return TypedTopicBus topic counts and status."""
        return self.typed_bus.topic_status()

    def vector_memory_status(self) -> dict:
        """RAG memory / Qdrant persistence status for GET /vector-memory/status.
        None when the AI council is disabled entirely (ENABLE_AI_COUNCIL=false),
        not an error — mirrors ai_capabilities.py's "degraded" framing rather
        than raising for an intentionally-off feature."""
        if self._vector_store is None:
            return {"enabled": False}
        status = self._vector_store.qdrant_status()
        status["enabled"] = True
        status["categories"] = self._vector_store.all_categories()
        return status

    def ai_council_preview(self, payload: dict) -> dict:
        symbols = payload.get("symbols", ["NIFTY"])
        regime = payload.get("regime", "unknown")

    def ai_council_preview(self, payload: dict) -> dict:
        symbols = payload.get("symbols", ["NIFTY"])
        regime = payload.get("regime", "unknown")
        trace_id = new_trace_id("preview")
        ctx = AgentInputContext(
            trace_id=trace_id,
            symbols=list(symbols),
            execution_mode=self.execution_mode.value,
            market_regime=regime,
        )
        council = self._agent_council
        if council is None:
            gateway = LocalModelGateway(runtime="stub")
            council = AgentCouncilSupervisor(gateway=gateway, trace_store=self.trace_store)
        decision = council.run(ctx)
        return decision.to_dict()

    # ------------------------------------------------------------------
    # Post-market daily review & tuning advisor
    #
    # Triggered once/day by daily_scheduler.py's "daily_ai_review" job, after
    # daily_pnl_report has already run. Every number fed to the model below is
    # already-computed, real data (today's trades, the latest equity snapshot,
    # ReflectionEngine's per-agent accuracy) — never anything the model itself
    # estimates. The model may only *propose* tuning changes: every suggestion
    # is stored with status="pending" and nothing here ever writes to .env or
    # restarts anything. Applying one is the same manual .env-edit + rebuild
    # workflow used for every other config value in this repo — approval just
    # records intent, matching the CLAUDE.md rule that config.py/.env stay
    # human-gated.
    # ------------------------------------------------------------------

    # The env-documented "Trade-gate tuning" knobs (docker-compose.yml's
    # trading-api environment block) that are safe to propose changes to —
    # deliberately excludes anything risk/execution/broker/credential-related.
    _TUNABLE_PARAMETERS = (
        "CREW_HOLD_BAND", "PROFIT_GUARD_SHARPE_MIN", "PROFIT_GUARD_EV_MIN",
        "PROFIT_GUARD_KELLY_MIN", "FUSION_PROCEED_THRESHOLD", "NEURAL_UNCERTAINTY_VETO",
    )

    def run_daily_ai_review(self) -> dict:
        """Review today's real PAPER session and propose 0-N tuning suggestions.

        Returns the persisted review + suggestions so the scheduler's job log
        shows exactly what was proposed.
        """
        today = date.today()
        today_start = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
        exec_mode = self.execution_mode.value

        today_trades = self.db.trades(since=today_start, execution_mode=exec_mode, limit=2000)
        snapshot = self.db.latest_snapshot(execution_mode=exec_mode)
        pnl_history = self.db.daily_pnl_history(limit=7)
        reflection_stats = self.master_orchestrator._reflection_engine.stats()
        current_params = {p: os.getenv(p, "") for p in self._TUNABLE_PARAMETERS}

        # Explicit sentinel so the dashboard can tell a real AI debrief from a
        # no-model fallback (2026-10-13 audit #3). The stray "test"/"test" rows
        # seen in the DB were test-fixture writes, not this path — but a plain
        # fallback sentence could still be mistaken for a genuine review, so the
        # degraded case is now labelled unambiguously.
        model_id = None
        summary_text = (
            f"[no local model — advisory review unavailable] {len(today_trades)} "
            f"trade(s) today; configure LOCAL_LLM_* to enable the AI debrief."
        )
        suggestions: list[dict] = []

        gw = self._llm_gateway
        if gw is not None:
            prompt = (
                f"Today's PAPER session ({today.isoformat()}): {len(today_trades)} trades, "
                f"equity={snapshot.get('equity') if snapshot else 'n/a'}, "
                f"realized_pnl={snapshot.get('realized_pnl') if snapshot else 'n/a'}. "
                f"Last 7 days' daily P&L: {pnl_history}. "
                f"Per-agent accuracy/weights from the reflection engine: {reflection_stats.get('agent_accuracy')}. "
                f"Current tunable parameters: {current_params}. "
                "Respond in strict JSON with keys: summary (2-3 sentence plain-English "
                "debrief of the session), suggestions (list of objects, each with "
                "parameter [must be one of the current tunable parameter names given "
                "above], current_value, proposed_value, rationale, confidence "
                "0.0-1.0 — return an empty list if nothing in today's data supports "
                "a change; do not suggest changes without a concrete reason drawn "
                "from the numbers above)."
            )
            try:
                resp = gw.generate(
                    gw.coordinator_model,
                    "You are a trading-operations reviewer. You may only propose "
                    "parameter tuning suggestions for a human to approve — you "
                    "cannot change configuration or place trades.",
                    prompt,
                    # This is a once/day scheduled call, not per-cycle-budget
                    # constrained like the AI council — 60s gives headroom over
                    # the 27s measured for a real (non-empty) debrief without
                    # touching the shared LOCAL_LLM_TIMEOUT_SECONDS the council's
                    # per-agent budget is deliberately built around.
                    timeout=60,
                )
                if resp.get("failure_mode") is None:
                    model_id = resp.get("model_id")
                    summary_text = resp.get("summary") or resp.get("reasoning") or summary_text
                    raw_suggestions = resp.get("suggestions")
                    if isinstance(raw_suggestions, list):
                        suggestions = [s for s in raw_suggestions if isinstance(s, dict)]
            except Exception as exc:
                note_swallowed("run_daily_ai_review.llm", exc)

        try:
            self.db.save_daily_ai_review(review_date=today, summary_text=summary_text, model_id=model_id)
        except Exception as exc:
            note_swallowed("run_daily_ai_review.save_review", exc)

        saved_suggestions: list[dict] = []
        for s in suggestions:
            parameter = str(s.get("parameter", ""))
            if parameter not in self._TUNABLE_PARAMETERS:
                continue  # never persist a suggestion for a parameter outside the allowed list
            try:
                sid = self.db.save_tuning_suggestion(
                    review_date=today,
                    parameter=parameter,
                    current_value=str(s.get("current_value", current_params.get(parameter, ""))),
                    proposed_value=str(s.get("proposed_value", "")),
                    rationale=str(s.get("rationale", "")),
                    confidence=float(s.get("confidence", 0.0) or 0.0),
                    model_id=model_id,
                )
                saved_suggestions.append({"id": sid, "parameter": parameter, **s})
            except Exception as exc:
                note_swallowed("run_daily_ai_review.save_suggestion", exc)

        return {
            "review_date": today.isoformat(),
            "summary": summary_text,
            "model_id": model_id,
            "suggestions": saved_suggestions,
        }

    def daily_ai_review(self, review_date: date | None = None) -> dict | None:
        return self.db.get_daily_ai_review(review_date or date.today())

    def tuning_suggestions(self, status: str | None = None, limit: int = 50) -> list[dict]:
        return self.db.tuning_suggestions(status=status, limit=limit)

    def set_tuning_suggestion_status(self, suggestion_id: int, status: str) -> bool:
        if status not in ("approved", "rejected"):
            raise ValueError(f"invalid status: {status!r}")
        return self.db.update_tuning_suggestion_status(suggestion_id, status)

    # ------------------------------------------------------------------
    # Strategy/edge research assistant — idea generation only.
    #
    # The model may only ever *propose* a hypothesis; it is never treated as
    # validation. Nothing here auto-runs a backtest — a human picks a
    # promising hypothesis and manually runs it through the same walk-forward
    # workflow every other strategy in this repo has gone through (see
    # scripts/train_return_forecaster.py and daily_scheduler.py's
    # model_retrain job), then records the real verdict via
    # mark_hypothesis_tested. This is the one place in this feature set where
    # blurring "advisory" into "the edge source" is a real risk — see
    # CLAUDE.md's honesty-discipline section — so the line is enforced here,
    # not left to caller discipline.
    # ------------------------------------------------------------------

    # What's already been tried and rejected, so the model doesn't keep
    # re-proposing dead ends. Mirrors CLAUDE.md's own summary; update this
    # list as new rejections land rather than querying model_runs live, since
    # the set of *strategy* rejections (vs. per-horizon model retrain runs)
    # isn't itself structured data anywhere yet.
    _KNOWN_REJECTED_STRATEGIES = (
        "daily-bar TA features for directional return prediction (AUC ~0.50 on 2500 days)",
        "12-1 month momentum on Angel One's full ~5.5y history",
        "various classic factor/mean-reversion/momentum strategies tested individually "
        "across NSE/BSE/MCX — see recent commit history for the full list",
    )

    def generate_strategy_hypotheses(self) -> dict:
        """Ask the local model for 1-3 new, concrete, testable strategy ideas.

        Stored as status='proposed' — never auto-validated. See class docstring
        above for why that boundary is enforced here rather than by convention.
        """
        gw = self._llm_gateway
        if gw is None:
            return {"hypotheses": [], "note": "AI council disabled — no local model available."}

        prompt = (
            f"Already tried and rejected (do not re-propose these): "
            f"{'; '.join(self._KNOWN_REJECTED_STRATEGIES)}. "
            "Propose 1-3 new, concrete, testable strategy hypotheses for Indian "
            "equity/derivatives markets (NSE/BSE/MCX) that have NOT been tried yet. "
            "Respond in strict JSON with key hypotheses: a list of objects, each "
            "with title (short), thesis (2-4 sentences explaining the proposed "
            "edge and why it might exist), suggested_universe (which symbols/asset "
            "class), suggested_features (what data/indicators a backtest would need)."
        )
        try:
            resp = gw.generate(
                gw.primary_model,
                "You are a quantitative research assistant. You propose testable "
                "hypotheses only — you never claim a hypothesis is validated, and "
                "you cannot run backtests or change what the trading system does.",
                prompt,
                # Manually-triggered, occasional call — a human is waiting on it,
                # not a per-cycle budget. Confirmed 2026-07-28: two consecutive
                # real attempts at the default 30s both timed out on this
                # multi-hypothesis prompt (longer output than the daily review's);
                # after raising the timeout, qwen3.6-35b-a3b (a "thinking" model)
                # then hit finish_reason="length" with empty content — it spent
                # the whole default 2048 max_tokens on reasoning_content before
                # ever emitting the final answer. Both budgets had to grow.
                timeout=90,
                max_tokens=4096,
            )
        except Exception as exc:
            note_swallowed("generate_strategy_hypotheses.llm", exc)
            return {"hypotheses": [], "note": "local model call failed"}

        if resp.get("failure_mode") is not None:
            return {"hypotheses": [], "note": f"local model unavailable: {resp['failure_mode']}"}

        raw = resp.get("hypotheses")
        if not isinstance(raw, list):
            return {"hypotheses": [], "note": "model did not return a hypotheses list"}

        saved = []
        for h in raw:
            if not isinstance(h, dict) or not h.get("title"):
                continue
            try:
                hid = self.db.save_strategy_hypothesis(
                    title=str(h["title"]),
                    thesis_text=str(h.get("thesis", "")),
                    suggested_universe=str(h.get("suggested_universe", "")),
                    suggested_features=str(h.get("suggested_features", "")),
                    model_id=resp.get("model_id"),
                )
                saved.append({"id": hid, **h})
            except Exception as exc:
                note_swallowed("generate_strategy_hypotheses.save", exc)
        return {"hypotheses": saved}

    def strategy_hypotheses(self, status: str | None = None, limit: int = 50) -> list[dict]:
        return self.db.strategy_hypotheses(status=status, limit=limit)

    def mark_hypothesis_tested(self, hypothesis_id: int, validation_run_id: str, validation_verdict: str) -> bool:
        return self.db.mark_hypothesis_tested(hypothesis_id, validation_run_id, validation_verdict)

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Phase 6: Goal governor API helpers
    # ------------------------------------------------------------------

    def goal_governor_status(self) -> dict:
        return {
            "enabled": self.settings.enable_goal_governor,
            **self._goal_governor.status(),
        }

    # ------------------------------------------------------------------
    # Phase 5: MARL advisory helpers
    # ------------------------------------------------------------------

    def marl_status(self) -> dict:
        records = self._policy_registry.list_all()
        active = [r for r in records if r["status"] in {"shadow", "paper", "live_canary", "live_approved"}]
        return {
            "enabled": self.settings.enable_marl_lab,
            "policy_count": len(records),
            "active_policy_count": len(active),
            "policies": records,
            "note": "MARL policies are advisory-only. Live order submission requires live_approved status + ExecutionScheduler.",
        }

    def marl_advisory_preview(self, payload: dict) -> dict:
        from trading_platform.rl.env import EnvObservation
        portfolio_pnl = float(payload.get("portfolio_pnl", 0.0))
        open_positions = int(payload.get("open_positions", 0))
        drawdown = float(payload.get("drawdown", 0.0))
        obs = EnvObservation(
            features=[drawdown, portfolio_pnl / max(self.settings.initial_capital, 1.0)],
            portfolio_pnl=portfolio_pnl,
            open_positions=open_positions,
            volatility=float(payload.get("volatility", 0.0)),
            liquidity=float(payload.get("liquidity", 1.0)),
            step=0,
        )
        action_labels = {0: "NOOP", 1: "PROPOSE_ENTRY", 2: "PROPOSE_EXIT", 3: "PROPOSE_HEDGE", 4: "SIZE_UP", 5: "SIZE_DOWN"}
        votes = []
        for rec in self._policy_registry._records.values():
            policy = self._policy_registry.get(rec.policy_id)
            if policy is None:
                continue
            action = policy.act(obs)
            votes.append({
                "policy_id": rec.policy_id,
                "role": rec.role,
                "status": rec.status,
                "action": action,
                "action_label": action_labels.get(action, "UNKNOWN"),
            })
        if votes:
            from collections import Counter
            vote_counts = Counter(v["action"] for v in votes)
            majority_action, majority_count = vote_counts.most_common(1)[0]
            majority = {"action": majority_action, "action_label": action_labels.get(majority_action, "UNKNOWN"), "confidence": majority_count / len(votes)}
        else:
            majority = {"action": 0, "action_label": "NOOP", "confidence": 1.0}
        return {"advisory_only": True, "majority": majority, "votes": votes}

    # ------------------------------------------------------------------
    # Phase 9: Policy management helpers
    # ------------------------------------------------------------------

    def list_policies(self) -> dict:
        return self._policy_service.list_policies()

    def promote_policy(self, payload: dict) -> dict:
        return self._policy_service.promote_policy(payload)

    def rollback_policy(self, payload: dict) -> dict:
        return self._policy_service.rollback_policy(payload)

    def neural_status(self) -> dict:
        return {
            "enabled": self.settings.enable_neural_lab,
            "models": {
                "forecaster": "baseline_ma",
                "volatility": "garch_1_1",
                "tail_risk": "quantile_baseline",
                "correlation": "rolling_corr_30",
            },
        }

    def neural_predict_preview(self, payload: dict) -> dict:
        symbols = payload.get("symbols", ["NIFTY"])
        trace_id = new_trace_id("npreview")
        service = self._neural_service
        if service is None:
            service = NeuralPredictionService(trace_store=self.trace_store)
        bundle = service.predict(trace_id, symbols, {})
        return bundle.to_dict()

    def reload_neural_models(self) -> dict:
        """Re-read forecaster artifacts from disk and, if validated, promote
        them through NeuralPredictionService's own version/warm-standby path.

        Found in the 2026-09-13 audit (Section 21A): NeuralPredictionService
        only ever loaded return_forecaster / intraday_forecaster once, at
        __init__ time — scripts/daily_scheduler.py's nightly model_retrain /
        intraday_retrain jobs wrote validated artifacts to disk but had no
        way to get the running process to pick them up short of a full
        container restart. This closes that loop: the scheduler calls
        POST /neural/reload-models right after a successful save.

        Found in the follow-up Section 21I audit (2026-09-14):
        NeuralPredictionService.promote_to_champion()/ModelVersionRecord/
        WarmStandbyCache already existed but only recognised
        tft/ma/garch/tail_risk/corr_graph — none of which go through a real
        train-then-load cycle — while the two forecasters that actually do
        were never wired into promotion or rollback at all. Rather than
        rebuild the whole service (which discarded that history and
        disturbed unrelated models on every call), this now reloads each
        forecaster individually through reload_forecaster_from_disk(),
        which only promotes when the artifact on disk actually validated —
        a rejected/absent artifact leaves the current champion untouched.
        """
        if not self.settings.enable_neural_lab:
            return {"reloaded": False, "reason": "enable_neural_lab is False"}

        service = self._neural_service
        if service is None:
            service = NeuralPredictionService(trace_store=self.trace_store, model_dir=self._model_dir)
            self._neural_service = service

        promotions = {}
        for model_name in ("gbm_forecaster", "intraday_forecaster"):
            record = service.reload_forecaster_from_disk(model_name, self._model_dir)
            promotions[model_name] = record.to_dict() if record else None

        status = {
            "return_forecaster_available": service._gbm_forecaster.is_available(),
            "intraday_forecaster_available": service._intraday_forecaster.is_available(),
        }
        logger.info("reload_neural_models: promotions=%s status=%s", promotions, status)
        return {"reloaded": True, "promotions": promotions, "status": status}

    def meta_labeler_status(self) -> dict:
        """Return champion/challenger summary for monitoring and policy UI."""
        return self._meta_labeler.summary()

    def daily_learning_report(self, as_of: date | None = None) -> dict:
        """Aggregate today's learning-pipeline state (implementation prompt
        Section 21J: "Produce a daily learning report ... expose through
        authenticated API/dashboard views").

        Everything below is read from data this process already durably
        records — nothing here trains or promotes anything. Per this
        project's honesty discipline (see CLAUDE.md), each J-bullet is
        marked covered/partial/not_built rather than papered over: several
        of J's asks (shadow/offline comparison, drift detection, per-rupee
        cost attribution, forecast-calibration-on-maturity) have no real
        implementation yet (see Section 21A/D audit notes in
        audit_results/2026-09-13/IMPLEMENTATION_STATUS.md) and reporting
        them as "covered" with fabricated content would be exactly the kind
        of fake intelligence this project exists to avoid.
        """
        session_date = as_of or now_ist().date()

        def _run_at_ist_date(run_at: Any) -> date | None:
            # run_at is persisted as a UTC ISO timestamp (save_model_run());
            # comparing its raw date substring against an IST session_date is
            # wrong for roughly 5.5 hours a day (IST is UTC+5:30, so IST's
            # calendar date rolls over to "tomorrow" while UTC's is still
            # "today") — found while exercising this method for real during
            # the 2026-09-14 audit session. No *scheduled* job can ever
            # actually straddle that window (earliest is 08:55 IST = 03:25
            # UTC, latest 23:25 IST = 17:55 UTC), but this must still use
            # to_ist() like the rest of the codebase, not a string slice.
            try:
                return to_ist(datetime.fromisoformat(str(run_at))).date()
            except (ValueError, TypeError):
                return None

        model_runs = self.db.recent_model_runs(limit=100)
        todays_model_runs = [
            r for r in model_runs
            if _run_at_ist_date(r.get("run_at")) == session_date
        ]

        pnl_rows = self.db.daily_pnl_history(limit=1)
        todays_pnl = pnl_rows[-1] if pnl_rows and str(pnl_rows[-1].get("trade_date")) == session_date.isoformat() else None

        outcome_stats = {
            "matured_labels": self._outcome_factory.count(),
            "pending_symbols": self._outcome_factory.pending_symbols(),
            "barrier_distribution": self._outcome_factory.barrier_distribution(),
            "forward_bucket_distribution": self._outcome_factory.bucket_distribution(),
            "average_meta_label_score": round(self._outcome_factory.average_meta_score(), 4),
        }

        reflection_stats = self.master_orchestrator._reflection_engine.stats()
        neural = self.neural_status()
        neural["forecasters_available"] = {
            "return_forecaster": bool(
                self._neural_service and self._neural_service._gbm_forecaster.is_available()
            ),
            "intraday_forecaster": bool(
                self._neural_service and self._neural_service._intraday_forecaster.is_available()
            ),
        }

        try:
            promotions = self._strategy_promotion_service.list_promotions()
        except Exception as exc:
            note_swallowed("daily_learning_report.promotions", exc)
            promotions = []

        try:
            all_learning_runs = self.db.recent_learning_runs(limit=100)
            todays_learning_runs = [
                r for r in all_learning_runs
                if _run_at_ist_date(r.get("created_at")) == session_date
            ]
        except Exception as exc:
            note_swallowed("daily_learning_report.learning_runs", exc)
            todays_learning_runs = []

        return {
            "session_date": session_date.isoformat(),
            "is_trading_day": is_trading_day(session_date),
            "generated_at": now_ist().isoformat(),
            "data_quality": {
                "swallowed_errors_total": swallowed_error_count(),
                "swallowed_errors_by_component": swallowed_errors_by_component(),
                "spec_coverage": "partial — exchange reconciliation status and per-job "
                                  "data cutoffs are not yet tracked as distinct fields "
                                  "(Section 21C, not built)",
            },
            "pnl": {
                "todays_row": todays_pnl,
                "spec_coverage": "partial — net P&L/trades/equity only; no gross-vs-cost "
                                  "or per-strategy attribution yet (Section 9, not built)",
            },
            "labels": {
                **outcome_stats,
                "spec_coverage": "covered for realized trade outcomes (triple-barrier, "
                                  "forward bucket, meta-label score, pending symbols never "
                                  "manufacture a label — Section 21D). Horizon-based forecast "
                                  "label maturation (e.g. scoring a 5-day-ahead prediction "
                                  "only after 5 sessions elapse) has no live implementation "
                                  "yet — not_built.",
            },
            "model_retrains_today": {
                "runs": todays_model_runs,
                "spec_coverage": "covered — every nightly model_retrain/intraday_retrain "
                                  "verdict (accepted/rejected, AUC, horizon) is durably "
                                  "recorded via save_model_run and now readable here; no "
                                  "recorded compute-duration field yet (minor gap)",
            },
            "learning_runs": {
                "runs": todays_learning_runs,
                "spec_coverage": "partial (Section 21B) — model_retrain/intraday_retrain now "
                                  "claim a durable, lease-protected run record per (job, IST "
                                  "session date) before doing any work, so a scheduler restart "
                                  "mid-day cannot re-trigger the same day's run, and progress "
                                  "through DATASET_READY -> EVALUATED -> TRAINED_OR_SKIPPED / "
                                  "CANDIDATE_VALIDATED / SHADOW_OR_PAPER_ELIGIBLE (or a failure "
                                  "state) is recorded. The full exchange-session lifecycle "
                                  "(SESSION_ACTIVE -> SESSION_CLOSED -> RECONCILED) and other "
                                  "jobs besides these two are not yet tracked this way.",
            },
            "agent_learning": {
                **reflection_stats,
                "meta_labeler": self._meta_labeler.summary(),
                "spec_coverage": "covered for agent voting weights (bounded EMA, "
                                  "persisted, restored at startup) and champion/challenger "
                                  "scoring. Prompt/config experiment versioning and any LLM "
                                  "weight fine-tuning (Section 21G) are not implemented — "
                                  "the platform does not fine-tune local LLMs.",
            },
            "neural_models": neural,
            "strategy_promotions": promotions,
            "next_session": {
                "note": "No neural forecaster artifact is currently promoted (none has "
                        "ever earned walk-forward acceptance); serving falls back to the "
                        "documented MA baseline / short_vol's own validated logic. "
                        "Strategy-level promotion state is in strategy_promotions above. "
                        "A dedicated immutable versioned-bundle registry with checksum/"
                        "rollback (Section 21I) does not exist yet.",
            },
        }

    def learning_runs(self, job_name: str | None = None, limit: int = 50) -> dict:
        """Recent durable learning-run records (Section 21B) — one row per
        (job, IST trading session date), showing what state each nightly
        retrain reached and why, across as many days as `limit` covers
        (unlike daily_learning_report(), which only shows one day)."""
        runs = self.db.recent_learning_runs(job_name=job_name, limit=limit)
        return {"count": len(runs), "runs": runs}
