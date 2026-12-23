"""Stripe Checkout for self-serve academy purchases.

Scope note: the cohort registration flow (`/api/register`) deliberately has
NO inline Stripe — cohort seats are invoiced by hand and flipped to paid from
the admin dashboard, and that decision stands. This module is a separate
product line: on-demand courses that must provision access the instant the
card clears, with no human in the loop.

Flow:
  1. POST /api/academy/checkout        → Stripe Checkout Session, returns URL
  2. Stripe hosts the card form
  3. POST /api/academy/webhook/stripe  → on checkout.session.completed:
        upsert learner → mark order paid → grant lifetime enrollment →
        email a sign-in link
  4. Buyer lands on /learn/welcome, already entitled

Idempotency: `academy_orders.provider_ref` is unique on the Checkout Session
id, so Stripe's at-least-once webhook delivery can replay the same event
without double-granting or double-emailing.

ACH (US bank debit) is delayed-notification: `completed` arrives with
payment_status='unpaid' and the money confirms 4-5 business days later via
`async_payment_succeeded` / fails via `async_payment_failed`. Recorded
products grant provisional access at completed (Order 'processing',
enrollment settlement-pending with a 7-business-day deadline enforced
lazily by academy.settlement_ok); live-cohort seats only flip to paid when
payment_status is actually 'paid'.
"""
from __future__ import annotations

import inspect
import logging
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import academy as svc
from .. import offers
from ..config import get_settings
from ..db import SessionLocal, get_db
from ..emailer import purchase_welcome_html, send_email
from ..learner_auth import issue_login_token
from ..models import Learner, Order, Product
from ..payment_alerts import payment_needs_owner
from ..settlement import SETTLEMENT_MARGIN_BUSINESS_DAYS, add_business_days

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/academy", tags=["academy-checkout"])


class CheckoutIn(BaseModel):
    product_code: str
    email: EmailStr | None = None


def _stripe():
    """Import and configure the SDK lazily.

    Kept out of module scope so a missing/broken Stripe install degrades to a
    503 on checkout instead of taking the whole API — including registrations
    and the admin dashboard — down at import time.
    """
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payments are not configured yet.",
        )
    try:
        import stripe  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        log.error("stripe SDK missing: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payments are temporarily unavailable.",
        ) from exc
    stripe.api_key = settings.STRIPE_SECRET_KEY
    return stripe


@router.post("/checkout")
def create_checkout(
    body: CheckoutIn, db: Session = Depends(get_db)
) -> dict:
    """Create a Stripe Checkout Session and hand back its hosted URL."""
    settings = get_settings()
    stripe = _stripe()

    product = db.get(Product, body.product_code)
    if product is None or product.status != "live":
        raise HTTPException(status_code=404, detail="Course not available.")
    if product.price_cents <= 0:
        raise HTTPException(status_code=409, detail="This course has no price set yet.")

    # A pre-made Price wins when configured (keeps Stripe reporting tidy);
    # otherwise build the line item inline from the DB so Bassam can change
    # the price in the admin UI without touching Stripe.
    if product.stripe_price_id:
        line_items = [{"price": product.stripe_price_id, "quantity": 1}]
    else:
        line_items = [
            {
                "quantity": 1,
                "price_data": {
                    "currency": product.currency,
                    "unit_amount": product.price_cents,
                    "product_data": {
                        "name": product.title,
                        "description": (product.subtitle or "")[:300] or None,
                    },
                },
            }
        ]

    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=line_items,
            customer_email=str(body.email) if body.email else None,
            success_url=(
                f"{settings.SITE_URL}/learn/welcome"
                "?session_id={CHECKOUT_SESSION_ID}"
            ),
            cancel_url=f"{settings.SITE_URL}/training/{product.code}",
            client_reference_id=product.code,
            metadata={"product_code": product.code},
            # Lets a buyer who mistypes their address still reach support,
            # and gives Stripe Tax something to work with later.
            billing_address_collection="auto",
            allow_promotion_codes=True,
        )
    except Exception as exc:
        log.error("Stripe Checkout create failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not start checkout. Please try again.",
        ) from exc

    db.add(
        Order(
            product_code=product.code,
            email=(str(body.email).lower().strip() if body.email else ""),
            provider="stripe",
            provider_ref=session.id,
            amount_cents=product.price_cents,
            currency=product.currency,
            status="pending",
        )
    )
    db.commit()

    return {"url": session.url, "session_id": session.id}


# -----------------------------------------------------------------------------
# Private offers (app/offers.py): one buyer, one course, one price
# -----------------------------------------------------------------------------

_OFFER_CLOSED = {
    "expired": "This offer has expired. Ask the instructor for a new link.",
    "paid": "This offer has already been used. If that was you, sign in to open your course.",
    "revoked": "This offer is no longer available. Ask the instructor for a new link.",
}


@router.get("/offer/{token}")
def get_offer(token: str, db: Session = Depends(get_db)) -> dict:
    """What the offer page shows. Public: the token is the secret."""
    offer = offers.by_token(db, token)
    if offer is None:
        raise HTTPException(status_code=404, detail="This offer link is not valid.")
    out = offers.public_out(db, offer)
    if out["state"] != "open":
        out["message"] = _OFFER_CLOSED[out["state"]]
    return out


@router.post("/offer/{token}/checkout")
def offer_checkout(token: str, db: Session = Depends(get_db)) -> dict:
    """Stripe Checkout at the offer price, with the buyer's email fixed."""
    offer = offers.by_token(db, token)
    if offer is None:
        raise HTTPException(status_code=404, detail="This offer link is not valid.")
    st = offers.state(offer)
    if st != "open":
        raise HTTPException(status_code=410, detail=_OFFER_CLOSED[st])
    product = db.get(Product, offer.product_code)
    if product is None or product.status != "live":
        raise HTTPException(status_code=404, detail="Course not available.")
    if offers.has_active_access(db, offer.email, product.code):
        raise HTTPException(
            status_code=409,
            detail="You already have access to this course. Sign in to open it.",
        )
    settings = get_settings()
    stripe = _stripe()
    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=[
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": offer.currency,
                        "unit_amount": offer.price_cents,
                        "product_data": {
                            "name": product.title,
                            "description": "Private price",
                        },
                    },
                }
            ],
            # Stripe shows this address read-only, so access goes to the
            # person the offer was made for, whoever opens the link.
            customer_email=offer.email,
            success_url=(
                f"{settings.SITE_URL}/learn/welcome"
                "?session_id={CHECKOUT_SESSION_ID}"
            ),
            cancel_url=offers.link(offer),
            client_reference_id=product.code,
            metadata={"product_code": product.code, "offer_id": str(offer.id)},
            billing_address_collection="auto",
            # The offer is the discount; no codes on top of it.
            allow_promotion_codes=False,
        )
    except Exception as exc:
        log.error("Stripe Checkout create failed for offer %s: %s", offer.id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not start checkout. Please try again.",
        ) from exc
    db.add(
        Order(
            product_code=product.code,
            email=offer.email,
            provider="stripe",
            provider_ref=session.id,
            amount_cents=offer.price_cents,
            currency=offer.currency,
            status="pending",
        )
    )
    db.commit()
    return {"url": session.url, "session_id": session.id}


def _session_identity(session_obj: dict) -> tuple[str, str, str]:
    """(session_id, buyer_email, product_code) from a Checkout Session."""
    session_id = session_obj.get("id") or ""
    email = (
        (session_obj.get("customer_details") or {}).get("email")
        or session_obj.get("customer_email")
        or ""
    ).lower().strip()
    product_code = (session_obj.get("metadata") or {}).get(
        "product_code"
    ) or session_obj.get("client_reference_id")
    return session_id, email, str(product_code or "")


def _nothing_owed(session_obj: dict) -> bool:
    """True when the checkout is settled: paid, or free after a promotion code.

    A code worth 100% leaves payment_status at 'no_payment_required'. That is
    a finished sale, not a bank transfer on its way: read as unpaid, it opened
    access on a seven-day hold that no payment would ever lift."""
    return str(session_obj.get("payment_status") or "") in ("paid", "no_payment_required")


def _amount_paid(session_obj: dict, list_price_cents: int) -> int:
    """What the buyer was charged. 0 is an answer (a free checkout)."""
    total = session_obj.get("amount_total")
    return int(list_price_cents if total is None else total)


def _undelivered(
    db: Session, session_obj: dict, email: str, product_code: str, problem: str
) -> None:
    """A paid course checkout that cannot be turned into access."""
    payment_needs_owner(
        db,
        provider="Stripe",
        reference=str(session_obj.get("id") or ""),
        buyer=email,
        item=product_code or "A course",
        amount_cents=session_obj.get("amount_total"),
        currency=str(session_obj.get("currency") or "usd"),
        problem=problem,
        what_to_do=(
            "Open the payment in Stripe, then give the buyer access in Academy or refund it. "
            "If you took this payment for something outside the website, there is nothing to do."
        ),
    )


def _fulfil(db: Session, session_obj: dict, *, provisional: bool = False) -> None:
    """Turn a completed Checkout Session into access. Idempotent.

    Called only from the webhook, only after signature verification.

    provisional=True is the ACH path: `checkout.session.completed` arrived
    with payment_status != 'paid', so the money is 4-5 business days out.
    Access is granted immediately anyway (owner's call: digital goods, low
    fraud surface) but marked settlement-pending with a 7-business-day
    drop-dead date, and the Order sits at 'processing' until the bank
    answers via async_payment_succeeded/_failed — or the deadline lapses
    and academy.settlement_ok revokes on read.
    """
    session_id, email, product_code = _session_identity(session_obj)

    if not email or not product_code:
        log.error("Webhook missing email or product_code for session %s", session_id)
        if session_id:
            _undelivered(
                db, session_obj, email, product_code,
                "Stripe did not say who paid or which course it was for.",
            )
        return

    order = db.execute(
        select(Order).where(Order.provider_ref == session_id)
    ).scalar_one_or_none()
    if order is not None and order.status == "paid":
        log.info("Webhook replay for already-fulfilled session %s — ignoring", session_id)
        return
    if provisional and order is not None and order.status == "processing":
        log.info("Replay of unpaid completed event %s — ignoring", session_id)
        return
    # async_payment_succeeded after a processed completed event: the welcome
    # email already went out with the provisional grant — settle silently.
    was_provisional = order is not None and order.status == "processing"

    product = db.get(Product, product_code)
    if product is None:
        log.error("Webhook references unknown product %r", product_code)
        _undelivered(
            db, session_obj, email, product_code,
            f"There is no course called {product_code} on the site.",
        )
        return

    learner = svc.upsert_learner(
        db, email, (session_obj.get("customer_details") or {}).get("name") or ""
    )

    if order is None:
        # Session created outside our /checkout endpoint (e.g. a Payment Link).
        order = Order(
            product_code=product_code,
            provider="stripe",
            provider_ref=session_id,
            currency=product.currency,
        )
        db.add(order)

    order.learner_id = learner.id
    order.email = email
    order.amount_cents = _amount_paid(session_obj, product.price_cents)
    order.currency = (session_obj.get("currency") or product.currency).lower()
    order.payment_ref = str(session_obj.get("payment_intent") or "")
    from datetime import datetime, timezone as _tz

    if provisional:
        order.status = "processing"
    else:
        order.status = "paid"
        order.paid_at = datetime.now(_tz.utc)
    db.commit()
    db.refresh(order)

    # A private-price sale: close the offer so its link cannot be paid again.
    offer_id = (session_obj.get("metadata") or {}).get("offer_id")
    if offer_id:
        offers.mark_paid(db, offer_id, order)

    grant_and_welcome(
        db, order, product, learner,
        bank_pending=provisional,
        send_welcome=provisional or not was_provisional,
    )
    log.info(
        "%s order %s for %s (%s)",
        "Provisionally granted" if provisional else "Fulfilled",
        order.id, email, product_code,
    )


def _payment_failed(db: Session, session_obj: dict) -> None:
    """checkout.session.async_payment_failed for a recorded product: the ACH
    debit bounced after provisional access was granted. Idempotent — the
    Order status flip guards the whole path, and the enrollment flip inside
    revoke_for_failed_settlement guards the emails.
    """
    session_id, email, product_code = _session_identity(session_obj)

    order = db.execute(
        select(Order).where(Order.provider_ref == session_id)
    ).scalar_one_or_none()
    if order is None:
        # completed never reached us either — nothing was granted.
        log.info("async_payment_failed for unknown session %s — ignoring", session_id)
        return
    if order.status == "failed":
        return  # replay
    if order.status == "paid":
        # Funds were already confirmed; a late failure event must not un-pay.
        log.warning(
            "async_payment_failed for already-paid session %s — ignoring", session_id
        )
        return
    order.status = "failed"
    db.commit()

    learner = (
        db.get(Learner, order.learner_id) if order.learner_id is not None else None
    )
    if learner is None and email:
        learner = db.execute(
            select(Learner).where(Learner.email == email)
        ).scalar_one_or_none()
    enrollment = None
    if learner is not None:
        from ..models import Enrollment

        enrollment = db.execute(
            select(Enrollment).where(
                Enrollment.learner_id == learner.id,
                Enrollment.product_code == (order.product_code or product_code),
            )
        ).scalar_one_or_none()
    if enrollment is None:
        log.info("async_payment_failed %s: no enrollment to revoke", session_id)
        return

    from datetime import datetime, timezone as _tz

    today = datetime.now(_tz.utc).date().isoformat()
    svc.revoke_for_failed_settlement(
        db,
        enrollment,
        note=f"bank payment failed {today}",
        detail=f"Stripe reported the ACH debit failed on {today} — access revoked.",
    )
    log.info("Revoked provisional access for failed session %s", session_id)


def grant_and_welcome(
    db: Session, order: Order, product: Product, learner: Learner,
    *, bank_pending: bool = False, send_welcome: bool = True,
) -> None:
    """Grant access + send the purchase-welcome email for a paid order.

    Shared by the Stripe webhook (`_fulfil`) and the PayPal recorded-course
    capture path so both providers provision access identically. The
    enrollment source is the order's provider ('stripe' | 'paypal').

    bank_pending=True (ACH awaiting settlement) grants provisionally with a
    7-business-day deadline and appends the processing note to the welcome
    email. send_welcome=False settles an existing provisional grant without
    re-mailing a buyer who was already welcomed at checkout time.
    """
    settings = get_settings()
    if bank_pending:
        from datetime import datetime, timezone as _tz

        svc.grant_enrollment(
            db, learner, order.product_code,
            source=order.provider, order_id=order.id,
            settlement_status="pending",
            settlement_deadline=add_business_days(
                datetime.now(_tz.utc), SETTLEMENT_MARGIN_BUSINESS_DAYS
            ),
        )
    else:
        svc.grant_enrollment(
            db, learner, order.product_code, source=order.provider, order_id=order.id
        )

    if not send_welcome:
        return
    raw = issue_login_token(
        db, learner, next_path=f"/learn/{order.product_code}",
        ttl_seconds=settings.WELCOME_LINK_TTL_SECONDS,
    )
    link = f"{settings.SITE_URL}/learn/signin?token={raw}"
    send_email(
        to=learner.email,
        subject=f"You're in — {product.title}",
        html=purchase_welcome_html(
            learner.full_name or "", product.title, link,
            settings.WELCOME_LINK_TTL_SECONDS // 60,
            bank_pending=bank_pending,
        ),
        bcc=settings.ADMIN_NOTIFY_EMAIL or None,
        db=db, scope_kind="product", scope_code=order.product_code,
        audience="buyer", template="purchase_welcome",
    )


def _revoke_for_payment(db: Session, payment_intent: str, reason: str) -> None:
    """Pull access after a refund or dispute."""
    if not payment_intent:
        return
    order = db.execute(
        select(Order).where(Order.payment_ref == payment_intent)
    ).scalar_one_or_none()
    if order is None or order.learner_id is None:
        return
    order.status = "refunded"
    if order.kind == "advanced_cert":
        # The examined tier was refunded: close the examination, leave the
        # course enrollment and any completion certificate untouched.
        from .. import advanced_cert as adv  # noqa: PLC0415
        from ..models import AdvancedCertification  # noqa: PLC0415

        row = db.execute(
            select(AdvancedCertification).where(AdvancedCertification.order_id == order.id)
        ).scalar_one_or_none()
        if row is not None and row.status not in adv.TERMINAL:
            adv.cancel(db, row, reason)
        db.commit()
        log.info("Advanced certification cancelled for order %s (%s)", order.id, reason)
        return
    from ..models import Enrollment

    enrollment = db.execute(
        select(Enrollment).where(
            Enrollment.learner_id == order.learner_id,
            Enrollment.product_code == order.product_code,
        )
    ).scalar_one_or_none()
    if enrollment is not None:
        enrollment.status = "revoked"
        enrollment.note = reason
    db.commit()
    log.info("Revoked access for order %s (%s)", order.id, reason)


def fulfil_advanced_cert(db: Session, session_obj: dict) -> None:
    """Turn a paid examined-tier Checkout Session into an open examination.

    Idempotent through Order.status and AdvancedCertification.order_id.
    """
    from .. import advanced_cert as adv  # noqa: PLC0415

    session_id, email, product_code = _session_identity(session_obj)
    order = db.execute(
        select(Order).where(Order.provider_ref == session_id)
    ).scalar_one_or_none()
    if order is not None and order.status == "paid":
        log.info("Replay of fulfilled advanced-cert session %s — ignoring", session_id)
        return
    product = db.get(Product, product_code)
    if product is None:
        log.error("Advanced-cert webhook references unknown product %r", product_code)
        return
    learner = None
    learner_id = (session_obj.get("metadata") or {}).get("learner_id")
    if learner_id:
        learner = db.get(Learner, int(learner_id))
    if learner is None and email:
        learner = svc.upsert_learner(
            db, email, (session_obj.get("customer_details") or {}).get("name") or ""
        )
    if learner is None:
        log.error("Advanced-cert webhook %s has no learner", session_id)
        return
    if order is None:
        order = Order(
            learner_id=learner.id, product_code=product_code, email=learner.email,
            provider="stripe", provider_ref=session_id, currency=product.currency,
            kind="advanced_cert",
        )
        db.add(order)
    from datetime import datetime, timezone as _tz

    order.kind = "advanced_cert"
    order.learner_id = learner.id
    order.amount_cents = _amount_paid(session_obj, product.advanced_cert_price_cents)
    order.currency = (session_obj.get("currency") or product.currency).lower()
    order.payment_ref = str(session_obj.get("payment_intent") or "")
    order.status = "paid"
    order.paid_at = datetime.now(_tz.utc)
    db.commit()
    db.refresh(order)
    # A fee the instructor deferred names its examination; any payment that
    # finds an examination already open settles on it rather than opening a
    # second one (see adv.record_fee_payment).
    row = adv.row_for_payment(
        db, learner.id, product.code, (session_obj.get("metadata") or {}).get("row_id")
    )
    if row is not None:
        adv.record_fee_payment(db, learner, product, row, order)
        log.info("Examination fee for %s (%s) settled on row %s, order %s",
                 learner.email, product_code, row.id, order.id)
        return
    adv.create(
        db, learner, product,
        source="stripe", order_id=order.id,
        amount_cents=order.amount_cents, currency=order.currency,
    )
    log.info("Advanced certification opened for %s (%s), order %s", learner.email, product_code, order.id)


@contextmanager
def _webhook_db_session(app_obj: Any) -> Iterator[Session]:
    """Open a DB session on the worker thread, honoring FastAPI get_db overrides."""
    overrides = getattr(app_obj, "dependency_overrides", None) or {}
    override = overrides.get(get_db)
    if override is not None:
        res = override()
        if inspect.isgenerator(res):
            with contextmanager(lambda: res)() as db:
                yield db
            return
        try:
            yield res
        finally:
            close = getattr(res, "close", None)
            if callable(close):
                close()
        return
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _process_stripe_webhook_event(
    app_obj: Any, kind: str, obj: dict, created: Any, event_id: str = ""
) -> int:
    """Execute Stripe webhook DB work inside a single threadpool worker session.

    Returns a consulting booking_id if post-response confirmation work should be
    enqueued on BackgroundTasks, else 0.
    """
    def _is_live_course(session_obj: dict) -> bool:
        return (session_obj.get("metadata") or {}).get("kind") == "live_course"

    def _is_advanced_cert(session_obj: dict) -> bool:
        return (session_obj.get("metadata") or {}).get("kind") == "advanced_cert"

    with _webhook_db_session(app_obj) as db:
        if kind.startswith("checkout.session.") and (obj.get("metadata") or {}).get("kind") == "consult":
            if kind == "checkout.session.completed":
                from .. import consult  # noqa: PLC0415

                outcome = consult.on_checkout_completed(
                    db, dict(obj), None,
                    event_created=created, defer_confirmation=True,
                )
                log.info("Consult checkout %s: %s", obj.get("id"), outcome)
                if outcome == "confirmed":
                    try:
                        booking_id = int((obj.get("metadata") or {}).get("booking_id") or 0)
                    except (TypeError, ValueError):
                        booking_id = 0
                    return booking_id
            return 0

        if kind == "charge.refunded":
            from .. import consult_money  # noqa: PLC0415

            if consult_money.note_stripe_refund(
                db, str(obj.get("payment_intent") or ""), int(obj.get("amount_refunded") or 0),
            ):
                return 0

        if kind in ("charge.dispute.created", "charge.dispute.closed"):
            from .. import consult_auto  # noqa: PLC0415

            if consult_auto.note_dispute(db, kind, dict(obj)):
                return 0

        # Desktop software licenses (app/software_licensing.py): handles
        # checkout sessions tagged metadata.kind == 'software_license', plus
        # subscription renewals / failures / cancellations / refunds belonging to
        # existing SoftwareLicense rows. Unrelated events fall through below.
        if (
            (kind.startswith("checkout.session.") and (obj.get("metadata") or {}).get("kind") == "software_license")
            or kind in ("invoice.paid", "invoice.payment_failed", "customer.subscription.updated", "customer.subscription.deleted", "charge.refunded", "charge.dispute.created")
        ):
            from ..software_licensing import handle_software_stripe_event  # noqa: PLC0415

            try:
                event_created = int(created or 0) or None
            except (TypeError, ValueError):
                event_created = None
            if handle_software_stripe_event(
                db,
                kind,
                dict(obj),
                event_id=event_id,
                event_created=event_created,
            ):
                return 0

        if kind == "checkout.session.completed" and _is_advanced_cert(obj):
            if _nothing_owed(obj):
                fulfil_advanced_cert(db, dict(obj))
            else:
                log.info("Advanced-cert checkout %s completed unpaid — waiting", obj.get("id"))
        elif kind == "checkout.session.async_payment_succeeded" and _is_advanced_cert(obj):
            fulfil_advanced_cert(db, dict(obj))
        elif kind == "checkout.session.async_payment_failed" and _is_advanced_cert(obj):
            order = db.execute(
                select(Order).where(Order.provider_ref == obj.get("id"))
            ).scalar_one_or_none()
            if order is not None and order.status != "paid":
                order.status = "failed"
                db.commit()
        elif kind == "checkout.session.completed":
            if _is_live_course(obj):
                from .payments import fulfil_live_session  # noqa: PLC0415

                fulfil_live_session(db, dict(obj))
            elif _nothing_owed(obj):
                _fulfil(db, dict(obj))
            else:
                log.info(
                    "Checkout completed unpaid (%s) — provisional grant", obj.get("id")
                )
                _fulfil(db, dict(obj), provisional=True)
        elif kind == "checkout.session.async_payment_succeeded":
            if _is_live_course(obj):
                from .payments import fulfil_live_session  # noqa: PLC0415

                fulfil_live_session(db, dict(obj))
            else:
                _fulfil(db, dict(obj))
        elif kind == "checkout.session.async_payment_failed":
            if _is_live_course(obj):
                from .payments import live_payment_failed  # noqa: PLC0415

                live_payment_failed(db, dict(obj))
            else:
                _payment_failed(db, dict(obj))
        elif kind == "charge.refunded":
            amount = int(obj.get("amount") or 0)
            amount_refunded = int(obj.get("amount_refunded") or 0)
            partial = (
                (obj.get("refunded") is False and (amount <= 0 or amount_refunded < amount))
                or (amount > 0 and 0 < amount_refunded < amount)
            )
            if partial:
                log.info(
                    "Partial refund on %s (%s of %s): access kept",
                    obj.get("payment_intent"), obj.get("amount_refunded"), obj.get("amount"),
                )
            else:
                _revoke_for_payment(db, str(obj.get("payment_intent") or ""), "refunded")
        elif kind == "charge.dispute.created":
            _revoke_for_payment(db, str(obj.get("payment_intent") or ""), "disputed")
        else:
            log.debug("Ignoring Stripe event %s", kind)

    return 0


@router.post("/webhook/stripe")
async def stripe_webhook(
    request: Request,
    background: BackgroundTasks,
    stripe_signature: str = Header(default="", alias="Stripe-Signature"),
) -> dict:
    """Stripe event sink.

    The raw body is required for signature verification — read it before
    anything parses it as JSON. An unverified body is never acted on, and no
    DB session is opened until signature verification succeeds.
    """
    settings = get_settings()
    if not settings.STRIPE_WEBHOOK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhooks are not configured.",
        )

    payload = await request.body()
    stripe = _stripe()
    try:
        event = stripe.Webhook.construct_event(
            payload, stripe_signature, settings.STRIPE_WEBHOOK_SECRET
        )
    except Exception as exc:
        log.warning("Rejected Stripe webhook: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signature."
        ) from exc

    kind = event["type"]
    obj = dict(event["data"]["object"])
    created = event["created"] if "created" in event else None
    event_id = str(event.get("id") or "")

    booking_id = await run_in_threadpool(
        _process_stripe_webhook_event, request.app, kind, obj, created, event_id
    )
    if booking_id:
        from .. import consult  # noqa: PLC0415

        background.add_task(consult.finish_confirmation_later, booking_id)

    return {"received": True}


@router.get("/checkout/{session_id}")
def checkout_status(session_id: str, db: Session = Depends(get_db)) -> dict:
    """Poll target for the post-purchase page.

    The success page lands before the webhook may have fired, so it polls
    here until the order flips to paid, then tells the buyer to check email.
    """
    order = db.execute(
        select(Order).where(Order.provider_ref == session_id)
    ).scalar_one_or_none()
    if order is None:
        return {"status": "unknown"}
    learner = db.get(Learner, order.learner_id) if order.learner_id else None
    return {
        "status": order.status,
        "product_code": order.product_code,
        "email": learner.email if learner else order.email,
    }
