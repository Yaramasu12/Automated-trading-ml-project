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
      <div className="min-h-screen flex items-center justify-center bg-gray-950 text-gray-500 text-sm">
        Connecting…
      </div>
    )
  }

  if (!required || authed) {
    return <>{children}</>
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-gray-950 px-4">
      <form
        onSubmit={submit}
        className="w-full max-w-sm bg-gray-900 border border-gray-800 rounded-xl p-6 space-y-4 shadow-xl"
      >
        <div>
          <h1 className="text-lg font-semibold text-gray-100">Trading Dashboard</h1>
          <p className="text-xs text-gray-500 mt-1">
            Enter the dashboard password to access the control plane.
          </p>
        </div>
        <input
          type="password"
          autoFocus
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          placeholder="Password"
          className="w-full bg-black/40 border border-gray-700 rounded-lg px-3 py-2 text-sm text-gray-100 outline-none focus:border-brand-green"
        />
        {error && <div className="text-xs text-brand-red">{error}</div>}
        <button
          type="submit"
          disabled={busy || !password}
          className="w-full bg-brand-green/90 hover:bg-brand-green text-black font-medium rounded-lg px-3 py-2 text-sm transition-colors disabled:opacity-50"
        >
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
        <p className="text-[10px] text-gray-600 leading-relaxed">
          Your session is kept as a secure, HttpOnly cookie on this device, so you won't need to
          sign in again on this browser. Use the API token as the password if you haven't set
          DASHBOARD_PASSWORD yet.
        </p>
      </form>
    </div>
  )
}
