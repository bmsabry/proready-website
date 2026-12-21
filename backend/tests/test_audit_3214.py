"""Regression tests for v3.2.14 audit fixes (L3-14-1..5, L3-14-7, L5-14-1..2)."""
from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import conftest  # noqa: F401
from app import academy as academy_svc
from app import rate_limit as rl
from app import software_licensing as sl
from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import (
    Course,
    EmailLog,
    Learner,
    Module,
    ModuleGrant,
    Product,
    SoftwareLicense,
    SoftwareWebhookEvent,
)
from app.routes import academy as academy_routes
from app.routes import checkout as checkout_routes
from app.routes import compat as compat_routes
from app.routes import consult as consult_routes
from app.routes import software_billing as sb
from app.routes import support as support_routes

ADMIN = {"Authorization": f"Bearer {conftest.ADMIN_TOKEN}"}
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_sw_limits():
    sb.reset_rate_limits()
    rl.reset_all()
    yield
    sb.reset_rate_limits()
    rl.reset_all()


# -----------------------------------------------------------------------------
# L3-14-1: Passwordless signup hardening
# -----------------------------------------------------------------------------


def test_l3_14_1_module_grant_blocks_signup_and_staff_or_inactive_rejected(client):
    db = SessionLocal()
    try:
        prod = db.get(Product, "audit-3214-course")
        if prod is None:
            prod = Product(code="audit-3214-course", title="Audit Course", status="live")
            db.add(prod)
            db.flush()
        mod = Module(
            product_code="audit-3214-course",
            code="A3214-01",
            title="Module 1",
            position=1,
        )
        db.add(mod)
        db.flush()

        granted_learner = Learner(email="grant-only-3214@example.com", full_name="Grantee")
        staff_learner = Learner(
            email="staff-3214@example.com", full_name="Staff", is_staff=True
        )
        disabled_learner = Learner(
            email="disabled-3214@example.com",
            full_name="Disabled",
            status="disabled",
            password_hash=compat_routes.hash_password("existing-secret-123"),
        )
        revoked_grant_learner = Learner(
            email="revoked-grant-3214@example.com", full_name="Revoked"
        )
        db.add_all([granted_learner, staff_learner, disabled_learner, revoked_grant_learner])
        db.flush()

        db.add(
            ModuleGrant(
                learner_id=granted_learner.id,
                module_id=mod.id,
                status="active",
            )
        )
        db.add(
            ModuleGrant(
                learner_id=revoked_grant_learner.id,
                module_id=mod.id,
                status="revoked",
            )
        )
        db.commit()

        assert academy_svc.any_active_enrollment(db, granted_learner) is True
        assert academy_svc.any_active_enrollment(db, revoked_grant_learner) is False
    finally:
        db.close()

    # Passwordless ModuleGrant learner cannot be claimed via /auth/signup
    r_signup = client.post(
        "/auth/signup",
        json={"email": "grant-only-3214@example.com", "password": "attacker-password-1"},
    )
    assert r_signup.status_code == 403

    # /auth/login still surfaces the magic-link recovery hint for passwordless grant holder
    r_login = client.post(
        "/auth/login",
        json={"email": "grant-only-3214@example.com", "password": "anything-at-all"},
    )
    assert r_login.status_code == 401
    assert "no password yet" in r_login.json()["detail"].lower()

    # Existing staff row cannot be claimed via /auth/signup
    r_staff = client.post(
        "/auth/signup",
        json={"email": "staff-3214@example.com", "password": "attacker-password-1"},
    )
    assert r_staff.status_code == 403

    # Inactive/disabled row returns 403 (before 409)
    r_disabled = client.post(
        "/auth/signup",
        json={"email": "disabled-3214@example.com", "password": "attacker-password-1"},
    )
    assert r_disabled.status_code == 403


# -----------------------------------------------------------------------------
# L3-14-2: Trusted-proxy IP extraction & bounded rate-limit windows
# -----------------------------------------------------------------------------


def test_l3_14_2_plain_dict_headers_and_trusted_proxy_extraction():
    class DictReq:
        def __init__(self, host: str, headers: dict[str, str]):
            self.client = type("C", (), {"host": host})()
            self.headers = headers

    # rate_limit.client_ip works with plain dict headers (no .getlist)
    assert (
        rl.client_ip(DictReq("127.0.0.1", {"x-forwarded-for": "198.51.100.7, 10.0.0.2"}))
        == "198.51.100.7"
    )
    assert (
        rl.client_ip(DictReq("192.0.2.200", {"x-forwarded-for": "198.51.100.7"}))
        == "192.0.2.200"
    )

    # consult.py uses bounded rate_limit._Window
    assert consult_routes._Window is rl._Window
    assert consult_routes.LIMITS["quote"].max_keys == 10_000

    def make_req(host: str, headers: dict[str, str]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/support/contact",
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                "client": (host, 12345),
            }
        )

    # Untrusted peer cannot spoof academy._client_ip or support._request_meta
    untrusted = make_req(
        "192.0.2.200",
        {"X-Forwarded-For": "203.0.113.5", "CF-Connecting-IP": "203.0.113.6"},
    )
    assert academy_routes._client_ip(untrusted) == "192.0.2.200"
    assert support_routes._request_meta(untrusted)["ip"] == "192.0.2.200"
    assert consult_routes._ip(untrusted) == "192.0.2.200"

    # Trusted proxy peer extracts rightmost untrusted XFF hop
    proxied = make_req("127.0.0.1", {"X-Forwarded-For": "198.51.100.1, 203.0.113.55, 10.0.0.3"})
    assert academy_routes._client_ip(proxied) == "203.0.113.55"
    assert support_routes._request_meta(proxied)["ip"] == "203.0.113.55"
    assert consult_routes._ip(proxied) == "203.0.113.55"


# -----------------------------------------------------------------------------
# L3-14-3: Per-IP rate limits on public write/auth endpoints
# -----------------------------------------------------------------------------


def test_l3_14_3_public_write_and_auth_ip_rate_limits(client):
    # 1. /api/support/contact: 15/3600s
    for i in range(15):
        r = client.post(
            "/api/support/contact",
            json={
                "email": f"rl-sup-{i}@example.com",
                "subject": "Help",
                "message": "Question",
                "website": "bot-honeypot",
            },
        )
        assert r.status_code == 201
    blocked_sup = client.post(
        "/api/support/contact",
        json={
            "email": "rl-sup-16@example.com",
            "subject": "Help",
            "message": "Question",
            "website": "bot-honeypot",
        },
    )
    assert blocked_sup.status_code == 429
    assert blocked_sup.headers.get("Retry-After") == "3600"

    # 2. /api/register: 10/3600s
    db = SessionLocal()
    try:
        if db.query(Course).filter(Course.code == "rl-3214-course").one_or_none() is None:
            db.add(
                Course(
                    code="rl-3214-course",
                    title="RL Course",
                    start_date=date(2027, 1, 15),
                    total_seats=50,
                    status="open",
                )
            )
            db.commit()
    finally:
        db.close()

    for i in range(10):
        r = client.post(
            "/api/register",
            json={
                "full_name": "Tester",
                "email": f"rl-reg-{i}@example.com",
                "job_title": "Eng",
                "company": "Co",
                "years_experience": "5",
                "location": "US",
                "course_code": "rl-3214-course",
                "website": "bot",
            },
        )
        assert r.status_code == 200
    blocked_reg = client.post(
        "/api/register",
        json={
            "full_name": "Tester",
            "email": "rl-reg-11@example.com",
            "job_title": "Eng",
            "company": "Co",
            "years_experience": "5",
            "location": "US",
            "course_code": "rl-3214-course",
            "website": "bot",
        },
    )
    assert blocked_reg.status_code == 429
    assert blocked_reg.headers.get("Retry-After") == "3600"

    # 3. /api/academy/auth/request-link: 15/900s
    for i in range(15):
        r = client.post(
            "/api/academy/auth/request-link",
            json={"email": f"nobody-{i}@example.com"},
        )
        assert r.status_code == 200
    blocked_link = client.post(
        "/api/academy/auth/request-link",
        json={"email": "nobody-16@example.com"},
    )
    assert blocked_link.status_code == 429
    assert blocked_link.headers.get("Retry-After") == "900"

    # 4. /api/academy/auth/verify: 30/900s
    for _ in range(30):
        r = client.post(
            "/api/academy/auth/verify",
            json={"token": "invalid-token-1234567890"},
        )
        assert r.status_code == 400
    blocked_ver = client.post(
        "/api/academy/auth/verify",
        json={"token": "invalid-token-1234567890"},
    )
    assert blocked_ver.status_code == 429
    assert blocked_ver.headers.get("Retry-After") == "900"

    # reset_all clears all new limiters
    rl.reset_all()
    assert (
        client.post(
            "/api/academy/auth/request-link",
            json={"email": "after-reset@example.com"},
        ).status_code
        == 200
    )


# -----------------------------------------------------------------------------
# L3-14-4: Cache-Control: no-store on sensitive endpoints
# -----------------------------------------------------------------------------


def test_l3_14_4_no_store_headers_on_sensitive_endpoints(client):
    sensitive_calls = [
        client.get("/api/admin/software", headers=ADMIN),
        client.get("/api/admin/software"),
        client.post("/api/academy/auth/request-link", json={"email": "cc@example.com"}),
        client.get("/api/academy/me"),
        client.get("/auth/me"),
        client.post("/api/software/billing-portal", json={"email": "none@example.com"}),
    ]
    for resp in sensitive_calls:
        assert "no-store" in (resp.headers.get("cache-control") or "").lower()
        assert resp.headers.get("pragma") == "no-cache"

    # Public GET /api/software/plans is exempt
    plans = client.get("/api/software/plans")
    assert plans.status_code == 200
    assert "no-store" not in (plans.headers.get("cache-control") or "").lower()


# -----------------------------------------------------------------------------
# L3-14-5: Stripe webhook idempotency/ordering & atomic activate_license
# -----------------------------------------------------------------------------


def test_l3_14_5_webhook_idempotency_monotonic_period_and_atomic_activate(
    client, monkeypatch
):
    r_comp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "pro_monthly",
            "email": "idem-3214@shop.com",
        },
    )
    assert r_comp.status_code == 201
    lic_id = r_comp.json()["id"]
    lic_key = r_comp.json()["license_key"]

    now = datetime.now(timezone.utc)
    t_future = int((now + timedelta(days=45)).timestamp())
    t_older = int((now + timedelta(days=15)).timestamp())
    t_newer = int((now + timedelta(days=75)).timestamp())

    # _extract_invoice_period_end returns max across lines.data
    assert sl._extract_invoice_period_end(
        {
            "lines": {
                "data": [
                    {"period": {"end": t_older}},
                    {"period": {"end": t_newer}},
                    {"period": {"end": t_future}},
                ]
            }
        }
    ) == datetime.fromtimestamp(float(t_newer), tz=timezone.utc)

    db = SessionLocal()
    try:
        lic = db.get(SoftwareLicense, lic_id)
        assert lic is not None
        lic.stripe_subscription_id = "sub_idem_3214"
        lic.current_period_end = datetime.fromtimestamp(float(t_future), tz=timezone.utc)
        db.commit()

        # Older invoice.paid does not move current_period_end backwards
        assert sl.handle_software_stripe_event(
            db,
            "invoice.paid",
            {
                "id": "in_old_3214",
                "subscription": "sub_idem_3214",
                "lines": {"data": [{"period": {"end": t_older}}]},
            },
            event_id="evt_paid_old_3214",
        )
        db.refresh(lic)
        assert int(sl._ensure_utc(lic.current_period_end).timestamp()) == t_future

        # Replay of same event_id short-circuits (returns True, does not mutate)
        assert (
            db.query(SoftwareWebhookEvent)
            .filter(SoftwareWebhookEvent.event_id == "evt_paid_old_3214")
            .count()
            == 1
        )
        lic.current_period_end = datetime.fromtimestamp(float(t_newer), tz=timezone.utc)
        db.commit()
        assert sl.handle_software_stripe_event(
            db,
            "invoice.paid",
            {
                "id": "in_old_3214",
                "subscription": "sub_idem_3214",
                "lines": {"data": [{"period": {"end": t_future}}]},
            },
            event_id="evt_paid_old_3214",
        )
        db.refresh(lic)
        assert int(sl._ensure_utc(lic.current_period_end).timestamp()) == t_newer

        # Stale invoice.payment_failed (inv_period_end <= existing_end while active) is ignored
        emails_before = (
            db.query(EmailLog)
            .filter(
                EmailLog.recipient == "idem-3214@shop.com",
                EmailLog.template == "software_payment_failed",
            )
            .count()
        )
        assert sl.handle_software_stripe_event(
            db,
            "invoice.payment_failed",
            {
                "id": "in_stale_fail_3214",
                "subscription": "sub_idem_3214",
                "lines": {"data": [{"period": {"end": t_future}}]},
            },
            event_id="evt_stale_fail_3214",
        )
        db.refresh(lic)
        assert lic.status == "active"
        assert (
            db.query(EmailLog)
            .filter(
                EmailLog.recipient == "idem-3214@shop.com",
                EmailLog.template == "software_payment_failed",
            )
            .count()
            == emails_before
        )

        # Fresh failure (inv_period_end > existing_end) marks past_due and emails once
        t_next_fail = int((now + timedelta(days=105)).timestamp())
        assert sl.handle_software_stripe_event(
            db,
            "invoice.payment_failed",
            {
                "id": "in_fail_1_3214",
                "subscription": "sub_idem_3214",
                "lines": {"data": [{"period": {"end": t_next_fail}}]},
            },
            event_id="evt_fail_1_3214",
        )
        db.refresh(lic)
        assert lic.status == "past_due"
        assert (
            db.query(EmailLog)
            .filter(
                EmailLog.recipient == "idem-3214@shop.com",
                EmailLog.template == "software_payment_failed",
            )
            .count()
            == emails_before + 1
        )

        # Second failure while already past_due (new event_id) skips duplicate email
        assert sl.handle_software_stripe_event(
            db,
            "invoice.payment_failed",
            {
                "id": "in_fail_2_3214",
                "subscription": "sub_idem_3214",
                "lines": {"data": [{"period": {"end": t_next_fail}}]},
            },
            event_id="evt_fail_2_3214",
        )
        assert (
            db.query(EmailLog)
            .filter(
                EmailLog.recipient == "idem-3214@shop.com",
                EmailLog.template == "software_payment_failed",
            )
            .count()
            == emails_before + 1
        )

        # Non-software event returns False and never records SoftwareWebhookEvent
        assert (
            sl.handle_software_stripe_event(
                db,
                "invoice.paid",
                {"id": "in_other_svc", "subscription": "sub_unknown_other_service"},
                event_id="evt_non_sw_3214",
            )
            is False
        )
        assert (
            db.query(SoftwareWebhookEvent)
            .filter(SoftwareWebhookEvent.event_id == "evt_non_sw_3214")
            .one_or_none()
            is None
        )
    finally:
        db.close()

    # Perpetual build_epoch re-checked under lock inside activate_machine_seat
    r_perp = client.post(
        "/api/admin/software/licenses/comp",
        headers=ADMIN,
        json={
            "product": "pro3dworks",
            "plan": "perpetual",
            "email": "perp-lock-3214@shop.com",
        },
    )
    assert r_perp.status_code == 201
    perp_id = r_perp.json()["id"]
    perp_key = r_perp.json()["license_key"]

    orig_activate = sl.activate_machine_seat

    def tighten_updates_before_lock(db_arg, lic_arg, **kw):
        other = SessionLocal()
        try:
            row = other.get(SoftwareLicense, perp_id)
            assert row is not None
            row.updates_until = datetime.now(timezone.utc) - timedelta(days=10)
            other.commit()
        finally:
            other.close()
        return orig_activate(db_arg, lic_arg, **kw)

    monkeypatch.setattr(sb, "activate_machine_seat", tighten_updates_before_lock)
    future_epoch = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp())
    r_act = client.post(
        "/api/software/license/activate",
        json={
            "product": "pro3dworks",
            "license_key": perp_key,
            "machine_id": "mach-perp-lock-1",
            "build_epoch": future_epoch,
        },
    )
    assert r_act.status_code == 403

    # Also verify activate_license calls issue_license_token while holding the lock
    monkeypatch.setattr(sb, "activate_machine_seat", orig_activate)
    issued_under_lock: list[bool] = []
    orig_issue = sl.issue_license_token

    def spy_issue(lic_arg, **kw):
        issued_under_lock.append(sl._NON_FOR_UPDATE_SEAT_LOCK._is_owned())
        return orig_issue(lic_arg, **kw)

    monkeypatch.setattr(sl, "issue_license_token", spy_issue)
    db = SessionLocal()
    try:
        row = db.get(SoftwareLicense, lic_id)
        assert row is not None
        row.status = "active"
        db.commit()
    finally:
        db.close()

    r_ok = client.post(
        "/api/software/license/activate",
        json={
            "product": "pro3dworks",
            "license_key": lic_key,
            "machine_id": "mach-lock-check-1",
        },
    )
    assert r_ok.status_code == 200
    assert issued_under_lock == [True]


# -----------------------------------------------------------------------------
# L3-14-7: Safe Content-Disposition filename in academy asset download
# -----------------------------------------------------------------------------


def test_l3_14_7_safe_content_disposition_sanitization(client):
    cd1 = academy_routes._safe_content_disposition(
        'dir/sub\\evil"\r\nX-Injected: bad\x00.xlsx'
    )
    assert "\r" not in cd1 and "\n" not in cd1
    assert "/" not in cd1 and "\\" not in cd1
    assert cd1 == 'attachment; filename="dirsubevilX-Injected: bad.xlsx"'

    cd_utf = academy_routes._safe_content_disposition("résumé_日本語.pdf")
    assert 'filename="resume_.pdf"' in cd_utf
    assert "filename*=UTF-8''" in cd_utf
    assert "%E6%97%A5%E6%9C%AC%E8%AA%9E" in cd_utf

    # End-to-end download via /api/academy/asset/{lesson_id}
    prod_code = "cd-sanitize-3214"
    assert (
        client.post(
            "/api/admin/academy/products",
            headers=ADMIN,
            json={"code": prod_code, "title": "CD Sanitize", "status": "draft", "sequential_gate": False},
        ).status_code
        == 200
    )
    mod = client.post(
        f"/api/admin/academy/products/{prod_code}/modules",
        headers=ADMIN,
        json={"code": "CD-01", "title": "CD Module", "position": 1},
    ).json()
    assert (
        client.post(
            "/api/admin/academy/assets",
            headers=ADMIN,
            json={
                "key": "cd-3214.xlsx",
                "filename": 'bad/dir\\résumé"\r\nX-Test: 1.xlsx',
                "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "data_b64": base64.b64encode(b"PK\x03\x04 data").decode(),
            },
        ).status_code
        == 200
    )
    lesson = client.post(
        f"/api/admin/academy/modules/{mod['module_id']}/lessons",
        headers=ADMIN,
        json={
            "code": "CD-01-X01",
            "title": "Workbook",
            "kind": "calculator",
            "position": 1,
            "asset_path": "blob:cd-3214.xlsx",
        },
    ).json()
    student_email = "cd-student-3214@example.com"
    assert (
        client.post(
            "/api/admin/academy/grant",
            headers=ADMIN,
            json={"email": student_email, "product_code": prod_code, "send_email_invite": False},
        ).status_code
        == 200
    )
    session = TestClient(app, base_url="https://testserver")
    tok = (
        session.post(
            "/api/admin/academy/login-link",
            headers=ADMIN,
            json={"email": student_email, "send_email": False},
        )
        .json()["link"]
        .split("token=")[1]
    )
    assert session.post("/api/academy/auth/verify", json={"token": tok}).status_code == 200
    terms_ver = session.get("/api/academy/me").json()["terms_version"]
    assert session.post("/api/academy/accept-terms", json={"version": terms_ver}).status_code == 200

    dl = session.get(f"/api/academy/asset/{lesson['lesson_id']}")
    assert dl.status_code == 200
    disp = dl.headers.get("content-disposition", "")
    assert "\r" not in disp and "\n" not in disp and "/" not in disp and "\\" not in disp
    assert "filename*=UTF-8''" in disp
    assert 'filename="baddirresumeX-Test: 1.xlsx"' in disp


# -----------------------------------------------------------------------------
# L5-14-1 & L5-14-2: Version 3.2.14 & same-origin /downloads/ enforcement
# -----------------------------------------------------------------------------


def test_l5_14_version_3214_and_same_origin_downloads():
    dl_js = (REPO_ROOT / "functions" / "download" / "[[slug]].js").read_text(
        encoding="utf-8"
    )
    assert f"PRO3DWORKS_VERSION = '{_published_version()}'" in dl_js
    assert (
        "'pro3dworks-native-kit': '/downloads/Pro3DWorks-Windows-Native-Kit.zip'"
        in dl_js
    )
    assert "isCompiledStaticExternal" not in dl_js
    assert "github.com" not in dl_js

    manifest = json.loads(
        (REPO_ROOT / "public" / "pro3dworks-version.json").read_text(encoding="utf-8")
    )
    assert manifest["latest"] == manifest["version"] == manifest["latestVersion"]
    assert manifest["released"] == json.loads(
        (REPO_ROOT / "src" / "data" / "pro3dworks-highlights.json").read_text(encoding="utf-8")
    )["released"]
    assert (
        manifest["nativeKitUrl"]
        == "https://www.proreadyengineer.com/download/pro3dworks-native-kit"
    )

    products_ts = (REPO_ROOT / "src" / "data" / "products.ts").read_text(
        encoding="utf-8"
    )
    assert f"version: '{manifest['version']}'" in products_ts

    highlights = json.loads(
        (REPO_ROOT / "src" / "data" / "pro3dworks-highlights.json").read_text(
            encoding="utf-8"
        )
    )
    assert highlights["version"] == manifest["version"]


def _published_version() -> str:
    """The Pro3DWorks version the website publishes (public/pro3dworks-version.json)."""
    manifest = REPO_ROOT / "public" / "pro3dworks-version.json"
    return json.loads(manifest.read_text(encoding="utf-8"))["version"]
