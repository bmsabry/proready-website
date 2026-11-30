"""A lecture tells the learner how much is left, and completes on what played.

Nov 30 2026: a learner watched GT-03 (90.8 min) through and was still
locked out of the next module. The page had been counting clock time with
the page open, not video played, so faster playback fell short of the 92%
the server asks for. The page now reports the seconds the player actually
played; the server's rule is unchanged. These tests hold the server's side:
the lesson tells the page how many seconds must play (`needed_s`), a beat of
played seconds is counted at once, no beat adds more than 60 s, and a beat
that only moves the playhead adds nothing.
"""
from __future__ import annotations

import math

import pytest
from fastapi.testclient import TestClient

from app.academy import COMPLETION_RATIO
from app.main import app

from conftest import ADMIN_TOKEN

ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
PRODUCT = "lecture-credit-product"
STUDENT = "lecture.credit@example.com"
DURATION = 5446  # GT-03's length in seconds


def _sign_in(email: str) -> TestClient:
    c = TestClient(app, base_url="https://testserver")
    r = c.post("/api/admin/academy/login-link", json={"email": email, "send_email": False}, headers=ADMIN)
    token = r.json()["link"].split("token=")[1]
    assert c.post("/api/academy/auth/verify", json={"token": token}).status_code == 200
    me = c.get("/api/academy/me").json()
    c.post("/api/academy/accept-terms", json={"version": me["terms_version"]})
    return c


@pytest.fixture(scope="module")
def course():
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/api/admin/academy/products", headers=ADMIN, json={
            "code": PRODUCT, "title": "Lecture credit", "status": "draft", "sequential_gate": True})
        mod = c.post(f"/api/admin/academy/products/{PRODUCT}/modules", headers=ADMIN,
                     json={"code": "LC-01", "title": "Module one", "position": 1}).json()
        video = c.post(f"/api/admin/academy/modules/{mod['module_id']}/lessons", headers=ADMIN, json={
            "code": "LC-01-LECTURE", "title": "Lecture", "kind": "video", "position": 1,
            "duration_s": DURATION}).json()
        deck = c.post(f"/api/admin/academy/modules/{mod['module_id']}/lessons", headers=ADMIN, json={
            "code": "LC-01-X00", "title": "Deck", "kind": "slides", "position": 2}).json()
        c.post("/api/admin/academy/grant", headers=ADMIN, json={
            "email": STUDENT, "product_code": PRODUCT, "send_email_invite": False})
        yield {"video": video["lesson_id"], "deck": deck["lesson_id"], "learner": _sign_in(STUDENT)}


def test_the_lecture_says_how_much_must_play(course):
    s = course["learner"]
    body = s.get(f"/api/academy/lesson/{course['video']}").json()
    assert body["progress"]["needed_s"] == math.floor(DURATION * COMPLETION_RATIO) == 5010
    assert s.get(f"/api/academy/lesson/{course['deck']}").json()["progress"]["needed_s"] == 0


def test_played_seconds_complete_the_lecture_at_the_mark(course):
    s, lid = course["learner"], course["video"]
    url = f"/api/academy/lesson/{lid}/progress"
    # A beat that only moves the playhead (a jump, or the page reporting
    # where it is) adds nothing.
    r = s.post(url, json={"position_s": 3000, "watched_delta_s": 0}).json()
    assert r["watched_s"] == 0 and r["completed"] is False
    # No beat may claim more than 60 s (1.5x playback reports about 22 s of
    # recording per 15 s beat; the page splits any backlog into 60 s beats).
    assert s.post(url, json={"position_s": 3022, "watched_delta_s": 600}).status_code == 422
    r = s.post(url, json={"position_s": 3022, "watched_delta_s": 60}).json()
    assert r["watched_s"] == 60
    played = 60
    while played + 60 < 5010:
        r = s.post(url, json={"position_s": 60, "watched_delta_s": 60}).json()
        played += 60
    assert r["completed"] is False and r["watched_s"] == played
    r = s.post(url, json={"position_s": 60, "watched_delta_s": 5010 - played}).json()
    assert r["watched_s"] == 5010 and r["completed"] is True
    again = s.get(f"/api/academy/lesson/{lid}").json()["progress"]
    assert again["completed"] is True and again["watched_s"] == 5010
