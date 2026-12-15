"""Admin API for the academy: learners, enrollments, content, analytics.

Auth reuses `require_admin`, so the existing session cookie and the bearer
token escape hatch both work unchanged. Every endpoint here is admin-only —
none of it is reachable with a learner session.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .. import academy as svc
from .. import learner_requests as lr
from .. import offers as offers_svc
from .. import provenance as prov
from ..config import get_settings
from ..db import get_db
from ..deploy_auth import DEPLOYER, deployer_may_write, require_admin_or_deployer
from ..deps import require_admin
from ..emailer import enrollment_granted_html, login_link_html, send_email, ttl_phrase
from ..learner_auth import issue_login_token, sanitize_next_path
from ..progress_guard import allow_progress_loss
from ..models import (
    LearnerRequest,
    AssetBlob,
    AssetDelivery,
    AssetPing,
    Chapter,
    CourseOffer,
    Enrollment,
    Learner,
    LearnerDevice,
    LearnerOverlapEvent,
    Lesson,
    LessonProgress,
    Module,
    ModuleGrant,
    Product,
    QuizAttempt,
    QuizItem,
    Slide,
    SlideImage,
)
from ..stats_queries import product_headline_stats

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/academy", tags=["academy-admin"])

# What the verified certificate's "Principles examined" block can carry (see
# certificate_render._draw_verified): two columns, type stepped down to 6.4 pt
# at most, above a fixed signature row.
MAX_COMPETENCIES = 10
MAX_COMPETENCY_CHARS = 150


class GrantIn(BaseModel):
    email: EmailStr
    product_code: str
    full_name: str = ""
    note: str = ""
    send_email_invite: bool = True


class RevokeIn(BaseModel):
    email: EmailStr
    product_code: str


class LoginLinkIn(BaseModel):
    email: EmailStr
    next_path: str = "/learn"
    send_email: bool = False
    # Lifetime of a COPIED link (send_email=False), for handing to someone by
    # WhatsApp or text when email cannot reach them. Defaults to
    # ADMIN_COPY_LINK_TTL_SECONDS (24 h). An emailed link keeps the standard
    # 30 minutes, which is what its email says.
    valid_hours: int | None = Field(default=None, ge=1, le=72)


class ProductPatch(BaseModel):
    title: str | None = None
    subtitle: str | None = None
    summary: str | None = None
    price_cents: int | None = Field(default=None, ge=0)
    currency: str | None = None
    stripe_price_id: str | None = None
    status: str | None = None
    sequential_gate: bool | None = None
    total_hours: float | None = Field(default=None, ge=0)
    # Certification copy + the examined tier's switch and price.
    certificate_descriptor: str | None = Field(default=None, max_length=600)
    certificate_competencies: list[str] | None = None
    advanced_cert_enabled: bool | None = None
    advanced_cert_price_cents: int | None = Field(default=None, ge=0)


class LessonPatch(BaseModel):
    title: str | None = None
    video_uid: str | None = None
    duration_s: int | None = Field(default=None, ge=0)
    asset_path: str | None = None
    body: str | None = None
    is_preview: bool | None = None
    position: int | None = Field(default=None, ge=0)


# -----------------------------------------------------------------------------
# Products & content
# -----------------------------------------------------------------------------

@router.get("/products")
def list_products(
    db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    products = db.execute(select(Product).order_by(Product.title)).scalars().all()
    out = []
    for product in products:
        modules = db.execute(
            select(Module).where(Module.product_code == product.code)
        ).scalars().all()
        lesson_count = db.execute(
            select(func.count(Lesson.id)).where(
                Lesson.module_id.in_([m.id for m in modules] or [0])
            )
        ).scalar_one()
        ready = db.execute(
            select(func.count(Lesson.id)).where(
                Lesson.module_id.in_([m.id for m in modules] or [0]),
                Lesson.kind == "video",
                Lesson.video_uid != "",
            )
        ).scalar_one()
        pending = db.execute(
            select(func.count(Lesson.id)).where(
                Lesson.module_id.in_([m.id for m in modules] or [0]),
                Lesson.kind == "video",
                Lesson.video_uid == "",
            )
        ).scalar_one()
        enrolled = db.execute(
            select(func.count(Enrollment.id)).where(
                Enrollment.product_code == product.code,
                Enrollment.status == "active",
            )
        ).scalar_one()
        out.append(
            {
                "code": product.code,
                "title": product.title,
                "subtitle": product.subtitle,
                "status": product.status,
                "price_cents": product.price_cents,
                "currency": product.currency,
                "stripe_price_id": product.stripe_price_id,
                "total_hours": product.total_hours,
                "module_count": len(modules),
                "lesson_count": lesson_count,
                "videos_ready": ready,
                "videos_pending": pending,
                "active_enrollments": enrolled,
            }
        )
    return {"products": out}


@router.patch("/products/{code}")
def patch_product(
    code: str,
    body: ProductPatch,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    product = db.get(Product, code)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")

    if body.status is not None and body.status not in ("draft", "live"):
        raise HTTPException(status_code=400, detail="status must be draft or live.")

    # Guard rail: refuse to publish a course nobody can actually pay for.
    # Getting this wrong means a live buy button that 409s on click.
    if body.status == "live":
        price = body.price_cents if body.price_cents is not None else product.price_cents
        if price <= 0 and not (
            body.stripe_price_id
            if body.stripe_price_id is not None
            else product.stripe_price_id
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Set a price (or a Stripe price id) before going live.",
            )

    if body.certificate_competencies is not None:
        body.certificate_competencies = [
            " ".join(str(x).split()) for x in body.certificate_competencies if str(x).strip()
        ]
        # The verified certificate prints these in two columns above the
        # signature row. Ten two-line items is the most that fits at the
        # smallest type the renderer will step down to; refuse anything the
        # page cannot carry rather than print a certificate that overlaps.
        if len(body.certificate_competencies) > MAX_COMPETENCIES:
            raise HTTPException(
                status_code=422,
                detail=f"Principles examined: at most {MAX_COMPETENCIES} fit on the certificate "
                       f"({len(body.certificate_competencies)} given).",
            )
        for i, item in enumerate(body.certificate_competencies, start=1):
            if len(item) > MAX_COMPETENCY_CHARS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Principles examined: item {i} is {len(item)} characters; the certificate "
                           f"fits {MAX_COMPETENCY_CHARS} per item.",
                )
    for field, value in body.model_dump(exclude_none=True).items():
        setattr(product, field, value)
    db.commit()
    return {"ok": True, "code": product.code, "status": product.status}


@router.get("/products/{code}/content")
def product_content(
    code: str, db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    product = db.get(Product, code)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    modules = db.execute(
        select(Module).where(Module.product_code == code).order_by(Module.position)
    ).scalars().all()
    out = []
    for module in modules:
        lessons = db.execute(
            select(Lesson).where(Lesson.module_id == module.id).order_by(Lesson.position)
        ).scalars().all()
        item_count = db.execute(
            select(func.count(QuizItem.id)).where(QuizItem.module_id == module.id)
        ).scalar_one()
        out.append(
            {
                "id": module.id,
                "code": module.code,
                "title": module.title,
                "position": module.position,
                "hours": module.hours,
                "quiz_app_url": module.quiz_app_url,
                "quiz_item_count": item_count,
                "lessons": [
                    {
                        "id": l.id,
                        "code": l.code,
                        "title": l.title,
                        "kind": l.kind,
                        "body": l.body or "",
                        "position": l.position,
                        "duration_s": l.duration_s,
                        "video_uid": l.video_uid,
                        "source_file": l.source_file,
                        "asset_path": l.asset_path,
                        "is_preview": l.is_preview,
                    }
                    for l in lessons
                ],
            }
        )
    return {"product": {"code": product.code, "title": product.title}, "modules": out}


@router.patch("/lessons/{lesson_id}")
def patch_lesson(
    lesson_id: int,
    body: LessonPatch,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found.")
    for field, value in body.model_dump(exclude_none=True).items():
        setattr(lesson, field, value)
    db.commit()
    return {"ok": True, "id": lesson.id, "video_uid": lesson.video_uid}


class ChapterIn(BaseModel):
    title: str
    start_s: int
    end_s: int
    slides: list[int] = Field(default_factory=list)


class SlideIn(BaseModel):
    number: int
    title: str = ""
    section: str = ""
    text: str = ""
    appears_at_s: int = -1
    image_lg: str = ""
    image_sm: str = ""


class ModuleIngestIn(BaseModel):
    video_uid: str = ""
    duration_s: int = 0
    chapters: list[ChapterIn] = Field(default_factory=list)
    slides: list[SlideIn] = Field(default_factory=list)
    replace: bool = True


@router.post("/modules/{code}/ingest")
def ingest_module(
    code: str,
    body: ModuleIngestIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Apply the ingest pipeline's output to a module.

    This is the seam between the two halves of the platform: the pipeline turns
    a recording and a deck into a master video plus chapters and slides, and
    this endpoint reshapes the module to match. It is idempotent — running the
    pipeline again and re-posting simply replaces what was there.

    The important thing it does is collapse the per-file video lessons into a
    single one. The source recordings arrive split across a dozen or more files
    purely because of upload limits, and a boundary can land mid-sentence; those
    were never units of teaching and should never have been units of delivery.
    What replaces them is one continuous lesson navigated by named chapters.
    """
    module = db.execute(
        select(Module).where(Module.code == code)
    ).scalar_one_or_none()
    if module is None:
        raise HTTPException(status_code=404, detail=f"No module {code}.")

    lessons = db.execute(
        select(Lesson).where(Lesson.module_id == module.id).order_by(Lesson.position)
    ).scalars().all()
    # Only the seeded upload-size parts ("GT-05-V00", "-V01", ...) and an
    # existing master are the lecture. Any other video lesson in the module —
    # a bonus recording, a demo added later — is somebody's material with
    # somebody's progress on it, and is left exactly as it is.
    part_re = re.compile(rf"^{re.escape(module.code)}-V\d+$")
    master_code = f"{module.code}-LECTURE"
    videos = [
        l for l in lessons
        if l.kind == "video" and (l.code == master_code or part_re.match(l.code))
    ]
    videos.sort(key=lambda l: (l.code != master_code, l.position))

    keep: Lesson | None = None
    migrated = 0
    if videos:
        keep, *extra = videos
        keep.title = f"{module.code} — full lecture"
        keep.code = master_code
        keep.video_uid = body.video_uid
        keep.duration_s = body.duration_s
        keep.source_file = "master.mp4"
        # The surplus part-lessons go, but what learners did on them does
        # not: their progress rows are folded into the master (watched time
        # summed, completion kept when every part was finished) before the
        # part rows are removed — the progress guard would refuse otherwise.
        for row in extra:
            migrated += _fold_progress_into(db, source=row, target=keep, all_parts=extra)
            db.delete(row)
    elif body.video_uid:
        keep = Lesson(
            module_id=module.id,
            code=f"{module.code}-LECTURE",
            title=f"{module.code} — full lecture",
            position=0,
            kind="video",
            video_uid=body.video_uid,
            duration_s=body.duration_s,
            source_file="master.mp4",
        )
        db.add(keep)
        db.flush()

    if body.replace and keep is not None:
        db.execute(delete(Chapter).where(Chapter.lesson_id == keep.id))
    if keep is not None:
        for i, ch in enumerate(body.chapters):
            db.add(
                Chapter(
                    lesson_id=keep.id,
                    position=i,
                    title=ch.title,
                    start_s=ch.start_s,
                    end_s=ch.end_s,
                    slides=ch.slides,
                )
            )

    if body.replace:
        db.execute(delete(Slide).where(Slide.module_id == module.id))
    for sl in body.slides:
        db.add(
            Slide(
                module_id=module.id,
                number=sl.number,
                title=sl.title,
                section=sl.section,
                text=sl.text,
                appears_at_s=sl.appears_at_s,
                image_lg=sl.image_lg,
                image_sm=sl.image_sm,
            )
        )

    db.commit()
    log.info(
        "Admin %s ingested %s: uid=%s chapters=%d slides=%d",
        admin, code, body.video_uid, len(body.chapters), len(body.slides),
    )
    return {
        "ok": True,
        "module": code,
        "lesson_id": keep.id if keep else None,
        "video_uid": body.video_uid,
        "duration_s": body.duration_s,
        "chapters": len(body.chapters),
        "slides": len(body.slides),
        "part_lessons_removed": max(0, len(videos) - 1),
        "progress_rows_migrated": migrated,
    }


def _fold_progress_into(db: Session, *, source: Lesson, target: Lesson, all_parts: list[Lesson]) -> int:
    """Move every learner's progress on a superseded part-lesson onto the master.

    Watched seconds add up (a learner who watched all the parts has watched the
    lecture); the resume position is not meaningful across the join, so the
    master keeps its own; completion carries over only when the learner had
    finished every part. Returns the number of rows folded.
    """
    rows = db.execute(
        select(LessonProgress).where(LessonProgress.lesson_id == source.id)
    ).scalars().all()
    if not rows:
        return 0
    part_ids = [p.id for p in all_parts]
    for src in rows:
        dst = db.execute(
            select(LessonProgress).where(
                LessonProgress.learner_id == src.learner_id,
                LessonProgress.lesson_id == target.id,
            )
        ).scalar_one_or_none()
        if dst is None:
            dst = LessonProgress(
                learner_id=src.learner_id, lesson_id=target.id, position_s=0, watched_s=0
            )
            db.add(dst)
        dst.watched_s = (dst.watched_s or 0) + (src.watched_s or 0)
        if target.duration_s:
            dst.watched_s = min(dst.watched_s, target.duration_s)
        if dst.completed_at is None and src.completed_at is not None:
            finished_every_part = db.execute(
                select(func.count(LessonProgress.id)).where(
                    LessonProgress.learner_id == src.learner_id,
                    LessonProgress.lesson_id.in_(part_ids),
                    LessonProgress.completed_at.is_not(None),
                )
            ).scalar_one() == len(part_ids)
            if finished_every_part:
                dst.completed_at = src.completed_at
        # The part row is history that has been carried over — the guard
        # requires saying so explicitly.
        with allow_progress_loss(f"progress on part-lesson {source.code} folded into {target.code}"):
            db.delete(src)
            db.flush()
    return len(rows)


# -----------------------------------------------------------------------------
# Learners & enrollments
# -----------------------------------------------------------------------------

@router.get("/learners")
def list_learners(
    product_code: str = "",
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    learners = db.execute(
        select(Learner).order_by(Learner.created_at.desc()).limit(500)
    ).scalars().all()
    enrollments = db.execute(select(Enrollment)).scalars().all()
    by_learner: dict[int, list[Enrollment]] = {}
    for row in enrollments:
        by_learner.setdefault(row.learner_id, []).append(row)

    out = []
    for learner in learners:
        # Self-healing: opening the admin table reconciles every stored owner
        # flag with the current OWNER_EMAILS, so a removed owner stops reading
        # as staff here without waiting for them to sign in again.
        svc.sync_owner_flag(db, learner)
        rows = by_learner.get(learner.id, [])
        # Same write-on-read settlement enforcement as the access rule, so the
        # dashboard never shows a lapsed bank payment as live access.
        for r in rows:
            svc.settlement_ok(db, r)
        # The product filter keeps failed-settlement buyers visible: the
        # Buyers tab needs them to badge 'bank payment failed' for follow-up.
        if product_code and not any(
            r.product_code == product_code
            and (r.status == "active" or r.settlement_status == "failed")
            for r in rows
        ):
            continue

        progress_rows = db.execute(
            select(func.count(LessonProgress.id)).where(
                LessonProgress.learner_id == learner.id,
                LessonProgress.completed_at.isnot(None),
            )
        ).scalar_one()
        attempts = db.execute(
            select(func.count(QuizAttempt.id)).where(
                QuizAttempt.learner_id == learner.id
            )
        ).scalar_one()

        out.append(
            {
                "id": learner.id,
                "email": learner.email,
                "full_name": learner.full_name,
                "status": learner.status,
                "is_owner": svc.is_owner(learner),
                "has_password": bool(learner.password_hash),
                "created_at": learner.created_at,
                "last_login_at": learner.last_login_at,
                "lessons_completed": progress_rows,
                "quiz_attempts": attempts,
                "enrollments": [
                    {
                        "product_code": r.product_code,
                        "status": r.status,
                        "source": r.source,
                        "granted_at": r.granted_at,
                        "settlement_status": r.settlement_status,
                        "settlement_deadline": r.settlement_deadline,
                    }
                    for r in rows
                ],
            }
        )
    return {"learners": out, "count": len(out)}


@router.post("/grant")
def grant(
    body: GrantIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    """Give someone access by hand — comps, beta readers, invoice-paid buyers."""
    settings = get_settings()
    product = db.get(Product, body.product_code)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")

    learner = svc.upsert_learner(db, str(body.email), body.full_name)
    svc.grant_enrollment(
        db,
        learner,
        body.product_code,
        source="manual",
        note=body.note or f"granted by {admin}",
    )

    if body.send_email_invite:
        raw = issue_login_token(
            db, learner, next_path=f"/learn/{body.product_code}",
            ttl_seconds=settings.WELCOME_LINK_TTL_SECONDS,
        )
        link = f"{settings.SITE_URL}/learn/signin?token={raw}"
        send_email(
            to=learner.email,
            subject=f"Your access to {product.title}",
            html=enrollment_granted_html(
                learner.full_name or "", product.title, link,
                valid_for=ttl_phrase(settings.WELCOME_LINK_TTL_SECONDS),
            ),
            db=db,
            scope_kind="product",
            scope_code=body.product_code,
            audience="manual",
            template="access_granted",
        )

    log.info("Admin %s granted %s access to %s", admin, learner.email, body.product_code)
    return {"ok": True, "learner_id": learner.id, "email": learner.email}


@router.post("/revoke")
def revoke(
    body: RevokeIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    learner = db.execute(
        select(Learner).where(Learner.email == str(body.email).lower().strip())
    ).scalar_one_or_none()
    if learner is None:
        raise HTTPException(status_code=404, detail="Learner not found.")
    enrollment = db.execute(
        select(Enrollment).where(
            Enrollment.learner_id == learner.id,
            Enrollment.product_code == body.product_code,
        )
    ).scalar_one_or_none()
    if enrollment is None:
        raise HTTPException(status_code=404, detail="Enrollment not found.")
    enrollment.status = "revoked"
    enrollment.note = f"revoked by {admin}"
    db.commit()
    log.info("Admin %s revoked %s from %s", admin, learner.email, body.product_code)
    return {"ok": True}


@router.post("/login-link")
def login_link(
    body: LoginLinkIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    """Mint a sign-in link for any learner — support, debugging, lost email.

    Returns the raw link so it can be copied straight out of the admin panel
    when the person never received the original. The token is single-use; a
    copied link lasts 24 hours (valid_hours to change it) so it survives the
    hand-off by WhatsApp or text, an emailed one the usual 30 minutes.
    """
    settings = get_settings()
    email = str(body.email).lower().strip()
    learner = db.execute(
        select(Learner).where(Learner.email == email)
    ).scalar_one_or_none()
    if learner is None:
        # Owner addresses are created on demand — they are operator config, so
        # there is nothing to look up until the first sign-in. Anyone else has
        # to exist already, which keeps this from doubling as a create-user API.
        if email not in settings.owner_emails_list:
            raise HTTPException(status_code=404, detail="Learner not found.")
        learner = svc.upsert_learner(db, email, "")
    svc.promote_if_owner(db, learner)

    # A copied link travels by WhatsApp or text to someone whose email is not
    # arriving (a full Gmail inbox, 2026-11-23); 30 minutes is too short for
    # that hand-off. It is still single-use.
    if body.send_email:
        ttl = settings.LOGIN_LINK_TTL_SECONDS
    elif body.valid_hours:
        ttl = body.valid_hours * 3600
    else:
        ttl = settings.ADMIN_COPY_LINK_TTL_SECONDS
    raw = issue_login_token(
        db, learner, next_path=sanitize_next_path(body.next_path), ttl_seconds=ttl
    )
    link = f"{settings.SITE_URL}/learn/signin?token={raw}"
    if body.send_email:
        send_email(
            to=learner.email,
            subject="Your ProReadyEngineer sign-in link",
            html=login_link_html(
                learner.full_name or "", link, settings.LOGIN_LINK_TTL_SECONDS // 60
            ),
            db=db, scope_kind="system", scope_code="signin",
            audience="learner", template="login_link_admin",
        )
    log.info("Admin %s minted a sign-in link for %s", admin, learner.email)
    return {
        "ok": True,
        "email": learner.email,
        "link": link,
        "expires_in_seconds": ttl,
        "expires_label": ttl_phrase(ttl),
        "emailed": bool(body.send_email),
    }


# -----------------------------------------------------------------------------
# Private offers — sell a course to one person at a price below the list
# -----------------------------------------------------------------------------

class OfferIn(BaseModel):
    email: EmailStr
    full_name: str = Field(default="", max_length=200)
    product_code: str = Field(min_length=1, max_length=64)
    price_cents: int = Field(ge=1, le=100_000_000)
    valid_days: int = Field(default=offers_svc.DEFAULT_VALID_DAYS, ge=1, le=offers_svc.MAX_VALID_DAYS)
    note: str = Field(default="", max_length=500)
    send_email: bool = True


@router.post("/offers")
def create_offer(
    body: OfferIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    """Make a private-price link for one buyer (and email it to them)."""
    product = db.get(Product, body.product_code)
    if product is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    try:
        offer = offers_svc.create(
            db, product=product, email=str(body.email), full_name=body.full_name,
            price_cents=body.price_cents, valid_days=body.valid_days, note=body.note,
            by=admin, send=body.send_email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return offers_svc.admin_out(db, offer, {product.code: product.title})


@router.get("/offers")
def list_offers(
    product_code: str = "", db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    q = select(CourseOffer).order_by(CourseOffer.id.desc()).limit(200)
    if product_code:
        q = q.where(CourseOffer.product_code == product_code)
    rows = db.execute(q).scalars().all()
    titles = {p.code: p.title for p in db.execute(select(Product)).scalars()}
    return {"offers": [offers_svc.admin_out(db, o, titles) for o in rows]}


@router.post("/offers/{offer_id}/revoke")
def revoke_offer(
    offer_id: int, db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    offer = db.get(CourseOffer, offer_id)
    if offer is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    try:
        offers_svc.revoke(db, offer)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return offers_svc.admin_out(db, offer)


@router.post("/offers/{offer_id}/resend")
def resend_offer(
    offer_id: int, db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    offer = db.get(CourseOffer, offer_id)
    if offer is None:
        raise HTTPException(status_code=404, detail="Offer not found.")
    if offers_svc.state(offer) != "open":
        raise HTTPException(status_code=409, detail="Only an open offer can be emailed again.")
    product = db.get(Product, offer.product_code)
    if product is None:
        raise HTTPException(status_code=404, detail="Course not found.")
    if not offers_svc.email_offer(db, offer, product):
        raise HTTPException(status_code=502, detail="The email could not be sent; copy the link instead.")
    return offers_svc.admin_out(db, offer)


@router.get("/owners")
def owners(_: str = Depends(require_admin)) -> dict:
    """Which addresses hold the everything-bypass, and how it is configured."""
    settings = get_settings()
    return {
        "owner_emails": settings.owner_emails_list,
        "admin_email": settings.ADMIN_EMAIL,
        "env_var": "OWNER_EMAILS",
        "note": (
            "Owner addresses skip every paywall, module lock and mastery gate, "
            "on the course platform and the quiz apps alike. Edit the "
            "OWNER_EMAILS environment variable to change the list."
        ),
    }


# -----------------------------------------------------------------------------
# Analytics
# -----------------------------------------------------------------------------

@router.get("/stats")
def stats(
    product_code: str = "",
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """Headline numbers plus per-module funnel — what the dashboard renders.

    The headline block lives in stats_queries.product_headline_stats so the
    per-course stats endpoint (routes/stats.py) reports identical numbers.
    """
    headline = product_headline_stats(db, product_code)

    modules_q = select(Module).order_by(Module.position)
    if product_code:
        modules_q = modules_q.where(Module.product_code == product_code)
    modules = db.execute(modules_q).scalars().all()

    funnel = []
    for module in modules:
        lessons = db.execute(
            select(Lesson).where(Lesson.module_id == module.id)
        ).scalars().all()
        lesson_ids = [l.id for l in lessons] or [0]

        started = db.execute(
            select(func.count(func.distinct(LessonProgress.learner_id))).where(
                LessonProgress.lesson_id.in_(lesson_ids)
            )
        ).scalar_one()
        attempts = db.execute(
            select(QuizAttempt).where(
                QuizAttempt.module_id == module.id,
                QuizAttempt.item_set == "formative",
            )
        ).scalars().all()
        passers = {a.learner_id for a in attempts if a.passed}
        scores = [a.score_pct for a in attempts]

        funnel.append(
            {
                "code": module.code,
                "title": module.title,
                "position": module.position,
                "learners_started": started,
                "quiz_attempts": len(attempts),
                "learners_passed": len(passers),
                "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
            }
        )

    return {**headline, "modules": funnel}


# -----------------------------------------------------------------------------
# Content management — create products/modules/lessons, load quiz banks,
# slide images and protected assets, all through the API so new course
# content never requires a code deploy (and never touches the public repo).
# -----------------------------------------------------------------------------

class ProductCreate(BaseModel):
    code: str = Field(min_length=3, max_length=64, pattern=r"^[a-z0-9-]+$")
    title: str
    subtitle: str = ""
    summary: str = ""
    price_cents: int = Field(default=0, ge=0)
    currency: str = "usd"
    total_hours: float = Field(default=0.0, ge=0)
    status: str = "draft"
    sequential_gate: bool = True


@router.post("/products")
def create_product(
    body: ProductCreate, db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    """Create a product, or update these fields on an existing code —
    idempotent so a content-load script can be re-run safely."""
    if body.status not in ("draft", "live"):
        raise HTTPException(status_code=400, detail="status must be draft or live.")
    product = db.get(Product, body.code)
    created = product is None
    if product is None:
        product = Product(code=body.code)
        db.add(product)
    for field in ("title", "subtitle", "summary", "price_cents", "currency",
                  "total_hours", "status", "sequential_gate"):
        setattr(product, field, getattr(body, field))
    db.commit()
    log.info("Admin %s product %s", "created" if created else "updated", body.code)
    return {"ok": True, "created": created, "code": product.code}


class ModuleUpsert(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    title: str
    summary: str = ""
    position: int = Field(default=0, ge=0)
    hours: float = Field(default=0.0, ge=0)
    objectives: list = []
    topics: list = []
    quiz_app_url: str = ""
    # Support modules (simulator, resource packs) sit outside the
    # sequential chain: always open when entitled, never a blocker.
    gate_exempt: bool = False


@router.post("/products/{code}/modules")
def upsert_module(
    code: str,
    body: ModuleUpsert,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    product = db.get(Product, code)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    module = db.execute(
        select(Module).where(Module.product_code == code, Module.code == body.code)
    ).scalar_one_or_none()
    created = module is None
    if module is None:
        module = Module(product_code=code, code=body.code)
        db.add(module)
    for field in ("title", "summary", "position", "hours", "objectives",
                  "topics", "quiz_app_url", "gate_exempt"):
        setattr(module, field, getattr(body, field))
    db.commit()
    db.refresh(module)
    return {"ok": True, "created": created, "module_id": module.id, "code": module.code}


class LessonUpsert(BaseModel):
    code: str = Field(min_length=2, max_length=64)
    title: str
    kind: str = "slides"
    position: int = Field(default=0, ge=0)
    duration_s: int = Field(default=0, ge=0)
    asset_path: str = ""
    body: str = ""
    is_preview: bool = False


@router.post("/modules/{module_id}/lessons")
def upsert_lesson(
    module_id: int,
    body: LessonUpsert,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    if body.kind not in ("video", "slides", "reading", "lab", "calculator", "quiz"):
        raise HTTPException(status_code=400, detail="Unknown lesson kind.")
    lesson = db.execute(
        select(Lesson).where(Lesson.module_id == module_id, Lesson.code == body.code)
    ).scalar_one_or_none()
    created = lesson is None
    if lesson is None:
        lesson = Lesson(module_id=module_id, code=body.code)
        db.add(lesson)
    for field in ("title", "kind", "position", "duration_s", "asset_path",
                  "body", "is_preview"):
        setattr(lesson, field, getattr(body, field))
    db.commit()
    db.refresh(lesson)
    return {"ok": True, "created": created, "lesson_id": lesson.id, "code": lesson.code}


class QuizItemIn(BaseModel):
    code: str
    item_set: str = "formative"
    kind: str = "mcq"
    stem: str
    options: list = []
    answer: dict = {}
    rubric: str = ""
    explanation: str = ""
    cognitive_level: str = ""
    outcome_id: str = ""
    position: int = 0


class QuizBankIn(BaseModel):
    items: list[QuizItemIn]
    # When true (default) the module's existing items in the same item_set(s)
    # are replaced wholesale — the safe way to re-run a content load.
    replace: bool = True


@router.get("/modules/{module_id}/quiz-items")
def read_quiz_items(
    module_id: int,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """The module's assessment bank with answers, rubrics and explanations —
    admin only; learners get the answer-free view from /api/academy/quiz.
    Re-post the result (edited) with replace=true to update a bank in place."""
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    rows = db.execute(
        select(QuizItem)
        .where(QuizItem.module_id == module_id)
        .order_by(QuizItem.item_set, QuizItem.position, QuizItem.id)
    ).scalars().all()
    fields = ("code", "item_set", "kind", "stem", "options", "answer", "rubric",
              "explanation", "cognitive_level", "outcome_id", "position")
    return {
        "module_id": module_id,
        "code": module.code,
        "objectives": list(module.objectives or []),
        "topics": list(module.topics or []),
        "items": [{f: getattr(r, f) for f in fields} for r in rows],
    }


@router.post("/modules/{module_id}/quiz-items")
def load_quiz_items(
    module_id: int,
    body: QuizBankIn,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    if not body.items:
        raise HTTPException(status_code=400, detail="No items supplied.")
    sets = {i.item_set for i in body.items}
    bad = sets - {"formative", "summative"}
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown item_set: {bad}.")
    for item in body.items:
        if item.kind == "mcq":
            keys = {o.get("key") for o in item.options if isinstance(o, dict)}
            if item.answer.get("key") not in keys:
                raise HTTPException(
                    status_code=400,
                    detail=f"Item {item.code}: answer key not among options.",
                )
    if body.replace:
        db.execute(
            delete(QuizItem).where(
                QuizItem.module_id == module_id, QuizItem.item_set.in_(sets)
            )
        )
    for item in body.items:
        db.add(QuizItem(module_id=module_id, **item.model_dump()))
    db.commit()
    n = db.execute(
        select(func.count(QuizItem.id)).where(QuizItem.module_id == module_id)
    ).scalar_one()
    log.info("Quiz bank loaded for module %s: %d items", module_id, n)
    return {"ok": True, "module_id": module_id, "items_total": n}


class SlideIn(BaseModel):
    number: int = Field(ge=1)
    title: str = ""
    section: str = ""
    text: str = ""
    appears_at_s: int = -1
    image_lg_b64: str = ""
    image_sm_b64: str = ""
    # AssetBlob key of a movie embedded on this slide (upload the bytes via
    # POST /assets first). Empty string clears/none.
    video_asset_key: str = ""


class SlideBatchIn(BaseModel):
    slides: list[SlideIn]
    # The new deck's slide count. When given (send it with the LAST batch),
    # slides numbered above it — leftovers of a longer previous deck — are
    # removed, so a re-upload really replaces the deck. Learner progress is
    # untouched: deck completion is recorded on the lesson, not the slides.
    total: int | None = Field(default=None, ge=1)


@router.get("/modules/{module_id}/slides")
def read_slides(
    module_id: int,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """The deck as text — number, title, section and the slide's words — so
    an assessment bank can be checked against what the slides actually say
    without pulling the .pptx. No pixels: the images stay behind the learner
    endpoint."""
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    rows = db.execute(
        select(Slide).where(Slide.module_id == module_id).order_by(Slide.number)
    ).scalars().all()
    return {
        "module_id": module_id,
        "code": module.code,
        "total": len(rows),
        "slides": [
            {
                "number": r.number,
                "title": r.title,
                "section": r.section,
                "text": r.text or "",
                "appears_at_s": r.appears_at_s,
                "has_video": bool(r.video_asset),
            }
            for r in rows
        ],
    }


@router.post("/modules/{module_id}/slides")
def load_slides(
    module_id: int,
    body: SlideBatchIn,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """Upsert slide rows and their pixels. Batched — send ~10 slides per call
    so a request stays comfortably inside body-size limits."""
    module = db.get(Module, module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    if not body.slides:
        raise HTTPException(status_code=400, detail="No slides supplied.")
    if len(body.slides) > 25:
        raise HTTPException(status_code=400, detail="Batch too large — send ≤25.")

    for s in body.slides:
        row = db.execute(
            select(Slide).where(Slide.module_id == module_id, Slide.number == s.number)
        ).scalar_one_or_none()
        if row is None:
            row = Slide(module_id=module_id, number=s.number)
            db.add(row)
        row.title = s.title
        row.section = s.section
        row.text = s.text
        row.appears_at_s = s.appears_at_s
        row.video_asset = s.video_asset_key
        for size, b64 in (("lg", s.image_lg_b64), ("sm", s.image_sm_b64)):
            if not b64:
                continue
            try:
                blob = base64.b64decode(b64, validate=True)
            except Exception:
                raise HTTPException(
                    status_code=400,
                    detail=f"Slide {s.number} {size}: invalid base64.",
                )
            img = db.execute(
                select(SlideImage).where(
                    SlideImage.module_id == module_id,
                    SlideImage.number == s.number,
                    SlideImage.size == size,
                )
            ).scalar_one_or_none()
            if img is None:
                img = SlideImage(module_id=module_id, number=s.number, size=size)
                db.add(img)
            img.data = blob
            img.content_type = "image/png"
            # The learner endpoint is the only reader of these paths.
            setattr(row, f"image_{size}",
                    f"/api/academy/slide-image/{module_id}/{s.number}/{size}")
    pruned = 0
    if body.total is not None:
        stale = db.execute(
            select(Slide).where(Slide.module_id == module_id, Slide.number > body.total)
        ).scalars().all()
        for row in stale:
            db.delete(row)
        pruned = len(stale)
        db.execute(
            delete(SlideImage).where(
                SlideImage.module_id == module_id, SlideImage.number > body.total
            )
        )
    db.commit()
    n = db.execute(
        select(func.count(Slide.id)).where(Slide.module_id == module_id)
    ).scalar_one()
    return {"ok": True, "module_id": module_id, "slides_total": n, "slides_pruned": pruned}


class AssetIn(BaseModel):
    key: str = Field(min_length=3, max_length=128, pattern=r"^[a-z0-9._-]+$")
    filename: str = ""
    content_type: str = "text/html"
    data_b64: str


@router.post("/assets")
def upload_asset(
    body: AssetIn, db: Session = Depends(get_db), who: str = Depends(require_admin_or_deployer)
) -> dict:
    """Store (or replace) a protected blob — the simulator, a lab, a handout.
    Lessons point at it with asset_path='blob:{key}'.

    The deployer (a verified GitHub Actions run of the simulator repository)
    may only write the simulator's own two keys."""
    if who == DEPLOYER and not deployer_may_write(body.key):
        raise HTTPException(status_code=403, detail="The deployer may not write this asset key.")
    try:
        blob = base64.b64decode(body.data_b64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 payload.")
    if len(blob) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Asset exceeds the 25MB cap.")
    row = db.execute(
        select(AssetBlob).where(AssetBlob.key == body.key)
    ).scalar_one_or_none()
    created = row is None
    if row is None:
        row = AssetBlob(key=body.key)
        db.add(row)
    row.filename = body.filename
    row.content_type = body.content_type
    row.data = blob
    db.commit()
    log.info("Asset %s %s (%d bytes) by %s", body.key,
             "created" if created else "replaced", len(blob), who)
    return {"ok": True, "created": created, "key": body.key, "bytes": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest()}


# -----------------------------------------------------------------------------
# Per-module (per-day / per-element) access control
# -----------------------------------------------------------------------------

class ModuleGrantIn(BaseModel):
    email: EmailStr
    module_id: int
    full_name: str = ""
    note: str = ""


@router.get("/products/{code}/access")
def access_matrix(
    code: str, db: Session = Depends(get_db), _: str = Depends(require_admin)
) -> dict:
    """Everything the access panel needs in one call: the product's modules,
    and every learner who holds either a product enrollment or at least one
    module grant, with their per-module state."""
    product = db.get(Product, code)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    modules = db.execute(
        select(Module).where(Module.product_code == code).order_by(Module.position)
    ).scalars().all()
    module_ids = [m.id for m in modules]

    enrollments = db.execute(
        select(Enrollment).where(
            Enrollment.product_code == code, Enrollment.status == "active"
        )
    ).scalars().all()
    grants = db.execute(
        select(ModuleGrant).where(
            ModuleGrant.module_id.in_(module_ids or [0]),
            ModuleGrant.status == "active",
        )
    ).scalars().all()

    learner_ids = {e.learner_id for e in enrollments} | {g.learner_id for g in grants}
    learners = {
        l.id: l
        for l in db.execute(
            select(Learner).where(Learner.id.in_(learner_ids or [0]))
        ).scalars().all()
    }
    grants_by_learner: dict[int, set[int]] = {}
    for g in grants:
        grants_by_learner.setdefault(g.learner_id, set()).add(g.module_id)
    enrolled_ids = {e.learner_id for e in enrollments}

    rows = []
    for lid in sorted(learner_ids):
        learner = learners.get(lid)
        if learner is None:
            continue
        rows.append(
            {
                "learner_id": lid,
                "email": learner.email,
                "full_name": learner.full_name,
                "is_owner": svc.is_owner(learner),
                "enrolled_all": lid in enrolled_ids,
                "module_ids": sorted(grants_by_learner.get(lid, set())),
            }
        )
    return {
        "product": {"code": product.code, "title": product.title,
                    "sequential_gate": product.sequential_gate},
        "modules": [
            {"id": m.id, "code": m.code, "title": m.title, "position": m.position}
            for m in modules
        ],
        "learners": rows,
    }


@router.post("/grant-module")
def grant_module(
    body: ModuleGrantIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    module = db.get(Module, body.module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    learner = svc.upsert_learner(db, str(body.email), body.full_name)
    svc.grant_module(db, learner, module, source="manual",
                     note=body.note or f"granted by admin")
    log.info("Admin %s granted module %s to %s", admin, module.code, learner.email)
    return {"ok": True, "email": learner.email, "module_id": module.id,
            "module_code": module.code}


@router.post("/revoke-module")
def revoke_module(
    body: ModuleGrantIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    module = db.get(Module, body.module_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    learner = db.execute(
        select(Learner).where(Learner.email == str(body.email).lower().strip())
    ).scalar_one_or_none()
    if learner is None:
        raise HTTPException(status_code=404, detail="Learner not found.")
    changed = svc.revoke_module(db, learner, module)
    log.info("Admin %s revoked module %s from %s (changed=%s)",
             admin, module.code, learner.email, changed)
    return {"ok": True, "changed": changed}


# -----------------------------------------------------------------------------
# Integrity — who has copies, and which copies have gone walkabout
# -----------------------------------------------------------------------------

class TraceIn(BaseModel):
    # A whole pasted file, a fragment of one, or just the id. Big enough for
    # the full stamped simulator; anything larger is trimmed client-side.
    content: str = Field(min_length=4, max_length=4_000_000)


def _delivery_out(db: Session, d: AssetDelivery) -> dict:
    learner = db.get(Learner, d.learner_id)
    return {
        "token": d.token,
        "learner_id": d.learner_id,
        "email": d.learner_email or (learner.email if learner else ""),
        "full_name": (learner.full_name if learner else ""),
        "product_code": d.product_code,
        "module_id": d.module_id,
        "lesson_id": d.lesson_id,
        "asset_key": d.asset_key,
        "served_at": d.served_at.isoformat() if d.served_at else None,
        "ip": d.ip,
        "user_agent": d.user_agent,
        "bytes_sent": d.bytes_sent,
        "ping_count": d.ping_count or 0,
        "worst_status": d.worst_status or "",
        # Run-lock state. `locked` is False only for copies served before the
        # lock existed (those still run anywhere; nothing can be done about
        # them but trace). `alive` is what the admin cares about: can this
        # copy still start right now?
        "locked": bool(d.key_b64),
        "revoked_at": d.revoked_at.isoformat() if d.revoked_at else None,
        "revoke_reason": d.revoke_reason or "",
        "key_fetches": d.key_fetches or 0,
        "key_denied": d.key_denied or 0,
        "last_key_at": d.last_key_at.isoformat() if d.last_key_at else None,
        "alive": _delivery_alive(d),
    }


def _delivery_alive(d: AssetDelivery) -> bool:
    if not d.key_b64 or d.revoked_at is not None:
        return False
    served = d.served_at
    if served is None:
        return False
    if served.tzinfo is None:
        served = served.replace(tzinfo=timezone.utc)
    ttl = timedelta(hours=get_settings().ASSET_COPY_TTL_HOURS)
    return datetime.now(timezone.utc) - served <= ttl


def _ping_out(p: AssetPing) -> dict:
    return {
        "id": p.id,
        "token": p.token,
        "status": p.status,
        "seen_at": p.seen_at.isoformat() if p.seen_at else None,
        "page_url": p.page_url,
        "origin": p.origin,
        "referrer": p.referrer,
        "ip": p.ip,
        "user_agent": p.user_agent,
        "screen": p.screen,
        "timezone": p.timezone,
        "session_email": p.session_email,
    }


@router.post("/integrity/trace")
def integrity_trace(
    body: TraceIn,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """"Somebody sent me this file — who leaked it?"

    Paste the file. Every copy carries a per-download id in four different
    places (an HTML comment, invisible characters inside the licence line, a
    data attribute, and the beacon script), so the id survives casual
    tampering; whichever carrier is intact answers the question.

    Returns the matching download(s): the account, the minute, the IP, the
    browser, and every time that copy has since been opened.
    """
    tokens = prov.extract_tokens(body.content)
    matches, unknown = [], []
    for token in tokens[:20]:
        delivery = db.execute(
            select(AssetDelivery).where(AssetDelivery.token == token)
        ).scalar_one_or_none()
        if delivery is None:
            unknown.append(token)
            continue
        pings = db.execute(
            select(AssetPing)
            .where(AssetPing.token == token)
            .order_by(AssetPing.seen_at.desc())
            .limit(50)
        ).scalars().all()
        sibling_count = db.execute(
            select(func.count(AssetDelivery.id))
            .where(AssetDelivery.learner_id == delivery.learner_id)
        ).scalar_one()
        matches.append({
            **_delivery_out(db, delivery),
            "pings": [_ping_out(p) for p in pings],
            "downloads_by_this_account": sibling_count,
        })

    return {
        "tokens_found": tokens,
        "matches": matches,
        "unknown_tokens": unknown,
        "verdict": (
            "traced" if matches
            else "no-id-found" if not tokens
            else "id-not-issued-by-us"
        ),
    }


def _sharing_rows(db: Session, product_code: str) -> tuple[list[dict], int]:
    """Account-sharing signals from the learner device registry.

    Complements the download-based watch list below: that one catches
    redistributed FILES, this one catches shared LOGINS — one purchased
    email quietly serving several people. Detect-and-alert only; the
    thresholds are deliberately simple enough to explain to the flagged
    customer ("your account was on two devices at the same time, five
    times this month").

    Returns (flagged rows worst-first, number of accounts tracked).
    """
    now = datetime.now(timezone.utc)
    d30 = now - timedelta(days=30)
    d7 = now - timedelta(days=7)

    # Scope: learners enrolled in this product (or every tracked learner
    # when no product filter is set).
    learner_ids: set[int] | None = None
    if product_code:
        learner_ids = {
            r[0]
            for r in db.execute(
                select(Enrollment.learner_id).where(
                    Enrollment.product_code == product_code,
                    Enrollment.status == "active",
                )
            ).all()
        }
        if not learner_ids:
            return [], 0

    dq = select(LearnerDevice)
    if learner_ids is not None:
        dq = dq.where(LearnerDevice.learner_id.in_(learner_ids))
    devices = db.execute(dq).scalars().all()
    if not devices:
        return [], 0

    per: dict[int, dict] = {}
    for dev in devices:
        row = per.setdefault(dev.learner_id, {
            "devices_total": 0, "devices_30d": 0, "ips_30d": set(),
            "last_seen": None, "devices": [],
        })
        row["devices_total"] += 1
        last_seen = dev.last_seen_at
        if last_seen is not None and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        if last_seen is not None and last_seen >= d30:
            row["devices_30d"] += 1
            if dev.ip:
                row["ips_30d"].add(dev.ip)
        if last_seen is not None and (
            row["last_seen"] is None or last_seen > row["last_seen"]
        ):
            row["last_seen"] = last_seen
        row["devices"].append({
            "user_agent": (dev.user_agent or "")[:120],
            "ip": dev.ip or "",
            "first_seen_at": dev.first_seen_at.isoformat() if dev.first_seen_at else None,
            "last_seen_at": dev.last_seen_at.isoformat() if dev.last_seen_at else None,
        })

    oq = select(LearnerOverlapEvent).where(LearnerOverlapEvent.at >= d30)
    if learner_ids is not None:
        oq = oq.where(LearnerOverlapEvent.learner_id.in_(learner_ids))
    for ev in db.execute(oq).scalars().all():
        row = per.get(ev.learner_id)
        if row is None:
            continue
        at = ev.at
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        row["overlap_30d"] = row.get("overlap_30d", 0) + 1
        if at is not None and at >= d7:
            row["overlap_7d"] = row.get("overlap_7d", 0) + 1
        if at is not None and (
            row.get("last_overlap") is None or at > row["last_overlap"]
        ):
            row["last_overlap"] = at

    emails = dict(
        db.execute(
            select(Learner.id, Learner.email).where(Learner.id.in_(list(per)))
        ).all()
    )

    rows = []
    for lid, r in per.items():
        overlap_30d = r.get("overlap_30d", 0)
        devices_30d = r["devices_30d"]
        ips_30d = len(r["ips_30d"])
        reasons = []
        if overlap_30d:
            reasons.append(
                f"active on 2 devices at the same time ×{overlap_30d} in 30 days"
            )
        if devices_30d >= 4:
            reasons.append(f"{devices_30d} devices in 30 days")
        if ips_30d >= 4:
            reasons.append(f"{ips_30d} IP addresses in 30 days")
        if not reasons:
            continue
        severity = (
            "high" if overlap_30d >= 3 or devices_30d >= 6 else "warn"
        )
        r["devices"].sort(key=lambda d: d["last_seen_at"] or "", reverse=True)
        rows.append({
            "learner_id": lid,
            "email": emails.get(lid, ""),
            "severity": severity,
            "reasons": reasons,
            "devices_30d": devices_30d,
            "devices_total": r["devices_total"],
            "distinct_ips_30d": ips_30d,
            "overlap_7d": r.get("overlap_7d", 0),
            "overlap_30d": overlap_30d,
            "last_overlap_at": r["last_overlap"].isoformat() if r.get("last_overlap") else None,
            "last_seen_at": r["last_seen"].isoformat() if r["last_seen"] else None,
            "devices": r["devices"][:8],
        })
    rows.sort(
        key=lambda x: (x["severity"] == "high", x["overlap_30d"], x["devices_30d"]),
        reverse=True,
    )
    return rows[:50], len(per)


@router.get("/integrity")
def integrity_report(
    product_code: str = "",
    days: int = 180,
    include_reviewed: bool = False,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """"Has anything leaked that I don't know about?"

    Three lists, worst first:

      alerts   — copies that called home from somewhere they should not be:
                 a hard drive or another website (`offsite`), a different
                 signed-in account (`other_account`), or an id we never
                 issued (`unknown_token`). These are the ones to act on.
      watch    — accounts whose behaviour is unusual: many downloads, or the
                 same account appearing from several IP addresses. Not proof
                 of anything; a prompt to look.
      recent   — the plain download log, newest first.
    """
    since = datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 3650)))

    dq = select(AssetDelivery).where(AssetDelivery.served_at >= since)
    if product_code:
        dq = dq.where(AssetDelivery.product_code == product_code)
    deliveries = db.execute(
        dq.order_by(AssetDelivery.served_at.desc()).limit(500)
    ).scalars().all()
    by_token = {d.token: d for d in deliveries}

    aq = (
        select(AssetPing)
        .where(AssetPing.seen_at >= since)
        .where(AssetPing.status.in_(list(prov.ALERT_STATUSES)))
    )
    if not include_reviewed:
        aq = aq.where(AssetPing.reviewed_at.is_(None))
    alerts = db.execute(
        aq.order_by(AssetPing.seen_at.desc()).limit(200)
    ).scalars().all()

    alert_rows = []
    for p in alerts:
        d = by_token.get(p.token) or db.execute(
            select(AssetDelivery).where(AssetDelivery.token == p.token)
        ).scalar_one_or_none()
        if product_code and d is not None and d.product_code != product_code:
            continue
        alert_rows.append({
            **_ping_out(p),
            "issued_to": d.learner_email if d else "",
            "issued_learner_id": d.learner_id if d else None,
            "issued_at": d.served_at.isoformat() if d and d.served_at else None,
            "issued_ip": d.ip if d else "",
            "asset_key": d.asset_key if d else "",
            "reviewed_at": p.reviewed_at.isoformat() if p.reviewed_at else None,
            "copy_alive": _delivery_alive(d) if d else False,
            "copy_revoked": bool(d and d.revoked_at),
        })

    # Behavioural watch list. Deliberately simple and explainable — an admin
    # has to be able to say why a name is on it.
    watch: dict[int, dict] = {}
    for d in deliveries:
        row = watch.setdefault(d.learner_id, {
            "learner_id": d.learner_id, "email": d.learner_email,
            "downloads": 0, "ips": set(), "user_agents": set(),
            "last_at": None, "alerts": 0,
        })
        row["downloads"] += 1
        if d.ip:
            row["ips"].add(d.ip)
        if d.user_agent:
            row["user_agents"].add(d.user_agent[:120])
        if d.worst_status in prov.ALERT_STATUSES:
            row["alerts"] += 1
        stamp = d.served_at.isoformat() if d.served_at else None
        if stamp and (row["last_at"] is None or stamp > row["last_at"]):
            row["last_at"] = stamp

    watch_rows = []
    for row in watch.values():
        ips, uas = len(row["ips"]), len(row["user_agents"])
        reasons = []
        if row["alerts"]:
            reasons.append(f"{row['alerts']} copy(ies) opened off-site")
        if ips >= 4:
            reasons.append(f"{ips} different IP addresses")
        if uas >= 4:
            reasons.append(f"{uas} different browsers/devices")
        if row["downloads"] >= 25:
            reasons.append(f"{row['downloads']} downloads")
        if not reasons:
            continue
        watch_rows.append({
            "learner_id": row["learner_id"], "email": row["email"],
            "downloads": row["downloads"], "distinct_ips": ips,
            "distinct_agents": uas, "alerts": row["alerts"],
            "last_at": row["last_at"], "reasons": reasons,
        })
    watch_rows.sort(key=lambda r: (r["alerts"], r["distinct_ips"],
                                   r["downloads"]), reverse=True)

    sharing_rows, sharing_tracked = _sharing_rows(db, product_code)

    return {
        "since": since.isoformat(),
        "product_code": product_code,
        "totals": {
            "downloads": len(deliveries),
            "accounts": len(watch),
            "alerts": len(alert_rows),
            "sharing_flagged": len(sharing_rows),
            "sharing_tracked": sharing_tracked,
        },
        "alerts": alert_rows,
        "watch": watch_rows[:50],
        "sharing": sharing_rows,
        "recent": [_delivery_out(db, d) for d in deliveries[:100]],
    }


class DismissIn(BaseModel):
    ping_ids: list[int] = Field(min_length=1, max_length=200)
    note: str = ""


@router.post("/integrity/dismiss")
def integrity_dismiss(
    body: DismissIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Mark alerts as looked at.

    The alert list is an inbox: an item you have investigated should stop
    shouting, or the list stops being read at all. Reviewing never deletes
    the ping — the evidence outlives the admin's attention, and
    `include_reviewed=true` brings the whole history back.
    """
    rows = db.execute(
        select(AssetPing).where(AssetPing.id.in_(body.ping_ids))
    ).scalars().all()
    stamp = datetime.now(timezone.utc)
    for row in rows:
        row.reviewed_at = stamp
        row.reviewed_note = (body.note or f"reviewed by {admin}")[:300]
    db.commit()
    return {"ok": True, "reviewed": len(rows)}


class WithdrawCopyIn(BaseModel):
    """Withdraw one copy (by id) or every copy an account holds."""
    token: str = ""
    learner_id: int | None = None
    reason: str = Field(default="", max_length=200)


@router.post("/integrity/revoke")
async def integrity_revoke(
    body: WithdrawCopyIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """The kill switch.

    A withdrawn copy is refused its key the next time it opens, wherever it
    is, and shows the person a licence notice instead of the simulator.
    Withdrawing every copy an account holds does not touch the account's
    access: the learner can launch a fresh copy from the course page a
    second later, and that copy is tracked like any other. Removing access
    is the Access tab's job; this is for a specific file that has gone
    somewhere it should not have.
    """
    if not body.token and body.learner_id is None:
        raise HTTPException(status_code=422, detail="Give a copy id or a learner id.")
    q = select(AssetDelivery).where(AssetDelivery.revoked_at.is_(None))
    if body.token:
        q = q.where(AssetDelivery.token == body.token.strip()[:32])
    else:
        q = q.where(AssetDelivery.learner_id == body.learner_id)
    rows = db.execute(q).scalars().all()
    stamp = datetime.now(timezone.utc)
    for row in rows:
        row.revoked_at = stamp
        row.revoke_reason = (body.reason or f"withdrawn by {admin}")[:200]
    db.commit()
    # A withdrawn copy may be running a simulator session right now: end it.
    from ..sim_runtime import host as sim_host
    ended = await sim_host.kill(
        copy_token=body.token.strip()[:32] if body.token else "",
        learner_id=None if body.token else body.learner_id,
    )
    log.info("Integrity: %s withdrew %d copy(ies) (%s), ended %d live session(s)",
             admin, len(rows), body.token or f"learner {body.learner_id}", ended)
    return {"ok": True, "revoked": len(rows), "sessions_ended": ended}


# -----------------------------------------------------------------------------
# Learner requests — completion marks / answer key (see app/learner_requests.py)
# -----------------------------------------------------------------------------

class DecisionIn(BaseModel):
    note: str = Field(default="", max_length=1000)


@router.get("/requests")
def list_learner_requests(
    status_filter: str = "",
    product_code: str = "",
    limit: int = 200,
    db: Session = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """Every course, newest first; pending ones carry the learner's standing
    (lessons, evaluations) and how they came to the course (live cohort or
    self-study) so the decision can be made from the list."""
    q = select(LearnerRequest)
    if status_filter:
        q = q.where(LearnerRequest.status == status_filter)
    if product_code:
        q = q.where(LearnerRequest.product_code == product_code)
    rows = db.execute(
        q.order_by(LearnerRequest.created_at.desc()).limit(max(1, min(limit, 1000)))
    ).scalars().all()
    pending = db.execute(
        select(func.count(LearnerRequest.id)).where(LearnerRequest.status == "pending")
    ).scalar_one()
    return {"requests": [lr.admin_out(db, r) for r in rows], "pending": pending}


def _request_or_404(db: Session, request_id: int) -> LearnerRequest:
    row = db.get(LearnerRequest, request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    return row


@router.post("/requests/{request_id}/approve")
def approve_learner_request(
    request_id: int,
    body: DecisionIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    row = _request_or_404(db, request_id)
    try:
        lr.approve(db, row, admin, body.note)
    except lr.RequestRefused as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return lr.admin_out(db, row)


@router.post("/requests/{request_id}/decline")
def decline_learner_request(
    request_id: int,
    body: DecisionIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    row = _request_or_404(db, request_id)
    try:
        lr.decline(db, row, admin, body.note)
    except lr.RequestRefused as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return lr.admin_out(db, row)
