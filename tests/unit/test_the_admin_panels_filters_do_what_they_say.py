"""Filters and forms in the admin panel that answered as if nothing was chosen.

FastAPI ignores a query parameter it does not declare, so a filter the panel
sent under a name the endpoint never read changed nothing, with no error:

- coupons: the panel's active / archived / expired filter (`state`) was not a
  parameter, so all three showed the same list;
- dashboard: the 7 / 30 / 90-day selector sent `days`, and the cards always
  covered fourteen;
- the reseller portal's bot texts had no endpoint at all; the check that keeps
  a reseller's wording from breaking their bot lives in `override_problem`.

The bot's admin area gets the same customer search as the panel.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from geekvpn.application.analytics.dashboard_service import DASHBOARD_DAYS, DashboardService
from geekvpn.application.analytics.ports import WorkQueue
from geekvpn.application.catalog.promotion_admin import PromotionAdminService, coupon_state
from geekvpn.domain.analytics.revenue import RevenueTotals
from geekvpn.domain.catalog.enums import PublicationState
from geekvpn.domain.catalog.window import TimeWindow
from geekvpn.presentation.bot.handlers.admin import customers_matching
from geekvpn.presentation.bot.ui import copy as C
from tests.catalog_fakes import NOW, FakeAudit, FakeClock, FakeCouponRepository, make_coupon

pytestmark = pytest.mark.unit


# -- coupons ---------------------------------------------------------------------


def _coupons() -> tuple[PromotionAdminService, dict[str, uuid.UUID]]:
    repo = FakeCouponRepository()
    made = {
        "active": make_coupon(code="LIVE", window=TimeWindow(ends_at=NOW + timedelta(days=3))),
        "open_ended": make_coupon(code="FOREVER"),
        "expired": make_coupon(code="GONE", window=TimeWindow(ends_at=NOW - timedelta(days=1))),
        "archived": make_coupon(code="OLD", state=PublicationState.ARCHIVED),
        "draft": make_coupon(code="SOON", state=PublicationState.DRAFT),
    }
    for coupon in made.values():
        repo.items[coupon.id] = coupon
    service = PromotionAdminService(
        coupons=repo,
        campaigns=None,  # type: ignore[arg-type]
        clock=FakeClock(),
        audit=FakeAudit(),  # type: ignore[arg-type]
    )
    return service, {name: coupon.id for name, coupon in made.items()}


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("active", {"active", "open_ended"}),
        ("expired", {"expired"}),
        ("archived", {"archived"}),
        ("draft", {"draft"}),
    ],
)
async def test_each_coupon_filter_shows_its_own_coupons(state: str, expected: set[str]) -> None:
    service, ids = _coupons()

    shown = {coupon.id for coupon in await service.list_coupons(state=state)}

    assert shown == {ids[name] for name in expected}


async def test_no_filter_still_lists_everything() -> None:
    service, ids = _coupons()

    assert len(await service.list_coupons()) == len(ids)


def test_a_coupon_whose_window_ended_reads_as_expired() -> None:
    coupon = make_coupon(window=TimeWindow(ends_at=NOW))

    assert coupon_state(coupon, now=NOW) == "expired"
    assert coupon_state(coupon, now=NOW - timedelta(seconds=1)) == "active"


# -- dashboard -------------------------------------------------------------------


class _Revenue:
    def __init__(self) -> None:
        self.ranges: list[Any] = []

    def totals(self, range: Any) -> RevenueTotals:
        self.ranges.append(range)
        return RevenueTotals()

    def net_revenue_by_bucket(self, range: Any) -> dict[Any, float]:
        return {}


@pytest.mark.parametrize("days", [1, 7, 30, 90])
def test_the_dashboard_covers_the_period_the_selector_chose(days: int) -> None:
    revenue = _Revenue()
    readers = SimpleNamespace(
        revenue=revenue,
        work_queue=SimpleNamespace(pending=lambda *, now: WorkQueue()),
        nodes=SimpleNamespace(usage=lambda range: []),
    )

    DashboardService(readers=readers, clock=FakeClock()).build(days=days)  # type: ignore[arg-type]

    this_period = revenue.ranges[0]
    assert this_period.days == days


def test_the_dashboard_still_defaults_to_two_weeks() -> None:
    revenue = _Revenue()
    readers = SimpleNamespace(
        revenue=revenue,
        work_queue=None,
        nodes=SimpleNamespace(usage=lambda range: []),
    )

    DashboardService(readers=readers, clock=FakeClock()).build()  # type: ignore[arg-type]

    assert revenue.ranges[0].days == DASHBOARD_DAYS


# -- a reseller's wording for their bot --------------------------------------------


def test_emptying_a_text_is_always_allowed() -> None:
    """Empty means "follow ours", never a blank screen."""
    assert C.override_problem("WELCOME_NEW", "") is None
    assert C.override_problem("WELCOME_NEW", "   ") is None


def test_a_text_that_keeps_its_placeholders_is_saved() -> None:
    needed = C.placeholders("WELCOME_NEW")
    body = "سلام! " + " ".join(f"{{{name}}}" for name in needed)

    assert C.override_problem("WELCOME_NEW", body) is None


def test_a_text_that_drops_a_placeholder_is_refused_and_names_it() -> None:
    needed = C.placeholders("WELCOME_NEW")
    assert needed, "the welcome is expected to carry placeholders"

    problem = C.override_problem("WELCOME_NEW", "سلام!")

    assert problem is not None
    assert all(f"{{{name}}}" in problem for name in needed)


@pytest.mark.parametrize("body", ["سلام {brnd}", "قیمت {", "قیمت }"])
def test_an_unknown_placeholder_or_a_lone_brace_is_refused(body: str) -> None:
    """Either would raise in `str.format` on every customer who opened the screen."""
    body = body + " " + " ".join(f"{{{name}}}" for name in C.placeholders("WELCOME_NEW"))

    assert C.override_problem("WELCOME_NEW", body) is not None


def test_a_text_too_long_for_telegram_is_refused() -> None:
    assert C.override_problem("RULES", "x" * (C.OVERRIDE_MAX_LENGTH + 1)) is not None


def test_every_refusal_message_formats() -> None:
    """The refusals are themselves `.format`-ed; a brace in one broke it once."""
    C.OVERRIDE_TOO_LONG.format(limit=1)
    C.OVERRIDE_MISSING.format(names="{x}")
    C.OVERRIDE_UNKNOWN.format(names="{x}")


# -- the bot's customer search -----------------------------------------------------


class _Users:
    def __init__(self, *found: Any) -> None:
        self.found = list(found)
        self.queries: list[str] = []

    async def search(self, *, query: str, limit: int) -> tuple[list[Any], int]:
        self.queries.append(query)
        return self.found[:limit], len(self.found)


def _person(name: str, *, reseller: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(display_name=name, username=None, telegram_id=1, reseller_id=reseller)


async def test_the_bot_finds_customers_by_name_or_username() -> None:
    users = _Users(_person("علی"))

    found = await customers_matching(users, "@ali_r")

    assert [user.display_name for user in found] == ["علی"]
    assert users.queries == ["@ali_r"]


async def test_the_bots_search_leaves_out_resellers_customers() -> None:
    """The card it opens acts in the platform's shop."""
    users = _Users(_person("ما"), _person("نماینده", reseller=str(uuid.uuid4())))

    found = await customers_matching(users, "علی")

    assert [user.display_name for user in found] == ["ما"]
