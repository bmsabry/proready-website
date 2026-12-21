"""Regression tests for software licensing, webhook, proxy, redaction, and UI label hardening."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import conftest  # noqa: F401
from app import email_copies as copies
from app import emailer as E
from app import software_licensing as sl
from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import EmailLog, SoftwareActivation, SoftwareLicense, SoftwarePayment
from app.routes import checkout as checkout_routes
from app.routes import software_billing as sb
from app.routes.software_billing import reset_rate_limits

ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}


@pytest.fixture(autouse=True)
def _clean_limits():
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def test_l3_3_concurrent_distinct_machine_activations_cannot_exceed_max_seats(client):
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "race-seats@shop.com",
            "max_seats": 2,
        },
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    barrier = threading.Barrier(8)

    def worker(idx: int) -> tuple[bool, str, int]:
        barrier.wait()
        db = SessionLocal()
        try:
            lic = db.get(SoftwareLicense, lic_id)
            assert lic is not None
            return sl.activate_machine_seat(
                db,
                lic,
                machine_id=f"mach-conc-{idx:02d}-aaaa",
                machine_name=f"PC-{idx}",
            )
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    ok_results = [res for res in results if res[0] is True]
    rejected = [res for res in results if res[0] is False]
    assert len(ok_results) == 2
    assert len(rejected) == 6
    assert all(res[1] == "seat_limit" for res in rejected)

    db = SessionLocal()
    try:
        active_count = (
            db.query(SoftwareActivation)
            .filter(
                SoftwareActivation.license_id == lic_id,
                SoftwareActivation.deactivated_at.is_(None),
            )
            .count()
        )
        assert active_count == 2
    finally:
        db.close()

    # HTTP /license/activate must also enforce the cap under concurrency
    r_http = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "race-http-seats@shop.com",
            "max_seats": 1,
        },
    )
    assert r_http.status_code == 201
    http_key = r_http.json()["license_key"]
    http_id = r_http.json()["id"]

    http_barrier = threading.Barrier(4)

    def http_worker(idx: int) -> int:
        http_barrier.wait()
        resp = client.post(
            "/api/software/license/activate",
            json={
                "product": "pro3dworks",
                "license_key": http_key,
                "machine_id": f"mach-http-{idx:02d}-bbbb",
            },
            headers={"X-Forwarded-For": f"198.51.100.{idx + 1}"},
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(http_worker, range(4)))

    assert codes.count(200) == 1
    assert codes.count(409) == 3
    db = SessionLocal()
    try:
        assert (
            db.query(SoftwareActivation)
            .filter(
                SoftwareActivation.license_id == http_id,
                SoftwareActivation.deactivated_at.is_(None),
            )
            .count()
            == 1
        )
    finally:
        db.close()


def test_l3_4_prior_cycle_dispute_and_refund_with_unexpanded_stripe_ids_multi_license(
    client, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_software")

    class MultiCycleStripe:
        class Subscription:
            @staticmethod
            def retrieve(sub_id, **kwargs):
                inv_id = "in_init_lic1" if sub_id == "sub_multi_1" else "in_init_lic2"
                pi_id = "pi_init_lic1" if sub_id == "sub_multi_1" else "pi_init_lic2"
                return {
                    "id": sub_id,
                    "current_period_end": int(
                        (datetime.now(timezone.utc) + timedelta(days=30)).timestamp()
                    ),
                    "latest_invoice": {
                        "id": inv_id,
                        "charge": f"ch_{sub_id}_1",
                        "payments": {"data": [{"payment_intent": pi_id}]},
                    },
                }

        class Charge:
            @staticmethod
            def retrieve(charge_id, **kwargs):
                if charge_id == "ch_untracked_dispute_1":
                    return {
                        "id": "ch_untracked_dispute_1",
                        "payment_intent": "pi_init_lic1",
                        "invoice": "in_init_lic1",
                        "customer": "cus_multi_shared_1",
                    }
                return {}

        class Invoice:
            @staticmethod
            def retrieve(invoice_id, **kwargs):
                if invoice_id == "in_cycle2_lic1":
                    return {
                        "id": "in_cycle2_lic1",
                        "subscription": "sub_multi_1",
                        "payment_intent": "pi_cycle2_lic1",
                        "customer": "cus_multi_shared_1",
                    }
                return {}

        class Webhook:
            current_event: dict = {}

            @staticmethod
            def construct_event(payload, sig, secret):
                return MultiCycleStripe.Webhook.current_event

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: MultiCycleStripe)

    # Create TWO licenses under the same customer cus_multi_shared_1
    for cs_id, sub_id in (("cs_multi_1", "sub_multi_1"), ("cs_multi_2", "sub_multi_2")):
        MultiCycleStripe.Webhook.current_event = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": cs_id,
                    "payment_status": "paid",
                    "customer": "cus_multi_shared_1",
                    "subscription": sub_id,
                    "payment_intent": "",
                    "customer_details": {"email": "multi-owner@shop.com", "name": "Multi"},
                    "metadata": {
                        "kind": "software_license",
                        "product": "pro3dworks",
                        "plan": "pro_monthly",
                    },
                }
            },
        }
        assert (
            client.post(
                "/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}
            ).status_code
            == 200
        )

    # Renew license 1 for cycle 2 and cycle 3, overwriting lic1.stripe_payment_intent_id
    future_end = int((datetime.now(timezone.utc) + timedelta(days=60)).timestamp())
    for inv_id, pi_id in (("in_cycle2_lic1", "pi_cycle2_lic1"), ("in_cycle3_lic1", "pi_cycle3_lic1")):
        MultiCycleStripe.Webhook.current_event = {
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": inv_id,
                    "subscription": "sub_multi_1",
                    "payment_intent": pi_id,
                    "lines": {"data": [{"period": {"end": future_end}}]},
                }
            },
        }
        assert (
            client.post(
                "/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}
            ).status_code
            == 200
        )

    db = SessionLocal()
    try:
        lic1 = (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.stripe_subscription_id == "sub_multi_1")
            .one()
        )
        lic2 = (
            db.query(SoftwareLicense)
            .filter(SoftwareLicense.stripe_subscription_id == "sub_multi_2")
            .one()
        )
        assert lic1.stripe_payment_intent_id == "pi_cycle3_lic1"
        hist = (
            db.query(SoftwarePayment)
            .filter(SoftwarePayment.license_id == lic1.id)
            .all()
        )
        assert {"pi_init_lic1", "pi_cycle2_lic1", "pi_cycle3_lic1"}.issubset(
            {h.stripe_payment_intent_id for h in hist}
        )
        lic1_id, lic2_id = lic1.id, lic2.id
    finally:
        db.close()

    # Dispute on PRIOR cycle with unexpanded string charge ID and NO customer/subscription/PI
    MultiCycleStripe.Webhook.current_event = {
        "type": "charge.dispute.created",
        "data": {
            "object": {
                "id": "dp_prior_1",
                "charge": "ch_untracked_dispute_1",
            }
        },
    }
    res_disp = client.post(
        "/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}
    )
    assert res_disp.status_code == 200 and res_disp.json()["handled"] is True

    db = SessionLocal()
    try:
        assert db.get(SoftwareLicense, lic1_id).status == "revoked"
        assert db.get(SoftwareLicense, lic2_id).status == "active"
        # Reset lic1 to active to also test unexpanded invoice ID on charge.refunded
        db.get(SoftwareLicense, lic1_id).status = "active"
        db.commit()
    finally:
        db.close()

    MultiCycleStripe.Webhook.current_event = {
        "type": "charge.refunded",
        "data": {
            "object": {
                "id": "ch_refund_cycle2",
                "invoice": "in_cycle2_lic1",
                "refunded": True,
            }
        },
    }
    res_ref = client.post(
        "/api/software/webhook/stripe", json={}, headers={"Stripe-Signature": "sig"}
    )
    assert res_ref.status_code == 200 and res_ref.json()["handled"] is True

    db = SessionLocal()
    try:
        assert db.get(SoftwareLicense, lic1_id).status == "revoked"
        assert db.get(SoftwareLicense, lic2_id).status == "active"
    finally:
        db.close()


def test_l3_5_cf_connecting_ip_requires_matching_public_trusted_proxy_cidr(monkeypatch):
    def make_req(client_host: str, headers: dict[str, str]) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/software/plans",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": (client_host, 12345),
        }
        return Request(scope)

    settings = get_settings()
    monkeypatch.setattr(settings, "TRUST_CF_CONNECTING_IP", True)
    # Even if someone misconfigures an RFC1918 range in TRUSTED_PROXY_CIDRS, private hops must not honor CF header
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8, 173.245.48.0/20")

    # 1. RFC1918 peer + empty XFF -> ignores spoofed CF-Connecting-IP
    assert sb._ip(make_req("10.0.0.5", {"CF-Connecting-IP": "1.2.3.4"})) == "10.0.0.5"

    # 2. RFC1918 peer + XFF whose rightmost public hop is NOT in TRUSTED_PROXY_CIDRS -> ignores CF-Connecting-IP
    assert (
        sb._ip(
            make_req(
                "10.0.0.5",
                {
                    "CF-Connecting-IP": "1.2.3.4",
                    "X-Forwarded-For": "198.51.100.1, 203.0.113.88, 10.0.0.9",
                },
            )
        )
        == "203.0.113.88"
    )

    # 3. RFC1918 peer + XFF whose rightmost public hop IS in TRUSTED_PROXY_CIDRS -> honors CF-Connecting-IP
    assert (
        sb._ip(
            make_req(
                "10.0.0.5",
                {
                    "CF-Connecting-IP": "203.0.113.9",
                    "X-Forwarded-For": "198.51.100.1, 173.245.48.25, 10.0.0.9",
                },
            )
        )
        == "203.0.113.9"
    )

    # 4. Public peer directly in TRUSTED_PROXY_CIDRS + empty XFF -> honors CF-Connecting-IP
    assert (
        sb._ip(make_req("173.245.48.25", {"CF-Connecting-IP": "203.0.113.9"}))
        == "203.0.113.9"
    )


def test_l3_6_subscription_deleted_immediately_clamps_period_end(client):
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_monthly", "email": "del-clamp@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]

    assert (
        client.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-del-clamp-1"},
        ).status_code
        == 200
    )

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_del_clamp_1"
        lic.current_period_end = datetime.now(timezone.utc) + timedelta(days=25)
        db.commit()

        assert sl.handle_software_stripe_event(
            db,
            "customer.subscription.deleted",
            {"id": "sub_del_clamp_1"},
        )
        db.refresh(lic)
        assert lic.status == "canceled"
        assert sl._ensure_utc(lic.current_period_end) <= datetime.now(timezone.utc) + timedelta(seconds=2)
    finally:
        db.close()

    # Without any manual period_end mutation, refresh must immediately deny entitlement
    ref = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-del-clamp-1"},
    )
    assert ref.status_code == 200
    assert ref.json()["entitled"] is False
    assert ref.json()["status"] == "canceled"


def test_l3_7_plan_downgrade_deactivates_excess_seats(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_PRICE_P3DW_PRO_MONTHLY", "price_pro_mo_down")

    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "shop_monthly", "email": "downgrade@shop.com"},
    )
    assert r.status_code == 201
    lic_id = r.json()["id"]
    lic_key = r.json()["license_key"]
    assert r.json()["max_seats"] == 5

    for i in range(1, 6):
        assert (
            client.post(
                "/api/software/license/activate",
                json={
                    "product": "pro3dworks",
                    "license_key": lic_key,
                    "machine_id": f"mach-down-{i:02d}-aaaa",
                },
            ).status_code
            == 200
        )

    # Set deterministic last_seen_at so mach-down-01 and 02 are oldest, 03..05 are newest
    base_ts = datetime.now(timezone.utc) - timedelta(hours=10)
    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_downgrade_1"
        for i in range(1, 6):
            seat = (
                db.query(SoftwareActivation)
                .filter(
                    SoftwareActivation.license_id == lic_id,
                    SoftwareActivation.machine_id == f"mach-down-{i:02d}-aaaa",
                )
                .one()
            )
            seat.last_seen_at = base_ts + timedelta(hours=i)
        db.commit()

        assert sl.handle_software_stripe_event(
            db,
            "customer.subscription.updated",
            {
                "id": "sub_downgrade_1",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_pro_mo_down"}}]},
            },
        )
        db.refresh(lic)
        assert lic.plan == "pro_monthly"
        assert lic.max_seats == 3
    finally:
        db.close()

    # Oldest 2 seats must be deactivated on refresh
    for i in (1, 2):
        res = client.post(
            "/api/software/license/refresh",
            json={
                "product": "pro3dworks",
                "license_key": lic_key,
                "machine_id": f"mach-down-{i:02d}-aaaa",
            },
        )
        assert res.status_code == 200
        assert res.json()["entitled"] is False
        assert res.json()["status"] == "seat_deactivated"

    # Most recent 3 seats remain entitled
    for i in (3, 4, 5):
        res = client.post(
            "/api/software/license/refresh",
            json={
                "product": "pro3dworks",
                "license_key": lic_key,
                "machine_id": f"mach-down-{i:02d}-aaaa",
            },
        )
        assert res.status_code == 200
        assert res.json()["entitled"] is True
        assert res.json()["seats_used"] == 3
        assert res.json()["max_seats"] == 3

    # Also verify refresh_license enforces max_seats even if max_seats dropped directly in DB
    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.max_seats = 1
        for idx, i in enumerate((3, 4, 5)):
            seat = (
                db.query(SoftwareActivation)
                .filter(
                    SoftwareActivation.license_id == lic_id,
                    SoftwareActivation.machine_id == f"mach-down-{i:02d}-aaaa",
                )
                .one()
            )
            seat.last_seen_at = base_ts + timedelta(hours=10 + idx)
        db.commit()
    finally:
        db.close()

    res_direct = client.post(
        "/api/software/license/refresh",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-down-03-aaaa"},
    )
    assert res_direct.status_code == 200
    assert res_direct.json()["entitled"] is False
    assert res_direct.json()["status"] == "seat_deactivated"
    assert res_direct.json()["seats_used"] == 1


def test_l3_8_redact_secrets_and_backfill_mask_consulting_manage_token(monkeypatch):
    sample = (
        '<a href="https://proreadyengineer.com/consult/booking/C-ABCD1234?t=SECRET_MANAGE_TOK&amp;card=ok">'
        "Manage booking</a>"
    )
    redacted = copies.redact_secrets(sample)
    assert "SECRET_MANAGE_TOK" not in redacted
    assert "/consult/booking/C-ABCD1234?t=(hidden)&amp;card=ok" in redacted
    assert copies.redact_secrets(redacted) == redacted

    monkeypatch.setattr(get_settings(), "RESEND_API_KEY", "re_test", raising=False)
    monkeypatch.setattr(
        copies,
        "_resend_get",
        lambda url, key: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "id": "re-consult-backfill-1",
                "html": '<p><a href="https://proreadyengineer.com/consult/booking/C-XYZ999?t=LIVE_MANAGE_TOK">Manage</a></p>',
                "text": "Manage: https://proreadyengineer.com/consult/booking/C-XYZ999?t=LIVE_MANAGE_TOK",
                "last_event": "delivered",
            },
        ),
    )
    db = SessionLocal()
    try:
        row = EmailLog(
            scope_kind="consulting",
            scope_code="C-XYZ999",
            audience="client",
            template="consult_confirmed",
            subject="Booking confirmed",
            recipient="client@example.com",
            ok=True,
            provider_id="re-consult-backfill-1",
        )
        db.add(row)
        db.commit()
        assert copies.refresh(db, row) == ""
        assert "LIVE_MANAGE_TOK" not in row.body_html
        assert "LIVE_MANAGE_TOK" not in row.body_text
        assert "/consult/booking/C-XYZ999?t=(hidden)" in row.body_html
        assert "/consult/booking/C-XYZ999?t=(hidden)" in row.body_text
    finally:
        db.close()


def test_l3_9_software_stripe_webhook_runs_in_threadpool(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_software")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_software")

    class HookStripe:
        class Webhook:
            @staticmethod
            def construct_event(payload, sig, secret):
                return {"type": "invoice.paid", "data": {"object": {"subscription": "sub_tp_1"}}}

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: HookStripe)

    seen_calls: list[tuple[str, dict]] = []

    async def spy_threadpool(func, *args, **kwargs):
        seen_calls.append((func.__name__, kwargs))
        return func(*args, **kwargs)

    monkeypatch.setattr(sb, "run_in_threadpool", spy_threadpool)
    resp = client.post(
        "/api/software/webhook/stripe",
        json={},
        headers={"Stripe-Signature": "sig"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"received": True, "handled": False}
    assert seen_calls == [("handle_software_stripe_event", {})]


def test_l3_10_deactivate_license_enforces_per_key_rate_limit(client, monkeypatch):
    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={"product": "pro3dworks", "plan": "pro_yearly", "email": "deact-rl@shop.com"},
    )
    assert r.status_code == 201
    lic_key = r.json()["license_key"]

    counter = [0]

    def rotating_ip(_request):
        counter[0] += 1
        return f"203.0.113.{(counter[0] % 200) + 1}"

    monkeypatch.setattr(sb, "_ip", rotating_ip)

    for _ in range(20):
        resp = client.post(
            "/api/software/license/deactivate",
            json={
                "product": "pro3dworks",
                "license_key": lic_key,
                "machine_id": "mach-deact-rl-1",
            },
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/api/software/license/deactivate",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-deact-rl-1",
        },
    )
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_l3_11_software_asset_path_validation_blocks_open_redirects(client):
    bad_paths = [
        "https://evil.com/malware.exe",
        "http://evil.com/malware.exe",
        "//evil.com/malware.exe",
        "///evil.com/malware.exe",
        "javascript:alert(1)",
        "/downloads/../../etc/passwd",
        "/downloads/bad\\file.exe",
        "/downloads/bad\r\nX-Inject: 1",
        "downloads/no-leading-slash.exe",
    ]
    for idx, bad in enumerate(bad_paths):
        r_create = client.post(
            "/api/admin/software",
            headers=ADMIN,
            json={
                "slug": f"bad-asset-{idx}",
                "name": "Bad Asset",
                "asset_path": bad,
            },
        )
        assert r_create.status_code == 422, f"Expected 422 for {bad!r}, got {r_create.status_code}"

    ok_create = client.post(
        "/api/admin/software",
        headers=ADMIN,
        json={
            "slug": "good-asset-check",
            "name": "Good Asset",
            "asset_path": "/downloads/GoodAsset-1.0.zip",
        },
    )
    assert ok_create.status_code == 201
    for bad in bad_paths:
        r_patch = client.patch(
            "/api/admin/software/good-asset-check",
            headers=ADMIN,
            json={"asset_path": bad},
        )
        assert r_patch.status_code == 422, f"Expected 422 on PATCH for {bad!r}"


def test_l5_5_software_ui_labels_match_desktop_app(client):
    html = E.software_license_delivered_html(
        full_name="Sam",
        product_name="Pro3DWorks",
        plan_label="Pro Monthly",
        license_key="P3DW-2345-6789-ABCD-EFGH",
        max_seats=3,
        download_url="https://proreadyengineer.com/download/pro3dworks-installer",
        portal_url="https://proreadyengineer.com/products/pro3dworks#manage-license",
    )
    assert "Activate License Key" not in html
    assert "Help &rarr; License, 15-Day Trial &amp; Billing" in html
    assert "Activate Key" in html

    r = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "label-409@shop.com",
            "max_seats": 1,
        },
    )
    assert r.status_code == 201
    lic_key = r.json()["license_key"]
    assert (
        client.post(
            "/api/software/license/activate",
            json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-lbl-0001"},
        ).status_code
        == 200
    )
    r_full = client.post(
        "/api/software/license/activate",
        json={"product": "pro3dworks", "license_key": lic_key, "machine_id": "mach-lbl-0002"},
    )
    assert r_full.status_code == 409
    detail = r_full.json()["detail"]
    assert "License Manager" not in detail
    assert "Help -> License, 15-Day Trial & Billing..." in detail
    assert "Deactivate This PC" in detail

    welcome_src = (
        Path(__file__).resolve().parents[2] / "src" / "pages" / "products" / "Pro3DWorksWelcome.tsx"
    ).read_text(encoding="utf-8")
    assert "Help → License, 15-Day Trial &amp; Billing…" in welcome_src
    assert "Activate Key" in welcome_src
    assert "license_key_masked" in welcome_src


def test_l3_11_3_webhooks_verify_signature_before_db_and_honor_get_db_override(client, monkeypatch):
    from app.db import get_db

    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_webhook")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_webhook")

    class BadSigStripe:
        class Webhook:
            @staticmethod
            def construct_event(payload, sig, secret):
                raise ValueError("bad signature")

    monkeypatch.setattr(checkout_routes, "_stripe", lambda: BadSigStripe)

    db_calls: list[str] = []

    def fail_if_opened():
        db_calls.append("opened")
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = fail_if_opened
    try:
        r_sw = client.post(
            "/api/software/webhook/stripe",
            json={},
            headers={"Stripe-Signature": "bad"},
        )
        assert r_sw.status_code == 400
        r_ac = client.post(
            "/api/academy/webhook/stripe",
            json={},
            headers={"Stripe-Signature": "bad"},
        )
        assert r_ac.status_code == 400
        assert db_calls == [], "DB session must not open when Stripe signature verification fails"

        class OkStripe:
            class Webhook:
                @staticmethod
                def construct_event(payload, sig, secret):
                    return {"type": "invoice.paid", "data": {"object": {"subscription": "sub_override_none"}}}

        monkeypatch.setattr(checkout_routes, "_stripe", lambda: OkStripe)

        seen_threads: list[int] = []

        def tracked_override():
            seen_threads.append(threading.get_ident())
            s = SessionLocal()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = tracked_override
        r_sw_ok = client.post(
            "/api/software/webhook/stripe",
            json={},
            headers={"Stripe-Signature": "good"},
        )
        assert r_sw_ok.status_code == 200
        r_ac_ok = client.post(
            "/api/academy/webhook/stripe",
            json={},
            headers={"Stripe-Signature": "good"},
        )
        assert r_ac_ok.status_code == 200
        assert len(seen_threads) == 2
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_l3_11_4_lock_license_row_handles_autobegin_and_active_tx():
    from sqlalchemy import text

    db = SessionLocal()
    try:
        lic = SoftwareLicense(
            product="pro3dworks",
            license_key="P3DW-LOCK-1111-2222-3333",
            plan="pro_monthly",
            status="active",
            email="lock-tx@shop.com",
            max_seats=3,
        )
        db.add(lic)
        db.commit()
        db.refresh(lic)

        # 1. After a SELECT (SQLAlchemy DEFERRED autobegin), lock_license_row drops stale snapshot cleanly
        db.execute(text("SELECT 1"))
        assert db.in_transaction()
        with sl.lock_license_row(db, lic.id) as locked:
            assert locked is not None and locked.id == lic.id

        # 2. Inside an explicit DML transaction, lock_license_row does not raise "cannot start a transaction within a transaction"
        db.execute(
            text("UPDATE software_licenses SET company = 'TxCo' WHERE id = :id"),
            {"id": lic.id},
        )
        with sl.lock_license_row(db, lic.id) as locked2:
            assert locked2 is not None and locked2.company == "TxCo"
        db.commit()
    finally:
        db.close()


def test_l3_11_5_ip_strips_ports_unwraps_ipv4_mapped_and_combines_xff_headers(monkeypatch):
    def make_req(client_host: str, header_pairs: list[tuple[str, str]]) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/software/plans",
            "headers": [(k.lower().encode(), v.encode()) for k, v in header_pairs],
            "client": (client_host, 12345),
        }
        return Request(scope)

    settings = get_settings()
    monkeypatch.setattr(settings, "TRUST_CF_CONNECTING_IP", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "173.245.48.0/20")

    # Multiple X-Forwarded-For headers combined in order + ports stripped + IPv4-mapped unwrapped
    req_multi = make_req(
        "::ffff:10.0.0.5",
        [
            ("X-Forwarded-For", "198.51.100.10:54321"),
            ("X-Forwarded-For", "[::ffff:173.245.48.25]:8443, [::1]:9000"),
            ("CF-Connecting-IP", "203.0.113.44:443"),
        ],
    )
    assert sb._ip(req_multi) == "203.0.113.44"

    # IPv6 with port stripped when XFF selects client hop
    monkeypatch.setattr(settings, "TRUST_CF_CONNECTING_IP", False)
    req_v6 = make_req(
        "[::1]:1234",
        [
            ("X-Forwarded-For", "[2001:db8::42]:51234"),
            ("X-Forwarded-For", "::ffff:192.168.1.2"),
        ],
    )
    assert sb._ip(req_v6) == "2001:db8::42"

    # Untrusted peer with port and IPv4-mapped prefix returns unwrapped IPv4
    assert sb._ip(make_req("::ffff:198.51.100.77", [])) == "198.51.100.77"
    assert sb._ip(make_req("198.51.100.78:9999", [])) == "198.51.100.78"


def test_l3_11_7_redaction_and_shell_escaping(monkeypatch):
    # Lowercase p3dw-... key and padded P3DW1.<payload>=.<sig>== envelope are redacted
    raw = (
        "Key p3dw-abcd-efgh-ijkl-mnop and "
        "Env P3DW1.eyJlbWFpbCI6ImJ1eWVyQHNob3AuY29tIn0=.sig_value_123=="
    )
    redacted = copies.redact_secrets(raw)
    assert "p3dw-abcd-efgh-ijkl-mnop" not in redacted
    assert "p3dw-****-****-****-mnop" in redacted
    assert "eyJlbWFpbCI6ImJ1eWVyQHNob3AuY29tIn0=" not in redacted
    assert "sig_value_123==" not in redacted
    assert "P3DW1.(hidden).(hidden)" in redacted
    assert copies.redact_secrets(redacted) == redacted

    # _log_email redacts subject and error
    db = SessionLocal()
    try:
        E._log_email(
            db,
            scope_kind="software",
            scope_code="pro3dworks",
            audience="buyer",
            template="test_redact_log",
            subject="Key p3dw-1234-5678-90ab-cdef failed",
            recipient="redact-log@shop.com",
            ok=False,
            error="Error for P3DW1.eyJhIjoxfQ==.sig== portal https://billing.stripe.com/p/session/bps_secret",
        )
        row = (
            db.query(EmailLog)
            .filter(EmailLog.recipient == "redact-log@shop.com", EmailLog.template == "test_redact_log")
            .one()
        )
        assert "1234-5678-90ab" not in row.subject
        assert "p3dw-****-****-****-cdef" in row.subject
        assert "eyJhIjoxfQ==" not in row.error
        assert "bps_secret" not in row.error
        assert "P3DW1.(hidden).(hidden)" in row.error
    finally:
        db.close()

    # _shell escapes eyebrow and heading
    rendered = E._shell('<script>alert(1)</script>', '<img src=x onerror=alert(1)> & Co', "<p>ok</p>")
    assert "<script>alert(1)</script>" not in rendered
    assert "<img src=x" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=alert(1)&gt; &amp; Co" in rendered


def test_l3_11_8_encoded_path_traversal_and_download_function_guards(client):
    encoded_bad_paths = [
        "/downloads/%2e%2e/etc/passwd",
        "/downloads/%2E%2E/etc/passwd",
        "/downloads/%252e%252e/etc/passwd",
        "/downloads/%2f%2fevil.com/x.exe",
        "/downloads/bad%5cfile.exe",
        "/downloads/bad%0d%0aX-Inject:1",
        "/%2f/evil.com/x.exe",
    ]
    for idx, bad in enumerate(encoded_bad_paths):
        r = client.post(
            "/api/admin/software",
            headers=ADMIN,
            json={
                "slug": f"enc-bad-asset-{idx}",
                "name": "Encoded Bad Asset",
                "asset_path": bad,
            },
        )
        assert r.status_code == 422, f"Expected 422 for {bad!r}, got {r.status_code}"

    dl_js = (
        Path(__file__).resolve().parents[2] / "functions" / "download" / "[[slug]].js"
    ).read_text(encoding="utf-8")
    assert f"PRO3DWORKS_VERSION = '{_published_pro3dworks_version()}'" in dl_js
    assert "Object.hasOwn(STATIC_ASSET_PATHS, slug)" in dl_js
    assert "/%2e/i" in dl_js and "/%2f/i" in dl_js and "/%5c/i" in dl_js
    assert "assetUrl.pathname.startsWith('/downloads/')" in dl_js
    assert "'Cache-Control': 'no-store'" in dl_js


def test_l3_12_3_login_rate_limiting(client, monkeypatch):
    import bcrypt
    from app import rate_limit as rl
    from app.routes import auth as auth_routes

    settings = get_settings()
    pw_hash = bcrypt.hashpw(b"correct-password", bcrypt.gensalt(rounds=4)).decode()
    monkeypatch.setattr(settings, "ADMIN_PASSWORD_HASH", pw_hash)

    verify_calls = [0]
    orig_verify = auth_routes._verify_password

    def spy_verify(password: str, password_hash: str) -> bool:
        verify_calls[0] += 1
        return orig_verify(password, password_hash)

    monkeypatch.setattr(auth_routes, "_verify_password", spy_verify)

    # 1. Admin login per-email limit (8 attempts / 900s), then 429 + Retry-After before bcrypt
    rl.reset_login_rate_limits()
    for _ in range(8):
        r = client.post(
            "/api/admin/login",
            json={"email": "admin@example.com", "password": "wrong-password"},
        )
        assert r.status_code == 401
    assert verify_calls[0] == 8

    blocked_admin = client.post(
        "/api/admin/login",
        json={"email": "admin@example.com", "password": "wrong-password"},
    )
    assert blocked_admin.status_code == 429
    assert blocked_admin.headers.get("Retry-After") == "900"
    assert verify_calls[0] == 8  # rate limit triggered before bcrypt

    # 2. Admin login per-IP limit (20 attempts across distinct emails)
    rl.reset_login_rate_limits()
    for i in range(20):
        r = client.post(
            "/api/admin/login",
            json={"email": f"probe-{i}@example.com", "password": "wrong-password"},
        )
        assert r.status_code == 401
    blocked_ip = client.post(
        "/api/admin/login",
        json={"email": "probe-21@example.com", "password": "wrong-password"},
    )
    assert blocked_ip.status_code == 429
    assert blocked_ip.headers.get("Retry-After") == "900"

    # 3. Compat /auth/login shares login limiter and enforces 429 + Retry-After before bcrypt
    rl.reset_login_rate_limits()
    compat_verify_calls = [0]
    from app.routes import compat as compat_routes

    def spy_compat_verify(password: str, password_hash: str) -> bool:
        compat_verify_calls[0] += 1
        return False

    monkeypatch.setattr(compat_routes, "verify_password", spy_compat_verify)
    # Create one learner with a password hash so verify_password would run if reached
    signup_r = client.post(
        "/auth/signup",
        json={"email": "compat-rl@example.com", "password": "secret-password-123"},
    )
    assert signup_r.status_code == 201

    for _ in range(8):
        r = client.post(
            "/auth/login",
            json={"email": "compat-rl@example.com", "password": "wrong-password"},
        )
        assert r.status_code == 401
    assert compat_verify_calls[0] == 8

    blocked_compat = client.post(
        "/auth/login",
        json={"email": "compat-rl@example.com", "password": "wrong-password"},
    )
    assert blocked_compat.status_code == 429
    assert blocked_compat.headers.get("Retry-After") == "900"
    assert compat_verify_calls[0] == 8


def test_l3_12_6_asset_path_requires_downloads_prefix(client):
    from app.routes.software import _validate_asset_path

    assert _validate_asset_path(None) is None
    assert _validate_asset_path("   ") == ""
    assert (
        _validate_asset_path("/downloads/Pro3DWorks-Setup-x64.exe")
        == "/downloads/Pro3DWorks-Setup-x64.exe"
    )

    for bad in ("/x", "/static/file.exe", "/downloads", "/api/healthz"):
        with pytest.raises(ValueError):
            _validate_asset_path(bad)
        r = client.post(
            "/api/admin/software",
            headers=ADMIN,
            json={
                "slug": f"non-dl-asset-{abs(hash(bad)) % 10000}",
                "name": "Bad Prefix Asset",
                "asset_path": bad,
            },
        )
        assert r.status_code == 422, f"Expected 422 for {bad!r}, got {r.status_code}"


def _published_pro3dworks_version() -> str:
    """The Pro3DWorks version the website publishes (public/pro3dworks-version.json)."""
    manifest = Path(__file__).resolve().parents[2] / "public" / "pro3dworks-version.json"
    return json.loads(manifest.read_text(encoding="utf-8"))["version"]
