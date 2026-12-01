'use client'

import * as React from 'react'
import { LogIn, Send, ShieldCheck } from 'lucide-react'

import { TelegramLoginButton } from '@/components/auth/telegram-login-button'
import { Logo } from '@/components/brand/logo'
import { Button } from '@/components/ui/button'
import { AUTH_FA } from '@/lib/auth-copy'
import { shopId } from '@/lib/shop'
import {
  signInWithWidget,
  webLoginConfig,
  type TelegramWidgetUser,
  type WebLoginConfig,
} from '@/lib/session'

/**
 * What an ordinary browser sees instead of a wall of 401s.
 *
 * The same link opens the Mini App in Telegram and in Chrome. In Chrome there
 * is no Telegram identity, and the page says so in plain words and offers the
 * two honest ways forward: the official Login Widget (when the deployment has
 * linked its domain to the bot) and a link into the bot itself. There is no
 * "type your Telegram id" box - an id anybody can type proves nothing.
 *
 * Signing in does not navigate anywhere: the gate above re-renders the page
 * the visitor asked for, so a deep link to /payments/<id> lands on that
 * payment after sign-in, and nothing about the return path is ever read from
 * the URL.
 */
export function BrowserSignIn({ onSignedIn }: { onSignedIn: () => void }) {
  const [config, setConfig] = React.useState<WebLoginConfig | null | undefined>(undefined)
  const [phase, setPhase] = React.useState<'idle' | 'signing-in'>('idle')
  const [error, setError] = React.useState<string | null>(null)
  const isShop = shopId() !== null

  React.useEffect(() => {
    let alive = true
    void webLoginConfig().then((value) => {
      if (alive) setConfig(value)
    })
    return () => {
      alive = false
    }
  }, [])

  const handleAuth = React.useCallback(
    async (user: TelegramWidgetUser) => {
      setPhase('signing-in')
      setError(null)
      const outcome = await signInWithWidget(user)
      if (outcome === 'ok') {
        onSignedIn()
        return
      }
      setPhase('idle')
      setError(outcome === 'offline' ? AUTH_FA.signInOffline : AUTH_FA.signInRejected)
    },
    [onSignedIn],
  )

  const botLink = config?.botUsername ? `https://t.me/${encodeURIComponent(config.botUsername)}` : null

  return (
    <section
      aria-labelledby="browser-sign-in-title"
      className="mx-auto flex min-h-[80dvh] w-full max-w-md flex-col items-center justify-center gap-6 px-2 py-10 text-center"
    >
      <Logo className="h-10 w-auto" title="GeekVPN" />

      <div className="glass-clear w-full space-y-5 rounded-[20px] p-6">
        <div className="mx-auto flex size-14 items-center justify-center rounded-[16px] bg-[color:var(--soft-bg)]">
          <LogIn className="size-7" aria-hidden="true" />
        </div>
        <h1 id="browser-sign-in-title" className="text-xl font-extrabold leading-relaxed">
          {AUTH_FA.browserTitle}
        </h1>

        {isShop ? (
          <p className="text-sm leading-loose text-muted-foreground">{AUTH_FA.shopInBrowser}</p>
        ) : (
          <>
            <p className="text-sm leading-loose text-muted-foreground">{AUTH_FA.browserLead}</p>

            {config === undefined ? (
              <p role="status" className="text-xs text-muted-foreground">
                {AUTH_FA.checking}
              </p>
            ) : null}

            {config?.loginWidgetEnabled && config.botUsername ? (
              <div className="space-y-2">
                <h2 className="text-sm font-bold">{AUTH_FA.signInCta}</h2>
                {phase === 'signing-in' ? (
                  <p role="status" aria-live="polite" className="text-sm">
                    {AUTH_FA.signingIn}
                  </p>
                ) : (
                  <TelegramLoginButton botUsername={config.botUsername} onAuth={handleAuth} />
                )}
              </div>
            ) : null}

            {config !== undefined && !config?.loginWidgetEnabled ? (
              <p className="text-xs leading-loose text-muted-foreground">{AUTH_FA.widgetUnavailable}</p>
            ) : null}

            {error ? (
              <p role="alert" className="rounded-[12px] bg-destructive-soft p-3 text-sm leading-loose text-destructive-ink">
                {error}
              </p>
            ) : null}
          </>
        )}

        {botLink ? (
          <Button asChild variant="secondary" full>
            <a href={botLink} rel="noopener noreferrer">
              <Send aria-hidden="true" />
              {AUTH_FA.openInTelegram}
            </a>
          </Button>
        ) : null}
      </div>

      <p className="flex max-w-sm items-start gap-2 text-start text-xs leading-loose text-muted-foreground">
        <ShieldCheck className="mt-1 size-4 shrink-0" aria-hidden="true" />
        <span>{AUTH_FA.privacyNote}</span>
      </p>
    </section>
  )
}
