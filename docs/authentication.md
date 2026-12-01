# Authentication

Geek VPN has two populations with very different risk profiles, so it has two
authentication paths that share one session engine.

| | Customer | Admin |
|---|---|---|
| Credential | Telegram signature | username + password (+ TOTP) |
| Access token TTL | 15 min | 15 min |
| Refresh TTL (sliding) | 30 days | 12 hours |
| Absolute session cap | 180 days | 24 hours |
| Second factor | n/a | required for `super_admin` |
| IP allow-list | no | optional (`AUTH__ADMIN_IP_ALLOWLIST`) |

A customer who has to log in again is a lost sale. An admin session that lives
for a month is a breach waiting to happen. Same machinery, different policy
object - see `SessionPolicy`.

## Telegram authentication

We never ask a customer for a password. Telegram already proved who they are;
we verify Telegram's proof.

### Mini App (`initData`)

1. Drop `hash` and `signature` from the payload.
2. Sort remaining fields by key, join as `key=value` with `\n`.
3. `secret = HMAC_SHA256(key="WebAppData", msg=bot_token)`
4. Compare `HMAC_SHA256(key=secret, msg=check_string)` against `hash` with
   `hmac.compare_digest`.
5. Reject if `auth_date` is older than `TELEGRAM__AUTH_MAX_AGE_SECONDS`
   (default 24h) or more than 60s in the future.

### Login Widget

Identical, except `secret = SHA256(bot_token)`.

The two derivations are **not** interchangeable, and using the widget secret to
validate Mini App data is a well-known real-world vulnerability. There is a
regression test that specifically asserts one cannot validate the other.

### Why the freshness window matters

`initData` is a bearer credential. Without an expiry, a single copy leaked from
a browser history, a proxy log, or a screenshot is a permanent login. 24 hours
is Telegram's own recommendation and matches how long a Mini App session is
realistically kept open.

### The Mini App in an ordinary browser (Login Widget)

The Mini App's link also opens in Chrome or Safari, where there is no
initData. `miniapp/src/components/auth/auth-gate.tsx` notices (Telegram's SDK
defines `window.Telegram.WebApp` in a plain browser too, so the test is
"initData is empty", not "the SDK exists") and draws a sign-in page instead of
a screen of 401s.

1. `GET /api/v1/auth/web/config` says whether the widget is on
   (`TELEGRAM__LOGIN_WIDGET_ENABLED=true` *and* `TELEGRAM__BOT_USERNAME` set)
   and names the bot. Off, the page explains and links to the bot.
2. Telegram's widget (JS-callback mode, `data-onauth`, so the signed answer is
   never in a URL) returns `{id, first_name, ..., auth_date, hash}`.
3. `POST /api/v1/auth/web/telegram-widget` verifies the widget HMAC, spends the
   `hash` once in Redis (a replayed payload is a 401), requires the request's
   `Origin` to be the Mini App's own, and finds or creates the customer by
   Telegram id in the platform's shop - the same account the Mini App uses.
4. The token pair goes into two `HttpOnly; SameSite=Strict` cookies
   (`Secure` when deployed): `geekvpn_web_access` on `/api/`,
   `geekvpn_web_refresh` on `/api/v1/auth/web/` only. Neither is in the body.
5. `/api/miniapp/*` accepts that cookie when no `Authorization` header is sent,
   with the Bearer rules plus an origin check on every write. It is refused
   together with `X-Shop`: the browser session is the platform's customer.
6. `POST /api/v1/auth/web/refresh` rotates (same reuse detection as
   `/auth/refresh`); `POST /api/v1/auth/web/logout` revokes the session and
   clears both cookies.

Prerequisites before switching it on: BotFather `/setdomain` for the bot with
the Mini App's host, and the Mini App host serving
`security-headers-miniapp.conf` (its `Cross-Origin-Opener-Policy` is
`same-origin-allow-popups`; `same-origin` cuts the widget's popup off from the
page). A reseller's shop has no browser sign-in: its customers are separate
accounts signed by the shop's own bot.

### A Mini App left open past the per-request window

Telegram does not refresh initData while the Mini App stays open, and the
per-request window is 15 minutes. On the first 401 the client exchanges the
same initData (still inside the 24-hour login window) at
`/api/v1/auth/telegram/mini-app` once, keeps the pair in memory only, and uses
`Bearer` for the rest of the visit. A shop's initData cannot be exchanged
there, so a shop visit that old is told to close and reopen.

### Android app (approved in the bot)

The app has no Telegram signature of its own, so the bot vouches for it:

1. `POST /api/app/auth/link/start` with `{deviceId, deviceName, platform, appVersion}`
   returns `{requestId, pollToken, deepLink, expiresIn}`. The deep link is
   `t.me/<TELEGRAM__BOT_USERNAME>?start=applogin_<code>`. The code and the poll
   token are 32 random bytes each; only their SHA-256 is stored
   (`app_login_requests`). The request lives 5 minutes. Rate-limited per device
   and per IP.
2. The customer opens the link. `/start applogin_<code>` binds the request to
   that Telegram account (first opener only; a second open is refused) and
   shows "approve" / "cancel". Only that account may press them.
3. `POST /api/app/auth/link/poll` with `{pollToken}` long-polls up to 25 s and
   answers `pending | denied | expired`, or `approved` with a token pair and the
   user. Tokens are handed out once; the request is then `consumed` and a
   repeat poll reads `expired`.

The session is an ordinary customer session (`auth_method=telegram_app_link`,
customer `SessionPolicy`), so refresh, rotation, reuse detection and logout are
the ones below. The app then calls `/api/miniapp/*` with
`Authorization: Bearer <access token>`: that dependency accepts both `tma` and
Bearer, and holds a Bearer token to the same checks as `/api/v1/auth/me`
(signature, expiry, revocation list, customer subject, account not suspended).
In the bot, Profile -> "connected devices" lists app sessions and revokes one.

### Android app (username and password)

A second way into the same account, for a phone without Telegram. The customer
sets it in the bot: Profile -> "ورود به اپ با نام کاربری" asks for a username
(4-32 of `a-z 0-9 _`, starting with a letter, case-insensitive, unique) and a
password (8-128 characters, not the username). The bot deletes the message
with the password as soon as it arrives. Only an Argon2id hash is stored, in
`app_credentials` (one row per customer). Only the platform's own bot offers
it; a reseller's customer is a different account.

`POST /api/app/auth/password` with `{username, password, deviceName, platform,
appVersion}` returns `{tokens, user}` in the same shape as an approved poll.
A wrong password, an unknown username and a malformed username all answer the
same 401 `invalid_credentials`, and each costs one Argon2 verification, so
neither the reply nor its timing tells which usernames exist. Attempts are
rate-limited per username (10 / 15 min) and per IP (30 / 15 min; failures
only at the middleware), because Iranian carriers put many phones behind one
address.

The session has `auth_method=app_password` and appears in the bot's device
list with the phone's name. Changing or removing the password in the bot
revokes every `app_password` session of that customer; Telegram-approved
phones are left signed in.

## Access tokens (JWT)

- `HS256`. There is exactly one issuer and one verifier, both ours. RS256 buys
  key separation we do not need yet and costs key management we would do badly.
  The moment a third party must verify our tokens, switch to RS256 - the
  interface (`AccessTokenService`) does not change.
- Secret must be at least 32 characters; the service refuses to construct
  otherwise, so a weak key fails at boot rather than at breach.
- Claims: `iss aud sub sid typ styp jti iat nbf exp role perms`.
- Verification requires `exp iat sub iss aud` to be present, pins the algorithm
  list to `["HS256"]` (blocks the `alg: none` attack), allows 10s of leeway,
  and rejects any `typ` other than `access`.
- `perms` is embedded so the hot path needs no database read. The price is up to
  15 minutes of staleness after a permission change, bounded by the short TTL
  and by the revocation list below.

## Refresh tokens

- Opaque, 32 random bytes, base64url. Not a JWT - there is nothing to read
  inside, and it is single-use.
- Only `SHA-256(token)` is stored. A database dump does not yield usable
  tokens. (Argon2 is unnecessary here: the token is 256 bits of entropy, not a
  human password, so there is nothing to brute-force.)
- **Rotation**: every refresh spends the old token and issues a new one.
- **Reuse detection**: presenting an already-spent token revokes the entire
  session, every refresh token in its chain, and pushes the session onto the
  Redis revocation list. Both the victim and the thief are logged out - we
  cannot tell them apart, so nobody keeps access. The event is audited as
  `auth.token.reuse_detected`.

The claim is a conditional `UPDATE ... WHERE used_at IS NULL` returning
`rowcount`, not a read-then-write. Two concurrent refreshes therefore produce
exactly one winner; the loser is treated as reuse.

## Revocation

A logout must take effect immediately, but access tokens are stateless. Redis
holds a short-lived deny list:

- `geekvpn:revoked:session:<sid>` - one session killed.
- `geekvpn:revoked:subject:<id>` - an epoch; every token issued before it is
  dead (used by "log out everywhere", suspension, password change).

Entries live for `access_ttl + 60s` only, because after that the token has
expired anyway. The list **fails open**: if Redis is down, tokens verify
normally. This is a deliberate availability trade-off - the alternative is that
a Redis blip logs out every customer at once. The exposure window is capped at
15 minutes, and the underlying refresh token is already dead in Postgres.

## Admin login

Order of checks, and why:

1. **Rate limit** (per username *and* per IP, 10 per 5 minutes) - before any
   expensive work, so Argon2 cannot be used as a DoS amplifier.
2. **IP allow-list**, if configured.
3. **Lookup + password verify.** An unknown username still runs a verification
   against a dummy hash so response timing does not reveal which usernames
   exist.
4. **Lockout**: 5 failures locks the account for 15 minutes; the correct
   password is refused while locked.
5. **TOTP**, mandatory for `super_admin`. A super admin with no enrolled secret
   cannot log in at all - mandatory 2FA that silently degrades is not 2FA.
6. Used TOTP codes are held in Redis for 90 seconds so an intercepted code
   cannot be replayed inside its own validity window.

Every branch above writes an audit entry.

## Endpoints

| Method | Path | Auth |
|---|---|---|
| POST | `/api/v1/auth/telegram/mini-app` | public |
| POST | `/api/v1/auth/telegram/widget` | public |
| POST | `/api/v1/auth/refresh` | refresh token |
| POST | `/api/v1/auth/logout` | bearer |
| POST | `/api/v1/auth/logout-all` | bearer |
| GET | `/api/v1/auth/me` | bearer (customer) |
| GET | `/api/v1/auth/sessions` | bearer (customer) |
| POST | `/api/app/auth/link/start` | public, rate-limited |
| POST | `/api/app/auth/link/poll` | poll token |
| POST | `/api/app/auth/password` | username + password, rate-limited |
| POST | `/api/v1/admin/auth/login` | public |
| GET | `/api/v1/admin/auth/me` | bearer (admin) |

All failures return `application/problem+json` with a stable machine-readable
`code`; 401s carry `WWW-Authenticate: Bearer`.

## Bot authentication

Updates arriving over the webhook are already authenticated by Telegram (the
secret-token header, verified in Phase 1). `IdentityMiddleware` resolves or
registers the user and injects it into every handler, so bot handlers never
touch authentication logic. `/start ref_XXXX` is parsed there too.

## Threat model

| Threat | Control |
|---|---|
| Forged `initData` | HMAC verify, constant-time compare |
| Replayed `initData` | 24h freshness window |
| `alg: none` / key confusion | algorithm pinned, required claims |
| Stolen refresh token | rotation + reuse detection + session kill |
| Stolen access token | 15 min TTL + Redis revocation list |
| Admin password spray | per-user and per-IP rate limit, lockout |
| Username enumeration | dummy-hash verification, identical errors |
| TOTP interception | 90s replay guard, 1-step window |
| Compromised admin account | short absolute cap, IP allow-list, deny rules |
| Insider tampering with history | append-only audit table (DB rules) |
