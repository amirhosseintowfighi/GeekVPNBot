"""The bot's ``CheckoutService`` port, over the real payment services.

This is the only adapter that moves money, so it is the one worth reading twice.

The shapes on either side are genuinely different, and the difference is not
cosmetic. The bot asks "start a card payment for this plan"; the payment service
asks for an invoice with itemised lines and a gateway key. Turning the first
into the second means pricing the plan and recording an order, so this adapter
performs three steps in a fixed order:

1. **Quote** the plan asynchronously, so the customer is charged today's price
   with today's discounts.
2. **Place an order**, because provisioning is driven by the order and an
   approved payment with no order behind it is money taken for nothing.
3. **Begin the payment** synchronously and stamp the resulting invoice id back
   onto the order, which is the link ``OrderPaymentBridge`` follows when the
   payment is later approved.

If step 3 fails the order stays PENDING and unpaid, which is the safe direction
to fail in: a customer with an abandoned order is a support question, a payment
with no order is a refund.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from geekvpn.application.bot.read_models import (
    CardPaymentDetails,
    CryptoPaymentDetails,
    GatewayScreen,
    PendingPayment,
    SubscriptionCard,
)
from geekvpn.application.bot.read_models import (
    PaymentMethod as CardMethod,
)
from geekvpn.application.bot.read_models import (
    PaymentState as CardPaymentState,
)
from geekvpn.application.catalog.quoting_service import QuotingService
from geekvpn.application.payments.checkout_service import CheckoutRequest, CheckoutResult
from geekvpn.application.ports.cache import Cache
from geekvpn.application.ports.clock import Clock
from geekvpn.application.provisioning.order_service import OrderService
from geekvpn.application.provisioning.provisioning_service import ProvisioningService
from geekvpn.domain.catalog.errors import CouponExhausted
from geekvpn.domain.catalog.money import Money
from geekvpn.domain.catalog.pricing import PriceQuote
from geekvpn.domain.payments.enums import PaymentMethod, PaymentState
from geekvpn.domain.payments.errors import CardNotForNewCustomers, CheckoutInProgress
from geekvpn.domain.payments.invoice import InvoiceLine
from geekvpn.domain.payments.payment import Payment
from geekvpn.domain.payments.proof import PaymentProof
from geekvpn.domain.provisioning.errors import DailyPurchaseLimitReached, DeliveryPending
from geekvpn.domain.provisioning.order import Order
from geekvpn.domain.provisioning.subscription import Subscription
from geekvpn.infrastructure.bot.readers import to_card
from geekvpn.infrastructure.bot.sync_readers import SyncBridge
from geekvpn.infrastructure.di.sync_scope import SyncScope
from geekvpn.infrastructure.logging.setup import get_logger
from geekvpn.infrastructure.persistence.repositories.catalog import (
    SqlAlchemyCouponRepository,
    SqlAlchemyPlanRepository,
)
from geekvpn.infrastructure.persistence.repositories.provisioning import (
    SqlAlchemyOrderRepository,
    SqlAlchemySubscriptionRepository,
)

#: MiB per GiB; plans are sold in GiB and orders record MiB.
logger = get_logger(__name__)

MIB_PER_GIB = 1024

#: Gateway keys, matching the adapters in ``application/payments/adapters.py``.
CARD = "card"
CRYPTO = "crypto"
WALLET = "wallet"

#: One wallet purchase in flight per customer (see `_one_wallet_checkout`).
#: Longer than any panel call provisioning makes, short enough that a process
#: killed mid-purchase does not lock the customer out for long.
_WALLET_IN_FLIGHT_PREFIX = "checkout:wallet:in_flight:"
_WALLET_IN_FLIGHT_TTL_SECONDS = 120

#: How far back to look for an unpaid card payment when a receipt photo
#: arrives with no flow behind it. Anything older is a payment the
#: customer has forgotten about, not the one they just made.
_RECENT_PAYMENTS = 20

_CARD_STATE: dict[PaymentState, CardPaymentState] = {
    PaymentState.AWAITING_PROOF: CardPaymentState.AWAITING_PROOF,
    PaymentState.PENDING_REVIEW: CardPaymentState.PENDING_REVIEW,
    PaymentState.APPROVED: CardPaymentState.APPROVED,
    PaymentState.REJECTED: CardPaymentState.REJECTED,
}

_CARD_METHOD: dict[PaymentMethod, CardMethod] = {
    PaymentMethod.CARD: CardMethod.CARD,
    PaymentMethod.CRYPTO: CardMethod.CRYPTO,
    PaymentMethod.WALLET: CardMethod.WALLET,
}


class BotCheckoutAdapter:
    """Implements the bot's ``CheckoutService`` port."""

    def __init__(
        self,
        *,
        bridge: SyncBridge,
        quoting: QuotingService,
        orders: OrderService,
        order_repository: SqlAlchemyOrderRepository,
        provisioning: ProvisioningService,
        session: AsyncSession,
        plans: SqlAlchemyPlanRepository,
        coupons: SqlAlchemyCouponRepository,
        subscriptions: SqlAlchemySubscriptionRepository,
        clock: Clock,
        jalali_year: int,
        crypto_network: str = "TRC20",
        #: Downloads a Telegram file so its bytes can be fingerprinted. Optional
        #: only so the adapter stays constructible in tests; `attach_receipt`
        #: refuses rather than falling back to hashing the file id.
        fetch_receipt: Callable[[str], Awaitable[bytes]] | None = None,
        #: The shop's cap on new services per customer per day; 0 is no cap.
        #: Read per checkout, so an operator's change applies to the next one.
        daily_limit: Callable[[], Awaitable[int]] | None = None,
        #: Whether card-to-card is offered to somebody who has never bought.
        #: Fake receipts come almost entirely from accounts with no history.
        card_for_new_customers: Callable[[], Awaitable[bool]] | None = None,
        #: Shared with the bot process, so one wallet purchase per customer is
        #: in flight across both front-ends. None skips the guard (tests).
        cache: Cache | None = None,
    ) -> None:
        self._cache = cache
        self._daily_limit = daily_limit
        self._card_for_new = card_for_new_customers
        self._bridge = bridge
        self._quoting = quoting
        self._orders = orders
        self._order_repository = order_repository
        self._provisioning = provisioning
        self._session = session
        self._plans = plans
        self._coupons = coupons
        self._subscriptions = subscriptions
        self._clock = clock
        self._jalali_year = jalali_year
        self._crypto_network = crypto_network
        self._fetch_receipt = fetch_receipt

    # -- buying a plan -----------------------------------------------------

    async def pay_from_wallet(
        self,
        user_id: uuid.UUID,
        *,
        plan_id: uuid.UUID,
        coupon_code: str | None = None,
        renews_subscription_id: str | None = None,
        custom_gib: int | None = None,
    ) -> SubscriptionCard:
        """Debit the wallet and deliver the service in one call.

        Unlike card and crypto there is no proof step: the wallet gateway
        settles inside ``begin``, the sync scope publishes ``PaymentApproved``,
        and ``OrderPaymentBridge`` moves the order to PAID before that
        transaction commits. Provisioning then runs here, so what the customer
        waits for is the panel rather than a reviewer.
        """
        telegram_id = await self._require_telegram_id(user_id)
        async with self._one_wallet_checkout(telegram_id):
            return await self._pay_from_wallet(
                user_id,
                plan_id=plan_id,
                coupon_code=coupon_code,
                renews_subscription_id=renews_subscription_id,
                custom_gib=custom_gib,
            )

    @contextlib.asynccontextmanager
    async def _one_wallet_checkout(self, telegram_id: int) -> AsyncIterator[None]:
        """Refuse a second wallet purchase while the first is still running.

        Concurrent, not sequential: the key is dropped the moment the first
        finishes, so buying two services one after the other still works. The
        TTL only matters if a process dies holding it.

        Fails open, like the rate limiter: with Redis down the guard is gone,
        and checkout keeps working rather than refusing everybody.
        """
        if self._cache is None:
            yield
            return
        key = f"{_WALLET_IN_FLIGHT_PREFIX}{telegram_id}"
        try:
            acquired = await self._cache.add_if_absent(
                key, "1", ttl_seconds=_WALLET_IN_FLIGHT_TTL_SECONDS
            )
        except Exception:
            logger.warning("checkout.wallet_guard_unavailable", exc_info=True)
            yield
            return
        if not acquired:
            raise CheckoutInProgress()
        try:
            yield
        finally:
            try:
                await self._cache.delete(key)
            except Exception:
                logger.warning("checkout.wallet_guard_release_failed", exc_info=True)

    async def _pay_from_wallet(
        self,
        user_id: uuid.UUID,
        *,
        plan_id: uuid.UUID,
        coupon_code: str | None,
        renews_subscription_id: str | None,
        custom_gib: int | None,
    ) -> SubscriptionCard:
        _, order = await self._begin(
            user_id,
            plan_id,
            coupon_code,
            gateway_key=WALLET,
            renews=renews_subscription_id,
            custom_gib=custom_gib,
        )

        # The order was marked PAID by the *other* scope. This session created
        # it moments ago and still holds the PENDING copy in its identity map,
        # so `provision` would read a stale state and refuse. Expiring is what
        # forces the re-read; without it wallet checkout fails every time.
        self._session.expire_all()

        try:
            subscription = await self._provisioning.provision(order.id)
        except Exception as failure:
            # The money is ours and the order says so. Persist whatever state
            # provisioning reached - it marks the order FAILED for the retry
            # queue - and tell the customer the truth instead of the generic
            # apology, which reads as "your payment vanished".
            await self._session.commit()
            # `from failure`, never `from None`. Suppressing the cause here
            # produced a log line containing only this apology - the one thing
            # already visible on the customer's screen - and threw away the
            # panel error underneath it, which is the only part worth keeping.
            raise DeliveryPending(
                "پرداختت انجام شد، ولی ساخت اکانت هنوز کامل نشده. "
                "پشتیبانی در جریانه و سرویس به‌زودی فعال می‌شه.",
                order_id=order.id,
            ) from failure

        return to_card(subscription, order)

    async def methods(self, user_id: uuid.UUID | None = None) -> list[tuple[str, str]]:
        """(key, label) for everything this shop can take money by.

        Read from the registry, which is built per shop - so a reseller sees
        their own gateways and never one they have not configured. With a
        customer, card-to-card is left out when the shop keeps it from people
        who have never bought.
        """
        hide_card = user_id is not None and await self._card_closed_to(user_id)

        def work(scope: SyncScope) -> list[tuple[str, str]]:
            return [
                (gateway.key, gateway.title_fa)
                for gateway in scope.gateways.all()
                # The wallet is offered by the screen itself, when the balance
                # covers the price. Listing it here as well would show it twice
                # to somebody who can afford it and once to somebody who
                # cannot, which is the wrong way round.
                if gateway.key != WALLET and not (hide_card and gateway.key == CARD)
            ]

        return await self._bridge.run(work)

    async def _card_closed_to(self, user_id: uuid.UUID) -> bool:
        if self._card_for_new is None or await self._card_for_new():
            return False
        telegram_id = await self._bridge.telegram_id(user_id)
        if telegram_id is None:
            return True
        return not await self._order_repository.has_completed_order(telegram_id)

    async def _refuse_card_to_newcomers(self, user_id: uuid.UUID, gateway_key: str) -> None:
        """The same rule as `methods`, for a request that skipped the list."""
        if gateway_key == CARD and await self._card_closed_to(user_id):
            raise CardNotForNewCustomers()

    async def begin_gateway(
        self,
        user_id: uuid.UUID,
        *,
        plan_id: uuid.UUID,
        gateway_key: str,
        coupon_code: str | None = None,
        renews_subscription_id: str | None = None,
        custom_gib: int | None = None,
    ) -> GatewayScreen:
        """Where to send the customer, and what to tell them before they go.

        Two shapes of gateway now, and they are not the same screen. A redirect
        provider gives a link and nothing else - the bank page says the rest. A
        card-to-card provider gives instructions the customer has to *read*
        here, because the transfer happens in their banking app and every digit
        of it comes from this message.

        Returning both means the handler renders whatever the provider gave and
        the bot stays free of provider names.
        """
        result, _ = await self._begin(
            user_id,
            plan_id,
            coupon_code,
            gateway_key=gateway_key,
            renews=renews_subscription_id,
            custom_gib=custom_gib,
        )
        url = result.instruction.redirect_url or ""
        body = result.instruction.instructions_fa or ""
        if not url and not body:
            # A payment screen with nowhere to go and nothing to say. Raised
            # rather than shown, so the handler apologises instead of
            # rendering a dead button.
            raise RuntimeError("The gateway returned neither a link nor instructions.")
        return GatewayScreen(url=url, body_fa=body, payment_id=payment_uuid(result.payment.id))

    async def begin_card(
        self,
        user_id: uuid.UUID,
        *,
        plan_id: uuid.UUID,
        coupon_code: str | None = None,
        renews_subscription_id: str | None = None,
        custom_gib: int | None = None,
    ) -> CardPaymentDetails:
        result, _ = await self._begin(
            user_id,
            plan_id,
            coupon_code,
            gateway_key=CARD,
            renews=renews_subscription_id,
            custom_gib=custom_gib,
        )
        return _card_details(result)

    async def begin_crypto(
        self,
        user_id: uuid.UUID,
        *,
        plan_id: uuid.UUID,
        coupon_code: str | None = None,
        renews_subscription_id: str | None = None,
        custom_gib: int | None = None,
    ) -> CryptoPaymentDetails:
        result, _ = await self._begin(
            user_id,
            plan_id,
            coupon_code,
            gateway_key=CRYPTO,
            renews=renews_subscription_id,
            custom_gib=custom_gib,
        )
        return CryptoPaymentDetails(
            network=result.instruction.network or "",
            asset=result.instruction.network or "",
            amount_display=str(result.instruction.amount.amount),
            address=result.instruction.address or "",
            payment=_to_pending(result),
        )

    # -- topping up --------------------------------------------------------

    async def begin_topup(
        self, user_id: uuid.UUID, *, amount: int, method: str
    ) -> CardPaymentDetails | CryptoPaymentDetails | GatewayScreen:
        """No order is placed: a top-up buys nothing, it moves money inward."""
        telegram_id = await self._require_telegram_id(user_id)
        await self._refuse_card_to_newcomers(user_id, method)
        year = self._jalali_year

        def work(scope: SyncScope) -> CheckoutResult:
            return scope.checkout.begin_topup(
                user_id=telegram_id,
                amount=Money(amount),
                gateway_key=method,
                jalali_year=year,
            )

        result = await self._bridge.run(work)
        if result.instruction.method is PaymentMethod.GATEWAY:
            # An online provider, which shapes neither like a card nor like a
            # crypto address: it has its own screen, the same one a purchase
            # draws. Topping up used to offer exactly two buttons and could
            # not have reached this branch at all.
            return GatewayScreen(
                url=result.instruction.redirect_url or "",
                body_fa=result.instruction.instructions_fa or "",
                payment_id=payment_uuid(result.payment.id),
            )
        if method == CRYPTO:
            return CryptoPaymentDetails(
                network=result.instruction.network or "",
                asset=result.instruction.network or "",
                amount_display=str(result.instruction.amount.amount),
                address=result.instruction.address or "",
                payment=_to_pending(result),
            )
        return _card_details(result)

    # -- proof -------------------------------------------------------------

    async def awaiting_proof(self, user_id: uuid.UUID) -> list[PendingPayment]:
        owner_id = await self._require_telegram_id(user_id)

        def work(scope: SyncScope) -> list[PendingPayment]:
            return [
                _pending_from(payment)
                for payment in scope.payments.list_for_user(owner_id, limit=_RECENT_PAYMENTS)
                if payment.state is PaymentState.AWAITING_PROOF
            ]

        return await self._bridge.run(work)

    async def attach_receipt(
        self, user_id: uuid.UUID, *, payment_id: uuid.UUID, file_id: str
    ) -> PendingPayment:
        """Fingerprint the receipt from its **bytes**, never from the file id.

        Forwarding a photo produces a fresh Telegram file id for identical
        bytes. Digesting the id would therefore make a re-submitted receipt look
        new and quietly defeat `uq_receipt_digest`, which docs/security.md names
        as the primary defence against the same receipt being approved twice.
        """
        owner_id = await self._require_telegram_id(user_id)
        if self._fetch_receipt is None:
            raise RuntimeError(
                "No receipt fetcher is configured, so the image cannot be "
                "fingerprinted. Refusing rather than digesting the file id."
            )
        image = await self._fetch_receipt(file_id)
        proof = PaymentProof.for_card(
            file_id=file_id,
            image_digest=hashlib.sha256(image).hexdigest(),
            submitted_at=self._clock.now(),
        )
        return await self._submit_proof(proof, payment_id, owner_id)

    async def attach_txid(
        self, user_id: uuid.UUID, *, payment_id: uuid.UUID, txid: str
    ) -> PendingPayment:
        proof = PaymentProof.for_crypto(
            txid=txid,
            network=self._crypto_network,
            submitted_at=self._clock.now(),
        )
        return await self._submit_proof(proof, payment_id, await self._require_telegram_id(user_id))

    # -- internals ---------------------------------------------------------

    async def _renewal_target(self, raw: str) -> Subscription | None:
        """The service being renewed, whichever way its id was written.

        Provisioning stores `uuid4().hex`; a service adopted from a link keeps
        the dashed form. The service card turns either into a UUID, and the
        renew button and the Mini App send it back as `str(uuid)` - dashed - so
        a provisioned service was "not this customer's" and its renewal failed
        before anything was charged, with the generic apology.
        """
        found = await self._subscriptions.get(raw)
        if found is not None:
            return found
        try:
            parsed = uuid.UUID(raw)
        except ValueError:
            return None
        for spelling in (parsed.hex, str(parsed)):
            if spelling != raw:
                found = await self._subscriptions.get(spelling)
                if found is not None:
                    return found
        return None

    async def _begin(
        self,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        coupon_code: str | None,
        *,
        gateway_key: str,
        renews: str | None = None,
        custom_gib: int | None = None,
    ) -> tuple[CheckoutResult, Order]:
        telegram_id = await self._require_telegram_id(user_id)
        await self._refuse_card_to_newcomers(user_id, gateway_key)
        if custom_gib is None:
            plan = await self._plans.get(plan_id)
            if plan is None:
                raise LookupError(f"No plan {plan_id}.")
        else:
            # Built, not loaded: a package for the volume the customer typed.
            # Its terms reach the order below exactly as a stored plan's do.
            plan, _ = await self._quoting.custom_package(plan_id=plan_id, monthly_gib=custom_gib)
        if renews is not None:
            # The id arrives from a callback or a request body, and a renewal
            # rewrites the target's quota outright. Unchecked, anyone could
            # buy a 20GB renewal onto a stranger's 100GB service and shrink it.
            target = await self._renewal_target(renews)
            if target is None or target.user_id != telegram_id:
                raise LookupError(f"No subscription {renews} for this customer.")
            # The stored spelling from here on: provisioning finds the service
            # again by the id on the order.
            renews = target.id
        if renews is None:
            await self._check_daily_limit(telegram_id)
        # Read from order history rather than defaulted. Left False, a
        # first-purchase-only coupon is redeemable forever and every
        # returning customer is priced as a new one.
        is_first = not await self._order_repository.has_completed_order(telegram_id)
        quote = await self._quoting.quote(
            plan_id=plan_id,
            user_id=user_id,
            coupon_code=coupon_code,
            is_first_purchase=is_first,
            custom_gib=custom_gib,
        )

        # The plan's terms are copied onto the order, not referenced, so a price
        # change next month cannot rewrite what was sold today.
        order = await self._orders.place(
            user_id=telegram_id,
            jalali_year=self._jalali_year,
            plan_id=str(plan_id),
            plan_name_fa=plan.name_fa,
            duration_days=plan.duration_days,
            list_price=quote.base_price,
            total=quote.total,
            product_id=str(quote.product_id),
            traffic_mib=None if plan.quota_gib is None else plan.quota_gib * MIB_PER_GIB,
            device_limit=plan.device_limit,
            discount=quote.base_price - quote.total,
            coupon_code=coupon_code,
            # What makes this a renewal rather than a second service. Both
            # fields, because provisioning branches on the flag and then reads
            # the id - and an order with one and not the other fails there.
            is_renewal=renews is not None,
            renews_subscription_id=renews,
        )

        await self._record_coupon_use(quote, user_id=user_id, order_id=order.id)

        # Committed before a single Rial moves.
        #
        # The order lives on this async session; the wallet debit, the invoice
        # and `OrderPaymentBridge` all live on the synchronous one. A separate
        # transaction cannot see an uncommitted row, so the bridge looked for
        # this order, found nothing, and left it PENDING - and `provision` then
        # refused, because PENDING to PROVISIONING is not a legal transition.
        # The customer's balance had already gone down by then, and the
        # exception rolled this session back, so the order they had paid for
        # ceased to exist.
        await self._session.commit()

        year = self._jalali_year
        lines = _lines_for(plan.name_fa, quote)

        def work(scope: SyncScope) -> CheckoutResult:
            return scope.checkout.begin(
                CheckoutRequest(
                    user_id=telegram_id,
                    subject_fa=plan.name_fa,
                    lines=lines,
                    gateway_key=gateway_key,
                    jalali_year=year,
                    metadata={"order_id": order.id, "order_number": order.number},
                )
            )

        result = await self._bridge.run(work)

        # The link OrderPaymentBridge follows on approval. Without it an
        # approved payment cannot find its order and nothing gets provisioned.
        # Re-read before writing anything back.
        #
        # The other scope may have advanced this order already: a wallet
        # payment settles inside `checkout.begin`, and `OrderPaymentBridge`
        # marks the order PAID and links the invoice before that call returns.
        # This session still holds the PENDING copy it created moments ago, and
        # `update` applies the whole aggregate - so writing it back overwrote
        # the state the bridge had just committed. The order went back to
        # PENDING, provisioning refused it, and the customer was debited for
        # nothing. The bridge fix alone did not show, because this line undid it
        # a few microseconds later.
        self._session.expire_all()
        order = await self._order_repository.get(order.id) or order

        if order.invoice_id is None:
            # Still unlinked, so no bridge has run: a card or crypto payment,
            # which is approved later. That path does need this write.
            order.invoice_id = result.invoice.id
            await self._order_repository.update(order)

        # Whatever happens next - a panel that will not answer, a node with no
        # capacity - the order and its invoice link are already durable, and
        # the admin panel can retry the delivery rather than an operator
        # reconstructing it from a bank statement.
        await self._session.commit()
        return result, order

    async def _submit_proof(
        self, proof: PaymentProof, payment_id: uuid.UUID, owner_id: int
    ) -> PendingPayment:
        def work(scope: SyncScope) -> PendingPayment:
            # The owner is passed so a customer cannot attach proof to
            # somebody else's payment; ids travel through Telegram messages.
            payment = scope.checkout.submit_proof(
                payment_id=_as_stored_id(payment_id), proof=proof, user_id=owner_id
            )
            return PendingPayment(
                payment_id=payment_uuid(payment.id),
                reference=payment.id,
                amount=payment.amount.amount,
                method=_CARD_METHOD.get(payment.method, CardMethod.CARD),
                state=_CARD_STATE.get(payment.state, CardPaymentState.PENDING_REVIEW),
                created_at=payment.created_at,
            )

        return await self._bridge.run(work)

    async def _record_coupon_use(
        self, quote: PriceQuote, *, user_id: uuid.UUID, order_id: str
    ) -> None:
        """Count the redemption against the coupon.

        `Coupon.redeem` and `record_redemption` both existed and neither had a
        caller, so max_redemptions and max_per_user were decorative: a code
        capped at one use worked for everyone, forever.

        Same transaction as the order, and before it commits. A redemption
        recorded outside it would either be lost when the order rolls back, or
        survive an order that never existed.

        The cap is checked again here, on the locked row. The quote checked it
        on an unlocked read, which two buyers of a one-use code pass together;
        the second to get the lock sees the first's committed use and is
        refused, and the order this would have discounted is never committed.
        """
        if quote.coupon_code is None:
            return
        coupon = await self._coupons.get_by_code_for_update(quote.coupon_code)
        if coupon is None:
            return
        if coupon.is_exhausted:
            raise CouponExhausted("This code has reached its usage limit.", code=coupon.code)
        if await self._coupons.redemption_count_for_user(coupon.id, user_id) >= coupon.max_per_user:
            raise CouponExhausted(
                "You have already used this code.",
                code=coupon.code,
                max_per_user=coupon.max_per_user,
            )

        discount = quote.base_price - quote.total
        coupon.redeem(user_id=user_id, discount=discount)
        await self._coupons.update(coupon)
        await self._coupons.record_redemption(
            coupon_id=coupon.id,
            user_id=user_id,
            # The row `UnpaidOrderRelease` deletes if this order is never paid.
            order_id=_order_uuid(order_id),
            discount=discount.amount,
            redeemed_at=self._clock.now(),
        )

    async def _check_daily_limit(self, telegram_id: int) -> None:
        """Refuse a new service past the shop's daily cap. Renewals are exempt.

        The day is Tehran's, because that is the day the customer and the
        operator both mean; a UTC day would reset at half past three.
        """
        if self._daily_limit is None:
            return
        limit = await self._daily_limit()
        if limit <= 0:
            return
        local = self._clock.now().astimezone(TEHRAN)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        bought = await self._order_repository.count_new_purchases_since(telegram_id, midnight)
        if bought >= limit:
            raise DailyPurchaseLimitReached(limit=limit)

    async def _require_telegram_id(self, user_id: uuid.UUID) -> int:
        telegram_id = await self._bridge.telegram_id(user_id)
        if telegram_id is None:
            raise LookupError(f"No user {user_id}.")
        return telegram_id


#: Iran has kept standard time all year since 2022, so a fixed offset is
#: exact and does not depend on the image shipping a timezone database.
TEHRAN = timezone(timedelta(hours=3, minutes=30))

#: Shown next to every manual payment so the customer knows what "in review"
#: costs them in waiting.
REVIEW_SLA_FA = "بررسی معمولاً کمتر از ۳۰ دقیقه طول می‌کشه."


def _order_uuid(order_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(order_id)
    except ValueError:
        return None


def _lines_for(plan_name_fa: str, quote: PriceQuote) -> list[InvoiceLine]:
    """One line for the plan, one for the deduction.

    The invoice records what was charged *and* what was given, because a
    customer disputing a price needs to see the discount that was applied.
    """
    lines = [InvoiceLine(title_fa=plan_name_fa, amount=quote.base_price.amount)]
    discount = quote.base_price.amount - quote.total.amount
    if discount > 0:
        lines.append(InvoiceLine(title_fa="تخفیف", amount=-discount))
    return lines


def _card_details(result: CheckoutResult) -> CardPaymentDetails:
    """The card this payment was actually told to use.

    Read off the instruction rather than asked of the registry a second time.
    A deployment may hold several destination cards and the registry hands out
    one at random to spread transfers across accounts, so a second lookup was a
    second draw: the customer could be shown a card the payment does not
    record, and the reviewer would then be looking for a transfer to the other
    one.
    """
    card = result.instruction.metadata
    return CardPaymentDetails(
        card_number=card.get("card_number", ""),
        card_holder_fa=card.get("card_holder_fa", ""),
        bank_fa=card.get("bank_name_fa", ""),
        review_sla_fa=REVIEW_SLA_FA,
        payment=_to_pending(result),
    )


def _to_pending(result: CheckoutResult) -> PendingPayment:
    return _pending_from(result.payment, reference=result.invoice.number)


def _pending_from(payment: Payment, *, reference: str | None = None) -> PendingPayment:
    """The invoice number when we have one; the payment id otherwise.

    Reading a payment back on its own does not carry the invoice, and the
    id is what the customer sees on the Mini App payment screen anyway.
    """
    return PendingPayment(
        payment_id=payment_uuid(payment.id),
        reference=reference or payment.id,
        amount=payment.amount.amount,
        method=_CARD_METHOD.get(payment.method, CardMethod.CARD),
        state=_CARD_STATE.get(payment.state, CardPaymentState.AWAITING_PROOF),
        created_at=payment.created_at,
    )


def payment_uuid(value: str) -> uuid.UUID:
    """Public because two routers must agree on how a payment id is spelled.

    Stored ids are hex with no dashes. A `uuid.UUID` serialises with them.
    One endpoint returned the parsed form and another the raw string, so the
    Mini App navigated to a payment id that its own next request could never
    match, and the payment screen waited on a skeleton forever.
    """
    try:
        return uuid.UUID(value)
    except ValueError:
        return uuid.UUID(int=0)


def _as_stored_id(value: uuid.UUID) -> str:
    """The inverse of `payment_uuid`, and it must be exact.

    Payment ids are `uuid4().hex` - thirty-two characters, no dashes - because
    that is what `Uuid4IdGenerator` produces. `str(UUID)` puts the dashes back,
    so a payment created as "e89789f92d04..." was looked up as
    "e89789f9-2d04-...", matched nothing, and every receipt a customer sent was
    refused with the generic apology. The bot layer speaks UUIDs and the
    payment store speaks strings; this is the one place that has to know they
    are written differently.
    """
    return value.hex


__all__ = ["BotCheckoutAdapter"]
