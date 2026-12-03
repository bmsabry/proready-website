"""Free calls: a personal booking link sent from the support desk (2026-12).

  support reply     the owner (or the drafting assistant) puts a link in a
                    reply; the server adds a footnote saying the link is
                    personal, books one free call and expires a week after
                    the email is sent; the link works from the moment it is
  /consult/free/... the customer types the address it was sent to and books
                    a time: confirmed at once, no price, no card, no Stripe
  afterwards        reminders without card wording; at the end the call is
                    closed as not charged, with no summary to choose from;
                    cancelling frees the link until it expires
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from consult_support import (  # noqa: F401  (fixtures)
    ADMIN,
    ADMIN_API,
    NOW,
    OWNER,
    PUBLIC,
    booking_row,
    client,
    env,
    iso,
    ny,
    subjects,
    tick,
    to,
    world,
)

from app import consult
from app import support_service as svc
from app.consult_models import ConsultBooking, ConsultInvite
from app.db import SessionLocal
from app.models import SupportTicket, SupportTicketEvent, SupportTicketMessage

SUPPORT = "/api/admin/support/tickets"
CUSTOMER = "free.caller@example.com"
START = ny(2031, 6, 4, 10)          # Wednesday, two days ahead of the pinned clock


@pytest.fixture()
def tickets():
    """Support conversations made by a test, removed afterwards."""
    made: list[int] = []

    def make(email: str = CUSTOMER, name: str = "Robin Caller") -> str:
        db = SessionLocal()
        try:
            t = SupportTicket(
                ref=svc.new_ref(), submitter_email=email, submitter_name=name,
                subject="Question about lean blowout", body="Could we talk it through?",
                status="escalated", source="contact_form",
            )
            db.add(t)
            db.commit()
            made.append(t.id)
            return t.ref
        finally:
            db.close()

    yield make
    db = SessionLocal()
    try:
        db.query(SupportTicketMessage).filter(SupportTicketMessage.ticket_id.in_(made)).delete(synchronize_session=False)
        db.query(SupportTicketEvent).filter(SupportTicketEvent.ticket_id.in_(made)).delete(synchronize_session=False)
        db.query(SupportTicket).filter(SupportTicket.id.in_(made)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _link(client, ref: str, minutes: int = 30) -> dict:
    r = client.post(f"{SUPPORT}/{ref}/free-call", json={"minutes": minutes}, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def _token(link: dict) -> str:
    return link["url"].rsplit("/", 1)[-1]


def _send(client, ref: str, text: str):
    return client.post(f"{SUPPORT}/{ref}/reply", json={"body_html": f"<p>{text}</p>"}, headers=ADMIN)


def _page(client, token: str) -> dict:
    r = client.get(f"{PUBLIC}/free/{token}", params={"tz": "America/New_York"})
    assert r.status_code == 200, r.text
    return r.json()


def _book(client, token: str, start=START, email: str = CUSTOMER):
    return client.post(f"{PUBLIC}/free/{token}/book", json={
        "start": iso(start), "full_name": "Robin Caller", "email": email,
        "topic": "Lean blowout margin at part load.", "timezone": "America/New_York",
    }, headers={"X-Forwarded-For": "198.51.100.40"})


def _sent_link(client, env, tickets, minutes: int = 30) -> tuple[str, dict]:
    ref = tickets()
    link = _link(client, ref, minutes)
    r = _send(client, ref, f"Happy to talk it through. Book your free call here: {link['url']}")
    assert r.status_code == 200 and r.json()["delivered"] is True, r.text
    return ref, link


# -----------------------------------------------------------------------------
# The link and its footnote
# -----------------------------------------------------------------------------

def test_the_link_works_once_the_reply_is_sent_and_for_a_week(client, env, tickets):
    ref = tickets()
    link = _link(client, ref, 30)
    assert link["url"].startswith("https://proreadyengineer.com/consult/free/")
    assert "7 days after this email is sent" in link["footnote_preview"]
    token = _token(link)
    # Made, not sent: the link does nothing yet.
    page = _page(client, token)
    assert page["state"] == "draft" and page["days"] == []
    assert _book(client, token).status_code == 409

    env.outbox.clear()
    r = _send(client, ref, f"Book here: {link['url']}")
    assert r.status_code == 200 and r.json()["delivered"] is True
    (mail,) = to(env.outbox, CUSTOMER)
    html = mail["html"]
    assert link["url"] in html
    assert "About your free-call link" in html
    assert "one free 30-minute video call" in html and "nothing to pay and no card" in html
    until = consult.when_text(NOW + timedelta(days=7), "America/New_York")
    assert until in html                                          # the real date, in the email
    assert CUSTOMER in html                                       # who it is for

    page = _page(client, token)
    assert page["state"] == "open" and page["minutes"] == 30
    assert page["email_hint"] == "f•••@example.com"
    assert page["expires_at"] == iso(NOW + timedelta(days=7))
    starts = [s["start"] for d in page["days"] for s in d["slots"]]
    assert iso(START) in starts

    # The thread keeps what was sent, footnote included; the sidebar lists it.
    detail = client.get(f"{SUPPORT}/{ref}", headers=ADMIN).json()
    assert "About your free-call link" in detail["messages"][-1]["body_html"]
    (row,) = detail["free_calls"]
    assert row["state"] == "open" and row["minutes"] == 30 and row["url"] == link["url"]
    assert detail["free_call_minutes"] == [30, 60, 90, 120]

    # A week later it no longer opens.
    env.clock.set(NOW + timedelta(days=7, minutes=1))
    page = _page(client, token)
    assert page["state"] == "expired" and page["days"] == [] and "expired" in page["message"]
    assert _book(client, token).status_code == 409


def test_a_second_reply_with_the_same_link_keeps_the_first_expiry(client, env, tickets):
    ref, link = _sent_link(client, env, tickets)
    env.clock.advance(days=3)
    env.outbox.clear()
    assert _send(client, ref, f"As promised: {link['url']}").json()["delivered"] is True
    (mail,) = to(env.outbox, CUSTOMER)
    assert consult.when_text(NOW + timedelta(days=7), "America/New_York") in mail["html"]
    assert _page(client, _token(link))["expires_at"] == iso(NOW + timedelta(days=7))


def test_a_reply_with_another_conversations_link_is_refused(client, env, tickets):
    first, second = tickets(), tickets(email="someone.else@example.com")
    link = _link(client, first)
    env.outbox.clear()
    r = _send(client, second, f"Book here: {link['url']}")
    assert r.status_code == 422 and "not made for this conversation" in r.json()["detail"]
    assert env.outbox == []                                       # nothing went out
    # A made-up link is refused the same way.
    r = _send(client, first, "Book here: https://proreadyengineer.com/consult/free/ABCDEFGHJK-aaaaaaaaaaaaaaaaaaaaaaaa")
    assert r.status_code == 422
    assert client.get(f"{PUBLIC}/free/ABCDEFGHJK-aaaaaaaaaaaaaaaaaaaaaaaa").status_code == 404


def test_the_link_lengths_follow_the_consulting_settings(client, env, tickets):
    ref = tickets()
    r = client.post(f"{SUPPORT}/{ref}/free-call", json={"minutes": 45}, headers=ADMIN)
    assert r.status_code == 422 and "30, 60, 90, 120" in r.json()["detail"]
    assert _link(client, ref, 60)["minutes"] == 60


# -----------------------------------------------------------------------------
# Booking with it
# -----------------------------------------------------------------------------

def test_a_free_call_books_without_a_card_and_closes_as_not_charged(client, env, tickets):
    _, link = _sent_link(client, env, tickets)
    token = _token(link)
    env.outbox.clear()

    wrong = _book(client, token, email="someone.else@example.com")
    assert wrong.status_code == 422 and "not the email address" in wrong.text

    r = _book(client, token, email="Free.Caller@Example.com")      # any case
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["start"] == iso(START) and data["minutes"] == 30 and data["meet_url"]
    assert data["manage_url"].startswith(f"https://proreadyengineer.com/consult/booking/{data['ref']}?t=")
    row = booking_row(data["ref"])
    assert (row.status, row.complimentary, row.tier, row.total_cents, row.fee_cents) == (
        "confirmed", True, "free", 0, 0)
    assert row.email == CUSTOMER and row.hold_due_at is None and row.google_event_id
    assert row.end_at.replace(tzinfo=NOW.tzinfo) == START + timedelta(minutes=30)
    assert env.stripe.calls == []                                  # Stripe never asked

    (mail,) = to(env.outbox, CUSTOMER)
    assert mail["subject"] == f"Your free consulting call is confirmed ({data['ref']})"
    assert "Free" in mail["html"] and "nothing to pay" in mail["html"] and "card" not in mail["subject"]
    (alert,) = to(env.outbox, OWNER)
    assert alert["subject"].startswith("[Consulting] New free call: Robin Caller")
    assert "Free call (personal support link, no card)" in alert["html"]

    # The link has booked its call: it books no other.
    page = _page(client, token)
    assert page["state"] == "booked" and page["booking"]["start"] == iso(START)
    assert _book(client, token, start=START + timedelta(hours=2)).status_code == 409

    # The client's page: no price, no card.
    t = data["manage_token"]
    view = client.get(f"{PUBLIC}/booking/{data['ref']}", params={"t": t}).json()
    assert view["complimentary"] is True and view["total_cents"] == 0 and view["can_replace_card"] is False
    assert view["can_cancel"] is True and view["cancel_fee_cents"] == 0
    refused = client.post(f"{PUBLIC}/booking/{data['ref']}/card", json={"t": t})
    assert refused.status_code == 409 and "no card is needed" in refused.json()["detail"]

    # The admin sees a free call with nothing to charge.
    admin = client.get(f"{ADMIN_API}/bookings/{row.id}", headers=ADMIN).json()
    admin = admin.get("booking", admin)
    assert admin["complimentary"] is True and admin["payment_state"] == "free"
    assert admin["support_ref"] and admin["tier_label"] == "Free call"
    assert admin["actions"]["can_charge"] is False and admin["actions"]["can_refund"] is False

    # Reminders, then the end: closed as not charged, no summary, no money.
    for at in (START - timedelta(hours=24), START - timedelta(hours=1)):
        env.clock.set(at)
        tick(client)
    reminders = subjects(env.outbox, CUSTOMER)
    assert any(s.startswith("Reminder: your consulting call") for s in reminders)
    assert any(s.startswith("Your consulting call starts") for s in reminders)
    assert all("replace your card" not in m["html"] for m in to(env.outbox, CUSTOMER))

    env.clock.set(START + timedelta(minutes=35))
    out = tick(client)
    assert out["done"].get("free_closed") == 1, out
    row = booking_row(data["ref"])
    assert (row.status, row.settlement, row.charged_cents) == ("completed", "waived", 0)
    assert not any("summary" in s.lower() or "decide" in s.lower() for s in subjects(env.outbox, OWNER))
    assert env.stripe.calls == []
    assert _page(client, token)["state"] == "used"

    # A charge is refused, whoever asks.
    r = client.post(f"{ADMIN_API}/bookings/{row.id}/charge", headers=ADMIN)
    assert r.status_code == 409 and "free call" in r.json()["detail"]


def test_cancelling_a_free_call_frees_the_link_until_it_expires(client, env, tickets):
    _, link = _sent_link(client, env, tickets)
    token = _token(link)
    data = _book(client, token).json()
    env.outbox.clear()

    r = client.post(f"{PUBLIC}/booking/{data['ref']}/cancel", json={"t": data["manage_token"]})
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    (mail,) = to(env.outbox, CUSTOMER)
    assert "This was a free call, so there was nothing to pay." in mail["html"]
    assert link["url"] in mail["html"]                            # pick another time with the same link
    (alert,) = to(env.outbox, OWNER)
    assert "cancelled a free call" in alert["subject"]

    assert _page(client, token)["state"] == "open"
    again = _book(client, token, start=START + timedelta(hours=3))
    assert again.status_code == 200, again.text
    assert booking_row(again.json()["ref"]).complimentary is True
    db = SessionLocal()
    try:
        invite = db.query(ConsultInvite).filter(ConsultInvite.code == token.split("-")[0]).one()
        assert db.get(ConsultBooking, invite.booking_id).ref == again.json()["ref"]
    finally:
        db.close()


def test_a_free_link_books_even_with_paid_booking_switched_off(client, env, tickets):
    _, link = _sent_link(client, env, tickets)
    db = SessionLocal()
    try:
        consult.settings_row(db).enabled = False
        db.commit()
    finally:
        db.close()
    assert client.get(f"{PUBLIC}/availability").json()["enabled"] is False
    r = _book(client, _token(link))
    assert r.status_code == 200, r.text


# -----------------------------------------------------------------------------
# The drafting assistant
# -----------------------------------------------------------------------------

def test_the_drafting_assistant_puts_the_link_where_it_wrote_the_placeholder(client, env, tickets, monkeypatch):
    ref = tickets()
    monkeypatch.setattr(svc, "_call_support_llm", lambda *a, **k: {
        "reply_html": "<p>Happy to help. Pick a time here: {{FREE_CALL_LINK}}</p>",
        "needs_from_admin": [], "suggested_status": "awaiting_customer", "free_call_minutes": 60,
    })
    r = client.post(f"{SUPPORT}/{ref}/draft", json={"instruction": "offer him a free 1-hour call"}, headers=ADMIN)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["free_call"]["minutes"] == 60
    assert "{{FREE_CALL_LINK}}" not in body["reply_html"] and body["free_call"]["url"] in body["reply_html"]
    assert "60-minute" in body["free_call"]["footnote_preview"]
    # Drafting sends nothing: the link waits for the reply.
    assert _page(client, _token(body["free_call"]))["state"] == "draft"

    # The admin chat assistant can send one too (after his approval in chat).
    from app.ai_tools import reply_to_ticket

    db = SessionLocal()
    try:
        env.outbox.clear()
        out = reply_to_ticket(db, ref=ref, body="Pick a time that suits you: {{FREE_CALL_LINK}}", free_call_minutes=30)
    finally:
        db.close()
    assert out["ok"] is True and out["delivered"] is True, out
    (mail,) = to(env.outbox, CUSTOMER)
    assert "/consult/free/" in mail["html"] and "About your free-call link" in mail["html"]
    assert "{{FREE_CALL_LINK}}" not in mail["html"]

    # Without the placeholder or a length, no link is made.
    monkeypatch.setattr(svc, "_call_support_llm", lambda *a, **k: {
        "reply_html": "<p>Thanks, here is the answer.</p>", "needs_from_admin": [], "suggested_status": "resolved",
    })
    r = client.post(f"{SUPPORT}/{ref}/draft", json={"instruction": ""}, headers=ADMIN)
    assert r.json()["free_call"] is None
