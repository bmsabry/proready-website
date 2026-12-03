"""Personal free-call links, sent from the support desk (2026-12).

From a support conversation the owner (or the assistant drafting a reply
for him) adds a link that lets that conversation's customer book one
consulting call at no charge: no price, no card, nothing from Stripe.

The link
  * belongs to the conversation's customer: the call is booked to their
    email address (the page asks them to type it before it books), and the
    calendar invitation goes there;
  * starts to work when the reply that carries it is sent, and stops
    working INVITE_DAYS after that. The booking must be made in that week;
    the call itself can be at any open time;
  * books one call. While that call stands, or once it has taken place,
    the link books no other. If the call is cancelled (by them or by the
    owner) the link works again until it expires.

Every email that carries a link gets a footnote saying so (footnote_html),
added by the server when the reply is sent: it is never left out, and the
date in it is the real one.

The link is /consult/free/<CODE>-<MAC>. CODE names the invite; MAC is an
HMAC of the server secret, the code and a salt kept on the invite, so a
link cannot be made up and the token itself is never stored (it is minted
again when needed). If the server secret changes, links already sent stop
working.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import consult
from .config import get_settings
from .consult_models import ConsultBooking, ConsultInvite
from .consult_money import aware

INVITE_DAYS = 7
STATES = ("draft", "open", "booked", "used", "expired", "withdrawn")

_CODE_CHARS = consult._REF_ALPHABET
_CODE_LEN = 10
# A link anywhere in a reply: in an href, in the text, or both.
LINK_RE = re.compile(r"/consult/free/([" + _CODE_CHARS + r"]{10})-([A-Za-z0-9_-]{16,64})")
# Where the drafting assistant puts the link in its text.
PLACEHOLDER = "{{FREE_CALL_LINK}}"


class InviteRefused(ValueError):
    """A reply carries a free-call link that may not go out with it."""


def utcnow() -> datetime:
    """The consulting clock (pinned in the consulting tests)."""
    return consult.utcnow()


# -----------------------------------------------------------------------------
# Tokens and links
# -----------------------------------------------------------------------------

def _mac(code: str, salt: str) -> str:
    secret = (get_settings().SESSION_SECRET or get_settings().ADMIN_TOKEN or "dev-only").encode("utf-8")
    digest = hmac.new(secret, f"consult-invite:{code}:{salt}".encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:18]).decode("ascii").rstrip("=")


def token_for(invite: ConsultInvite) -> str:
    return f"{invite.code}-{_mac(invite.code, invite.token_salt)}"


def url_for(invite: ConsultInvite) -> str:
    return f"{get_settings().SITE_URL.rstrip('/')}/consult/free/{token_for(invite)}"


def find(db: Session, token: str, *, lock: bool = False) -> ConsultInvite | None:
    """The invite a token names, or None unless the token is one of ours."""
    code, _, mac = (token or "").strip().partition("-")
    if len(code) != _CODE_LEN or not mac or len(mac) > 64:
        return None
    query = select(ConsultInvite).where(ConsultInvite.code == code)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    invite = db.execute(query).scalar_one_or_none()
    if invite is None or not hmac.compare_digest(mac, _mac(invite.code, invite.token_salt)):
        return None
    return invite


def _new_code(db: Session) -> str:
    for _ in range(20):
        code = "".join(secrets.choice(_CODE_CHARS) for _ in range(_CODE_LEN))
        if db.execute(select(ConsultInvite.id).where(ConsultInvite.code == code)).first() is None:
            return code
    raise RuntimeError("Could not make an invite code.")


def allowed_minutes(db: Session) -> list[int]:
    return consult.durations(consult.settings_row(db))


def create(db: Session, ticket, minutes: int, *, actor: str) -> ConsultInvite:
    """A new link for this support conversation's customer. It does nothing
    until a reply carrying it is sent. The caller commits."""
    allowed = allowed_minutes(db)
    if int(minutes) not in allowed:
        raise consult.InvalidInput(
            "minutes", "Choose one of these call lengths, in minutes: " + ", ".join(str(m) for m in allowed) + ".")
    invite = ConsultInvite(
        code=_new_code(db), token_salt=secrets.token_hex(16), ticket_id=ticket.id,
        ticket_ref=ticket.ref or "", email=(ticket.submitter_email or "").strip().lower()[:320],
        full_name=(ticket.submitter_name or "").strip()[:200], minutes=int(minutes),
        status="draft", created_by=(actor or "")[:320],
    )
    db.add(invite)
    db.flush()
    return invite


# -----------------------------------------------------------------------------
# State
# -----------------------------------------------------------------------------

def _booking(db: Session, invite: ConsultInvite) -> ConsultBooking | None:
    return db.get(ConsultBooking, invite.booking_id) if invite.booking_id else None


def state(db: Session, invite: ConsultInvite, now: datetime | None = None) -> str:
    """draft | open | booked | used | expired | withdrawn, as of `now`."""
    now = now or consult.utcnow()
    if invite.status == "withdrawn":
        return "withdrawn"
    if invite.status != "sent" or invite.expires_at is None:
        return "draft"
    booking = _booking(db, invite)
    if booking is not None:
        if booking.status == "confirmed":
            return "booked"
        if booking.status in ("completed", "no_show"):
            return "used"
    if now >= aware(invite.expires_at):
        return "expired"
    return "open"


def refusal(db: Session, invite: ConsultInvite, st: str) -> str:
    """What the customer is told when the link cannot book now."""
    cs = consult.settings_row(db)
    if st == "expired":
        return (
            f"This link expired on {consult.when_text(invite.expires_at, cs.timezone)}. "
            "Reply to the email it came in and we will help you find a time."
        )
    if st == "booked":
        return "You have already booked your free call with this link. The details are in your confirmation email."
    if st == "used":
        return "Your free call with this link has already taken place."
    if st == "withdrawn":
        return "This link has been withdrawn. Reply to the email it came in if you still need a call."
    return "This link is not active. Please use the link exactly as it appears in your email."


def email_hint(email: str) -> str:
    """'c•••@example.com': enough for them to recognise, not to read off."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return ""
    return f"{local[:1]}{'•' * 3}@{domain}"


def public_out(db: Session, invite: ConsultInvite, tz_name: str = "", now: datetime | None = None) -> dict:
    """What the free-call page shows. The open times only while it can book."""
    now = now or consult.utcnow()
    cs = consult.settings_row(db)
    st = state(db, invite, now)
    out: dict = {
        "state": st,
        "full_name": invite.full_name,
        "email_hint": email_hint(invite.email),
        "minutes": invite.minutes,
        "expires_at": consult._iso(invite.expires_at),
        "business_timezone": cs.timezone,
        "message": "" if st == "open" else refusal(db, invite, st),
        "booking": None,
        "days": [],
        "calendar_ok": True,
    }
    booking = _booking(db, invite)
    if st in ("booked", "used") and booking is not None:
        out["booking"] = {
            "start": consult._iso(booking.start_at),
            "minutes": booking.minutes,
            "meet_url": (booking.meet_url or None) if st == "booked" else None,
        }
    if st == "open":
        days = consult.free_call_days(db, invite.minutes, tz_name, now)
        if days is None:
            out["calendar_ok"] = False
        else:
            out["days"] = days
    return out


# -----------------------------------------------------------------------------
# Replies that carry a link
# -----------------------------------------------------------------------------

def links_in(html: str) -> list[str]:
    """The tokens of every free-call link in a reply, each once, in order."""
    seen: list[str] = []
    for code, mac in LINK_RE.findall(html or ""):
        token = f"{code}-{mac}"
        if token not in seen:
            seen.append(token)
    return seen


def expiry_for(invite: ConsultInvite, now: datetime) -> datetime:
    """When the link stops working: set by the first reply that sends it."""
    if invite.status == "sent" and invite.expires_at is not None:
        return aware(invite.expires_at)
    return now + timedelta(days=INVITE_DAYS)


def _note_lines(db: Session, invite: ConsultInvite, until: str) -> list[str]:
    expert = get_settings().INSTRUCTOR_NAME or "us"
    who = f" ({invite.email})" if invite.email else ""
    return [
        f"The booking link above is a personal invitation for you{who} to book one free "
        f"{invite.minutes}-minute video call with {expert}. There is nothing to pay and no card is needed.",
        f"It works until {until}. After that it no longer opens.",
        "It books one call. If that call is cancelled, the link can be used again until then. "
        "When you book you will be asked to type your email address, and the calendar invitation "
        "with the Google Meet link is sent to it, so please do not forward the link.",
    ]


def footnote_html(db: Session, invites: list[tuple[ConsultInvite, datetime]]) -> str:
    """The note that goes at the end of a reply carrying free-call links."""
    if not invites:
        return ""
    cs = consult.settings_row(db)
    title = "About your free-call link" if len(invites) == 1 else "About your free-call links"
    parts = [
        '<div style="margin-top:22px;padding:12px 14px;background-color:#f8fafc;'
        'border:1px solid #e2e8f0;border-radius:8px;font-size:13px;line-height:1.55;color:#334155">',
        f'<p style="margin:0 0 6px"><strong>{escape(title)}</strong></p>',
    ]
    for invite, expires in invites:
        lines = _note_lines(db, invite, consult.when_text(expires, cs.timezone))
        parts.append(f'<p style="margin:0 0 6px">{escape(" ".join(lines))}</p>')
    parts.append("</div>")
    return "".join(parts)


def footnote_preview(db: Session, invite: ConsultInvite, now: datetime | None = None) -> str:
    """The footnote in plain words, for the composer, before anything is sent."""
    now = now or consult.utcnow()
    cs = consult.settings_row(db)
    if invite.status == "sent" and invite.expires_at is not None:
        until = consult.when_text(invite.expires_at, cs.timezone)
    else:
        until = (
            f"{INVITE_DAYS} days after this email is sent "
            f"({consult.when_text(now + timedelta(days=INVITE_DAYS), cs.timezone)} if sent now)"
        )
    return " ".join(_note_lines(db, invite, until))


def prepare_reply(
    db: Session, ticket, body_html: str, now: datetime,
) -> tuple[str, list[tuple[ConsultInvite, datetime]]]:
    """The reply as it will be emailed: the free-call footnote added when the
    reply carries a link. InviteRefused when a link in it is not one made on
    this conversation, or was withdrawn: such a reply must not go out."""
    found: list[tuple[ConsultInvite, datetime]] = []
    for token in links_in(body_html):
        invite = find(db, token)
        if invite is None or invite.ticket_id != ticket.id:
            raise InviteRefused(
                "This reply has a free-call link that was not made for this conversation. "
                "Remove it, then add a new one with the free-call link button."
            )
        if invite.status == "withdrawn":
            raise InviteRefused("This reply has a free-call link that was withdrawn. Remove it before sending.")
        found.append((invite, expiry_for(invite, now)))
    if not found:
        return body_html, []
    return body_html + footnote_html(db, found), found


def mark_sent(db: Session, found: list[tuple[ConsultInvite, datetime]], now: datetime) -> None:
    """The reply went out: its links work from now. A link sent before keeps
    its first expiry. The caller commits."""
    for invite, expires in found:
        if invite.status == "draft":
            invite.status = "sent"
            invite.sent_at = now
            invite.expires_at = expires


def insert_link(html: str, invite: ConsultInvite) -> str:
    """Put the link where the placeholder is, or at the end of the reply."""
    url = escape(url_for(invite))
    anchor = f'<a href="{url}">{url}</a>'
    if PLACEHOLDER in html:
        return html.replace(PLACEHOLDER, anchor)
    return (html or "") + f"<p>Book your free {invite.minutes}-minute call here: {anchor}</p>"


def for_ticket(db: Session, ticket_id: int, now: datetime | None = None) -> list[dict]:
    """The links made on one conversation, newest first, for the admin."""
    now = now or consult.utcnow()
    rows = db.execute(
        select(ConsultInvite).where(ConsultInvite.ticket_id == ticket_id)
        .order_by(ConsultInvite.id.desc())
    ).scalars().all()
    out = []
    for invite in rows:
        booking = _booking(db, invite)
        out.append({
            "code": invite.code,
            "url": url_for(invite),
            "minutes": invite.minutes,
            "state": state(db, invite, now),
            "created_at": consult._iso(invite.created_at),
            "sent_at": consult._iso(invite.sent_at),
            "expires_at": consult._iso(invite.expires_at),
            "booking": None if booking is None else {
                "id": booking.id, "ref": booking.ref, "status": booking.status,
                "start": consult._iso(booking.start_at),
            },
        })
    return out
