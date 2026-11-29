import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api } from '@/lib/api'
import {
  SIGNED_OUT_EVENT,
  WEB_AUTH,
  authMode,
  resetSessionForTests,
  signInWithWidget,
} from '@/lib/session'

/**
 * How the Mini App authenticates in each context it can be opened in.
 *
 * `fetch` is replaced by a scripted fake, so these assert exactly what goes on
 * the wire - which header, which retry - and never reach a network.
 */

type Call = { url: string; init: RequestInit }

function jsonResponse(status: number, body: unknown = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function scriptFetch(handler: (url: string, init: RequestInit) => Response): Call[] {
  const calls: Call[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init })
      return handler(url, init)
    }),
  )
  return calls
}

function headerOf(call: Call | undefined, name: string): string | undefined {
  return (call?.init.headers as Record<string, string> | undefined)?.[name]
}

function openInTelegram(initData: string): void {
  ;(window as unknown as { Telegram: unknown }).Telegram = {
    WebApp: { initData, initDataUnsafe: {} },
  }
}

function openInBrowser(): void {
  // telegram-web-app.js defines window.Telegram.WebApp in a plain browser
  // too, with an empty initData. That is the case that used to dead-end.
  openInTelegram('')
}

beforeEach(() => {
  resetSessionForTests()
  window.sessionStorage.clear()
  window.history.replaceState(null, '', '/')
})

afterEach(() => {
  vi.unstubAllGlobals()
  delete (window as unknown as { Telegram?: unknown }).Telegram
})

describe('which context the page is in', () => {
  it('is the browser when the SDK is loaded but carries no initData', () => {
    openInBrowser()
    expect(authMode()).toBe('browser')
  })

  it('is Telegram only with initData present', () => {
    openInTelegram('user=1&hash=x')
    expect(authMode()).toBe('telegram')
  })
})

describe('inside Telegram', () => {
  it('sends the initData as a tma credential', async () => {
    openInTelegram('signed-init-data')
    const calls = scriptFetch(() => jsonResponse(200, []))

    await api.faq()

    expect(headerOf(calls[0], 'Authorization')).toBe('tma signed-init-data')
  })

  it('swaps initData too old for per-request use for an access token, once', async () => {
    openInTelegram('signed-init-data')
    const calls = scriptFetch((url, init) => {
      if (url.endsWith('/api/v1/auth/telegram/mini-app')) {
        return jsonResponse(200, { tokens: { accessToken: 'acc-1', refreshToken: 'ref-1' } })
      }
      const auth = (init.headers as Record<string, string>).Authorization
      return auth === 'Bearer acc-1' ? jsonResponse(200, []) : jsonResponse(401)
    })

    await api.faq()
    await api.faq()

    const exchanges = calls.filter((c) => c.url.endsWith('/api/v1/auth/telegram/mini-app'))
    expect(exchanges).toHaveLength(1)
    expect(JSON.parse(exchanges[0]!.init.body as string)).toEqual({ init_data: 'signed-init-data' })
    expect(headerOf(calls[calls.length - 1], 'Authorization')).toBe('Bearer acc-1')
  })

  it('tells the page to show "reopen" when the initData cannot be exchanged', async () => {
    openInTelegram('day-old-init-data')
    scriptFetch(() => jsonResponse(401))
    const signedOut = vi.fn()
    window.addEventListener(SIGNED_OUT_EVENT, signedOut)

    await expect(api.faq()).rejects.toMatchObject({ status: 401 })

    expect(signedOut).toHaveBeenCalledTimes(1)
    window.removeEventListener(SIGNED_OUT_EVENT, signedOut)
  })

  it("never exchanges a shop's initData at the platform's login", async () => {
    window.history.replaceState(null, '', `/?shop=${'a'.repeat(32)}`)
    openInTelegram('shop-signed-init-data')
    const calls = scriptFetch(() => jsonResponse(401))

    await expect(api.faq()).rejects.toMatchObject({ status: 401 })

    expect(calls.some((c) => c.url.includes('/api/v1/auth/'))).toBe(false)
    expect(headerOf(calls[0], 'X-Shop')).toBe('a'.repeat(32))
  })
})

describe('in an ordinary browser', () => {
  it('sends no Authorization header and lets the cookie go by itself', async () => {
    openInBrowser()
    const calls = scriptFetch(() => jsonResponse(200, []))

    await api.faq()

    expect(headerOf(calls[0], 'Authorization')).toBeUndefined()
    expect(calls[0]!.init.credentials).toBe('same-origin')
  })

  it('refreshes the cookie session once on a 401 and retries', async () => {
    openInBrowser()
    let refreshed = false
    const calls = scriptFetch((url) => {
      if (url.endsWith(WEB_AUTH.refresh)) {
        refreshed = true
        return jsonResponse(200, { signedIn: true })
      }
      return refreshed ? jsonResponse(200, []) : jsonResponse(401)
    })

    await expect(api.faq()).resolves.toEqual([])

    expect(calls.map((c) => new URL(c.url, 'http://x').pathname)).toEqual([
      '/api/miniapp/faq',
      WEB_AUTH.refresh,
      '/api/miniapp/faq',
    ])
  })

  it('shows the sign-in screen when there is no session to refresh', async () => {
    openInBrowser()
    scriptFetch(() => jsonResponse(401))
    const signedOut = vi.fn()
    window.addEventListener(SIGNED_OUT_EVENT, signedOut)

    await expect(api.faq()).rejects.toMatchObject({ status: 401 })

    expect(signedOut).toHaveBeenCalledTimes(1)
    window.removeEventListener(SIGNED_OUT_EVENT, signedOut)
  })

  it('hands the widget answer to the server unchanged, as strings', async () => {
    openInBrowser()
    const calls = scriptFetch(() => jsonResponse(200, { signedIn: true }))

    const outcome = await signInWithWidget({
      id: 42,
      first_name: 'Amir',
      auth_date: 1700000000,
      hash: 'abc',
    })

    expect(outcome).toBe('ok')
    expect(calls[0]!.url.endsWith(WEB_AUTH.widget)).toBe(true)
    expect(JSON.parse(calls[0]!.init.body as string)).toEqual({
      id: '42',
      first_name: 'Amir',
      auth_date: '1700000000',
      hash: 'abc',
    })
  })

  it('reports a refused sign-in instead of pretending it worked', async () => {
    openInBrowser()
    scriptFetch(() => jsonResponse(401))
    expect(await signInWithWidget({ id: 1, auth_date: 1, hash: 'x' })).toBe('rejected')
  })
})
