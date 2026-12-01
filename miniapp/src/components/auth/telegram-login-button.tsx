'use client'

import * as React from 'react'

import { AUTH_FA } from '@/lib/auth-copy'
import type { TelegramWidgetUser } from '@/lib/session'

/**
 * Telegram's official Login Widget, mounted into this component.
 *
 * The widget is a script that replaces itself with an iframe from
 * oauth.telegram.org; pressing it opens Telegram's own confirmation window and
 * hands the signed answer to `data-onauth`. The JS-callback mode is used rather
 * than `data-auth-url`: the answer never travels in a URL, so it cannot leak
 * through history, a Referer or a proxy log, and there is no redirect target
 * for anybody to tamper with.
 *
 * The callback is a uniquely named global because that is the only interface
 * the widget offers; it is removed again on unmount.
 */
export function TelegramLoginButton({
  botUsername,
  onAuth,
}: {
  botUsername: string
  onAuth: (user: TelegramWidgetUser) => void
}) {
  const container = React.useRef<HTMLDivElement>(null)
  const [state, setState] = React.useState<'loading' | 'ready' | 'failed'>('loading')
  const latest = React.useRef(onAuth)
  latest.current = onAuth

  React.useEffect(() => {
    const host = container.current
    if (!host) return
    const name = `__geekvpnTelegramAuth_${Math.random().toString(36).slice(2)}`
    const globals = window as unknown as Record<string, unknown>
    globals[name] = (user: TelegramWidgetUser) => latest.current(user)

    const script = document.createElement('script')
    script.src = 'https://telegram.org/js/telegram-widget.js?22'
    script.async = true
    script.setAttribute('data-telegram-login', botUsername)
    script.setAttribute('data-size', 'large')
    script.setAttribute('data-radius', '12')
    script.setAttribute('data-userpic', 'false')
    script.setAttribute('data-onauth', `${name}(user)`)
    script.onload = () => setState('ready')
    script.onerror = () => setState('failed')
    host.appendChild(script)

    return () => {
      delete globals[name]
      host.replaceChildren()
    }
  }, [botUsername])

  return (
    <div className="flex flex-col items-center gap-2">
      {/* The widget's iframe lands here. Telegram draws its own label on it. */}
      <div ref={container} className="flex min-h-[48px] justify-center" />
      <p role="status" aria-live="polite" className="text-center text-xs leading-loose text-muted-foreground">
        {state === 'loading' ? AUTH_FA.widgetLoading : null}
        {state === 'failed' ? AUTH_FA.widgetFailedToLoad : null}
        {state === 'ready' ? AUTH_FA.widgetPopupHint : null}
      </p>
    </div>
  )
}
