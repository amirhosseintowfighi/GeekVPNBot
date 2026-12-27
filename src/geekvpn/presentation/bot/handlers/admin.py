"""The operator's area, inside the bot.

Approving a receipt and answering a ticket are the two things that keep a
customer waiting, and both lived only in a browser. An operator away from a
desk could see the Telegram notification that a receipt had arrived and could
do nothing about it, which is the gap this closes.

Nothing here is a second implementation. Every action calls the same service
the admin panel calls - `PaymentReviewService`, `TicketService`, `ManageAdmins`
- so a receipt approved from a phone and one approved from the panel take the
same path, publish the same events, and land in the same audit log.

Access is the admin record's own `telegram_id`. There is no separate list of
"bot admins" to fall out of step with the real one, and a Telegram id is
established by the update itself rather than typed in by the person using it.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from datetime import datetime
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from geekvpn.application.analytics.daily_report import TEHRAN, bounds
from geekvpn.application.payments.review_service import ApprovalRequest
from geekvpn.application.resellers.applications import ApplicationNotFound
from geekvpn.application.resellers.topups import TopupNotFound
from geekvpn.application.support.ticket_service import ReplyRequest
from geekvpn.domain.base.errors import DomainError
from geekvpn.domain.identity.admin import Admin
from geekvpn.domain.identity.enums import UserStatus
from geekvpn.domain.identity.permissions import AdminRole
from geekvpn.domain.notifications.enums import NotificationCategory
from geekvpn.domain.notifications.message import RenderedMessage
from geekvpn.domain.panels.errors import PanelError
from geekvpn.domain.payments.enums import PaymentState
from geekvpn.domain.provisioning.enums import OrderState, SubscriptionState
from geekvpn.infrastructure.analytics.daily_orders import SqlDayOrdersReader
from geekvpn.infrastructure.backup.service import backup_settings, send_backup
from geekvpn.infrastructure.di.container import Container
from geekvpn.infrastructure.di.sync_scope import SyncScope
from geekvpn.infrastructure.logging.setup import get_logger
from geekvpn.presentation.api.admin_common import mutate_scope, read_scope
from geekvpn.presentation.bot.admin_access import AdminAccess, current_staff
from geekvpn.presentation.bot.handlers.common import answer, safe_edit, toast
from geekvpn.presentation.bot.ui import admin_text as A
from geekvpn.presentation.bot.ui import keyboards as K
from geekvpn.presentation.bot.ui.callbacks import AdminCB
from geekvpn.presentation.bot.ui.daily_report import render_daily_report
from geekvpn.presentation.bot.ui.fa import fa_date, fa_digits, normalize_input, toman

logger = get_logger("bot.admin")

router = Router(name="admin")
# The role check, before any handler here runs. See `admin_access`.
router.callback_query.middleware(AdminAccess())
router.message.middleware(AdminAccess())

#: A queue longer than this is a staffing problem, not a pagination problem.
QUEUE_LIMIT = 10

#: Roles offerable from the bot. `SUPER_ADMIN` is deliberately absent: handing
#: out the role that can hand out roles belongs somewhere with an audit trail
#: an operator cannot scroll past.
#: Roles this menu may hand out. Not every role: SUPER_ADMIN is excluded
#: because it can create administrators, and RESELLER because it is not a
#: staff role at all - a reseller needs a reseller record beside the login,
#: with prices, credit and panels, and an account with the role and none of
#: that would sign in successfully and then be unable to sell anything.
OFFERABLE_ROLES: tuple[AdminRole, ...] = (
    AdminRole.ADMIN,
    AdminRole.FINANCE,
    AdminRole.SUPPORT,
    AdminRole.VIEWER,
)

ROLE_LABEL_FA: dict[AdminRole, str] = {
    AdminRole.SUPER_ADMIN: "مدیر ارشد",
    AdminRole.ADMIN: "مدیر",
    AdminRole.FINANCE: "مالی",
    AdminRole.SUPPORT: "پشتیبانی",
    AdminRole.VIEWER: "فقط مشاهده",
    # Listed even though it is not offered: the admin list renders whatever
    # roles exist, and a reseller account showing as "reseller" in Latin among
    # five Persian labels is the kind of thing nobody fixes for a year.
    AdminRole.RESELLER: "نماینده",
}


class AdminFlow(StatesGroup):
    rejecting_payment = State()
    replying_to_ticket = State()
    adding_admin_id = State()
    finding_customer = State()
    wallet_amount = State()
    wallet_reason = State()
    messaging_customer = State()
    suspending_customer = State()
    subscription_days = State()
    subscription_gib = State()
    subscription_reason = State()


# -- access ----------------------------------------------------------------


async def current_admin(scope: Any, user: Any) -> Admin | None:
    """The admin record behind this Telegram account, if there is one."""
    if user is None or scope is None:
        return None
    found: Admin | None = await scope.admins.get_by_telegram_id(user.telegram_id)
    return found


async def is_admin(scope: Any, user: Any) -> bool:
    """Whether to *show* the operator entry on the home screen.

    Not access control - every handler behind that button checks again on each
    call. This only decides whether an operator has to be told a command
    exists before they can run the business from their phone.
    """
    return await _guard(scope, user) is not None


async def _guard(scope: Any, user: Any) -> Admin | None:
    """The operator area, and who is allowed into it.

    A reseller has an admin account with a Telegram id on it - that is how they
    reach *their own* area - and this guard used to ask only whether an admin
    account existed and could authenticate. Both were true of every reseller,
    so a reseller tapping the operator command got the payment queue, the
    customer search and the platform's takings.

    The role is checked here rather than only in the permission set, because
    this is a Telegram handler: there is no `requires(...)` in front of it, and
    this function is the entire door.
    """
    return await current_staff(scope, user)


# -- entry point -----------------------------------------------------------


def _menu() -> InlineKeyboardMarkup:
    return K.stack(
        [
            # The two queues with a customer waiting come first, and carry the
            # only colour on this screen for the same reason.
            [K.btn(A.BTN_PAYMENTS, AdminCB(action="payments"), style=K.YES)],
            [K.btn(A.BTN_TICKETS, AdminCB(action="tickets"), style=K.GO)],
            [K.btn(A.BTN_CUSTOMER, AdminCB(action="find"))],
            [K.btn(A.BTN_ORDERS, AdminCB(action="orders"))],
            [K.btn(A.BTN_STATS, AdminCB(action="stats"))],
            [K.btn(A.BTN_APPLICATIONS, AdminCB(action="apps"), style=K.GO)],
            [K.btn(A.BTN_TOPUPS, AdminCB(action="topups"), style=K.YES)],
            [K.btn(A.BTN_ADMINS, AdminCB(action="admins"))],
            [K.btn(A.BTN_TEXTS, AdminCB(action="texts"))],
            [K.btn(A.BTN_MENU_BUTTONS, AdminCB(action="menu_buttons"))],
            [K.btn(A.BTN_TUTORIALS, AdminCB(action="tutorials"))],
            [K.btn(A.BTN_PIN, AdminCB(action="pin"))],
            [K.btn(A.BTN_TOP, AdminCB(action="top"))],
            [K.btn(A.BTN_EXPORT, AdminCB(action="export"))],
            [K.btn(A.BTN_BACKUP, AdminCB(action="backup"))],
        ]
    )


@router.message(Command("admin"))
async def on_admin_command(
    message: Message, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    await state.clear()
    if await _guard(scope, user) is None:
        await answer(message, A.NOT_AN_ADMIN)
        return
    await answer(message, A.MENU_TITLE, reply_markup=_menu())


@router.callback_query(AdminCB.filter(F.action == "menu"))
async def on_menu(query: CallbackQuery, state: FSMContext, **_: Any) -> None:
    await state.clear()
    await safe_edit(query, A.MENU_TITLE, markup=_menu())


# -- payments --------------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "payments"))
async def on_payments(
    query: CallbackQuery, container: Container, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    def work(sync: SyncScope) -> list[Any]:
        return list(sync.payments.in_state(PaymentState.PENDING_REVIEW, limit=QUEUE_LIMIT))

    payments = await read_scope(container, work)
    if not payments:
        await safe_edit(query, A.PAYMENTS_EMPTY, markup=_back())
        return

    rows = [
        [
            K.btn(
                f"{toman(payment.amount.amount)} — {fa_digits(str(payment.user_id))}",
                AdminCB(action="payment", ref=payment.id),
            )
        ]
        for payment in payments
    ]
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    await safe_edit(query, A.PAYMENTS_TITLE, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "payment"))
async def on_payment(
    query: CallbackQuery,
    callback_data: AdminCB,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    """The receipt image itself, as a new message.

    Sent rather than edited in: an image cannot replace the text of the card it
    belongs to, and a reviewer wants both on screen at once.
    """
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    payment_id = callback_data.ref

    def work(sync: SyncScope) -> Any:
        return sync.payments.get(payment_id)

    payment = await read_scope(container, work)
    if payment is None or query.message is None:
        await toast(query, A.PAYMENTS_EMPTY, alert=True)
        return

    body = A.PAYMENT_CARD.format(
        amount=toman(payment.amount.amount),
        user_id=fa_digits(str(payment.user_id)),
        reference=payment.id,
        created=fa_digits(payment.created_at.strftime("%Y-%m-%d %H:%M")),
    )
    markup = K.stack(
        [
            [
                # Green and red, because these two are one tap apart and one of
                # them moves money. Colour is the cheapest way to make a
                # mis-tap look wrong before it happens.
                K.btn(A.BTN_APPROVE, AdminCB(action="approve", ref=payment_id), style=K.YES),
                K.btn(A.BTN_REJECT, AdminCB(action="reject", ref=payment_id), style=K.NO),
            ],
            [K.btn(A.BTN_BACK, AdminCB(action="payments"))],
        ]
    )

    file_id = getattr(payment.proof, "file_id", None) if payment.proof else None
    if file_id:
        await query.message.answer_photo(file_id, caption=body, reply_markup=markup)
        await toast(query)
    else:
        await safe_edit(query, body + "\n\n" + A.PAYMENT_NO_IMAGE, markup=markup)


@router.callback_query(AdminCB.filter(F.action == "approve"))
async def on_approve(
    query: CallbackQuery,
    callback_data: AdminCB,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    admin = await _guard(scope, user)
    if admin is None or user is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    payment_id = callback_data.ref
    actor = user.telegram_id

    def work(sync: SyncScope) -> None:
        sync.review.approve(ApprovalRequest(payment_id=payment_id, actor_id=actor))

    try:
        await mutate_scope(container, work)
    except DomainError as failure:
        await toast(query, A.ACTION_FAILED.format(reason=str(failure)), alert=True)
        return

    await toast(query, A.PAYMENT_APPROVED, alert=True)
    # The approval is not the last word: a forged receipt is often only
    # noticed when the bank statement arrives, and by then this message is
    # the one place the payment can still be found from.
    await safe_edit(
        query,
        A.PAYMENT_APPROVED,
        markup=K.stack(
            [
                [K.btn(A.BTN_FAKE_RECEIPT, AdminCB(action="fake", ref=payment_id), style=K.NO)],
                [K.btn(A.BTN_BACK, AdminCB(action="payments"))],
            ]
        ),
    )


@router.callback_query(AdminCB.filter(F.action == "fake"))
async def on_fake(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)
    await safe_edit(
        query,
        A.FAKE_CONFIRM,
        markup=K.stack(
            [
                [
                    K.btn(
                        A.BTN_FAKE_CONFIRM,
                        AdminCB(action="fake_ok", ref=callback_data.ref),
                        style=K.NO,
                    )
                ],
                [K.btn(A.BTN_BACK, AdminCB(action="payments"))],
            ]
        ),
    )


@router.callback_query(AdminCB.filter(F.action == "fake_ok"))
async def on_fake_confirmed(
    query: CallbackQuery,
    callback_data: AdminCB,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    """Undo what a forged receipt bought, and close the account that sent it.

    A purchase loses its service, deleted on the panel; a top-up has the
    credit taken back, no further than the wallet still holds. Either way the
    customer is suspended, which also takes them out of every audience.
    """
    admin = await _guard(scope, user)
    if admin is None or user is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    payment_id = callback_data.ref
    actor = user.telegram_id

    def find(sync: SyncScope) -> tuple[int, str | None, int] | None:
        payment = sync.payments.get(payment_id)
        if payment is None:
            return None
        order = sync.orders.get_by_invoice(payment.invoice_id)
        return payment.user_id, order.id if order else None, payment.amount.amount

    found = await read_scope(container, find)
    if found is None:
        await toast(query, A.ACTION_FAILED.format(reason=A.FAKE_NOTHING_FOUND), alert=True)
        return
    customer_id, order_id, amount = found

    what = A.FAKE_NOTHING_FOUND
    try:
        if order_id is not None:
            subscription = await scope.subscriptions.get_by_order(order_id)
            if subscription is not None:
                await scope.subscription_admin.revoke(subscription.id, reason_fa=A.FAKE_REASON)
                what = A.FAKE_SERVICE_REMOVED
        else:

            def reverse(sync: SyncScope) -> None:
                sync.wallet.adjust_many(
                    user_ids=[customer_id],
                    signed_amount=-amount,
                    actor_id=actor,
                    reason_fa=A.FAKE_REASON,
                )

            await mutate_scope(container, reverse)
            what = A.FAKE_TOPUP_REVERSED
        customer = await scope.users.get_by_telegram_id(
            customer_id, reseller_id=getattr(scope.reseller, "id", None)
        )
        if customer is not None:
            customer.suspend(reason=A.FAKE_REASON)
            await scope.users.update(customer)
        await scope.session.commit()
        if customer is not None:
            await scope.remove_from_channels(customer.telegram_id)
    except DomainError as failure:
        await toast(query, A.ACTION_FAILED.format(reason=str(failure)), alert=True)
        return
    await safe_edit(
        query,
        A.FAKE_DONE.format(what=what, user_id=customer_id),
        markup=_back("payments"),
    )


@router.callback_query(AdminCB.filter(F.action == "reject"))
async def on_reject(
    query: CallbackQuery, callback_data: AdminCB, state: FSMContext, **_: Any
) -> None:
    await state.update_data(payment_id=callback_data.ref)
    await state.set_state(AdminFlow.rejecting_payment)
    await safe_edit(query, A.PAYMENT_ASK_REASON, markup=_back("payments"))


@router.message(AdminFlow.rejecting_payment, F.text)
async def on_reject_reason(
    message: Message,
    state: FSMContext,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None or user is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    data = await state.get_data()
    payment_id = str(data.get("payment_id") or "")
    reason = (message.text or "").strip()
    actor = user.telegram_id

    def work(sync: SyncScope) -> None:
        sync.review.reject(payment_id=payment_id, actor_id=actor, reason_fa=reason)

    try:
        await mutate_scope(container, work)
    except DomainError as failure:
        await answer(message, A.ACTION_FAILED.format(reason=str(failure)))
        return
    finally:
        await state.clear()

    await answer(message, A.PAYMENT_REJECTED, reply_markup=K.main_menu())


# -- tickets ---------------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "tickets"))
async def on_tickets(
    query: CallbackQuery, container: Container, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    def work(sync: SyncScope) -> list[Any]:
        return sync.support.queue(limit=QUEUE_LIMIT)

    tickets = await read_scope(container, work)
    if not tickets:
        await safe_edit(query, A.TICKETS_EMPTY, markup=_back())
        return

    rows = [
        [
            K.btn(
                ticket.subject_fa[:40] or ticket.reference,
                AdminCB(action="ticket", ref=ticket.ticket_id),
            )
        ]
        for ticket in tickets
    ]
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    await safe_edit(query, A.TICKETS_TITLE, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "ticket"))
async def on_ticket(
    query: CallbackQuery,
    callback_data: AdminCB,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    ticket_id = callback_data.ref

    def work(sync: SyncScope) -> tuple[Any, list[Any]]:
        return sync.support.get_ticket(ticket_id), sync.support.get_messages(ticket_id)

    try:
        summary, messages = await read_scope(container, work)
    except DomainError:
        await toast(query, A.TICKETS_EMPTY, alert=True)
        return

    thread = "\n\n".join(
        f"<b>{'پشتیبانی' if m.kind.value == 'agent' else 'کاربر'}:</b> {m.body_fa}"
        for m in messages[-6:]
    )
    body = A.TICKET_CARD.format(
        subject=summary.subject_fa,
        reference=summary.reference,
        user_id=fa_digits(str(summary.user_id)),
        state=summary.state.value,
        thread=thread,
    )
    await safe_edit(
        query,
        body,
        markup=K.stack(
            [
                [
                    K.btn(A.BTN_REPLY, AdminCB(action="reply", ref=ticket_id), style=K.GO),
                    K.btn(A.BTN_CLOSE_TICKET, AdminCB(action="close", ref=ticket_id), style=K.NO),
                ],
                # The person behind the ticket, a tap away: the card used to
                # show their id and nothing to open.
                [K.btn(A.BTN_OPEN_CUSTOMER, AdminCB(action="cust", ref=str(summary.user_id)))],
                [K.btn(A.BTN_BACK, AdminCB(action="tickets"))],
            ]
        ),
    )


@router.callback_query(AdminCB.filter(F.action == "reply"))
async def on_reply(
    query: CallbackQuery, callback_data: AdminCB, state: FSMContext, **_: Any
) -> None:
    await state.update_data(ticket_id=callback_data.ref)
    await state.set_state(AdminFlow.replying_to_ticket)
    await safe_edit(query, A.TICKET_ASK_REPLY, markup=_back("tickets"))


@router.message(AdminFlow.replying_to_ticket, F.text)
async def on_reply_text(
    message: Message,
    state: FSMContext,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None or user is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    data = await state.get_data()
    ticket_id = str(data.get("ticket_id") or "")
    body = (message.text or "").strip()
    actor = user.telegram_id

    def work(sync: SyncScope) -> None:
        sync.support.agent_reply(ReplyRequest(ticket_id=ticket_id, body_fa=body, author_id=actor))

    try:
        await mutate_scope(container, work)
    except DomainError as failure:
        await answer(message, A.ACTION_FAILED.format(reason=str(failure)))
        return
    finally:
        await state.clear()

    await answer(message, A.TICKET_REPLIED, reply_markup=K.main_menu())


@router.callback_query(AdminCB.filter(F.action == "close"))
async def on_close_ticket(
    query: CallbackQuery,
    callback_data: AdminCB,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None or user is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    ticket_id = callback_data.ref
    actor = user.telegram_id

    def work(sync: SyncScope) -> None:
        sync.support.close_ticket(ticket_id, actor_id=actor, closed_by_agent=True)

    try:
        await mutate_scope(container, work)
    except DomainError as failure:
        await toast(query, A.ACTION_FAILED.format(reason=str(failure)), alert=True)
        return

    await safe_edit(query, A.TICKET_CLOSED, markup=_back("tickets"))


# -- reseller applications --------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "topups"))
async def on_topups(query: CallbackQuery, scope: Any = None, user: Any = None) -> None:
    """Resellers waiting to be able to sell.

    In the bot as well as the panel because this is the queue that stops
    somebody trading: a reseller with no credit cannot make a single sale, and
    an operator who is away from a desk should still be able to clear it.
    """
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)

    pending = await scope.reseller_topups.pending()
    if not pending:
        await safe_edit(
            query,
            f"{A.TOPUPS_TITLE}\n\n{A.TOPUPS_EMPTY}",
            markup=K.single(K.btn(A.BTN_BACK, AdminCB(action="menu"))),
        )
        return

    rows = [
        [
            K.btn(
                A.TOPUP_ROW.format(amount=toman(row.amount), name=row.reseller_name_fa),
                AdminCB(action="topup", ref=row.id.hex),
            )
        ]
        for row in pending
    ]
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    await safe_edit(query, A.TOPUPS_TITLE, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "topup"))
async def on_topup(
    query: CallbackQuery,
    callback_data: AdminCB,
    scope: Any = None,
    user: Any = None,
) -> None:
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)

    found = next(
        (row for row in await scope.reseller_topups.pending() if row.id.hex == callback_data.ref),
        None,
    )
    if found is None:
        await safe_edit(
            query, A.TOPUP_GONE, markup=K.single(K.btn(A.BTN_BACK, AdminCB(action="topups")))
        )
        return

    reseller = await scope.reseller_service.get(found.reseller_id)
    await safe_edit(
        query,
        A.TOPUP_DETAIL.format(
            name=found.reseller_name_fa,
            amount=toman(found.amount),
            note=found.note_fa or "—",
            balance=toman(reseller.balance_amount),
        ),
        markup=K.stack(
            [
                [
                    K.btn(A.BTN_APPROVE, AdminCB(action="topup_ok", ref=found.id.hex), style=K.YES),
                    K.btn(A.BTN_REJECT, AdminCB(action="topup_no", ref=found.id.hex), style=K.NO),
                ],
                [K.btn(A.BTN_BACK, AdminCB(action="topups"))],
            ]
        ),
    )


@router.callback_query(AdminCB.filter(F.action.in_({"topup_ok", "topup_no"})))
async def on_topup_decision(
    query: CallbackQuery,
    callback_data: AdminCB,
    scope: Any = None,
    user: Any = None,
) -> None:
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)

    approving = callback_data.action == "topup_ok"
    try:
        topup_id = uuid.UUID(hex=callback_data.ref)
        if approving:
            decided = await scope.reseller_topups.approve(topup_id, decided_by=user.telegram_id)
        else:
            decided = await scope.reseller_topups.reject(topup_id, decided_by=user.telegram_id)
    except TopupNotFound:
        # Already decided, by the panel or by another operator with the same
        # queue open. Saying so beats crediting one transfer twice.
        await safe_edit(
            query, A.TOPUP_GONE, markup=K.single(K.btn(A.BTN_BACK, AdminCB(action="topups")))
        )
        return

    message = (
        A.TOPUP_APPROVED.format(amount=toman(decided.amount), name=decided.reseller_name_fa)
        if approving
        else A.TOPUP_REJECTED
    )
    await safe_edit(query, message, markup=K.single(K.btn(A.BTN_BACK, AdminCB(action="topups"))))


@router.callback_query(AdminCB.filter(F.action == "apps"))
async def on_applications(query: CallbackQuery, scope: Any = None, user: Any = None) -> None:
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)

    pending = await scope.reseller_applications.pending()
    if not pending:
        await safe_edit(
            query,
            f"{A.APPLICATIONS_TITLE}\n\n{A.APPLICATIONS_EMPTY}",
            markup=K.single(K.btn(A.BTN_BACK, AdminCB(action="menu"))),
        )
        return

    rows = [
        [
            K.btn(
                A.APPLICATION_ROW.format(name=row.name_fa, contact=row.contact_fa or "—"),
                AdminCB(action="app", ref=row.id.hex),
            )
        ]
        for row in pending
    ]
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    await safe_edit(query, A.APPLICATIONS_TITLE, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "app"))
async def on_application(
    query: CallbackQuery,
    callback_data: AdminCB,
    scope: Any = None,
    user: Any = None,
) -> None:
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)

    row = next(
        (
            item
            for item in await scope.reseller_applications.pending()
            if item.id.hex == callback_data.ref
        ),
        None,
    )
    if row is None:
        await safe_edit(
            query,
            A.APPLICATION_GONE,
            markup=K.single(K.btn(A.BTN_BACK, AdminCB(action="apps"))),
        )
        return

    await safe_edit(
        query,
        A.APPLICATION_DETAIL.format(
            name=row.name_fa,
            telegram_id=fa_digits(row.telegram_id),
            contact=row.contact_fa or "—",
            when=fa_date(row.created_at),
            note=row.note_fa or "",
        ),
        markup=K.stack(
            [
                [
                    K.btn(
                        A.BTN_APPROVE_APPLICATION,
                        AdminCB(action="app_ok", ref=row.id.hex),
                        style=K.YES,
                    )
                ],
                [
                    K.btn(
                        A.BTN_REJECT_APPLICATION,
                        AdminCB(action="app_no", ref=row.id.hex),
                        style=K.NO,
                    )
                ],
                [K.btn(A.BTN_BACK, AdminCB(action="apps"))],
            ]
        ),
    )


@router.callback_query(AdminCB.filter(F.action.in_({"app_ok", "app_no"})))
async def on_decide_application(
    query: CallbackQuery,
    callback_data: AdminCB,
    scope: Any = None,
    user: Any = None,
) -> None:
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)

    application_id = uuid.UUID(hex=callback_data.ref)
    back = K.single(K.btn(A.BTN_BACK, AdminCB(action="apps")))

    if callback_data.action == "app_no":
        try:
            await scope.reseller_applications.reject(
                application_id, decided_by=getattr(user, "telegram_id", None)
            )
        except ApplicationNotFound:
            await safe_edit(query, A.APPLICATION_GONE, markup=back)
            return
        await safe_edit(query, A.APPLICATION_REJECTED, markup=back)
        return

    try:
        approval = await scope.reseller_applications.approve(
            application_id, decided_by=getattr(user, "telegram_id", None)
        )
    except ApplicationNotFound:
        await safe_edit(query, A.APPLICATION_GONE, markup=back)
        return
    except Exception as failure:
        logger.exception("bot.application_approve_failed", application=callback_data.ref)
        await safe_edit(query, A.ACTION_FAILED.format(reason=str(failure)), markup=back)
        return

    await safe_edit(
        query,
        A.APPLICATION_APPROVED.format(
            name=approval.reseller.name_fa,
            username=approval.username,
            link=_setup_link(scope, approval),
        ),
        markup=back,
    )


def _setup_link(scope: Any, approval: Any) -> str:
    """Where the applicant chooses their own password.

    Built from the panel's own base URL rather than the API's: this is a page
    a person opens, not an endpoint. If nothing is configured the operator
    still gets the token and can assemble the link by hand, which beats a
    message with a hole in it.
    """
    base = (getattr(scope.container.settings.app, "admin_url", "") or "").rstrip("/")
    query = f"a={approval.reseller.admin_id}&t={approval.setup_token}"
    return f"{base}/set-password?{query}" if base else f"/set-password?{query}"


# -- admins ----------------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "backup"))
async def on_backup(
    query: CallbackQuery, container: Container, scope: Any = None, user: Any = None
) -> None:
    """The whole database, now, to the backup channel - or to this chat.

    Super admins only: the file holds every customer, every payment and the
    encrypted panel credentials, which is more than any other role may see.
    """
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    if admin.role is not AdminRole.SUPER_ADMIN:
        await toast(query, A.BACKUP_SUPER_ONLY, alert=True)
        return
    await toast(query, A.BACKUP_WORKING)
    settings = await asyncio.to_thread(backup_settings, container)
    chat_id = settings.chat_id or query.from_user.id
    try:
        summary = await asyncio.to_thread(send_backup, container, chat_id)
    except Exception:
        logger.exception("admin.backup_failed")
        await safe_edit(query, A.BACKUP_FAILED, markup=_back())
        return
    await safe_edit(query, A.BACKUP_SENT.format(rows=fa_digits(summary.total_rows)), markup=_back())


@router.callback_query(AdminCB.filter(F.action == "admins"))
async def on_admins(query: CallbackQuery, scope: Any = None, user: Any = None) -> None:
    admin = await _guard(scope, user)
    if admin is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    rows = [
        A.ADMINS_ROW.format(
            username=record.username,
            role=ROLE_LABEL_FA.get(record.role, record.role.value),
            telegram=" — 📱" if record.telegram_id else "",
        )
        for record in await scope.admins.list_all()
    ]
    buttons = []
    if admin.role is AdminRole.SUPER_ADMIN:
        buttons.append([K.btn(A.BTN_ADD_ADMIN, AdminCB(action="add_admin"))])
    buttons.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])

    await safe_edit(query, A.ADMINS_TITLE + "\n\n" + "\n".join(rows), markup=K.stack(buttons))


@router.callback_query(AdminCB.filter(F.action == "add_admin"))
async def on_add_admin(
    query: CallbackQuery, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    admin = await _guard(scope, user)
    if admin is None or admin.role is not AdminRole.SUPER_ADMIN:
        await toast(query, A.ONLY_SUPER_ADMIN, alert=True)
        return
    await state.set_state(AdminFlow.adding_admin_id)
    await safe_edit(query, A.ADD_ADMIN_ASK_ID, markup=_back("admins"))


@router.message(AdminFlow.adding_admin_id)
async def on_add_admin_id(
    message: Message, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    """A forwarded message or a typed id.

    Forwarding is offered first because it cannot be mistyped, and mistyping
    here grants access to somebody else's account.
    """
    admin = await _guard(scope, user)
    if admin is None or admin.role is not AdminRole.SUPER_ADMIN:
        await answer(message, A.ONLY_SUPER_ADMIN)
        await state.clear()
        return

    origin = getattr(message, "forward_from", None)
    if origin is not None:
        telegram_id = origin.id
    else:
        raw = (message.text or "").strip()
        if getattr(message, "forward_date", None) is not None and not raw.isdigit():
            await answer(message, A.ADD_ADMIN_HIDDEN_FORWARD)
            return
        if not raw.isdigit():
            await answer(message, A.ADD_ADMIN_BAD_ID)
            return
        telegram_id = int(raw)

    if await scope.admins.get_by_telegram_id(telegram_id) is not None:
        await answer(message, A.ADD_ADMIN_EXISTS)
        await state.clear()
        return

    await state.update_data(telegram_id=telegram_id)
    await answer(
        message,
        A.ADD_ADMIN_ASK_ROLE,
        reply_markup=K.stack(
            [
                [K.btn(ROLE_LABEL_FA[role], AdminCB(action="role", ref=role.value))]
                for role in OFFERABLE_ROLES
            ]
        ),
    )


@router.callback_query(AdminCB.filter(F.action == "role"), StateFilter(AdminFlow.adding_admin_id))
async def on_add_admin_role(
    query: CallbackQuery,
    callback_data: AdminCB,
    state: FSMContext,
    scope: Any = None,
    user: Any = None,
) -> None:
    """Creates the account with a password nobody ever sees.

    A password typed into a chat lives in that chat forever, on two devices
    and in Telegram's storage. The account works in the bot immediately, which
    is what an operator with a phone actually needs; panel sign-in requires
    setting a password from the panel, where it belongs.
    """
    admin = await _guard(scope, user)
    if admin is None or admin.role is not AdminRole.SUPER_ADMIN:
        await toast(query, A.ONLY_SUPER_ADMIN, alert=True)
        return

    data = await state.get_data()
    telegram_id = int(data.get("telegram_id") or 0)
    role = AdminRole(callback_data.ref)
    username = f"tg{telegram_id}"

    try:
        await scope.manage_admins.create(
            username=username,
            password=secrets.token_urlsafe(32),
            role=role,
            telegram_id=telegram_id,
            actor_id=admin.id,
        )
    except DomainError as failure:
        await toast(query, A.ACTION_FAILED.format(reason=str(failure)), alert=True)
        return
    finally:
        await state.clear()

    await safe_edit(
        query,
        A.ADD_ADMIN_DONE.format(username=username, role=ROLE_LABEL_FA[role]),
        markup=_back("admins"),
    )


# -- one customer ----------------------------------------------------------
#
# Everything an operator does about a person, from the person. The panel is
# organised by object - payments, orders, subscriptions - which is right at a
# desk with a wide screen. On a phone the question is always "this customer is
# messaging me, what is going on with them", so this screen answers that one.


@router.callback_query(AdminCB.filter(F.action == "find"))
async def on_find(
    query: CallbackQuery, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await state.set_state(AdminFlow.finding_customer)
    await safe_edit(query, A.CUSTOMER_ASK_ID, markup=_back())


@router.message(AdminFlow.finding_customer)
async def on_find_id(
    message: Message,
    state: FSMContext,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    telegram_id = _telegram_id_from(message)
    if telegram_id is None:
        # A username or a name: the panel's search, our own customers only -
        # the card and everything on it act in the platform's shop.
        matches = await customers_matching(scope.users, message.text or "")
        if len(matches) != 1:
            await state.clear()
            if not matches:
                await answer(message, A.CUSTOMER_NOT_FOUND, reply_markup=K.main_menu())
                return
            rows = [
                [K.btn(_customer_label(match), AdminCB(action="cust", ref=str(match.telegram_id)))]
                for match in matches
            ]
            await answer(message, A.CUSTOMER_PICK, reply_markup=K.stack(rows))
            return
        telegram_id = matches[0].telegram_id

    await state.clear()
    card = await _customer_card(scope, container, telegram_id)
    if card is None:
        await answer(message, A.CUSTOMER_NOT_FOUND, reply_markup=K.main_menu())
        return
    body, markup = card
    await answer(message, body, reply_markup=markup)


#: Buttons, not a page: a name that matches more than this is too short.
CUSTOMER_MATCH_LIMIT = 8


async def customers_matching(users: Any, text: str) -> list[Any]:
    """The platform's customers a typed username or name finds."""
    found, _ = await users.search(query=text, limit=CUSTOMER_MATCH_LIMIT * 2)
    return [user for user in found if user.reseller_id is None][:CUSTOMER_MATCH_LIMIT]


def _customer_label(user: Any) -> str:
    handle = f" @{user.username}" if user.username else ""
    return f"{user.display_name}{handle}"


@router.callback_query(AdminCB.filter(F.action == "cust"))
async def on_customer(
    query: CallbackQuery,
    callback_data: AdminCB,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    """One customer's card, from a ticket or a list of matches."""
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)
    card = await _customer_card(scope, container, int(callback_data.ref))
    if card is None:
        await safe_edit(query, A.CUSTOMER_NOT_FOUND, markup=_back())
        return
    body, markup = card
    await safe_edit(query, body, markup=markup)


async def _customer_card(
    scope: Any, container: Container, telegram_id: int
) -> tuple[str, InlineKeyboardMarkup] | None:
    """The person, their money, and what can be done about both."""
    customer = await scope.users.get_by_telegram_id(telegram_id)
    if customer is None:
        return None

    def work(sync: SyncScope) -> int:
        return int(sync.wallet.balance(telegram_id).amount)

    balance = await read_scope(container, work)
    subscriptions, _ = await scope.subscriptions.search(user_id=telegram_id, limit=1)
    orders = await scope.orders.count_for_user(telegram_id)
    suspended = customer.status is not UserStatus.ACTIVE

    body = A.CUSTOMER_CARD.format(
        name=customer.display_name,
        telegram_id=fa_digits(str(telegram_id)),
        username=f"@{customer.username}" if customer.username else "—",
        status="مسدود" if suspended else "فعال",
        balance=toman(balance),
        orders=fa_digits(str(orders)),
        subscriptions=fa_digits(str(len(subscriptions))),
    )
    ref = str(telegram_id)
    rows = [
        [
            K.btn(A.BTN_WALLET_ADD, AdminCB(action="wallet_add", ref=ref), style=K.YES),
            K.btn(A.BTN_WALLET_TAKE, AdminCB(action="wallet_take", ref=ref)),
        ],
        [
            K.btn(A.BTN_MESSAGE, AdminCB(action="message", ref=ref), style=K.GO),
            K.btn(A.BTN_SUBSCRIPTIONS, AdminCB(action="subs", ref=ref)),
        ],
        [
            K.btn(A.BTN_REINSTATE, AdminCB(action="reinstate", ref=ref), style=K.YES)
            if suspended
            else K.btn(A.BTN_SUSPEND, AdminCB(action="suspend", ref=ref), style=K.NO)
        ],
        [K.btn(A.BTN_BACK, AdminCB(action="menu"))],
    ]
    return body, K.stack(rows)


def _telegram_id_from(message: Message) -> int | None:
    """A forwarded message or a typed number.

    Forwarding cannot be mistyped, and a mistyped id here credits somebody
    else's wallet.
    """
    origin = getattr(message, "forward_from", None)
    if origin is not None:
        return int(origin.id)
    raw = normalize_input(message.text or "")
    return int(raw) if raw.isdigit() else None


# -- their wallet ----------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action.in_({"wallet_add", "wallet_take"})))
async def on_wallet(
    query: CallbackQuery,
    callback_data: AdminCB,
    state: FSMContext,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await state.update_data(
        target=callback_data.ref, sign=1 if callback_data.action == "wallet_add" else -1
    )
    await state.set_state(AdminFlow.wallet_amount)
    await safe_edit(query, A.WALLET_ASK_AMOUNT, markup=_back())


@router.message(AdminFlow.wallet_amount)
async def on_wallet_amount(message: Message, state: FSMContext) -> None:
    raw = normalize_input(message.text or "").replace(",", "")
    if not raw.isdigit() or int(raw) == 0:
        await answer(message, A.AMOUNT_NOT_A_NUMBER)
        return
    await state.update_data(amount=int(raw))
    await state.set_state(AdminFlow.wallet_reason)
    await answer(message, A.WALLET_ASK_REASON)


@router.message(AdminFlow.wallet_reason)
async def on_wallet_reason(
    message: Message,
    state: FSMContext,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    """The reason is required, not optional.

    Money appearing in a wallet with nothing recorded about why is a question
    nobody can answer six weeks later, and this is the path with the least
    ceremony around it - which is exactly why it needs the record.
    """
    if await _guard(scope, user) is None or user is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    data = await state.get_data()
    await state.clear()
    target = int(data.get("target") or 0)
    signed = int(data.get("amount") or 0) * int(data.get("sign") or 1)
    reason = normalize_input(message.text or "")
    actor = user.telegram_id

    def work(sync: SyncScope) -> int:
        sync.wallet.adjust(user_id=target, signed_amount=signed, actor_id=actor, reason_fa=reason)
        return int(sync.wallet.balance(target).amount)

    try:
        balance = await mutate_scope(container, work)
    except DomainError as failure:
        await answer(message, A.ACTION_FAILED.format(reason=str(failure)))
        return

    await answer(message, A.WALLET_DONE.format(balance=toman(balance)), reply_markup=K.main_menu())


# -- writing to them -------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "message"))
async def on_message_customer(
    query: CallbackQuery,
    callback_data: AdminCB,
    state: FSMContext,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await state.update_data(target=callback_data.ref)
    await state.set_state(AdminFlow.messaging_customer)
    await safe_edit(query, A.MESSAGE_ASK_BODY, markup=_back())


@router.message(AdminFlow.messaging_customer)
async def on_message_body(
    message: Message,
    state: FSMContext,
    container: Container,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    data = await state.get_data()
    await state.clear()
    target = int(data.get("target") or 0)
    body = message.text or ""

    rendered = RenderedMessage(
        key="admin.direct",
        # CRITICAL for the same reason the panel's direct message is: an
        # operator answering a named person is not marketing, and a reply a
        # preference can silence is a reply they believe they sent.
        category=NotificationCategory.CRITICAL,
        title_fa=A.MESSAGE_FROM_SUPPORT,
        body_fa=body,
    )

    def work(sync: SyncScope) -> None:
        sync.engine.dispatch(user_id=target, message=rendered, source="admin.direct")

    await mutate_scope(container, work)
    await answer(message, A.MESSAGE_SENT, reply_markup=K.main_menu())


# -- blocking them ---------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "suspend"))
async def on_suspend(
    query: CallbackQuery,
    callback_data: AdminCB,
    state: FSMContext,
    scope: Any = None,
    user: Any = None,
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await state.update_data(target=callback_data.ref)
    await state.set_state(AdminFlow.suspending_customer)
    await safe_edit(query, A.SUSPEND_ASK_REASON, markup=_back())


@router.message(AdminFlow.suspending_customer)
async def on_suspend_reason(
    message: Message, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    data = await state.get_data()
    await state.clear()
    customer = await scope.users.get_by_telegram_id(int(data.get("target") or 0))
    if customer is None:
        await answer(message, A.CUSTOMER_NOT_FOUND)
        return

    customer.suspend(reason=normalize_input(message.text or ""))
    await scope.users.update(customer)
    await scope.session.commit()
    await scope.remove_from_channels(customer.telegram_id)
    await answer(message, A.SUSPENDED, reply_markup=K.main_menu())


@router.callback_query(AdminCB.filter(F.action == "reinstate"))
async def on_reinstate(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    customer = await scope.users.get_by_telegram_id(int(callback_data.ref))
    if customer is None:
        await toast(query, A.CUSTOMER_NOT_FOUND, alert=True)
        return
    customer.reinstate()
    await scope.users.update(customer)
    await safe_edit(query, A.REINSTATED, markup=_back())


# -- their subscriptions ---------------------------------------------------
#
# Every action reaches the VPN panel before it changes our record, because
# `SubscriptionAdminService` is the same service the panel screen calls. A
# panel that refuses therefore leaves the subscription saying what it said
# before, and the operator is told which.


@router.callback_query(AdminCB.filter(F.action == "subs"))
async def on_subscriptions(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    subscriptions, _ = await scope.subscriptions.search(
        user_id=int(callback_data.ref), limit=QUEUE_LIMIT
    )
    if not subscriptions:
        await safe_edit(query, A.SUBSCRIPTIONS_EMPTY, markup=_back())
        return

    rows = [
        [
            K.btn(
                f"{subscription.plan_id[:8]} - {subscription.state.value}",
                AdminCB(action="sub", ref=subscription.id),
            )
        ]
        for subscription in subscriptions
    ]
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    await safe_edit(query, A.BTN_SUBSCRIPTIONS, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "sub"))
async def on_subscription(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    subscription = await scope.subscriptions.get(callback_data.ref)
    if subscription is None:
        await toast(query, A.SUBSCRIPTIONS_EMPTY, alert=True)
        return

    ref = subscription.id
    limit = subscription.traffic_limit_mib
    usage = (
        f"{fa_digits(str(round(subscription.traffic_used_mib / 1024)))} از "
        f"{fa_digits(str(round(limit / 1024)))} گیگابایت"
        if limit
        else "نامحدود"
    )
    body = A.SUBSCRIPTION_CARD.format(
        plan=subscription.plan_id[:8],
        state=subscription.state.value,
        expires=fa_digits(subscription.expires_at.strftime("%Y-%m-%d")),
        usage=usage,
        node=subscription.node_id or "—",
    )

    revoked = subscription.state is SubscriptionState.REVOKED
    suspended = subscription.state is SubscriptionState.SUSPENDED
    rows = []
    if not revoked:
        rows.append(
            [
                K.btn(A.BTN_SUB_EXTEND, AdminCB(action="sub_extend", ref=ref), style=K.YES),
                K.btn(A.BTN_SUB_TRAFFIC, AdminCB(action="sub_traffic", ref=ref), style=K.YES),
            ]
        )
        rows.append(
            [
                K.btn(A.BTN_SUB_RESUME, AdminCB(action="sub_resume", ref=ref), style=K.GO)
                if suspended
                else K.btn(A.BTN_SUB_SUSPEND, AdminCB(action="sub_suspend", ref=ref)),
                K.btn(A.BTN_SUB_REVOKE, AdminCB(action="sub_revoke", ref=ref), style=K.NO),
            ]
        )
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    await safe_edit(query, body, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "sub_resume"))
async def on_sub_resume(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    try:
        await scope.subscription_admin.resume(callback_data.ref)
    except (DomainError, PanelError) as failure:
        await toast(query, A.SUB_PANEL_REFUSED.format(reason=str(failure)), alert=True)
        return
    await safe_edit(query, A.SUB_DONE, markup=_back())


@router.callback_query(
    AdminCB.filter(F.action.in_({"sub_extend", "sub_traffic", "sub_suspend", "sub_revoke"}))
)
async def on_sub_action(
    query: CallbackQuery,
    callback_data: AdminCB,
    state: FSMContext,
    scope: Any = None,
    user: Any = None,
) -> None:
    """The three that need a number or a reason before they can run."""
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    await state.update_data(subscription=callback_data.ref, sub_action=callback_data.action)
    if callback_data.action == "sub_extend":
        await state.set_state(AdminFlow.subscription_days)
        await safe_edit(query, A.SUB_ASK_DAYS, markup=_back())
    elif callback_data.action == "sub_traffic":
        await state.set_state(AdminFlow.subscription_gib)
        await safe_edit(query, A.SUB_ASK_GIB, markup=_back())
    else:
        await state.set_state(AdminFlow.subscription_reason)
        await safe_edit(query, A.SUB_ASK_REASON, markup=_back())


@router.message(AdminFlow.subscription_days)
@router.message(AdminFlow.subscription_gib)
async def on_sub_number(
    message: Message, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    raw = normalize_input(message.text or "")
    if not raw.isdigit() or int(raw) == 0:
        await answer(message, A.AMOUNT_NOT_A_NUMBER)
        return

    data = await state.get_data()
    await state.clear()
    subscription_id = str(data.get("subscription") or "")
    amount = int(raw)

    try:
        if data.get("sub_action") == "sub_extend":
            await scope.subscription_admin.extend(subscription_id, days=amount)
        else:
            await scope.subscription_admin.add_traffic(subscription_id, gib=amount)
    except (DomainError, PanelError) as failure:
        await answer(message, A.SUB_PANEL_REFUSED.format(reason=str(failure)))
        return

    await answer(message, A.SUB_DONE, reply_markup=K.main_menu())


@router.message(AdminFlow.subscription_reason)
async def on_sub_reason(
    message: Message, state: FSMContext, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await answer(message, A.NOT_AN_ADMIN)
        await state.clear()
        return

    data = await state.get_data()
    await state.clear()
    subscription_id = str(data.get("subscription") or "")
    reason = normalize_input(message.text or "")

    try:
        if data.get("sub_action") == "sub_suspend":
            await scope.subscription_admin.suspend(subscription_id, reason_fa=reason)
        else:
            await scope.subscription_admin.revoke(subscription_id, reason_fa=reason)
    except (DomainError, PanelError) as failure:
        await answer(message, A.SUB_PANEL_REFUSED.format(reason=str(failure)))
        return

    await answer(message, A.SUB_DONE, reply_markup=K.main_menu())


# -- orders ----------------------------------------------------------------


@router.callback_query(AdminCB.filter(F.action == "orders"))
async def on_orders(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    """The latest orders, narrowed by the state in `ref` when there is one."""
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    try:
        state = OrderState(callback_data.ref) if callback_data.ref else None
    except ValueError:
        state = None
    orders, _ = await scope.orders.search(state=state, limit=QUEUE_LIMIT)

    filters = [
        K.btn(
            f"• {label}" if value == (state.value if state else "") else label,
            AdminCB(action="orders", ref=value),
        )
        for label, value in A.ORDER_FILTERS
    ]
    rows = [filters[:2], filters[2:]]
    rows += [
        [
            K.btn(
                f"{order.number} - {A.ORDER_STATE_FA.get(order.state.value, order.state.value)}",
                AdminCB(action="order", ref=order.id),
            )
        ]
        for order in orders
    ]
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="menu"))])
    title = A.ORDERS_TITLE if orders else A.ORDERS_EMPTY
    await safe_edit(query, title, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "order"))
async def on_order(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return

    order = await scope.orders.get(callback_data.ref)
    if order is None:
        await toast(query, A.ORDERS_EMPTY, alert=True)
        return

    body = A.ORDER_CARD.format(
        number=order.number,
        plan=order.plan_name_fa,
        total=toman(order.total.amount),
        state=A.ORDER_STATE_FA.get(order.state.value, order.state.value),
        user_id=fa_digits(str(order.user_id)),
        placed=fa_digits(order.placed_at.strftime("%Y-%m-%d %H:%M")),
    )
    rows = []
    # Only where a retry is the actual remedy. Offering it on a delivered order
    # invites a second account nobody is billing for.
    if order.state in {OrderState.PAID, OrderState.FAILED}:
        rows.append(
            [K.btn(A.BTN_RETRY_PROVISION, AdminCB(action="retry", ref=order.id), style=K.GO)]
        )
    rows.append([K.btn(A.BTN_BACK, AdminCB(action="orders"))])
    await safe_edit(query, body, markup=K.stack(rows))


@router.callback_query(AdminCB.filter(F.action == "retry"))
async def on_retry(
    query: CallbackQuery, callback_data: AdminCB, scope: Any = None, user: Any = None
) -> None:
    """A refusing panel is an answer, not a fault.

    The operator asked "what happens if I try again", and "the panel is still
    saying no" answers it - so it is reported rather than raised.
    """
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    try:
        await scope.provisioning.provision(callback_data.ref)
    except (DomainError, PanelError) as failure:
        await safe_edit(query, A.RETRY_FAILED.format(reason=str(failure)), markup=_back("orders"))
        return
    await safe_edit(query, A.RETRY_OK, markup=_back("orders"))


# -- the numbers -----------------------------------------------------------


async def today_report(session: Any, now: datetime) -> str:
    """The nightly orders report's figures for today, so far.

    The same reader and the same lines as the report the worker sends after
    midnight, over today's Tehran day. This button used to render the
    dashboard's cards - fourteen days of totals under the word "today" - and
    read a `display` field the cards do not have, so it only ever answered
    with an error.
    """
    today = now.astimezone(TEHRAN).date()
    start, end = bounds(today)
    figures = await SqlDayOrdersReader(session).day(today, start=start, end=end)
    return render_daily_report(figures, title=A.STATS_TODAY_TITLE)


@router.callback_query(AdminCB.filter(F.action == "stats"))
async def on_stats(
    query: CallbackQuery, container: Container, scope: Any = None, user: Any = None
) -> None:
    if await _guard(scope, user) is None:
        await toast(query, A.NOT_AN_ADMIN, alert=True)
        return
    await toast(query)
    body = await today_report(scope.session, container.clock.now())
    await safe_edit(query, body, markup=_back())


# -- shared ----------------------------------------------------------------


def _back(to: str = "menu") -> InlineKeyboardMarkup:
    return K.single(K.btn(A.BTN_BACK, AdminCB(action=to)))
