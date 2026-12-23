"""Money that arrives must end in access, or in an email to the owner.

Covers the paths where a payment used to stop at one line in the server log:
a live seat that cannot be marked paid, a seat paid twice, a registration or a
course that no longer exists, a PayPal payment that does not match, and a
license saved but never emailed. Also a checkout made free by a promotion
code, which used to be read as an unpaid bank transfer.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import conftest
from fastapi.testclient import TestClient

from app import payment_alerts, paypal
from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import (
    Course,
    EmailLog,
    Enrollment,
    Learner,
    Order,
    Product,
    Registration,
    SoftwareLicense,
)
from app.routes import checkout as checkout_routes

COURSE = "dead-ends-live-2027-01"
SMALL = "dead-ends-small-2027-01"
PRODUCT = "dead-ends-recorded"


@pytest.fixture(scope="module")
def client():
    db = SessionLocal()
    for code, seats in ((COURSE, 15), (SMALL, 1)):
        db.add(Course(
            code=code, title=f"Live {code}", start_date=datetime(2027, 1, 4).date(),
            total_seats=seats, status="open", price_cents=300000, currency="usd",
        ))
    db.add(Product(code=PRODUCT, title="Dead Ends Recorded", price_cents=100000,
                   currency="usd", status="live"))
    db.commit()
    db.close()
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture(autouse=True)
def _fresh_alerts(monkeypatch):
    monkeypatch.setattr(get_settings(), "ADMIN_NOTIFY_EMAIL", "owner@example.com")
    payment_alerts.reset()


@pytest.fixture
def paypal_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "PAYPAL_CLIENT_ID", "id")
    monkeypatch.setattr(s, "PAYPAL_CLIENT_SECRET", "secret")


def _registration(email: str, course: str, status: str = "pending", **kw) -> int:
    db = SessionLocal()
    try:
        reg = Registration(
            full_name="Dead End", email=email, job_title="Engineer", company="Co",
            years_experience="5-10", location="Ohio", course_code=course, status=status, **kw,
        )
        db.add(reg)
        db.commit()
        return reg.id
    finally:
        db.close()


def _alerts(reference: str) -> list[EmailLog]:
    db = SessionLocal()
    try:
        rows = db.query(EmailLog).filter(EmailLog.template == "payment_needs_owner").all()
        return [r for r in rows if reference in (r.body_html or "")]
    finally:
        db.close()


def _event(client, monkeypatch, obj: dict, kind: str = "checkout.session.completed", event_id: str = ""):
    event = {"type": kind, "data": {"object": obj}}
    if event_id:
        event["id"] = event_id

    class FakeStripe:
        class Webhook:
            @staticmethod
            def construct_event(_payload, _sig, _secret):
                return event

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: FakeStripe)
    monkeypatch.setattr(get_settings(), "STRIPE_WEBHOOK_SECRET", "whsec")
    r = client.post("/api/academy/webhook/stripe", content=b"{}", headers={"Stripe-Signature": "s"})
    assert r.status_code == 200, r.text


def _live(session_id: str, reg_id: int, **kw) -> dict:
    return {
        "id": session_id, "payment_status": "paid", "amount_total": 300000, "currency": "usd",
        "customer_details": {"email": "payer@example.com"},
        "metadata": {"kind": "live_course", "registration_id": str(reg_id)}, **kw,
    }


# ----- Live seats through Stripe ---------------------------------------------

def test_full_cohort_tells_the_owner_once(client, monkeypatch):
    _registration("first@example.com", SMALL, status="paid")
    reg = _registration("second@example.com", SMALL)
    for _ in range(2):  # Stripe repeats itself
        _event(client, monkeypatch, _live("cs_full_1", reg))
    rows = _alerts("cs_full_1")
    assert len(rows) == 1
    assert rows[0].recipient == "owner@example.com"
    assert "second@example.com" in rows[0].body_html and "3,000.00 USD" in rows[0].body_html
    db = SessionLocal()
    assert db.get(Registration, reg).status == "pending"
    db.close()


def test_second_payment_for_the_same_seat_is_reported(client, monkeypatch):
    reg = _registration("twice@example.com", COURSE)
    _event(client, monkeypatch, _live("cs_twice_1", reg))
    assert _alerts("cs_twice_1") == []
    _event(client, monkeypatch, _live("cs_twice_1", reg))   # a plain replay is not news
    assert _alerts("cs_twice_1") == []
    _event(client, monkeypatch, _live("cs_twice_2", reg))   # a second checkout is
    rows = _alerts("cs_twice_2")
    assert len(rows) == 1 and "paid twice" in rows[0].body_html
    db = SessionLocal()
    assert db.get(Registration, reg).payment_ref == "cs_twice_1"
    db.close()


def test_missing_registration_is_reported_only_when_money_moved(client, monkeypatch):
    _event(client, monkeypatch, _live("cs_gone_unpaid", 987654, payment_status="unpaid"))
    assert _alerts("cs_gone_unpaid") == []
    _event(client, monkeypatch, _live("cs_gone_paid", 987654))
    rows = _alerts("cs_gone_paid")
    assert len(rows) == 1 and "payer@example.com" in rows[0].body_html


# ----- Recorded courses through Stripe -----------------------------------------

def _course_session(session_id: str, email: str, **kw) -> dict:
    return {
        "id": session_id, "payment_status": "paid", "amount_total": 100000, "currency": "usd",
        "payment_intent": f"pi_{session_id}", "customer_details": {"email": email, "name": "B"},
        "metadata": {"product_code": PRODUCT}, **kw,
    }


def _enrollment(email: str) -> Enrollment:
    db = SessionLocal()
    try:
        learner = db.query(Learner).filter(Learner.email == email).one()
        return db.query(Enrollment).filter(Enrollment.learner_id == learner.id).one()
    finally:
        db.close()


def test_unknown_course_is_reported(client, monkeypatch):
    _event(client, monkeypatch, _course_session(
        "cs_nocourse", "lost@example.com", metadata={"product_code": "no-such-course"}))
    rows = _alerts("cs_nocourse")
    assert len(rows) == 1 and "no-such-course" in rows[0].body_html


def test_free_checkout_is_settled_not_a_bank_transfer(client, monkeypatch):
    """A 100% promotion code: nothing to pay, nothing to wait for."""
    _event(client, monkeypatch, _course_session(
        "cs_free", "promo@example.com", payment_status="no_payment_required", amount_total=0,
        payment_intent=None))
    enr = _enrollment("promo@example.com")
    assert enr.status == "active"
    assert enr.settlement_status == "settled" and enr.settlement_deadline is None
    db = SessionLocal()
    order = db.query(Order).filter(Order.provider_ref == "cs_free").one()
    assert (order.status, order.amount_cents) == ("paid", 0)
    db.close()


def test_bank_transfer_still_waits_for_the_bank(client, monkeypatch):
    _event(client, monkeypatch, _course_session(
        "cs_ach", "ach@example.com", payment_status="unpaid"))
    enr = _enrollment("ach@example.com")
    assert enr.status == "active" and enr.settlement_status == "pending"
    assert enr.settlement_deadline is not None


# ----- PayPal ------------------------------------------------------------------

def _capture(order_id: str, custom_id: str, value: str = "1000.00", state: str = "COMPLETED") -> dict:
    return {"id": order_id, "status": "COMPLETED", "purchase_units": [{"payments": {"captures": [{
        "id": f"CAP-{order_id}", "status": state, "custom_id": custom_id,
        "amount": {"currency_code": "USD", "value": value}}]}}]}


def _buy(client, order_id: str, email: str):
    return client.post("/api/payments/recorded/paypal/capture", json={
        "product_code": PRODUCT, "email": email, "order_id": order_id})


def test_paypal_payment_still_clearing(client, paypal_on, monkeypatch):
    email = "echeck@example.com"
    monkeypatch.setattr(paypal, "capture_order",
                        lambda o: _capture(o, f"product:{PRODUCT}:{email}", state="PENDING"))
    r = _buy(client, "PP-ECHECK", email)
    assert r.status_code == 409
    assert "do not pay again" in r.json()["detail"]
    rows = _alerts("PP-ECHECK")
    assert len(rows) == 1 and "still clearing" in rows[0].body_html


def test_paypal_price_changed_mid_checkout(client, paypal_on, monkeypatch):
    email = "oldprice@example.com"
    monkeypatch.setattr(paypal, "capture_order",
                        lambda o: _capture(o, f"product:{PRODUCT}:{email}", value="800.00"))
    for _ in range(2):
        r = _buy(client, "PP-OLDPRICE", email)
        assert r.status_code == 409 and "PP-OLDPRICE" in r.json()["detail"]
    rows = _alerts("PP-OLDPRICE")
    assert len(rows) == 1 and "800.00 USD" in rows[0].body_html


def test_paypal_answer_lost_after_the_money_moved(client, paypal_on, monkeypatch):
    """The capture went through but the reply never came: the order says so."""
    email = "timeout@example.com"

    def lost(_order_id):
        raise paypal.PayPalError("timed out")

    monkeypatch.setattr(paypal, "capture_order", lost)
    monkeypatch.setattr(paypal, "get_order", lambda o: _capture(o, f"product:{PRODUCT}:{email}"))
    r = _buy(client, "PP-LOST", email)
    assert r.status_code == 200, r.text
    assert _enrollment(email).status == "active"


def test_paypal_order_never_paid_stays_an_error(client, paypal_on, monkeypatch):
    def refused(_order_id):
        raise paypal.PayPalError("ORDER_NOT_APPROVED")

    monkeypatch.setattr(paypal, "capture_order", refused)
    monkeypatch.setattr(paypal, "get_order", lambda o: {"id": o, "status": "CREATED"})
    assert _buy(client, "PP-NOTPAID", "nobody@example.com").status_code == 502
    monkeypatch.setattr(paypal, "get_order", refused)
    assert _buy(client, "PP-NOTPAID", "nobody@example.com").status_code == 502
    assert _alerts("PP-NOTPAID") == []


def test_paypal_seat_in_a_full_cohort(client, paypal_on, monkeypatch):
    reg = _registration("pp-full@example.com", SMALL)
    monkeypatch.setattr(paypal, "capture_order",
                        lambda o: _capture(o, f"livereg:{reg}", value="3000.00"))
    r = client.post("/api/payments/live/paypal/capture",
                    json={"registration_id": reg, "order_id": "PP-FULL"})
    assert r.status_code == 409 and "do not pay again" in r.json()["detail"]
    assert len(_alerts("PP-FULL")) == 1


# ----- License key email ---------------------------------------------------------

def _license_session(session_id: str, email: str, **kw) -> dict:
    return {
        "id": session_id, "payment_status": "paid", "amount_total": 59900, "currency": "usd",
        "customer": f"cus_{session_id}", "payment_intent": f"pi_{session_id}",
        "customer_details": {"email": email, "name": "Key Buyer"},
        "metadata": {"kind": "software_license", "product": "pro3dworks", "plan": "perpetual"}, **kw,
    }


def _key_mails(email: str) -> int:
    db = SessionLocal()
    try:
        return db.query(EmailLog).filter(
            EmailLog.template == "software_license_delivered", EmailLog.recipient == email).count()
    finally:
        db.close()


def test_key_is_sent_when_the_server_stopped_before_emailing_it(client, monkeypatch):
    email = "key-lost@example.com"
    session = _license_session("cs_key_lost", email)
    _event(client, monkeypatch, session, event_id="evt_key_1")
    assert _key_mails(email) == 1
    _event(client, monkeypatch, session, event_id="evt_key_2")
    assert _key_mails(email) == 1  # a replay does not repeat the email

    # As if the process had died between saving the license and sending the key.
    db = SessionLocal()
    db.query(EmailLog).filter(EmailLog.recipient == email).delete()
    db.commit()
    db.close()
    _event(client, monkeypatch, session, event_id="evt_key_3")
    assert _key_mails(email) == 0  # seconds old: the first delivery may still be running

    db = SessionLocal()
    lic = db.query(SoftwareLicense).filter(SoftwareLicense.email == email).one()
    lic.created_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    db.close()
    _event(client, monkeypatch, session, event_id="evt_key_4")
    assert _key_mails(email) == 1
    db = SessionLocal()
    assert db.query(SoftwareLicense).filter(SoftwareLicense.email == email).count() == 1
    db.close()


def test_free_license_is_recorded_at_zero(client, monkeypatch):
    _event(client, monkeypatch, _license_session(
        "cs_key_free", "key-free@example.com", payment_status="no_payment_required", amount_total=0))
    db = SessionLocal()
    lic = db.query(SoftwareLicense).filter(SoftwareLicense.email == "key-free@example.com").one()
    assert lic.amount_cents == 0
    db.close()


def test_a_failing_alert_never_breaks_the_webhook(client, monkeypatch):
    def boom(**_kw):
        raise RuntimeError("mail is down")

    monkeypatch.setattr(payment_alerts, "send_email", boom)
    _event(client, monkeypatch, _live("cs_boom", 987655))


assert conftest.ADMIN_TOKEN  # the shared test bootstrap must load before the app
