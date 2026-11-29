"""Slide stamping can no longer run the server out of memory (2026-11-29).

At 2:14 AM on Nov 29 a learner paging quickly through a deck had about 20
full-size slides stamped with their address at the same moment. Each stamp
built several full-slide layers (about 64 MB for a 1920x1080 slide), so the
burst passed the server's 512 MB and Render restarted it.

Now the stamp is drawn on small patches (about 11 MB a slide) and all of
it runs on two dedicated workers; other requests wait their turn. These
tests hold that in place: the stamp looks exactly as it did, a burst is
stamped two at a time on those workers only, and a request that cannot get
a turn is told to retry instead of piling up.
"""
from __future__ import annotations

import asyncio
import base64
import io
import threading
import time

import anyio
import httpx
import pytest

import conftest  # noqa: F401
from fastapi.testclient import TestClient

from app.main import app
from app.routes import academy as routes

ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}
EMAIL = "stamp.burst@example.com"
STATE: dict = {}


def _slide_png(w: int = 1280, h: int = 720) -> bytes:
    """A busy slide: flat panels plus a noisy photo-like block."""
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (w, h), (245, 247, 250))
    d = ImageDraw.Draw(im)
    for i in range(12):
        d.rectangle([i * 90, i * 40, i * 90 + 300, i * 40 + 160], fill=(30 + i * 15, 60, 160 - i * 8))
    im.paste(Image.effect_noise((w // 2, h // 2), 60).convert("RGB"), (w // 4, h // 4))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _full_layer_stamp(data: bytes, text: str) -> bytes:
    """The stamp as it was drawn before 2026-11-29 (full-slide layers),
    kept here as the reference for how a stamped slide must look."""
    from PIL import Image, ImageDraw, ImageFont

    im = Image.open(io.BytesIO(data)).convert("RGBA")
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = im.size
    corner_font = ImageFont.load_default(size=max(12, h // 60))
    diag_font = ImageFont.load_default(size=max(18, h // 28))
    tag = f"Licensed to {text} · ProReadyEngineer LLC"
    draw.text((w // 2, int(h * 0.9)), tag, fill=(255, 255, 255, 140), font=corner_font,
              anchor="mm", stroke_width=1, stroke_fill=(0, 0, 0, 120))
    diag = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(diag).text((w // 2, h // 2), text, fill=(128, 128, 128, 34),
                              font=diag_font, anchor="mm")
    diag = diag.rotate(25, resample=Image.BICUBIC)
    overlay = Image.alpha_composite(overlay, diag)
    out = Image.alpha_composite(im, overlay).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


@pytest.mark.parametrize("size", [(1280, 720), (1920, 1080)])
def test_the_stamp_looks_exactly_as_before(size):
    from PIL import Image, ImageChops

    data = _slide_png(*size)
    email = "mahmoud.learner@example.com"
    before = Image.open(io.BytesIO(_full_layer_stamp(data, email))).convert("RGB")
    now = Image.open(io.BytesIO(routes._watermark_image(data, email))).convert("RGB")
    assert now.size == before.size
    assert ImageChops.difference(before, now).getbbox() is None, "every pixel must match"
    plain = Image.open(io.BytesIO(data)).convert("RGB")
    assert ImageChops.difference(plain, now).getbbox() is not None, "the stamp is there"


@pytest.fixture(scope="module")
def deck():
    """A one-module course with three slides and a signed-in learner."""
    png = base64.b64encode(_slide_png(640, 360)).decode()
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/api/admin/academy/products", headers=ADMIN, json={
            "code": "stamp-test", "title": "Stamp test", "sequential_gate": False, "status": "draft"})
        mid = c.post("/api/admin/academy/products/stamp-test/modules", headers=ADMIN,
                     json={"code": "D1", "title": "Day 1", "position": 1}).json()["module_id"]
        r = c.post(f"/api/admin/academy/modules/{mid}/slides", headers=ADMIN, json={"slides": [
            {"number": n, "title": f"S{n}", "image_sm_b64": png, "image_lg_b64": png} for n in (1, 2, 3)]})
        assert r.status_code == 200, r.text
        c.post("/api/admin/academy/grant", headers=ADMIN, json={
            "email": EMAIL, "product_code": "stamp-test", "send_email_invite": False})
        link = c.post("/api/admin/academy/login-link", headers=ADMIN, json={"email": EMAIL}).json()["link"]
        v = c.post("/api/academy/auth/verify", json={"token": link.split("token=")[1]})
        assert v.status_code == 200
        STATE["cookies"] = {k: v.cookies[k] for k in ("learner_session", "learner_device")}
        STATE["module"] = mid
    return mid


def _burst(paths: list[str]) -> list:
    async def go():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 40
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="https://testserver", cookies=STATE["cookies"]) as client:
            return await asyncio.gather(*[client.get(p) for p in paths], return_exceptions=True)
    return asyncio.run(go())


def test_a_burst_of_full_size_slides_is_stamped_two_at_a_time(deck, monkeypatch):
    real = routes._watermark_image
    lock = threading.Lock()
    seen = {"now": 0, "most": 0, "done": 0, "threads": set()}

    def watched(data: bytes, text: str) -> bytes:
        with lock:
            seen["now"] += 1
            seen["most"] = max(seen["most"], seen["now"])
            seen["threads"].add(threading.current_thread().name)
        try:
            time.sleep(0.05)  # long enough for a burst to overlap
            return real(data, text)
        finally:
            with lock:
                seen["now"] -= 1
                seen["done"] += 1

    monkeypatch.setattr(routes, "_watermark_image", watched)
    paths = [f"/api/academy/slide-image/{deck}/{1 + i % 3}/lg" for i in range(16)]
    results = _burst(paths)
    failures = [r for r in results if not (isinstance(r, httpx.Response) and r.status_code == 200)]
    assert not failures, f"{len(failures)} of 16 failed: {failures[:1]}"
    assert seen["done"] == 16
    assert seen["most"] <= routes.STAMP_WORKERS == 2, f"{seen['most']} stamps ran at once"
    # Only the dedicated workers ever stamp, so only they hold image memory.
    assert all(name.startswith("slide-stamp") for name in seen["threads"]), seen["threads"]
    assert len(seen["threads"]) <= 2
    assert all(r.content[:8] == b"\x89PNG\r\n\x1a\n" for r in results)


def _occupy_workers() -> threading.Event:
    """Keep both stamping workers busy until the returned event is set."""
    release = threading.Event()
    started = threading.Barrier(routes.STAMP_WORKERS + 1)

    def busy():
        started.wait(timeout=5)
        release.wait(timeout=10)

    for _ in range(routes.STAMP_WORKERS):
        routes._stamp_pool.submit(busy)
    started.wait(timeout=5)
    return release


def test_thumbnails_are_not_held_up_by_stamping(deck):
    release = _occupy_workers()
    try:
        results = _burst([f"/api/academy/slide-image/{deck}/{n}/sm" for n in (1, 2, 3)])
        assert all(isinstance(r, httpx.Response) and r.status_code == 200 for r in results)
    finally:
        release.set()


def test_a_request_that_cannot_get_a_turn_is_told_to_retry(deck, monkeypatch):
    monkeypatch.setattr(routes, "STAMP_WAIT_S", 0.2)
    release = _occupy_workers()
    try:
        [r] = _burst([f"/api/academy/slide-image/{deck}/1/lg"])
        assert isinstance(r, httpx.Response) and r.status_code == 503
        assert r.headers.get("retry-after") == "2"
    finally:
        release.set()
    monkeypatch.setattr(routes, "STAMP_WAIT_S", 5.0)
    [ok] = _burst([f"/api/academy/slide-image/{deck}/1/lg"])
    assert ok.status_code == 200, "a free turn serves the slide again"
