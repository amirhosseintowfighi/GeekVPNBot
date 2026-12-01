'use client'

import * as React from 'react'
import { Clock } from 'lucide-react'
import { useSWRConfig } from 'swr'

import { BrowserSignIn } from '@/components/auth/browser-sign-in'
import { Button } from '@/components/ui/button'
import { api, ApiError } from '@/lib/api'
import { AUTH_FA } from '@/lib/auth-copy'
import { SIGNED_OUT_EVENT, authMode } from '@/lib/session'
import { getWebApp } from '@/lib/telegram'

type Status = 'checking' | 'in' | 'browser-out' | 'telegram-expired'

/**
 * Decides, once on the client, whether the app or a sign-in screen is drawn.
 *
 * The server cannot know - Telegram's initData exists only in the webview - so
 * the first paint is a neutral placeholder on both sides and the decision is
 * made after hydration. Inside Telegram the app is drawn at once; the
 * signature is checked by the server on the first request, as it always was.
 * In a browser one request finds out whether a session cookie exists.
 *
 * Afterwards it listens for the API client giving up (`SIGNED_OUT_EVENT`): a
 * browser session that ended, or a Telegram visit too old to renew. Either way
 * the customer gets a screen that says what happened and what to do, not a
 * page of identical "something went wrong" cards.
 */
export function AuthGate({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = React.useState<Status>('checking')
  const { mutate } = useSWRConfig()

  React.useEffect(() => {
    const mode = authMode()
    const onSignedOut = () => setStatus(mode === 'browser' ? 'browser-out' : 'telegram-expired')
    window.addEventListener(SIGNED_OUT_EVENT, onSignedOut)

    if (mode === 'telegram') {
      setStatus('in')
    } else {
      api
        .profile()
        .then(() => setStatus('in'))
        .catch((error: unknown) => {
          // Only "not signed in" means not signed in. Offline or a 500 still
          // draws the app, whose screens have their own error and retry.
          setStatus(error instanceof ApiError && error.status === 401 ? 'browser-out' : 'in')
        })
    }
    return () => window.removeEventListener(SIGNED_OUT_EVENT, onSignedOut)
  }, [])

  const signedIn = React.useCallback(() => {
    setStatus('in')
    // Anything fetched while signed out holds a 401; ask again for all of it.
    void mutate(() => true, undefined, { revalidate: true })
  }, [mutate])

  if (status === 'checking') {
    return (
      <div role="status" aria-live="polite" className="flex min-h-[60dvh] items-center justify-center">
        <span className="text-sm text-muted-foreground">{AUTH_FA.checking}</span>
      </div>
    )
  }
  if (status === 'browser-out') return <BrowserSignIn onSignedIn={signedIn} />
  if (status === 'telegram-expired') return <TelegramExpired />
  return <>{children}</>
}

function TelegramExpired() {
  return (
    <section
      aria-labelledby="telegram-expired-title"
      className="mx-auto flex min-h-[70dvh] max-w-md flex-col items-center justify-center gap-4 px-4 text-center"
    >
      <div className="glass-clear flex size-16 items-center justify-center rounded-[18px]">
        <Clock className="size-7" aria-hidden="true" />
      </div>
      <h1 id="telegram-expired-title" className="text-lg font-extrabold">
        {AUTH_FA.telegramExpiredTitle}
      </h1>
      <p className="text-sm leading-loose text-muted-foreground">{AUTH_FA.telegramExpiredLead}</p>
      <Button variant="secondary" onClick={() => getWebApp()?.close()}>
        {AUTH_FA.closeAndReopen}
      </Button>
    </section>
  )
}
