"""Learner-facing academy API.

Public (no auth):
  GET  /api/academy/catalog                    — every live product
  GET  /api/academy/catalog/{code}             — one product + curriculum
  POST /api/academy/auth/request-link          — email a sign-in link
  POST /api/academy/auth/verify                — exchange link token for session
  GET  /api/academy/verify/{cert_code}         — public certificate check
  POST /api/academy/beacon                     — a stamped copy calling home

Learner (session cookie):
  GET  /api/academy/me                         — identity + entitlements
  POST /api/academy/auth/logout
  GET  /api/academy/course/{code}              — modules, gates, progress
  GET  /api/academy/lesson/{id}                — lesson + signed playback URLs
  POST /api/academy/lesson/{id}/progress       — player heartbeat
  GET  /api/academy/quiz/{module_id}/{set}     — items WITHOUT answers
  POST /api/academy/quiz/{module_id}/{set}     — submit, grade, gate
  POST /api/academy/certificate/{code}         — issue if complete
  POST /api/academy/accept-terms               — click-wrap acceptance (logged)
  GET  /api/academy/slide-image/{module}/{n}/{size} — watermarked slide pixels
  GET  /api/academy/asset/{lesson_id}          — gated blob (simulator, labs)

The answer key never crosses the wire. `_public_item()` is the only
serializer used for quiz items, and it has no path to `answer`.

Slide images and asset blobs exist ONLY behind the two endpoints above:
both check the module-level entitlement, both send no-store cache headers,
and both stamp the learner's identity into what they serve — the slide
pixels are watermarked server-side, and HTML assets get a licensed-to
banner plus a per-copy fingerprint. There is no public URL to find.

Every HTML asset is stamped with a token unique to that download and a row
in `academy_asset_deliveries`, so a leaked copy names the account it came
from; and it calls `/beacon` once when opened, so a copy running off a hard
drive or under another account reports itself. See app/provenance.py.
"""
from __future__ import annotations

import json
import logging
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import timedelta
from urllib.parse import quote as url_quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import academy as svc
from .. import activity
from .. import asset_lock as lock
from .. import learner_requests as lr
from .. import integrity_alerts as alerts
from .. import provenance as prov
from .. import rate_limit
from ..config import get_settings
from ..db import get_db
from ..device_tracking import DEVICE_COOKIE_NAME, track_device
from ..emailer import login_link_html, send_email
from ..rate_limit import (
    ACADEMY_LINK_IP_LIMITER,
    ACADEMY_VERIFY_IP_LIMITER,
    enforce_window,
)
from ..learner_auth import (
    clear_learner_cookie,
    consume_login_token,
    issue_login_token,
    optional_learner,
    recent_link_count,
    require_learner,
    sanitize_next_path,
    set_learner_cookie,
)
from ..models import (
    AssetBlob,
    AssetDelivery,
    AssetPing,
    Certificate,
    Chapter,
    Enrollment,
    Learner,
    Lesson,
    Module,
    ModuleGrant,
    Product,
    QuizItem,
    Slide,
    SlideImage,
)
from ..stream_tokens import is_configured as stream_configured
from ..stream_tokens import playback_urls

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/academy", tags=["academy"])

class GateLocked(HTTPException):
    """403 for a sequential-gate refusal.

    `detail` stays a plain sentence so any client — including a cached older
    build of the SPA — renders something a human can read. The structured
    payload rides alongside under `gate`, which is what the current UI uses
    to link straight to the blocking evaluation. See the handler registered
    in main.py.
    """

    def __init__(self, blocker: dict) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN,
                         detail=blocker["message"])
        self.blocker = blocker



# -----------------------------------------------------------------------------
# Schemas
# -----------------------------------------------------------------------------

class RequestLinkIn(BaseModel):
    email: EmailStr
    next_path: str = "/learn"
    # Honeypot — same trick as the registration form. Bots fill it, humans
    # never see it. A filled value is dropped silently.
    website: str = ""


class VerifyIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class ProgressIn(BaseModel):
    position_s: int = Field(ge=0, le=60 * 60 * 12)
    watched_delta_s: int = Field(default=0, ge=0, le=60)


class SubmitQuizIn(BaseModel):
    responses: dict


class OkOut(BaseModel):
    ok: bool = True


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def _product_or_404(db: Session, code: str) -> Product:
    product = db.get(Product, code)
    if product is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    return product


def _curriculum(db: Session, product_code: str) -> list[dict]:
    """Public curriculum outline — safe for the sales page, no lesson payloads."""
    modules = db.execute(
        select(Module)
        .where(Module.product_code == product_code)
        .order_by(Module.position)
    ).scalars().all()
    out = []
    for module in modules:
        lessons = db.execute(
            select(Lesson).where(Lesson.module_id == module.id).order_by(Lesson.position)
        ).scalars().all()
        out.append(
            {
                "code": module.code,
                "title": module.title,
                "summary": module.summary,
                "position": module.position,
                "hours": module.hours,
                "objectives": module.objectives or [],
                "topics": module.topics or [],
                "lesson_count": len(lessons),
                "duration_s": sum(l.duration_s for l in lessons),
                "has_video": any(l.kind == "video" for l in lessons),
                "has_quiz": bool(module.quiz_app_url)
                or svc.module_has_items(db, module.id, "formative"),
                "preview_lesson_id": next(
                    (l.id for l in lessons if l.is_preview), None
                ),
            }
        )
    return out


def _product_public(db: Session, product: Product) -> dict:
    return {
        "code": product.code,
        "title": product.title,
        "subtitle": product.subtitle,
        "summary": product.summary,
        "price_cents": product.price_cents,
        "currency": product.currency,
        "total_hours": product.total_hours,
        "status": product.status,
        "curriculum": _curriculum(db, product.code),
    }


def _public_item(item: QuizItem) -> dict:
    """Serialize a quiz item for the learner. Never includes `answer`."""
    return {
        "code": item.code,
        "kind": item.kind,
        "stem": item.stem,
        "options": item.options or [],
        "cognitive_level": item.cognitive_level,
        "position": item.position,
        # Items are ordered as (curriculum_section * 100 + index), so the UI
        # can chunk a long bank into the sections the curriculum defines
        # instead of presenting 40 questions as one wall.
        "section": item.position // 100,
        # The rubric is shown deliberately: for short-answer items the
        # learner should know what they're being marked against.
        "rubric": item.rubric if item.kind == "short" else "",
    }


# -----------------------------------------------------------------------------
# Catalog (public)
# -----------------------------------------------------------------------------

@router.get("/catalog")
def catalog(db: Session = Depends(get_db)) -> dict:
    products = db.execute(
        select(Product).where(Product.status == "live").order_by(Product.title)
    ).scalars().all()
    return {"products": [_product_public(db, p) for p in products]}


@router.get("/catalog/{code}")
def catalog_detail(
    code: str,
    db: Session = Depends(get_db),
    learner: Learner | None = Depends(optional_learner),
) -> dict:
    product = _product_or_404(db, code)
    if product.status != "live" and not svc.has_access(db, learner, code):
        raise HTTPException(status_code=404, detail="Course not found.")
    data = _product_public(db, product)
    data["owned"] = svc.has_access(db, learner, code)
    return data


# -----------------------------------------------------------------------------
# A page that failed to draw in a visitor's browser
# -----------------------------------------------------------------------------

class ClientErrorIn(BaseModel):
    path: str = Field(default="", max_length=300)
    message: str = Field(default="", max_length=500)


@router.post("/client-error", response_model=OkOut)
def client_error(
    body: ClientErrorIn,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner | None = Depends(optional_learner),
) -> OkOut:
    """The page error screen reports here (2026-11-27).

    A page that crashes in the browser leaves no trace on the server: a
    candidate's written examination once vanished that way, answers and all,
    and nothing anywhere could say what had happened. Now every crash is in
    the logs, and a signed-in learner's is on their Student Activity page.
    """
    path = body.path.strip()[:300]
    message = " ".join(body.message.split())[:500]
    log.warning(
        "Page failed to draw in the browser: path=%s learner=%s error=%s",
        path, learner.email if learner else "-", message,
    )
    if learner is not None:
        activity.record(
            db, learner.id, "page_error", request=request,
            label=f"A page failed to draw on their screen — {path or 'unknown page'}",
            detail={"path": path, "error": message},
            dedupe=timedelta(minutes=10),
        )
    return OkOut()


# -----------------------------------------------------------------------------
# Auth
# -----------------------------------------------------------------------------

@router.post("/auth/request-link", response_model=OkOut)
def request_link(body: RequestLinkIn, request: Request, db: Session = Depends(get_db)) -> OkOut:
    """Email a one-time sign-in link.

    Always returns ok=True, whether or not the address is known. Confirming
    which emails have accounts would leak the customer list to anyone with
    a browser, and the endpoint is unauthenticated by nature.
    """
    enforce_window(
        ACADEMY_LINK_IP_LIMITER,
        rate_limit.client_ip(request),
        "Too many sign-in link requests in a short time. Please wait a few minutes and try again.",
    )
    if body.website.strip():  # honeypot tripped
        return OkOut()

    settings = get_settings()
    email = body.email.lower().strip()

    learner = db.execute(
        select(Learner).where(Learner.email == email)
    ).scalar_one_or_none()

    # An owner address is configured by the operator, not claimed by a caller,
    # so the row is created on first request rather than requiring a purchase
    # first. Without this a newly-added owner has no way in at all: this
    # endpoint would no-op, and password signup on an owner address is refused
    # by design. The link still only reaches the mailbox itself.
    if learner is None and email in settings.owner_emails_list:
        learner = svc.upsert_learner(db, email, "")
        log.info("Created owner account on first sign-in request")

    if learner is None or learner.status != "active":
        log.info("Sign-in link requested for unknown/blocked address")
        return OkOut()

    svc.promote_if_owner(db, learner)

    if recent_link_count(db, learner.id) >= settings.LOGIN_LINK_MAX_PER_HOUR:
        log.warning("Sign-in link rate limit hit for learner id=%s", learner.id)
        activity.record(
            db, learner.id, "link_requested", request=request, visit="none",
            label="Asked for a sign-in link — hourly limit reached, none sent",
            detail={"sent": False},
        )
        return OkOut()

    next_path = sanitize_next_path(body.next_path)
    raw = issue_login_token(db, learner, next_path=next_path)
    link = f"{settings.SITE_URL}/learn/signin?token={raw}"

    send_email(
        to=learner.email,
        subject="Your ProReadyEngineer sign-in link",
        html=login_link_html(
            learner.full_name or "", link, settings.LOGIN_LINK_TTL_SECONDS // 60
        ),
        db=db, scope_kind="system", scope_code="signin",
        audience="learner", template="login_link",
    )
    activity.record(
        db, learner.id, "link_requested", request=request, visit="none",
        label="Asked for a sign-in link", detail={"sent": True},
    )
    return OkOut()


@router.post("/auth/verify")
def verify(
    body: VerifyIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    enforce_window(
        ACADEMY_VERIFY_IP_LIMITER,
        rate_limit.client_ip(request),
        "Too many sign-in verification attempts in a short time. Please wait a few minutes and try again.",
    )
    result = consume_login_token(db, body.token)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This sign-in link has expired or was already used. Request a new one.",
        )
    learner, next_path = result
    # Magic-link sign-in is the other way an owner email gets proven, so
    # promote here too — otherwise is_staff only ever gets set on the
    # password path and the quiz apps never see is_admin.
    svc.promote_if_owner(db, learner)
    set_learner_cookie(response, learner)
    # A fresh sign-in always opens a new visit on this browser (minting the
    # device cookie now if the browser has none yet).
    track_device(db, learner, request, response,
                 request.cookies.get(DEVICE_COOKIE_NAME, ""), sign_in="link")
    activity.record(db, learner.id, "sign_in", request=request,
                    label="Signed in with an email link", detail={"method": "link"})
    return {
        "ok": True,
        "email": learner.email,
        "full_name": learner.full_name,
        "next_path": next_path,
    }


@router.post("/auth/logout", response_model=OkOut)
def logout(response: Response) -> OkOut:
    clear_learner_cookie(response)
    return OkOut()


class SetPasswordIn(BaseModel):
    password: str = Field(min_length=8, max_length=128)


@router.post("/auth/set-password", response_model=OkOut)
def set_password(
    body: SetPasswordIn,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> OkOut:
    """Set the password the legacy quiz apps sign in with.

    Only reachable from a session, which means the mailbox was already proven
    by opening a magic link. That is what makes it safe for this to overwrite
    an existing password: it is the account-recovery path as well as the
    first-time setup path, and it never accepts an email from the caller.
    """
    from .compat import hash_password

    learner.password_hash = hash_password(body.password)
    db.commit()
    log.info("Learner %s set a quiz-app password", learner.email)
    return OkOut()


@router.get("/me")
def me(
    db: Session = Depends(get_db),
    learner: Learner | None = Depends(optional_learner),
) -> dict:
    if learner is None:
        return {"signed_in": False}
    rows = db.execute(
        select(Enrollment).where(
            Enrollment.learner_id == learner.id, Enrollment.status == "active"
        )
    ).scalars().all()
    # Write-on-read settlement enforcement: a bank payment past its
    # 7-business-day deadline drops out of /me the moment it's looked at.
    rows = [r for r in rows if svc.settlement_ok(db, r)]
    products = {p.code: p for p in db.execute(select(Product)).scalars().all()}

    # Module-level grants surface as course access too — a learner holding
    # only "Day 1" must still find the course on their dashboard.
    grant_rows = db.execute(
        select(ModuleGrant, Module)
        .join(Module, Module.id == ModuleGrant.module_id)
        .where(
            ModuleGrant.learner_id == learner.id,
            ModuleGrant.status == "active",
        )
    ).all()
    enrolled_codes = {r.product_code for r in rows}
    granted_products = []
    seen = set()
    for _grant, module in grant_rows:
        if module.product_code in enrolled_codes or module.product_code in seen:
            continue
        seen.add(module.product_code)
        granted_products.append(
            {
                "product_code": module.product_code,
                "title": products[module.product_code].title
                if module.product_code in products
                else module.product_code,
                "partial": True,
            }
        )

    settings = get_settings()
    return {
        "signed_in": True,
        "email": learner.email,
        "full_name": learner.full_name,
        "is_owner": svc.is_owner(learner),
        # Lets the dashboard prompt for one before sending someone to a quiz
        # app they would otherwise be unable to sign in to.
        "has_password": bool(learner.password_hash),
        "enrollments": [
            {
                "product_code": r.product_code,
                "title": products[r.product_code].title
                if r.product_code in products
                else r.product_code,
                "granted_at": r.granted_at,
                "expires_at": r.expires_at,
            }
            for r in rows
        ],
        "module_grants": granted_products,
        # Click-wrap state: the UI must collect an acceptance for the current
        # terms version before opening any protected material.
        "terms_version": settings.TERMS_VERSION,
        "terms_accepted": svc.terms_accepted(db, learner, settings.TERMS_VERSION),
    }


class AcceptTermsIn(BaseModel):
    version: str = Field(min_length=1, max_length=32)


@router.post("/accept-terms", response_model=OkOut)
def accept_terms(
    body: AcceptTermsIn,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> OkOut:
    """Record the click-wrap acceptance of the training terms.

    The version echoes back what the UI showed, and only the current version
    counts — accepting an old document is not accepting the new one.
    """
    settings = get_settings()
    if body.version != settings.TERMS_VERSION:
        raise HTTPException(
            status_code=409,
            detail="The terms were updated — please review the current version.",
        )
    svc.record_terms_acceptance(
        db, learner, body.version, request.headers.get("user-agent", "")
    )
    log.info("Learner %s accepted terms %s", learner.email, body.version)
    return OkOut()


# -----------------------------------------------------------------------------
# Course + lessons
# -----------------------------------------------------------------------------

@router.get("/course/{code}")
def course(
    code: str,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    product = _product_or_404(db, code)
    if not svc.has_any_access(db, learner, code):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this course yet.",
        )
    activity.record(
        db, learner.id, "course_open", request=request, product_code=code,
        label=f"Opened the course page — {product.title}",
        dedupe=timedelta(minutes=30),
    )
    modules = svc.course_state(db, learner, code)
    total_lessons = sum(m["lesson_count"] for m in modules)
    done_lessons = sum(m["lessons_completed"] for m in modules)
    certificate = db.execute(
        select(Certificate).where(
            Certificate.learner_id == learner.id,
            Certificate.product_code == code,
            Certificate.tier == "completion",
        )
    ).scalar_one_or_none()
    return {
        "product": {
            "code": product.code,
            "title": product.title,
            "subtitle": product.subtitle,
            "total_hours": product.total_hours,
            "sequential_gate": product.sequential_gate,
        },
        "modules": modules,
        "percent": round(100.0 * done_lessons / total_lessons, 1)
        if total_lessons
        else 0.0,
        "lessons_completed": done_lessons,
        "lessons_total": total_lessons,
        "complete": svc.course_complete(db, learner, code),
        "certificate_code": certificate.code if certificate else None,
        "video_ready": stream_configured(),
        # The three self-service buttons (start over / request completion
        # marks / request the answer key) and what each may do right now.
        "support": lr.support_state(db, learner, product),
    }


class ResetIn(BaseModel):
    # The word the learner had to type; a stray click cannot wipe a course.
    confirm: str = ""


class LearnerRequestIn(BaseModel):
    kind: str
    note: str = Field(default="", max_length=1000)


@router.post("/course/{code}/reset")
def reset_course(
    code: str,
    body: ResetIn,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    """Start the course over: the learner's own watch progress, quiz attempts
    and quiz-app state for this course are cleared. Certificates are kept."""
    product = _product_or_404(db, code)
    if not svc.has_any_access(db, learner, code):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="You don't have access to this course yet.")
    if body.confirm.strip().upper() != "RESET":
        raise HTTPException(status_code=status.HTTP_428_PRECONDITION_REQUIRED,
                            detail="Type RESET to confirm starting the course over.")
    result = lr.reset_progress(db, learner, product)
    activity.record(
        db, learner.id, "course_reset", request=request, product_code=code,
        label=f"Started the course over (own progress reset) — {product.title}",
    )
    return {"ok": True, **result}


@router.post("/course/{code}/requests")
def create_learner_request(
    code: str,
    body: LearnerRequestIn,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    """Ask the instructor for completion marks or the answer key. Emails the
    owner; nothing is applied until he approves in the admin panel."""
    product = _product_or_404(db, code)
    if not svc.has_any_access(db, learner, code):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="You don't have access to this course yet.")
    try:
        row = lr.create_request(db, learner, product, body.kind, body.note)
    except lr.RequestRefused as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return {
        "ok": True,
        "id": row.id,
        "kind": row.kind,
        "status": row.status,
        "support": lr.support_state(db, learner, product),
    }



def _resume_position(lesson: Lesson, prog) -> int:
    """Where the player should resume.

    A recording can be replaced by a shorter one after a learner has watched
    the old one; a saved position past the new end would seek to a black
    frame. Start such a lesson over — its completion, if earned, is kept on
    the progress row regardless. Decks are unaffected: the viewer clamps the
    slide index itself.
    """
    if prog is None:
        return 0
    if lesson.kind == "video" and lesson.duration_s and prog.position_s >= lesson.duration_s:
        return 0
    return prog.position_s


@router.get("/lesson/{lesson_id}")
def lesson_detail(
    lesson_id: int,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner | None = Depends(optional_learner),
) -> dict:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found.")

    ok, reason = svc.lesson_accessible(db, learner, lesson)
    if not ok:
        if isinstance(reason, dict):
            raise GateLocked(reason)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)

    module = db.get(Module, lesson.module_id)
    if learner is not None:
        activity.record(
            db, learner.id, "lesson_open", request=request,
            product_code=module.product_code if module else "",
            module_id=lesson.module_id, lesson_id=lesson.id,
            label=f"Opened “{lesson.title}”", detail={"lesson_kind": lesson.kind},
            dedupe=timedelta(minutes=30),
        )
    prog = svc.progress_map(db, learner, [lesson.id]).get(lesson.id)

    siblings = db.execute(
        select(Lesson).where(Lesson.module_id == lesson.module_id).order_by(Lesson.position)
    ).scalars().all()
    index = next((i for i, l in enumerate(siblings) if l.id == lesson.id), 0)

    # Chapters are how a three-hour recording becomes navigable. Their titles
    # come from the deck's own section names, and the timestamps from matching
    # what was on screen to the slides, so they mark where a topic is actually
    # taught rather than where an upload limit happened to cut the file.
    chapters = db.execute(
        select(Chapter).where(Chapter.lesson_id == lesson.id).order_by(Chapter.position)
    ).scalars().all()
    slides = db.execute(
        select(Slide).where(Slide.module_id == lesson.module_id).order_by(Slide.number)
    ).scalars().all()

    return {
        "id": lesson.id,
        "code": lesson.code,
        "title": lesson.title,
        "kind": lesson.kind,
        "duration_s": lesson.duration_s,
        "body": lesson.body,
        "asset_path": lesson.asset_path,
        "is_preview": lesson.is_preview,
        "module": {
            "id": module.id if module else None,
            "code": module.code if module else "",
            "title": module.title if module else "",
            "product_code": module.product_code if module else "",
        },
        "playback": playback_urls(lesson.video_uid) if lesson.kind == "video" else None,
        "video_pending": lesson.kind == "video"
        and (not lesson.video_uid or not stream_configured()),
        "progress": {
            "position_s": _resume_position(lesson, prog),
            "watched_s": prog.watched_s if prog else 0,
            "completed": svc.lesson_is_complete(lesson, prog, len(slides)),
            # How much of a video must play before it counts as complete:
            # the page shows the learner how much is left.
            "needed_s": svc.seconds_needed(lesson) if lesson.kind == "video" else 0,
        },
        "chapters": [
            {
                "title": c.title,
                "start_s": c.start_s,
                "end_s": c.end_s,
                "slides": c.slides or [],
            }
            for c in chapters
        ],
        "slides": [
            {
                "number": s_.number,
                "title": s_.title,
                "section": s_.section,
                "appears_at_s": s_.appears_at_s,
                "image_sm": s_.image_sm,
                "image_lg": s_.image_lg,
                # A movie is embedded on this slide — the viewer offers Play
                # and streams it from the gated slide-video endpoint.
                "has_video": bool(s_.video_asset),
            }
            for s_ in slides
        ],
        "prev_lesson_id": siblings[index - 1].id if index > 0 else None,
        "next_lesson_id": siblings[index + 1].id if index + 1 < len(siblings) else None,
        # Watermark shown over the player and slide viewer. Rendering the
        # buyer's own address on every frame is the deterrent that survives
        # a screen recording leaving the building.
        "watermark": learner.email if learner else "",
    }


@router.post("/lesson/{lesson_id}/progress")
def lesson_progress(
    lesson_id: int,
    body: ProgressIn,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found.")
    ok, reason = svc.lesson_accessible(db, learner, lesson)
    if not ok:
        if isinstance(reason, dict):
            raise GateLocked(reason)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)

    before = svc.progress_map(db, learner, [lesson.id]).get(lesson.id)
    was_complete = before is not None and before.completed_at is not None
    row = svc.record_progress(
        db, learner, lesson, body.position_s, body.watched_delta_s
    )
    if row.completed_at is not None and not was_complete:
        # This heartbeat completed a lesson: it may have been the last one.
        from .. import certificates as certs  # noqa: PLC0415

        module = db.get(Module, lesson.module_id)
        if module is not None:
            certs.maybe_issue_completion(db, learner, module.product_code)
    if body.watched_delta_s > 0:
        module = db.get(Module, lesson.module_id)
        activity.add_time_on_lesson(
            db, learner.id, request, lesson_id=lesson.id, module_id=lesson.module_id,
            product_code=module.product_code if module else "", title=lesson.title,
            seconds=body.watched_delta_s,
        )
    return {
        "ok": True,
        "position_s": row.position_s,
        "watched_s": row.watched_s,
        "completed": row.completed_at is not None,
    }


# -----------------------------------------------------------------------------
# Quizzes
# -----------------------------------------------------------------------------

def _module_for_learner(db: Session, module_id: int, learner: Learner) -> Module:
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    if not svc.module_access(db, learner, module):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this course yet.",
        )
    blocker = svc.gate_blocker(db, learner, module)
    if blocker is not None:
        # Readable message + structured payload; see GateLocked.
        raise GateLocked(blocker)
    return module


@router.get("/quiz/{module_id}/{item_set}")
def quiz_items(
    module_id: int,
    item_set: str,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    if item_set not in ("formative", "summative"):
        raise HTTPException(status_code=400, detail="Unknown item set.")
    module = _module_for_learner(db, module_id, learner)

    items = db.execute(
        select(QuizItem)
        .where(QuizItem.module_id == module.id, QuizItem.item_set == item_set)
        .order_by(QuizItem.position)
    ).scalars().all()

    settings = get_settings()
    previous = svc.best_attempt(db, learner, module.id, item_set)
    activity.record(
        db, learner.id, "quiz_open", request=request,
        product_code=module.product_code, module_id=module.id,
        label=f"Opened the {'evaluation' if item_set == 'formative' else 'mastery check'} — {module.title}",
        detail={"item_set": item_set, "items": len(items)},
    )
    return {
        "module": {"id": module.id, "code": module.code, "title": module.title},
        "item_set": item_set,
        "threshold": settings.MASTERY_THRESHOLD_PCT,
        "items": [_public_item(i) for i in items],
        "best_score": previous.score_pct if previous else None,
        "passed": bool(previous and previous.passed),
    }


@router.post("/quiz/{module_id}/{item_set}")
def submit_quiz(
    module_id: int,
    item_set: str,
    body: SubmitQuizIn,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    if item_set not in ("formative", "summative"):
        raise HTTPException(status_code=400, detail="Unknown item set.")
    module = _module_for_learner(db, module_id, learner)

    attempt = svc.grade_submission(db, learner, module, item_set, body.responses or {})
    if attempt.passed:
        # A pass may have been the last thing standing between the learner
        # and the Certificate of Completion — issue it now, no button.
        from .. import certificates as certs  # noqa: PLC0415

        certs.maybe_issue_completion(db, learner, module.product_code)

    items = {
        i.code: i
        for i in db.execute(
            select(QuizItem).where(
                QuizItem.module_id == module.id, QuizItem.item_set == item_set
            )
        ).scalars().all()
    }
    # Explanations are released only after submission — that's the teaching
    # moment, and withholding them beforehand keeps the bank reusable.
    feedback = [
        {
            "code": code,
            "correct": detail.get("correct"),
            "response": detail.get("response"),
            "explanation": items[code].explanation if code in items else "",
            "rubric": items[code].rubric if code in items else "",
            "needs_review": detail.get("correct") is None,
        }
        for code, detail in attempt.responses.items()
    ]

    return {
        "score_pct": attempt.score_pct,
        "passed": attempt.passed,
        "auto_correct": attempt.auto_correct,
        "auto_total": attempt.auto_total,
        "threshold": get_settings().MASTERY_THRESHOLD_PCT,
        "feedback": feedback,
    }


# Certificates: see routes/certification.py (both tiers, public verification).


# -----------------------------------------------------------------------------
# Protected material serving — slide images and asset blobs
# -----------------------------------------------------------------------------
# Both endpoints below are the ONLY paths to these bytes. Both check the
# module-level entitlement (owner / product enrollment / per-module grant),
# send no-store headers so nothing lands in a shared cache, and stamp the
# learner's identity into what they serve.

_NO_STORE = {
    "Cache-Control": "private, no-store, max-age=0",
    "Pragma": "no-cache",
    "X-Robots-Tag": "noindex, nofollow",
}


def _carry_cookies(dep_response: Response, out: Response) -> Response:
    """Endpoints that build their own Response lose the Set-Cookie headers
    a dependency queued (FastAPI merges those only onto returned data). The
    device cookie is minted in `optional_learner`; without this, a learner
    whose first authenticated request is the simulator would look like a
    new device on every launch."""
    for name, value in dep_response.headers.items():
        if name.lower() == "set-cookie":
            out.headers.append(name, value)
    return out


# Stamping a full-size slide is the heaviest thing this server does per
# request. It all happens on two dedicated workers; other requests wait
# their turn (about 60 ms a slide), so a burst of slide requests, from quick
# paging or from many learners at once, can no longer run the server out of
# memory (2026-11-29: about 20 stamps at once passed the 512 MB limit).
# Dedicated workers, not just a limit on how many run at once: each thread
# keeps the memory it has used for reuse, so stamping spread over the 40
# request threads crept up by about 240 MB, while two workers stay near
# 30 MB however many slides they stamp (measured 2026-11-29).
STAMP_WORKERS = 2
STAMP_WAIT_S = 20.0
_stamp_pool = ThreadPoolExecutor(max_workers=STAMP_WORKERS, thread_name_prefix="slide-stamp")


def _stamp(im, text: str, font, fill, center: tuple[int, int], *,
           angle: float = 0, stroke: int = 0, stroke_fill=None) -> None:
    """Draw `text` centred ("mm") on `center` of `im`, in place.

    The text goes on a patch just big enough to hold it, with the anchor
    exactly at the patch centre so a rotation turns it about the same point
    a full-slide rotation would, and is blended in through its own alpha.
    That is the same arithmetic as compositing a full-size transparent
    layer, at a few hundred kilobytes instead of a full slide per layer:
    the pixels come out identical (checked against the earlier full-layer
    version, 2026-11-29)."""
    from PIL import Image, ImageDraw

    left, top, right, bottom = font.getbbox(text, anchor="mm", stroke_width=stroke)
    pad = 2
    half_w = max(-left, right) + pad
    half_h = max(-top, bottom) + pad
    patch = Image.new("RGBA", (2 * half_w, 2 * half_h), (0, 0, 0, 0))
    ImageDraw.Draw(patch).text(
        (half_w, half_h), text, fill=fill, font=font, anchor="mm",
        stroke_width=stroke, stroke_fill=stroke_fill,
    )
    if angle:
        patch = patch.rotate(angle, resample=Image.BICUBIC, expand=True)
    im.paste(patch, (center[0] - patch.width // 2, center[1] - patch.height // 2), patch)


def _watermark_image(data: bytes, text: str) -> bytes:
    """Burn a per-learner watermark into slide pixels, server-side.

    A corner tag plus a faint diagonal through the middle: unobtrusive to
    study from, expensive to clean up, and it survives a right-click save —
    which is the point. On any Pillow hiccup the original bytes are served
    rather than failing the lesson (the frontend overlay still shows the
    learner's address in that case).

    Memory: one decoded copy of the slide plus two small text patches
    (about 11 MB for a 1920x1080 slide; the full-size layers used before
    needed about 64 MB).
    """
    if not text:
        return data
    try:
        import io

        from PIL import Image, ImageFont

        im = Image.open(io.BytesIO(data))
        if im.mode != "RGB":
            im = im.convert("RGB")
        else:
            im.load()
        w, h = im.size

        try:
            corner_font = ImageFont.load_default(size=max(12, h // 60))
            diag_font = ImageFont.load_default(size=max(18, h // 28))
        except TypeError:  # very old Pillow — unsized bitmap font
            corner_font = diag_font = ImageFont.load_default()

        tag = f"Licensed to {text} · ProReadyEngineer LLC"
        # Centered, in the clear band ABOVE the deck's own footer bar —
        # bottom-left collided with the slides' footer text. ~90% height
        # keeps it off both the footer and (usually) the content, and a
        # translucent centered tag reads as a watermark rather than a
        # rendering defect.
        _stamp(im, tag, corner_font, (255, 255, 255, 140), (w // 2, int(h * 0.9)),
               stroke=1, stroke_fill=(0, 0, 0, 120))
        # Faint diagonal across the middle.
        _stamp(im, text, diag_font, (128, 128, 128, 34), (w // 2, h // 2), angle=25)

        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=False)
        return buf.getvalue()
    except Exception:  # pragma: no cover — never fail a lesson over a stamp
        log.exception("Slide watermarking failed; serving original")
        return data


def _watermark_limited(data: bytes, text: str) -> bytes:
    """`_watermark_image`, run on the dedicated stamping workers."""
    job = _stamp_pool.submit(_watermark_image, data, text)
    try:
        return job.result(timeout=STAMP_WAIT_S)
    except FuturesTimeout:
        job.cancel()  # not started yet: drop it rather than stamp for nobody
        log.warning("Slide stamping busy for %.0f s; asking the browser to retry", STAMP_WAIT_S)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Slides are busy. Please try again in a moment.",
            headers={"Retry-After": "2"},
        ) from None


@router.get("/slide-image/{module_id}/{number}/{size}")
def slide_image(
    module_id: int,
    number: int,
    size: str,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> Response:
    """One slide's pixels, watermarked with the requesting learner's email.

    Auth is the session cookie (the <img> tags request with credentials).
    The entitlement check is module-scoped, so a Day-1-only grant cannot
    fetch Day 2's deck by iterating URLs.
    """
    if size not in ("lg", "sm"):
        raise HTTPException(status_code=404, detail="Unknown size.")
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    if not svc.module_access(db, learner, module):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this material.",
        )
    blocker = svc.gate_blocker(db, learner, module)
    if blocker is not None:
        raise GateLocked(blocker)
    row = db.execute(
        select(SlideImage).where(
            SlideImage.module_id == module_id,
            SlideImage.number == number,
            SlideImage.size == size,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Slide not found.")

    data, content_type, email = row.data, row.content_type, learner.email
    # Nothing below needs the database: hand the connection back before a
    # possible wait for a stamping worker, so waiting requests never hold the
    # pool that every other page needs.
    db.close()
    # Thumbnails skip the burn — too small to read a watermark, and the
    # strip requests dozens at once; the viewer image is always stamped.
    payload = data if size == "sm" else _watermark_limited(data, email)
    # Private (browser-only) caching, keyed on the session cookie: the
    # learner's own machine may keep their own watermarked pixels for a
    # few minutes so paging back/forward and prefetch are instant, while
    # shared caches and CDNs stay excluded. The watermark, not the cache
    # policy, is what protects a file the learner could screenshot anyway.
    headers = {
        "Cache-Control": "private, max-age=900",
        "Vary": "Cookie",
        "X-Robots-Tag": "noindex, nofollow",
    }
    return Response(content=payload, media_type=content_type,
                    headers=headers)


@router.get("/asset/{lesson_id}")
def lesson_asset(
    lesson_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> Response:
    """Serve a protected blob (the mapping simulator, labs, handouts).

    Opens as a top-level navigation on the API origin, so the SameSite=None
    session cookie rides along. HTML gets a licensed-to banner injected and
    a frame-ancestors lockdown; everything gets no-store headers.
    """
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found.")
    ok, reason = svc.lesson_accessible(db, learner, lesson)
    if not ok:
        if isinstance(reason, dict):
            raise GateLocked(reason)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)

    path = lesson.asset_path or ""
    if not path.startswith("blob:"):
        raise HTTPException(status_code=404, detail="This lesson has no stored asset.")
    blob = db.execute(
        select(AssetBlob).where(AssetBlob.key == path[len("blob:"):])
    ).scalar_one_or_none()
    if blob is None:
        raise HTTPException(status_code=404, detail="Asset not found.")

    headers = dict(_NO_STORE)
    headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    data = blob.data

    if blob.content_type.startswith("text/html"):
        # Lock first, stamp second: the loader and the beacon must stay in
        # the clear, and the licence banner must be readable on a copy that
        # never manages to unlock itself.
        try:
            html = data.decode("utf-8", errors="replace")
            token = prov.new_token()
            key_b64 = ""
            if get_settings().ASSET_LOCK_ENABLED:
                key = lock.new_key()
                html = lock.lock_html(
                    html, token=token, key=key, key_url=_key_url(request, token),
                )
                key_b64 = lock.key_to_b64(key)
            html = prov.stamp_html(
                html,
                email=learner.email,
                token=token,
                beacon_url=_beacon_url(request),
            )
        except Exception:  # pragma: no cover
            # Never fall back to the plain file: a lock that fails open is
            # no lock. Fail closed with a message a learner can act on.
            log.exception("Asset lock/stamp failed for lesson %s", lesson_id)
            raise HTTPException(
                status_code=503,
                detail="The material could not be prepared. Try again in a moment.",
            )
        data = html.encode("utf-8")
        delivery = _record_delivery(
            db, request, learner=learner, lesson=lesson,
            token=token, asset_key=path[len("blob:"):], size=len(data),
            key_b64=key_b64,
        )
        _launch_cap_check(db, request, learner=learner, lesson=lesson, delivery=delivery)

    else:
        # A workbook or handout downloads; give it its real name so the file
        # on the learner's disk is "…calculator.xlsx", not "14".
        headers["Content-Disposition"] = _safe_content_disposition(
            blob.filename or path[len("blob:"):]
        )

    log.info("Asset %s served to %s", path, learner.email)
    return _carry_cookies(
        response, Response(content=data, media_type=blob.content_type, headers=headers)
    )


def _safe_content_disposition(raw_name: str, fallback: str = "download") -> str:
    """Build a safe attachment Content-Disposition header without header/path injection."""
    cleaned = "".join(
        ch for ch in (raw_name or "").strip()
        if ord(ch) >= 32 and ord(ch) != 127 and ch not in ('"', "\\", "/")
    ).strip()
    if not cleaned or all(ch == "." for ch in cleaned):
        cleaned = "".join(
            ch for ch in (fallback or "download").strip()
            if ord(ch) >= 32 and ord(ch) != 127 and ch not in ('"', "\\", "/")
        ).strip() or "download"
    if cleaned.isascii():
        return f'attachment; filename="{cleaned}"'
    ascii_fallback = (
        unicodedata.normalize("NFKD", cleaned)
        .encode("ascii", "ignore")
        .decode("ascii")
        .strip()
    )
    if not ascii_fallback or ascii_fallback.startswith("."):
        ascii_fallback = f"download{ascii_fallback}" if ascii_fallback.startswith(".") else "download"
    encoded = url_quote(cleaned.encode("utf-8"), safe="-._~")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


# -----------------------------------------------------------------------------
# Provenance — stamp every copy, and listen for the ones that call home
# -----------------------------------------------------------------------------

def _client_ip(request: Request) -> str:
    """Caller's IP via trusted-proxy extraction."""
    return rate_limit.client_ip(request)[:64]


def _beacon_url(request: Request) -> str:
    """Absolute URL for the call-home ping.

    Derived from the request that served the asset unless pinned in config,
    so a copy opened from a hard drive still knows where to report — the
    whole point is that it works when nothing else about the environment is
    ours any more.
    """
    settings = get_settings()
    if settings.ASSET_BEACON_URL:
        return settings.ASSET_BEACON_URL
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/academy/beacon"


def _key_url(request: Request, token: str) -> str:
    """Absolute URL the locked copy fetches its key from: same origin as
    the copy itself, so the session cookie rides along and nothing else
    does."""
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/academy/asset-key/{token}"


def _record_delivery(
    db: Session, request: Request, *, learner: Learner, lesson: Lesson,
    token: str, asset_key: str, size: int, key_b64: str = "",
) -> AssetDelivery:
    """Write the row that makes a stamped copy traceable (and unlockable)."""
    module = db.get(Module, lesson.module_id) if lesson.module_id else None
    row = AssetDelivery(
        token=token,
        learner_id=learner.id,
        learner_email=learner.email,
        lesson_id=lesson.id,
        module_id=lesson.module_id or 0,
        product_code=(module.product_code if module else "") or "",
        asset_key=asset_key[:128],
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent", "")[:400],
        bytes_sent=size,
        origin_host=(request.url.hostname or "").lower()[:200],
        key_b64=key_b64,
    )
    db.add(row)
    db.commit()
    return row


def _launch_cap_check(
    db: Session, request: Request, *, learner: Learner, lesson: Lesson,
    delivery: AssetDelivery,
) -> None:
    """Count this learner's launches in the last day and raise the alert
    exactly when the threshold is crossed. Owners are exempt: the
    instructor opening his own simulator twenty times is not a signal."""
    try:
        if svc.is_owner(learner):
            return
        from datetime import datetime, timedelta, timezone
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        n = len(db.execute(
            select(AssetDelivery.id).where(
                AssetDelivery.learner_id == learner.id,
                AssetDelivery.served_at >= since,
            )
        ).all())
        alerts.launch_cap(
            db, learner=learner, lesson=lesson,
            product_code=delivery.product_code, launches_24h=n,
        )
    except Exception:  # pragma: no cover
        log.exception("Launch-cap check failed")


def _classify_key_request(request: Request, delivery: AssetDelivery,
                          learner: Learner | None) -> tuple[str, str, str]:
    """Where is the copy asking from? -> (status, page_url, origin).

    Same vocabulary as the beacon so the Integrity tab reads both the same
    way. The loader fetches with `credentials: same-origin` from the page
    the copy is on; a browser then sends `Sec-Fetch-Site: same-origin` and
    a Referer naming our host. A copy on disk sends neither (file pages
    carry no Referer and an opaque origin); a copy re-hosted elsewhere
    names the other host. Older browsers without Sec-Fetch-* fall back to
    the Referer alone.
    """
    referer = request.headers.get("referer", "")[:500]
    origin_hdr = request.headers.get("origin", "")[:300]
    sec_site = request.headers.get("sec-fetch-site", "").lower()

    allowed = set(get_settings().asset_allowed_hosts_set)
    if delivery.origin_host:
        allowed.add(delivery.origin_host)
    allowed.add((request.url.hostname or "").lower())

    if sec_site and sec_site != "same-origin":
        return prov.PING_OFFSITE, referer or "(no page address)", origin_hdr or "null"
    status_ = prov.classify_ping(
        page_url=referer,
        origin=origin_hdr,
        allowed_hosts=allowed,
        issued_to_learner_id=delivery.learner_id,
        session_learner_id=learner.id if learner else None,
    )
    return status_, referer or "(no page address)", origin_hdr


@router.get("/asset-key/{token}", include_in_schema=False)
def asset_key(
    token: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    learner: Learner | None = Depends(optional_learner),
) -> Response:
    """A locked copy asking for the key that lets it run.

    Answered only while the copy is live: it exists, was issued to the
    account asking, is being opened on our own origin, is inside its
    time-to-live, has not been withdrawn, and the account still holds the
    lesson. Every ask — granted or refused — is recorded as a ping so the
    Integrity tab shows it, and a refusal that looks like a leak raises the
    same alert the beacon would. Refusals carry a sentence the loader shows
    to the person in front of the screen.
    """
    from datetime import datetime, timedelta, timezone

    settings = get_settings()
    headers = dict(_NO_STORE)
    token = (token or "")[:32]
    delivery = db.execute(
        select(AssetDelivery).where(AssetDelivery.token == token)
    ).scalar_one_or_none()

    def _ping(status_: str, page_url: str, origin: str) -> AssetPing:
        p = AssetPing(
            token=token,
            delivery_id=delivery.id if delivery else None,
            status=status_,
            page_url=page_url[:500],
            origin=origin[:300],
            referrer="key-request",
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", "")[:400],
            timezone="",
            session_learner_id=learner.id if learner else None,
            session_email=(learner.email if learner else "")[:320],
        )
        db.add(p)
        if delivery is not None:
            delivery.ping_count = (delivery.ping_count or 0) + 1
            order = {
                prov.PING_OFFSITE: 4, prov.PING_OTHER_ACCOUNT: 3,
                prov.PING_UNKNOWN: 2, prov.PING_ANONYMOUS: 1, prov.PING_OK: 0,
            }
            if order.get(status_, 0) > order.get(delivery.worst_status or "", -1):
                delivery.worst_status = status_
        db.commit()
        return p

    def _deny(code: int, detail: str, status_: str, page_url: str = "",
              origin: str = "", alert: bool = False) -> Response:
        if delivery is not None:
            delivery.key_denied = (delivery.key_denied or 0) + 1
        p = _ping(status_, page_url, origin)
        if alert:
            alerts.leak_signal(db, ping=p, delivery=delivery, via="key request")
        log.warning("ASSET KEY DENIED %s token=%s issued_to=%s ip=%s",
                    status_, token, delivery.learner_email if delivery else "?",
                    _client_ip(request))
        return _carry_cookies(response, Response(
            content=json.dumps({"detail": detail}), status_code=code,
            media_type="application/json", headers=headers,
        ))

    if delivery is None:
        return _deny(404, "This copy carries an id this platform never issued. "
                          "Launch the simulator from your course page.",
                     prov.PING_UNKNOWN, request.headers.get("referer", ""),
                     request.headers.get("origin", ""), alert=True)

    status_, page_url, origin = _classify_key_request(request, delivery, learner)

    if delivery.revoked_at is not None:
        return _deny(403, "This copy has been withdrawn by the instructor. "
                          "Launch a fresh one from your course page.",
                     status_, page_url, origin,
                     alert=status_ in prov.ALERT_STATUSES)
    if status_ == prov.PING_OFFSITE:
        return _deny(403, "This copy is not on proreadyengineer.com, so it cannot run. "
                          "Launch the simulator from your course page.",
                     status_, page_url, origin, alert=True)
    if status_ == prov.PING_UNKNOWN:  # pragma: no cover — delivery exists here
        return _deny(404, "Unknown copy.", status_, page_url, origin, alert=True)
    if learner is None:
        return _deny(401, "Your sign-in has expired. Sign in on proreadyengineer.com, "
                          "then launch the simulator from your course page.",
                     prov.PING_ANONYMOUS, page_url, origin)
    if status_ == prov.PING_OTHER_ACCOUNT:
        return _deny(403, "This copy was issued to a different account and cannot run "
                          "under yours. Launch your own from your course page.",
                     status_, page_url, origin, alert=True)

    served_at = delivery.served_at
    if served_at is not None and served_at.tzinfo is None:
        served_at = served_at.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - (served_at or datetime.now(timezone.utc))
    if age > timedelta(hours=settings.ASSET_COPY_TTL_HOURS):
        return _deny(410, "This copy has expired. Launch a fresh one from your "
                          "course page; it takes a second.",
                     prov.PING_OK, page_url, origin)
    if (delivery.key_fetches or 0) >= settings.ASSET_KEY_MAX_FETCHES:
        return _deny(429, "This copy has been reloaded too many times. Launch a fresh "
                          "one from your course page.",
                     prov.PING_OK, page_url, origin)

    lesson = db.get(Lesson, delivery.lesson_id)
    if lesson is None:
        return _deny(404, "This material is no longer available.",
                     prov.PING_OK, page_url, origin)
    ok, _reason = svc.lesson_accessible(db, learner, lesson)
    if not ok:
        return _deny(403, "Your access to this material has ended.",
                     prov.PING_OK, page_url, origin)
    if not delivery.key_b64:
        return _deny(410, "This copy predates the current release. Launch a fresh "
                          "one from your course page.",
                     prov.PING_OK, page_url, origin)

    delivery.key_fetches = (delivery.key_fetches or 0) + 1
    delivery.last_key_at = datetime.now(timezone.utc)
    _ping(prov.PING_OK, page_url, origin)
    return _carry_cookies(response, Response(
        content=json.dumps({"k": delivery.key_b64}),
        media_type="application/json", headers=headers,
    ))


@router.post("/beacon", include_in_schema=False)
async def asset_beacon(
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner | None = Depends(optional_learner),
) -> Response:
    """A stamped copy reporting that it was opened. Public by design.

    A leaked copy has no session, so this endpoint cannot require one — the
    unauthenticated ping *is* the evidence. It is posted by `sendBeacon` with
    a text/plain body, which is a CORS-simple request: it goes out from a
    `file://` page and from any host, and needs no CORS response headers.

    Always answers 204. Nothing here is worth telling a caller about, and a
    silent endpoint gives a leaker no signal that anything was recorded.
    """
    try:
        raw = (await request.body())[:2000].decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip().startswith("{") else {}
        token = str(payload.get("t", ""))[:32]
        if not token:
            return Response(status_code=204)

        delivery = db.execute(
            select(AssetDelivery).where(AssetDelivery.token == token)
        ).scalar_one_or_none()

        # The host that served this very copy counts as on-site for it. That
        # makes the check self-correcting: no config value can be wrong about
        # where the API lives, because the delivery row remembers.
        allowed = set(get_settings().asset_allowed_hosts_set)
        if delivery is not None and delivery.origin_host:
            allowed.add(delivery.origin_host)

        status_ = prov.classify_ping(
            page_url=str(payload.get("u", ""))[:500],
            origin=str(payload.get("o", ""))[:300],
            allowed_hosts=allowed,
            issued_to_learner_id=delivery.learner_id if delivery else None,
            session_learner_id=learner.id if learner else None,
        )

        ping = AssetPing(
            token=token,
            delivery_id=delivery.id if delivery else None,
            status=status_,
            page_url=str(payload.get("u", ""))[:500],
            origin=str(payload.get("o", ""))[:300],
            referrer=str(payload.get("r", ""))[:300],
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", "")[:400],
            screen=str(payload.get("s", ""))[:32],
            timezone=str(payload.get("z", ""))[:64],
            session_learner_id=learner.id if learner else None,
            session_email=(learner.email if learner else "")[:320],
        )
        db.add(ping)

        if delivery is not None:
            delivery.ping_count = (delivery.ping_count or 0) + 1
            order = {
                prov.PING_OFFSITE: 4, prov.PING_OTHER_ACCOUNT: 3,
                prov.PING_UNKNOWN: 2, prov.PING_ANONYMOUS: 1, prov.PING_OK: 0,
            }
            if order.get(status_, 0) > order.get(delivery.worst_status or "", -1):
                delivery.worst_status = status_
        db.commit()

        if status_ in prov.ALERT_STATUSES:
            log.warning(
                "ASSET LEAK SIGNAL %s token=%s issued_to=%s url=%s ip=%s",
                status_, token,
                delivery.learner_email if delivery else "?",
                str(payload.get("u", ""))[:200], _client_ip(request),
            )
            alerts.leak_signal(db, ping=ping, delivery=delivery, via="beacon")
    except Exception:  # pragma: no cover — a beacon must never 500
        log.exception("Beacon handling failed")
    return Response(status_code=204)


# -----------------------------------------------------------------------------
# My courses — everything this account can open, for the /learn chooser
# -----------------------------------------------------------------------------

@router.get("/my-courses")
def my_courses(
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> dict:
    """The courses this account can open, with how it holds each one.

    Owners see every product (drafts included — that is the point of the
    bypass). Everyone else sees products they hold a full enrollment for,
    plus products where they hold at least one per-module grant. Draft
    status does not hide a course here: entitlement implies visibility,
    which is how a cohort learns from a product that is not yet publicly
    for sale.
    """
    products = {
        p.code: p for p in db.execute(select(Product)).scalars().all()
    }

    from .. import certificates as certs  # noqa: PLC0415

    def pack(p: Product, access: str) -> dict:
        module_count = db.execute(
            select(Module).where(Module.product_code == p.code)
        ).scalars().all()
        # Progress and credentials ride along so the /learn hub can show, per
        # course, how far the learner is and what they have already earned
        # without opening each one.
        status_ = certs.completion_status(db, learner, p.code)
        issued = []
        for tier in ("completion", "verified"):
            cert = certs.get_certificate(db, learner, p.code, tier)
            if cert is not None and cert.status == "issued":
                issued.append({
                    "tier": tier,
                    "code": cert.code,
                    "issued_at": cert.issued_at.isoformat() if cert.issued_at else None,
                })
        return {
            "code": p.code,
            "title": p.title,
            "subtitle": p.subtitle,
            "total_hours": p.total_hours,
            "status": p.status,
            "module_count": len(module_count),
            # 'owner' | 'full' | 'partial'
            "access": access,
            "progress": {
                "lessons_done": status_["lessons_done"],
                "lessons_total": status_["lessons_total"],
                "sets_passed": status_["sets_passed"],
                "sets_total": status_["sets_total"],
                "complete": bool(status_["complete"]),
            },
            "certificates": issued,
        }

    out: list[dict] = []
    if svc.is_owner(learner):
        out = [pack(p, "owner") for p in products.values()]
    else:
        from datetime import datetime, timezone

        full_codes: set[str] = set()
        rows = db.execute(
            select(Enrollment).where(
                Enrollment.learner_id == learner.id,
                Enrollment.status == "active",
            )
        ).scalars().all()
        now = datetime.now(timezone.utc)
        for row in rows:
            if not svc.settlement_ok(db, row):
                continue
            expires = svc._aware(row.expires_at)
            if expires is not None and expires <= now:
                continue
            if row.product_code in products and row.product_code not in full_codes:
                full_codes.add(row.product_code)
                out.append(pack(products[row.product_code], "full"))

        grant_rows = db.execute(
            select(ModuleGrant, Module)
            .join(Module, Module.id == ModuleGrant.module_id)
            .where(
                ModuleGrant.learner_id == learner.id,
                ModuleGrant.status == "active",
            )
        ).all()
        seen_partial: set[str] = set()
        for _grant, module in grant_rows:
            code = module.product_code
            if code in full_codes or code in seen_partial or code not in products:
                continue
            seen_partial.add(code)
            out.append(pack(products[code], "partial"))

    out.sort(key=lambda c: c["title"])
    return {"courses": out}


@router.get("/slide-video/{module_id}/{number}")
def slide_video(
    module_id: int,
    number: int,
    request: Request,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> Response:
    """A movie embedded on a slide, streamed with HTTP Range support.

    Same entitlement rule as the slide's pixels: module-scoped, so a
    Day-1-only grant cannot pull Day 2's clips. Range handling is what lets
    the <video> element start instantly and seek; caching stays
    browser-private, keyed on the session cookie, like the slide images.
    """
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    if not svc.module_access(db, learner, module):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this material.",
        )
    blocker = svc.gate_blocker(db, learner, module)
    if blocker is not None:
        raise GateLocked(blocker)
    slide = db.execute(
        select(Slide).where(Slide.module_id == module_id, Slide.number == number)
    ).scalar_one_or_none()
    if slide is None or not slide.video_asset:
        raise HTTPException(status_code=404, detail="This slide has no video.")
    blob = db.execute(
        select(AssetBlob).where(AssetBlob.key == slide.video_asset)
    ).scalar_one_or_none()
    if blob is None:
        raise HTTPException(status_code=404, detail="Video not found.")

    data = blob.data
    size = len(data)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=900",
        "Vary": "Cookie",
        "X-Robots-Tag": "noindex, nofollow",
        "Content-Disposition": "inline",
    }

    range_header = request.headers.get("range", "")
    if range_header.startswith("bytes="):
        try:
            spec = range_header[len("bytes="):].split(",")[0].strip()
            start_s, _, end_s = spec.partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
        except ValueError:
            raise HTTPException(status_code=416, detail="Bad range.")
        # An open start ("bytes=-500") means the LAST 500 bytes.
        if not start_s:
            start = max(0, size - (int(end_s) if end_s else 0))
            end = size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            raise HTTPException(
                status_code=416,
                detail="Range not satisfiable.",
                headers={"Content-Range": f"bytes */{size}"},
            )
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return Response(
            content=data[start:end + 1],
            status_code=206,
            media_type=blob.content_type,
            headers=headers,
        )

    return Response(content=data, media_type=blob.content_type, headers=headers)
