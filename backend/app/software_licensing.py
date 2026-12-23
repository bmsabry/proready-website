"""Desktop software Ed25519 license signing, plan catalog & lifecycle helpers.

Signed license envelope format:
    P3DW1.<base64url(payload_json)>.<base64url(ed25519_sig_over_"P3DW1."+payload_b64u)>

Security & key management:
  `SOFTWARE_LICENSE_SIGNING_KEY` holds Base64 of the 32-byte Ed25519 private
  seed. The public key is compiled into Pro3DWorks desktop builds so verification
  works 100% offline. In local dev/pytest where `SOFTWARE_LICENSE_SIGNING_KEY`
  is empty, a deterministic test key is derived from SESSION_SECRET with a
  warning — never deploy to production with `SOFTWARE_LICENSE_SIGNING_KEY` empty.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Iterator, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import get_settings
from .emailer import (
    send_email,
    software_admin_sale_html,
    software_license_delivered_html,
    software_payment_failed_html,
    software_trial_welcome_html,
)
from .models import (
    EmailLog,
    SoftwareActivation,
    SoftwareLicense,
    SoftwarePayment,
    SoftwareTrial,
    SoftwareWebhookEvent,
)

log = logging.getLogger(__name__)

_NON_FOR_UPDATE_SEAT_LOCK = threading.RLock()

ENVELOPE_PREFIX = "P3DW1"
KEY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CURRENT_MAJOR_VERSION = 3

PLAN_CATALOG: dict[str, dict[str, Any]] = {
    "pro_monthly": {
        "code": "pro_monthly",
        "product": "pro3dworks",
        "tier": "pro",
        "label": "Pro Individual (Monthly — Founding Launch)",
        "short_label": "Pro Monthly",
        "amount_cents": 2900,
        "regular_cents": 3900,
        "currency": "usd",
        "interval": "month",
        "max_seats": 3,
        "allow_offline_file": False,
        "price_setting": "STRIPE_PRICE_P3DW_PRO_MONTHLY",
        "description": (
            "Full Pro3DWorks v3 suite for solo engineers and waterjet/CNC shops: "
            "unlimited PDF-to-DXF/DWG Waterjet exports, Native SolidWorks & NX bridge, "
            "B-Rep inspection, 1D Tolerance Stack-Up, PMI, Photoreal Studio & BYOK AI "
            "(up to 3 workstations; online check-in every 30 days + 7-day offline grace)."
        ),
    },
    "pro_yearly": {
        "code": "pro_yearly",
        "product": "pro3dworks",
        "tier": "pro",
        "label": "Pro Individual (Yearly — Founding Launch)",
        "short_label": "Pro Yearly",
        "amount_cents": 24900,
        "regular_cents": 34900,
        "currency": "usd",
        "interval": "year",
        "max_seats": 3,
        "allow_offline_file": False,
        "price_setting": "STRIPE_PRICE_P3DW_PRO_YEARLY",
        "description": (
            "Annual Pro3DWorks v3 license at Founding Launch savings (~28% off). "
            "Includes unlimited PDF-to-Waterjet DXF/DWG exports, SolidWorks & NX "
            "native viewer support, and all 3D inspection tools (up to 3 workstations; "
            "online check-in every 30 days + 7-day offline grace)."
        ),
    },
    "shop_monthly": {
        "code": "shop_monthly",
        "product": "pro3dworks",
        "tier": "shop",
        "label": "Shop / Team 5-Pack (Monthly)",
        "short_label": "Shop 5-Seat Monthly",
        "amount_cents": 14900,
        "regular_cents": 14900,
        "currency": "usd",
        "interval": "month",
        "max_seats": 5,
        "allow_offline_file": True,
        "price_setting": "STRIPE_PRICE_P3DW_SHOP_MONTHLY",
        "description": (
            "5 transferable team seats across office estimators, engineers & shop-floor "
            "waterjet controllers (online seats re-validate every 30 days + 7-day "
            "offline grace), plus air-gapped .p3dwlic offline license file option."
        ),
    },
    "shop_yearly": {
        "code": "shop_yearly",
        "product": "pro3dworks",
        "tier": "shop",
        "label": "Shop / Team 5-Pack (Yearly)",
        "short_label": "Shop 5-Seat Yearly",
        "amount_cents": 139000,
        "regular_cents": 139000,
        "currency": "usd",
        "interval": "year",
        "max_seats": 5,
        "allow_offline_file": True,
        "price_setting": "STRIPE_PRICE_P3DW_SHOP_YEARLY",
        "description": (
            "Annual 5-seat fabrication shop & engineering team pack (saves over 2 months vs. "
            "monthly; online seats re-validate every 30 days + 7-day offline grace) with "
            "offline .p3dwlic activation and managed no_external_network egress controls "
            "for air-gapped workstations."
        ),
    },
    "perpetual": {
        "code": "perpetual",
        "product": "pro3dworks",
        "tier": "perpetual",
        "label": "Perpetual v3 (One-Time)",
        "short_label": "Perpetual v3",
        "amount_cents": 59900,
        "regular_cents": 59900,
        "currency": "usd",
        "interval": None,
        "max_seats": 3,
        "allow_offline_file": True,
        "price_setting": "STRIPE_PRICE_P3DW_PERPETUAL",
        "description": (
            "Pay once and keep every Pro3DWorks v3.x build released during your 12 months of "
            "updates, permanently (up to 3 workstations). "
            "Online-activated keys re-validate every 30 days (+7-day grace); request a signed "
            ".p3dwlic file for permanent air-gapped workstations with zero internet."
        ),
    },
}


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_dev_or_test_env() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("ALLOW_DEV_LICENSE_KEY") == "1":
        return True
    env = (os.environ.get("ENVIRONMENT") or os.environ.get("APP_ENV") or "").strip().lower()
    return env in ("dev", "test", "local", "development")


def _private_key_from_settings() -> Ed25519PrivateKey:
    settings = get_settings()
    raw = (settings.SOFTWARE_LICENSE_SIGNING_KEY or "").strip()
    if raw:
        seed = base64.b64decode(raw)
        if len(seed) != 32:
            raise RuntimeError(
                "SOFTWARE_LICENSE_SIGNING_KEY must be the base64 of a 32-byte seed"
            )
        return Ed25519PrivateKey.from_private_bytes(seed)
    if not _is_dev_or_test_env():
        raise RuntimeError(
            "SOFTWARE_LICENSE_SIGNING_KEY must be set outside dev/test environments"
        )
    log.warning(
        "SOFTWARE_LICENSE_SIGNING_KEY unset — deriving software signing key from "
        "SESSION_SECRET. Set SOFTWARE_LICENSE_SIGNING_KEY in production."
    )
    seed = hashlib.sha256(
        b"proreadyengineer-software-license:" + (settings.SESSION_SECRET or "dev").encode()
    ).digest()
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_b64() -> str:
    pub = _private_key_from_settings().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(pub).decode("ascii")


def sign_envelope(payload: dict[str, Any]) -> str:
    """Sign a canonical JSON license payload into P3DW1.<b64u>.<sig_b64u>."""
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    payload_b64u = _b64u_encode(raw)
    signing_input = f"{ENVELOPE_PREFIX}.{payload_b64u}".encode("ascii")
    sig = _private_key_from_settings().sign(signing_input)
    return f"{ENVELOPE_PREFIX}.{payload_b64u}.{_b64u_encode(sig)}"


def verify_envelope(token: str) -> Optional[dict[str, Any]]:
    """Verify P3DW1.<payload>.<sig> against our public key; return dict or None."""
    try:
        parts = str(token or "").strip().split(".")
        if len(parts) != 3 or parts[0] != ENVELOPE_PREFIX:
            return None
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        sig = _b64u_decode(parts[2])
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64()))
        pub.verify(sig, signing_input)
        data = json.loads(_b64u_decode(parts[1]).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (InvalidSignature, ValueError, KeyError, UnicodeDecodeError):
        return None


def generate_license_key() -> str:
    """Generate a high-entropy, readable P3DW-XXXX-XXXX-XXXX-XXXX license key."""
    groups = [
        "".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(4)
    ]
    return "P3DW-" + "-".join(groups)


def mask_license_key(key: str) -> str:
    parts = key.split("-")
    if len(parts) >= 5:
        return f"{parts[0]}-****-****-****-{parts[-1]}"
    return "P3DW-****"


def issue_trial_token(trial: SoftwareTrial) -> str:
    started = _ensure_utc(trial.started_at) or datetime.now(timezone.utc)
    expires = _ensure_utc(trial.expires_at)
    exp_ts = int(expires.timestamp()) if expires else int((started + timedelta(days=15)).timestamp())
    payload = {
        "v": 1,
        "product": trial.product,
        "kind": "trial",
        "plan": "trial_15d",
        "status": "active",
        "license_key": "",
        "email": trial.email,
        "machine_id": trial.machine_id,
        "iat": int(datetime.now(timezone.utc).timestamp()),
        "exp": exp_ts,
        "grace_until": exp_ts,
        "updates_until": exp_ts,
        "valid_major": CURRENT_MAJOR_VERSION,
        "max_seats": 1,
        "jti": trial.token_jti,
        "issuer": "ProReadyEngineer LLC",
    }
    return sign_envelope(payload)


def _normalize_machine_ids(
    machine_ids: Optional[list[str]],
    max_seats: int,
    *,
    machine_id: str = "",
) -> Optional[list[str]]:
    if machine_ids is None:
        return None
    raw_ids = [m.strip().lower() for m in machine_ids if m and m.strip()]
    if "*" in raw_ids:
        raise ValueError("machine_ids must not contain wildcard '*'")
    clean_machine = (machine_id or "").strip().lower()
    if clean_machine and clean_machine != "*":
        raw_ids.append(clean_machine)
    clean_ids = list(dict.fromkeys(raw_ids))
    if not clean_ids:
        raise ValueError("machine_ids must not be empty when provided")
    if len(clean_ids) > max(1, int(max_seats or 1)):
        raise ValueError(
            f"Requested {len(clean_ids)} machine_ids exceeds max_seats ({max_seats})"
        )
    return clean_ids


def issue_license_status_token(
    lic: SoftwareLicense,
    *,
    machine_id: str,
    status: Optional[str] = None,
) -> str:
    """Sign a P3DW1 status token (e.g. revoked, expired, canceled, seat_deactivated)."""
    now = datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    effective_status = (status or lic.status or "revoked").strip().lower()
    period_end = _ensure_utc(lic.current_period_end)

    if effective_status == "revoked":
        exp_ts: Optional[int] = now_ts
        grace_ts: Optional[int] = now_ts
    elif lic.plan == "perpetual" and effective_status not in (
        "expired",
        "canceled",
        "seat_deactivated",
    ):
        exp_ts = None
        grace_ts = None
    else:
        if period_end is not None and int(period_end.timestamp()) <= now_ts:
            exp_ts = int(period_end.timestamp())
        else:
            exp_ts = now_ts
        grace_ts = exp_ts

    updates_dt = _ensure_utc(lic.updates_until)
    payload = {
        "v": 1,
        "product": lic.product,
        "kind": "license",
        "plan": lic.plan,
        "status": effective_status,
        "license_key": lic.license_key,
        "email": lic.email,
        "machine_id": machine_id,
        "iat": now_ts,
        "exp": exp_ts,
        "grace_until": grace_ts,
        "updates_until": int(updates_dt.timestamp()) if updates_dt else None,
        "valid_major": int(lic.valid_major_version or CURRENT_MAJOR_VERSION),
        "max_seats": int(lic.max_seats or 3),
        "issuer": "ProReadyEngineer LLC",
    }
    return sign_envelope(payload)


def issue_license_token(
    lic: SoftwareLicense,
    *,
    machine_id: str,
    machine_ids: Optional[list[str]] = None,
    online_perpetual: bool = False,
) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    grace_days = max(1, int(settings.SOFTWARE_OFFLINE_GRACE_DAYS))

    clean_ids = _normalize_machine_ids(
        machine_ids, int(lic.max_seats or 3), machine_id=machine_id
    )
    effective_machine_id = (machine_id or "").strip().lower()
    if clean_ids is not None and (not effective_machine_id or effective_machine_id == "*"):
        effective_machine_id = clean_ids[0]

    exp_ts: Optional[int] = None
    grace_ts: Optional[int] = None
    recheck_ts: Optional[int] = None
    if lic.plan != "perpetual":
        period_end = _ensure_utc(lic.current_period_end)
        if period_end is None:
            fallback_days = 366 if "yearly" in lic.plan else 32
            period_end = now + timedelta(days=fallback_days)
        exp_ts = int(period_end.timestamp())
        if lic.status in ("active", "past_due"):
            grace_ts = int((period_end + timedelta(days=grace_days)).timestamp())
        else:
            grace_ts = exp_ts
        if (
            online_perpetual
            and effective_machine_id != "*"
            and lic.status == "active"
        ):
            recheck_ts = (
                min(exp_ts, now_ts + 30 * 86400)
                if exp_ts is not None
                else now_ts + 30 * 86400
            )
            if grace_ts is not None:
                grace_ts = min(grace_ts, recheck_ts + 7 * 86400)
    elif online_perpetual and effective_machine_id != "*" and lic.status == "active":
        recheck_ts = now_ts + 30 * 86400
        grace_ts = recheck_ts + 7 * 86400

    updates_dt = _ensure_utc(lic.updates_until)
    payload: dict[str, Any] = {
        "v": 1,
        "product": lic.product,
        "kind": "license",
        "plan": lic.plan,
        "status": lic.status,
        "license_key": lic.license_key,
        "email": lic.email,
        "machine_id": effective_machine_id,
        "iat": now_ts,
        "exp": exp_ts,
        "grace_until": grace_ts,
        "updates_until": int(updates_dt.timestamp()) if updates_dt else None,
        "valid_major": int(lic.valid_major_version or CURRENT_MAJOR_VERSION),
        "max_seats": int(lic.max_seats or 3),
        "issuer": "ProReadyEngineer LLC",
    }
    if recheck_ts is not None:
        payload["recheck_after"] = recheck_ts
    if clean_ids is not None:
        payload["machine_ids"] = clean_ids
    return sign_envelope(payload)


def _match_existing_trial(
    db: Session,
    *,
    product: str,
    clean_email: str,
    clean_machine: str,
    now: datetime,
    max_trial_days: int,
) -> Optional[tuple[str, SoftwareTrial, dict[str, Any]]]:
    matches = db.execute(
        select(SoftwareTrial).where(
            SoftwareTrial.product == product,
            or_(
                SoftwareTrial.email == clean_email,
                SoftwareTrial.machine_id == clean_machine,
            ),
        )
    ).scalars().all()

    exact = next(
        (t for t in matches if t.email == clean_email and t.machine_id == clean_machine),
        None,
    )
    if exact is not None:
        exp = _ensure_utc(exact.expires_at)
        if exp is not None and exp > now:
            days_left = max(1, int((exp - now).total_seconds() // 86400) + 1)
            return "resumed", exact, {"days_remaining": min(max_trial_days, days_left)}
        return "expired", exact, {"days_remaining": 0}

    machine_taken = next((t for t in matches if t.machine_id == clean_machine), None)
    if machine_taken is not None:
        return "machine_used", machine_taken, {"days_remaining": 0}

    email_taken = next((t for t in matches if t.email == clean_email), None)
    if email_taken is not None:
        return "email_used", email_taken, {"days_remaining": 0}

    return None


def start_or_resume_trial(
    db: Session,
    *,
    product: str,
    email: str,
    machine_id: str,
    full_name: str = "",
    company: str = "",
    machine_name: str = "",
    app_version: str = "",
) -> tuple[str, SoftwareTrial, dict[str, Any]]:
    """Enforce 1x 15-day full-Pro trial per email AND per machine_id.

    Returns ("started"|"resumed"|"expired"|"email_used"|"machine_used", row, meta).
    """
    settings = get_settings()
    clean_email = email.strip().lower()
    clean_machine = machine_id.strip().lower()
    now = datetime.now(timezone.utc)

    existing = _match_existing_trial(
        db,
        product=product,
        clean_email=clean_email,
        clean_machine=clean_machine,
        now=now,
        max_trial_days=settings.SOFTWARE_TRIAL_DAYS,
    )
    if existing is not None:
        return existing

    trial_days = max(1, int(settings.SOFTWARE_TRIAL_DAYS))
    expires_at = now + timedelta(days=trial_days)
    row = SoftwareTrial(
        product=product,
        email=clean_email,
        full_name=full_name.strip()[:200],
        company=company.strip()[:200],
        machine_id=clean_machine,
        machine_name=machine_name.strip()[:200],
        app_version=app_version.strip()[:32],
        started_at=now,
        expires_at=expires_at,
        token_jti=secrets.token_hex(16),
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except IntegrityError:
        db.rollback()
        raced = _match_existing_trial(
            db,
            product=product,
            clean_email=clean_email,
            clean_machine=clean_machine,
            now=now,
            max_trial_days=settings.SOFTWARE_TRIAL_DAYS,
        )
        if raced is not None:
            return raced
        raise

    buy_url = f"{settings.SITE_URL}/products/pro3dworks#pricing"
    download_url = f"{settings.SITE_URL}/download/pro3dworks-installer"
    send_email(
        to=clean_email,
        subject="Your 15-day Pro3DWorks v3 trial is active",
        html=software_trial_welcome_html(
            full_name=row.full_name,
            product_name="Pro3DWorks",
            expires_at=expires_at,
            machine_name=row.machine_name,
            buy_url=buy_url,
            download_url=download_url,
        ),
        db=db,
        scope_kind="software",
        scope_code=product,
        audience="trial",
        template="software_trial_welcome",
    )
    return "started", row, {"days_remaining": trial_days}


def _reuse_activation_seat(
    db: Session,
    seat: SoftwareActivation,
    *,
    now: datetime,
    machine_name: str,
    app_version: str,
    used_seats: int,
    lic: Optional[SoftwareLicense] = None,
    token_out: Optional[dict[str, Any]] = None,
) -> tuple[bool, str, int]:
    seat.last_seen_at = now
    if machine_name.strip():
        seat.machine_name = machine_name.strip()[:200]
    if app_version.strip():
        seat.app_version = app_version.strip()[:32]
    db.flush()
    if token_out is not None and lic is not None:
        token_out["token"] = issue_license_token(
            lic,
            machine_id=seat.machine_id,
            online_perpetual=True,
        )
        token_out["lic"] = lic
    prev_expire = db.expire_on_commit
    if token_out is not None:
        db.expire_on_commit = False
    try:
        db.commit()
    finally:
        db.expire_on_commit = prev_expire
    return True, "reused", used_seats


def _is_license_entitled(
    lic: SoftwareLicense, now: Optional[datetime] = None
) -> bool:
    settings = get_settings()
    now = now or datetime.now(timezone.utc)
    if lic.status == "revoked":
        return False
    if lic.plan == "perpetual":
        return lic.status == "active"
    period_end = _ensure_utc(lic.current_period_end)
    grace_days = max(1, int(settings.SOFTWARE_OFFLINE_GRACE_DAYS))
    if lic.status == "active":
        return period_end is None or (period_end + timedelta(days=grace_days)) > now
    if lic.status == "past_due":
        return period_end is not None and (period_end + timedelta(days=grace_days)) > now
    if lic.status == "canceled":
        return period_end is not None and period_end > now
    return False


def _dialect_name(db: Session) -> str:
    try:
        bind = db.get_bind()
        return str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    except Exception:
        return ""


def _uses_row_locking(db: Session) -> bool:
    return _dialect_name(db) in ("postgresql", "mysql", "mariadb", "oracle")


@contextmanager
def lock_license_row(
    db: Session, lic_id: int
) -> Iterator[Optional[SoftwareLicense]]:
    """Serialize license/seat mutations across PostgreSQL (FOR UPDATE) and SQLite (RLock + BEGIN IMMEDIATE)."""
    dialect = _dialect_name(db)
    if dialect != "sqlite" and _uses_row_locking(db):
        locked = db.execute(
            select(SoftwareLicense)
            .where(SoftwareLicense.id == lic_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        yield locked
        return

    with _NON_FOR_UPDATE_SEAT_LOCK:
        started_immediate = False
        if dialect == "sqlite" or dialect == "":
            if db.in_transaction():
                # Drop SQLAlchemy's implicit DEFERRED autobegin read snapshot
                # when no writes have occurred yet so BEGIN IMMEDIATE acquires
                # a fresh write lock without "cannot start a transaction within a transaction".
                driver_in_tx = False
                try:
                    raw_conn = getattr(db.connection(), "connection", None)
                    driver_conn = getattr(raw_conn, "driver_connection", raw_conn)
                    driver_in_tx = bool(getattr(driver_conn, "in_transaction", False))
                except Exception:
                    driver_in_tx = True
                if not driver_in_tx and not (db.new or db.dirty or db.deleted):
                    db.rollback()
            if not db.in_transaction() and dialect == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
                started_immediate = True
        try:
            locked = db.execute(
                select(SoftwareLicense)
                .where(SoftwareLicense.id == lic_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            yield locked
        except BaseException:
            if started_immediate and db.in_transaction():
                db.rollback()
            raise
        finally:
            if (
                started_immediate
                and db.in_transaction()
                and not (db.new or db.dirty or db.deleted)
            ):
                db.rollback()


def _reconcile_excess_seats(
    db: Session,
    lic: SoftwareLicense,
    now: Optional[datetime] = None,
) -> int:
    """Deactivate oldest-seen active seats above lic.max_seats; returns count released."""
    now = now or datetime.now(timezone.utc)
    cap = max(1, int(lic.max_seats or 1))
    active_rows = db.execute(
        select(SoftwareActivation)
        .where(
            SoftwareActivation.license_id == lic.id,
            SoftwareActivation.deactivated_at.is_(None),
        )
        .order_by(
            SoftwareActivation.last_seen_at.desc(),
            SoftwareActivation.first_activated_at.desc(),
            SoftwareActivation.id.desc(),
        )
    ).scalars().all()
    if len(active_rows) <= cap:
        return 0
    excess = active_rows[cap:]
    for row in excess:
        row.deactivated_at = now
    return len(excess)


def activate_machine_seat(
    db: Session,
    lic: SoftwareLicense,
    *,
    machine_id: str,
    machine_name: str = "",
    app_version: str = "",
    build_epoch: Optional[int] = None,
    token_out: Optional[dict[str, Any]] = None,
) -> tuple[bool, str, int]:
    """Attach `machine_id` to `lic` if within `max_seats`. Returns (ok, reason, used_seats)."""
    clean_machine = machine_id.strip().lower()
    now = datetime.now(timezone.utc)
    lic_id = lic.id

    with lock_license_row(db, lic_id) as locked:
        if locked is None:
            return False, "inactive", 0
        lic = locked
        if lic.status == "revoked":
            return False, "revoked", 0
        if not _is_license_entitled(lic, now=now):
            return False, "inactive", 0
        if (
            build_epoch is not None
            and lic.plan == "perpetual"
            and lic.updates_until is not None
        ):
            updates_dt = _ensure_utc(lic.updates_until)
            if updates_dt is not None and build_epoch > int(updates_dt.timestamp()):
                return False, "updates_expired", 0

        active_rows = db.execute(
            select(SoftwareActivation).where(
                SoftwareActivation.license_id == lic.id,
                SoftwareActivation.deactivated_at.is_(None),
            )
        ).scalars().all()

        existing = next((r for r in active_rows if r.machine_id == clean_machine), None)
        if existing is not None:
            return _reuse_activation_seat(
                db,
                existing,
                now=now,
                machine_name=machine_name,
                app_version=app_version,
                used_seats=len(active_rows),
                lic=lic,
                token_out=token_out,
            )

        if len(active_rows) >= int(lic.max_seats or 1):
            return False, "seat_limit", len(active_rows)

        db.add(
            SoftwareActivation(
                license_id=lic.id,
                machine_id=clean_machine,
                machine_name=machine_name.strip()[:200],
                app_version=app_version.strip()[:32],
                first_activated_at=now,
                last_seen_at=now,
            )
        )
        try:
            if token_out is not None:
                db.flush()
                token_out["token"] = issue_license_token(
                    lic,
                    machine_id=clean_machine,
                    online_perpetual=True,
                )
                token_out["lic"] = lic
                prev_expire = db.expire_on_commit
                db.expire_on_commit = False
                try:
                    db.commit()
                finally:
                    db.expire_on_commit = prev_expire
            else:
                db.commit()
        except IntegrityError:
            db.rollback()
            active_after = db.execute(
                select(SoftwareActivation).where(
                    SoftwareActivation.license_id == lic.id,
                    SoftwareActivation.deactivated_at.is_(None),
                )
            ).scalars().all()
            existing_after = next(
                (r for r in active_after if r.machine_id == clean_machine), None
            )
            if existing_after is not None:
                return _reuse_activation_seat(
                    db,
                    existing_after,
                    now=now,
                    machine_name=machine_name,
                    app_version=app_version,
                    used_seats=len(active_after),
                    lic=lic,
                    token_out=token_out,
                )
            if len(active_after) >= int(lic.max_seats or 1):
                return False, "seat_limit", len(active_after)
            raise
        return True, "activated", len(active_rows) + 1


def plan_from_stripe_price_id(price_id: str) -> Optional[str]:
    if not price_id:
        return None
    settings = get_settings()
    for plan_code, info in PLAN_CATALOG.items():
        configured = str(getattr(settings, info["price_setting"], "") or "").strip()
        if configured and configured == price_id:
            return plan_code
    return None


def _plan_period_fallback(plan: str, from_dt: datetime) -> Optional[datetime]:
    if plan == "perpetual":
        return None
    if "yearly" in plan:
        return from_dt + timedelta(days=366)
    return from_dt + timedelta(days=32)


def _fetch_stripe_subscription(sub_id: str) -> Optional[dict[str, Any]]:
    settings = get_settings()
    if not sub_id or not settings.STRIPE_SECRET_KEY:
        return None
    try:
        from .routes.checkout import _stripe  # noqa: PLC0415

        stripe = _stripe()
        sub = stripe.Subscription.retrieve(
            sub_id,
            expand=["latest_invoice.payment_intent", "latest_invoice.payments"],
        )
        return dict(sub)
    except Exception as exc:
        log.info("Could not retrieve subscription %s (using fallback): %s", sub_id, exc)
        return None


def _extract_sub_period_end(sub_obj: Optional[dict[str, Any]]) -> Optional[datetime]:
    if not sub_obj:
        return None
    ts = sub_obj.get("current_period_end")
    if ts is None:
        items = ((sub_obj.get("items") or {}).get("data") or [])
        if items and isinstance(items[0], dict):
            ts = items[0].get("current_period_end")
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return None


# A replayed event may re-send the key only once the first delivery has had
# time to finish: Stripe can hand over the same event twice within a second.
_KEY_EMAIL_GRACE = timedelta(minutes=5)


def _key_email_missing(db: Session, lic: SoftwareLicense) -> bool:
    """True when a sold license was saved but no key email was ever attempted."""
    created = lic.created_at
    if lic.status == "revoked" or created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - created < _KEY_EMAIL_GRACE:
        return False
    return (
        db.execute(
            select(EmailLog.id)
            .where(
                EmailLog.template == "software_license_delivered",
                EmailLog.recipient == lic.email,
                EmailLog.ts >= created - timedelta(minutes=1),
            )
            .limit(1)
        ).scalar_one_or_none()
        is None
    )


def _email_license_key(db: Session, lic: SoftwareLicense) -> None:
    """Send the buyer their key, and tell the owner about the sale."""
    settings = get_settings()
    plan_info = PLAN_CATALOG[lic.plan]
    send_email(
        to=lic.email,
        subject=f"Your Pro3DWorks license key ({plan_info['short_label']})",
        html=software_license_delivered_html(
            full_name=lic.full_name,
            product_name="Pro3DWorks",
            plan_label=plan_info["label"],
            license_key=lic.license_key,
            max_seats=lic.max_seats,
            download_url=f"{settings.SITE_URL}/download/pro3dworks-installer",
            portal_url=f"{settings.SITE_URL}/products/pro3dworks#manage-license",
            current_period_end=lic.current_period_end,
            updates_until=lic.updates_until,
        ),
        db=db,
        scope_kind="software",
        scope_code=lic.product,
        audience="buyer",
        template="software_license_delivered",
    )
    if settings.ADMIN_NOTIFY_EMAIL:
        amount_str = f"${lic.amount_cents / 100:,.2f} {lic.currency.upper()}"
        send_email(
            to=settings.ADMIN_NOTIFY_EMAIL,
            subject=f"New Pro3DWorks sale: {plan_info['short_label']} ({amount_str})",
            html=software_admin_sale_html(
                product_name="Pro3DWorks",
                plan_label=plan_info["label"],
                license_key=lic.license_key,
                buyer_email=lic.email,
                amount_display=amount_str,
            ),
            db=db,
            scope_kind="software",
            scope_code=lic.product,
            audience="admin",
            template="software_admin_sale",
        )


def fulfill_software_checkout(db: Session, session_obj: dict[str, Any]) -> Optional[SoftwareLicense]:
    """Turn a paid software Checkout Session into a SoftwareLicense + email. Idempotent."""
    session_id = str(session_obj.get("id") or "").strip()
    meta = session_obj.get("metadata") or {}
    product = str(meta.get("product") or "pro3dworks").strip().lower()
    plan = str(meta.get("plan") or "").strip()
    if plan not in PLAN_CATALOG:
        log.error("Software webhook unknown plan %r on session %s", plan, session_id)
        return None

    existing = db.execute(
        select(SoftwareLicense).where(
            SoftwareLicense.stripe_checkout_session_id == session_id
        )
    ).scalar_one_or_none()
    if existing is not None:
        if _key_email_missing(db, existing):
            # The server stopped between saving the license and sending it.
            # Stripe tries the event again, and this is the buyer's key.
            log.warning(
                "Software checkout %s was saved but its key was never emailed; sending it now",
                session_id,
            )
            _email_license_key(db, existing)
        else:
            log.info("Replay of fulfilled software checkout %s — ignoring", session_id)
        return existing

    email = (
        (session_obj.get("customer_details") or {}).get("email")
        or session_obj.get("customer_email")
        or meta.get("email")
        or ""
    ).strip().lower()
    full_name = str(
        (session_obj.get("customer_details") or {}).get("name")
        or meta.get("full_name")
        or ""
    ).strip()
    if not email:
        log.error("Software checkout %s missing customer email", session_id)
        return None

    plan_info = PLAN_CATALOG[plan]
    now = datetime.now(timezone.utc)
    sub_id = str(session_obj.get("subscription") or "").strip() or None
    period_end: Optional[datetime] = None
    updates_until: Optional[datetime] = None
    payment_intent_id = _pi_id_from_value(session_obj.get("payment_intent"))
    initial_invoice_id = _pi_id_from_value(session_obj.get("invoice"))
    initial_charge_id = ""

    if plan == "perpetual":
        updates_until = now + timedelta(days=365)
    else:
        sub_obj = _fetch_stripe_subscription(sub_id) if sub_id else None
        period_end = _extract_sub_period_end(sub_obj) or _plan_period_fallback(plan, now)
        if sub_obj:
            latest_inv = sub_obj.get("latest_invoice")
            if isinstance(latest_inv, dict):
                if not payment_intent_id:
                    payment_intent_id = _extract_invoice_payment_intent(latest_inv)
                if not initial_invoice_id:
                    initial_invoice_id = str(latest_inv.get("id") or "").strip()
                initial_charge_id = _extract_invoice_charge_id(latest_inv)
            elif latest_inv and not initial_invoice_id:
                initial_invoice_id = str(latest_inv).strip()

    lic_key = generate_license_key()
    while db.execute(
        select(SoftwareLicense.id).where(SoftwareLicense.license_key == lic_key)
    ).first() is not None:
        lic_key = generate_license_key()

    lic = SoftwareLicense(
        product=product,
        license_key=lic_key,
        plan=plan,
        status="active",
        email=email,
        full_name=full_name[:200],
        max_seats=int(plan_info["max_seats"]),
        stripe_customer_id=str(session_obj.get("customer") or ""),
        stripe_subscription_id=sub_id,
        stripe_checkout_session_id=session_id,
        stripe_payment_intent_id=payment_intent_id,
        # 0 is an answer: a checkout made free by a promotion code.
        amount_cents=int(
            plan_info["amount_cents"]
            if session_obj.get("amount_total") is None
            else session_obj["amount_total"]
        ),
        currency=str(session_obj.get("currency") or plan_info["currency"]).lower(),
        current_period_end=period_end,
        updates_until=updates_until,
        valid_major_version=CURRENT_MAJOR_VERSION,
        allow_offline_file=bool(plan_info["allow_offline_file"]),
    )
    db.add(lic)
    try:
        db.commit()
        db.refresh(lic)
    except IntegrityError:
        db.rollback()
        existing = db.execute(
            select(SoftwareLicense).where(
                SoftwareLicense.stripe_checkout_session_id == session_id
            )
        ).scalar_one_or_none()
        if existing is not None:
            log.info("Concurrent fulfillment for software checkout %s — ignoring", session_id)
            return existing
        if sub_id:
            existing_sub = db.execute(
                select(SoftwareLicense).where(
                    SoftwareLicense.stripe_subscription_id == sub_id
                )
            ).scalar_one_or_none()
            if existing_sub is not None:
                log.info("Concurrent fulfillment for subscription %s — ignoring", sub_id)
                return existing_sub
        raise

    _record_software_payment(
        db,
        lic,
        payment_intent_id=payment_intent_id,
        charge_id=initial_charge_id,
        invoice_id=initial_invoice_id,
        subscription_id=sub_id or "",
        customer_id=lic.stripe_customer_id,
    )
    db.commit()

    pre_machine = str(meta.get("machine_id") or "").strip().lower()
    if pre_machine and len(pre_machine) >= 8:
        activate_machine_seat(
            db,
            lic,
            machine_id=pre_machine,
            machine_name=str(meta.get("machine_name") or ""),
        )

    _email_license_key(db, lic)

    log.info(
        "Fulfilled software license %s (%s) for %s",
        mask_license_key(lic.license_key),
        plan,
        email,
    )
    return lic


def _extract_invoice_subscription_id(obj: dict[str, Any]) -> str:
    """Extract Stripe subscription ID across legacy and 2025-03-31.basil+ invoices."""
    sub_id = str(obj.get("subscription") or "").strip()
    if sub_id:
        return sub_id
    parent_sub = (
        ((obj.get("parent") or {}).get("subscription_details") or {}).get("subscription")
    )
    if parent_sub:
        return str(parent_sub).strip()
    lines = (obj.get("lines") or {}).get("data") or []
    if lines and isinstance(lines[0], dict):
        line_sub = (
            ((lines[0].get("parent") or {}).get("subscription_item_details") or {}).get(
                "subscription"
            )
        )
        if line_sub:
            return str(line_sub).strip()
    return ""


def _pi_id_from_value(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("id") or "").strip()
    if val:
        return str(val).strip()
    return ""


def _extract_invoice_payment_intent(obj: dict[str, Any]) -> str:
    """Extract PaymentIntent ID from top-level field or basil+ invoice.payments."""
    if not isinstance(obj, dict):
        return ""
    pi = _pi_id_from_value(obj.get("payment_intent"))
    if pi:
        return pi
    payments = (obj.get("payments") or {}).get("data") or []
    if payments and isinstance(payments[0], dict):
        pay_pi = _pi_id_from_value(payments[0].get("payment_intent"))
        if pay_pi:
            return pay_pi
        nested_pi = _pi_id_from_value(
            (payments[0].get("payment") or {}).get("payment_intent")
        )
        if nested_pi:
            return nested_pi
    return ""


def _extract_invoice_charge_id(obj: dict[str, Any]) -> str:
    """Extract Charge ID from top-level field or basil+ invoice.payments."""
    if not isinstance(obj, dict):
        return ""
    ch = _pi_id_from_value(obj.get("charge"))
    if ch:
        return ch
    payments = (obj.get("payments") or {}).get("data") or []
    if payments and isinstance(payments[0], dict):
        pay_ch = _pi_id_from_value(payments[0].get("charge"))
        if pay_ch:
            return pay_ch
        nested_ch = _pi_id_from_value(
            (payments[0].get("payment") or {}).get("charge")
        )
        if nested_ch:
            return nested_ch
    return ""


def _record_software_payment(
    db: Session,
    lic: SoftwareLicense,
    *,
    payment_intent_id: str = "",
    charge_id: str = "",
    invoice_id: str = "",
    subscription_id: str = "",
    customer_id: str = "",
) -> None:
    pi = payment_intent_id.strip()
    ch = charge_id.strip()
    inv = invoice_id.strip()
    sub = (subscription_id or lic.stripe_subscription_id or "").strip()
    cus = (customer_id or lic.stripe_customer_id or "").strip()
    if not (pi or ch or inv):
        return
    filters = []
    if pi:
        filters.append(SoftwarePayment.stripe_payment_intent_id == pi)
    if ch:
        filters.append(SoftwarePayment.stripe_charge_id == ch)
    if inv:
        filters.append(SoftwarePayment.stripe_invoice_id == inv)
    existing = db.execute(
        select(SoftwarePayment).where(
            SoftwarePayment.license_id == lic.id,
            or_(*filters),
        )
    ).scalars().first()
    if existing is not None:
        if pi and not existing.stripe_payment_intent_id:
            existing.stripe_payment_intent_id = pi
        if ch and not existing.stripe_charge_id:
            existing.stripe_charge_id = ch
        if inv and not existing.stripe_invoice_id:
            existing.stripe_invoice_id = inv
        if sub and not existing.stripe_subscription_id:
            existing.stripe_subscription_id = sub
        if cus and not existing.stripe_customer_id:
            existing.stripe_customer_id = cus
        return
    db.add(
        SoftwarePayment(
            license_id=lic.id,
            stripe_payment_intent_id=pi,
            stripe_charge_id=ch,
            stripe_invoice_id=inv,
            stripe_subscription_id=sub,
            stripe_customer_id=cus,
        )
    )


def _fetch_stripe_charge(charge_id: str) -> Optional[dict[str, Any]]:
    settings = get_settings()
    if not charge_id or not settings.STRIPE_SECRET_KEY:
        return None
    try:
        from .routes.checkout import _stripe  # noqa: PLC0415

        stripe = _stripe()
        charge_cls = getattr(stripe, "Charge", None)
        if charge_cls is None or not hasattr(charge_cls, "retrieve"):
            return None
        return dict(charge_cls.retrieve(charge_id, expand=["invoice"]))
    except Exception as exc:
        log.info("Could not retrieve charge %s: %s", charge_id, exc)
        return None


def _fetch_stripe_invoice(invoice_id: str) -> Optional[dict[str, Any]]:
    settings = get_settings()
    if not invoice_id or not settings.STRIPE_SECRET_KEY:
        return None
    try:
        from .routes.checkout import _stripe  # noqa: PLC0415

        stripe = _stripe()
        inv_cls = getattr(stripe, "Invoice", None)
        if inv_cls is None or not hasattr(inv_cls, "retrieve"):
            return None
        return dict(inv_cls.retrieve(invoice_id, expand=["payments"]))
    except Exception as exc:
        log.info("Could not retrieve invoice %s: %s", invoice_id, exc)
        return None


def _find_license_by_payment_history(
    db: Session,
    *,
    pi: str,
    charge_id: str,
    invoice_id: str,
    sub_id: str,
) -> Optional[SoftwareLicense]:
    for col, val in (
        (SoftwarePayment.stripe_payment_intent_id, pi),
        (SoftwarePayment.stripe_charge_id, charge_id),
        (SoftwarePayment.stripe_invoice_id, invoice_id),
    ):
        if val:
            pay_row = db.execute(
                select(SoftwarePayment)
                .where(col == val)
                .order_by(SoftwarePayment.id.desc())
            ).scalars().first()
            if pay_row is not None:
                lic = db.execute(
                    select(SoftwareLicense)
                    .where(SoftwareLicense.id == pay_row.license_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if lic is not None:
                    return lic
    if pi:
        lic = db.execute(
            select(SoftwareLicense)
            .where(SoftwareLicense.stripe_payment_intent_id == pi)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if lic is not None:
            return lic
    if sub_id:
        lic = db.execute(
            select(SoftwareLicense)
            .where(SoftwareLicense.stripe_subscription_id == sub_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if lic is not None:
            return lic
    return None


def _is_non_software_pi(db: Session, pi: str) -> bool:
    if not pi:
        return False
    from .consult_models import ConsultBooking, ConsultCharge  # noqa: PLC0415
    from .models import Order, Registration  # noqa: PLC0415

    return (
        db.execute(select(Order.id).where(Order.payment_ref == pi)).first() is not None
        or db.execute(select(Registration.id).where(Registration.payment_ref == pi)).first()
        is not None
        or db.execute(
            select(ConsultCharge.id).where(ConsultCharge.stripe_payment_intent_id == pi)
        ).first()
        is not None
        or db.execute(
            select(ConsultBooking.id).where(ConsultBooking.hold_payment_intent_id == pi)
        ).first()
        is not None
    )


def _is_non_software_metadata(db: Session, *objs: Optional[dict[str, Any]]) -> bool:
    from .models import SoftwareProduct  # noqa: PLC0415

    non_software_keys = (
        "booking_id",
        "booking_ref",
        "ledger_id",
        "registration_id",
        "cohort_id",
        "product_code",
        "offer_id",
        "learner_id",
        "row_id",
    )
    known_products: Optional[set[str]] = None
    for item in objs:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata")
        if not isinstance(meta, dict) or not meta:
            continue
        kind = str(meta.get("kind") or "").strip().lower()
        if kind and kind != "software_license":
            return True
        if kind != "software_license":
            for key in non_software_keys:
                if str(meta.get(key) or "").strip():
                    return True
            prod = str(meta.get("product") or "").strip().lower()
            if prod:
                if known_products is None:
                    known_products = {
                        str(s).strip().lower()
                        for s in db.execute(select(SoftwareProduct.slug)).scalars().all()
                    }
                    known_products.add("pro3dworks")
                if prod not in known_products:
                    return True
    return False


def _clamp_canceled_period_end(
    lic: SoftwareLicense,
    obj: dict[str, Any],
    now: Optional[datetime] = None,
) -> None:
    now = now or datetime.now(timezone.utc)
    ended_raw = obj.get("ended_at")
    ended_dt: Optional[datetime] = None
    if isinstance(ended_raw, (int, float)) and ended_raw > 0:
        ended_dt = datetime.fromtimestamp(float(ended_raw), tz=timezone.utc)
    clamp_to = min(ended_dt, now) if ended_dt is not None else now
    existing_end = _ensure_utc(lic.current_period_end)
    if existing_end is None or existing_end > clamp_to:
        lic.current_period_end = clamp_to


def _extract_invoice_period_end(obj: dict[str, Any]) -> Optional[datetime]:
    """Return the maximum period.end across all invoice line items, or None."""
    lines = (obj.get("lines") or {}).get("data") or []
    max_ts: Optional[float] = None
    for line in lines:
        if not isinstance(line, dict):
            continue
        ts = (line.get("period") or {}).get("end")
        if isinstance(ts, (int, float)) and ts > 0:
            if max_ts is None or float(ts) > max_ts:
                max_ts = float(ts)
    if max_ts is None:
        return None
    return datetime.fromtimestamp(max_ts, tz=timezone.utc)


def _webhook_event_seen(db: Session, event_id: str) -> bool:
    if not event_id:
        return False
    return (
        db.execute(
            select(SoftwareWebhookEvent.event_id).where(
                SoftwareWebhookEvent.event_id == event_id
            )
        ).scalar_one_or_none()
        is not None
    )


def _record_webhook_event_commit(
    db: Session, event_id: str, event_type: str
) -> bool:
    if not event_id:
        return True
    if _webhook_event_seen(db, event_id):
        return False
    db.add(
        SoftwareWebhookEvent(
            event_id=event_id[:128], event_type=event_type[:64]
        )
    )
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def handle_software_stripe_event(
    db: Session,
    event_type: str,
    obj: dict[str, Any],
    *,
    event_id: str = "",
    event_created: Optional[int] = None,
) -> bool:
    """Process software-license Stripe webhook events.

    Returns True when the event belonged to a software product/license (handled),
    or False so callers can continue routing consulting/academy/cohort events.
    """
    settings = get_settings()
    meta = obj.get("metadata") or {}
    clean_event_id = str(event_id or "").strip()[:128]
    if clean_event_id and _webhook_event_seen(db, clean_event_id):
        return True

    if event_type == "checkout.session.completed" and meta.get("kind") == "software_license":
        pay_status = str(obj.get("payment_status") or "").lower()
        if pay_status in ("paid", "no_payment_required"):
            fulfill_software_checkout(db, obj)
        else:
            log.info("Software checkout %s completed unpaid (%s); waiting for async success", obj.get("id"), pay_status)
        _record_webhook_event_commit(db, clean_event_id, event_type)
        return True

    if event_type == "checkout.session.async_payment_succeeded" and meta.get("kind") == "software_license":
        fulfill_software_checkout(db, obj)
        _record_webhook_event_commit(db, clean_event_id, event_type)
        return True

    if event_type == "checkout.session.async_payment_failed" and meta.get("kind") == "software_license":
        sid = str(obj.get("id") or "")
        lic_id = db.execute(
            select(SoftwareLicense.id).where(SoftwareLicense.stripe_checkout_session_id == sid)
        ).scalar_one_or_none()
        if lic_id is not None:
            with lock_license_row(db, lic_id) as lic:
                if clean_event_id and _webhook_event_seen(db, clean_event_id):
                    return True
                if lic is not None and lic.status != "revoked":
                    lic.status = "revoked"
                if clean_event_id:
                    db.add(SoftwareWebhookEvent(event_id=clean_event_id, event_type=event_type[:64]))
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    if clean_event_id and _webhook_event_seen(db, clean_event_id):
                        return True
                    raise
        else:
            _record_webhook_event_commit(db, clean_event_id, event_type)
        return True

    if event_type in ("invoice.paid", "invoice.payment_failed"):
        sub_id = _extract_invoice_subscription_id(obj)
        if not sub_id:
            return False
        lic_id = db.execute(
            select(SoftwareLicense.id).where(
                SoftwareLicense.stripe_subscription_id == sub_id
            )
        ).scalar_one_or_none()
        if lic_id is None:
            return False
        notify_failed_payload: Optional[dict[str, str]] = None
        with lock_license_row(db, lic_id) as lic:
            if lic is None:
                return False
            if clean_event_id and _webhook_event_seen(db, clean_event_id):
                return True
            if lic.status in ("revoked", "canceled"):
                log.info(
                    "Ignoring %s for %s software license %s (sub %s)",
                    event_type,
                    lic.status,
                    mask_license_key(lic.license_key),
                    sub_id,
                )
                _record_webhook_event_commit(db, clean_event_id, event_type)
                return True
            if event_type == "invoice.paid":
                lic.status = "active"
                existing_end = _ensure_utc(lic.current_period_end)
                new_end = _extract_invoice_period_end(obj)
                if new_end is not None:
                    if existing_end is None or new_end > existing_end:
                        lic.current_period_end = new_end
                elif existing_end is None:
                    lic.current_period_end = _plan_period_fallback(lic.plan, datetime.now(timezone.utc))
                pi = _extract_invoice_payment_intent(obj)
                if pi:
                    lic.stripe_payment_intent_id = pi
                _record_software_payment(
                    db,
                    lic,
                    payment_intent_id=pi,
                    charge_id=_extract_invoice_charge_id(obj),
                    invoice_id=str(obj.get("id") or "").strip(),
                    subscription_id=sub_id,
                    customer_id=lic.stripe_customer_id,
                )
                if event_created is not None:
                    lic.last_stripe_event_created = max(
                        lic.last_stripe_event_created or 0, event_created
                    )
                if clean_event_id:
                    db.add(SoftwareWebhookEvent(event_id=clean_event_id, event_type=event_type[:64]))
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    if clean_event_id and _webhook_event_seen(db, clean_event_id):
                        return True
                    raise
            else:
                existing_end = _ensure_utc(lic.current_period_end)
                inv_period_end = _extract_invoice_period_end(obj)
                if (
                    inv_period_end is not None
                    and existing_end is not None
                    and inv_period_end <= existing_end
                    and lic.status == "active"
                ):
                    log.info(
                        "Ignoring stale invoice.payment_failed for %s (inv_end=%s <= cur_end=%s)",
                        mask_license_key(lic.license_key),
                        inv_period_end.isoformat(),
                        existing_end.isoformat(),
                    )
                    _record_webhook_event_commit(db, clean_event_id, event_type)
                    return True
                was_past_due = lic.status == "past_due"
                lic.status = "past_due"
                if event_created is not None:
                    lic.last_stripe_event_created = max(
                        lic.last_stripe_event_created or 0, event_created
                    )
                if clean_event_id:
                    db.add(SoftwareWebhookEvent(event_id=clean_event_id, event_type=event_type[:64]))
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    if clean_event_id and _webhook_event_seen(db, clean_event_id):
                        return True
                    raise
                if not was_past_due:
                    plan_info = PLAN_CATALOG.get(lic.plan, {"label": lic.plan})
                    notify_failed_payload = {
                        "to": lic.email,
                        "full_name": lic.full_name,
                        "plan_label": plan_info["label"],
                        "license_key": lic.license_key,
                        "product": lic.product,
                    }
        if notify_failed_payload is not None:
            send_email(
                to=notify_failed_payload["to"],
                subject="Action needed: Pro3DWorks renewal payment failed",
                html=software_payment_failed_html(
                    full_name=notify_failed_payload["full_name"],
                    product_name="Pro3DWorks",
                    plan_label=notify_failed_payload["plan_label"],
                    license_key=notify_failed_payload["license_key"],
                    portal_url=f"{settings.SITE_URL}/products/pro3dworks#manage-license",
                ),
                db=db,
                scope_kind="software",
                scope_code=notify_failed_payload["product"],
                audience="buyer",
                template="software_payment_failed",
            )
        return True

    if event_type in ("customer.subscription.updated", "customer.subscription.deleted"):
        sub_id = str(obj.get("id") or "").strip()
        if not sub_id:
            return False
        lic_id = db.execute(
            select(SoftwareLicense.id).where(
                SoftwareLicense.stripe_subscription_id == sub_id
            )
        ).scalar_one_or_none()
        if lic_id is None:
            return False
        with lock_license_row(db, lic_id) as lic:
            if lic is None:
                return False
            if clean_event_id and _webhook_event_seen(db, clean_event_id):
                return True
            if lic.status in ("revoked", "canceled"):
                log.info(
                    "Ignoring %s for %s software license %s (sub %s)",
                    event_type,
                    lic.status,
                    mask_license_key(lic.license_key),
                    sub_id,
                )
                _record_webhook_event_commit(db, clean_event_id, event_type)
                return True
            if event_type == "customer.subscription.deleted":
                if lic.status != "revoked":
                    lic.status = "canceled"
                    _clamp_canceled_period_end(lic, obj)
                if event_created is not None:
                    lic.last_stripe_event_created = max(
                        lic.last_stripe_event_created or 0, event_created
                    )
            else:
                if (
                    event_created is not None
                    and lic.last_stripe_event_created is not None
                    and event_created < lic.last_stripe_event_created
                ):
                    log.info(
                        "Ignoring stale %s for software license %s (event_created=%s < last=%s)",
                        event_type,
                        mask_license_key(lic.license_key),
                        event_created,
                        lic.last_stripe_event_created,
                    )
                    _record_webhook_event_commit(db, clean_event_id, event_type)
                    return True

                st = str(obj.get("status") or "").lower()
                period_end = _extract_sub_period_end(obj)
                existing_end = _ensure_utc(lic.current_period_end)
                stale_period = (
                    period_end is not None
                    and existing_end is not None
                    and period_end < existing_end
                    and lic.status == "active"
                    and st not in ("canceled", "incomplete_expired")
                )

                if lic.status != "revoked":
                    if st in ("active", "trialing"):
                        lic.status = "active"
                    elif st in ("past_due", "unpaid", "incomplete"):
                        if not stale_period:
                            lic.status = "past_due"
                    elif st in ("canceled", "incomplete_expired"):
                        lic.status = "canceled"
                if period_end is not None and not stale_period:
                    lic.current_period_end = period_end
                if lic.status == "canceled":
                    _clamp_canceled_period_end(lic, obj)
                if not stale_period:
                    items = ((obj.get("items") or {}).get("data") or [])
                    if items and isinstance(items[0], dict):
                        price_id = str(((items[0].get("price") or {}).get("id")) or "").strip()
                        mapped_plan = plan_from_stripe_price_id(price_id)
                        if mapped_plan and mapped_plan in PLAN_CATALOG:
                            lic.plan = mapped_plan
                            lic.max_seats = int(PLAN_CATALOG[mapped_plan]["max_seats"])
                            lic.allow_offline_file = bool(PLAN_CATALOG[mapped_plan]["allow_offline_file"])
                _reconcile_excess_seats(db, lic)
                if event_created is not None:
                    lic.last_stripe_event_created = max(
                        lic.last_stripe_event_created or 0, event_created
                    )
            if clean_event_id:
                db.add(SoftwareWebhookEvent(event_id=clean_event_id, event_type=event_type[:64]))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                if clean_event_id and _webhook_event_seen(db, clean_event_id):
                    return True
                raise
        return True

    if event_type in ("charge.refunded", "charge.dispute.created"):
        if event_type == "charge.refunded":
            amount = int(obj.get("amount") or 0)
            amount_refunded = int(obj.get("amount_refunded") or 0)
            partial = (
                (obj.get("refunded") is False and (amount <= 0 or amount_refunded < amount))
                or (amount > 0 and 0 < amount_refunded < amount)
            )
            if partial:
                return False

        charge_val = obj.get("charge")
        charge_obj = (
            charge_val
            if isinstance(charge_val, dict)
            else obj
            if event_type == "charge.refunded"
            else {}
        )
        charge_id = _pi_id_from_value(charge_val) or (
            str(obj.get("id") or "").strip() if event_type == "charge.refunded" else ""
        )
        inv_val = obj.get("invoice") if obj.get("invoice") is not None else charge_obj.get("invoice")
        inv_obj = inv_val if isinstance(inv_val, dict) else {}
        invoice_id = _pi_id_from_value(inv_val)
        pi = (
            _pi_id_from_value(obj.get("payment_intent"))
            or _pi_id_from_value(charge_obj.get("payment_intent"))
            or _extract_invoice_payment_intent(inv_obj)
        )
        sub_id = (
            str(obj.get("subscription") or "").strip()
            or str(charge_obj.get("subscription") or "").strip()
            or _extract_invoice_subscription_id(inv_obj)
            or str((obj.get("metadata") or {}).get("subscription") or "").strip()
        )
        customer_id = (
            str(obj.get("customer") or "").strip()
            or str(charge_obj.get("customer") or "").strip()
            or str(inv_obj.get("customer") or "").strip()
        )
        if not pi and not charge_id and not invoice_id and not sub_id and not customer_id:
            return False

        if _is_non_software_metadata(db, obj, charge_obj, inv_obj):
            return False

        lic = _find_license_by_payment_history(
            db, pi=pi, charge_id=charge_id, invoice_id=invoice_id, sub_id=sub_id
        )
        fetched_charge: Optional[dict[str, Any]] = None
        fetched_inv: Optional[dict[str, Any]] = None
        non_software = _is_non_software_pi(db, pi)
        if lic is None and not non_software:
            if charge_id and (not pi or not invoice_id or not sub_id):
                fetched_charge = _fetch_stripe_charge(charge_id)
                if fetched_charge:
                    pi = pi or _pi_id_from_value(fetched_charge.get("payment_intent"))
                    customer_id = customer_id or str(fetched_charge.get("customer") or "").strip()
                    fc_inv = fetched_charge.get("invoice")
                    if isinstance(fc_inv, dict):
                        invoice_id = invoice_id or str(fc_inv.get("id") or "").strip()
                        sub_id = sub_id or _extract_invoice_subscription_id(fc_inv)
                        pi = pi or _extract_invoice_payment_intent(fc_inv)
                    elif fc_inv:
                        invoice_id = invoice_id or str(fc_inv).strip()
            if invoice_id and not sub_id:
                fetched_inv = _fetch_stripe_invoice(invoice_id)
                if fetched_inv:
                    sub_id = sub_id or _extract_invoice_subscription_id(fetched_inv)
                    pi = pi or _extract_invoice_payment_intent(fetched_inv)
                    customer_id = customer_id or str(fetched_inv.get("customer") or "").strip()
            if _is_non_software_metadata(db, obj, charge_obj, inv_obj, fetched_charge, fetched_inv):
                return False
            lic = _find_license_by_payment_history(
                db, pi=pi, charge_id=charge_id, invoice_id=invoice_id, sub_id=sub_id
            )
            non_software = _is_non_software_pi(db, pi)

        if non_software:
            return False

        if lic is None and customer_id:
            from .consult_models import ConsultBooking  # noqa: PLC0415

            has_consult_customer = (
                db.execute(
                    select(ConsultBooking.id).where(
                        ConsultBooking.stripe_customer_id == customer_id
                    )
                ).first()
                is not None
            )
            if has_consult_customer:
                return False

            active_candidates = db.execute(
                select(SoftwareLicense)
                .where(
                    SoftwareLicense.stripe_customer_id == customer_id,
                    SoftwareLicense.status != "revoked",
                )
                .order_by(SoftwareLicense.created_at.desc(), SoftwareLicense.id.desc())
            ).scalars().all()
            if len(active_candidates) == 1:
                cand = active_candidates[0]
                if sub_id and cand.stripe_subscription_id != sub_id:
                    return False
                if invoice_id and cand.plan == "perpetual":
                    return False
                with lock_license_row(db, cand.id) as locked_cand:
                    if locked_cand is None:
                        return False
                    if clean_event_id and _webhook_event_seen(db, clean_event_id):
                        return True
                    revoked_now = False
                    if locked_cand.status != "revoked":
                        locked_cand.status = "revoked"
                        revoked_now = True
                    if clean_event_id:
                        db.add(SoftwareWebhookEvent(event_id=clean_event_id, event_type=event_type[:64]))
                    try:
                        db.commit()
                    except IntegrityError:
                        db.rollback()
                        if clean_event_id and _webhook_event_seen(db, clean_event_id):
                            return True
                        raise
                    if revoked_now:
                        log.info(
                            "Revoked software license %s (%s)",
                            mask_license_key(locked_cand.license_key),
                            event_type,
                        )
                    return True
            elif len(active_candidates) > 1:
                log.warning(
                    "Ambiguous %s for Stripe customer %s (%d active software licenses; skipping automatic revocation)",
                    event_type,
                    customer_id,
                    len(active_candidates),
                )
                return False
        if lic is None:
            return False
        with lock_license_row(db, lic.id) as locked_lic:
            if locked_lic is None:
                return False
            if clean_event_id and _webhook_event_seen(db, clean_event_id):
                return True
            revoked_now = False
            if locked_lic.status != "revoked":
                locked_lic.status = "revoked"
                revoked_now = True
            if clean_event_id:
                db.add(SoftwareWebhookEvent(event_id=clean_event_id, event_type=event_type[:64]))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                if clean_event_id and _webhook_event_seen(db, clean_event_id):
                    return True
                raise
            if revoked_now:
                log.info(
                    "Revoked software license %s (%s)",
                    mask_license_key(locked_lic.license_key),
                    event_type,
                )
        return True

    return False
