// Dashboard authentication.
//
// Primary path (2026-12-07 redesign): a one-time password login exchanges for a
// signed, HttpOnly session COOKIE issued by the backend (POST /auth/login). The
// browser then sends that cookie automatically on every API call and on the
// WebSocket handshake — nothing is stored in JS, so an XSS cannot read it, and
// the raw 64-char control-plane token never reaches the browser. The cookie is
// long-lived and stateless (signed, not server-stored), so it survives reloads
// AND backend restarts: you sign in once per device.
//
// Legacy path (kept for API scripts / pre-session setups): a bearer token in
// localStorage, still sent as `Authorization: Bearer` when present. It must
// NEVER be seeded from a VITE_* env var (Vite inlines those into the bundle).

const BASE = import.meta.env.VITE_API_URL ?? '/api'
const LEGACY_TOKEN_KEY = 'trading_api_token'

// ─── Legacy bearer token (optional) ──────────────────────────────────────────
export function getApiToken(): string {
  try {
    return localStorage.getItem(LEGACY_TOKEN_KEY) ?? ''
  } catch {
    return ''
  }
}

export function setApiToken(token: string): void {
  try {
    if (token) localStorage.setItem(LEGACY_TOKEN_KEY, token)
    else localStorage.removeItem(LEGACY_TOKEN_KEY)
  } catch {
    /* storage unavailable (private mode) */
  }
}

// ─── Session state (observable) ──────────────────────────────────────────────
type Listener = (authed: boolean) => void
const listeners = new Set<Listener>()
let _authed = true // optimistic until checkSession() corrects it
let _authRequired = true

export function isAuthed(): boolean {
  return _authed
}

export function authRequired(): boolean {
  return _authRequired
}

export function onAuthChange(fn: Listener): () => void {
  listeners.add(fn)
  return () => {
    listeners.delete(fn)
  }
}

function setAuthed(v: boolean): void {
  if (v !== _authed) {
    _authed = v
    listeners.forEach((fn) => fn(v))
  }
}

/** Called by the API client when any request comes back 401, so the app can
 *  drop to the login screen immediately (session expired / not yet signed in). */
export function markUnauthenticated(): void {
  setAuthed(false)
}

export interface SessionInfo {
  authenticated: boolean
  auth_required: boolean
  login_configured?: boolean
}

export async function checkSession(): Promise<SessionInfo> {
  try {
    const r = await fetch(`${BASE}/auth/session`, { credentials: 'include' })
    if (!r.ok) {
      _authRequired = true
      setAuthed(false)
      return { authenticated: false, auth_required: true }
    }
    const info = (await r.json()) as SessionInfo
    _authRequired = info.auth_required
    // When auth is disabled server-side, treat as authenticated.
    setAuthed(info.authenticated || !info.auth_required)
    return info
  } catch {
    _authRequired = true
    setAuthed(false)
    return { authenticated: false, auth_required: true }
  }
}

export async function login(password: string): Promise<boolean> {
  try {
    const r = await fetch(`${BASE}/auth/login`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password }),
    })
    if (r.ok) {
      setAuthed(true)
      return true
    }
    return false
  } catch {
    return false
  }
}

export async function logout(): Promise<void> {
  try {
    await fetch(`${BASE}/auth/logout`, { method: 'POST', credentials: 'include' })
  } catch {
    /* ignore */
  }
  setApiToken('') // also drop any legacy bearer token
  setAuthed(false)
}
