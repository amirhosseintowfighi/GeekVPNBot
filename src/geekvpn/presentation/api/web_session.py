"""The session of a customer who opened the Mini App in an ordinary browser.

Inside Telegram the Mini App proves who the customer is with signed initData on
every request (``miniapp_security``). A browser has no initData, so it signs in
once with Telegram's Login Widget and then carries an ordinary customer session
- the same access/refresh pair every other client gets - in two cookies.

Why cookies and not the token pair in JavaScript: the Mini App and this API are
served from one origin (nginx sends ``/api/`` on the Mini App host to the
backend), so an ``HttpOnly`` cookie needs no CORS and keeps both tokens out of
reach of an injected script or a browser extension. That is the transport the
admin panel already uses.

What stands in for a CSRF token:

* ``SameSite=Strict``: a request started from another site never carries them;
* the refresh cookie is scoped to the three ``/api/v1/auth/web/`` routes, so it
  is not even sent with an ordinary Mini App call;
* every state-changing request that authenticates by cookie must come from an
  allowed origin (``require_same_origin``). ``Strict`` alone is browser
  dependent, and a sibling subdomain an attacker controls counts as same-site.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Final
from urllib.parse import urlsplit

from fastapi import Request, Response

from geekvpn.application.identity.dto import TokenPair
from geekvpn.domain.identity.errors import MissingPermissionError
from geekvpn.infrastructure.config.settings import Settings

WEB_ACCESS_COOKIE: Final = "geekvpn_web_access"
WEB_REFRESH_COOKIE: Final = "geekvpn_web_refresh"

#: The access cookie goes with every API call on the Mini App host.
ACCESS_COOKIE_PATH: Final = "/api/"
#: The refresh cookie only to the routes that rotate or end the session. A
#: 30-day credential attached to every request is 30 days of exposure in every
#: access log and every proxy along the way.
REFRESH_COOKIE_PATH: Final = "/api/v1/auth/web/"

_SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

CROSS_ORIGIN_REFUSED: Final = "Cross-origin requests may not use the browser session."


def set_session_cookies(
    response: Response, tokens: TokenPair, *, now: datetime, secure: bool
) -> None:
    """Both halves of the pair, each with its own lifetime and path."""
    for name, value, expires, path in (
        (WEB_ACCESS_COOKIE, tokens.access_token, tokens.access_expires_at, ACCESS_COOKIE_PATH),
        (WEB_REFRESH_COOKIE, tokens.refresh_token, tokens.refresh_expires_at, REFRESH_COOKIE_PATH),
    ):
        response.set_cookie(
            name,
            value,
            max_age=max(0, int((expires - now).total_seconds())),
            httponly=True,
            # Off only on a developer's plain-HTTP machine, where a Secure
            # cookie would never come back and sign-in would loop.
            secure=secure,
            samesite="strict",
            path=path,
        )


def clear_session_cookies(response: Response, *, secure: bool) -> None:
    """Expire both cookies, on the exact paths they were set with.

    A cookie is only replaced by one with the same name *and* path, so clearing
    on another path leaves the original in place and the browser signed in.
    """
    for name, path in (
        (WEB_ACCESS_COOKIE, ACCESS_COOKIE_PATH),
        (WEB_REFRESH_COOKIE, REFRESH_COOKIE_PATH),
    ):
        response.delete_cookie(name, path=path, secure=secure, httponly=True, samesite="strict")


def allowed_origins(settings: Settings) -> frozenset[str]:
    """Where the Mini App is served, plus any explicitly configured CORS origin."""
    origins = {_origin_of(value) for value in settings.security.cors_origins}
    if settings.telegram.mini_app_url:
        origins.add(_origin_of(settings.telegram.mini_app_url))
    return frozenset(origin for origin in origins if origin)


def is_same_origin(request: Request, allowed: Iterable[str]) -> bool:
    """Whether a state-changing request may ride on the session cookies.

    A request whose page is this very host is always fine: that is how the
    Mini App reaches its own backend. Otherwise ``Origin`` must be on the list.
    No ``Origin`` at all is accepted unless the browser says the request is
    cross-site: every browser that can be tricked into a forged request sends
    one of the two headers, and a client that sends neither is not a browser
    carrying somebody else's cookies.
    """
    if request.method.upper() in _SAFE_METHODS:
        return True
    origin = request.headers.get("origin")
    if origin is None or origin == "null":
        fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
        return origin is None and fetch_site in ("", "same-origin", "none")
    normalised = _origin_of(origin)
    host = (request.headers.get("host") or "").lower()
    if normalised and urlsplit(normalised).netloc == host:
        return True
    return normalised in set(allowed)


def require_same_origin(request: Request, settings: Settings) -> None:
    if not is_same_origin(request, allowed_origins(settings)):
        raise MissingPermissionError(CROSS_ORIGIN_REFUSED)


def _origin_of(url: str) -> str:
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


__all__ = [
    "ACCESS_COOKIE_PATH",
    "REFRESH_COOKIE_PATH",
    "WEB_ACCESS_COOKIE",
    "WEB_REFRESH_COOKIE",
    "allowed_origins",
    "clear_session_cookies",
    "is_same_origin",
    "require_same_origin",
    "set_session_cookies",
]
