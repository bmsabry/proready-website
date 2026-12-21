"""Regression tests for v3.2.15 audit fixes (L3-15-1..3, L3-15-6..9, L3-15-11, L5-15-1, L5-15-3, L5-15-10)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

import conftest  # noqa: F401
from app import access_log, learner_auth, paypal
from app import rate_limit as rl
from app import software_licensing as sl
from app.config import get_settings
from app.db import SessionLocal, engine
from app.main import app
from app.models import (
    Course,
    EmailLog,
    Enrollment,
    Learner,
    LoginToken,
    Order,
    Product,
    Registration,
    SoftwareActivation,
    SoftwareLicense,
    SoftwareProduct,
)
from app.routes import checkout as checkout_routes
from app.routes import software as software_routes
from app.routes import software_billing as sb
from app.routes import support as support_routes

ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_limits():
    sb.reset_rate_limits()
    rl.reset_all()
    yield
    sb.reset_rate_limits()
    rl.reset_all()


# -----------------------------------------------------------------------------
# L3-15-1: Support inbound webhook email_id validation + rate limit
# -----------------------------------------------------------------------------


def test_l3_15_1_inbound_email_id_validation_and_rate_limit(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "RESEND_API_KEY", "re_test_key")
    monkeypatch.setattr(s, "RESEND_INBOUND_WEBHOOK_SECRET", "", raising=False)

    requested_urls: list[str] = []

    class FakeResp:
        status_code = 200
        text = "{}"

        @staticmethod
        def json():
            return {"subject": "Test", "text": "Body"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            requested_urls.append(url)
            return FakeResp()

    monkeypatch.setattr(support_routes.httpx, "Client", FakeClient)

    for bad_id in ("", "short", "../etc/passwd", "a/b/c/d/e", "id?x=1&y=2", "bad id 123"):
        assert support_routes._fetch_received_email(bad_id) is None
    assert requested_urls == []

    valid_id = "b7c1e0f2-0000-4a00-9000-1234567890ab"
    res = support_routes._fetch_received_email(valid_id)
    assert res == {"subject": "Test", "text": "Body"}
    assert requested_urls == [f"https://api.resend.com/emails/receiving/{valid_id}"]

    payload = {
        "type": "email.received",
        "data": {
            "from": "Someone <someone@example.org>",
            "to": ["hello@not-our-domain.example"],
            "subject": "rl",
            "text": "ok",
        },
    }
    for _ in range(120):
        r = client.post("/api/webhooks/resend-inbound", json=payload)
        assert r.status_code == 200

    blocked = client.post("/api/webhooks/resend-inbound", json=payload)
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After") == "60"

    rl.reset_all()
    assert client.post("/api/webhooks/resend-inbound", json=payload).status_code == 200


# -----------------------------------------------------------------------------
# L3-15-2: PayPal order_id validation + amount/currency/status verification
# -----------------------------------------------------------------------------


def test_l3_15_2_paypal_order_id_and_capture_verification(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "PAYPAL_CLIENT_ID", "pp-id")
    monkeypatch.setattr(s, "PAYPAL_CLIENT_SECRET", "pp-sec")

    for bad_id in ("../evil", "PP/123", "PP?x=1", "bad order", ""):
        with pytest.raises(ValueError):
            paypal.capture_order(bad_id)
        with pytest.raises(ValueError):
            paypal.get_order(bad_id)

    called_paths: list[str] = []

    def fake_request(method, path, json_body=None):
        called_paths.append(path)
        return {"id": "ORDER_123-abc", "status": "COMPLETED"}

    monkeypatch.setattr(paypal, "_request", fake_request)
    assert paypal.capture_order("ORDER_123-abc")["status"] == "COMPLETED"
    assert paypal.get_order("ORDER_123-abc")["id"] == "ORDER_123-abc"
    assert called_paths == [
        "/v2/checkout/orders/ORDER_123-abc/capture",
        "/v2/checkout/orders/ORDER_123-abc",
    ]

    # Seed course, registration, and recorded product
    db = SessionLocal()
    try:
        if db.query(Course).filter(Course.code == "pp-3215-live").one_or_none() is None:
            db.add(
                Course(
                    code="pp-3215-live",
                    title="PP Live",
                    start_date=date(2027, 11, 1),
                    total_seats=10,
                    price_cents=100000,
                    currency="usd",
                    status="open",
                )
            )
        if db.get(Product, "pp-3215-rec") is None:
            db.add(
                Product(
                    code="pp-3215-rec",
                    title="PP Recorded",
                    price_cents=25000,
                    currency="usd",
                    status="live",
                )
            )
        db.commit()
    finally:
        db.close()

    reg_id = client.post(
        "/api/register",
        json={
            "full_name": "PP Tester",
            "email": "pp-3215-buyer@example.com",
            "job_title": "Eng",
            "company": "Co",
            "years_experience": "5",
            "location": "US",
            "course_code": "pp-3215-live",
        },
    ).json()["registration_id"]

    # Invalid order_id rejected by schema (422)
    r_bad_live = client.post(
        "/api/payments/live/paypal/capture",
        json={"registration_id": reg_id, "order_id": "../evil"},
    )
    assert r_bad_live.status_code == 422

    r_bad_rec = client.post(
        "/api/payments/recorded/paypal/capture",
        json={
            "product_code": "pp-3215-rec",
            "email": "pp-rec-3215@example.com",
            "order_id": "bad/id",
        },
    )
    assert r_bad_rec.status_code == 422

    def make_cap(custom_id: str, *, status: str = "COMPLETED", value: str = "1000.00", currency: str = "USD"):
        return {
            "id": "PP-TEST",
            "status": "COMPLETED",
            "purchase_units": [
                {
                    "payments": {
                        "captures": [
                            {
                                "id": "CAP-1",
                                "status": status,
                                "amount": {"currency_code": currency, "value": value},
                                "custom_id": custom_id,
                            }
                        ]
                    }
                }
            ],
        }

    bad_captures = [
        make_cap(f"livereg:{reg_id}", status="PENDING", value="1000.00", currency="USD"),
        make_cap(f"livereg:{reg_id}", status="COMPLETED", value="0.00", currency="USD"),
        make_cap(f"livereg:{reg_id}", status="COMPLETED", value="999.00", currency="USD"),
        make_cap(f"livereg:{reg_id}", status="COMPLETED", value="1000.00", currency="EUR"),
    ]
    for idx, cap in enumerate(bad_captures):
        monkeypatch.setattr(paypal, "capture_order", lambda _oid, c=cap: c)
        r = client.post(
            "/api/payments/live/paypal/capture",
            json={"registration_id": reg_id, "order_id": f"PP-LIVE-BAD-{idx}"},
        )
        assert r.status_code == 409

    bad_rec_captures = [
        make_cap("product:pp-3215-rec:pp-rec-3215@example.com", status="PENDING", value="250.00", currency="USD"),
        make_cap("product:pp-3215-rec:pp-rec-3215@example.com", status="COMPLETED", value="0.00", currency="USD"),
        make_cap("product:pp-3215-rec:pp-rec-3215@example.com", status="COMPLETED", value="200.00", currency="USD"),
        make_cap("product:pp-3215-rec:pp-rec-3215@example.com", status="COMPLETED", value="250.00", currency="EUR"),
    ]
    for idx, cap in enumerate(bad_rec_captures):
        monkeypatch.setattr(paypal, "capture_order", lambda _oid, c=cap: c)
        r = client.post(
            "/api/payments/recorded/paypal/capture",
            json={
                "product_code": "pp-3215-rec",
                "email": "pp-rec-3215@example.com",
                "order_id": f"PP-REC-BAD-{idx}",
            },
        )
        assert r.status_code == 409

    db = SessionLocal()
    try:
        assert db.get(Registration, reg_id).status == "pending"
        assert db.query(Order).filter(Order.email == "pp-rec-3215@example.com").count() == 0
    finally:
        db.close()


# -----------------------------------------------------------------------------
# L3-15-3: SoftwareLicense last_stripe_event_created & out-of-order guard
# -----------------------------------------------------------------------------


def test_l3_15_3_subscription_updated_event_created_and_period_guards(client):
    cols = {c["name"] for c in inspect(engine).get_columns("software_licenses")}
    assert "last_stripe_event_created" in cols

    r_comp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "order-3215@shop.com",
        },
    )
    assert r_comp.status_code == 201
    lic_id = r_comp.json()["id"]

    now = datetime.now(timezone.utc)
    t_future = int((now + timedelta(days=45)).timestamp())
    t_older = int((now + timedelta(days=10)).timestamp())

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_order_3215"
        lic.current_period_end = datetime.fromtimestamp(float(t_future), tz=timezone.utc)
        lic.last_stripe_event_created = 2000
        db.commit()

        # 1. Stale event_created < last_stripe_event_created is ignored completely
        assert sl.handle_software_stripe_event(
            db,
            "customer.subscription.updated",
            {
                "id": "sub_order_3215",
                "status": "past_due",
                "current_period_end": t_older,
            },
            event_id="evt_sub_stale_created_3215",
            event_created=1500,
        )
        db.refresh(lic)
        assert lic.status == "active"
        assert int(sl._ensure_utc(lic.current_period_end).timestamp()) == t_future
        assert lic.last_stripe_event_created == 2000

        # 2. Newer event_created but older period_end while active does not roll back period or downgrade to past_due
        assert sl.handle_software_stripe_event(
            db,
            "customer.subscription.updated",
            {
                "id": "sub_order_3215",
                "status": "past_due",
                "current_period_end": t_older,
            },
            event_id="evt_sub_stale_period_3215",
            event_created=2100,
        )
        db.refresh(lic)
        assert lic.status == "active"
        assert int(sl._ensure_utc(lic.current_period_end).timestamp()) == t_future
        assert lic.last_stripe_event_created == 2100

        # 3. Newer invoice.paid advances last_stripe_event_created
        t_newer = int((now + timedelta(days=75)).timestamp())
        assert sl.handle_software_stripe_event(
            db,
            "invoice.paid",
            {
                "id": "in_order_3215",
                "subscription": "sub_order_3215",
                "lines": {"data": [{"period": {"end": t_newer}}]},
            },
            event_id="evt_inv_newer_3215",
            event_created=2500,
        )
        db.refresh(lic)
        assert lic.last_stripe_event_created == 2500
        assert int(sl._ensure_utc(lic.current_period_end).timestamp()) == t_newer
    finally:
        db.close()


# -----------------------------------------------------------------------------
# L3-15-6: Perpetual build_epoch check enforced in refresh_license
# -----------------------------------------------------------------------------


def test_l3_15_6_perpetual_refresh_enforces_build_epoch_cutoff(client):
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "perpetual",
            "email": "perp-refresh-3215@shop.com",
        },
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None and lic.updates_until is not None
        updates_epoch = int(sl._ensure_utc(lic.updates_until).timestamp())
    finally:
        db.close()

    r_act = client.post(
        "/api/software/license/activate",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-perp-ref-1",
            "app_version": "3.2.15",
            "build_epoch": updates_epoch - 60,
        },
    )
    assert r_act.status_code == 200

    # Refresh with build_epoch past updates_until -> 403, app_version unchanged
    r_bad_ref = client.post(
        "/api/software/license/refresh",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-perp-ref-1",
            "app_version": "9.9.9",
            "build_epoch": updates_epoch + 86400,
        },
    )
    assert r_bad_ref.status_code == 403
    assert "updates cutoff" in r_bad_ref.json()["detail"].lower()

    db = SessionLocal()
    try:
        seat = (
            db.query(SoftwareActivation)
            .filter(
                SoftwareActivation.license_id == lic_id,
                SoftwareActivation.machine_id == "mach-perp-ref-1",
            )
            .one()
        )
        assert seat.app_version == "3.2.15"
    finally:
        db.close()

    # Refresh within updates_until or with build_epoch=0 succeeds
    r_ok_ref = client.post(
        "/api/software/license/refresh",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-perp-ref-1",
            "build_epoch": updates_epoch - 10,
        },
    )
    assert r_ok_ref.status_code == 200
    assert r_ok_ref.json()["entitled"] is True


# -----------------------------------------------------------------------------
# L3-15-7: Billing portal via license_key emails link instead of returning URL
# -----------------------------------------------------------------------------


def test_l3_15_7_billing_portal_license_key_emails_without_leaking_url(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "STRIPE_SECRET_KEY", "sk_test_bp_3215")

    class FakeStripe:
        class billing_portal:
            class Session:
                @staticmethod
                def create(**kwargs):
                    return SimpleNamespace(url="https://billing.stripe.com/p/secret_portal_3215")

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: FakeStripe)

    r_comp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "bp-owner-3215@shop.com",
        },
    )
    assert r_comp.status_code == 201
    lic_id = r_comp.json()["id"]
    lic_key = r_comp.json()["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_customer_id = "cus_bp_3215"
        db.commit()
    finally:
        db.close()

    resp = client.post("/api/software/billing-portal", json={"license_key": lic_key})
    assert resp.status_code == 200
    body = resp.json()
    assert body["url"] is None
    assert body["sent"] is True
    assert "email" in body["message"].lower()

    db = SessionLocal()
    try:
        mail = (
            db.query(EmailLog)
            .filter(
                EmailLog.recipient == "bp-owner-3215@shop.com",
                EmailLog.template == "software_billing_portal",
            )
            .all()
        )
        assert len(mail) == 1
    finally:
        db.close()


# -----------------------------------------------------------------------------
# L3-15-8: Atomic consume_login_token
# -----------------------------------------------------------------------------


def test_l3_15_8_atomic_consume_login_token(client):
    db = SessionLocal()
    try:
        learner = Learner(email="atomic-3215@example.com", full_name="Atomic User", status="active")
        blocked = Learner(email="blocked-3215@example.com", full_name="Blocked User", status="blocked")
        db.add_all([learner, blocked])
        db.commit()
        db.refresh(learner)
        db.refresh(blocked)

        raw_valid = learner_auth.issue_login_token(db, learner, next_path="/learn")
        first = learner_auth.consume_login_token(db, raw_valid)
        assert first is not None and first[0].id == learner.id
        # Replay fails
        assert learner_auth.consume_login_token(db, raw_valid) is None

        # Expired token fails
        raw_exp = learner_auth.issue_login_token(db, learner, ttl_seconds=60)
        tok_row = (
            db.query(LoginToken)
            .filter(LoginToken.token_hash == learner_auth.hash_login_token(raw_exp))
            .one()
        )
        tok_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        db.commit()
        assert learner_auth.consume_login_token(db, raw_exp) is None

        # Blocked learner fails without updating last_login_at
        raw_blk = learner_auth.issue_login_token(db, blocked)
        assert learner_auth.consume_login_token(db, raw_blk) is None
        db.refresh(blocked)
        assert blocked.last_login_at is None
    finally:
        db.close()


# -----------------------------------------------------------------------------
# L3-15-9: Expanded no-store prefixes/auth checks & access_log redaction
# -----------------------------------------------------------------------------


def test_l3_15_9_no_store_and_access_log_redaction(client):
    # Public unauthenticated catalog & software plans remain cacheable
    assert "no-store" not in (client.get("/api/academy/catalog").headers.get("cache-control") or "").lower()
    assert "no-store" not in (client.get("/api/software/plans").headers.get("cache-control") or "").lower()
    assert "no-store" not in (client.get("/api/academy/verify/PRE-INVALID").headers.get("cache-control") or "").lower()

    # Authenticated requests to public paths get no-store
    auth_catalog = client.get("/api/academy/catalog", headers=ADMIN)
    assert "no-store" in (auth_catalog.headers.get("cache-control") or "").lower()
    assert auth_catalog.headers.get("pragma") == "no-cache"

    # Expanded prefixes get no-store even unauthenticated
    for path in (
        "/learning/me",
        "/api/academy/checkout/cs_test_123",
        "/api/academy/offer/secret-offer-tok",
        "/api/academy/my-courses",
        "/api/academy/course/some-course",
        "/api/academy/certification/some-course",
        "/api/academy/advanced/some-course",
        "/api/consult/free/secret-invite-tok",
    ):
        resp = client.get(path)
        assert "no-store" in (resp.headers.get("cache-control") or "").lower(), path
        assert resp.headers.get("pragma") == "no-cache", path

    # Access log path redaction
    for prefix in (
        "/api/software/checkout/",
        "/api/academy/checkout/",
        "/api/academy/offer/",
        "/api/consult/free/",
        "/api/academy/asset-key/",
    ):
        line = f'127.0.0.1 - "GET {prefix}super_secret_token_99?x=1 HTTP/1.1" 200'
        redacted = access_log.redact(line)
        assert "super_secret_token_99" not in redacted
        assert f"{prefix}(hidden)?x=1" in redacted


# -----------------------------------------------------------------------------
# L5-15-1, L3-15-11, L5-15-3, L5-15-10: Version 3.2.15, Native Kit, headers & CI
# -----------------------------------------------------------------------------


def test_l5_15_1_and_l3_15_11_native_kit_headers_and_version_3215(monkeypatch):
    db = SessionLocal()
    try:
        rows = {
            r.slug: r
            for r in db.query(SoftwareProduct)
            .filter(
                SoftwareProduct.slug.in_(
                    ["pro3dworks", "pro3dworks-installer", "pro3dworks-native-kit"]
                )
            )
            .all()
        }
        assert set(rows) == {"pro3dworks", "pro3dworks-installer", "pro3dworks-native-kit"}
        assert rows["pro3dworks"].latest_version == _published_pro3dworks_version()
        assert rows["pro3dworks-installer"].latest_version == _published_pro3dworks_version()
        assert rows["pro3dworks-native-kit"].latest_version == _published_pro3dworks_version()
        assert rows["pro3dworks-native-kit"].asset_path == "/downloads/Pro3DWorks-Windows-Native-Kit.zip"
    finally:
        db.close()

    # _live_version maps pro3dworks-native-kit to pro3dworks-version.json
    import httpx

    seen_urls: list[str] = []
    software_routes._live_version_cache.clear()
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, timeout=4.0: (
            seen_urls.append(url)
            or SimpleNamespace(status_code=200, json=lambda: {"latest": "3.2.15"})
        ),
    )
    assert software_routes._live_version("pro3dworks-native-kit", "3.2.15") == "3.2.15"
    assert seen_urls == ["https://www.proreadyengineer.com/pro3dworks-version.json"]

    headers_txt = (REPO_ROOT / "public" / "_headers").read_text(encoding="utf-8")
    assert "X-Content-Type-Options: nosniff" in headers_txt
    assert "Referrer-Policy: strict-origin-when-cross-origin" in headers_txt
    assert "/downloads/Pro3DWorks-Windows-Native-Kit.zip" in headers_txt

    dl_js = (REPO_ROOT / "functions" / "download" / "[[slug]].js").read_text(encoding="utf-8")
    assert f"PRO3DWORKS_VERSION = '{_published_pro3dworks_version()}'" in dl_js
    assert "Referrer-Policy" in dl_js and "X-Content-Type-Options" in dl_js

    verify_js = (REPO_ROOT / "functions" / "verify" / "[code].js").read_text(encoding="utf-8")
    assert "${SITE}/verify/${encodeURIComponent(code)}" in verify_js
    assert "Referrer-Policy" in verify_js and "X-Content-Type-Options" in verify_js

    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert '"functions/**"' in ci_yml and '"public/**"' in ci_yml

    manifest = json.loads((REPO_ROOT / "public" / "pro3dworks-version.json").read_text(encoding="utf-8"))
    assert manifest["latest"] == manifest["version"] == manifest["latestVersion"]
    highlights = json.loads((REPO_ROOT / "src" / "data" / "pro3dworks-highlights.json").read_text(encoding="utf-8"))
    assert manifest["released"] == highlights["released"]

    products_ts = (REPO_ROOT / "src" / "data" / "products.ts").read_text(encoding="utf-8")
    assert f"version: '{manifest['version']}'" in products_ts


def _published_pro3dworks_version() -> str:
    """The Pro3DWorks version the website publishes (public/pro3dworks-version.json)."""
    manifest = Path(__file__).resolve().parents[2] / "public" / "pro3dworks-version.json"
    return json.loads(manifest.read_text(encoding="utf-8"))["version"]
