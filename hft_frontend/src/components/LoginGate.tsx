import { ArrowRight, CandlestickChart, Eye, EyeOff, LockKeyhole, ShieldCheck } from 'lucide-react'
import { useEffect, useState } from 'react'

import { authRequired, checkSession, isAuthed, login, onAuthChange } from '../auth'

/**
 * Gates the whole app behind a one-time password login (2026-12-07 redesign).
 *
 * On mount it asks the backend (GET /auth/session) whether auth is required and
 * whether this browser's session cookie is already valid. If auth is disabled
 * server-side, or a valid session cookie is present, it renders the app. Any
 * API 401 later (expired session) flips `isAuthed()` via markUnauthenticated()
 * and drops back here — so the dashboard never again silently shows failed
 * panels behind a green badge.
 */
export function LoginGate({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(false)
  const [authed, setAuthed] = useState(isAuthed())
  const [required, setRequired] = useState(authRequired())
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [visible, setVisible] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let mounted = true
    checkSession().then((info) => {
      if (!mounted) return
      setRequired(info.auth_required)
      setAuthed(info.authenticated || !info.auth_required)
      setReady(true)
    })
    const off = onAuthChange((a) => setAuthed(a))
    return () => {
      mounted = false
      off()
    }
  }, [])

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    const ok = await login(password)
    setBusy(false)
    if (ok) {
      setPassword('')
      setAuthed(true)
    } else {
      setError('Incorrect password.')
    }
  }

  if (!ready) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-surface text-ink-muted text-sm">
        Connecting…
      </div>
    )
  }

  if (!required || authed) {
    return <>{children}</>
  }

  return (
    <main className="grid min-h-dvh bg-surface-card lg:grid-cols-2">
      <div className="flex flex-col px-6 py-8 sm:px-12 lg:p-14">
        <div className="flex items-center gap-3 text-xl font-bold tracking-tight">
          <span className="primary-control grid h-10 w-10 place-items-center rounded-xl">
            <CandlestickChart size={24} />
          </span>
          AI Trading
        </div>
        <form onSubmit={submit} className="mx-auto my-auto w-full max-w-sm py-12">
          <h1 className="display-title mb-3 text-5xl sm:text-6xl">Welcome back</h1>
          <p className="mb-9 text-base text-ink-muted">Sign in to your trading workspace.</p>
          <label htmlFor="password" className="text-sm font-medium">Dashboard password</label>
          <div className="mt-2 flex items-center rounded-xl border border-surface-border-strong bg-surface-inset shadow-inner px-3 focus-within:border-brand-green focus-within:ring-2 focus-within:ring-brand-green/25">
            <LockKeyhole size={17} className="text-ink-faint" />
            <input
              id="password"
              type={visible ? 'text' : 'password'}
              autoFocus
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="Enter password"
              className="min-w-0 flex-1 bg-transparent px-3 py-3.5 text-base outline-none placeholder:text-ink-faint"
            />
            <button type="button" aria-label={visible ? 'Hide password' : 'Show password'}
                    onClick={() => setVisible(!visible)} className="p-1 text-ink-muted hover:text-ink">
              {visible ? <EyeOff size={18} /> : <Eye size={18} />}
            </button>
          </div>
          {error && <div role="alert" className="mt-2 text-sm text-brand-red">{error}</div>}
          <button
            type="submit"
            disabled={busy || !password}
            className="mt-5 flex w-full items-center justify-center gap-2 rounded-xl primary-control py-3.5 text-sm font-semibold disabled:cursor-not-allowed"
          >
            {busy ? 'Signing in...' : 'Sign in'} <ArrowRight size={17} />
          </button>
          <div className="mt-6 flex items-start gap-2 border-t border-surface-border pt-5 text-xs leading-relaxed text-ink-muted">
            <ShieldCheck size={16} className="mt-0.5 shrink-0 text-brand-green" />
            <p>Your session stays on this device until you sign out or it expires.</p>
          </div>
          <details className="mt-3 text-xs text-ink-muted">
            <summary className="cursor-pointer hover:text-ink">Which password should I use?</summary>
            <p className="mt-2 leading-relaxed">Use your API token if you have not set DASHBOARD_PASSWORD.</p>
          </details>
        </form>
        <div className="mt-auto flex justify-between text-xs font-medium tracking-wide text-ink-faint">
          <span>Angel One</span>
          <span>NSE / BSE</span>
        </div>
      </div>
      <div className="market-art relative m-4 hidden overflow-hidden rounded-[32px] lg:block" aria-hidden="true">
        <MarketSculpture />
      </div>
    </main>
  )
}

// Decorative isometric candlesticks, independent of market data.
function MarketSculpture() {
  const candles = [
    { x: 90, y: 382, height: 78 },
    { x: 171, y: 315, height: 110 },
    { x: 252, y: 352, height: 65, light: true },
    { x: 333, y: 227, height: 153 },
    { x: 414, y: 193, height: 103, light: true },
    { x: 495, y: 90, height: 162 },
  ]

  return (
    <svg viewBox="0 0 590 590" className="absolute inset-0 m-auto w-full">
      <defs>
        <linearGradient id="jade">
          <stop stopColor="#397359" />
          <stop offset=".48" stopColor="#135637" />
          <stop offset=".51" stopColor="#0c412b" />
          <stop offset="1" stopColor="#04271c" />
        </linearGradient>
        <linearGradient id="lime">
          <stop stopColor="#f5ffb5" />
          <stop offset=".48" stopColor="#d1ef72" />
          <stop offset=".51" stopColor="#a4c44d" />
          <stop offset="1" stopColor="#7f9e3c" />
        </linearGradient>
        <linearGradient id="plinth" x2="0" y2="1">
          <stop stopColor="#ffffec" />
          <stop offset="1" stopColor="#b3cb99" />
        </linearGradient>
        <filter id="shade" x="-50%" y="-50%" width="200%" height="200%">
          <feGaussianBlur stdDeviation="13" />
        </filter>
      </defs>
      {[198, 240, 282, 324].map(r => (
        <circle key={r} cx="295" cy="298" r={r} fill="none" stroke="#ffffff88" />
      ))}
      <g transform="rotate(-20 295 400)">
        <ellipse cx="305" cy="455" rx="255" ry="55" fill="#29491c" opacity=".38" filter="url(#shade)" />
        <rect x="30" y="344" width="530" height="106" rx="53" fill="#91a97c" />
        <rect x="30" y="329" width="530" height="106" rx="53" fill="url(#plinth)" stroke="#ffffeb" />
      </g>
      {candles.map(({ x, y, height, light }) => (
        <g key={x} transform={`translate(${x} ${y})`}>
          <ellipse cy={height + 53} rx="27" ry="7" fill="#314725" opacity=".3" filter="url(#shade)" />
          <rect x="-4" y="-49" width="8" height={height + 100} rx="4" fill="url(#jade)" />
          <path fill={light ? 'url(#lime)' : 'url(#jade)'}
                d={`M-30 0 L0 15 30 0 V${height} l-30 15 -30-15 Z`} />
          <path d="M-30 0 0-15 30 0 0 15Z" fill={light ? '#f6ffb8' : '#66a77b'} />
          <rect x="-4" y="-49" width="8" height="50" rx="4" fill="url(#jade)" />
        </g>
      ))}
    </svg>
  )
}
