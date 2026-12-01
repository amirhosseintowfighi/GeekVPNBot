/**
 * The HTTP client.
 *
 * One place that knows how to talk to the backend, so that authentication,
 * error shaping, and Persian error copy are decided once instead of at every
 * call site.
 *
 * Auth is decided in `session.ts`: Telegram initData (re-verified by the
 * backend on every request), an in-memory access token once that initData is
 * too old for per-request use, or - in an ordinary browser - an HttpOnly
 * session cookie the page cannot read. A 401 is renewed once and retried;
 * after that the sign-in screen takes over.
 */

import { shopId } from '@/lib/shop'
import { announceSignedOut, authorizationHeader, renewSession } from './session'
import type {
  CardPaymentDetails,
  CouponPreview,
  CryptoPaymentDetails,
  FaqSection,
  GatewayScreen,
  NotificationPreferences,
  PaymentMethodOption,
  PendingPayment,
  ProfileSummary,
  Quote,
  ReferralSummary,
  ServerStatusRow,
  Storefront,
  SubscriptionCard,
  TicketCard,
  TicketMessage,
  WalletSnapshot,
  WalletTransaction,
} from './types'

const BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? ''

/**
 * An error that already carries copy safe to show a customer.
 *
 * The backend returns a Persian `message_fa` for anything a user caused - a
 * rejected coupon, an insufficient balance. Anything else gets a generic
 * Persian message here, because a raw 500 or a stack trace must never reach
 * the screen.
 */
export class ApiError extends Error {
  readonly status: number
  readonly messageFa: string

  constructor(status: number, messageFa: string) {
    super(`API ${status}: ${messageFa}`)
    this.name = 'ApiError'
    this.status = status
    this.messageFa = messageFa
  }
}

const GENERIC_ERROR =
  '\u0645\u0634\u06a9\u0644\u06cc \u067e\u06cc\u0634 \u0622\u0645\u062f. \u0644\u0637\u0641\u0627\u064b \u062f\u0648\u0628\u0627\u0631\u0647 \u062a\u0644\u0627\u0634 \u06a9\u0646\u06cc\u062f.'

const OFFLINE_ERROR =
  '\u0627\u062a\u0635\u0627\u0644 \u0628\u0647 \u0627\u06cc\u0646\u062a\u0631\u0646\u062a \u0628\u0631\u0642\u0631\u0627\u0631 \u0646\u06cc\u0633\u062a.'

function send(path: string, init: RequestInit): Promise<Response> {
  return fetch(`${BASE_URL}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      // initData or an access token inside Telegram; nothing at all in a
      // browser, where the HttpOnly session cookie goes by itself.
      ...authorizationHeader(),
      // A reseller's shop: the server verifies the initData with that
      // shop's bot and serves that shop's prices. Absent in our own app.
      ...(shopId() ? { 'X-Shop': shopId() as string } : {}),
      ...(init.headers ?? {}),
    },
    credentials: 'same-origin',
    cache: 'no-store',
  })
}

async function request<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  let response: Response

  try {
    response = await send(path, init)
    if (response.status === 401) {
      // An expired credential, not a wrong request: renew it once and ask
      // again. Without this, a Mini App left open for fifteen minutes - the
      // time a card transfer takes - failed on every screen it came back to.
      if (await renewSession()) {
        response = await send(path, init)
      }
      if (response.status === 401) announceSignedOut()
    }
  } catch {
    // A network failure is not an API error, and phrasing it as one sends
    // people to support for a problem support cannot fix.
    throw new ApiError(0, OFFLINE_ERROR)
  }

  if (!response.ok) {
    let messageFa = GENERIC_ERROR
    try {
      const body = (await response.json()) as { message_fa?: string }
      if (body.message_fa) messageFa = body.message_fa
    } catch {
      // Body was not JSON. The generic message already covers it.
    }
    throw new ApiError(response.status, messageFa)
  }

  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

/** Shared SWR fetcher, so every hook gets identical auth and error handling. */
export const fetcher = <T>(path: string): Promise<T> => request<T>(path)

export const api = {
  // -- storefront and checkout -------------------------------------------

  storefront: () => request<Storefront>('/api/miniapp/storefront'),

  // `customGib` is a monthly volume the customer typed; `planId` then names
  // any package of that kind and term, and the backend prices off all of them.
  quote: (planId: string, couponCode?: string, customGib?: number) =>
    post<Quote>('/api/miniapp/quote', {
      plan_id: planId,
      coupon_code: couponCode,
      custom_gib: customGib,
    }),

  /**
   * Validates a coupon without committing to anything. Mirrors the bot's
   * `preview_coupon`, which never raises - a bad code is an answer, not an
   * error, and must not blow up the checkout screen.
   */
  previewCoupon: (planId: string, code: string, customGib?: number) =>
    post<CouponPreview>('/api/miniapp/coupon/preview', {
      plan_id: planId,
      code,
      custom_gib: customGib,
    }),

  // `renewsSubscriptionId` is what separates extending the service somebody
  // already installed from handing them a second one to install. The backend
  // refuses an id that is not theirs.
  payFromWallet: (planId: string, couponCode?: string, renewsSubscriptionId?: string, customGib?: number) =>
    post<{ subscription_id: string }>('/api/miniapp/checkout/wallet', {
      plan_id: planId,
      coupon_code: couponCode,
      renews_subscription_id: renewsSubscriptionId,
      custom_gib: customGib,
    }),

  // `CardPaymentDetails`, not `PendingPayment`. These endpoints answer with
  // the transfer instructions and the payment *nested inside* them, so reading
  // `paymentId` off the top level produced undefined - and the caller pushed
  // the customer to /payments/undefined, a route that renders a skeleton and
  // never resolves.
  beginCardPayment: (planId: string, couponCode?: string, renewsSubscriptionId?: string, customGib?: number) =>
    post<CardPaymentDetails>('/api/miniapp/checkout/card', {
      plan_id: planId,
      coupon_code: couponCode,
      renews_subscription_id: renewsSubscriptionId,
      custom_gib: customGib,
    }),

  /** Card and crypto used to be constants here. They are not. */
  paymentMethods: () => request<PaymentMethodOption[]>('/api/miniapp/payment-methods'),

  beginGatewayPayment: (
    planId: string,
    gatewayKey: string,
    couponCode?: string,
    renewsSubscriptionId?: string,
    customGib?: number,
  ) =>
    post<GatewayScreen>('/api/miniapp/checkout/gateway', {
      plan_id: planId,
      gateway_key: gatewayKey,
      coupon_code: couponCode,
      renews_subscription_id: renewsSubscriptionId,
      custom_gib: customGib,
    }),

  beginCryptoPayment: (planId: string, couponCode?: string, renewsSubscriptionId?: string, customGib?: number) =>
    post<CryptoPaymentDetails>('/api/miniapp/checkout/crypto', {
      plan_id: planId,
      coupon_code: couponCode,
      renews_subscription_id: renewsSubscriptionId,
      custom_gib: customGib,
    }),

  /** Card-to-card receipt. Goes to a human reviewer, not an auto-approver. */
  attachReceipt: (paymentId: string, fileId: string) =>
    post<PendingPayment>(`/api/miniapp/payments/${paymentId}/receipt`, {
      file_id: fileId,
    }),

  // Asks the bot to send the customer a prompt, and tells it which payment
  // the reply is about. Without the second half the bot has to guess, and it
  // refuses to guess when more than one payment is waiting for a receipt.
  requestReceipt: (paymentId: string) =>
    post<{ sent: boolean }>(
      `/api/miniapp/payments/${paymentId}/receipt-request`,
      {},
    ),

  attachTxid: (paymentId: string, txid: string) =>
    post<PendingPayment>(`/api/miniapp/payments/${paymentId}/txid`, { txid }),

  pendingPayments: () =>
    request<PendingPayment[]>('/api/miniapp/payments/pending'),

  // -- subscriptions -----------------------------------------------------

  subscriptions: () =>
    request<SubscriptionCard[]>('/api/miniapp/subscriptions'),

  /** Issues a fresh subscription URL and invalidates the old one. */
  rotateLink: (subscriptionId: string) =>
    post<SubscriptionCard>(
      `/api/miniapp/subscriptions/${subscriptionId}/rotate`,
    ),

  // -- wallet ------------------------------------------------------------

  wallet: () => request<WalletSnapshot>('/api/miniapp/wallet'),

  walletTransactions: (page: number, pageSize = 10) =>
    request<{ items: WalletTransaction[]; total: number }>(
      `/api/miniapp/wallet/transactions?page=${page}&page_size=${pageSize}`,
    ),

  // Same shape as the checkout calls above, and the same trap.
  beginTopup: (amount: number, method: string) =>
    post<CardPaymentDetails | CryptoPaymentDetails | GatewayScreen>('/api/miniapp/wallet/topup', {
      amount,
      method,
    }),

  // -- referral ----------------------------------------------------------

  referral: () => request<ReferralSummary>('/api/miniapp/referral'),

  // -- support -----------------------------------------------------------

  tickets: () => request<TicketCard[]>('/api/miniapp/tickets'),

  ticketMessages: (ticketId: string) =>
    request<TicketMessage[]>(`/api/miniapp/tickets/${ticketId}/messages`),

  openTicket: (topic: string, subject: string, message: string) =>
    post<TicketCard>('/api/miniapp/tickets', { topic, subject, message }),

  replyToTicket: (ticketId: string, message: string) =>
    post<TicketMessage>(`/api/miniapp/tickets/${ticketId}/messages`, {
      message,
    }),

  // -- profile and settings ----------------------------------------------

  profile: () => request<ProfileSummary>('/api/miniapp/profile'),

  updateProfile: (patch: Partial<Pick<ProfileSummary, 'displayName'>>) =>
    post<ProfileSummary>('/api/miniapp/profile', {
      display_name: patch.displayName,
    }),

  preferences: () =>
    request<NotificationPreferences>('/api/miniapp/preferences'),

  savePreferences: (preferences: NotificationPreferences) =>
    post<NotificationPreferences>('/api/miniapp/preferences', preferences),

  // -- static content ----------------------------------------------------

  serverStatus: () => request<ServerStatusRow[]>('/api/miniapp/servers'),

  faq: () => request<FaqSection[]>('/api/miniapp/faq'),
}
