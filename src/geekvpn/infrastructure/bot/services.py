"""Assembling ``BotServices``.

The missing piece. Eight ports had no implementations, and even once they had
one there was nowhere that built them into the bundle every handler declares.

The assembly deliberately lives here rather than in ``create_dispatcher``.
``BotServices`` needs a database session, and a dispatcher is constructed once
per process, so a bundle built there would either hold a session for the
lifetime of the bot or hold none at all. ``IdentityMiddleware`` already opens a
unit of work per update, which is the only correct place to build it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from geekvpn.application.bot.services import BotServices
from geekvpn.application.platform.settings_service import (
    CARD_FOR_NEW_CUSTOMERS,
    DAILY_PURCHASE_LIMIT,
)
from geekvpn.domain.analytics.calendar import to_jalali
from geekvpn.infrastructure.bot.checkout import BotCheckoutAdapter
from geekvpn.infrastructure.bot.ownership import BotServiceOwnership
from geekvpn.infrastructure.bot.readers import (
    SqlProfileReader,
    SqlReferralSummaryReader,
    SqlServerStatusReader,
    SqlSubscriptionCardReader,
)
from geekvpn.infrastructure.bot.sync_readers import (
    SyncBridge,
    SyncPreferencesCardStore,
    SyncTicketCardReader,
    SyncWalletCardReader,
)
from geekvpn.infrastructure.bot.trial import BotTrialAdapter
from geekvpn.infrastructure.di.scope import RequestScope


def build_bot_services(
    scope: RequestScope,
    *,
    fetch_receipt: Callable[[str], Awaitable[bytes]] | None = None,
) -> BotServices:
    """Build the bundle for one update.

    :param fetch_receipt: downloads a Telegram file so a receipt can be
        fingerprinted from its bytes. Without it ``attach_receipt`` refuses:
        see the note in ``bot/checkout.py`` about why hashing the file id is
        not an acceptable fallback.
    """
    container = scope.container
    bridge = SyncBridge(
        container=container,
        users=scope.users,
        # Read off the scope the middleware already resolved, so the
        # synchronous half - where payments live - builds a scope for the same
        # shop the async half is serving.
        reseller_id=scope.reseller.id if scope.reseller is not None else None,
    )
    jalali_year, _, _ = to_jalali(container.clock.now().date())

    return BotServices(
        subscriptions=SqlSubscriptionCardReader(
            users=scope.users,
            subscriptions=scope.subscriptions,
            orders=scope.orders,
            plans=scope.catalog_plans,
            products=scope.catalog_products,
            categories=scope.catalog_categories,
            rotate=scope.subscription_admin.rotate_access,
            commit=scope.session.commit,
        ),
        wallet=SyncWalletCardReader(bridge),
        referrals=SqlReferralSummaryReader(session=scope.session, users=scope.users),
        profiles=SqlProfileReader(users=scope.users, orders=scope.orders),
        servers=SqlServerStatusReader(nodes=scope.nodes),
        tickets=SyncTicketCardReader(bridge),
        preferences=SyncPreferencesCardStore(bridge),
        checkout=BotCheckoutAdapter(
            bridge=bridge,
            quoting=scope.quoting,
            orders=scope.order_service,
            order_repository=scope.orders,
            provisioning=scope.provisioning,
            session=scope.session,
            plans=scope.catalog_plans,
            coupons=scope.catalog_coupons,
            subscriptions=scope.subscriptions,
            clock=container.clock,
            jalali_year=jalali_year,
            fetch_receipt=fetch_receipt,
            daily_limit=lambda: scope.settings_service.get(DAILY_PURCHASE_LIMIT),
            card_for_new_customers=lambda: scope.settings_service.get(CARD_FOR_NEW_CUSTOMERS),
            cache=container.cache,
        ),
        trial=BotTrialAdapter(
            trial=scope.free_trial,
            settings=scope.settings_service,
            session=scope.session,
            telegram_id=bridge.telegram_id,
        ),
        ownership=BotServiceOwnership(
            users=scope.users,
            subscriptions=scope.subscriptions,
            orders=scope.orders,
            session=scope.session,
            settings=scope.settings_service,
            bridge=bridge,
            reseller_id=scope.reseller.id if scope.reseller is not None else None,
            refunds=scope.unused_refund,
        ),
    )


__all__ = ["build_bot_services"]
