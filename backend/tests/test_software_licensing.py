"""Desktop software licensing, 15-day trial & Stripe subscription tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest  # noqa: E402

import conftest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import SoftwareActivation, SoftwareLicense, SoftwareTrial  # noqa: E402
from app.routes import checkout as checkout_routes  # noqa: E402
from app.routes.software_billing import reset_rate_limits  # noqa: E402
from app.software_licensing import mask_license_key, verify_envelope  # noqa: E402

ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}


@pytest.fixture(autouse=True)
def _clean_software_rate_limits():
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def test_plans_catalog_and_ed25519_public_key(client):
    r = client.get("/api/software/plans?product=pro3dworks")
    assert r.status_code == 200
    body = r.json()
    assert body["product"] == "pro3dworks"
    assert body["trial_days"] == 15
    assert len(body["public_key_b64"]) == 44  # 32-byte base64
    codes = {p["code"]: p for p in body["plans"]}
    assert codes["pro_monthly"]["amount_cents"] == 2900
    assert codes["pro_yearly"]["amount_cents"] == 24900
    assert codes["shop_monthly"]["amount_cents"] == 14900
    assert codes["shop_yearly"]["amount_cents"] == 139000
    assert codes["perpetual"]["amount_cents"] == 59900
    assert codes["perpetual"]["interval"] is None


def test_trial_15_day_lifecycle_and_single_trial_enforcement(client):
    c = client
    if True:
        # 1. Start fresh 15-day trial
        r = c.post(
            "/api/software/trial/start",
            json={
                "product": "pro3dworks",
                "email": "machinist1@shop.com",
                "full_name": "Alex Machinist",
                "machine_id": "mach-aaa-11111111",
                "machine_name": "OMAX-PC-01",
                "app_version": "3.0.0",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["status"] == "started"
        assert data["days_remaining"] == 15
        claims = verify_envelope(data["token"])
        assert claims is not None
        assert claims["kind"] == "trial"
        assert claims["machine_id"] == "mach-aaa-11111111"
        assert claims["exp"] - claims["iat"] >= 14 * 86400

        # Tampered token must fail signature verification
        parts = data["token"].split(".")
        bad = f"{parts[0]}.{parts[1]}.{'A' * len(parts[2])}"
        assert verify_envelope(bad) is None

        # 2. Same email + same machine while active -> idempotent resume
        r2 = c.post(
            "/api/software/trial/start",
            json={
                "product": "pro3dworks",
                "email": "machinist1@shop.com",
                "machine_id": "mach-aaa-11111111",
            },
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "resumed"

        # 3. Different email on same machine -> blocked (409)
        r3 = c.post(
            "/api/software/trial/start",
            json={
                "product": "pro3dworks",
                "email": "other@shop.com",
                "machine_id": "mach-aaa-11111111",
            },
        )
        assert r3.status_code == 409

        # 4. Same email on different machine -> blocked (409)
        r4 = c.post(
            "/api/software/trial/start",
            json={
                "product": "pro3dworks",
                "email": "machinist1@shop.com",
                "machine_id": "mach-bbb-22222222",
            },
        )
        assert r4.status_code == 409

        # 5. Once expired -> same machine + email refused (409)
        db = SessionLocal()
        try:
            row = db.query(SoftwareTrial).filter(SoftwareTrial.email == "machinist1@shop.com").one()
            row.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
            db.commit()
        finally:
            db.close()

        r5 = c.post(
            "/api/software/trial/start",
            json={
                "product": "pro3dworks",
                "email": "machinist1@shop.com",
                "machine_id": "mach-aaa-11111111",
            },
        )
        assert r5.status_code == 409


def test_stripe_checkout_webhook_activation_renewal_and_portal(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_software")

    created_sessions = []

    class FakeStripe:
        class checkout:
            class Session:
                @staticmethod
                def create(**kwargs):
                    created_sessions.append(kwargs)
                    return SimpleNamespace(
                        id="cs_sw_pro_yearly_1",
                        url="https://checkout.stripe.com/pay/cs_sw_pro_yearly_1",
                    )

        class billing_portal:
            class Session:
                @staticmethod
                def create(**kwargs):
                    return SimpleNamespace(url="https://billing.stripe.com/p/session_test_1")

        class Subscription:
            @staticmethod
            def retrieve(sub_id, **kwargs):
                return {
                    "id": sub_id,
                    "current_period_end": int((datetime.now(timezone.utc) + timedelta(days=365)).timestamp()),
                }

        class Webhook:
            @staticmethod
            def construct_event(payload, sig, secret):
                raise AssertionError("overridden per call")

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: FakeStripe)

    c = client
    if True:
        # 1. Create Checkout Session for Pro Yearly + Perpetual
        r = c.post(
            "/api/software/checkout",
            json={
                "product": "pro3dworks",
                "plan": "pro_yearly",
                "email": "buyer@waterjet.io",
                "machine_id": "mach-waterjet-01",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["session_id"] == "cs_sw_pro_yearly_1"
        assert created_sessions[-1]["mode"] == "subscription"
        assert created_sessions[-1]["line_items"][0]["price_data"]["unit_amount"] == 24900
        assert created_sessions[-1]["line_items"][0]["price_data"]["recurring"] == {"interval": "year"}

        r_perp = c.post(
            "/api/software/checkout",
            json={"product": "pro3dworks", "plan": "perpetual", "email": "own@shop.io"},
        )
        assert r_perp.status_code == 200
        assert created_sessions[-1]["mode"] == "payment"
        assert created_sessions[-1]["customer_creation"] == "always"
        assert created_sessions[-1]["line_items"][0]["price_data"]["unit_amount"] == 59900

        # 2. Checkout poll starts pending before webhook fires
        r_poll = c.get("/api/software/checkout/cs_sw_pro_yearly_1")
        assert r_poll.status_code == 200
        assert r_poll.json()["status"] == "pending"
        assert r_poll.json()["paid"] is False

        # 3. Fire checkout.session.completed on existing /api/academy/webhook/stripe
        event_completed = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_sw_pro_yearly_1",
                    "payment_status": "paid",
                    "amount_total": 24900,
                    "currency": "usd",
                    "customer": "cus_sw_1",
                    "subscription": "sub_sw_1",
                    "payment_intent": "pi_sw_1",
                    "customer_details": {"email": "buyer@waterjet.io", "name": "Waterjet Owner"},
                    "metadata": {
                        "kind": "software_license",
                        "product": "pro3dworks",
                        "plan": "pro_yearly",
                        "machine_id": "mach-waterjet-01",
                        "machine_name": "CAM-DESK",
                    },
                }
            },
        }
        monkeypatch.setattr(FakeStripe.Webhook, "construct_event", lambda p, s, sec: event_completed)
        wh = c.post("/api/academy/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
        assert wh.status_code == 200

        # Replay must be idempotent (only 1 license created)
        wh2 = c.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
        assert wh2.status_code == 200
        db = SessionLocal()
        try:
            lics = db.query(SoftwareLicense).filter(SoftwareLicense.stripe_checkout_session_id == "cs_sw_pro_yearly_1").all()
            assert len(lics) == 1
            lic_key = lics[0].license_key
        finally:
            db.close()

        # 4. Checkout poll now returns license key
        r_poll2 = c.get("/api/software/checkout/cs_sw_pro_yearly_1")
        assert r_poll2.json()["status"] == "active"
        assert r_poll2.json()["paid"] is True
        assert r_poll2.json()["license_key"] == lic_key

        # 5. Pre-activated PC refreshes/activates, plus up to 3 seats total, 4th blocked
        for idx, mid in enumerate(["mach-waterjet-01", "mach-waterjet-02", "mach-waterjet-03"], start=1):
            ra = c.post(
                "/api/software/license/activate",
                json={"product": "pro3dworks", "license_key": lic_key, "machine_id": mid},
            )
            assert ra.status_code == 200, ra.text
            assert ra.json()["seats_used"] == idx
            claims = verify_envelope(ra.json()["token"])
            assert claims["kind"] == "license"
            assert claims["license_key"] == lic_key
            assert claims["recheck_after"] == claims["iat"] + 30 * 86400
            assert claims["grace_until"] == claims["recheck_after"] + 7 * 86400

        ra4 = c.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-04"},
        )
        assert ra4.status_code == 409

        # Deactivating one machine opens seat for 4th PC
        rd = c.post(
            "/api/software/license/deactivate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-02"},
        )
        assert rd.status_code == 200 and rd.json()["released"] is True

        ra4_ok = c.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-04"},
        )
        assert ra4_ok.status_code == 200

        # Deactivated PC refresh shows seat_deactivated with signed token
        ref_old = c.post(
            "/api/software/license/refresh",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-02"},
        )
        assert ref_old.status_code == 200
        assert ref_old.json()["entitled"] is False
        assert ref_old.json()["status"] == "seat_deactivated"
        old_claims = verify_envelope(ref_old.json()["token"])
        assert old_claims is not None
        assert old_claims["status"] == "seat_deactivated"

        # 6. Billing portal via license key and email both send portal link via email without leaking URL
        bp_key = c.post("/api/software/billing-portal", json={"license_key": lic_key})
        assert bp_key.status_code == 200
        assert bp_key.json()["sent"] is True
        assert bp_key.json()["url"] is None

        bp_email = c.post("/api/software/billing-portal", json={"email": "unknown@example.com"})
        assert bp_email.status_code == 200
        assert bp_email.json()["sent"] is True
        assert bp_email.json()["url"] is None

        # 7. Payment failure -> past_due; invoice.paid -> active; subscription.deleted -> canceled
        monkeypatch.setattr(
            FakeStripe.Webhook,
            "construct_event",
            lambda p, s, sec: {"type": "invoice.payment_failed", "data": {"object": {"subscription": "sub_sw_1"}}},
        )
        assert c.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200
        ref_pd = c.post(
            "/api/software/license/refresh",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-01"},
        )
        assert ref_pd.json()["status"] == "past_due"

        future_end = int((datetime.now(timezone.utc) + timedelta(days=400)).timestamp())
        monkeypatch.setattr(
            FakeStripe.Webhook,
            "construct_event",
            lambda p, s, sec: {
                "type": "invoice.paid",
                "data": {"object": {"subscription": "sub_sw_1", "payment_intent": "pi_sw_2", "lines": {"data": [{"period": {"end": future_end}}]}}},
            },
        )
        assert c.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200

        # Also verify Stripe 2025-03-31.basil / 2026-02-25.clover invoice shape (no top-level subscription)
        monkeypatch.setattr(
            FakeStripe.Webhook,
            "construct_event",
            lambda p, s, sec: {
                "type": "invoice.payment_failed",
                "data": {
                    "object": {
                        "parent": {
                            "type": "subscription_details",
                            "subscription_details": {"subscription": "sub_sw_1"},
                        }
                    }
                },
            },
        )
        assert c.post("/api/academy/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200
        assert (
            c.post(
                "/api/software/license/refresh",
                json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-01"},
            ).json()["status"]
            == "past_due"
        )

        monkeypatch.setattr(
            FakeStripe.Webhook,
            "construct_event",
            lambda p, s, sec: {
                "type": "invoice.paid",
                "data": {
                    "object": {
                        "parent": {
                            "type": "subscription_details",
                            "subscription_details": {"subscription": "sub_sw_1"},
                        },
                        "payments": {"data": [{"payment": {"payment_intent": "pi_sw_clover_3"}}]},
                        "lines": {"data": [{"period": {"end": future_end}}]},
                    }
                },
            },
        )
        assert c.post("/api/academy/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200
        ref_clover_ok = c.post(
            "/api/software/license/refresh",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-01"},
        )
        assert ref_clover_ok.json()["status"] == "active"
        db = SessionLocal()
        try:
            assert (
                db.query(SoftwareLicense).filter(SoftwareLicense.license_key == lic_key).one().stripe_payment_intent_id
                == "pi_sw_clover_3"
            )
        finally:
            db.close()

        monkeypatch.setattr(
            FakeStripe.Webhook,
            "construct_event",
            lambda p, s, sec: {"type": "customer.subscription.deleted", "data": {"object": {"id": "sub_sw_1"}}},
        )
        assert c.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200

        # Expire period_end and verify refresh reports entitled=False
        db = SessionLocal()
        try:
            row = db.query(SoftwareLicense).filter(SoftwareLicense.license_key == lic_key).one()
            row.current_period_end = datetime.now(timezone.utc) - timedelta(days=1)
            db.commit()
        finally:
            db.close()

        ref_dead = c.post(
            "/api/software/license/refresh",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-waterjet-01"},
        )
        assert ref_dead.json()["status"] == "canceled"
        assert ref_dead.json()["entitled"] is False
        dead_claims = verify_envelope(ref_dead.json()["token"])
        assert dead_claims is not None
        assert dead_claims["status"] == "canceled"


def test_admin_comp_perpetual_offline_file_and_revoke(client):
    c = client
    if True:
        r = c.post(
            "/api/admin/software/licenses/comp",
            headers=ADMIN,
            json={
                "product": "pro3dworks",
                "plan": "perpetual",
                "email": "itar-lab@defense.org",
                "full_name": "ITAR Lab",
                "max_seats": 5,
                "allow_offline_file": True,
                "allow_wildcard": True,
                "notes": "Air-gapped workstation test",
            },
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["plan"] == "perpetual"
        claims = verify_envelope(body["offline_token"])
        assert claims is not None
        assert claims["exp"] is None
        assert claims["machine_id"] == "*"
        assert claims["max_seats"] == 5

        lic_id = body["id"]
        listed = c.get("/api/admin/software/licenses", headers=ADMIN).json()
        assert any(row["id"] == lic_id for row in listed)

        trials = c.get("/api/admin/software/trials", headers=ADMIN).json()
        assert isinstance(trials, list)

        rev = c.post(f"/api/admin/software/licenses/{lic_id}/revoke", headers=ADMIN, json={"reason": "test"})
        assert rev.status_code == 200
        assert rev.json()["license"]["status"] == "revoked"

        off = c.get(f"/api/admin/software/licenses/{lic_id}/offline-token", headers=ADMIN)
        assert off.status_code == 409


def test_admin_update_license_lifetime_owner_key(client):
    """PATCH sets seats, removes the updates cutoff and raises the major version; a build
    released long after the original cutoff then activates, and the token says so."""
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "perpetual", "email": "owner-key@shop.com"},
    )
    assert r.status_code == 201, r.text
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    assert client.patch(
        f"/api/admin/software/licenses/{lic_id}", json={"lifetime_updates": True}
    ).status_code in (401, 403)
    assert client.patch(
        "/api/admin/software/licenses/999999", headers=ADMIN, json={"max_seats": 4}
    ).status_code == 404
    assert client.patch(
        f"/api/admin/software/licenses/{lic_id}", headers=ADMIN, json={"max_seats": 0}
    ).status_code == 422

    u = client.patch(
        f"/api/admin/software/licenses/{lic_id}",
        headers=ADMIN,
        json={"max_seats": 25, "lifetime_updates": True, "valid_major_version": 99, "note": "owner"},
    )
    assert u.status_code == 200, u.text
    summary = u.json()["license"]
    assert summary["max_seats"] == 25
    assert summary["updates_until"] is None
    assert summary["valid_major_version"] == 99
    assert summary["status"] == "active"

    far_future_build = int(datetime(2040, 1, 1, tzinfo=timezone.utc).timestamp())
    act = client.post(
        "/api/software/license/activate",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-owner-lifetime-1",
            "build_epoch": far_future_build,
        },
    )
    assert act.status_code == 200, act.text
    claims = verify_envelope(act.json()["token"])
    assert claims is not None
    assert claims["updates_until"] is None
    assert claims["valid_major"] == 99
    assert claims["max_seats"] == 25

    # Leaving fields out changes nothing.
    again = client.patch(f"/api/admin/software/licenses/{lic_id}", headers=ADMIN, json={})
    assert again.status_code == 200
    assert again.json()["license"]["max_seats"] == 25
    assert again.json()["license"]["updates_until"] is None


def test_software_email_templates_render_cleanly():
    from app import emailer as E

    samples = [
        E.software_trial_welcome_html(
            full_name="Sam <Shop>",
            product_name="Pro3DWorks",
            expires_at=datetime(2026, 12, 9, tzinfo=timezone.utc),
            machine_name="SHOP-PC",
            buy_url="https://proreadyengineer.com/products/pro3dworks#pricing",
            download_url="https://proreadyengineer.com/download/pro3dworks-installer",
        ),
        E.software_license_delivered_html(
            full_name="Sam <Shop>",
            product_name="Pro3DWorks",
            plan_label="Pro Individual (Yearly)",
            license_key="P3DW-2345-6789-ABCD-EFGH",
            max_seats=3,
            download_url="https://proreadyengineer.com/download/pro3dworks-installer",
            portal_url="https://proreadyengineer.com/products/pro3dworks#manage-license",
            current_period_end=datetime(2027, 11, 24, tzinfo=timezone.utc),
        ),
        E.software_payment_failed_html(
            full_name="Sam",
            product_name="Pro3DWorks",
            plan_label="Pro Monthly",
            license_key="P3DW-2345-6789-ABCD-EFGH",
            portal_url="https://proreadyengineer.com/products/pro3dworks#manage-license",
        ),
        E.software_billing_portal_html(
            product_name="Pro3DWorks",
            license_key="P3DW-2345-6789-ABCD-EFGH",
            plan_label="Pro Monthly",
            portal_url="https://billing.stripe.com/session/123",
        ),
        E.software_admin_sale_html(
            product_name="Pro3DWorks",
            plan_label="Pro Yearly",
            license_key="P3DW-2345-6789-ABCD-EFGH",
            buyer_email="sam@shop.com",
            amount_display="$249.00 USD",
        ),
    ]
    for html in samples:
        assert "linear-gradient" not in html
        assert "color:" in html
        assert "<script" not in html
        assert "<Shop>" not in html
        text = E.html_to_text(html)
        assert len(text) > 60


def test_revoked_license_refresh_without_seat_and_checkout_status_redaction(client):
    """P5-01 & P5-13: revoked license reports status='revoked' even with no seat,
    and checkout status hides license_key when not active/past_due."""
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_yearly",
            "email": "revoked-no-seat@shop.com",
        },
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_checkout_session_id = "cs_revoked_check_1"
        db.commit()
    finally:
        db.close()

    # Before revocation, checkout status reveals license_key
    st_active = client.get("/api/software/checkout/cs_revoked_check_1")
    assert st_active.status_code == 200
    assert st_active.json()["paid"] is True
    assert st_active.json()["license_key"] == lic_key

    # Revoke without any SoftwareActivation seats attached
    rev = client.post(
        f"/api/admin/software/licenses/{lic_id}/revoke",
        headers=ADMIN,
        json={"reason": "chargeback"},
    )
    assert rev.status_code == 200

    # P5-01: refresh_license returns status='revoked' (not 'seat_deactivated')
    # with a signed P3DW1 token carrying status='revoked'
    ref = client.post(
        "/api/software/license/refresh",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-never-activated-1",
        },
    )
    assert ref.status_code == 200
    body = ref.json()
    assert body["ok"] is True
    assert body["entitled"] is False
    assert body["status"] == "revoked"
    rev_claims = verify_envelope(body["token"])
    assert rev_claims is not None
    assert rev_claims["status"] == "revoked"
    assert rev_claims["license_key"] == lic_key

    # P5-13: checkout status omits license_key when revoked
    st_rev = client.get("/api/software/checkout/cs_revoked_check_1")
    assert st_rev.status_code == 200
    assert st_rev.json()["paid"] is False
    assert st_rev.json()["status"] == "revoked"
    assert st_rev.json()["license_key"] is None


def test_revoked_license_never_resurrected_by_stripe_webhooks(client, monkeypatch):
    """P5-03: invoice.paid and customer.subscription.updated ignore revoked licenses."""
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_software")

    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "no-resurrect@shop.com",
        },
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_revoked_guard_1"
        lic.status = "revoked"
        db.commit()
    finally:
        db.close()

    events = [
        {
            "type": "invoice.paid",
            "data": {
                "object": {
                    "subscription": "sub_revoked_guard_1",
                    "payment_intent": "pi_late_1",
                }
            },
        },
        {
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_revoked_guard_1",
                    "status": "active",
                }
            },
        },
    ]

    class HookStripe:
        class Webhook:
            current_event: dict = {}

            @staticmethod
            def construct_event(payload, sig, secret):
                return HookStripe.Webhook.current_event

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: HookStripe)

    for evt in events:
        HookStripe.Webhook.current_event = evt
        resp = client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
        assert resp.status_code == 200
        assert resp.json()["handled"] is True

    db = SessionLocal()
    try:
        lic = db.query(SoftwareLicense).filter(SoftwareLicense.license_key == lic_key).one()
        assert lic.status == "revoked"
    finally:
        db.close()


def test_duplicate_seat_deactivation_and_partial_unique_index(client):
    """P5-04: duplicate legacy seats deactivate cleanly without MultipleResultsFound,
    and active (license_id, machine_id) partial unique index allows reactivation after release."""
    from sqlalchemy import create_engine
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session as SASession
    from app.models import Base
    from app.routes.software_billing import LicenseDeactivateIn, deactivate_license
    from app.software_licensing import activate_machine_seat

    # 1. Verify partial unique index & reactivation after deactivation on main DB
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "seat-uniq@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    assert (
        client.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-uniq-001"},
        ).status_code
        == 200
    )

    db = SessionLocal()
    try:
        with pytest.raises(IntegrityError):
            db.add(SoftwareActivation(license_id=lic_id, machine_id="mach-uniq-001"))
            db.commit()
        db.rollback()
    finally:
        db.close()

    assert (
        client.post(
            "/api/software/license/deactivate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-uniq-001"},
        ).json()["released"]
        is True
    )
    # Re-activating the same machine after deactivation succeeds under partial unique index
    assert (
        client.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-uniq-001"},
        ).status_code
        == 200
    )

    # 2. Verify deactivate_license handles pre-existing duplicate active rows without MultipleResultsFound
    mem_engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(mem_engine)
    with mem_engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_software_activations_active_lic_machine")

    with SASession(mem_engine) as mem_db:
        lic = SoftwareLicense(
            product="pro3dworks",
            license_key="P3DW-DUP1-DUP2-DUP3-DUP4",
            plan="pro_yearly",
            status="active",
            email="dup@shop.com",
            max_seats=3,
        )
        mem_db.add(lic)
        mem_db.commit()
        mem_db.refresh(lic)

        mem_db.add(SoftwareActivation(license_id=lic.id, machine_id="mach-dup-001"))
        mem_db.add(SoftwareActivation(license_id=lic.id, machine_id="mach-dup-001"))
        mem_db.commit()

        res1 = deactivate_license(
            LicenseDeactivateIn(
                product="pro3dworks",
                license_key=lic.license_key,
                machine_id="mach-dup-001",
            ),
            db=mem_db,
        )
        assert res1 == {"ok": True, "released": True}
        remaining_active = (
            mem_db.query(SoftwareActivation)
            .filter(
                SoftwareActivation.license_id == lic.id,
                SoftwareActivation.machine_id == "mach-dup-001",
                SoftwareActivation.deactivated_at.is_(None),
            )
            .all()
        )
        assert remaining_active == []

        res2 = deactivate_license(
            LicenseDeactivateIn(
                product="pro3dworks",
                license_key=lic.license_key,
                machine_id="mach-dup-001",
            ),
            db=mem_db,
        )
        assert res2 == {"ok": True, "released": False}

    # 3. Verify activate_machine_seat recovers idempotently if commit raises IntegrityError
    db = SessionLocal()
    try:
        lic_obj = db.get(SoftwareLicense, lic_id)
        assert lic_obj is not None
        ok, reason, used = activate_machine_seat(
            db, lic_obj, machine_id="mach-uniq-001", machine_name="WORKSTATION"
        )
        assert ok is True and reason == "reused" and used == 1
    finally:
        db.close()


def test_refresh_signed_status_tokens_for_expired_and_canceled_before_seat_check(client):
    """Unentitled licenses return signed P3DW1 status tokens even when no seat exists."""
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "expired-noseat@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.current_period_end = datetime.now(timezone.utc) - timedelta(days=30)
        db.commit()
    finally:
        db.close()

    # Active past period_end + grace without a seat -> status='expired' + signed token
    ref_exp = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-offline-import-1"},
    )
    assert ref_exp.status_code == 200
    b_exp = ref_exp.json()
    assert b_exp["entitled"] is False
    assert b_exp["status"] == "expired"
    claims_exp = verify_envelope(b_exp["token"])
    assert claims_exp is not None
    assert claims_exp["status"] == "expired"

    # Canceled past period_end without a seat -> status='canceled' + signed token
    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.status = "canceled"
        db.commit()
    finally:
        db.close()

    ref_can = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-offline-import-1"},
    )
    assert ref_can.status_code == 200
    b_can = ref_can.json()
    assert b_can["entitled"] is False
    assert b_can["status"] == "canceled"
    claims_can = verify_envelope(b_can["token"])
    assert claims_can is not None
    assert claims_can["status"] == "canceled"


def test_perpetual_online_recheck_vs_offline_export_and_build_epoch_gate(client):
    """Perpetual online tokens include 30d recheck_after + 7d grace; offline exports do not;
    build_epoch > updates_until is rejected before consuming a seat."""
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "perpetual",
            "email": "perp-gate@shop.com",
            "allow_offline_file": True,
        },
    )
    assert r.status_code == 201
    body = r.json()
    assert "offline_token" not in body  # requires machine_ids or allow_wildcard=True
    lic_id = body["id"]
    lic_key = body["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None and lic.updates_until is not None
        updates_epoch = int(lic.updates_until.replace(tzinfo=timezone.utc).timestamp())
    finally:
        db.close()

    # build_epoch after updates_until is rejected BEFORE creating a SoftwareActivation seat
    r_too_new = client.post(
        "/api/software/license/activate",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-perp-newbuild-1",
            "build_epoch": updates_epoch + 86400,
        },
    )
    assert r_too_new.status_code == 403
    db = SessionLocal()
    try:
        assert (
            db.query(SoftwareActivation)
            .filter(SoftwareActivation.license_id == lic_id)
            .count()
            == 0
        )
    finally:
        db.close()

    # build_epoch within updates_until succeeds and emits recheck_after + grace_until
    r_ok = client.post(
        "/api/software/license/activate",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-perp-ok-1",
            "build_epoch": updates_epoch - 60,
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["seats_used"] == 1
    claims = verify_envelope(r_ok.json()["token"])
    assert claims is not None
    assert claims["exp"] is None
    assert claims["recheck_after"] == claims["iat"] + 30 * 86400
    assert claims["grace_until"] == claims["recheck_after"] + 7 * 86400

    # Refresh also keeps recheck_after + grace_until
    r_ref = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-perp-ok-1"},
    )
    assert r_ref.status_code == 200
    ref_claims = verify_envelope(r_ref.json()["token"])
    assert ref_claims is not None
    assert ref_claims["recheck_after"] == ref_claims["iat"] + 30 * 86400
    assert ref_claims["grace_until"] == ref_claims["recheck_after"] + 7 * 86400

    # Offline export for perpetual does NOT set recheck_after / exp / grace_until
    r_off = client.get(
        f"/api/admin/software/licenses/{lic_id}/offline-token?machine_id=mach-airgap-99",
        headers=ADMIN,
    )
    assert r_off.status_code == 200
    off_claims = verify_envelope(r_off.json()["token"])
    assert off_claims is not None
    assert off_claims["exp"] is None
    assert off_claims["grace_until"] is None
    assert "recheck_after" not in off_claims


def test_offline_export_machine_ids_seat_cap_and_wildcard_opt_in(client):
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "perpetual",
            "email": "multi-offline@shop.com",
            "max_seats": 3,
            "allow_offline_file": True,
            "machine_ids": ["MACH-ONE", "mach-two"],
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    lic_id = body["id"]
    claims = verify_envelope(body["offline_token"])
    assert claims is not None
    assert claims["machine_ids"] == ["mach-one", "mach-two"]
    assert claims["machine_id"] == "mach-one"

    # Comp with machine_ids > max_seats -> 409
    r_over = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "perpetual",
            "email": "over-seats@shop.com",
            "max_seats": 2,
            "machine_ids": ["m1", "m2", "m3"],
        },
    )
    assert r_over.status_code == 409

    # Export without machine_id / machine_ids / allow_wildcard=true -> 400
    assert (
        client.get(f"/api/admin/software/licenses/{lic_id}/offline-token", headers=ADMIN).status_code
        == 400
    )

    # Export with machine_ids > max_seats -> 409
    assert (
        client.get(
            f"/api/admin/software/licenses/{lic_id}/offline-token"
            "?machine_ids=m1&machine_ids=m2&machine_ids=m3&machine_ids=m4",
            headers=ADMIN,
        ).status_code
        == 409
    )

    # Export with machine_ids <= max_seats -> 200
    r_list = client.get(
        f"/api/admin/software/licenses/{lic_id}/offline-token?machine_ids=m1,m2,m3",
        headers=ADMIN,
    )
    assert r_list.status_code == 200
    list_claims = verify_envelope(r_list.json()["token"])
    assert list_claims is not None
    assert list_claims["machine_ids"] == ["m1", "m2", "m3"]
    assert list_claims["machine_id"] != "*"

    # Export with allow_wildcard=true -> 200 wildcard
    r_wild = client.get(
        f"/api/admin/software/licenses/{lic_id}/offline-token?allow_wildcard=true",
        headers=ADMIN,
    )
    assert r_wild.status_code == 200
    wild_claims = verify_envelope(r_wild.json()["token"])
    assert wild_claims is not None and wild_claims["machine_id"] == "*"


def test_private_key_fails_closed_outside_dev_and_test(monkeypatch):
    from app.software_licensing import _private_key_from_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "SOFTWARE_LICENSE_SIGNING_KEY", "")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("ALLOW_DEV_LICENSE_KEY", raising=False)

    with pytest.raises(RuntimeError, match="SOFTWARE_LICENSE_SIGNING_KEY"):
        _private_key_from_settings()

    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(RuntimeError, match="SOFTWARE_LICENSE_SIGNING_KEY"):
        _private_key_from_settings()

    monkeypatch.setenv("ENVIRONMENT", "development")
    assert _private_key_from_settings() is not None

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ALLOW_DEV_LICENSE_KEY", "1")
    assert _private_key_from_settings() is not None


def test_software_licensing_logs_mask_license_keys(monkeypatch, caplog):
    import logging
    from app import software_licensing as sl

    db = SessionLocal()
    try:
        with caplog.at_level(logging.INFO, logger="app.software_licensing"):
            lic = sl.fulfill_software_checkout(
                db,
                {
                    "id": "cs_log_mask_1",
                    "payment_status": "paid",
                    "customer": "cus_log_mask_1",
                    "payment_intent": "pi_log_mask_1",
                    "customer_details": {"email": "log-mask@shop.com", "name": "Log Mask"},
                    "metadata": {"kind": "software_license", "product": "pro3dworks", "plan": "perpetual"},
                },
            )
            assert lic is not None
            lic.stripe_subscription_id = "sub_log_mask_1"
            db.commit()

            # Revoke via event -> logs masked key
            assert sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {"payment_intent": "pi_log_mask_1", "refunded": True},
            )
            # Subsequent webhook ignore -> logs masked key
            assert sl.handle_software_stripe_event(
                db,
                "invoice.paid",
                {"subscription": "sub_log_mask_1"},
            )
            assert sl.handle_software_stripe_event(
                db,
                "customer.subscription.updated",
                {"id": "sub_log_mask_1", "status": "active"},
            )

        messages = "\n".join(rec.getMessage() for rec in caplog.records)
        assert lic.license_key not in messages
        assert mask_license_key(lic.license_key) in messages
    finally:
        db.close()


def test_stripe_refund_and_dispute_fallback_via_subscription_and_customer(client, monkeypatch):
    from app.models import Order

    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_software")

    class FallbackStripe:
        class Webhook:
            current_event: dict = {}

            @staticmethod
            def construct_event(payload, sig, secret):
                return FallbackStripe.Webhook.current_event

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: FallbackStripe)

    r1 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "sub-fallback@shop.com"},
    )
    r2 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "perpetual", "email": "cus-fallback@shop.com"},
    )
    lic1_id, lic2_id = r1.json()["id"], r2.json()["id"]

    db = SessionLocal()
    try:
        l1 = db.get(SoftwareLicense, lic1_id)
        l2 = db.get(SoftwareLicense, lic2_id)
        assert l1 is not None and l2 is not None
        l1.stripe_subscription_id = "sub_old_cycle_1"
        l1.stripe_customer_id = "cus_old_cycle_1"
        l1.stripe_payment_intent_id = "pi_cycle_2"
        l2.stripe_customer_id = "cus_dispute_fb_1"
        l2.stripe_payment_intent_id = "pi_current_2"
        db.add(
            Order(
                product_code="micro-gas-turbine-design",
                email="cus-fallback@shop.com",
                provider="stripe",
                provider_ref="cs_acad_shared_cus",
                payment_ref="pi_acad_order_1",
                amount_cents=1000,
                status="paid",
            )
        )
        db.commit()
    finally:
        db.close()

    # Academy refund with same customer must NOT revoke l2
    FallbackStripe.Webhook.current_event = {
        "type": "charge.refunded",
        "data": {
            "object": {
                "payment_intent": "pi_acad_order_1",
                "customer": "cus_dispute_fb_1",
                "refunded": True,
            }
        },
    }
    assert client.post("/api/academy/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200
    db = SessionLocal()
    try:
        assert db.get(SoftwareLicense, lic2_id).status == "active"
    finally:
        db.close()

    # Refund for older cycle PI matched via subscription fallback revokes l1
    FallbackStripe.Webhook.current_event = {
        "type": "charge.refunded",
        "data": {
            "object": {
                "payment_intent": "pi_cycle_1_older",
                "subscription": "sub_old_cycle_1",
                "customer": "cus_old_cycle_1",
                "refunded": True,
            }
        },
    }
    wh1 = client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
    assert wh1.status_code == 200 and wh1.json()["handled"] is True
    db = SessionLocal()
    try:
        assert db.get(SoftwareLicense, lic1_id).status == "revoked"
    finally:
        db.close()

    # Dispute for older PI matched via customer fallback revokes l2
    FallbackStripe.Webhook.current_event = {
        "type": "charge.dispute.created",
        "data": {"object": {"payment_intent": "pi_older_untracked", "customer": "cus_dispute_fb_1"}},
    }
    wh2 = client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
    assert wh2.status_code == 200 and wh2.json()["handled"] is True
    db = SessionLocal()
    try:
        assert db.get(SoftwareLicense, lic2_id).status == "revoked"
    finally:
        db.close()


def test_checkout_status_masks_key_after_60_minutes_and_billing_portal_skips_revoked(
    client, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")

    class PortalStripe:
        class billing_portal:
            class Session:
                @staticmethod
                def create(**kwargs):
                    return SimpleNamespace(url="https://billing.stripe.com/p/should_not_open")

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: PortalStripe)

    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "mask-window@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_checkout_session_id = "cs_mask_window_1"
        lic.stripe_customer_id = "cus_mask_window_1"
        db.commit()
    finally:
        db.close()

    # Within 60 minutes -> unmasked
    fresh = client.get("/api/software/checkout/cs_mask_window_1")
    assert fresh.status_code == 200
    assert fresh.json()["license_key"] == lic_key
    assert fresh.json()["license_key_masked"] is False

    # After 60 minutes -> masked
    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.created_at = datetime.now(timezone.utc) - timedelta(minutes=61)
        db.commit()
    finally:
        db.close()

    stale = client.get("/api/software/checkout/cs_mask_window_1")
    assert stale.status_code == 200
    assert stale.json()["license_key"] == mask_license_key(lic_key)
    assert stale.json()["license_key_masked"] is True

    # Revoked license key on billing-portal -> 404
    assert (
        client.post(
            f"/api/admin/software/licenses/{lic_id}/revoke",
            headers=ADMIN,
            json={"reason": "refund"},
        ).status_code
        == 200
    )
    bp = client.post("/api/software/billing-portal", json={"license_key": lic_key})
    assert bp.status_code == 404


def test_software_rate_limits_and_access_log_redaction(client):
    from app.access_log import redact

    assert (
        redact('127.0.0.1 - "GET /products/pro3dworks/welcome?session_id=cs_live_secret_1&x=1 HTTP/1.1" 200')
        == '127.0.0.1 - "GET /products/pro3dworks/welcome?session_id=(hidden)&x=1 HTTP/1.1" 200'
    )
    assert (
        redact('127.0.0.1 - "GET /api/software/checkout/cs_live_secret_2 HTTP/1.1" 200')
        == '127.0.0.1 - "GET /api/software/checkout/(hidden) HTTP/1.1" 200'
    )
    assert redact("session_id=cs_live_secret_3") == "session_id=(hidden)"

    # Per-email rate limit on /trial/start (6 per hour)
    for i in range(6):
        r = client.post(
            "/api/software/trial/start",
            json={
                "product": "pro3dworks",
                "email": "ratelimit-user@shop.com",
                "machine_id": f"mach-rl-email-{i:04d}",
            },
            headers={"X-Forwarded-For": f"198.51.100.{i + 10}"},
        )
        assert r.status_code in (200, 409)

    r_limited = client.post(
        "/api/software/trial/start",
        json={
            "product": "pro3dworks",
            "email": "ratelimit-user@shop.com",
            "machine_id": "mach-rl-email-9999",
        },
        headers={"X-Forwarded-For": "198.51.100.99"},
    )
    assert r_limited.status_code == 429
    assert "Retry-After" in r_limited.headers

    # Reset clears the window cleanly
    reset_rate_limits()
    r_after_reset = client.post(
        "/api/software/trial/start",
        json={
            "product": "pro3dworks",
            "email": "ratelimit-user@shop.com",
            "machine_id": "mach-rl-email-0000",
        },
        headers={"X-Forwarded-For": "198.51.100.99"},
    )
    assert r_after_reset.status_code == 200


def test_checkout_rejects_empty_payment_status_and_extracts_sub_pi(client, monkeypatch):
    """P5-05: empty payment_status must not fulfill; subscription checkout extracts initial PI."""
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_software")

    seen_expand = []

    class SubStripe:
        class Subscription:
            @staticmethod
            def retrieve(sub_id, **kwargs):
                seen_expand.append(kwargs.get("expand"))
                return {
                    "id": sub_id,
                    "current_period_end": int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp()),
                    "latest_invoice": {
                        "id": "in_init_1",
                        "payments": {"data": [{"payment_intent": "pi_from_sub_payments_1"}]},
                    },
                }

        class Webhook:
            current_event: dict = {}

            @staticmethod
            def construct_event(payload, sig, secret):
                return SubStripe.Webhook.current_event

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: SubStripe)

    # Empty payment_status must NOT create a license
    SubStripe.Webhook.current_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_empty_pay_status_1",
                "payment_status": "",
                "customer_details": {"email": "unpaid-empty@shop.com"},
                "metadata": {"kind": "software_license", "product": "pro3dworks", "plan": "pro_monthly"},
            }
        },
    }
    wh_empty = client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
    assert wh_empty.status_code == 200
    assert wh_empty.json()["handled"] is True
    db = SessionLocal()
    try:
        assert (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.stripe_checkout_session_id == "cs_empty_pay_status_1")
            .one_or_none()
            is None
        )
    finally:
        db.close()

    # Paid subscription checkout with empty session payment_intent extracts PI from expanded invoice
    SubStripe.Webhook.current_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_sub_pi_extract_1",
                "payment_status": "paid",
                "customer": "cus_pi_1",
                "subscription": "sub_pi_extract_1",
                "payment_intent": "",
                "customer_details": {"email": "sub-pi@shop.com", "name": "PI Test"},
                "metadata": {"kind": "software_license", "product": "pro3dworks", "plan": "pro_monthly"},
            }
        },
    }
    wh_paid = client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"})
    assert wh_paid.status_code == 200
    assert seen_expand == [["latest_invoice.payment_intent", "latest_invoice.payments"]]

    db = SessionLocal()
    try:
        lic = (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.stripe_checkout_session_id == "cs_sub_pi_extract_1")
            .one()
        )
        assert lic.stripe_payment_intent_id == "pi_from_sub_payments_1"
    finally:
        db.close()

    # Refund on extracted PI revokes the subscription license
    SubStripe.Webhook.current_event = {
        "type": "charge.refunded",
        "data": {"object": {"payment_intent": "pi_from_sub_payments_1", "refunded": True}},
    }
    assert client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200
    db = SessionLocal()
    try:
        lic = (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.stripe_checkout_session_id == "cs_sub_pi_extract_1")
            .one()
        )
        assert lic.status == "revoked"
    finally:
        db.close()

    # Also verify expanded latest_invoice.payment_intent object extraction
    SubStripe.Subscription.retrieve = staticmethod(
        lambda sub_id, **kwargs: {
            "id": sub_id,
            "current_period_end": int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp()),
            "latest_invoice": {"id": "in_init_2", "payment_intent": {"id": "pi_from_expanded_obj_2"}},
        }
    )
    SubStripe.Webhook.current_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_sub_pi_extract_2",
                "payment_status": "paid",
                "customer": "cus_pi_2",
                "subscription": "sub_pi_extract_2",
                "payment_intent": "",
                "customer_details": {"email": "sub-pi2@shop.com", "name": "PI Test 2"},
                "metadata": {"kind": "software_license", "product": "pro3dworks", "plan": "pro_monthly"},
            }
        },
    }
    assert client.post("/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}).status_code == 200
    db = SessionLocal()
    try:
        lic2 = (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.stripe_checkout_session_id == "cs_sub_pi_extract_2")
            .one()
        )
        assert lic2.stripe_payment_intent_id == "pi_from_expanded_obj_2"
    finally:
        db.close()


def test_concurrent_integrity_error_recovery_paths(monkeypatch):
    """P5-04: real IntegrityError during concurrent fulfillment, trial start, and seat activation
    rolls back cleanly and returns the existing record idempotently."""
    from app import software_licensing as sl

    # 1. fulfill_software_checkout race recovery
    def racing_fetch(sub_id: str):
        other = SessionLocal()
        try:
            other.add(
                SoftwareLicense(
                    product="pro3dworks",
                    license_key="P3DW-RACE-1111-2222-3333",
                    plan="pro_monthly",
                    status="active",
                    email="race-fulfill@shop.com",
                    max_seats=3,
                    stripe_customer_id="cus_race_1",
                    stripe_subscription_id=sub_id,
                    stripe_checkout_session_id="cs_race_fulfill_1",
                )
            )
            other.commit()
        finally:
            other.close()
        return {"id": sub_id}

    monkeypatch.setattr(sl, "_fetch_stripe_subscription", racing_fetch)
    db = SessionLocal()
    try:
        lic = sl.fulfill_software_checkout(
            db,
            {
                "id": "cs_race_fulfill_1",
                "subscription": "sub_race_fulfill_1",
                "customer": "cus_race_1",
                "customer_details": {"email": "race-fulfill@shop.com", "name": "Race"},
                "metadata": {"product": "pro3dworks", "plan": "pro_monthly"},
            },
        )
        assert lic is not None
        assert lic.license_key == "P3DW-RACE-1111-2222-3333"
    finally:
        db.close()

    # 2. start_or_resume_trial race recovery
    orig_token_hex = sl.secrets.token_hex
    inserted_trial = False

    def racing_token_hex(nbytes: int) -> str:
        nonlocal inserted_trial
        if not inserted_trial:
            inserted_trial = True
            other = SessionLocal()
            try:
                now = datetime.now(timezone.utc)
                other.add(
                    SoftwareTrial(
                        product="pro3dworks",
                        email="race-trial@shop.com",
                        machine_id="mach-race-trial-1",
                        started_at=now,
                        expires_at=now + timedelta(days=15),
                        token_jti="race_jti_1",
                    )
                )
                other.commit()
            finally:
                other.close()
        return orig_token_hex(nbytes)

    monkeypatch.setattr(sl.secrets, "token_hex", racing_token_hex)
    db = SessionLocal()
    try:
        outcome, trial_row, meta = sl.start_or_resume_trial(
            db,
            product="pro3dworks",
            email="race-trial@shop.com",
            machine_id="mach-race-trial-1",
        )
        assert outcome == "resumed"
        assert trial_row.token_jti == "race_jti_1"
        assert meta["days_remaining"] >= 1
    finally:
        db.close()

    # 3. activate_machine_seat race recovery on commit IntegrityError
    db = SessionLocal()
    try:
        lic_obj = (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.license_key == "P3DW-RACE-1111-2222-3333")
            .one()
        )
        from sqlalchemy.exc import IntegrityError

        orig_commit = db.commit
        raced_seat = False

        def racing_commit():
            nonlocal raced_seat
            if not raced_seat:
                raced_seat = True
                # Release this session's BEGIN IMMEDIATE lock before simulating a
                # concurrent worker committing the same (license_id, machine_id) seat.
                db.rollback()
                other = SessionLocal()
                try:
                    other.add(SoftwareActivation(license_id=lic_obj.id, machine_id="mach-race-seat-1"))
                    other.commit()
                finally:
                    other.close()
                raise IntegrityError("simulated concurrent seat insert", {}, Exception("UNIQUE constraint failed"))
            orig_commit()

        monkeypatch.setattr(db, "commit", racing_commit)
        ok, reason, used = sl.activate_machine_seat(
            db, lic_obj, machine_id="mach-race-seat-1", machine_name="RACE-PC"
        )
        assert ok is True and reason == "reused" and used == 1
    finally:
        db.close()



def test_toctou_revocation_prevents_seat_activation_and_webhook_resurrection(client, monkeypatch):
    from app import software_licensing as sl

    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "toctou-rev@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    # 1. Direct activate_machine_seat TOCTOU: concurrent revocation before lock
    db = SessionLocal()
    try:
        stale_lic = db.get(SoftwareLicense, lic_id)
        assert stale_lic is not None and stale_lic.status == "active"

        other = SessionLocal()
        try:
            other_lic = other.get(SoftwareLicense, lic_id)
            assert other_lic is not None
            other_lic.status = "revoked"
            other.commit()
        finally:
            other.close()

        ok, reason, used = sl.activate_machine_seat(
            db, stale_lic, machine_id="mach-toctou-rev-1"
        )
        assert (ok, reason, used) == (False, "revoked", 0)
        assert (
            db.query(SoftwareActivation)
            .filter(SoftwareActivation.license_id == lic_id)
            .count()
            == 0
        )
    finally:
        db.close()

    # 2. HTTP /license/activate returns 403 if license is concurrently revoked before seat lock
    r2 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "toctou-http@shop.com"},
    )
    assert r2.status_code == 201
    lic2_id = r2.json()["id"]
    lic2_key = r2.json()["license_key"]

    orig_activate = sl.activate_machine_seat

    def revoke_just_before_lock(db_arg, lic_arg, **kw):
        other = SessionLocal()
        try:
            row = other.get(SoftwareLicense, lic2_id)
            assert row is not None
            row.status = "revoked"
            other.commit()
        finally:
            other.close()
        return orig_activate(db_arg, lic_arg, **kw)

    from app.routes import software_billing as sb

    monkeypatch.setattr(sb, "activate_machine_seat", revoke_just_before_lock)
    resp = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": lic2_key, "machine_id": "mach-toctou-http-1"},
    )
    assert resp.status_code == 403
    db = SessionLocal()
    try:
        assert (
            db.query(SoftwareActivation)
            .filter(SoftwareActivation.license_id == lic2_id)
            .count()
            == 0
        )
    finally:
        db.close()

    # 3. Direct activate_machine_seat TOCTOU when subscription becomes inactive concurrently
    r3 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "toctou-inact@shop.com"},
    )
    assert r3.status_code == 201
    lic3_id = r3.json()["id"]
    db = SessionLocal()
    try:
        stale3 = db.get(SoftwareLicense, lic3_id)
        assert stale3 is not None
        other = SessionLocal()
        try:
            row3 = other.get(SoftwareLicense, lic3_id)
            assert row3 is not None
            row3.current_period_end = datetime.now(timezone.utc) - timedelta(days=30)
            other.commit()
        finally:
            other.close()
        ok3, reason3, used3 = sl.activate_machine_seat(
            db, stale3, machine_id="mach-toctou-inact-1"
        )
        assert (ok3, reason3, used3) == (False, "inactive", 0)
    finally:
        db.close()

    # 4. Revoked license never resurrected by invoice.paid / customer.subscription.updated
    db = SessionLocal()
    try:
        lic1 = db.get(SoftwareLicense, lic_id)
        assert lic1 is not None
        lic1.stripe_subscription_id = "sub_toctou_lock_1"
        db.commit()
        assert sl.handle_software_stripe_event(
            db, "invoice.paid", {"subscription": "sub_toctou_lock_1"}
        )
        assert sl.handle_software_stripe_event(
            db, "customer.subscription.updated", {"id": "sub_toctou_lock_1", "status": "active"}
        )
        db.refresh(lic1)
        assert lic1.status == "revoked"
        assert lic_key
    finally:
        db.close()


def test_offline_export_merges_machine_id_rejects_overflow_wildcard_and_disabled(client):
    from app.software_licensing import issue_license_token

    r_pro = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "no-offline@shop.com"},
    )
    assert r_pro.status_code == 201
    pro_id = r_pro.json()["id"]
    assert r_pro.json()["allow_offline_file"] is False

    # allow_offline_file=False must be rejected with 409
    r_gate = client.get(
        f"/api/admin/software/licenses/{pro_id}/offline-token?machine_id=mach-off-1",
        headers=ADMIN,
    )
    assert r_gate.status_code == 409

    r_perp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "perpetual",
            "email": "merge-cap@shop.com",
            "max_seats": 2,
            "allow_offline_file": True,
        },
    )
    assert r_perp.status_code == 201
    perp_id = r_perp.json()["id"]

    # machine_ids="*" rejected (422) on both export and comp endpoints
    assert (
        client.get(
            f"/api/admin/software/licenses/{perp_id}/offline-token?machine_ids=*",
            headers=ADMIN,
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/admin/software/licenses/{perp_id}/offline-token?machine_ids=m1,*",
            headers=ADMIN,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/admin/software/licenses/comp",
            headers=ADMIN,
            json={
                "product": "pro3dworks",
                "plan": "perpetual",
                "email": "wild-in-list@shop.com",
                "machine_ids": ["m1", "*"],
            },
        ).status_code
        == 422
    )

    # machine_id + machine_ids totaling max_seats + 1 rejected (409)
    assert (
        client.get(
            f"/api/admin/software/licenses/{perp_id}/offline-token"
            "?machine_id=m3&machine_ids=m1,m2",
            headers=ADMIN,
        ).status_code
        == 409
    )

    # Duplicate machine_id across machine_id and machine_ids fits max_seats=2 -> 200
    r_dedup = client.get(
        f"/api/admin/software/licenses/{perp_id}/offline-token"
        "?machine_id=m2&machine_ids=m1,m2",
        headers=ADMIN,
    )
    assert r_dedup.status_code == 200
    claims = verify_envelope(r_dedup.json()["token"])
    assert claims is not None
    assert claims["machine_ids"] == ["m1", "m2"]
    assert claims["machine_id"] == "m2"

    # Direct issue_license_token also rejects '*' and overflow after merging machine_id
    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, perp_id)
        assert lic is not None
        with pytest.raises(ValueError):
            issue_license_token(lic, machine_id="m1", machine_ids=["*"])
        with pytest.raises(ValueError):
            issue_license_token(lic, machine_id="m3", machine_ids=["m1", "m2"])
    finally:
        db.close()


def test_registration_refund_and_ambiguous_multi_license_refund_safety(client, caplog):
    import logging
    from app import software_licensing as sl
    from app.models import Registration

    r1 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "perpetual", "email": "reg-safe@shop.com"},
    )
    r2 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "multi-safe@shop.com"},
    )
    r3 = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "multi-safe@shop.com"},
    )
    lic_reg_id = r1.json()["id"]
    lic_m1_id, lic_m2_id = r2.json()["id"], r3.json()["id"]

    db = SessionLocal()
    try:
        lic_reg = db.get(SoftwareLicense, lic_reg_id)
        lic_m1 = db.get(SoftwareLicense, lic_m1_id)
        lic_m2 = db.get(SoftwareLicense, lic_m2_id)
        assert lic_reg is not None and lic_m1 is not None and lic_m2 is not None
        lic_reg.stripe_customer_id = "cus_reg_shared_safe_1"
        lic_m1.stripe_customer_id = "cus_ambig_multi_safe_1"
        lic_m2.stripe_customer_id = "cus_ambig_multi_safe_1"
        db.add(
            Registration(
                course_code="gas-turbine-emissions-mapping-2026-05",
                full_name="Cohort Buyer",
                email="reg-safe@shop.com",
                job_title="Engineer",
                company="Shop",
                years_experience="5-10",
                location="US",
                status="paid",
                payment_provider="stripe",
                payment_ref="pi_cohort_reg_refund_1",
                amount_cents=195000,
            )
        )
        db.commit()

        # Cohort Registration refund sharing customer must NOT revoke SoftwareLicense
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {
                    "payment_intent": "pi_cohort_reg_refund_1",
                    "customer": "cus_reg_shared_safe_1",
                    "refunded": True,
                },
            )
            is False
        )
        db.refresh(lic_reg)
        assert lic_reg.status == "active"

        # Ambiguous multi-license customer fallback logs warning and revokes neither
        with caplog.at_level(logging.WARNING, logger="app.software_licensing"):
            handled = sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {
                    "payment_intent": "pi_untracked_ambig_1",
                    "customer": "cus_ambig_multi_safe_1",
                    "refunded": True,
                },
            )
        assert handled is False
        db.refresh(lic_m1)
        db.refresh(lic_m2)
        assert lic_m1.status == "active"
        assert lic_m2.status == "active"
        assert any("Ambiguous" in rec.getMessage() for rec in caplog.records)
    finally:
        db.close()


def test_redact_secrets_masks_stripe_portal_and_license_tokens():
    from app.email_copies import redact_secrets

    sample = (
        '<a href="https://billing.stripe.com/p/session/bps_live_secret_98765">Portal</a> '
        "Key: P3DW-ABCD-EFGH-IJKL-MNOP "
        "Token: P3DW1.eyJlbWFpbCI6ImJ1eWVyQHNob3AuY29tIn0.sig_secret_value_123"
    )
    redacted = redact_secrets(sample)
    assert "bps_live_secret_98765" not in redacted
    assert "https://billing.stripe.com/p/session/(hidden)" in redacted
    assert "P3DW-ABCD-EFGH-IJKL-MNOP" not in redacted
    assert "P3DW-****-****-****-MNOP" in redacted
    assert "eyJlbWFpbCI6ImJ1eWVyQHNob3AuY29tIn0" not in redacted
    assert "sig_secret_value_123" not in redacted
    assert "P3DW1.(hidden).(hidden)" in redacted
    assert redact_secrets(redacted) == redacted


def test_plan_catalog_has_no_unverified_compliance_claims(client):
    import json
    from app.software_licensing import PLAN_CATALOG

    blob = json.dumps(PLAN_CATALOG).lower()
    api_blob = json.dumps(client.get("/api/software/plans?product=pro3dworks").json()).lower()
    for term in ("itar", "hipaa", "iso 27001", "iso/iec 27001", "tisax"):
        assert term not in blob
        assert term not in api_blob


def test_spoofed_header_rate_limits_and_secondary_buckets(client, monkeypatch):
    from starlette.requests import Request
    from app.routes import software_billing as sb

    monkeypatch.setattr(get_settings(), "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(checkout_routes, "_stripe", lambda: SimpleNamespace())

    # 1. Spoofed CF-Connecting-IP / X-Forwarded-For from untrusted peer cannot bypass IP limit
    reset_rate_limits()
    for i in range(15):
        r = client.post(
            "/api/software/billing-portal",
            json={"email": f"spoof-{i}@shop.com"},
            headers={
                "CF-Connecting-IP": f"198.51.100.{i + 1}",
                "X-Forwarded-For": f"203.0.113.{i + 1}",
            },
        )
        assert r.status_code == 200
    r_blocked = client.post(
        "/api/software/billing-portal",
        json={"email": "spoof-16@shop.com"},
        headers={
            "CF-Connecting-IP": "198.51.100.250",
            "X-Forwarded-For": "203.0.113.250",
        },
    )
    assert r_blocked.status_code == 429

    # 2. _ip() header trust rules
    def make_req(client_host: str, headers: dict[str, str]) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/software/plans",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": (client_host, 12345),
        }
        return Request(scope)

    # Untrusted peer cannot spoof CF-Connecting-IP even if TRUST_CF_CONNECTING_IP is True
    monkeypatch.setattr(get_settings(), "TRUST_CF_CONNECTING_IP", True)
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXY_CIDRS", "173.245.48.0/20")
    assert sb._ip(make_req("198.51.100.77", {"CF-Connecting-IP": "203.0.113.9"})) == "198.51.100.77"
    # Internal proxy without a matching public edge hop in XFF must NOT trust CF-Connecting-IP
    assert sb._ip(make_req("10.0.0.5", {"CF-Connecting-IP": "203.0.113.9"})) == "10.0.0.5"
    # Internal proxy WITH a public edge hop in TRUSTED_PROXY_CIDRS honors CF-Connecting-IP
    assert (
        sb._ip(
            make_req(
                "10.0.0.5",
                {
                    "CF-Connecting-IP": "203.0.113.9",
                    "X-Forwarded-For": "203.0.113.9, 173.245.48.10",
                },
            )
        )
        == "203.0.113.9"
    )
    # Direct public peer in TRUSTED_PROXY_CIDRS with empty XFF honors CF-Connecting-IP
    assert sb._ip(make_req("173.245.48.10", {"CF-Connecting-IP": "203.0.113.9"})) == "203.0.113.9"

    # Trusted proxy uses rightmost untrusted XFF hop when CF header is off
    monkeypatch.setattr(get_settings(), "TRUST_CF_CONNECTING_IP", False)
    assert (
        sb._ip(make_req("127.0.0.1", {"X-Forwarded-For": "198.51.100.1, 203.0.113.50, 10.0.0.2"}))
        == "203.0.113.50"
    )

    # 3. Secondary key/session buckets stop distributed-IP hammering & reset clears them
    reset_rate_limits()
    r_comp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "bucket-test@shop.com"},
    )
    assert r_comp.status_code == 201
    lic_key = r_comp.json()["license_key"]

    ip_counter = [0]

    def rotating_ip(_request):
        ip_counter[0] += 1
        return f"203.0.113.{(ip_counter[0] % 200) + 1}"

    monkeypatch.setattr(sb, "_ip", rotating_ip)

    # activate_key bucket (20)
    for _ in range(20):
        assert (
            client.post(
                "/api/software/license/activate",
                json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-bucket-1"},
            ).status_code
            == 200
        )
    assert (
        client.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-bucket-1"},
        ).status_code
        == 429
    )

    # refresh_key bucket (30)
    for _ in range(30):
        assert (
            client.post(
                "/api/software/license/refresh",
                json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-bucket-1"},
            ).status_code
            == 200
        )
    assert (
        client.post(
            "/api/software/license/refresh",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-bucket-1"},
        ).status_code
        == 429
    )

    # checkout_status_session bucket (30)
    for _ in range(30):
        assert client.get("/api/software/checkout/cs_bucket_session_1").status_code == 200
    assert client.get("/api/software/checkout/cs_bucket_session_1").status_code == 429

    # portal_key bucket (10)
    for _ in range(10):
        assert (
            client.post("/api/software/billing-portal", json={"license_key": lic_key}).status_code
            == 404
        )
    assert (
        client.post("/api/software/billing-portal", json={"license_key": lic_key}).status_code
        == 429
    )

    reset_rate_limits()
    assert (
        client.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-bucket-1"},
        ).status_code
        == 200
    )


def test_l3_11_1_shop_online_tokens_include_bounded_recheck_after(client):
    # 1. shop_yearly -> recheck_after = iat + 30d (since exp is ~366d out), grace_until = recheck_after + 7d
    r_yr = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "shop_yearly",
            "email": "shop-yr-recheck@shop.com",
            "allow_offline_file": True,
        },
    )
    assert r_yr.status_code == 201
    yr_id = r_yr.json()["id"]
    yr_key = r_yr.json()["license_key"]

    r_act_yr = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": yr_key, "machine_id": "mach-shop-yr-1"},
    )
    assert r_act_yr.status_code == 200
    yr_claims = verify_envelope(r_act_yr.json()["token"])
    assert yr_claims is not None
    assert yr_claims["exp"] is not None
    assert yr_claims["recheck_after"] == yr_claims["iat"] + 30 * 86400
    assert yr_claims["grace_until"] == yr_claims["recheck_after"] + 7 * 86400

    r_ref_yr = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": yr_key, "machine_id": "mach-shop-yr-1"},
    )
    assert r_ref_yr.status_code == 200
    yr_ref_claims = verify_envelope(r_ref_yr.json()["token"])
    assert yr_ref_claims is not None
    assert yr_ref_claims["recheck_after"] == yr_ref_claims["iat"] + 30 * 86400
    assert yr_ref_claims["grace_until"] == yr_ref_claims["recheck_after"] + 7 * 86400

    # Admin offline export for shop_yearly must NOT include recheck_after and keeps exp + 14d grace
    r_off_yr = client.get(
        f"/api/admin/software/licenses/{yr_id}/offline-token?machine_id=mach-shop-airgap-1",
        headers=ADMIN,
    )
    assert r_off_yr.status_code == 200
    off_yr_claims = verify_envelope(r_off_yr.json()["token"])
    assert off_yr_claims is not None
    assert "recheck_after" not in off_yr_claims
    assert off_yr_claims["grace_until"] == off_yr_claims["exp"] + 14 * 86400

    # 2. shop_monthly with exp < iat + 30d -> recheck_after is clamped to exp
    r_mo = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "shop_monthly",
            "email": "shop-mo-recheck@shop.com",
            "days_valid": 10,
        },
    )
    assert r_mo.status_code == 201
    mo_key = r_mo.json()["license_key"]
    r_act_mo = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": mo_key, "machine_id": "mach-shop-mo-1"},
    )
    assert r_act_mo.status_code == 200
    mo_claims = verify_envelope(r_act_mo.json()["token"])
    assert mo_claims is not None
    assert mo_claims["recheck_after"] == mo_claims["exp"]
    assert mo_claims["grace_until"] > mo_claims["exp"]


def test_l3_11_2_non_software_pi_metadata_booking_and_partial_refund_safety(client):
    from app import software_licensing as sl
    from app.consult_models import ConsultBooking, ConsultCharge

    r_lic = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "perpetual", "email": "l3112@shop.com"},
    )
    assert r_lic.status_code == 201
    lic_id = r_lic.json()["id"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_customer_id = "cus_l3112_shared"
        lic.stripe_payment_intent_id = "pi_l3112_sw"

        booking = ConsultBooking(
            ref="C-L3112TEST1",
            status="confirmed",
            start_at=datetime.now(timezone.utc) + timedelta(days=2),
            end_at=datetime.now(timezone.utc) + timedelta(days=2, hours=1),
            minutes=60,
            full_name="Consult Client",
            email="l3112@shop.com",
            stripe_customer_id="cus_l3112_consult_shared",
            hold_payment_intent_id="pi_l3112_hold",
        )
        db.add(booking)
        db.flush()
        db.add(
            ConsultCharge(
                booking_id=booking.id,
                kind="charge",
                reason="meeting",
                idempotency_key="idem_l3112_1",
                amount_cents=25000,
                status="succeeded",
                stripe_payment_intent_id="pi_l3112_consult_chg",
            )
        )
        db.commit()

        assert sl._is_non_software_pi(db, "pi_l3112_consult_chg") is True
        assert sl._is_non_software_pi(db, "pi_l3112_hold") is True
        assert sl._is_non_software_pi(db, "pi_l3112_sw") is False

        # Consult Charge / Hold refund sharing customer must NOT revoke software license
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {
                    "payment_intent": "pi_l3112_consult_chg",
                    "customer": "cus_l3112_shared",
                    "refunded": True,
                },
            )
            is False
        )
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.dispute.created",
                {
                    "payment_intent": "pi_l3112_hold",
                    "customer": "cus_l3112_shared",
                },
            )
            is False
        )

        # Non-software metadata must NEVER match software license
        for bad_meta in (
            {"kind": "consult", "booking_id": "123"},
            {"kind": "live_course", "registration_id": "99"},
            {"cohort_id": "gt-2026"},
            {"product": "consulting"},
        ):
            assert (
                sl.handle_software_stripe_event(
                    db,
                    "charge.dispute.created",
                    {
                        "payment_intent": "pi_l3112_unknown",
                        "customer": "cus_l3112_shared",
                        "metadata": bad_meta,
                    },
                )
                is False
            )

        # Invoice on perpetual license or mismatched subscription must NOT match via customer fallback
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {
                    "id": "ch_l3112_inv",
                    "invoice": "in_unrelated_sub",
                    "customer": "cus_l3112_shared",
                    "refunded": True,
                },
            )
            is False
        )

        # Partial refund edge cases:
        # a) refunded=False with missing/0 amounts -> treated as partial (NOT revoked)
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {"payment_intent": "pi_l3112_sw", "refunded": False, "amount": 0, "amount_refunded": 0},
            )
            is False
        )
        # b) partial amount_refunded < amount even when refunded flag omitted -> NOT revoked
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {"payment_intent": "pi_l3112_sw", "amount": 1000, "amount_refunded": 400},
            )
            is False
        )
        db.refresh(lic)
        assert lic.status == "active"

        # c) refunded=False BUT amount > 0 and amount_refunded >= amount -> full refund, REVOKED
        assert (
            sl.handle_software_stripe_event(
                db,
                "charge.refunded",
                {
                    "payment_intent": "pi_l3112_sw",
                    "refunded": False,
                    "amount": 1000,
                    "amount_refunded": 1000,
                },
            )
            is True
        )
        db.refresh(lic)
        assert lic.status == "revoked"
    finally:
        db.close()


def test_l3_12_5_out_of_order_webhooks_and_deactivate_lock(client, monkeypatch):
    from app import software_licensing as sl
    from app.models import EmailLog
    from app.routes import software_billing as sb

    r_comp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "ooo-hook@shop.com"},
    )
    assert r_comp.status_code == 201
    lic_id = r_comp.json()["id"]
    lic_key = r_comp.json()["license_key"]

    r_act = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-ooo-1"},
    )
    assert r_act.status_code == 200

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_ooo_1"
        db.commit()

        # Subscription deleted first -> status becomes canceled and period_end is clamped
        assert sl.handle_software_stripe_event(
            db,
            "customer.subscription.deleted",
            {"id": "sub_ooo_1", "ended_at": int(datetime.now(timezone.utc).timestamp())},
        )
        db.refresh(lic)
        assert lic.status == "canceled"
        canceled_period_end = lic.current_period_end

        email_count_before = (
            db.query(EmailLog)
            .filter(EmailLog.recipient == "ooo-hook@shop.com", EmailLog.template == "software_payment_failed")
            .count()
        )

        # Late out-of-order invoice.payment_failed must NOT flip canceled -> past_due or email buyer
        assert sl.handle_software_stripe_event(
            db,
            "invoice.payment_failed",
            {"id": "in_ooo_fail", "subscription": "sub_ooo_1"},
        )
        db.refresh(lic)
        assert lic.status == "canceled"
        assert lic.current_period_end == canceled_period_end
        email_count_after = (
            db.query(EmailLog)
            .filter(EmailLog.recipient == "ooo-hook@shop.com", EmailLog.template == "software_payment_failed")
            .count()
        )
        assert email_count_after == email_count_before

        # Late out-of-order invoice.paid must NOT flip canceled -> active or extend period_end
        future_end = int((datetime.now(timezone.utc) + timedelta(days=90)).timestamp())
        assert sl.handle_software_stripe_event(
            db,
            "invoice.paid",
            {
                "id": "in_ooo_paid",
                "subscription": "sub_ooo_1",
                "lines": {"data": [{"period": {"end": future_end}}]},
            },
        )
        db.refresh(lic)
        assert lic.status == "canceled"
        assert lic.current_period_end == canceled_period_end
    finally:
        db.close()

    # deactivate_license must serialize via lock_license_row
    lock_calls: list[int] = []
    orig_lock = sb.lock_license_row

    from contextlib import contextmanager

    @contextmanager
    def spy_lock(db_arg, lid):
        lock_calls.append(lid)
        with orig_lock(db_arg, lid) as row:
            yield row

    monkeypatch.setattr(sb, "lock_license_row", spy_lock)
    r_deact = client.post(
        "/api/software/license/deactivate",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-ooo-1"},
    )
    assert r_deact.status_code == 200
    assert r_deact.json() == {"ok": True, "released": True}
    assert lock_calls == [lic_id]


def test_l3_13_1_pro_online_recheck_and_grace_vs_offline_export(client):
    from app.software_licensing import issue_license_token

    # 1. pro_yearly online activation & refresh -> recheck_after = iat + 30d, grace_until = recheck_after + 7d
    r_yr = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "l3131-pro-yr@shop.com"},
    )
    assert r_yr.status_code == 201
    yr_id = r_yr.json()["id"]
    yr_key = r_yr.json()["license_key"]

    r_act = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": yr_key, "machine_id": "mach-pro-yr-1"},
    )
    assert r_act.status_code == 200
    yr_claims = verify_envelope(r_act.json()["token"])
    assert yr_claims is not None
    assert yr_claims["recheck_after"] == yr_claims["iat"] + 30 * 86400
    assert yr_claims["grace_until"] == yr_claims["recheck_after"] + 7 * 86400

    r_ref = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": yr_key, "machine_id": "mach-pro-yr-1"},
    )
    assert r_ref.status_code == 200
    ref_claims = verify_envelope(r_ref.json()["token"])
    assert ref_claims is not None
    assert ref_claims["recheck_after"] == ref_claims["iat"] + 30 * 86400
    assert ref_claims["grace_until"] == ref_claims["recheck_after"] + 7 * 86400

    # Offline export (online_perpetual=False or machine_id='*') keeps no recheck_after and full exp + 14d
    db = SessionLocal()
    try:
        lic_yr = db.get(SoftwareLicense, yr_id)
        assert lic_yr is not None
        off_claims = verify_envelope(
            issue_license_token(lic_yr, machine_id="mach-pro-yr-off", online_perpetual=False)
        )
        wild_claims = verify_envelope(
            issue_license_token(lic_yr, machine_id="*", online_perpetual=True)
        )
        assert off_claims is not None and wild_claims is not None
        assert "recheck_after" not in off_claims
        assert off_claims["grace_until"] == off_claims["exp"] + 14 * 86400
        assert "recheck_after" not in wild_claims
        assert wild_claims["grace_until"] == wild_claims["exp"] + 14 * 86400
    finally:
        db.close()

    # 2. pro_monthly with exp < iat + 30d clamps recheck_after to exp, grace_until = recheck_after + 7d
    r_mo = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "l3131-pro-mo@shop.com",
            "days_valid": 10,
        },
    )
    assert r_mo.status_code == 201
    mo_key = r_mo.json()["license_key"]
    r_act_mo = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": mo_key, "machine_id": "mach-pro-mo-1"},
    )
    assert r_act_mo.status_code == 200
    mo_claims = verify_envelope(r_act_mo.json()["token"])
    assert mo_claims is not None
    assert mo_claims["recheck_after"] == mo_claims["exp"]
    assert mo_claims["grace_until"] == mo_claims["recheck_after"] + 7 * 86400


def test_l3_13_2_canceled_non_resurrection_and_async_payment_failed_lock(client, monkeypatch):
    from contextlib import contextmanager
    from app import software_licensing as sl

    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "l3132@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_l3132_cancel"
        lic.stripe_checkout_session_id = "cs_l3132_async_fail"
        lic.status = "canceled"
        orig_end = lic.current_period_end
        db.commit()

        # Out-of-order customer.subscription.updated must NOT resurrect canceled license
        future_end = int((datetime.now(timezone.utc) + timedelta(days=120)).timestamp())
        handled = sl.handle_software_stripe_event(
            db,
            "customer.subscription.updated",
            {
                "id": "sub_l3132_cancel",
                "status": "active",
                "current_period_end": future_end,
            },
        )
        assert handled is True
        db.refresh(lic)
        assert lic.status == "canceled"
        assert lic.current_period_end == orig_end

        # checkout.session.async_payment_failed must acquire lock_license_row and revoke
        lock_calls: list[int] = []
        orig_lock = sl.lock_license_row

        @contextmanager
        def spy_lock(db_arg, lid):
            lock_calls.append(lid)
            with orig_lock(db_arg, lid) as row:
                yield row

        monkeypatch.setattr(sl, "lock_license_row", spy_lock)
        lic.status = "active"
        db.commit()

        handled_fail = sl.handle_software_stripe_event(
            db,
            "checkout.session.async_payment_failed",
            {"id": "cs_l3132_async_fail", "metadata": {"kind": "software_license"}},
        )
        assert handled_fail is True
        assert lock_calls == [lic_id]
        db.refresh(lic)
        assert lic.status == "revoked"
    finally:
        db.close()


def test_l3_13_3_window_lru_cap_and_eviction(monkeypatch):
    from app import rate_limit as rl

    now = [1000.0]
    monkeypatch.setattr(rl.time, "monotonic", lambda: now[0])

    w = rl._Window(limit=2, seconds=60, max_keys=3, sweep_interval_s=30.0)
    assert w.allow("k1") is True
    now[0] += 1.0
    assert w.allow("k2") is True
    now[0] += 1.0
    # Touch k1 again so k2 becomes least-recently-used
    assert w.allow("k1") is True
    now[0] += 1.0
    assert w.allow("k3") is True
    assert list(w._hits.keys()) == ["k2", "k1", "k3"]

    # Adding k4 past max_keys=3 evicts k2 (LRU), keeping k1 and k3
    now[0] += 1.0
    assert w.allow("k4") is True
    assert len(w._hits) == 3
    assert "k2" not in w._hits
    assert list(w._hits.keys()) == ["k1", "k3", "k4"]
    # k1 still remembers its 2 hits in the current window
    assert w.allow("k1") is False

    # After window expiry + sweep_interval_s, stale entries are purged
    now[0] += 65.0
    assert w.allow("k5") is True
    assert list(w._hits.keys()) == ["k5"]


def test_l3_13_7_checkout_status_no_store_headers(client):
    r_pending = client.get("/api/software/checkout/cs_nonexistent_headers_1")
    assert r_pending.status_code == 200
    assert r_pending.headers.get("cache-control") == "no-store"
    assert r_pending.headers.get("pragma") == "no-cache"

    r_comp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "l3137@shop.com"},
    )
    assert r_comp.status_code == 201
    lic_id = r_comp.json()["id"]
    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_checkout_session_id = "cs_l3137_active_1"
        db.commit()
    finally:
        db.close()

    r_active = client.get("/api/software/checkout/cs_l3137_active_1")
    assert r_active.status_code == 200
    assert r_active.json()["paid"] is True
    assert r_active.headers.get("cache-control") == "no-store"
    assert r_active.headers.get("pragma") == "no-cache"
