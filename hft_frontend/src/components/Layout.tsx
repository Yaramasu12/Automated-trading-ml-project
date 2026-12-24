import { clsx } from 'clsx'
import {
  CandlestickChart,
  BarChart2,
  BookOpen,
  Brain,
  ChevronRight,
  ChevronDown,
  LogOut,
  CircleDot,
  Cpu,
  GitBranch,
  Gauge,
  FlaskConical,
  LayoutDashboard,
  Newspaper,
  Power,
  Shield,
  Zap,
  Bot,
  Menu,
  X,
  MoreHorizontal,
  Waypoints,
  Target,
  ScrollText,
  Trophy,
  Sparkles,
  Users,
} from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { logout } from '../auth'
import { useStore } from '../store'
import type { NavView } from '../store'
import { execModeBadge } from './shared/Badge'
import { FreshnessBadge, StaleBanner } from './shared/Freshness'
import { useSharedWs } from '../ws'

interface NavItem {
  id: NavView
  label: string
  icon: ReactNode
  shortLabel?: string
  group?: string
}

const NAV: NavItem[] = [
  // ── Core ──────────────────────────────────────────────────────────────────
  { id: 'command-center', label: 'Command Center', shortLabel: 'Home', icon: <Gauge size={16} />, group: 'Core' },
  { id: 'research',     label: 'Research',     shortLabel: 'Research', icon: <FlaskConical size={16} />, group: 'Core' },
  { id: 'dashboard',    label: 'Dashboard',    shortLabel: 'Dash',     icon: <LayoutDashboard size={16} />, group: 'Core' },
  { id: 'engine',       label: 'Engine',       shortLabel: 'Agent',    icon: <Bot size={16} />,             group: 'Core' },
  { id: 'execution',    label: 'Execution',    shortLabel: 'Orders',   icon: <GitBranch size={16} />,       group: 'Core' },
  { id: 'account',      label: 'Account',      shortLabel: 'Account',  icon: <Cpu size={16} />,             group: 'Core' },
  // ── Trading ───────────────────────────────────────────────────────────────
  { id: 'signals',      label: 'Signals',      shortLabel: 'Signals',  icon: <Zap size={16} />,             group: 'Trading' },
  { id: 'strategies',   label: 'Strategies',   shortLabel: 'Strategy', icon: <BarChart2 size={16} />,       group: 'Trading' },
  { id: 'backtest',     label: 'Backtest',     shortLabel: 'Backtest', icon: <BookOpen size={16} />,        group: 'Trading' },
  { id: 'risk',         label: 'Risk',         shortLabel: 'Risk',     icon: <Shield size={16} />,          group: 'Trading' },
  { id: 'models',       label: 'Models',       shortLabel: 'Models',   icon: <Brain size={16} />,           group: 'Trading' },
  // ── AI Labs ───────────────────────────────────────────────────────────────
  { id: 'ai-lab',       label: 'AI Lab',       shortLabel: 'AI Lab',   icon: <Sparkles size={16} />,        group: 'AI Labs' },
  { id: 'ai-council',   label: 'AI Council',   shortLabel: 'Council',  icon: <Users size={16} />,           group: 'AI Labs' },
  { id: 'neural',       label: 'Neural Lab',   shortLabel: 'Neural',   icon: <Brain size={16} />,           group: 'AI Labs' },
  // ── Governance ────────────────────────────────────────────────────────────
  { id: 'goal-governor',label: 'Goal Gov.',    shortLabel: 'Goal',     icon: <Target size={16} />,          group: 'Governance' },
  { id: 'policies',     label: 'Policies',     shortLabel: 'Policies', icon: <ScrollText size={16} />,      group: 'Governance' },
  { id: 'traces',       label: 'Trace Replay', shortLabel: 'Traces',   icon: <Waypoints size={16} />,       group: 'Governance' },
  { id: 'tournament',   label: 'Tournament',   shortLabel: 'Contest',  icon: <Trophy size={16} />,          group: 'Governance' },
  { id: 'intelligence', label: 'Intel',        shortLabel: 'Intel',    icon: <Newspaper size={16} />,       group: 'Governance' },
]

const findNav = (id: NavView) => NAV.find(n => n.id === id)!

// Bottom tab bar: AI labs are first-class on mobile, with the rest in More.
const BOTTOM_TABS: NavItem[] = [
  findNav('command-center'),
  findNav('research'),
  findNav('dashboard'),
  findNav('ai-lab'),
  findNav('neural'),
]

// Group labels for sidebar sections
const GROUPS = ['Core', 'Trading', 'AI Labs', 'Governance']

function SidebarNavGroup({ group, items, activeView, navigate }: {
  group: string
  items: NavItem[]
  activeView: NavView
  navigate: (id: NavView) => void
}) {
  return (
    <div className="mb-1">
      <div className="px-3 pb-1.5 pt-3 text-[10px] font-semibold uppercase tracking-[.16em] text-ink-faint">{group}</div>
      {items.map((item) => (
        <button
          key={item.id}
          aria-current={activeView === item.id ? 'page' : undefined}
          onClick={() => navigate(item.id)}
          className={clsx(
            'w-full flex items-center gap-3 px-3 py-2 rounded-lg text-[13px] transition-colors',
            activeView === item.id
              ? 'primary-control'
              : 'text-gray-400 hover:text-gray-200 hover:bg-surface-elevated',
          )}
        >
          {item.icon}
          <span className="font-medium">{item.label}</span>
          {activeView === item.id && <ChevronRight size={11} className="ml-auto" />}
        </button>
      ))}
    </div>
  )
}

export function Layout({ children }: { children: ReactNode }) {
  const wsManager = useSharedWs()
  const [drawerOpen, setDrawerOpen] = useState(false)

  const activeView    = useStore((s) => s.activeView)
  const setActiveView = useStore((s) => s.setActiveView)
  const runtimeState  = useStore((s) => s.runtimeState)
  const monitoring    = useStore((s) => s.monitoring)
  const liveFeed      = useStore((s) => s.liveFeed)

  const mode        = runtimeState?.execution_mode ?? '...'
  const killActive  = runtimeState?.kill_switch_active ?? false
  const current = findNav(activeView)
  const [openGroup, setOpenGroup] = useState<string | null>(null)
  const marketStatus = liveFeed?.freshness?.market_status ?? null

  function toggleKillSwitch() {
    wsManager?.send({ action: 'kill_switch', active: !killActive })
  }

  function navigate(id: NavView) {
    setOpenGroup(null)
    setActiveView(id)
    setDrawerOpen(false)
  }

  return (
    <div className="workspace flex h-dvh overflow-hidden">

      {drawerOpen && (
        <div
          className="md:hidden fixed inset-0 z-40 bg-black/60 backdrop-blur-sm"
          onClick={() => setDrawerOpen(false)}
        />
      )}
      <aside
        aria-hidden={!drawerOpen}
        className={clsx(
          'md:hidden fixed top-0 left-0 h-full w-64 z-50 flex flex-col',
          !drawerOpen && 'invisible',
          'bg-surface-card border-r border-surface-border shadow-2xl',
          'transition-transform duration-300 ease-in-out',
          drawerOpen ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        <div className="px-4 py-4 border-b border-surface-border flex items-center justify-between">
          <div className="flex items-center gap-2">
            <div className="w-9 h-9 rounded-xl primary-control flex items-center justify-center">
              <CandlestickChart size={22} />
            </div>
            <div>
              <div className="text-base tracking-tight font-bold text-ink leading-none">AI Trading</div>
              <div className="text-[10px] text-gray-500 mt-0.5">Angel One · NSE/BSE</div>
            </div>
          </div>
          <button
            aria-label="Close menu"
            onClick={() => setDrawerOpen(false)}
            className="p-1.5 rounded-md text-gray-400 hover:text-gray-200 hover:bg-surface-elevated"
          >
            <X size={16} />
          </button>
        </div>

        <nav className="flex-1 px-3 py-2 overflow-y-auto">
          {GROUPS.map((group) => (
            <SidebarNavGroup
              key={group}
              group={group}
              items={NAV.filter(n => n.group === group)}
              activeView={activeView}
              navigate={navigate}
            />
          ))}
        </nav>

        <div className="px-4 py-4 border-t border-surface-border space-y-3">
          <div className="flex items-center justify-between">
            <span className="text-xs text-ink-faint">Connection</span>
            <FreshnessBadge />
          </div>
          <div className="flex items-center justify-between">
            <span className="text-xs text-ink-faint">Mode</span>
            {execModeBadge(mode)}
          </div>
          <button
            onClick={() => { toggleKillSwitch(); setDrawerOpen(false) }}
            className={clsx(
              'w-full flex items-center justify-center gap-2 py-2.5 rounded-md text-sm font-semibold border transition-all',
              killActive
                ? 'bg-brand-red/20 border-brand-red/50 text-brand-red'
                : 'bg-surface-elevated border-surface-border text-gray-400',
            )}
          >
            <Power size={14} />
            {killActive ? 'KILL SWITCH ACTIVE' : 'Kill Switch OFF'}
          </button>
        </div>
          <button className="flex items-center justify-center gap-2 border-t border-surface-border p-3 text-sm"
                  onClick={() => void logout().then(() => window.location.reload())}>
            <LogOut size={15} /> Sign out
          </button>
      </aside>

      {/* ── MAIN CONTENT AREA ────────────────────────────────────────────────── */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* Top status bar */}
        <header className="h-[72px] flex-shrink-0 flex items-center justify-between gap-3 px-4 border-b border-surface-border relative z-30 bg-surface-card">
          <div className="flex items-center gap-3 min-w-0">
            <button
              className="md:hidden p-1.5 -ml-1 rounded-md text-ink-muted hover:text-ink active:bg-surface-elevated"
              onClick={() => setDrawerOpen(true)}
              aria-label="Open menu"
            >
              <Menu size={18} />
            </button>
            <button aria-label="Command Center" onClick={() => navigate('command-center')} className="hidden items-center gap-2 md:flex">
              <span className="primary-control grid h-9 w-9 place-items-center rounded-xl">
                <CandlestickChart size={21} />
              </span>
              <span className="hidden text-lg font-bold tracking-tight xl:inline">AI Trading</span>
            </button>
            <div className="min-w-0 md:hidden">
              <div className="truncate text-sm font-semibold">{current.label}</div>
            </div>
            <nav aria-label="Workspace" className="hidden items-center gap-1 md:flex"
                 onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) setOpenGroup(null) }}
                 onKeyDown={e => { if (e.key === 'Escape') setOpenGroup(null) }}>
              {GROUPS.map(group => (
                <div key={group} className="relative">
                  <button aria-expanded={openGroup === group}
                          onClick={() => setOpenGroup(openGroup === group ? null : group)}
                          className={clsx('flex items-center gap-1 rounded-full px-2 py-2 text-xs font-semibold lg:px-4 lg:text-sm',
                            current.group === group ? 'bg-[#dcecd9] text-brand-green' : 'text-ink-muted hover:bg-surface-elevated')}>
                    {group === 'Core' ? 'Workspace' : group} <ChevronDown size={13} />
                  </button>
                  {openGroup === group && (
                    <div className="absolute left-0 top-full mt-2 w-56 rounded-2xl border border-surface-border bg-surface-card p-2 shadow-xl">
                      <SidebarNavGroup group={group} items={NAV.filter(item => item.group === group)}
                                       activeView={activeView} navigate={navigate} />
                    </div>
                  )}
                </div>
              ))}
            </nav>
          </div>

          <div className="flex items-center gap-2">
            <div className="hidden 2xl:flex items-center gap-1.5 text-[11px] text-ink-faint font-mono">
                <CircleDot
                  size={9}
                  className={monitoring?.status === 'HEALTHY' ? 'text-brand-green' : 'text-brand-yellow'}
                />
                <span>{monitoring?.status ?? 'CONNECTING'}</span>
                <span className="text-surface-border-strong">·</span>
                <span>{monitoring?.average_latency_ms != null ? `${monitoring.average_latency_ms.toFixed(1)}ms` : '—'}</span>
            </div>
            {marketStatus && (
              <span className="hidden 2xl:inline text-[11px] text-ink-muted font-mono">{marketStatus}</span>
            )}
            <FreshnessBadge />
            <div className="hidden lg:block scale-95 origin-right">{execModeBadge(mode)}</div>
            <button
              onClick={toggleKillSwitch}
              className={clsx(
                'flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-semibold border transition-all',
                killActive
                  ? 'bg-brand-red/20 border-brand-red/50 text-brand-red'
                  : 'bg-brand-red/10 border-brand-red/50 text-brand-red hover:bg-brand-red/20',
              )}
              aria-label={killActive ? 'Kill switch active' : 'Halt all new entries'}
              title={killActive ? 'Kill switch is ACTIVE — no new entries' : 'Halt all new entries'}
            >
              <Power size={12} />
              <span className="hidden sm:inline">{killActive ? 'KILL ACTIVE' : 'Kill Switch'}</span>
            </button>
            <button className="hidden rounded-full border border-surface-border p-2 hover:bg-surface-elevated md:block"
                    title="Sign out" aria-label="Sign out"
                    onClick={() => void logout().then(() => window.location.reload())}>
              <LogOut size={16} />
            </button>
          </div>
        </header>
        <div className="hidden items-center justify-between border-b border-surface-border bg-surface-card px-6 py-2 text-xs text-ink-muted md:flex">
          <div className="flex items-center gap-2">
            <span>Angel One</span><ChevronRight size={12} />
            <span>{current.group}</span><ChevronRight size={12} />
            <strong className="text-ink">{current.label}</strong>
          </div>
          <div className="flex items-center gap-3">
            {monitoring && <span>Orders {monitoring.total_orders}</span>}
            <span className="xl:hidden">{monitoring?.status ?? 'CONNECTING'}</span>
          </div>
        </div>

        {/* Page content */}
        <main className="min-h-0 flex-1 overflow-y-auto px-4 pt-5 pb-24 md:px-8 md:py-7">
          <StaleBanner className="mb-4" />
          <div className="mx-auto max-w-[1600px]">{children}</div>
        </main>
      </div>

      {/* ── MOBILE BOTTOM TAB BAR ────────────────────────────────────────────── */}
      <nav className="md:hidden fixed bottom-0 left-0 right-0 z-30 bg-surface-card border-t border-surface-border">
        <div className="flex items-center justify-around px-1 py-1 safe-area-bottom">
          {BOTTOM_TABS.map((item) => (
            <button
              key={item.id}
              aria-current={activeView === item.id ? 'page' : undefined}
              onClick={() => navigate(item.id)}
              className={clsx(
                'flex flex-col items-center gap-0.5 px-0.5 py-2 rounded-lg transition-colors min-w-0 flex-1',
                activeView === item.id
                  ? 'text-brand-gold bg-brand-green/10'
                  : 'text-gray-500 active:bg-surface-elevated',
              )}
            >
              {item.icon}
              <span className="text-[10px] font-medium truncate">{item.shortLabel ?? item.label}</span>
            </button>
          ))}
          <button
            onClick={() => setDrawerOpen(true)}
            className={clsx(
              'flex flex-col items-center gap-0.5 px-0.5 py-2 rounded-lg transition-colors min-w-0 flex-1',
              !BOTTOM_TABS.find(t => t.id === activeView)
                ? 'text-brand-gold bg-brand-green/10'
                : 'text-gray-500 active:bg-surface-elevated',
            )}
          >
            <MoreHorizontal size={16} />
            <span className="text-[9px] font-medium">More</span>
          </button>
        </div>
      </nav>

    </div>
  )
}
