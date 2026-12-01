"""ZarinPal, Zibal and AqayePardakht.

Three providers, one shape, and the shape is `PaymentGateway` - so checkout,
the bot and the Mini App never learn a provider's name.

**The unit is the thing to get right.** This platform stores Toman. ZarinPal
and Zibal both take Rial; AqayePardakht takes Toman. A missing or a spurious
factor of ten is not a bug that looks like a bug - it is a customer charged a
tenth of the price, or ten times it, with every screen reporting success. So
the conversion lives on each adapter as a single named constant, and a test
pins all three against a known figure.

Verification is idempotent by construction on all three: they answer "already
verified" rather than failing, and every one of them is called by the callback
*and* by an operator pressing a button, sometimes at once.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

import httpx

from geekvpn.domain.catalog.money import Money
from geekvpn.domain.payments.enums import (
    PaymentMethod,
    RefundDestination,
    VerificationOutcome,
)
from geekvpn.domain.payments.gateway import (
    CheckoutInstruction,
    GatewayCapabilities,
    RefundResult,
    VerificationResult,
)
from geekvpn.infrastructure.logging.setup import get_logger
from geekvpn.infrastructure.outbound_proxy import proxy_for
from geekvpn.infrastructure.payments.atlaspay import AtlasPayGateway
from geekvpn.infrastructure.payments.crypto_gateways import (
    ExchangeRates,
    NowPaymentsGateway,
    PlisioGateway,
    TonGateway,
)
from geekvpn.infrastructure.payments.isunnymoney import IsunnyMoneyGateway
from geekvpn.infrastructure.payments.stars import StarsGateway

logger = get_logger(__name__)

#: A payment page is a person waiting on a redirect. Short, and shorter than
#: the customer's patience rather than the provider's timeout.
TIMEOUT_SECONDS = 15.0

#: What every one of these can do. Auto-verified, redirect-based, and no online
#: refund: all three refund through their own panel on a settlement cycle, so
#: claiming otherwise here would promise a customer their money back in a way
#: the code cannot deliver.
ONLINE_CAPABILITIES: Final[GatewayCapabilities] = GatewayCapabilities(
    supports_auto_verification=True,
    supports_online_refund=False,
    supports_partial_refund=False,
    requires_redirect=True,
    requires_manual_review=False,
)

#: Iranian banking quotes Rial; this platform stores Toman.
RIAL_PER_TOMAN: Final = 10


class GatewayCallFailed(RuntimeError):
    """The provider refused or could not be reached.

    One type for both, because the caller does the same thing either way -
    leave the payment unpaid and tell the customer to try again. Which of the
    two it was belongs in the log, not in the customer's message.
    """


def _post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        response = httpx.post(url, json=payload, timeout=TIMEOUT_SECONDS, proxy=proxy_for(url))
    except httpx.HTTPError as failure:
        raise GatewayCallFailed(str(failure)) from failure
    try:
        body = response.json()
    except ValueError as failure:
        raise GatewayCallFailed(response.text[:200]) from failure
    if not isinstance(body, dict):
        raise GatewayCallFailed("The provider did not answer with an object.")
    return body


@dataclass(slots=True)
class ZarinPalGateway:
    """https://payment.zarinpal.com - v4 REST.

    Amounts in **Rial**.
    """

    merchant_id: str
    key: str = "zarinpal"
    title_fa: str = "درگاه زرین‌پال"
    method: PaymentMethod = PaymentMethod.GATEWAY
    capabilities: GatewayCapabilities = ONLINE_CAPABILITIES
    base_url: str = "https://payment.zarinpal.com"

    def begin(
        self,
        *,
        payment_id: str,
        amount: Money,
        user_id: int,
        invoice_number: str,
        callback_url: str | None = None,
    ) -> CheckoutInstruction:
        body = _post(
            f"{self.base_url}/pg/v4/payment/request.json",
            {
                "merchant_id": self.merchant_id,
                "amount": amount.amount * RIAL_PER_TOMAN,
                "callback_url": callback_url or "",
                "description": invoice_number,
            },
        )
        data = body.get("data") or {}
        authority = str(data.get("authority") or "")
        if not authority:
            logger.info("gateway.zarinpal.refused", detail=str(body.get("errors"))[:200])
            raise GatewayCallFailed("ZarinPal did not issue an authority.")

        return CheckoutInstruction(
            payment_id=payment_id,
            method=PaymentMethod.GATEWAY,
            amount=amount,
            redirect_url=f"{self.base_url}/pg/StartPay/{authority}",
            # The authority is the reference the callback comes back with and
            # the one `verify` needs. It goes on the payment row.
            metadata={"authority": authority, "gateway": self.key},
        )

    def verify(self, *, payment_id: str, reference: str, expected: Money) -> VerificationResult:
        try:
            body = _post(
                f"{self.base_url}/pg/v4/payment/verify.json",
                {
                    "merchant_id": self.merchant_id,
                    "amount": expected.amount * RIAL_PER_TOMAN,
                    "authority": reference,
                },
            )
        except GatewayCallFailed as failure:
            # Unreachable is not "unpaid". Answering FAILED here would let a
            # sweeper cancel a payment the customer completed.
            return VerificationResult(
                outcome=VerificationOutcome.INCONCLUSIVE, message_fa=str(failure)[:200]
            )

        data = body.get("data") or {}
        code = int(data.get("code") or 0)
        # 100 is verified now, 101 is verified already. Both mean paid, and
        # treating 101 as a failure is how a retried callback reverses a
        # successful payment.
        if code in (100, 101):
            return VerificationResult(
                outcome=VerificationOutcome.CONFIRMED,
                reference=str(data.get("ref_id") or reference),
                amount=expected,
            )
        return VerificationResult(
            outcome=VerificationOutcome.DECLINED, message_fa=f"ZarinPal code {code}"
        )

    def refund(self, *, payment_id: str, reference: str, amount: Money) -> RefundResult:
        """Declines, so the caller falls back to the wallet.

        ZarinPal refunds run on a settlement cycle from their own panel. A
        `True` here would tell a customer their money is on its way back when
        nothing has been asked of anybody.
        """
        return RefundResult(
            succeeded=False,
            destination=RefundDestination.WALLET,
            message_fa="بازگشت وجه این درگاه به کیف پول انجام می‌شه.",
        )


@dataclass(slots=True)
class ZibalGateway:
    """https://gateway.zibal.ir - v1.

    Amounts in **Rial**.
    """

    merchant_id: str
    key: str = "zibal"
    title_fa: str = "درگاه زیبال"
    method: PaymentMethod = PaymentMethod.GATEWAY
    capabilities: GatewayCapabilities = ONLINE_CAPABILITIES
    base_url: str = "https://gateway.zibal.ir"

    def begin(
        self,
        *,
        payment_id: str,
        amount: Money,
        user_id: int,
        invoice_number: str,
        callback_url: str | None = None,
    ) -> CheckoutInstruction:
        body = _post(
            f"{self.base_url}/v1/request",
            {
                "merchant": self.merchant_id,
                "amount": amount.amount * RIAL_PER_TOMAN,
                "callbackUrl": callback_url or "",
                "description": invoice_number,
                "orderId": payment_id,
            },
        )
        if int(body.get("result") or 0) != 100 or not body.get("trackId"):
            logger.info("gateway.zibal.refused", detail=str(body.get("message"))[:200])
            raise GatewayCallFailed("Zibal did not issue a track id.")

        track_id = str(body["trackId"])
        return CheckoutInstruction(
            payment_id=payment_id,
            method=PaymentMethod.GATEWAY,
            amount=amount,
            redirect_url=f"{self.base_url}/start/{track_id}",
            metadata={"authority": track_id, "gateway": self.key},
        )

    def verify(self, *, payment_id: str, reference: str, expected: Money) -> VerificationResult:
        try:
            body = _post(
                f"{self.base_url}/v1/verify",
                {"merchant": self.merchant_id, "trackId": reference},
            )
        except GatewayCallFailed as failure:
            return VerificationResult(
                outcome=VerificationOutcome.INCONCLUSIVE, message_fa=str(failure)[:200]
            )

        result = int(body.get("result") or 0)
        # 100 verified, 201 already verified.
        if result in (100, 201):
            mismatch = _zibal_mismatch(body, payment_id=payment_id, expected=expected)
            if mismatch is not None:
                return mismatch
            return VerificationResult(
                outcome=VerificationOutcome.CONFIRMED,
                reference=str(body.get("refNumber") or reference),
                amount=expected,
            )
        return VerificationResult(
            outcome=VerificationOutcome.DECLINED, message_fa=f"Zibal result {result}"
        )

    def refund(self, *, payment_id: str, reference: str, amount: Money) -> RefundResult:
        return RefundResult(
            succeeded=False,
            destination=RefundDestination.WALLET,
            message_fa="بازگشت وجه این درگاه به کیف پول انجام می‌شه.",
        )


def _zibal_mismatch(
    body: dict[str, Any], *, payment_id: str, expected: Money
) -> VerificationResult | None:
    """A "paid" answer about some other amount or some other order.

    Unlike ZarinPal and AqayePardakht, Zibal's verify takes no amount, so the
    provider never refuses a mismatch on our behalf - it reports what it took
    and the order it took it for. Both are read back here. The track id is
    ours, issued for this payment's amount, so a difference should never
    happen; if it ever does, a person looks at it (MISMATCH) rather than the
    order being delivered for whatever was paid.
    """
    paid = body.get("amount")
    if paid is not None:
        try:
            paid_rial = int(paid)
        except (TypeError, ValueError):
            paid_rial = -1
        if paid_rial != expected.amount * RIAL_PER_TOMAN:
            return VerificationResult(
                outcome=VerificationOutcome.MISMATCH,
                amount=Money(max(0, paid_rial) // RIAL_PER_TOMAN),
                message_fa="مبلغ تأییدشدهٔ زیبال با مبلغ سفارش یکی نیست.",
            )
    order = body.get("orderId")
    if order is not None and str(order) != payment_id:
        return VerificationResult(
            outcome=VerificationOutcome.MISMATCH,
            message_fa="شناسهٔ سفارش در پاسخ زیبال با این پرداخت یکی نیست.",
        )
    return None


@dataclass(slots=True)
class AqayePardakhtGateway:
    """https://panel.aqayepardakht.ir - v2.

    Amounts in **Toman**, unlike the other two. That difference is the single
    most dangerous line in this file: the same number sent to the wrong
    provider is a customer charged ten times or a tenth.
    """

    merchant_id: str
    key: str = "aqayepardakht"
    title_fa: str = "درگاه آقای پرداخت"
    method: PaymentMethod = PaymentMethod.GATEWAY
    capabilities: GatewayCapabilities = ONLINE_CAPABILITIES
    base_url: str = "https://panel.aqayepardakht.ir"

    def begin(
        self,
        *,
        payment_id: str,
        amount: Money,
        user_id: int,
        invoice_number: str,
        callback_url: str | None = None,
    ) -> CheckoutInstruction:
        body = _post(
            f"{self.base_url}/api/v2/create",
            {
                "pin": self.merchant_id,
                # Toman. No conversion, and the absence is deliberate.
                "amount": amount.amount,
                "callback": callback_url or "",
                "invoice_id": invoice_number,
            },
        )
        transaction = str(body.get("transid") or "")
        if str(body.get("status") or "") != "success" or not transaction:
            logger.info("gateway.aqayepardakht.refused", detail=str(body.get("code"))[:200])
            raise GatewayCallFailed("AqayePardakht did not issue a transaction id.")

        return CheckoutInstruction(
            payment_id=payment_id,
            method=PaymentMethod.GATEWAY,
            amount=amount,
            redirect_url=f"{self.base_url}/startpay/{transaction}",
            metadata={"authority": transaction, "gateway": self.key},
        )

    def verify(self, *, payment_id: str, reference: str, expected: Money) -> VerificationResult:
        try:
            body = _post(
                f"{self.base_url}/api/v2/verify",
                {
                    "pin": self.merchant_id,
                    "amount": expected.amount,
                    "transid": reference,
                },
            )
        except GatewayCallFailed as failure:
            return VerificationResult(
                outcome=VerificationOutcome.INCONCLUSIVE, message_fa=str(failure)[:200]
            )

        code = str(body.get("code") or "")
        # "1" verified, "2" already verified.
        if code in ("1", "2"):
            return VerificationResult(
                outcome=VerificationOutcome.CONFIRMED, reference=reference, amount=expected
            )
        return VerificationResult(
            outcome=VerificationOutcome.DECLINED, message_fa=f"AqayePardakht code {code}"
        )

    def refund(self, *, payment_id: str, reference: str, amount: Money) -> RefundResult:
        return RefundResult(
            succeeded=False,
            destination=RefundDestination.WALLET,
            message_fa="بازگشت وجه این درگاه به کیف پول انجام می‌شه.",
        )


#: Every provider this platform can be configured with, by the key stored on a
#: payment row. Keys are persisted forever, so none may ever be renamed.
BUILDERS: Final[dict[str, type]] = {
    "zarinpal": ZarinPalGateway,
    "zibal": ZibalGateway,
    "aqayepardakht": AqayePardakhtGateway,
    # Card-to-card with automatic confirmation rather than a redirect, and it
    # takes Toman. Its own module because almost nothing above is true of it.
    "atlaspay": AtlasPayGateway,
    # Crypto that confirms itself. They price in dollars or TON, so they also
    # take the operator's exchange rates.
    "nowpayments": NowPaymentsGateway,
    "plisio": PlisioGateway,
    "ton": TonGateway,
    # Paid inside Telegram to the shop's own bot. Needs that bot's token,
    # which the registry hands it.
    "stars": StarsGateway,
    # Nabik's redirect gateway, in Toman. Its order id is an integer from a
    # database sequence, which the registry hands it.
    "isunnymoney": IsunnyMoneyGateway,
}

#: The providers that convert from Toman at the operator's rates.
PRICED_IN_CRYPTO: Final = frozenset({"nowpayments", "plisio", "ton"})


def build(
    provider: str,
    merchant_id: str,
    *,
    rates: Callable[[], ExchangeRates] | None = None,
    bot_token: Callable[[], str] | None = None,
    order_ids: Callable[[], int] | None = None,
) -> Any:
    gateway_type = BUILDERS[provider]
    if provider in PRICED_IN_CRYPTO and rates is not None:
        return gateway_type(merchant_id=merchant_id, rates=rates)
    if provider == "stars" and bot_token is not None:
        return gateway_type(merchant_id=merchant_id, bot_token=bot_token)
    if provider == "isunnymoney" and order_ids is not None:
        return gateway_type(merchant_id=merchant_id, next_order_id=order_ids)
    return gateway_type(merchant_id=merchant_id)


__all__ = [
    "BUILDERS",
    "ONLINE_CAPABILITIES",
    "PRICED_IN_CRYPTO",
    "RIAL_PER_TOMAN",
    "AqayePardakhtGateway",
    "AtlasPayGateway",
    "GatewayCallFailed",
    "ZarinPalGateway",
    "ZibalGateway",
    "build",
]
