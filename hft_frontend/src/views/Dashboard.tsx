import { useEffect, useRef, useCallback, useState } from 'react'
import {
  Area, AreaChart, Bar, BarChart, CartesianGrid, Cell,
  ResponsiveContainer, ReferenceLine, Tooltip, XAxis, YAxis,
} from 'recharts'
import { clsx } from 'clsx'
import {
  Activity, Atom, Brain, Cpu, RefreshCw,
  Target, TrendingDown, TrendingUp, Zap, LayoutDashboard,
} from 'lucide-react'
import { Card, CardBody, CardHeader } from '../components/shared/Card'
import { MetricCard } from '../components/shared/MetricCard'
import { Table } from '../components/shared/Table'
import { execModeBadge } from '../components/shared/Badge'
import { PageHeader } from '../components/shared/PageHeader'
import { FreshnessBadge } from '../components/shared/Freshness'
import { EmptyState } from '../components/shared/States'
import { useStore } from '../store'
import { fmtDate, fmtDateTime, inr, pct, fmtUptime } from '../utils'
import {
  getEquityCurve, getDailyPnl, getRecentTrades, getTargetProgress,
  getAICouncilStatus, getNeuralStatus, getGoalGovernorStatus,
  getBatchTicks, getFeedSnapshot,
} from '../api'
import type { DailyPnl, EquityCurvePoint, Trade } from '../types'

const MARKET_SYMBOLS = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'SENSEX', 'RELIANCE', 'TCS', 'INFY', 'HDFCBANK', 'ICICIBANK', 'SBIN']

// MCX commodities run 09:00-23:30 IST, well past NSE/BSE close at 15:30 — kept
// as a separate card so it doesn't get lost among "market closed" equities in
// the evening, and so it's not misread as broken when it's actually live.
// These are UNDERLYING prefixes, not tradable symbols — MCX only ticks a
// specific dated contract (e.g. GOLD05AUG26FUT), never a bare "GOLD", so the
// real, currently-subscribed symbol is discovered from /feed/snapshot each
// refresh rather than hardcoded (a hardcoded contract name would silently
// stop matching anything the month it expires).
const MCX_UNDERLYING_PREFIXES = ['GOLD', 'GOLDM', 'SILVER', 'SILVERMIC', 'CRUDEOIL', 'CRUDEOILM', 'NATURALGAS', 'COPPER', 'ZINC', 'NICKEL']

function matchMcxSymbols(subscribed: string[]): string[] {
  const resolved: string[] = []
  for (const prefix of MCX_UNDERLYING_PREFIXES) {
    // A plain startsWith is not enough: "GOLDM05AUG26FUT" also starts with
    // "GOLD", which would wrongly claim GOLDM's contract for the GOLD card.
    // The underlying name must be followed by the contract's date digits (or
    // nothing, for a bare symbol like plain "SILVER") — never another letter,
    // which means it's actually a DIFFERENT underlying (GOLD vs GOLDM,
    // CRUDEOIL vs CRUDEOILM, SILVER vs SILVERMIC).
    const match = subscribed.find((s) => {
      if (!s.startsWith(prefix)) return false
      const next = s.charAt(prefix.length)
      return next === '' || /[0-9]/.test(next)
    })
    if (match && !resolved.includes(match)) resolved.push(match)
  }
  return resolved
}

type DashboardTick = {
  ltp?: number
  last_price?: number
  close?: number
  change?: number
  available?: boolean
  timestamp?: string
}

const TOOLTIP_STYLE = {
  backgroundColor: '#161b22',
  border: '1px solid #30363d',
  borderRadius: 6,
  fontSize: 12,
  color: '#e6edf3',
}

function finiteNumber(value: unknown): number | null {
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

function tickPrice(t: DashboardTick | undefined): number | null {
  if (!t || t.available === false) return null
  return finiteNumber(t.ltp ?? t.last_price)
}

function tickChangePct(t: DashboardTick | undefined): number | null {
  if (!t || t.available === false) return null
  const explicit = finiteNumber(t.change)
  if (explicit !== null) return explicit

  const last = finiteNumber(t.last_price ?? t.ltp)
  const close = finiteNumber(t.close)
  if (last === null || close === null || close === 0) return null
  return ((last - close) / close) * 100
}

function tickAgeSeconds(t: DashboardTick | undefined): number | null {
  if (!t?.timestamp) return null
  const time = new Date(t.timestamp).getTime()
  if (Number.isNaN(time)) return null
  return Math.max(0, Math.round((Date.now() - time) / 1000))
}

function tickStatus(
  t: DashboardTick | undefined,
  subscribed?: boolean,
  marketOpen?: boolean,
): { label: string; className: string } {
  // `available: false` means "no tick cached for this symbol YET" — it does
  // NOT mean the symbol is unsubscribed. Rendering it as "NOT SUBSCRIBED" told
  // the operator the opposite of the truth: 58 symbols were subscribed and the
  // feed was live, but pre-open Angel One streams nothing, so every row read
  // as a subscription failure. Distinguish the three real cases.
  if (!t || t.available === false) {
    if (subscribed === false) {
      return { label: 'NOT SUBSCRIBED', className: 'text-ink-faint border-gray-700 bg-surface' }
    }
    if (marketOpen === false) {
      return { label: 'MARKET CLOSED', className: 'text-ink-faint border-surface-border bg-surface' }
    }
    return { label: 'AWAITING TICK', className: 'text-brand-yellow border-brand-yellow/40 bg-brand-yellow/10' }
  }
  const age = tickAgeSeconds(t)
  if (age !== null && age > 60) {
    return { label: 'STALE', className: 'text-brand-red border-brand-red/40 bg-brand-red/10' }
  }
  if (age !== null && age > 15) {
    return { label: `${age}s`, className: 'text-brand-yellow border-brand-yellow/40 bg-brand-yellow/10' }
  }
  return { label: age === null ? 'LIVE' : `${age}s`, className: 'text-brand-green border-brand-green/40 bg-brand-green/10' }
}

// Shared by both the NSE/BSE and MCX live-market cards — identical tile,
// different symbol source.
function renderTickTile(sym: string, tick: DashboardTick | undefined) {
  const price = tickPrice(tick)
  const change = tickChangePct(tick)
  const status = tickStatus(tick)
  return (
    <div key={sym} className="flex items-center justify-between gap-2 rounded-md bg-surface-elevated border border-surface-border px-2.5 py-2">
      <div className="min-w-0">
        <div className="text-xs font-mono font-semibold text-ink truncate">{sym}</div>
        <span className={clsx('mt-1 inline-flex rounded border px-1 py-0.5 text-[9px] font-mono leading-none', status.className)}>
          {status.label}
        </span>
      </div>
      <div className="text-right shrink-0">
        <div className="text-xs font-mono font-bold text-ink">{price === null ? '—' : inr(price, 2)}</div>
        <div className={clsx('text-[10px] font-mono', (change ?? 0) > 0 ? 'text-brand-green' : (change ?? 0) < 0 ? 'text-brand-red' : 'text-ink-faint')}>
          {change !== null && change !== 0 ? pct(change) : '—'}
        </div>
      </div>
    </div>
  )
}

export function Dashboard() {
  const runtimeState   = useStore((s) => s.runtimeState)
  const monitoring     = useStore((s) => s.monitoring)
  const livePortfolio  = useStore((s) => s.livePortfolio)
  const liveFeed       = useStore((s) => s.liveFeed)
  const equityCurve    = useStore((s) => s.equityCurve)
  const dailyPnl       = useStore((s) => s.dailyPnl)
  const recentTrades   = useStore((s) => s.recentTrades)
  const targetProgress = useStore((s) => s.targetProgress)

  const setEquityCurve    = useStore((s) => s.setEquityCurve)
  const setDailyPnl       = useStore((s) => s.setDailyPnl)
  const setRecentTrades   = useStore((s) => s.setRecentTrades)
  const setTargetProgress = useStore((s) => s.setTargetProgress)

  const aiCouncilStatus = useStore((s) => s.aiCouncilStatus)
  const neuralStatus    = useStore((s) => s.neuralStatus)
  const goalStatus      = useStore((s) => s.goalGovernorStatus)

  const setAICouncilStatus = useStore((s) => s.setAICouncilStatus)
  const setNeuralStatus    = useStore((s) => s.setNeuralStatus)
  const setGoalStatus      = useStore((s) => s.setGoalGovernorStatus)

  const [marketTicks, setMarketTicks] = useState<Record<string, DashboardTick>>({})
  const [feedSnapshot, setFeedSnapshot] = useState<Record<string, unknown> | null>(null)
  const [marketUpdatedAt, setMarketUpdatedAt] = useState<string | null>(null)
  const [marketError, setMarketError] = useState<string | null>(null)
  const [mcxSymbols, setMcxSymbols] = useState<string[]>([])
  const [mcxTicks, setMcxTicks] = useState<Record<string, DashboardTick>>({})
  const [mcxUpdatedAt, setMcxUpdatedAt] = useState<string | null>(null)

  // Only hammer the tick/feed endpoints while a session is actually live. When
  // the market is closed those calls just fail or return frozen data — a big
  // source of console errors and needless load. Default true until the first WS
  // snapshot tells us otherwise, so the initial paint still fetches prices.
  const marketOpen = liveFeed?.freshness?.market_open ?? true

  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const marketPollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  const refresh = useCallback(async () => {
    const [curve, pnl, trades, progress] = await Promise.allSettled([
      getEquityCurve(),
      getDailyPnl(),
      getRecentTrades(),
      getTargetProgress({}),
    ])
    if (curve.status === 'fulfilled')    setEquityCurve(curve.value.curve)
    if (pnl.status === 'fulfilled')      setDailyPnl(pnl.value.history)
    if (trades.status === 'fulfilled')   setRecentTrades(trades.value.trades)
    if (progress.status === 'fulfilled') setTargetProgress(progress.value)
  }, [setEquityCurve, setDailyPnl, setRecentTrades, setTargetProgress])

  const refreshMarket = useCallback(async () => {
    const [ticksRes, feedRes] = await Promise.allSettled([
      getBatchTicks(MARKET_SYMBOLS, true),
      getFeedSnapshot(),
    ])

    if (ticksRes.status === 'fulfilled') {
      const merged: Record<string, DashboardTick> = {}
      for (const sym of MARKET_SYMBOLS) {
        merged[sym] = (ticksRes.value.ticks[sym] as DashboardTick | undefined) ?? {}
      }
      setMarketTicks(merged)
      setMarketUpdatedAt(new Date().toLocaleTimeString('en-IN'))
    }
    if (feedRes.status === 'fulfilled') setFeedSnapshot(feedRes.value as Record<string, unknown>)
    // Surface the failure instead of silently leaving stale prices on screen.
    setMarketError(ticksRes.status === 'rejected' && feedRes.status === 'rejected'
      ? 'Market data unavailable — retrying.'
      : null)

    // MCX symbols aren't fixed strings (the contract rolls monthly), so they
    // have to be discovered from what's actually subscribed right now, then
    // fetched in a second call — can't be folded into the first batch above.
    if (feedRes.status === 'fulfilled') {
      const subscribed = (feedRes.value as { subscribed_symbols?: string[] }).subscribed_symbols ?? []
      const resolved = matchMcxSymbols(subscribed)
      setMcxSymbols(resolved)
      if (resolved.length > 0) {
        const mcxTicksRes = await getBatchTicks(resolved, true).catch(() => null)
        if (mcxTicksRes) {
          const merged: Record<string, DashboardTick> = {}
          for (const sym of resolved) {
            merged[sym] = (mcxTicksRes.ticks[sym] as DashboardTick | undefined) ?? {}
          }
          setMcxTicks(merged)
          setMcxUpdatedAt(new Date().toLocaleTimeString('en-IN'))
        }
      }
    }
  }, [])

  useEffect(() => {
    refresh()
    pollRef.current = setInterval(refresh, 30_000)
    Promise.allSettled([getAICouncilStatus(), getNeuralStatus(), getGoalGovernorStatus()])
      .then(([cs, ns, gs]) => {
        if (cs.status === 'fulfilled') setAICouncilStatus(cs.value)
        if (ns.status === 'fulfilled') setNeuralStatus(ns.value)
        if (gs.status === 'fulfilled') setGoalStatus(gs.value)
      })
    return () => { if (pollRef.current) clearInterval(pollRef.current) }
  }, [refresh])

  useEffect(() => {
    refreshMarket()
    // Fast tape only while a session is live; back off hard when it's closed.
    const period = marketOpen ? 2_000 : 30_000
    marketPollRef.current = setInterval(refreshMarket, period)
    return () => { if (marketPollRef.current) clearInterval(marketPollRef.current) }
  }, [refreshMarket, marketOpen])

  // ── Derived metrics ──────────────────────────────────────────────────────────
  const latestEquity    = livePortfolio?.portfolio.equity ?? equityCurve[equityCurve.length - 1]?.equity ?? 0
  // 2026-09-19 fix: livePortfolio.portfolio comes from runtime.portfolio_positions()
  // (both the REST endpoint and the /ws/dashboard snapshot embed it), which
  // already returns drawdown as a percentage-point number (4.34 = 4.34%) —
  // confirmed against the backend, which does `round(snapshot.drawdown * 100, 2)`
  // before sending it. The equity curve's OWN drawdown column, by contrast,
  // is the raw ledger fraction (0.0434) straight from portfolio_snapshots,
  // untouched before storage. This function used to multiply BOTH sources by
  // 100 at every render site, which was only correct for the equity-curve
  // fallback — with the (normally-connected) WS source, a real 4.34% drawdown
  // was displayed as "434.00%". Normalize to percentage-points once, here,
  // so every consumer below can just call pct(latestDrawdown) directly.
  const latestDrawdown  = livePortfolio?.portfolio.drawdown
    ?? (equityCurve[equityCurve.length - 1]?.drawdown != null
          ? equityCurve[equityCurve.length - 1].drawdown * 100
          : 0)
  const unrealizedPnl   = livePortfolio?.portfolio.unrealized_pnl ?? 0
  const realizedPnl     = livePortfolio?.portfolio.realized_pnl ?? dailyPnl[dailyPnl.length - 1]?.realized_pnl ?? 0
  const equityChange    = targetProgress?.equity_change ?? targetProgress?.realized_pnl ?? 0
  const hasCapitalAdjustment = equityCurve.some((point) =>
    point.capital_adjusted_equity != null && point.capital_adjusted_equity !== point.equity)

  const progressPct = targetProgress
    ? Math.max(0, Math.min(100, (equityChange / targetProgress.annual_target) * 100))
    : 0

  const isSystemFresh = equityCurve.length === 0 && recentTrades.length === 0 && !livePortfolio

  // AI system status count
  const aiSystems = [aiCouncilStatus?.enabled, neuralStatus?.enabled, goalStatus?.enabled]
  const aiEnabledCount = aiSystems.filter(Boolean).length
  const feedRunning = Boolean(feedSnapshot?.running)

  // ── Trade table columns ───────────────────────────────────────────────────────
  const tradeColumns = [
    {
      key: 'symbol', label: 'Symbol',
      render: (_: unknown, r: Trade) => <span className="text-brand-blue font-semibold">{r.symbol}</span>,
    },
    {
      key: 'side', label: 'Side',
      render: (_: unknown, r: Trade) => (
        <span className={r.side === 'BUY' ? 'text-brand-green' : 'text-brand-red'}>{r.side}</span>
      ),
    },
    {
      key: 'quantity', label: 'Qty', align: 'right' as const,
      render: (_: unknown, r: Trade) => r.quantity,
    },
    {
      key: 'price', label: 'Price', align: 'right' as const,
      render: (_: unknown, r: Trade) => inr(r.price, 2),
    },
    {
      // Executed value = quantity(lots) x price x lot_size — reconciles with
      // realised/unrealised P&L (2026-10-13 UI money-mismatch fix).
      key: 'value', label: 'Value', align: 'right' as const,
      render: (_: unknown, r: Trade) =>
        inr(r.value ?? (r.quantity ?? 0) * (r.price ?? 0) * (r.lot_size ?? 1)),
    },
    {
      key: 'strategy_name', label: 'Strategy',
      render: (_: unknown, r: Trade) => <span className="text-xs text-ink-muted">{r.strategy_name}</span>,
    },
    {
      key: 'timestamp', label: 'Time',
      render: (_: unknown, r: Trade) => <span className="text-xs text-ink-faint">{fmtDateTime(r.timestamp ?? r.ts)}</span>,
    },
  ]

  return (
    <div className="space-y-5">

      {/* ── Header ──────────────────────────────────────────────────────────── */}
      <PageHeader
        title="Dashboard"
        subtitle="Live performance · multi-agent overview"
        icon={<LayoutDashboard size={18} />}
        actions={
          <>
            {runtimeState && <div className="hidden sm:block">{execModeBadge(runtimeState.execution_mode)}</div>}
            <button
              onClick={() => { refresh(); refreshMarket() }}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-surface-card border border-surface-border text-xs text-ink-muted hover:text-ink hover:border-surface-border-strong transition-all"
            >
              <RefreshCw size={12} />
              <span className="hidden sm:inline">Refresh</span>
            </button>
          </>
        }
      />

      {/* ── System Status Row ────────────────────────────────────────────────── */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        {/* Runtime */}
        <div className="bg-surface-card border border-surface-border rounded-xl p-3 space-y-2 shadow-card">
          <div className="eyebrow">Runtime</div>
          <div className="flex items-center gap-2">
            {runtimeState ? execModeBadge(runtimeState.execution_mode) : <span className="text-xs text-ink-faint">—</span>}
          </div>
          <FreshnessBadge />
        </div>

        {/* Engine Health */}
        <div className="bg-surface-card border border-surface-border rounded-lg p-3 space-y-1.5">
          <div className="text-[10px] text-ink-faint uppercase tracking-wider font-semibold">Engine Health</div>
          <div className={clsx(
            'text-sm font-bold font-mono',
            monitoring?.status === 'HEALTHY' ? 'text-brand-green'
            : monitoring?.status === 'DEGRADED' ? 'text-brand-yellow'
            : 'text-brand-red',
          )}>
            {monitoring?.status ?? '—'}
          </div>
          <div className="text-[10px] text-ink-faint font-mono">
            {monitoring ? `${monitoring.total_orders} orders · ${monitoring.average_latency_ms.toFixed(0)}ms` : '—'}
          </div>
        </div>

        {/* Portfolio */}
        <div className="bg-surface-card border border-surface-border rounded-lg p-3 space-y-1.5">
          <div className="text-[10px] text-ink-faint uppercase tracking-wider font-semibold">Portfolio</div>
          <div className="text-sm font-bold font-mono text-brand-blue">{inr(latestEquity)}</div>
          <div className={clsx('text-[10px] font-mono', latestDrawdown > 5 ? 'text-brand-red' : 'text-ink-faint')}>
            DD: {pct(latestDrawdown)}
          </div>
        </div>

        {/* AI Systems */}
        <div className="bg-surface-card border border-surface-border rounded-lg p-3 space-y-1.5">
          <div className="text-[10px] text-ink-faint uppercase tracking-wider font-semibold">AI Systems</div>
          <div className={clsx(
            'text-sm font-bold font-mono',
            aiEnabledCount > 0 ? 'text-brand-purple' : 'text-ink-faint',
          )}>
            {aiEnabledCount} / 4
          </div>
          <div className="text-[10px] text-ink-faint">
            {aiEnabledCount > 0 ? 'systems enabled' : 'all disabled'}
          </div>
        </div>
      </div>

      {/* ── AI Status Row ────────────────────────────────────────────────────── */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
        {[
          {
            icon: <Brain size={13} className="text-brand-purple" />,
            label: 'AI Council',
            phase: 'Phase 2',
            enabled: aiCouncilStatus?.enabled,
            live: aiCouncilStatus?.gateway_available,
            detail: aiCouncilStatus?.gateway_runtime,
            color: 'purple',
          },
          {
            icon: <Zap size={13} className="text-brand-blue" />,
            label: 'Neural Lab',
            phase: 'Phase 3',
            enabled: neuralStatus?.enabled,
            live: true,
            detail: neuralStatus?.models?.forecaster,
            color: 'blue',
          },
          {
            icon: <Target size={13} className="text-brand-green" />,
            label: 'Goal Governor',
            phase: 'Phase 6',
            enabled: goalStatus?.enabled,
            live: true,
            detail: goalStatus ? `p=${pct(goalStatus.target_probability)}` : undefined,
            color: 'green',
          },
        ].map((s) => (
          <div
            key={s.label}
            className={clsx(
              'flex items-center gap-2 px-3 py-2.5 rounded-lg border text-xs',
              !s.enabled
                ? 'border-surface-border bg-surface-card text-ink-faint'
                : s.live
                  ? 'border-brand-purple/20 bg-brand-purple/5'
                  : 'border-brand-yellow/20 bg-brand-yellow/5',
            )}
          >
            {s.icon}
            <div className="min-w-0 flex-1">
              <div className={clsx(
                'font-semibold truncate',
                !s.enabled ? 'text-ink-faint' : s.live ? 'text-ink' : 'text-brand-yellow',
              )}>
                {s.label}
              </div>
              <div className="text-[10px] text-ink-faint">{s.phase}</div>
              {s.enabled && s.detail && (
                <div className="text-[10px] font-mono text-ink-faint truncate">{s.detail}</div>
              )}
            </div>
            <span className={clsx(
              'ml-auto text-[9px] font-mono font-bold flex-shrink-0 px-1.5 py-0.5 rounded',
              !s.enabled ? 'text-ink-faint bg-surface-elevated'
                : s.live   ? 'text-brand-green bg-brand-green/10'
                           : 'text-brand-yellow bg-brand-yellow/10',
            )}>
              {!s.enabled ? 'OFF' : s.live ? 'ON' : 'STUB'}
            </span>
          </div>
        ))}
      </div>

      {/* ── Key Metrics Row ──────────────────────────────────────────────────── */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <MetricCard
          label="Portfolio Equity"
          value={inr(latestEquity)}
          color="blue"
          icon={<Activity size={14} />}
          sub={livePortfolio ? `${livePortfolio.count} open positions` : 'no live portfolio'}
        />
        <MetricCard
          label="Realized P&L"
          value={inr(realizedPnl)}
          color={realizedPnl >= 0 ? 'green' : 'red'}
          icon={realizedPnl >= 0 ? <TrendingUp size={14} /> : <TrendingDown size={14} />}
          sub={unrealizedPnl !== 0 ? `Unrealized: ${inr(unrealizedPnl)}` : undefined}
        />
        <MetricCard
          label="Drawdown"
          value={pct(latestDrawdown)}
          color={latestDrawdown > 10 ? 'red' : latestDrawdown > 5 ? 'yellow' : 'green'}
          sub="from peak equity"
        />
        <MetricCard
          label="Target Gap"
          value={targetProgress ? inr(targetProgress.current_gap) : '—'}
          color="yellow"
          icon={<Target size={14} />}
          sub={targetProgress ? `${inr(targetProgress.required_run_rate)}/day needed` : undefined}
        />
      </div>

      {/* ── Live Market Strip (NSE/BSE) ─────────────────────────────────────── */}
      <Card>
        <CardHeader
          title="Live Market — NSE/BSE"
          subtitle={marketError ?? (marketOpen
            ? (marketUpdatedAt ? `Updated ${marketUpdatedAt}` : 'Waiting for ticks…')
            : 'Market closed — prices from last session')}
          icon={<Activity size={14} />}
          action={
            <span className={clsx(
              'text-[10px] font-mono font-bold px-2 py-0.5 rounded border',
              feedRunning ? 'text-brand-green border-brand-green/30 bg-brand-green/10' : 'text-ink-faint border-surface-border bg-surface-inset',
            )}>
              {feedRunning ? 'FEED LIVE' : 'FEED OFF'}
            </span>
          }
        />
        <CardBody className="!p-2">
          <div className="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-5 gap-2">
            {MARKET_SYMBOLS.map((sym) => renderTickTile(sym, marketTicks[sym]))}
          </div>
        </CardBody>
      </Card>

      {/* ── MCX Commodities — separate card: runs 09:00-23:30 IST, well past ──
          NSE/BSE close, so it needs its own live/stale read rather than being
          buried among "market closed" equities. */}
      <Card>
        <CardHeader
          title="Live Market — MCX Commodities"
          subtitle={mcxUpdatedAt ? `Updated ${mcxUpdatedAt}` : (mcxSymbols.length === 0 ? 'No MCX contracts subscribed' : 'Waiting for ticks…')}
          icon={<Activity size={14} />}
          action={
            <span className={clsx(
              'text-[10px] font-mono font-bold px-2 py-0.5 rounded border',
              feedRunning ? 'text-brand-green border-brand-green/30 bg-brand-green/10' : 'text-ink-faint border-surface-border bg-surface-inset',
            )}>
              {feedRunning ? 'FEED LIVE' : 'FEED OFF'}
            </span>
          }
        />
        <CardBody className="!p-2">
          {mcxSymbols.length === 0 ? (
            <EmptyState
              className="h-full"
              icon={<Activity size={18} />}
              title="No MCX contracts subscribed"
              hint="Start the live feed with commodity underlyings (GOLD, SILVER, CRUDEOIL, NATURALGAS…) to see them here."
            />
          ) : (
            <div className="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-5 gap-2">
              {mcxSymbols.map((sym) => renderTickTile(sym, mcxTicks[sym]))}
            </div>
          )}
        </CardBody>
      </Card>

      {/* ── Charts Row ───────────────────────────────────────────────────────── */}
      <div className="grid grid-cols-1 xl:grid-cols-3 gap-5">
        <Card className="xl:col-span-2">
          <CardHeader
            title="Equity Curve"
            subtitle={`${equityCurve.length} snapshots${hasCapitalAdjustment ? ' · adjusted for paper deposit' : ''}`}
            icon={<Activity size={14} />}
            action={(() => {
              // Section 19 audit (2026-09-16): each snapshot now carries its
              // own execution_mode — surface it so a PAPER curve is never
              // mistaken for a genuine LIVE one, and flag the (currently
              // hypothetical, since this deployment has only ever run
              // PAPER) case where the two would otherwise render as one
              // unbroken, unlabeled line.
              const modes = new Set(equityCurve.map((p) => p.execution_mode).filter(Boolean))
              if (modes.size === 0) return null
              if (modes.size === 1) return execModeBadge([...modes][0]!)
              return <span className="text-xs text-brand-red font-semibold">Mixed {[...modes].join('/')} — filter required</span>
            })()}
          />
          <CardBody className="h-56 !p-2">
            {equityCurve.length === 0 ? (
              <EmptyState
                className="h-full"
                icon={<Activity size={18} />}
                title="No equity data yet"
                hint="The curve fills in once the engine records portfolio snapshots."
              />
            ) : (
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={equityCurve} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
                  <defs>
                    <linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%"  stopColor="#58a6ff" stopOpacity={0.3} />
                      <stop offset="95%" stopColor="#58a6ff" stopOpacity={0} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid strokeDasharray="3 3" stroke="#30363d" vertical={false} />
                  <XAxis
                    dataKey="recorded_at"
                    tickFormatter={(v) => fmtDate(v)}
                    tick={{ fill: '#6e7681', fontSize: 10 }}
                    axisLine={false}
                    tickLine={false}
                    interval="preserveStartEnd"
                  />
                  <YAxis
                    tickFormatter={(v: number) => `₹${(v / 100000).toFixed(0)}L`}
                    tick={{ fill: '#6e7681', fontSize: 10 }}
                    axisLine={false}
                    tickLine={false}
                    width={52}
                  />
                  <Tooltip
                    contentStyle={TOOLTIP_STYLE}
                    labelFormatter={(v) => fmtDate(String(v))}
                    formatter={(v: number) => [inr(v), 'Equity']}
                  />
                  <Area
                    type="monotone"
                    dataKey={(point: EquityCurvePoint) => point.capital_adjusted_equity ?? point.equity}
                    stroke="#58a6ff"
                    strokeWidth={2}
                    fill="url(#eqGrad)"
                    dot={false}
                  />
                </AreaChart>
              </ResponsiveContainer>
            )}
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="Daily P&L" subtitle="Last 30 days" />
          <CardBody className="h-56 !p-2">
            {dailyPnl.length === 0 ? (
              <EmptyState
                className="h-full"
                icon={<TrendingUp size={18} />}
                title="No daily P&L yet"
                hint="Realized P&L per day appears here after trades settle."
              />
            ) : (
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={dailyPnl} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#30363d" vertical={false} />
                  <XAxis
                    dataKey="trade_date"
                    tickFormatter={(v) => fmtDate(v).slice(0, 6)}
                    tick={{ fill: '#6e7681', fontSize: 9 }}
                    axisLine={false}
                    tickLine={false}
                    interval={4}
                  />
                  <YAxis
                    tickFormatter={(v: number) => `${v >= 0 ? '+' : ''}${(v / 1000).toFixed(0)}k`}
                    tick={{ fill: '#6e7681', fontSize: 9 }}
                    axisLine={false}
                    tickLine={false}
                    width={40}
                  />
                  <ReferenceLine y={0} stroke="#30363d" strokeWidth={1} />
                  <Tooltip
                    contentStyle={TOOLTIP_STYLE}
                    formatter={(v: number) => [inr(v), 'Realized P&L']}
                  />
                  <Bar dataKey={(entry: DailyPnl) => entry.session_realized_pnl ?? entry.realized_pnl} radius={[2, 2, 0, 0]}>
                    {dailyPnl.map((entry, index) => (
                      <Cell
                        key={`cell-${index}`}
                        fill={(entry.session_realized_pnl ?? entry.realized_pnl) >= 0 ? '#3fb950' : '#f85149'}
                      />
                    ))}
                  </Bar>
                </BarChart>
              </ResponsiveContainer>
            )}
          </CardBody>
        </Card>
      </div>

      {/* ── Annual Target Progress ───────────────────────────────────────────── */}
      {targetProgress && (
        <Card>
          <CardHeader title="Annual Target Progress" icon={<Target size={14} />} subtitle="5Cr goal tracking" />
          <CardBody>
            <div className="flex items-center justify-between mb-2">
              <span className="text-xs text-ink-muted">
                {inr(equityChange)} equity change toward {inr(targetProgress.annual_target)} target
              </span>
              <span className="text-xs font-mono text-brand-blue font-bold">{progressPct.toFixed(1)}%</span>
            </div>
            <div className="h-2.5 bg-surface-elevated rounded-full overflow-hidden">
              <div
                className="h-full bg-gradient-to-r from-brand-blue to-brand-cyan rounded-full transition-all duration-500"
                style={{ width: `${progressPct}%` }}
              />
            </div>
            <div className="flex flex-wrap justify-between mt-2 gap-2 text-[11px] text-ink-faint">
              <span>Day {targetProgress.elapsed_days} of ~252</span>
              <span>Run rate: <span className="text-brand-yellow">{inr(targetProgress.required_run_rate)}/day</span></span>
              <span>Gap: <span className="text-brand-red">{inr(targetProgress.current_gap)}</span></span>
              <span>Bias: <span className="text-brand-yellow">{targetProgress.allocation_bias}</span></span>
            </div>
            {goalStatus?.enabled && goalStatus.target_probability != null && (
              <div className="mt-3 pt-3 border-t border-surface-border flex items-center justify-between">
                <div className="flex items-center gap-1.5">
                  <Atom size={12} className="text-brand-purple" />
                  <span className="text-[11px] text-ink-faint">Monte Carlo target probability</span>
                </div>
                <span className={clsx(
                  'text-sm font-bold font-mono',
                  goalStatus.target_probability > 0.6 ? 'text-brand-green'
                  : goalStatus.target_probability > 0.3 ? 'text-brand-yellow' : 'text-brand-red',
                )}>
                  {pct(goalStatus.target_probability)}
                </span>
              </div>
            )}
          </CardBody>
        </Card>
      )}

      {/* ── Execution Health Strip ───────────────────────────────────────────── */}
      {monitoring && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          <MetricCard
            label="Fill Rate"
            value={monitoring.total_orders > 0
              ? `${((monitoring.filled_orders / monitoring.total_orders) * 100).toFixed(0)}%`
              : '—'}
            color={monitoring.filled_orders / Math.max(1, monitoring.total_orders) > 0.85 ? 'green' : 'yellow'}
            sub={`${monitoring.filled_orders}/${monitoring.total_orders} orders`}
          />
          <MetricCard
            label="Rejection Rate"
            value={`${(monitoring.rejection_rate * 100).toFixed(1)}%`}
            color={monitoring.rejection_rate < 0.05 ? 'green' : monitoring.rejection_rate < 0.1 ? 'yellow' : 'red'}
            sub={`${monitoring.rejected_orders} rejected`}
          />
          <MetricCard
            label="Avg Latency"
            value={`${monitoring.average_latency_ms.toFixed(0)}ms`}
            color={monitoring.average_latency_ms < 50 ? 'green' : monitoring.average_latency_ms < 200 ? 'yellow' : 'red'}
            sub={`max ${monitoring.max_latency_ms.toFixed(0)}ms`}
          />
          <MetricCard
            label="Uptime"
            value={fmtUptime(monitoring.uptime_seconds)}
            color="blue"
            sub={`${monitoring.event_count} events`}
          />
        </div>
      )}

      {/* ── Onboarding Guide ─────────────────────────────────────────────────── */}
      {isSystemFresh && (
        <div className="bg-indigo-950/30 border border-indigo-800/50 rounded-lg p-4">
          <h3 className="text-sm font-semibold text-indigo-300 mb-3">Welcome — No trading data yet</h3>
          <p className="text-xs text-ink-muted mb-3">
            This dashboard shows live P&L, equity curve, and trade history once the engine has run.
          </p>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            {[
              { step: '1', title: 'Start the Agent', desc: 'Go to Engine → click Start Agent. The agent scans markets every 5 minutes during trading hours (9:15–15:20 IST).' },
              { step: '2', title: 'Run a Manual Scan', desc: 'Go to Signals → click Scan Signals to preview signals right now.' },
              { step: '3', title: 'Come back here', desc: 'After trades execute (paper mode), this dashboard populates with equity curve, P&L bars, and trade history.' },
            ].map(({ step, title, desc }) => (
              <div key={step} className="flex gap-3">
                <span className="w-6 h-6 rounded-full bg-indigo-700 text-indigo-100 flex items-center justify-center text-xs font-bold shrink-0 mt-0.5">{step}</span>
                <div>
                  <div className="text-xs font-semibold text-ink">{title}</div>
                  <div className="text-[11px] text-ink-faint mt-0.5">{desc}</div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* ── Recent Trades ────────────────────────────────────────────────────── */}
      <Card>
        <CardHeader
          title="Recent Trades"
          subtitle={`${recentTrades.slice(0, 10).length} shown`}
          action={
            <span className="text-xs text-ink-faint">{recentTrades.length} total</span>
          }
        />
        <Table
          columns={tradeColumns}
          rows={recentTrades.slice(0, 10)}
          keyFn={(r) => String(r.trade_id)}
          emptyMessage="No trades yet — start the agent or run a scan"
          compact
        />
      </Card>

    </div>
  )
}
