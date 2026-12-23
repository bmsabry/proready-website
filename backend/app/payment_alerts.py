"""Tell the owner when money arrived but nothing could be delivered for it.

A payment that reaches Stripe or PayPal and then cannot be matched to a seat
or a course used to leave one line in the server log, which nobody reads: the
buyer had paid and was waiting, and the first anyone heard of it was their
complaint. Every such dead end calls `payment_needs_owner`, which emails the
owner what was paid, by whom, and why it stopped.

Each payment is reported once (a webhook replay or a second click on the same
order does not repeat it), and a problem here never disturbs the payment code
that called it.
"""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from typing import Optional

from sqlalchemy.orm import Session

from .config import get_settings
from .emailer import payment_needs_owner_html, send_email

log = logging.getLogger(__name__)

_MAX_REMEMBERED = 1000
_reported: OrderedDict[str, None] = OrderedDict()
_lock = threading.Lock()


def _first_report(key: str) -> bool:
    with _lock:
        if key in _reported:
            return False
        _reported[key] = None
        while len(_reported) > _MAX_REMEMBERED:
            _reported.popitem(last=False)
        return True


def reset() -> None:
    """Forget what has been reported (used by tests)."""
    with _lock:
        _reported.clear()


def _money(amount_cents: Optional[int], currency: str) -> str:
    if not amount_cents:
        return "not stated"
    return f"{amount_cents / 100:,.2f} {(currency or 'usd').upper()}"


def payment_needs_owner(
    db: Session,
    *,
    provider: str,
    reference: str,
    buyer: str,
    item: str,
    amount_cents: Optional[int],
    currency: str,
    problem: str,
    what_to_do: str,
) -> None:
    """Email the owner about a payment that delivered nothing. Never raises."""
    log.error(
        "Payment needs the owner: %s %s (%s): %s", provider, reference, item, problem
    )
    try:
        to = get_settings().ADMIN_NOTIFY_EMAIL
        if not to or not _first_report(f"{provider}:{reference}"):
            return
        send_email(
            to=to,
            subject=f"Payment received but not delivered: {buyer or reference}"[:200],
            html=payment_needs_owner_html(
                provider=provider,
                reference=reference,
                buyer=buyer,
                item=item,
                amount_display=_money(amount_cents, currency),
                problem=problem,
                what_to_do=what_to_do,
            ),
            db=db,
            scope_kind="system",
            audience="admin",
            template="payment_needs_owner",
        )
    except Exception:  # pragma: no cover — reporting must not break a payment path
        log.exception("Could not report payment %s %s to the owner", provider, reference)
