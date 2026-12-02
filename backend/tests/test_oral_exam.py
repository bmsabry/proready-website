"""The oral examination: the examiner's question bank and interview record (2026-12).

The instructor keeps a reusable bank of oral questions per course and runs
each interview from an examiner's screen that saves a record on the
candidate: the questions asked, met / partly / not met, notes. Recording a
pass from that record goes through the one certification path, issues the
signed certificate and freezes the record. None of it reaches a learner.

The questions here are synthetic: the real bank is loaded through the admin
API and never committed to this public repository.
"""
from __future__ import annotations

import base64
import io
from datetime import datetime, timedelta, timezone

import pytest

import conftest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AdvancedCertification, Certificate, Learner, OralRecord  # noqa: E402

PRODUCT = "micro-gas-turbine-design"
ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}
EMAIL = "oral.candidate@example.com"
BANK = f"/api/admin/academy/oral/{PRODUCT}/questions"
STATE: dict = {}


def _q(code: str, core: bool = False, comp: str = "C1", **extra) -> dict:
    return {
        "code": code, "competency": comp, "module": "GT-03", "module_title": "Architecture",
        "topic": f"Topic {code}", "level": "Analyze", "core": core,
        "ask": f"Explain {code} to me.", "look_for": [f"{code} point one", f"{code} point two"],
        "model_answer": f"Model answer for {code}.", "probes": ["Why?"], "red_flags": ["Guesses"],
        "source": "GT-03 s20", **extra,
    }


def _signature_png() -> bytes:
    from PIL import Image

    im = Image.new("RGBA", (300, 90), (0, 0, 0, 0))
    for x in range(20, 280):
        for y in range(40, 46):
            im.putpixel((x, y), (12, 23, 42, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="https://testserver") as c:
        r = c.patch(f"/api/admin/academy/products/{PRODUCT}",
                    json={"advanced_cert_enabled": True, "advanced_cert_price_cents": 30000},
                    headers=ADMIN)
        assert r.status_code == 200
        r = c.post("/api/admin/academy/grant",
                   json={"email": EMAIL, "product_code": PRODUCT, "full_name": "Oral Candidate",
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
        assert c.post("/api/admin/academy/certification/signature",
                      json={"png_b64": base64.b64encode(_signature_png()).decode()},
                      headers=ADMIN).status_code == 200
        yield c


def _record_url() -> str:
    return f"/api/admin/academy/oral/record/{STATE['row_id']}"


def test_the_bank_is_admin_only(client):
    # The client carries a learner session: that is not enough.
    assert client.get(BANK).status_code == 401
    assert client.post(BANK, json={"questions": [_q("X-1")]}).status_code == 401
    assert client.get(_record_url()).status_code == 401
    assert client.put(_record_url(), json={"items": []}).status_code == 401
    assert client.post(f"{_record_url()}/outcome", json={"result": "pass"}).status_code == 401


def test_import_validates_and_orders_the_bank(client):
    bad = _q("C1-O9")
    bad["look_for"] = []
    r = client.post(BANK, json={"questions": [bad]}, headers=ADMIN)
    assert r.status_code == 400 and "passing answer" in r.json()["detail"]
    r = client.post(BANK, json={"questions": [_q("C1-O1"), _q("C1-O1")]}, headers=ADMIN)
    assert r.status_code == 400 and "share a code" in r.json()["detail"]

    qs = [_q("C1-O1", core=True, seq=1), _q("C1-O2", seq=2), _q("C2-O1", core=True, comp="C2", seq=3),
          _q("OLD-1", seq=4)]
    r = client.post(BANK, json={"questions": qs}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["count"] == 4
    # Replace drops the codes not supplied; positions follow seq.
    r = client.post(BANK, json={"questions": qs[:3], "replace": True}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["count"] == 3
    body = client.get(BANK, headers=ADMIN).json()
    assert [q["code"] for q in body["questions"]] == ["C1-O1", "C1-O2", "C2-O1"]
    assert body["core_count"] == 2
    q = body["questions"][0]
    assert q["look_for"] == ["C1-O1 point one", "C1-O1 point two"]
    assert q["model_answer"] and q["probes"] and q["red_flags"] and q["source"] == "GT-03 s20"


def test_one_question_can_be_edited_or_retired(client):
    r = client.patch(f"{BANK}/C1-O2", json={"topic": "Shaft power balance"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["topic"] == "Shaft power balance"
    assert r.json()["ask"] == "Explain C1-O2 to me."  # untouched fields kept
    assert client.patch(f"{BANK}/C1-O2", json={"ask": "  "}, headers=ADMIN).status_code == 400
    assert client.patch(f"{BANK}/NOPE", json={"topic": "x"}, headers=ADMIN).status_code == 404
    assert client.patch(f"{BANK}/C1-O2", json={"active": False}, headers=ADMIN).status_code == 200
    assert [q["code"] for q in client.get(BANK, headers=ADMIN).json()["questions"]] == ["C1-O1", "C2-O1"]
    assert len(client.get(f"{BANK}?include_inactive=true", headers=ADMIN).json()["questions"]) == 3
    client.patch(f"{BANK}/C1-O2", json={"active": True}, headers=ADMIN)


def test_the_record_saves_and_keeps_what_was_asked(client):
    body = client.get(_record_url(), headers=ADMIN).json()
    assert body["record"] is None and body["writable"] is True
    assert body["candidate"]["full_name"] == "Oral Candidate"
    assert [q["code"] for q in body["questions"]] == ["C1-O1", "C1-O2", "C2-O1"]

    started = datetime.now(timezone.utc).isoformat()
    r = client.put(_record_url(), json={
        "started_at": started,
        "items": [
            {"code": "C1-O1", "result": "met", "ticks": [True, True], "note": "clear on stations", "seconds": 300},
            {"code": "C2-O1", "result": "part", "ticks": [True, False], "note": "slip vague", "seconds": 410},
            {"code": "C1-O1", "result": "not"},  # a duplicate is dropped
            {"code": "C1-O2", "result": "nonsense"},  # an unknown result is left unscored
        ],
        "decision": "", "overall_note": "",
    }, headers=ADMIN)
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["asked"] == 3 and rec["met"] == 1 and rec["part"] == 1 and rec["unscored"] == 1
    assert rec["items"][0]["ask"] == "Explain C1-O1 to me."
    assert rec["items"][0]["look_for"] == ["C1-O1 point one", "C1-O1 point two"]

    # A later edit to the bank never rewrites the record.
    client.patch(f"{BANK}/C1-O1", json={"ask": "A reworded question."}, headers=ADMIN)
    again = client.get(_record_url(), headers=ADMIN).json()["record"]
    assert again["items"][0]["ask"] == "Explain C1-O1 to me."

    # The certification overview carries the record in brief.
    cands = client.get(f"/api/admin/academy/certification/{PRODUCT}", headers=ADMIN).json()["candidates"]
    me = next(c for c in cands if c["id"] == STATE["row_id"])
    assert me["oral"] and me["oral"][0]["asked"] == 3 and me["oral"][0]["outcome"] == ""

    assert client.put(_record_url(), json={"decision": "maybe"}, headers=ADMIN).status_code == 409


def test_outcome_needs_a_scheduled_interview(client):
    r = client.post(f"{_record_url()}/outcome", json={"result": "pass"}, headers=ADMIN)
    assert r.status_code == 409 and "scheduled" in r.json()["detail"]
    db = SessionLocal()
    assert db.query(OralRecord).filter(OralRecord.cert_row_id == STATE["row_id"]).one().outcome == ""
    db.close()


def test_pass_from_the_record_issues_the_certificate_and_freezes_it(client):
    at = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat()
    r = client.post(f"/api/admin/academy/certification/advanced/{STATE['row_id']}/schedule",
                    json={"at": at, "meeting_url": "https://meet.example.com/abc"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "scheduled", r.text

    r = client.post(f"{_record_url()}/outcome",
                    json={"result": "pass", "overall_note": "Strong on maps and turbine loading."},
                    headers=ADMIN)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["candidate"]["status"] == "passed"
    assert out["certificate"]["code"].startswith("PRE-V-")
    rec = out["record"]
    assert rec["outcome"] == "pass" and rec["locked"] and rec["certificate_id"]

    db = SessionLocal()
    row = db.get(AdvancedCertification, STATE["row_id"])
    # The examiner's note carries their words first, then the record in brief.
    assert row.outcome_note.startswith("Strong on maps and turbine loading.")
    assert "3 questions; met 1, partly 1, not met 0, not scored 1" in row.outcome_note
    assert "C2-O1 Topic C2-O1: Partly met (1/2 points). slip vague" in row.outcome_note
    assert db.query(Certificate).filter(
        Certificate.id == row.certificate_id, Certificate.tier == "verified").count() == 1
    db.close()

    # Frozen: no more edits, no second outcome.
    assert client.put(_record_url(), json={"items": []}, headers=ADMIN).status_code == 409
    assert client.post(f"{_record_url()}/outcome", json={"result": "pass"}, headers=ADMIN).status_code == 409
    body = client.get(_record_url(), headers=ADMIN).json()
    assert body["writable"] is False and body["record"]["locked"] is True


def test_nothing_oral_reaches_the_learner(client):
    body = client.get(f"/api/academy/certification/{PRODUCT}").text
    for leak in ("Model answer for", "point one", "slip vague", "Strong on maps"):
        assert leak not in body
