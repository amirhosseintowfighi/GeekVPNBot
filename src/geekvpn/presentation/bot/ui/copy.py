"""Screens a reseller may rewrite, and how one is resolved.

Not every string in the bot. A curated list, and the curation is the design:

* Rewriting all of them would mean routing several hundred `T.X` references
  through a lookup, which is a large change to every handler for a feature
  almost nobody uses past the first three screens.
* Most of the rest are labels, errors and toasts - "cancel", "something went
  wrong", "copied" - where a reseller's own wording adds nothing and a bad
  edit breaks a button.

What is here is what a customer actually reads and forms an impression from:
the greeting, the shop, support, and the reasons to trust the seller. Those are
the screens where a reseller's voice is the point.

An override is stored only when it differs from ours. A shop that has not
touched a screen follows the platform's copy, so improving a message improves
it everywhere it has not been deliberately taken over - the opposite of seeding
each reseller with a frozen snapshot of this file.
"""

from __future__ import annotations

from typing import Any, Final

from geekvpn.presentation.bot.ui import text as T

#: What a reseller may rewrite, and what to call each one on their screen.
#:
#: The key is the constant's name here, which couples the panel's form to this
#: module. That is a real cost and the honest one: the alternative is a second
#: vocabulary for the same screens, kept in step by hand.
EDITABLE: Final[dict[str, str]] = {
    "WELCOME_NEW": "خوش‌آمد به مشتری جدید",
    "WELCOME_BACK": "خوش‌آمد به مشتری قدیمی",
    "SHOP_INTRO": "متن بالای فروشگاه",
    "SHOP_EMPTY": "وقتی پلنی موجود نیست",
    "PLAN_TRUST": "دلایل اعتماد، زیر قیمت",
    "SUPPORT_INTRO": "متن صفحهٔ پشتیبانی",
    "FAQ_INTRO": "متن سوالات متداول",
    "PAY_CHOOSE": "بالای انتخاب روش پرداخت",
    "DASH_EMPTY": "وقتی مشتری سرویسی ندارد",
    "RULES": "قوانین ربات",
}


def placeholders(key: str) -> tuple[str, ...]:
    """Which `{name}` fields a screen's text must keep.

    A reseller who deletes `{brand}` from the welcome gets a message with no
    shop name in it, which is their business. One who deletes `{amount}` from a
    payment screen gets a customer who does not know what to transfer, which is
    not - so the panel refuses that edit rather than discovering it later.
    """
    import re

    return tuple(sorted(set(re.findall(r"{(\w+)}", getattr(T, key, "")))))


#: What a refused edit is told. Plain, because the panel shows it in a form.
OVERRIDE_TOO_LONG: Final = "این متن طولانیه. حداکثر {limit} حرف."
OVERRIDE_MISSING: Final = "این متن باید این‌ها رو نگه داره: {names}"
OVERRIDE_UNKNOWN: Final = (
    "این‌ها جای‌گذار این صفحه نیستن: {names}. آکولاد {{ }} فقط برای جای‌گذارهای همین صفحه‌ست."
)
OVERRIDE_BROKEN: Final = "آکولادهای { } این متن جفت نیستن. آکولاد اضافه رو بردار."
#: Under Telegram's 4096 with room for what the screen adds around it.
OVERRIDE_MAX_LENGTH: Final = 3500


def override_problem(key: str, body: str) -> str | None:
    """Why a shop's wording for `key` cannot be saved, or None when it can.

    The text is rendered with `str.format`, so an unknown `{name}` or a lone
    brace would raise on every customer who opened that screen. A placeholder
    the screen needs is refused too, as the platform's own editor refuses it.
    Empty is always fine: it means "follow ours".
    """
    import string

    if not body.strip():
        return None
    if len(body) > OVERRIDE_MAX_LENGTH:
        return OVERRIDE_TOO_LONG.format(limit=OVERRIDE_MAX_LENGTH)
    try:
        used = {field for _, field, _, _ in string.Formatter().parse(body) if field is not None}
    except ValueError:
        return OVERRIDE_BROKEN
    allowed = set(placeholders(key))
    unknown = sorted(used - allowed)
    if unknown:
        return OVERRIDE_UNKNOWN.format(names=" ".join(f"{{{name}}}" for name in unknown))
    missing = sorted(allowed - used)
    if missing:
        return OVERRIDE_MISSING.format(names=" ".join(f"{{{name}}}" for name in missing))
    return None


def default_for(key: str) -> str:
    return str(getattr(T, key, ""))


def resolve(scope: Any, key: str) -> str:
    """This shop's wording for one screen.

    The override when there is one, ours otherwise. Read off the scope, which
    already carries the shop - a helper taking a reseller would be one more
    argument for a handler to forget, and a forgotten one here shows a
    reseller's customer our words under their name.
    """
    texts = getattr(scope, "reseller_texts", None) or {}
    platform = getattr(scope, "platform_texts", None) or {}
    # A reseller's own words, then the main bot's, then the built-in copy.
    return texts.get(key) or platform.get(key) or default_for(key)


__all__ = ["EDITABLE", "default_for", "override_problem", "placeholders", "resolve"]
