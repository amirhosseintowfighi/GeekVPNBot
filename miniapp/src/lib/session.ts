'use client'

/**
 * Who is asking, for every request the Mini App makes.
 *
 * Three ways in, and the page has to know which one it is in:
 *
 * - **Telegram.** The webview hands us signed initData. Each call carries it as
 *   `Authorization: tma <initData>`, and the server re-checks the signature.
 *   Telegram never refreshes initData while the Mini App stays open, and the
 *   server accepts it per request for only fifteen minutes - so a customer who
 *   left for their banking app and came back found every screen failing. When
 *   that happens the same initData (still inside the 24-hour login window) is
 *   exchanged once for an ordinary access/refresh pair, kept in memory only,
 *   and the rest of the visit uses that.
 * - **A reseller's shop in Telegram.** The same, except the shop's own bot
 *   signed the initData and the platform's login route cannot check it, so
 *   there is no exchange: an expired shop visit is told to reopen.
 * - **An ordinary browser.** No initData at all. The customer signs in with
 *   Telegram's Login Widget and the server answers with HttpOnly cookies the
 *   page never sees (`/api/v1/auth/web/*`); requests then go out with no
 *   Authorization header and the browser attaches the cookie itself.
 *
 * Nothing here ever reads identity from `initDataUnsafe` or from anything the
 * visitor typed. Every path ends at a signature the server verifies.
 */

import { shopId } from '@/lib/shop'
import { getInitData } from '@/lib/telegram'

export type AuthMode = 'telegram' | 'browser'

/** Fired when no credential is left: the gate swaps the page for the sign-in screen. */
export const SIGNED_OUT_EVENT = 'geekvpn:signed-out'

const BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? ''

export const WEB_AUTH = {
  config: '/api/v1/auth/web/config',
  widget: '/api/v1/auth/web/telegram-widget',
  refresh: '/api/v1/auth/web/refresh',
  logout: '/api/v1/auth/web/logout',
} as const

const MINI_APP_LOGIN = '/api/v1/auth/telegram/mini-app'
const TOKEN_REFRESH = '/api/v1/auth/refresh'

export function authMode(): AuthMode {
  return getInitData() ? 'telegram' : 'browser'
}

// -- Telegram: the in-memory pair, after the first 401 ---------------------

interface MemoryPair {
  access: string
  refresh: string
}

/** Memory only. A webview that is closed takes it with it, which is the point. */
let memoryPair: MemoryPair | null = null
let exchangeFailed = false

/** In-flight renewals are shared, so five screens failing at once refresh once. */
let pending: Promise<boolean> | null = null

export function authorizationHeader(): Record<string, string> {
  if (authMode() === 'browser') return {}
  if (memoryPair) return { Authorization: `Bearer ${memoryPair.access}` }
  // `tma` is the scheme Telegram documents for Mini App init data.
  return { Authorization: `tma ${getInitData()}` }
}

async function postJson(path: string, body?: unknown): Promise<Response | null> {
  try {
    return await fetch(`${BASE_URL}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: 'same-origin',
      cache: 'no-store',
    })
  } catch {
    return null
  }
}

async function renewTelegram(): Promise<boolean> {
  // A shop's initData is signed by the shop's bot; only the per-request path
  // knows how to check it, so there is nothing to exchange it for.
  if (shopId() || exchangeFailed) return false

  if (memoryPair) {
    const rotated = await postJson(TOKEN_REFRESH, { refresh_token: memoryPair.refresh })
    if (rotated?.ok) {
      // camelCase on the way out, like every API model (base_schema.py).
      const body = (await rotated.json()) as { accessToken: string; refreshToken: string }
      memoryPair = { access: body.accessToken, refresh: body.refreshToken }
      return true
    }
    memoryPair = null
  }

  const login = await postJson(MINI_APP_LOGIN, { init_data: getInitData() })
  if (!login?.ok) {
    // Older than a day, or the account was suspended: asking again on every
    // request would only hammer the login limiter.
    exchangeFailed = true
    return false
  }
  const body = (await login.json()) as {
    tokens: { accessToken: string; refreshToken: string }
  }
  memoryPair = { access: body.tokens.accessToken, refresh: body.tokens.refreshToken }
  return true
}

async function renewBrowser(): Promise<boolean> {
  const response = await postJson(WEB_AUTH.refresh)
  return response?.ok ?? false
}

/**
 * Try once to get a working credential after a 401.
 *
 * True means "retry the request". False means there is nothing left to try,
 * and the sign-in (or reopen) screen is shown.
 */
export function renewSession(): Promise<boolean> {
  if (!pending) {
    pending = (authMode() === 'browser' ? renewBrowser() : renewTelegram()).finally(() => {
      pending = null
    })
  }
  return pending
}

export function announceSignedOut(): void {
  if (typeof window === 'undefined') return
  window.dispatchEvent(new Event(SIGNED_OUT_EVENT))
}

// -- browser sign-in and sign-out ------------------------------------------

export interface WebLoginConfig {
  loginWidgetEnabled: boolean
  botUsername: string | null
}

export async function webLoginConfig(): Promise<WebLoginConfig | null> {
  try {
    const response = await fetch(`${BASE_URL}${WEB_AUTH.config}`, { cache: 'no-store' })
    if (!response.ok) return null
    return (await response.json()) as WebLoginConfig
  } catch {
    return null
  }
}

/** The fields Telegram's widget hands to its `data-onauth` callback. */
export interface TelegramWidgetUser {
  id: number
  first_name?: string
  last_name?: string
  username?: string
  photo_url?: string
  auth_date: number
  hash: string
}

export type SignInOutcome = 'ok' | 'rejected' | 'offline'

/**
 * Hand the widget's signed answer to the server, which checks the signature.
 *
 * The fields go through untouched and stringified, because the HMAC is over
 * their exact text: renaming or reformatting one breaks the signature.
 */
export async function signInWithWidget(user: TelegramWidgetUser): Promise<SignInOutcome> {
  const fields: Record<string, string> = {}
  for (const [key, value] of Object.entries(user)) {
    if (value !== undefined && value !== null) fields[key] = String(value)
  }
  const response = await postJson(WEB_AUTH.widget, fields)
  if (response === null) return 'offline'
  return response.ok ? 'ok' : 'rejected'
}

export async function signOutOfBrowser(): Promise<void> {
  await postJson(WEB_AUTH.logout)
  announceSignedOut()
}

/** For tests: forget the in-memory pair between cases. */
export function resetSessionForTests(): void {
  memoryPair = null
  exchangeFailed = false
  pending = null
}
