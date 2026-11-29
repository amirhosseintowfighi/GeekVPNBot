"""Signing in to the Mini App from an ordinary browser.

The same link that opens the Mini App inside Telegram can be opened in Chrome
or Safari, where there is no initData and so nothing to prove who the visitor
is. These routes give that visitor a real way in instead of a dead end: Telegram
Login Widget -> a verified customer session in ``HttpOnly`` cookies (see
``presentation/api/web_session.py``), after which every ``/api/miniapp/*`` call
works exactly as it does inside Telegram.

Nothing here trusts what the browser says about itself. The widget's payload is
an HMAC Telegram computed with our bot token; an id or username typed by the
visitor is worth nothing, which is why there is no "enter your Telegram id"
fallback anywhere in this flow.

The account is the one the Mini App already uses: the widget proves a Telegram
id, and the customer is found by that id in the platform's own shop. Signing in
from the browser and opening the Mini App in Telegram land on the same wallet
and the same services.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import ConfigDict

from geekvpn.domain.base.errors import AuthenticationError, DomainError
from geekvpn.domain.identity.enums import SubjectType
from geekvpn.domain.identity.errors import (
    InvalidTelegramAuthError,
    TokenInvalidError,
    TokenReuseDetectedError,
)
from geekvpn.domain.identity.session import RevocationReason
from geekvpn.infrastructure.config.settings import Settings
from geekvpn.infrastructure.di.scope import build_scope
from geekvpn.infrastructure.logging.setup import get_logger
from geekvpn.presentation.api.base_schema import ApiModel
from geekvpn.presentation.api.dependencies import ContainerDep
from geekvpn.presentation.api.schemas_auth import WidgetLoginRequest
from geekvpn.presentation.api.security import ContextDep, ScopeDep
from geekvpn.presentation.api.web_session import (
    WEB_ACCESS_COOKIE,
    WEB_REFRESH_COOKIE,
    clear_session_cookies,
    require_same_origin,
    set_session_cookies,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/auth/web", tags=["web-authentication"])

#: Telegram's Login Widget answer is a bearer credential for as long as its
#: `auth_date` is fresh. Spending it once means a copy lifted from a proxy log,
#: a screenshot or a browser history cannot open a second session.
_WIDGET_REPLAY_PREFIX: Final = "auth:widget:used:"

WIDGET_ALREADY_USED: Final = "This Telegram sign-in was already used. Sign in again."


class WebLoginConfigResponse(ApiModel):
    #: Whether the "Log in with Telegram" button can be shown at all.
    login_widget_enabled: bool
    #: The platform bot, without the @: the widget signs in with it, and the
    #: page links to it. Public - it is the name on the bot's own t.me page.
    bot_username: str | None


class WebSessionResponse(ApiModel):
    model_config = ConfigDict(extra="forbid")

    signed_in: bool
    is_new_user: bool = False


def _widget_bot(settings: Settings) -> str | None:
    """The bot username when the widget is switched on and usable, else None."""
    username = settings.telegram.bot_username.strip().lstrip("@")
    if not settings.telegram.login_widget_enabled or not username:
        return None
    return username


def _secure(settings: Settings) -> bool:
    return settings.app.env.is_deployed


@router.get("/config", response_model=WebLoginConfigResponse, summary="Browser sign-in options")
async def config(container: ContainerDep) -> WebLoginConfigResponse:
    """What the browser page may offer. No secret is on it.

    The bot's name is given even with the widget off: "open the bot in
    Telegram" is the way forward the page offers then, instead of a dead end.
    """
    settings = container.settings
    username = settings.telegram.bot_username.strip().lstrip("@") or None
    return WebLoginConfigResponse(
        login_widget_enabled=_widget_bot(settings) is not None, bot_username=username
    )


@router.post(
    "/telegram-widget",
    response_model=WebSessionResponse,
    summary="Sign in from a browser with the Telegram Login Widget",
    responses={
        401: {"description": "Signature invalid, data expired, or the payload was already used"},
        403: {"description": "The request did not come from the Mini App's own origin"},
        404: {"description": "Browser sign-in is not enabled on this deployment"},
    },
)
async def sign_in_with_widget(
    payload: WidgetLoginRequest,
    request: Request,
    response: Response,
    container: ContainerDep,
    scope: ScopeDep,
    context: ContextDep,
) -> WebSessionResponse:
    settings = container.settings
    if _widget_bot(settings) is None:
        # Not a 503: nothing is down, the deployment simply does not offer it.
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Browser sign-in is not enabled.")
    require_same_origin(request, settings)
    if container.telegram_auth is None:  # pragma: no cover - a bot token is required to boot
        raise InvalidTelegramAuthError()

    fields = payload.model_dump(exclude_none=True)
    # The signature first: a forged payload must not be able to spend anybody's
    # replay slot, and verifying is a pure HMAC.
    container.telegram_auth.verify_login_widget(fields)
    first_use = await container.cache.add_if_absent(
        _WIDGET_REPLAY_PREFIX + hashlib.sha256(payload.hash.encode("utf-8")).hexdigest(),
        "1",
        ttl_seconds=settings.telegram.auth_max_age_seconds,
    )
    if not first_use:
        logger.info("web_auth.widget_replayed")
        raise InvalidTelegramAuthError(WIDGET_ALREADY_USED)

    result = await scope.authenticate_telegram.from_login_widget(fields, context=context)
    set_session_cookies(
        response, result.tokens, now=container.clock.now(), secure=_secure(settings)
    )
    return WebSessionResponse(signed_in=True, is_new_user=result.is_new_user)


@router.post(
    "/refresh",
    response_model=WebSessionResponse,
    summary="Rotate the browser session's tokens",
    responses={401: {"description": "No session, or the refresh token is invalid or spent"}},
)
async def refresh(
    request: Request, response: Response, container: ContainerDep, context: ContextDep
) -> WebSessionResponse:
    """The cookie flavour of ``/api/v1/auth/refresh``, with the same rules.

    Owns its transaction for the reason that one does: presenting a spent
    token revokes the whole session and then raises, and a shared transaction
    would roll the revocation back with the error.
    """
    settings = container.settings
    require_same_origin(request, settings)
    token = request.cookies.get(WEB_REFRESH_COOKIE)
    if not token:
        raise AuthenticationError("No browser session.")

    async with container.unit_of_work() as uow:
        scope = build_scope(container, uow.session)
        try:
            outcome = await scope.sessions.rotate(
                refresh_token=token, context=context, role_resolver=scope.resolve_role
            )
        except TokenReuseDetectedError:
            await uow.commit()
            raise
        if outcome.session.subject_type is not SubjectType.USER:
            # An operator's refresh token planted in this cookie must not mint
            # an operator session through the customer's door.
            raise TokenInvalidError()
        await uow.commit()

    set_session_cookies(
        response, outcome.tokens, now=container.clock.now(), secure=_secure(settings)
    )
    return WebSessionResponse(signed_in=True)


@router.post("/logout", response_model=WebSessionResponse, summary="End the browser session")
async def logout(
    request: Request, response: Response, container: ContainerDep, scope: ScopeDep
) -> WebSessionResponse:
    """Revoke the session server-side, then drop the cookies.

    Always answers 200 and always clears: a customer pressing "sign out" with
    an already-dead session wants to be signed out, not shown an error.
    """
    settings = container.settings
    require_same_origin(request, settings)
    session_id = await _session_of(request, container, scope)
    if session_id is not None:
        await scope.sessions.revoke(session_id, reason=RevocationReason.LOGOUT)
    clear_session_cookies(response, secure=_secure(settings))
    return WebSessionResponse(signed_in=False)


async def _session_of(
    request: Request, container: ContainerDep, scope: ScopeDep
) -> uuid.UUID | None:
    """The customer session the cookies belong to, if either still names one."""
    access = request.cookies.get(WEB_ACCESS_COOKIE)
    if access:
        try:
            claims = container.access_tokens.decode(access)
        except DomainError:
            claims = None
        if claims is not None and claims.subject_type is SubjectType.USER:
            return claims.session_id
    refresh_token = request.cookies.get(WEB_REFRESH_COOKIE)
    if refresh_token:
        stored = await scope.session_repository.get_refresh_token_by_hash(
            container.refresh_tokens.hash(refresh_token)
        )
        if stored is not None:
            session = await scope.session_repository.get(stored.session_id)
            if session is not None and session.subject_type is SubjectType.USER:
                return session.id
    return None


__all__ = ["router"]
