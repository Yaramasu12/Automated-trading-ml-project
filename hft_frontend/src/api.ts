import type {
  AccountStatus,
  BacktestResult,
  DBSummary,
  DailyPnl,
  EquityCurvePoint,
  HealthResponse,
  BrokerCapabilityStatus,
  ModelCatalogEntry,
  EventBusSummary,
  ManualApprovalStatus,
  PremiumMonitorStatus,
  RuntimeState,
  ShortVolPreview,
  SignalScanResult,
  StrategyEvaluationResult,
  TargetProgress,
  Trade,
  VolatilityForecast,
  WalkForwardResult,
} from './types'

import { getApiToken, markUnauthenticated } from './auth'

const BASE = import.meta.env.VITE_API_URL ?? '/api'

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  // Primary auth is the signed session cookie, sent automatically by
  // credentials:'include'. A legacy bearer token in localStorage is still
  // honoured when present (API scripts / pre-session setups).
  const token = getApiToken()
  if (token) headers['Authorization'] = `Bearer ${token}`
  const res = await fetch(`${BASE}${path}`, { credentials: 'include', headers, ...init })
  if (res.status === 401) {
    // Session missing/expired — flip the app to the login screen instead of
    // letting every panel surface an opaque "HTTP 401".
    markUnauthenticated()
    throw new Error('Not signed in')
  }
  if (!res.ok) {
    const text = await res.text()
    throw new Error(text || `HTTP ${res.status}`)
  }
  return res.json() as Promise<T>
}

const get = <T>(path: string) => req<T>(path)
const post = <T>(path: string, body?: unknown) =>
  req<T>(path, { method: 'POST', body: body !== undefined ? JSON.stringify(body) : undefined })

// ─── Health & State ───────────────────────────────────────────────────────────
export const getHealth = () => get<HealthResponse>('/health')
export const getMarketCacheStatus = () => get<{
  requests: { shared_budget_configured: boolean; counters: Record<string, number> }
  quotes: Record<string, number>
  history: { backend: string; latest_chain_at?: string }
  chain_coverage: Record<string, { rows: number; expected_contracts?: number }>
}>('/data/market-cache')
export const getState = () => get<{ execution_mode: string; live_armed: boolean; kill_switch_active: boolean }>('/state')
export const setExecutionMode = (mode: string) => post<RuntimeState>('/execution-mode', { mode })
export const armLive = (armed: boolean) => post<RuntimeState>('/live/arm', { armed })
export const setKillSwitch = (active: boolean) => post<RuntimeState>('/kill-switch', { active })

// ─── Instruments ─────────────────────────────────────────────────────────────
export const getDataStatus = () => get<{ instrument_cache_exists: boolean; current_universe_count: number; angel_one_configured: boolean }>('/data/status')
export const refreshInstruments = () => post('/data/instruments/refresh', {})
export const loadCachedInstruments = () => post('/data/instruments/load-cache', {})
export const getUniverse = () => get<Array<Record<string, unknown>>>('/universe')

// ─── Strategies ───────────────────────────────────────────────────────────────
export const getStrategyCatalog = () => get<{ count: number; by_family: Record<string, number>; strategies: unknown[] }>('/strategies/catalog')
export const evaluateStrategies = (payload: Record<string, unknown>) =>
  post<StrategyEvaluationResult>('/strategies/evaluate', payload)

// ─── Signals ─────────────────────────────────────────────────────────────────
export const scanSignals = (payload: Record<string, unknown>) =>
  post<SignalScanResult>('/signals/scan', payload)
export const runShadow = (payload: Record<string, unknown>) =>
  post<SignalScanResult>('/shadow/run', payload)

// ─── Backtest ─────────────────────────────────────────────────────────────────
export const runBacktest = (payload: Record<string, unknown>) =>
  post<BacktestResult>('/backtests/run', payload)
export const runWalkForward = (payload: Record<string, unknown>) =>
  post<WalkForwardResult>('/backtests/walk-forward', payload)

// ─── Models ───────────────────────────────────────────────────────────────────
export const getShortVolPreview = (underlying = 'NIFTY') =>
  get<ShortVolPreview>(`/short-vol/preview?underlying=${encodeURIComponent(underlying)}`)
export const enterShortVol = (underlying = 'NIFTY') =>
  post<{ submitted: boolean } & Record<string, unknown>>('/short-vol/enter', { underlying })
export const getPremiumMonitorStatus = () =>
  get<PremiumMonitorStatus>('/research/premium-status')

export const getModelCatalog = () => get<{ count: number; models: ModelCatalogEntry[] }>('/models/catalog')
export const getVolatilityForecast = (payload: Record<string, unknown>) =>
  post<{ forecast: VolatilityForecast; interval_evaluation: { coverage: number; healthy: boolean } }>('/models/volatility-forecast', payload)
export const getGarchForecast = (payload: Record<string, unknown>) =>
  post<{ forecast: VolatilityForecast; garch_params: Record<string, number> }>('/models/garch-forecast', payload)
export const classifyRegime = (payload: Record<string, unknown>) =>
  post<{ symbol: string; regime: string; probabilities: Record<string, number>; classifier_trained: boolean }>('/models/regime-classify', payload)
export const getIVSurface = (payload: Record<string, unknown>) =>
  post<{ underlying: string; spot_price: number; atm_iv: number; skew: number; points: unknown[] }>('/derivatives/iv-surface', payload)

// ─── Portfolio ────────────────────────────────────────────────────────────────
export const getTargetProgress = (payload: Record<string, unknown>) =>
  post<TargetProgress>('/portfolio/target-progress', payload)

// ─── Risk ─────────────────────────────────────────────────────────────────────
export const getSupervisorDecision = (payload: Record<string, unknown>) =>
  post<{ action: string; reason: string; max_allocation_multiplier: number }>('/risk/supervisor-decision', payload)

// ─── Account ─────────────────────────────────────────────────────────────────
export const getAccountStatus = () => get<AccountStatus>('/account/status')
export const getAccountSnapshot = () => get<{ broker: string; snapshot: unknown }>('/account/snapshot')

// ─── Monitoring ───────────────────────────────────────────────────────────────
export const getMonitoringMetrics = () => get<{ status: string; total_orders: number; rejection_rate: number; average_latency_ms: number; uptime_seconds: number }>('/monitoring/metrics')
export const getMonitoringEvents = (limit = 30) => get<{ events: unknown[] }>(`/monitoring/events?limit=${limit}`)

// ─── Database ─────────────────────────────────────────────────────────────────
export const getDBSummary = () => get<DBSummary>('/db/summary')
export const getEquityCurve = (mode?: string, limit = 200) =>
  get<{ curve: EquityCurvePoint[] }>(`/db/equity-curve?${new URLSearchParams({
    ...(mode ? { execution_mode: mode } : {}),
    limit: String(limit),
  }).toString()}`)
export const getDailyPnl = (limit = 30) => get<{ history: DailyPnl[] }>(`/db/daily-pnl?limit=${limit}`)
export const getRecentTrades = (limit = 50) => get<{ trades: Trade[] }>(`/db/trades?limit=${limit}`)
export const getRiskEvents = (limit = 30) => get<{ events: unknown[] }>(`/db/risk-events?limit=${limit}`)

// ─── Feed ─────────────────────────────────────────────────────────────────────
export const startFeed = (symbols?: string[]) => post('/feed/start', symbols ? { symbols } : {})
export const stopFeed = () => post('/feed/stop', {})
export const getFeedSnapshot = () => get<{ running: boolean; subscribed_symbols: string[]; tick_count: number }>('/feed/snapshot')

// ─── Orders ───────────────────────────────────────────────────────────────────
export const previewOrder = (payload: Record<string, unknown>) => post('/orders/preview', payload)
export const paperOrder = (payload: Record<string, unknown>) => post('/orders/paper', payload)

// ─── Execution Plane ──────────────────────────────────────────────────────────
export const getSchedulerStats = () => get<Record<string, unknown>>('/execution/scheduler/stats')
export const getOmsEvents = (limit = 50) => get<{ count: number; events: unknown[] }>(`/execution/oms/events?limit=${limit}`)
export const getManualApprovals = () => get<ManualApprovalStatus>('/execution/manual-approvals')
export const approveManualApproval = (requestId: string, approval_reason: string) =>
  post(`/execution/manual-approvals/${requestId}/approve`, { approval_reason })
export const rejectManualApproval = (requestId: string, reason: string) =>
  post(`/execution/manual-approvals/${requestId}/reject`, { reason })
export const getBrokerCapabilities = () => get<BrokerCapabilityStatus>('/execution/broker-capabilities')
export const squareOff = (payload: Record<string, unknown>) => post('/execution/square-off', payload)
export const getEventSummary = () => get<EventBusSummary>('/events/summary')
export const getRecentEvents = (limit = 50, stream?: string) =>
  get<{ count: number; events: unknown[] }>(`/events/recent?limit=${limit}${stream ? `&stream=${stream}` : ''}`)

// ─── Intelligence / Performance ──────────────────────────────────────────────
export const analyzeNews = (payload: Record<string, unknown>) => post<Record<string, unknown>>('/news/analyze', payload)
export const getNewsEvents = (limit = 30) => get<{ count: number; events: unknown[]; features: Record<string, unknown> }>(`/news/events?limit=${limit}`)
export const getNewsFeatures = () => get<Record<string, unknown>>('/news/features')
export const getCurrentRegime = (symbol = 'NIFTY') => get<Record<string, unknown>>(`/regime/current?symbol=${symbol}`)
export const getPerformanceSummary = (days = 30) => get<Record<string, unknown>>(`/performance/summary?days=${days}`)
export const getEconomicCalendar = () => get<{ count: number; events: unknown[] }>('/news/calendar')

// ─── Risk / Compliance ───────────────────────────────────────────────────────
export const getCompliance = () => get<Record<string, unknown>>('/risk/compliance')
export const getEventRisk = () => get<Record<string, unknown>>('/risk/event-risk')

// ─── Derivatives ─────────────────────────────────────────────────────────────
export const getOptionExpiries = (underlying: string) => get<{ underlying: string; expiries: string[] }>(`/derivatives/expiries/${underlying}`)
export const getOptionChain = (underlying: string, expiry?: string, spot?: number) => {
  const params = new URLSearchParams()
  if (expiry) params.set('expiry', expiry)
  if (spot) params.set('spot_price', String(spot))
  return get<Record<string, unknown>>(`/derivatives/option-chain/${underlying}?${params}`)
}
export const calculateGreeks = (payload: Record<string, unknown>) => post<Record<string, unknown>>('/derivatives/greeks', payload)

// ─── Models (missing) ────────────────────────────────────────────────────────
export const getSentiment = (payload: Record<string, unknown>) => post<Record<string, unknown>>('/models/sentiment', payload)
export const selectModel = (payload: Record<string, unknown>) => post<Record<string, unknown>>('/models/select', payload)
export const retrainingDecision = (payload: Record<string, unknown>) => post<Record<string, unknown>>('/models/retraining-decision', payload)

// ─── Feature store ───────────────────────────────────────────────────────────
export const getFeatureHistory = (symbol: string, limit = 30) => get<Record<string, unknown>>(`/features/history/${symbol}?limit=${limit}`)

// ─── Live feed tick ──────────────────────────────────────────────────────────
export const getLatestTick = (symbol: string) => get<Record<string, unknown>>(`/feed/tick/${symbol}`)
export const getBatchTicks = async (symbols: string[], includeUnavailable = false) => {
  const unique = [...new Set(symbols.map((s) => s.trim().toUpperCase()).filter(Boolean))]
  const chunks = Array.from({ length: Math.ceil(unique.length / 250) }, (_, i) => unique.slice(i * 250, (i + 1) * 250))
  const responses = await Promise.all(
    chunks.map((chunk) =>
      post<{ ticks: Record<string, Record<string, unknown>> }>('/feed/ticks/batch', {
        symbols: chunk,
        include_unavailable: includeUnavailable,
      }),
    ),
  )
  return {
    ticks: Object.assign({}, ...responses.map((response) => response.ticks ?? {})),
  }
}

// ─── Reconciliation ──────────────────────────────────────────────────────────
export const reconcilePositions = () => post<Record<string, unknown>>('/execution/reconcile', {})

// ─── Autonomous Agent ────────────────────────────────────────────────────────
export const getAgentStatus = () => get<Record<string, unknown>>('/agent/status')
export const startAgent = (scan_interval?: number) => post<Record<string, unknown>>('/agent/start', scan_interval ? { scan_interval } : {})
export const stopAgent = () => post<Record<string, unknown>>('/agent/stop', {})
export const setAgentInterval = (seconds: number) => post<Record<string, unknown>>('/agent/interval', { seconds })
export const getAgentTrades = (limit = 100) => get<Record<string, unknown>>(`/agent/trades?limit=${limit}`)

// ─── Portfolio ───────────────────────────────────────────────────────────────
export const getPortfolioPositions = () => get<Record<string, unknown>>('/portfolio/positions')

// ─── Risk / governance ───────────────────────────────────────────────────────
export const getRiskRejections = (limit = 100) => get<Record<string, unknown>>(`/risk/rejections?limit=${limit}`)
export const getGovernanceDashboard = () => get<Record<string, unknown>>('/governance')
export const getRegulatoryCompliance = () => get<import('./types').RegulatoryComplianceStatus>('/governance/regulatory-compliance')
export const getLiveReadiness = () => get<import('./types').LiveReadiness>('/live/readiness')

// ─── Exit plans ──────────────────────────────────────────────────────────────
export const getActiveExitPlans = () => get<Record<string, unknown>>('/execution/exit-plans')

// ─── AI Council ───────────────────────────────────────────────────────────────
export const getAICouncilStatus = () => get<import('./types').AICouncilStatus>('/ai-council/status')
export const getAICouncilDecisions = (limit = 20) => get<{ decisions: import('./types').AICouncilDecision[] }>(`/ai-council/decisions?limit=${limit}`)
export const runAICouncilPreview = (payload: Record<string, unknown>) => post<import('./types').AICouncilDecision>('/ai-council/preview', payload)
export const getAICouncilSkillEval = (limit = 500) => get<import('./types').CouncilSkillEval>(`/ai-council/skill-eval?limit=${limit}`)

// ─── Vector memory / RAG persistence ───────────────────────────────────────────
export const getVectorMemoryStatus = () => get<import('./types').VectorMemoryStatus>('/vector-memory/status')

// ─── Transaction cost analysis ─────────────────────────────────────────────────
export const getExecutionTCA = (limit = 100) => get<import('./types').TCASummary>(`/execution/tca?limit=${limit}`)

// ─── Research hypotheses (LLM-proposed strategy ideas) ─────────────────────────
export const getResearchHypotheses = (status = 'proposed', limit = 50) =>
  get<{ hypotheses: Record<string, unknown>[] }>(`/research/hypotheses?status=${status}&limit=${limit}`)

// ─── Neural Lab ───────────────────────────────────────────────────────────────
export const getNeuralStatus = () => get<import('./types').NeuralStatus>('/neural/status')
export const runNeuralPredictPreview = (payload: Record<string, unknown>) => post<import('./types').NeuralBundle>('/neural/predict-preview', payload)

// ─── MARL ─────────────────────────────────────────────────────────────────────
export const runMarlAdvisoryPreview = (payload: Record<string, unknown>) => post<import('./types').MarlAdvisoryResult>('/marl/advisory-preview', payload)

// ─── Goal Governor ────────────────────────────────────────────────────────────
export const getGoalGovernorStatus = () => get<import('./types').GoalGovernorStatus>('/goal-governor/status')

// ─── Traces ───────────────────────────────────────────────────────────────────
export const listTraces = (limit = 20) => get<{ traces: import('./types').DecisionTrace[] }>(`/traces?limit=${limit}`)

// ─── High-End Scan ────────────────────────────────────────────────────────────
export const runHighEndScan = (payload: Record<string, unknown>) => post<import('./types').HighEndScanResult>('/high-end/scan', payload)

// ─── Policies ────────────────────────────────────────────────────────────────
export const listPolicies = () => get<{ policies: import('./types').PolicyInfo[] }>('/policies')
export const promotePolicy = (policyId: string, target_status: string) =>
  post<Record<string, unknown>>('/policies/promote', { policy_id: policyId, target_status })
export const rollbackPolicy = (policyId: string) =>
  post<Record<string, unknown>>('/policies/rollback', { policy_id: policyId })

// ─── Trace Replay ─────────────────────────────────────────────────────────────
export const getTraceReplay = (traceId: string) =>
  get<import('./types').TraceReplayResponse>(`/traces/${traceId}/replay`)

// ─── Master Orchestrator (pgvector learning state) ────────────────────────────
export const getOrchestratorStats = () =>
  get<Record<string, unknown>>('/orchestrator/stats')
export const getOrchestratorProfitGuard = (underlying?: string) =>
  get<Record<string, unknown>>(`/orchestrator/profit-guard${underlying ? `?underlying=${underlying}` : ''}`)
export const getOrchestratorReflections = (limit = 20) =>
  get<{ reflections: Record<string, unknown>[] }>(`/orchestrator/reflections?limit=${limit}`)
export const runOrchestratorPreview = (payload: Record<string, unknown>) =>
  post<Record<string, unknown>>('/orchestrator/preview', payload)
export const getDBOutcomes = (underlying?: string, limit = 50) =>
  get<{ outcomes: Record<string, unknown>[] }>(`/db/outcomes?limit=${limit}${underlying ? `&underlying=${underlying}` : ''}`)
export const getDBReflectionsHistory = (limit = 30) =>
  get<{ reflections: Record<string, unknown>[] }>(`/db/reflections-history?limit=${limit}`)
export const searchSimilarPatterns = (feature_vector: number[], limit = 8) =>
  post<{ patterns: Record<string, unknown>[]; count: number; backend: string }>('/db/similar-patterns', { feature_vector, limit })

// ── Research data (REDESIGN §10) ────────────────────────────────────────────
// Cached deep daily history (~44 symbols x ~7yrs) + validation-gate results.
// These back the Research screen; before them the UI could only chart live
// portfolio snapshots, which are a flat line while paper trading has 0 fills.
export interface ResearchCandle {
  t: string; open: number; high: number; low: number; close: number; volume: number
}
export const getResearchSymbols = () =>
  get<{ count: number; symbols: string[] }>('/research/symbols')
export const getResearchCandles = (symbol: string, limit = 500) =>
  get<{ symbol: string; count: number; total_available?: number; candles: ResearchCandle[] }>(
    `/research/candles/${encodeURIComponent(symbol)}?limit=${limit}`)

export interface GateRow {
  id: number; run_at: string; backtest_id: string; strategy_id: string
  gate_name: string; result: string; metric_value: number | null
  threshold_value: number | null; message?: string
}
export const getBacktestGates = (limit = 60) =>
  get<{ count: number; results: GateRow[] }>(`/backtests/gates?limit=${limit}`)
export const getStrategyPromotions = () =>
  get<{ count: number; promotions: Record<string, unknown>[] }>('/strategies/promotions')
