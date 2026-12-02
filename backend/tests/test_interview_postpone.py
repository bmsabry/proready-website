"""Postponing a booked oral examination (2026-12).

Once booked, the candidate asks for a different time from their course page,
with a reason; the instructor is alerted and the booked time stands until he
acts. He either moves it to a time they agreed (they are emailed the new
time) or releases it, and a released candidate is emailed to choose a new
time, with his note. Either action closes the request. A postponement never
uses up the complimentary re-examination.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import conftest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AdvancedCertification, EmailLog, Learner  # noqa: E402

PRODUCT = "micro-gas-turbine-design"
ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}
EMAIL = "postpone.candidate@example.com"
POSTPONE = f"/api/academy/advanced/{PRODUCT}/postpone"
STATE: dict = {}


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="https://testserver") as c:
        r = c.patch(f"/api/admin/academy/products/{PRODUCT}",
                    json={"advanced_cert_enabled": True, "advanced_cert_price_cents": 30000},
                    headers=ADMIN)
        assert r.status_code == 200
        r = c.post("/api/admin/academy/grant",
                   json={"email": EMAIL, "product_code": PRODUCT, "full_name": "Pat Postpone",
                         "send_email_invite": False}, headers=ADMIN)
        assert r.status_code == 200
        db = SessionLocal()
        learner = db.query(Learner).filter(Learner.email == EMAIL).one()
        from app.learner_auth import issue_login_token

        raw = issue_login_token(db, learner)
        db.close()
        assert c.post("/api/academy/auth/verify", json={"token": raw}).status_code == 200
        me = c.get("/api/academy/me").json()
        c.post("/api/academy/accept-terms", json={"version": me["terms_version"]})
        r = c.post("/api/admin/academy/certification/comp",
                   json={"email": EMAIL, "product_code": PRODUCT, "send_email": False}, headers=ADMIN)
        assert r.status_code == 200, r.text
        STATE["row_id"] = r.json()["id"]
        r = c.post(f"/api/admin/academy/certification/advanced/{STATE['row_id']}/award-pass",
                   json={"reason": "test set-up"}, headers=ADMIN)
        assert r.status_code == 200, r.text
        yield c


def _at(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0, second=0).isoformat()


def _schedule(client, days: int):
    r = client.post(f"/api/admin/academy/certification/advanced/{STATE['row_id']}/schedule",
                    json={"at": _at(days), "meeting_url": "https://meet.example.com/x"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "scheduled", r.text
    return r.json()


def _candidate(client) -> dict:
    rows = client.get(f"/api/admin/academy/certification/{PRODUCT}", headers=ADMIN).json()["candidates"]
    return next(r for r in rows if r["id"] == STATE["row_id"])


def _mails(template: str, to: str | None = None) -> list[EmailLog]:
    db = SessionLocal()
    try:
        q = db.query(EmailLog).filter(EmailLog.template == template)
        if to:
            q = q.filter(EmailLog.recipient == to)
        return q.all()
    finally:
        db.close()


def test_nothing_to_postpone_before_a_booking(client):
    r = client.post(POSTPONE, json={"reason": "Travelling that week"})
    assert r.status_code == 409 and "no booked examination" in r.json()["detail"]


def test_the_candidate_asks_and_the_instructor_is_alerted(client):
    _schedule(client, 2)
    assert client.post(POSTPONE, json={"reason": "  "}).status_code == 409
    alerts_before = len(_mails("advanced_postpone_admin"))
    r = client.post(POSTPONE, json={"reason": "Travelling for work that week"})
    assert r.status_code == 200, r.text
    state = r.json()["state"]
    assert state["status"] == "scheduled", "the booking stands until the instructor acts"
    assert state["postpone_requested_at"] and state["postpone_reason"] == "Travelling for work that week"
    assert state["meeting_url"]
    cand = _candidate(client)
    assert cand["postpone_reason"] == "Travelling for work that week" and cand["postpone_requested_at"]
    assert len(_mails("advanced_postpone_admin")) == alerts_before + 1

    # Asking again with the same reason does not alert twice; a new reason does.
    assert client.post(POSTPONE, json={"reason": "Travelling for work that week"}).status_code == 200
    assert len(_mails("advanced_postpone_admin")) == alerts_before + 1
    assert client.post(POSTPONE, json={"reason": "Travelling; back on the 14th"}).status_code == 200
    assert len(_mails("advanced_postpone_admin")) == alerts_before + 2


def test_moving_the_booking_closes_the_request(client):
    moved_before = len(_mails("advanced_moved", EMAIL))
    _schedule(client, 9)
    cand = _candidate(client)
    assert cand["status"] == "scheduled"
    assert cand["postpone_requested_at"] is None and cand["postpone_reason"] == ""
    assert len(_mails("advanced_moved", EMAIL)) == moved_before + 1
    state = client.get(f"/api/academy/certification/{PRODUCT}").json()["advanced"]["state"]
    assert state["postpone_requested_at"] is None


def test_releasing_emails_the_candidate_to_choose_again(client):
    assert client.post(POSTPONE, json={"reason": "Exam clash at work"}).status_code == 200
    before = len(_mails("advanced_released", EMAIL))
    r = client.post(f"/api/admin/academy/certification/advanced/{STATE['row_id']}/reopen",
                    json={"note": "No problem. Pick any time next week."}, headers=ADMIN)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "exam_passed" and out["interview_no"] == 1, "no re-examination used"
    assert out["scheduled_at"] is None and out["postpone_requested_at"] is None

    mails = _mails("advanced_released", EMAIL)
    assert len(mails) == before + 1
    mail = mails[-1]
    assert "Choose a new time" in mail.subject
    db = SessionLocal()
    row = db.get(AdvancedCertification, STATE["row_id"])
    assert row.postpone_reason == ""
    db.close()
    body = mail.body_html or ""
    assert "No problem. Pick any time next week." in body
    assert "Propose new times" in body or "from your instructor's open times" in body

    state = client.get(f"/api/academy/certification/{PRODUCT}").json()["advanced"]["state"]
    assert state["status"] == "exam_passed" and state["can_propose"] is True

    # Release still works without a note (old admin pages send no body).
    _schedule(client, 3)
    r = client.post(f"/api/admin/academy/certification/advanced/{STATE['row_id']}/reopen", headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "exam_passed"
