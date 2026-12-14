"""Desktop software trials, license activation, Stripe Checkout & Billing Portal."""
from __future__ import annotations

import ipaddress
import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import require_admin
from ..emailer import (
    send_email,
    software_billing_portal_html,
    software_license_delivered_html,
)
from ..models import SoftwareActivation, SoftwareLicense, SoftwareTrial
from ..software_licensing import (
    CURRENT_MAJOR_VERSION,
    PLAN_CATALOG,
    _is_license_entitled,
    _reconcile_excess_seats,
    activate_machine_seat,
    generate_license_key,
    handle_software_stripe_event,
    issue_license_status_token,
    issue_license_token,
    issue_trial_token,
    lock_license_row,
    mask_license_key,
    public_key_b64,
    start_or_resume_trial,
)
from . import checkout as checkout_routes

log = logging.getLogger(__name__)

public_router = APIRouter(prefix="/api/software", tags=["software-billing"])

admin_router = APIRouter(
    prefix="/api/admin/software",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

ALLOWED_PRODUCTS = frozenset({"pro3dworks"})


# ---------------------------------------------------------------------------
# Sliding-window rate limiting on public /api/software/* endpoints
# ---------------------------------------------------------------------------


class _Window:
    """At most `limit` hits per `seconds` for one key."""

    def __init__(self, limit: int, seconds: int):
        self.limit, self.seconds = limit, seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > 5000:
                for k in [
                    k for k, q in self._hits.items() if not q or q[-1] <= now - self.seconds
                ]:
                    del self._hits[k]
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - self.seconds:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


SOFTWARE_RATE_LIMITS: dict[str, _Window] = {
    "plans": _Window(120, 60),
    "trial_ip": _Window(15, 3600),
    "trial_email": _Window(6, 3600),
    "activate_ip": _Window(30, 300),
    "activate_key": _Window(20, 300),
    "refresh_ip": _Window(60, 300),
    "refresh_key": _Window(30, 300),
    "deactivate_ip": _Window(30, 300),
    "deactivate_key": _Window(20, 300),
    "checkout_ip": _Window(20, 300),
    "checkout_email": _Window(10, 3600),
    "checkout_status_ip": _Window(60, 300),
    "checkout_status_session": _Window(30, 300),
    "portal_ip": _Window(15, 3600),
    "portal_key": _Window(10, 3600),
    "portal_email": _Window(6, 3600),
}


def reset_rate_limits() -> None:
    """Clear all in-memory software rate-limit windows (used by tests)."""
    for window in SOFTWARE_RATE_LIMITS.values():
        window.reset()


def _address(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return ""
        rest = raw[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        raw = raw[1:end]
    elif raw.count(":") == 1 and "." in raw:
        host, port = raw.rsplit(":", 1)
        if port.isdigit():
            raw = host
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return ""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


_DEFAULT_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_internal_proxy(ip_str: str) -> bool:
    if not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _DEFAULT_TRUSTED_PROXY_NETS)


def _matches_trusted_proxy_cidrs(ip_str: str, settings: object) -> bool:
    if not ip_str or _is_internal_proxy(ip_str):
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    raw_cidrs = str(getattr(settings, "TRUSTED_PROXY_CIDRS", "") or "")
    for entry in raw_cidrs.split(","):
        cidr = entry.strip()
        if not cidr:
            continue
        try:
            if addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _is_trusted_proxy(ip_str: str, settings: object) -> bool:
    return _is_internal_proxy(ip_str) or _matches_trusted_proxy_cidrs(ip_str, settings)


def _ip(request: Request) -> str:
    settings = get_settings()
    peer_raw = (request.client.host if request.client else "") or ""
    peer_ip = _address(peer_raw)
    if not _is_trusted_proxy(peer_ip, settings):
        return peer_ip or peer_raw.strip() or "unknown"

    xff_headers = request.headers.getlist("x-forwarded-for")
    xff = ",".join(xff_headers) if xff_headers else ""
    if getattr(settings, "TRUST_CF_CONNECTING_IP", False):
        edge_hop = ""
        if xff:
            for raw_hop in reversed(xff.split(",")):
                hop = _address(raw_hop)
                if hop and not _is_internal_proxy(hop):
                    edge_hop = hop
                    break
        if not edge_hop:
            edge_hop = peer_ip
        if _matches_trusted_proxy_cidrs(edge_hop, settings):
            cf_ip = _address(request.headers.get("cf-connecting-ip") or "")
            if cf_ip:
                return cf_ip

    if xff:
        for raw_hop in reversed(xff.split(",")):
            hop = _address(raw_hop)
            if hop and not _is_trusted_proxy(hop, settings):
                return hop
    return peer_ip


def _limit_key(bucket: str, key: str) -> None:
    window = SOFTWARE_RATE_LIMITS[bucket]
    if not window.allow(key):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests in a short time. Please wait a few minutes and try again.",
            headers={"Retry-After": str(window.seconds)},
        )


def _limit_ip(request: Optional[Request], bucket: str) -> None:
    if request is None:
        return
    _limit_key(bucket, _ip(request))


def _validate_product(product: str) -> str:
    clean = str(product or "").strip().lower()
    if clean not in ALLOWED_PRODUCTS:
        raise HTTPException(status_code=404, detail="Software product not found.")
    return clean


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _license_summary(lic: SoftwareLicense, used_seats: Optional[int] = None) -> dict:
    info = PLAN_CATALOG.get(lic.plan, {})
    return {
        "id": lic.id,
        "product": lic.product,
        "license_key": lic.license_key,
        "license_key_masked": mask_license_key(lic.license_key),
        "plan": lic.plan,
        "plan_label": info.get("label", lic.plan),
        "tier": info.get("tier", "pro"),
        "status": lic.status,
        "email": lic.email,
        "full_name": lic.full_name,
        "company": lic.company,
        "max_seats": lic.max_seats,
        "seats_used": used_seats,
        "amount_cents": lic.amount_cents,
        "currency": lic.currency,
        "current_period_end": lic.current_period_end.isoformat() if lic.current_period_end else None,
        "updates_until": lic.updates_until.isoformat() if lic.updates_until else None,
        "valid_major_version": lic.valid_major_version,
        "allow_offline_file": lic.allow_offline_file,
        "created_at": lic.created_at.isoformat() if lic.created_at else None,
    }


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class TrialStartIn(BaseModel):
    product: str = Field(default="pro3dworks", max_length=64)
    email: EmailStr
    full_name: str = Field(default="", max_length=200)
    company: str = Field(default="", max_length=200)
    machine_id: str = Field(min_length=8, max_length=128)
    machine_name: str = Field(default="", max_length=200)
    app_version: str = Field(default="", max_length=32)


class LicenseActivateIn(BaseModel):
    product: str = Field(default="pro3dworks", max_length=64)
    license_key: str = Field(min_length=8, max_length=64)
    machine_id: str = Field(min_length=8, max_length=128)
    machine_name: str = Field(default="", max_length=200)
    app_version: str = Field(default="", max_length=32)
    build_epoch: Optional[int] = Field(default=None, ge=0)


class LicenseDeactivateIn(BaseModel):
    product: str = Field(default="pro3dworks", max_length=64)
    license_key: str = Field(min_length=8, max_length=64)
    machine_id: str = Field(min_length=8, max_length=128)


class SoftwareCheckoutIn(BaseModel):
    product: str = Field(default="pro3dworks", max_length=64)
    plan: str = Field(min_length=3, max_length=32)
    email: Optional[EmailStr] = None
    full_name: str = Field(default="", max_length=200)
    machine_id: str = Field(default="", max_length=128)
    machine_name: str = Field(default="", max_length=200)


class BillingPortalIn(BaseModel):
    license_key: str = Field(default="", max_length=64)
    email: Optional[EmailStr] = None


class AdminCompLicenseIn(BaseModel):
    product: str = Field(default="pro3dworks", max_length=64)
    plan: str = Field(default="perpetual", max_length=32)
    email: EmailStr
    full_name: str = Field(default="", max_length=200)
    company: str = Field(default="", max_length=200)
    max_seats: Optional[int] = Field(default=None, ge=1, le=500)
    days_valid: Optional[int] = Field(default=None, ge=1, le=3650)
    allow_offline_file: Optional[bool] = None
    machine_ids: Optional[list[str]] = None
    allow_wildcard: bool = False
    notes: str = Field(default="", max_length=1000)
    send_email_to_user: bool = False


class AdminRevokeIn(BaseModel):
    reason: str = Field(default="", max_length=300)


# ---------------------------------------------------------------------------
# Public endpoints
# ---------------------------------------------------------------------------


@public_router.get("/plans")
def get_plans(request: Request, product: str = "pro3dworks") -> dict:
    _limit_ip(request, "plans")
    clean = _validate_product(product)
    settings = get_settings()
    plans = [
        {
            "code": p["code"],
            "tier": p["tier"],
            "label": p["label"],
            "short_label": p["short_label"],
            "amount_cents": p["amount_cents"],
            "regular_cents": p["regular_cents"],
            "currency": p["currency"],
            "interval": p["interval"],
            "max_seats": p["max_seats"],
            "allow_offline_file": p["allow_offline_file"],
            "description": p["description"],
        }
        for p in PLAN_CATALOG.values()
        if p["product"] == clean
    ]
    return {
        "product": clean,
        "trial_days": settings.SOFTWARE_TRIAL_DAYS,
        "offline_grace_days": settings.SOFTWARE_OFFLINE_GRACE_DAYS,
        "stripe_enabled": bool(settings.STRIPE_SECRET_KEY),
        "public_key_b64": public_key_b64(),
        "plans": plans,
    }


@public_router.post("/trial/start")
def start_trial(
    body: TrialStartIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    _limit_ip(request, "trial_ip")
    _limit_key("trial_email", str(body.email).strip().lower())
    product = _validate_product(body.product)
    outcome, row, meta = start_or_resume_trial(
        db,
        product=product,
        email=str(body.email),
        machine_id=body.machine_id,
        full_name=body.full_name,
        company=body.company,
        machine_name=body.machine_name,
        app_version=body.app_version,
    )
    if outcome == "expired":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Your 15-day free trial has ended. Purchase Pro, Shop, or Perpetual "
                "to unlock full Pro features, or continue with the Free Basic 3D Viewer."
            ),
        )
    if outcome == "machine_used":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A 15-day free trial has already been used on this computer. "
                "Activate an existing license key or purchase a plan to continue."
            ),
        )
    if outcome == "email_used":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A 15-day free trial has already been claimed for this email address."
            ),
        )

    token = issue_trial_token(row)
    return {
        "ok": True,
        "status": outcome,
        "token": token,
        "email": row.email,
        "machine_id": row.machine_id,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "days_remaining": meta["days_remaining"],
    }


@public_router.post("/license/activate")
def activate_license(
    body: LicenseActivateIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    _limit_ip(request, "activate_ip")
    product = _validate_product(body.product)
    key = body.license_key.strip().upper()
    _limit_key("activate_key", key)
    lic = db.execute(
        select(SoftwareLicense).where(
            SoftwareLicense.product == product,
            SoftwareLicense.license_key == key,
        )
    ).scalar_one_or_none()
    if lic is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="License key not found. Check for typos or contact support.",
        )
    if lic.status == "revoked":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This license key has been revoked.",
        )
    if not _is_license_entitled(lic):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "This subscription is inactive or expired. Renew in the Customer "
                "Billing Portal or purchase a new plan."
            ),
        )
    if (
        lic.plan == "perpetual"
        and body.build_epoch is not None
        and lic.updates_until is not None
    ):
        updates_dt = _ensure_utc(lic.updates_until)
        if updates_dt is not None and body.build_epoch > int(updates_dt.timestamp()):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "This Pro3DWorks build was released after this Perpetual license's "
                    "updates cutoff. Install a build within your updates window or "
                    "renew updates to activate."
                ),
            )

    ok, reason, used_seats = activate_machine_seat(
        db,
        lic,
        machine_id=body.machine_id,
        machine_name=body.machine_name,
        app_version=body.app_version,
    )
    if not ok:
        if reason == "revoked":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This license key has been revoked.",
            )
        if reason == "inactive":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "This subscription is inactive or expired. Renew in the Customer "
                    "Billing Portal or purchase a new plan."
                ),
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"All {lic.max_seats} workstation seats for this license are currently "
                "active. Deactivate an unused PC from Pro3DWorks -> Help -> License, "
                "15-Day Trial & Billing... -> Deactivate This PC before activating "
                "another computer."
            ),
        )

    token = issue_license_token(
        lic,
        machine_id=body.machine_id.strip().lower(),
        online_perpetual=True,
    )
    return {
        "ok": True,
        "activation": reason,
        "token": token,
        "entitled": True,
        "seats_used": used_seats,
        "max_seats": lic.max_seats,
        "license": _license_summary(lic, used_seats),
    }


@public_router.post("/license/refresh")
def refresh_license(
    body: LicenseActivateIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    _limit_ip(request, "refresh_ip")
    product = _validate_product(body.product)
    key = body.license_key.strip().upper()
    _limit_key("refresh_key", key)
    clean_machine = body.machine_id.strip().lower()

    lic_row = db.execute(
        select(SoftwareLicense).where(
            SoftwareLicense.product == product,
            SoftwareLicense.license_key == key,
        )
    ).scalar_one_or_none()
    if lic_row is None:
        raise HTTPException(status_code=404, detail="License key not found.")

    with lock_license_row(db, lic_row.id) as lic:
        if lic is None:
            raise HTTPException(status_code=404, detail="License key not found.")

        active_rows = db.execute(
            select(SoftwareActivation).where(
                SoftwareActivation.license_id == lic.id,
                SoftwareActivation.deactivated_at.is_(None),
            )
        ).scalars().all()
        if lic.status == "revoked":
            return {
                "ok": True,
                "entitled": False,
                "status": "revoked",
                "token": issue_license_status_token(
                    lic, machine_id=clean_machine, status="revoked"
                ),
                "seats_used": len(active_rows),
                "max_seats": lic.max_seats,
            }

        entitled = _is_license_entitled(lic)
        if not entitled:
            non_entitled_status = "canceled" if lic.status == "canceled" else "expired"
            return {
                "ok": True,
                "entitled": False,
                "status": non_entitled_status,
                "token": issue_license_status_token(
                    lic, machine_id=clean_machine, status=non_entitled_status
                ),
                "seats_used": len(active_rows),
                "max_seats": lic.max_seats,
                "license": _license_summary(lic, len(active_rows)),
            }

        if len(active_rows) > max(1, int(lic.max_seats or 1)):
            if _reconcile_excess_seats(db, lic):
                db.commit()
                active_rows = db.execute(
                    select(SoftwareActivation).where(
                        SoftwareActivation.license_id == lic.id,
                        SoftwareActivation.deactivated_at.is_(None),
                    )
                ).scalars().all()

        seat = next((r for r in active_rows if r.machine_id == clean_machine), None)
        if seat is None:
            return {
                "ok": True,
                "entitled": False,
                "status": "seat_deactivated",
                "token": issue_license_status_token(
                    lic, machine_id=clean_machine, status="seat_deactivated"
                ),
                "seats_used": len(active_rows),
                "max_seats": lic.max_seats,
            }

        seat.last_seen_at = datetime.now(timezone.utc)
        if body.app_version.strip():
            seat.app_version = body.app_version.strip()[:32]
        db.commit()

        token = issue_license_token(
            lic,
            machine_id=clean_machine,
            online_perpetual=True,
        )
        return {
            "ok": True,
            "entitled": True,
            "status": lic.status,
            "token": token,
            "seats_used": len(active_rows),
            "max_seats": lic.max_seats,
            "license": _license_summary(lic, len(active_rows)),
        }


@public_router.post("/license/deactivate")
def deactivate_license(
    body: LicenseDeactivateIn,
    request: Request = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
) -> dict:
    _limit_ip(request, "deactivate_ip")
    product = _validate_product(body.product)
    key = body.license_key.strip().upper()
    _limit_key("deactivate_key", key)
    clean_machine = body.machine_id.strip().lower()

    lic = db.execute(
        select(SoftwareLicense).where(
            SoftwareLicense.product == product,
            SoftwareLicense.license_key == key,
        )
    ).scalar_one_or_none()
    if lic is None:
        raise HTTPException(status_code=404, detail="License key not found.")

    rows = db.execute(
        select(SoftwareActivation).where(
            SoftwareActivation.license_id == lic.id,
            SoftwareActivation.machine_id == clean_machine,
            SoftwareActivation.deactivated_at.is_(None),
        )
    ).scalars().all()
    if not rows:
        return {"ok": True, "released": False}

    now = datetime.now(timezone.utc)
    for row in rows:
        row.deactivated_at = now
    db.commit()
    return {"ok": True, "released": True}


@public_router.post("/checkout")
def create_software_checkout(
    body: SoftwareCheckoutIn,
    request: Request,
    db: Session = Depends(get_db),  # noqa: ARG001
) -> dict:
    _limit_ip(request, "checkout_ip")
    if body.email:
        _limit_key("checkout_email", str(body.email).strip().lower())
    product = _validate_product(body.product)
    plan_info = PLAN_CATALOG.get(body.plan)
    if plan_info is None or plan_info["product"] != product:
        raise HTTPException(status_code=404, detail="Plan not found.")

    settings = get_settings()
    stripe = checkout_routes._stripe()

    configured_price = str(getattr(settings, plan_info["price_setting"], "") or "").strip()
    if configured_price:
        line_items = [{"price": configured_price, "quantity": 1}]
    else:
        price_data: dict = {
            "currency": plan_info["currency"],
            "unit_amount": plan_info["amount_cents"],
            "product_data": {
                "name": plan_info["label"],
                "description": plan_info["description"][:300],
            },
        }
        if plan_info["interval"]:
            price_data["recurring"] = {"interval": plan_info["interval"]}
        line_items = [{"quantity": 1, "price_data": price_data}]

    mode = "subscription" if plan_info["interval"] else "payment"
    meta = {
        "kind": "software_license",
        "product": product,
        "plan": plan_info["code"],
        "machine_id": body.machine_id.strip().lower()[:128],
        "machine_name": body.machine_name.strip()[:120],
        "full_name": body.full_name.strip()[:120],
    }

    kwargs: dict = {
        "mode": mode,
        "line_items": line_items,
        "success_url": (
            f"{settings.SITE_URL}/products/pro3dworks/welcome"
            "?session_id={CHECKOUT_SESSION_ID}"
        ),
        "cancel_url": f"{settings.SITE_URL}/products/pro3dworks#pricing",
        "metadata": meta,
        "billing_address_collection": "auto",
        "allow_promotion_codes": True,
        "tax_id_collection": {"enabled": True},
    }
    if body.email:
        kwargs["customer_email"] = str(body.email).strip().lower()
    if settings.STRIPE_AUTOMATIC_TAX:
        kwargs["automatic_tax"] = {"enabled": True}
    if mode == "subscription":
        kwargs["subscription_data"] = {
            "metadata": {
                "kind": "software_license",
                "product": product,
                "plan": plan_info["code"],
            }
        }
    else:
        kwargs["customer_creation"] = "always"

    try:
        session = stripe.checkout.Session.create(**kwargs)
    except Exception as exc:
        log.error("Stripe software checkout create failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not start Stripe checkout. Please try again.",
        ) from exc

    return {"url": session.url, "session_id": session.id}


@public_router.get("/checkout/{session_id}")
def software_checkout_status(
    session_id: str, request: Request, db: Session = Depends(get_db)
) -> dict:
    _limit_ip(request, "checkout_status_ip")
    clean_session_id = session_id.strip()
    _limit_key("checkout_status_session", clean_session_id)
    settings = get_settings()
    lic = db.execute(
        select(SoftwareLicense).where(
            SoftwareLicense.stripe_checkout_session_id == clean_session_id
        )
    ).scalar_one_or_none()
    if lic is None:
        return {"status": "pending", "paid": False}
    info = PLAN_CATALOG.get(lic.plan, {})
    entitled_view = lic.status in ("active", "past_due")
    now = datetime.now(timezone.utc)
    created_at = _ensure_utc(lic.created_at)
    within_reveal_window = (
        created_at is not None and (now - created_at) <= timedelta(minutes=60)
    )
    if not entitled_view:
        exposed_key = None
        key_masked = False
    elif within_reveal_window:
        exposed_key = lic.license_key
        key_masked = False
    else:
        exposed_key = mask_license_key(lic.license_key)
        key_masked = True
    return {
        "paid": entitled_view,
        "status": lic.status,
        "license_key": exposed_key,
        "license_key_masked": key_masked,
        "plan": lic.plan,
        "plan_label": info.get("label", lic.plan),
        "email": lic.email,
        "max_seats": lic.max_seats,
        "current_period_end": lic.current_period_end.isoformat() if lic.current_period_end else None,
        "updates_until": lic.updates_until.isoformat() if lic.updates_until else None,
        "allow_offline_file": lic.allow_offline_file,
        "download_url": f"{settings.SITE_URL}/download/pro3dworks-installer",
    }


@public_router.post("/billing-portal")
def create_billing_portal(
    body: BillingPortalIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    _limit_ip(request, "portal_ip")
    key = body.license_key.strip().upper()
    if key:
        _limit_key("portal_key", key)
    if body.email:
        _limit_key("portal_email", str(body.email).strip().lower())
    settings = get_settings()
    stripe = checkout_routes._stripe()

    if key:
        lic = db.execute(
            select(SoftwareLicense).where(
                SoftwareLicense.license_key == key,
                SoftwareLicense.status != "revoked",
            )
        ).scalar_one_or_none()
        if lic is None or not lic.stripe_customer_id:
            raise HTTPException(
                status_code=404,
                detail="No Stripe billing customer found for this license key.",
            )
        try:
            portal = stripe.billing_portal.Session.create(
                customer=lic.stripe_customer_id,
                return_url=f"{settings.SITE_URL}/products/pro3dworks",
            )
        except Exception as exc:
            log.error("Stripe billing portal create failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not open Customer Billing Portal. Please try again.",
            ) from exc
        return {"url": portal.url, "sent": False}

    if body.email:
        clean_email = str(body.email).strip().lower()
        lic = db.execute(
            select(SoftwareLicense)
            .where(
                SoftwareLicense.email == clean_email,
                SoftwareLicense.stripe_customer_id != "",
                SoftwareLicense.status != "revoked",
            )
            .order_by(SoftwareLicense.created_at.desc(), SoftwareLicense.id.desc())
        ).scalars().first()
        if lic is not None:
            try:
                portal = stripe.billing_portal.Session.create(
                    customer=lic.stripe_customer_id,
                    return_url=f"{settings.SITE_URL}/products/pro3dworks",
                )
                info = PLAN_CATALOG.get(lic.plan, {"label": lic.plan})
                send_email(
                    to=clean_email,
                    subject="Manage your Pro3DWorks billing & invoices",
                    html=software_billing_portal_html(
                        product_name="Pro3DWorks",
                        license_key=lic.license_key,
                        plan_label=info["label"],
                        portal_url=portal.url,
                    ),
                    db=db,
                    scope_kind="software",
                    scope_code=lic.product,
                    audience="buyer",
                    template="software_billing_portal",
                )
            except Exception as exc:
                log.warning("Email billing portal failed for %s: %s", clean_email, exc)
        return {
            "url": None,
            "sent": True,
            "message": (
                "If a Stripe subscription or purchase exists for that email, we have sent "
                "your secure Customer Billing Portal link to your inbox."
            ),
        }

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Provide either a license key or an email address.",
    )


def _run_software_stripe_webhook(
    app_obj: Any, event_type: str, obj: dict
) -> bool:
    with checkout_routes._webhook_db_session(app_obj) as db:
        return handle_software_stripe_event(db, event_type, obj)


_run_software_stripe_webhook.__name__ = "handle_software_stripe_event"


@public_router.post("/webhook/stripe")
async def software_stripe_webhook(
    request: Request,
    stripe_signature: str = Header(default="", alias="Stripe-Signature"),
) -> dict:
    settings = get_settings()
    if not settings.STRIPE_WEBHOOK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhooks are not configured.",
        )
    payload = await request.body()
    stripe = checkout_routes._stripe()
    try:
        event = stripe.Webhook.construct_event(
            payload, stripe_signature, settings.STRIPE_WEBHOOK_SECRET
        )
    except Exception as exc:
        log.warning("Rejected software Stripe webhook: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signature."
        ) from exc

    handled = await run_in_threadpool(
        _run_software_stripe_webhook,
        request.app,
        event["type"],
        dict(event["data"]["object"]),
    )
    return {"received": True, "handled": handled}


# ---------------------------------------------------------------------------
# Admin license & trial endpoints
# ---------------------------------------------------------------------------


@admin_router.get("/licenses")
def admin_list_licenses(db: Session = Depends(get_db)) -> list[dict]:
    rows = db.execute(
        select(SoftwareLicense).order_by(
            SoftwareLicense.created_at.desc(), SoftwareLicense.id.desc()
        )
    ).scalars().all()
    counts = {
        lic_id: int(n)
        for lic_id, n in db.execute(
            select(SoftwareActivation.license_id, func.count(SoftwareActivation.id))
            .where(SoftwareActivation.deactivated_at.is_(None))
            .group_by(SoftwareActivation.license_id)
        ).all()
    }
    return [_license_summary(r, counts.get(r.id, 0)) for r in rows]


@admin_router.post("/licenses/comp", status_code=status.HTTP_201_CREATED)
def admin_issue_comp_license(
    body: AdminCompLicenseIn, db: Session = Depends(get_db)
) -> dict:
    product = _validate_product(body.product)
    plan_info = PLAN_CATALOG.get(body.plan)
    if plan_info is None:
        raise HTTPException(status_code=404, detail="Unknown plan.")

    effective_max_seats = int(body.max_seats or plan_info["max_seats"])
    clean_machine_ids: Optional[list[str]] = None
    if body.machine_ids is not None:
        clean_machine_ids = list(
            dict.fromkeys(m.strip().lower() for m in body.machine_ids if m and m.strip())
        )
        if not clean_machine_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="machine_ids cannot be empty when provided.",
            )
        if "*" in clean_machine_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="machine_ids cannot contain wildcard '*'. Use allow_wildcard=true instead.",
            )
        if len(clean_machine_ids) > effective_max_seats:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Requested {len(clean_machine_ids)} machine IDs exceeds max_seats "
                    f"({effective_max_seats})."
                ),
            )

    settings = get_settings()
    now = datetime.now(timezone.utc)
    lic_key = generate_license_key()
    while db.execute(
        select(SoftwareLicense.id).where(SoftwareLicense.license_key == lic_key)
    ).first() is not None:
        lic_key = generate_license_key()

    period_end = (
        None
        if body.plan == "perpetual"
        else now + timedelta(days=int(body.days_valid or (366 if "yearly" in body.plan else 32)))
    )
    updates_until = now + timedelta(days=365) if body.plan == "perpetual" else period_end

    lic = SoftwareLicense(
        product=product,
        license_key=lic_key,
        plan=body.plan,
        status="active",
        email=str(body.email).strip().lower(),
        full_name=body.full_name.strip()[:200],
        company=body.company.strip()[:200],
        max_seats=effective_max_seats,
        amount_cents=0,
        currency="usd",
        current_period_end=period_end,
        updates_until=updates_until,
        valid_major_version=CURRENT_MAJOR_VERSION,
        allow_offline_file=(
            bool(body.allow_offline_file)
            if body.allow_offline_file is not None
            else bool(plan_info["allow_offline_file"])
        ),
        notes=body.notes.strip()[:1000],
    )
    db.add(lic)
    db.commit()
    db.refresh(lic)

    if body.send_email_to_user:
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
                portal_url="",
                current_period_end=lic.current_period_end,
                updates_until=lic.updates_until,
            ),
            db=db,
            scope_kind="software",
            scope_code=product,
            audience="buyer",
            template="software_license_delivered",
        )

    out = _license_summary(lic, 0)
    if lic.allow_offline_file:
        if clean_machine_ids is not None:
            out["offline_token"] = issue_license_token(
                lic,
                machine_id=clean_machine_ids[0],
                machine_ids=clean_machine_ids,
                online_perpetual=False,
            )
        elif body.allow_wildcard:
            out["offline_token"] = issue_license_token(
                lic,
                machine_id="*",
                online_perpetual=False,
            )
    return out


@admin_router.get("/licenses/{license_id}/offline-token")
def admin_export_offline_token(
    license_id: int,
    machine_id: str = "",
    machine_ids: Optional[list[str]] = Query(default=None),
    allow_wildcard: bool = False,
    db: Session = Depends(get_db),
) -> dict:
    lic = db.get(SoftwareLicense, license_id)
    if lic is None:
        raise HTTPException(status_code=404, detail="License not found.")
    if not _is_license_entitled(lic):
        raise HTTPException(status_code=409, detail="License is not currently active.")
    if not lic.allow_offline_file:
        raise HTTPException(
            status_code=409,
            detail="Offline .p3dwlic file export is not enabled for this license.",
        )

    clean_machine = machine_id.strip().lower()
    clean_ids: Optional[list[str]] = None
    if machine_ids is not None:
        raw_ids = [
            part.strip().lower()
            for item in machine_ids
            for part in item.split(",")
            if part and part.strip()
        ]
        if "*" in raw_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="machine_ids cannot contain wildcard '*'. Use allow_wildcard=true instead.",
            )
        if clean_machine and clean_machine != "*":
            raw_ids.append(clean_machine)
        clean_ids = list(dict.fromkeys(raw_ids))
        if not clean_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="machine_ids cannot be empty when provided.",
            )
        if len(clean_ids) > int(lic.max_seats or 1):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Requested {len(clean_ids)} machine IDs exceeds max_seats "
                    f"({lic.max_seats})."
                ),
            )

    if clean_ids is not None:
        target = clean_machine if (clean_machine and clean_machine != "*") else clean_ids[0]
    elif clean_machine in ("", "*"):
        if not allow_wildcard:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Offline token export requires machine_id, machine_ids, or "
                    "explicit allow_wildcard=true."
                ),
            )
        target = "*"
    else:
        target = clean_machine

    return {
        "license_key": lic.license_key,
        "machine_id": target,
        "machine_ids": clean_ids,
        "filename": f"{lic.license_key.lower()}.p3dwlic",
        "token": issue_license_token(
            lic,
            machine_id=target,
            machine_ids=clean_ids,
            online_perpetual=False,
        ),
    }


@admin_router.post("/licenses/{license_id}/revoke")
def admin_revoke_license(
    license_id: int, body: AdminRevokeIn, db: Session = Depends(get_db)
) -> dict:
    with lock_license_row(db, license_id) as lic:
        if lic is None:
            raise HTTPException(status_code=404, detail="License not found.")
        lic.status = "revoked"
        if body.reason.strip():
            lic.notes = (lic.notes + f"\nRevoked: {body.reason.strip()}").strip()
        db.commit()
        return {"ok": True, "license": _license_summary(lic)}


@admin_router.get("/trials")
def admin_list_trials(db: Session = Depends(get_db)) -> list[dict]:
    rows = db.execute(
        select(SoftwareTrial)
        .order_by(SoftwareTrial.created_at.desc(), SoftwareTrial.id.desc())
        .limit(200)
    ).scalars().all()
    return [
        {
            "id": t.id,
            "product": t.product,
            "email": t.email,
            "full_name": t.full_name,
            "company": t.company,
            "machine_id": t.machine_id[:12] + "…" if len(t.machine_id) > 12 else t.machine_id,
            "machine_name": t.machine_name,
            "app_version": t.app_version,
            "started_at": t.started_at.isoformat() if t.started_at else None,
            "expires_at": t.expires_at.isoformat() if t.expires_at else None,
        }
        for t in rows
    ]
