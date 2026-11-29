"""The Mini App opened in an ordinary browser: Login Widget in, cookies out.

Persistence is in memory, but the signature check, the token service, the
session rotation and the Mini App's own authentication dependency are the real
ones, so what is asserted here is what a browser - or an attacker's page -
would actually get back.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from geekvpn.application.identity.authenticate_telegram import AuthenticateTelegramUser
from geekvpn.application.identity.session_service import SessionService
from geekvpn.domain.identity.enums import SubjectType
from geekvpn.domain.identity.user import User
from geekvpn.infrastructure.config.settings import get_settings
from geekvpn.infrastructure.di.container import Container
from geekvpn.presentation.api.app import create_app
from geekvpn.presentation.api.routers import web_auth
from geekvpn.presentation.api.security import get_scope
from geekvpn.presentation.api.web_session import (
    ACCESS_COOKIE_PATH,
    REFRESH_COOKIE_PATH,
    WEB_ACCESS_COOKIE,
    WEB_REFRESH_COOKIE,
)
from tests.conftest import TEST_BOT_TOKEN, build_test_container
from tests.fakes import (
    FrozenClock,
    InMemoryRevocationList,
    InMemorySessionRepository,
    InMemoryUserRepository,
    RecordingAudit,
)

pytestmark = pytest.mark.integration

CONFIG = "/api/v1/auth/web/config"
WIDGET = "/api/v1/auth/web/telegram-widget"
REFRESH = "/api/v1/auth/web/refresh"
LOGOUT = "/api/v1/auth/web/logout"
PROFILE_ROUTE = "/api/miniapp/faq"

TELEGRAM_ID = 987654321


def widget_payload(telegram_id: int = TELEGRAM_ID, **overrides: Any) -> dict[str, str]:
    """What Telegram's widget hands the page: fields plus an HMAC over them."""
    fields = {
        "id": str(telegram_id),
        "first_name": "Amir",
        "username": "amir",
        "auth_date": str(int(time.time())),
    }
    fields.update({key: str(value) for key, value in overrides.items()})
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hashlib.sha256(TEST_BOT_TOKEN.encode()).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return fields


class _Scope:
    """What the sign-in routes and the Mini App dependency read off a scope."""

    def __init__(self, container: Container, users: InMemoryUserRepository) -> None:
        assert container.telegram_auth is not None
        self.container = container
        self.session_repository = InMemorySessionRepository()
        self.sessions = SessionService(
            sessions=self.session_repository,
            access_tokens=container.access_tokens,
            refresh_tokens=container.refresh_tokens,
            clock=container.clock,
            audit=RecordingAudit(),
            revocations=container.revocations,
            user_policy=container.user_session_policy,
            admin_policy=container.admin_session_policy,
            access_ttl_seconds=900,
        )
        self.authenticate_telegram = AuthenticateTelegramUser(
            users=users,
            verifier=container.telegram_auth,
            sessions=self.sessions,
            clock=container.clock,
            audit=RecordingAudit(),
        )

    async def resolve_role(
        self, subject_type: SubjectType, subject_id: uuid.UUID
    ) -> tuple[str | None, tuple[str, ...]]:
        return None, ()


@dataclasses.dataclass
class World:
    client: TestClient
    users: InMemoryUserRepository
    scope: _Scope
    container: Container


def _world(
    monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True, username: str = "GeekVPNBot"
) -> Iterator[World]:
    monkeypatch.setenv("APP__ENV", "local")
    monkeypatch.setenv("TELEGRAM__LOGIN_WIDGET_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("TELEGRAM__BOT_USERNAME", username)
    monkeypatch.setenv("TELEGRAM__MINI_APP_URL", "https://app.example.com")
    get_settings.cache_clear()
    # A clock at the real time: access tokens carry the wall clock, and a
    # session judged by a clock from January would already be over.
    container = dataclasses.replace(
        build_test_container(get_settings()),
        clock=FrozenClock(datetime.now(UTC)),  # type: ignore[arg-type]
        revocations=InMemoryRevocationList(),  # type: ignore[arg-type]
    )
    users = InMemoryUserRepository()
    scope = _Scope(container, users)
    app: FastAPI = create_app(container=container)
    app.dependency_overrides[get_scope] = lambda: scope
    # Refresh owns its transaction and builds its own scope; hand it this one.
    monkeypatch.setattr(web_auth, "build_scope", lambda _container, _session: scope)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield World(client=client, users=users, scope=scope, container=container)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, settings: Any) -> Iterator[World]:
    yield from _world(monkeypatch)


@pytest.fixture
def disabled_world(monkeypatch: pytest.MonkeyPatch, settings: Any) -> Iterator[World]:
    yield from _world(monkeypatch, enabled=False)


def _cookie(client: TestClient, name: str) -> str | None:
    for cookie in client.cookies.jar:
        if cookie.name == name:
            return cookie.value
    return None


# -- what the signed-out page is told ------------------------------------------


def test_the_browser_page_learns_the_widget_is_off_until_it_is_switched_on(
    disabled_world: World,
) -> None:
    """Off, the page still gets the bot's name, to link back into Telegram."""
    body = disabled_world.client.get(CONFIG).json()
    assert body == {"loginWidgetEnabled": False, "botUsername": "GeekVPNBot"}


def test_the_browser_page_learns_which_bot_signs_it_in(world: World) -> None:
    body = world.client.get(CONFIG).json()
    assert body == {"loginWidgetEnabled": True, "botUsername": "GeekVPNBot"}


def test_signing_in_is_refused_while_the_widget_is_off(disabled_world: World) -> None:
    assert disabled_world.client.post(WIDGET, json=widget_payload()).status_code == 404


# -- signing in -----------------------------------------------------------------


def test_a_signed_widget_payload_opens_a_session_in_httponly_cookies(world: World) -> None:
    response = world.client.post(WIDGET, json=widget_payload())

    assert response.status_code == 200
    assert response.json()["signedIn"] is True
    # The tokens never reach JavaScript.
    assert "token" not in response.text.lower()
    set_cookies = response.headers.get_list("set-cookie")
    access = next(c for c in set_cookies if c.startswith(f"{WEB_ACCESS_COOKIE}="))
    refresh = next(c for c in set_cookies if c.startswith(f"{WEB_REFRESH_COOKIE}="))
    for cookie in (access, refresh):
        lowered = cookie.lower()
        assert "httponly" in lowered
        assert "samesite=strict" in lowered
    assert f"path={ACCESS_COOKIE_PATH}" in access.lower()
    assert f"path={REFRESH_COOKIE_PATH}" in refresh.lower()


def test_the_browser_lands_on_the_same_account_the_mini_app_uses(world: World) -> None:
    existing = User.register(user_id=uuid.uuid4(), telegram_id=TELEGRAM_ID, referral_code="R1")
    world.users.items[existing.id] = existing

    response = world.client.post(WIDGET, json=widget_payload())

    assert response.json()["isNewUser"] is False
    assert list(world.users.items) == [existing.id]


def test_a_tampered_payload_is_refused_and_sets_no_cookie(world: World) -> None:
    payload = widget_payload()
    payload["id"] = "1"  # someone else's id under the original signature

    response = world.client.post(WIDGET, json=payload)

    assert response.status_code == 401
    assert not response.headers.get_list("set-cookie")


def test_an_expired_payload_is_refused(world: World) -> None:
    stale = widget_payload(auth_date=int(time.time()) - 2 * 86_400)
    assert world.client.post(WIDGET, json=stale).status_code == 401


def test_a_payload_signed_for_a_mini_app_is_not_a_widget_login(world: World) -> None:
    """The two derivations differ; a Mini App HMAC must not pass as a widget's."""
    fields = {"id": str(TELEGRAM_ID), "auth_date": str(int(time.time()))}
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    mini_app_secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(mini_app_secret, check.encode(), hashlib.sha256).hexdigest()

    assert world.client.post(WIDGET, json=fields).status_code == 401


def test_the_same_widget_payload_cannot_open_a_second_session(world: World) -> None:
    payload = widget_payload()
    assert world.client.post(WIDGET, json=payload).status_code == 200
    world.client.cookies.clear()

    replay = world.client.post(WIDGET, json=payload)

    assert replay.status_code == 401
    assert len(world.scope.session_repository.sessions) == 1


def test_a_typed_in_telegram_id_without_a_signature_is_refused(world: World) -> None:
    response = world.client.post(WIDGET, json={"id": str(TELEGRAM_ID), "auth_date": "1"})
    assert response.status_code in (401, 422)


def test_a_sign_in_posted_from_another_site_is_refused(world: World) -> None:
    response = world.client.post(
        WIDGET, json=widget_payload(), headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403
    assert not response.headers.get_list("set-cookie")


def test_a_sign_in_from_the_mini_apps_own_origin_is_accepted(world: World) -> None:
    response = world.client.post(
        WIDGET, json=widget_payload(), headers={"Origin": "https://app.example.com"}
    )
    assert response.status_code == 200


# -- using the session -----------------------------------------------------------


def test_the_cookie_alone_authenticates_mini_app_routes(world: World) -> None:
    assert world.client.get(PROFILE_ROUTE).status_code == 401

    world.client.post(WIDGET, json=widget_payload())

    assert world.client.get(PROFILE_ROUTE).status_code == 200


def test_a_cookie_write_from_another_site_is_refused(world: World) -> None:
    world.client.post(WIDGET, json=widget_payload())

    response = world.client.post(
        "/api/miniapp/profile",
        json={"displayName": "x"},
        headers={"Origin": "https://evil.example"},
    )

    assert response.status_code == 403


def test_the_browser_session_is_not_served_under_a_shops_name(world: World) -> None:
    world.client.post(WIDGET, json=widget_payload())

    response = world.client.get(PROFILE_ROUTE, headers={"X-Shop": uuid.uuid4().hex})

    assert response.status_code == 401


def test_a_forged_cookie_is_refused(world: World) -> None:
    world.client.cookies.set(WEB_ACCESS_COOKIE, "a.b.c", path=ACCESS_COOKIE_PATH)
    assert world.client.get(PROFILE_ROUTE).status_code == 401


def test_an_admin_token_in_the_cookie_is_not_a_customer(world: World) -> None:
    token = world.container.access_tokens.issue(
        subject_type=SubjectType.ADMIN, subject_id=uuid.uuid4(), session_id=uuid.uuid4()
    ).value
    world.client.cookies.set(WEB_ACCESS_COOKIE, token, path=ACCESS_COOKIE_PATH)
    assert world.client.get(PROFILE_ROUTE).status_code == 401


# -- refresh and sign-out ----------------------------------------------------------


def test_refresh_rotates_the_pair_and_keeps_the_session(world: World) -> None:
    world.client.post(WIDGET, json=widget_payload())
    first_refresh = _cookie(world.client, WEB_REFRESH_COOKIE)

    response = world.client.post(REFRESH)

    assert response.status_code == 200
    assert _cookie(world.client, WEB_REFRESH_COOKIE) not in (None, first_refresh)
    assert world.client.get(PROFILE_ROUTE).status_code == 200


def test_refresh_without_a_session_is_a_401(world: World) -> None:
    assert world.client.post(REFRESH).status_code == 401


def test_a_spent_refresh_cookie_ends_the_whole_session(world: World) -> None:
    world.client.post(WIDGET, json=widget_payload())
    stolen = _cookie(world.client, WEB_REFRESH_COOKIE)
    assert world.client.post(REFRESH).status_code == 200

    world.client.cookies.set(WEB_REFRESH_COOKIE, stolen or "", path=REFRESH_COOKIE_PATH)
    assert world.client.post(REFRESH).status_code == 401

    session = next(iter(world.scope.session_repository.sessions.values()))
    assert session.is_revoked


def test_refresh_from_another_site_is_refused(world: World) -> None:
    world.client.post(WIDGET, json=widget_payload())
    response = world.client.post(REFRESH, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_sign_out_revokes_the_session_and_the_cookie_stops_working(world: World) -> None:
    world.client.post(WIDGET, json=widget_payload())
    access = _cookie(world.client, WEB_ACCESS_COOKIE)

    response = world.client.post(LOGOUT)

    assert response.status_code == 200
    cleared = response.headers.get_list("set-cookie")
    assert any(c.startswith(f"{WEB_ACCESS_COOKIE}=") and "max-age=0" in c.lower() for c in cleared)
    # Even a copy of the old cookie kept somewhere is dead now.
    world.client.cookies.set(WEB_ACCESS_COOKIE, access or "", path=ACCESS_COOKIE_PATH)
    assert world.client.get(PROFILE_ROUTE).status_code == 401


def test_sign_out_with_no_session_still_answers_and_clears(world: World) -> None:
    assert world.client.post(LOGOUT).status_code == 200
