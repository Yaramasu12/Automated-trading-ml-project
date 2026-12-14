// ─── AI Council ───────────────────────────────────────────────────────────────

export interface AgentVote {
  agent_name?: string
  agent?: string
  action: string
  confidence: number
  reasoning: string
}

export interface RiskCritique {
  veto?: boolean
  risk_score?: number
  concerns?: string[]
  [key: string]: unknown
}

export interface PortfolioProposal {
  max_heat?: number
  [key: string]: unknown
}

export interface ExecutionAdvice {
  preferred_order_type?: string
  [key: string]: unknown
}

export interface AICouncilDecision {
  trace_id: string
  action: string
  confidence: number
  consensus_score: number
  votes: AgentVote[]
  debate_triggered?: boolean
  risk_vetoed?: boolean
  timestamp?: string
  ts?: string
  strategy_proposals?: StrategyProposal[]
  risk_critique?: RiskCritique | null
  portfolio_proposal?: PortfolioProposal | null
  execution_advice?: ExecutionAdvice | null
  debate_summary?: string | null
  model_ids_used?: string[]
  evidence_ids?: string[]
  [key: string]: unknown
}

export interface StrategyProposal {
  strategy_name: string
  side: string
  confidence: number
  reasoning?: string
  agent_name?: string
  symbol?: string
  [key: string]: unknown
}

export interface AICouncilStatus {
  enabled: boolean
  gateway_available: boolean
  gateway_runtime: string
  fallback_active: boolean
  primary_model?: string
  models?: Record<string, string>
  [key: string]: unknown
}

// ─── Neural Lab ───────────────────────────────────────────────────────────────

export interface ForecastPrediction {
  symbol: string
  direction_probability: number
  expected_return: number
  model_uncertainty: number
  model_id?: string
}

export interface CorrelationRisk {
  max_pairwise_correlation: number
  contagion_risk_score: number
  model_id: string
  symbols: string[]
  [key: string]: unknown
}

export interface TailRisk {
  symbol?: string
  risk_label?: string
  severity?: number
  extreme_move_probability?: number
  expected_max_drawdown?: number
  [key: string]: unknown
}

export interface NeuralBundle {
  should_trade?: boolean
  overall_uncertainty: number
  forecasts: ForecastPrediction[]
  trace_id?: string
  model_versions?: Record<string, string>
  tail_risks?: TailRisk[]
  correlation_risk?: CorrelationRisk
  [key: string]: unknown
}

export interface NeuralStatus {
  enabled: boolean
  models?: Record<string, string>
  [key: string]: unknown
}

// ─── MARL ─────────────────────────────────────────────────────────────────────

export interface MarlAdvisoryResult {
  action: string
  confidence: number
  reasoning?: string
  majority?: { action_label?: string; confidence?: number; [key: string]: unknown }
  majority_action_label?: string
  majority_confidence?: number
  [key: string]: unknown
}

// ─── Goal Governor ────────────────────────────────────────────────────────────

export interface GoalGovernorStatus {
  enabled: boolean
  target_probability: number
  recommendation: string
  yearly_target?: number
  realized_pnl?: number
  current_equity?: number
  required_daily_run_rate?: number
  actual_daily_run_rate?: number
  days_elapsed?: number
  drawdown_budget_remaining?: number
  on_track?: boolean
  [key: string]: unknown
}

// ─── High-End Scan ────────────────────────────────────────────────────────────

export interface HighEndScanResult {
  trace_id: string
  ensemble?: { action: string; confidence: number }
  ensemble_action?: string
  ensemble_confidence?: number
  risk_vetoed?: boolean
  elapsed_ms?: number
  ai_council?: Record<string, unknown>
  neural?: Record<string, unknown>
  quantum?: Record<string, unknown>
}

// ─── Runtime / State ──────────────────────────────────────────────────────────

export type ExecMode = 'BACKTEST' | 'PAPER' | 'SHADOW_LIVE' | 'LIVE' | 'LIVE_MANUAL_APPROVAL' | 'LIVE_AUTO_LIMITED'

export interface RuntimeState {
  execution_mode: ExecMode
  live_armed: boolean
  kill_switch_active: boolean
  broker: string
  angel_one_configured: boolean
  live_order_confirmation_ready: boolean
}

export interface RiskLimits {
  max_drawdown: number
  max_daily_loss: number
  max_position_pct: number
  max_margin_utilization: number
  max_orders_per_day: number
  max_order_to_trade_ratio: number
  block_naked_option_selling: boolean
}

export interface HealthResponse {
  status: string
  state: RuntimeState
  risk_limits: RiskLimits
  operational_status: string
  scheduler?: Record<string, unknown>
  event_bus?: EventBusSummary
  manual_approval?: ManualApprovalStatus
  broker_capabilities?: BrokerCapabilityStatus
  timestamp: string
}

export interface ManualApprovalRequest {
  request_id: string
  state: string
  created_at: string
  expires_at: string
  reviewed_at: string | null
  reviewer_note: string
  symbol: string
  side: string
  quantity: number
  strategy_name: string
}

export interface ManualApprovalStatus {
  pending_count: number
  approval_threshold_notional: number
  pending: ManualApprovalRequest[]
}

export interface EventBusSummary {
  event_count: number
  streams: Record<string, number>
  latest_event: { event_name: string; stream: string; published_at: string; payload: unknown } | null
  backend: string
}

export interface BrokerCapabilityStatus {
  active_broker: string
  active_capabilities: Record<string, unknown>
  brokers: Array<Record<string, unknown>>
}

// ─── Monitoring ───────────────────────────────────────────────────────────────

export interface MonitoringMetrics {
  status: 'HEALTHY' | 'DEGRADED' | 'HALTED'
  started_at: string
  uptime_seconds: number
  execution_mode: string
  live_armed: boolean
  kill_switch_active: boolean
  stale_market_data: boolean
  total_orders: number
  filled_orders: number
  rejected_orders: number
  rejection_rate: number
  average_latency_ms: number
  max_latency_ms: number
  event_count: number
}

// ─── Portfolio ────────────────────────────────────────────────────────────────

export interface PortfolioSnapshot {
  cash: number
  equity: number
  realized_pnl: number
  unrealized_pnl: number
  drawdown: number
  peak_equity: number
}

export interface TargetProgress {
  equity_change?: number
  annual_target: number
  start_capital: number
  current_equity: number
  realized_pnl: number
  elapsed_days: number
  required_run_rate: number
  current_gap: number
  allocation_bias: string
  max_scaling_multiplier: number
}

// ─── Signals / Strategies ─────────────────────────────────────────────────────

export interface Candidate {
  underlying: string
  strategy_name: string
  instrument: { symbol: string; segment: string; type: string }
  signal: { side: string; confidence: number; price: number; reason: string } | null
  quantity: number
  risk_decision: { approved: boolean; reason: string; risk_score: number } | null
  reason: string
}

export interface SignalScanResult {
  mode: string
  approved_candidates: number
  rejected_candidates: number
  submitted_orders: number
  scans: Array<{
    underlying: string
    regime: string
    volatility_forecast: { model_name: string; annualized_volatility: number; daily_volatility: number }
    selected_strategies: string[]
    candidates: Candidate[]
  }>
  // Present only on a POST /shadow/run response, never a real scan — used
  // to render it distinctly (Section 19: never let a demo/backtest result
  // be mistaken for a live scan). shadow_run submits and fills real PAPER
  // orders against an isolated scratch ledger over a fixed historical demo
  // window (2026-01-01 by default), not "the last `days` days" the way a
  // real scan reads its own `days` parameter.
  is_shadow?: boolean
  shadow_window?: { start: string; days: number; used_live_history: boolean }
  filled_orders?: number
  rejected_orders?: number
}

export interface StrategyScore {
  strategy_name: string
  family: string
  score: number
  rank: number
  trade_count: number
  approved_orders: number
  rejected_orders: number
  metrics: {
    starting_capital: number
    ending_equity: number
    total_pnl: number
    return_pct: number
    max_drawdown: number
    trade_count: number
    win_rate: number
    profit_factor: number
    sharpe_like: number
  }
}

export interface StrategyEvaluationResult {
  start: string
  days: number
  underlyings: string[]
  leaderboard: StrategyScore[]
  best_strategy: string | null
}

// ─── Backtest ─────────────────────────────────────────────────────────────────

export interface BacktestResult {
  config: { starting_capital: number; start: string; days: number; underlyings: string[] }
  metrics: {
    starting_capital: number
    ending_equity: number
    total_pnl: number
    return_pct: number
    max_drawdown: number
    trade_count: number
    win_rate: number
    profit_factor: number
    sharpe_like: number
  }
  orders: number
  selected_strategies: Record<string, string[]>
  // "synthetic" today, always -- this endpoint has no real historical
  // option-chain data source wired in yet. Show this, don't hide it.
  data_source: 'synthetic' | 'historical_cache'
  equity_curve: Array<{ timestamp: string; equity: number }>
  trade_pnls: number[]
  total_charges: number
  fills: Array<{
    symbol: string
    side: string
    quantity: number
    price: number
    charges: number
    timestamp: string
    strategy_name: string
  }>
}

// ─── Walk-Forward ─────────────────────────────────────────────────────────────

export interface WalkForwardResult {
  strategy_name: string
  total_days: number
  window_count: number
  mean_test_sharpe: number
  mean_test_return: number
  degradation_detected: boolean
  windows: Array<{
    window_index: number
    train_start: string
    test_start: string
    train_metrics: { return_pct: number; sharpe_like: number; max_drawdown: number }
    test_metrics: { return_pct: number; sharpe_like: number; max_drawdown: number }
  }>
}

// ─── Models ───────────────────────────────────────────────────────────────────

export interface VolatilityForecast {
  model_name: string
  annualized_volatility: number
  daily_volatility: number
  lower_95: number
  upper_95: number
  sample_size: number
}

export interface ModelCatalogEntry {
  name: string
  family: string
  status: string
  promotion_rule: string
}

// ─── Account ──────────────────────────────────────────────────────────────────

export interface AccountStatus {
  broker: string
  angel_one_configured: boolean
  read_only_available: boolean
  live_orders_possible: boolean
  live_armed: boolean
  kill_switch_active: boolean
}

// ─── Database ─────────────────────────────────────────────────────────────────

export interface DBSummary {
  db_path: string
  total_trades: number
  live_trades: number
  portfolio_snapshots: number
  risk_blocks: number
}

export interface EquityCurvePoint {
  recorded_at: string
  equity: number
  capital_adjusted_equity?: number
  drawdown: number
  // Each row is now self-describing even on an unfiltered /db/equity-curve
  // call (Section 19 audit, 2026-09-16) — a PAPER and a future LIVE
  // session's snapshots must never render as one unbroken, unlabeled line.
  execution_mode?: string
}

export interface DailyPnl {
  trade_date: string
  realized_pnl: number
  session_realized_pnl?: number
  unrealized_pnl: number
  total_trades: number
  winning_trades: number
  ending_equity: number
  capital_adjusted_ending_equity?: number
}

export interface Trade {
  ts?: string
  trade_id: string
  symbol: string
  side: string
  quantity: number
  price: number
  charges: number
  timestamp: string
  strategy_name: string
  execution_mode: string
  // `quantity` is in LOTS and `price` is the per-unit premium/price; the real
  // rupee value is quantity*price*lot_size. The backend sends `value`
  // precomputed (runtime._attach_executed_value) so trade tables reconcile
  // with realised/unrealised P&L. lot_size exposed for display.
  lot_size?: number
  value?: number
}

// ─── Live Feed ────────────────────────────────────────────────────────────────

export interface FeedFreshness {
  market_status: string
  market_open: boolean
  freshest_tick_age_seconds: number | null
  hard_seconds: number | null
  stale: boolean
  as_of: string
}

export interface LiveFeedSnapshot {
  running: boolean
  subscribed_symbols: string[]
  tick_count: number
  freshness?: FeedFreshness
}

// ─── Live Portfolio (from WS) ─────────────────────────────────────────────────

export interface LivePortfolioMetrics {
  cash: number
  equity: number
  unrealized_pnl: number
  realized_pnl: number
  drawdown: number
  peak_equity: number
  open_positions: number
}

export interface LivePosition {
  symbol: string
  quantity: number
  side: string
  average_price: number
  mark_price: number
  unrealized_pnl: number
  realized_pnl: number
  pnl_pct: number
  // `live` collapses the richer signal below to a boolean for older
  // callers — prefer price_source/price_is_stale for display (Section 19:
  // "distinguish model-derived option prices" — 'model' is a Black-Scholes
  // theoretical mark, never a real quote, and reads very differently from
  // a merely-stale 'live'/'sticky' tick).
  live: boolean
  // PriceResolutionService's fallback chain, in preference order:
  // 'live' (real tick) -> 'model' (Black-Scholes theoretical, no live
  // quote) -> 'sticky' (last known live price, now stale) -> 'entry'
  // (no mark at all yet, showing the fill price). See price_service.py.
  price_source?: 'live' | 'model' | 'sticky' | 'entry' | string
  price_is_stale?: boolean
}

export interface LivePortfolioSnapshot {
  count: number
  positions: LivePosition[]
  portfolio: LivePortfolioMetrics
}

// ─── WebSocket message ────────────────────────────────────────────────────────

export interface WsDashboardMessage {
  type: 'snapshot'
  timestamp: string
  heartbeat?: boolean
  authenticated?: boolean
  state: RuntimeState
  monitoring: MonitoringMetrics
  live_feed: LiveFeedSnapshot
  // Auth-gated fields: absent when the connection is unauthenticated.
  db?: DBSummary
  manual_approvals?: number
  event_bus?: EventBusSummary
  portfolio?: LivePortfolioSnapshot
}

// ─── Policies ────────────────────────────────────────────────────────────────

export type PolicyStatus = 'research' | 'shadow' | 'paper' | 'live_canary' | 'live_approved' | 'disabled'

export interface PolicyGate {
  approved: boolean
  reason: string
  [key: string]: unknown
}

export interface PolicyInfo {
  policy_id: string
  name: string
  status: PolicyStatus
  created_at?: string
  promoted_at?: string
  description?: string
  gates?: Record<string, PolicyGate>
  promotion_gate?: PolicyGate
  can_submit_live_orders?: boolean
  [key: string]: unknown
}

// ─── Traces ──────────────────────────────────────────────────────────────────

export interface DecisionTrace {
  trace_id: string
  execution_mode: string
  created_at: string
  symbol_universe: string[]
  quantum_result_id?: string
  order_intent_ids?: string[]
  risk_decisions?: Record<string, unknown>[]
  neural_model_versions?: Record<string, string>
  [key: string]: unknown
}

export interface TraceReplaySummary {
  status?: string
  lifecycle_complete?: boolean
  order_count?: number
  fill_count?: number
  journal_event_count?: number
  slippage_count?: number
  label_count?: number
  learning_update_count?: number
  [key: string]: unknown
}

export interface TraceReplayResponse {
  trace_id: string
  trace?: DecisionTrace
  summary?: TraceReplaySummary
  timeline?: Record<string, unknown>[]
  risk_decisions?: Record<string, unknown>[]
  events?: Record<string, unknown>[]
  [key: string]: unknown
}

export interface ShortVolLeg {
  symbol: string
  strike: number
  option_type: string
  side: string
  is_wing: boolean
  price: number
  quantity: number
  // Section 19 (dashboard truthfulness): distinguishes a real fill/quote
  // price from a Black-Scholes theoretical one — 'market' vs 'theoretical'.
  priced_from?: string
  theoretical?: number
  lot_size?: number
}

export interface ShortVolPreview {
  mode: string
  underlying: string
  spot: number
  vix: number
  realized_vol: number
  vrp: number
  enter: boolean
  reason: string
  lots: number
  net_credit_pts: number
  max_loss_pts: number
  legs: ShortVolLeg[]
  expiry?: string
  dte?: number
  structure?: string
  // Data provenance for the volatility figure actually used to size VRP:
  // a GARCH-style forecast when available, else the trailing-realized
  // fallback named in vol_reference.
  forecast_vol?: number | null
  vol_reference?: string
  // null (not a low number) until options_chain_collector has accumulated
  // MIN_IV_RANK_OBSERVATIONS (20) real EOD snapshots for this underlying —
  // NIFTY borrows India VIX's own long published history instead.
  // iv_rank_lookback_n discloses exactly how many observations back it,
  // so a freshly-active rank (few observations) reads differently from an
  // established one (see derivatives/engine.py's compute_iv_rank).
  iv_rank?: number | null
  iv_percentile?: number | null
  iv_rank_lookback_n?: number
  goal_phase?: string
  goal_scaling_factor?: number
}

// ─── Per-index vol-premium monitor (2026-09-22, reporting only) ───────────────

export interface PremiumMonitorReading {
  index: string
  as_of: string
  spot: number
  atm_iv30_pct: number
  realized_vol20_pct: number | null
  premium_pts: number | null
  trailing_median_60d_pts: number | null
  signal_theta_pts: number | null
  signal: string
}

export interface PremiumMonitorStatus {
  indices: PremiumMonitorReading[]
  note: string
}

// ─── Vector memory / Qdrant persistence (2026-08-29) ──────────────────────────

export interface VectorMemoryStatus {
  enabled: boolean
  connected?: boolean
  collection?: string
  documents_in_memory?: number
  documents_with_embedding?: number
  categories?: string[]
}

// ─── AI council skill eval — confidence vs. real outcome (2026-08-29) ─────────

export interface CouncilSkillEvalBucket {
  n: number
  win_rate: number
  mean_quality: number
}

export interface CouncilSkillEvalJoinedRow {
  trace_id: string
  n_votes: number
  n_real_votes: number
  n_stub_votes: number
  mean_confidence: number
  won: boolean | null
  pnl_pct: number | null
  quality: number | null
}

export interface CouncilSkillEval {
  total_decisions_traced: number
  total_outcomes_traced: number
  joined_count: number
  structural_note: string | null
  real_decision_count: number
  stub_only_count: number
  sample_size_sufficient: boolean
  buckets: Record<string, CouncilSkillEvalBucket> | null
  joined: CouncilSkillEvalJoinedRow[]
}

// ─── Transaction cost analysis ─────────────────────────────────────────────────

export interface TCASummary {
  enabled: boolean
  fills_analyzed: number
  summary: Record<string, unknown> | null
  recent: Record<string, unknown>[]
  reason?: string
  error?: string
}

// ─── Live-trading readiness gates ──────────────────────────────────────────────

export interface ReadinessGate {
  name: string
  passed: boolean
  reason: string
  evidence: Record<string, unknown>
}

export interface LiveReadiness {
  armed_eligible: boolean
  blocking_reasons: string[]
  evaluated_at: string
  gates: ReadinessGate[]
}

// ─── SEBI regulatory compliance checklist ──────────────────────────────────────

export interface RegulatoryComplianceStatus {
  jurisdiction: string
  status: string
  checks: Record<string, boolean>
  violations: string[]
  warnings: string[]
  checked_at: string
  all_mandatory_passed: boolean
}
