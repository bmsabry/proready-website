"""Support desk routes — public intake, inbound email, and the admin panel.

Public (no auth):
  POST /api/support/contact                    — the website contact form
  POST /api/webhooks/resend-inbound            — Resend inbound email

Learner (learner session):
  POST /api/support/contact-portal             — signed-in "contact support"

Admin:
  GET   /api/admin/support/tickets             — inbox, filtered
  GET   /api/admin/support/stats               — counts for the badges, AI health
  POST  /api/admin/support/ai-check            — try the model now
  GET   /api/admin/support/tickets/{ref}       — one thread, full
  POST  /api/admin/support/tickets/{ref}/reply — send a reply
  POST  /api/admin/support/tickets/{ref}/note  — internal note (never emailed)
  POST  /api/admin/support/tickets/{ref}/draft — ask the AI for a draft
  POST  /api/admin/support/tickets/{ref}/free-call — a personal free-call link
                                                  to put in a reply
  PATCH /api/admin/support/tickets/{ref}       — status / category / priority
  POST  /api/admin/support/tickets/{ref}/retriage — re-run the classifier
  GET   /api/admin/support/settings            — knowledge text (+ the site's model, read-only)
  PUT   /api/admin/support/settings            — save the knowledge text

Triage runs in a FastAPI background task with its own session: an LLM call
plus an email send is several seconds, and a customer submitting a form
should not sit and watch that happen.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import case, desc, func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import consult, rate_limit
from .. import consult_invites as invites
from .. import support_service as svc
from ..config import get_settings
from ..db import SessionLocal, get_db
from ..deps import require_admin
from .delivery import verify_signature
from ..learner_auth import require_learner
from ..rate_limit import (
    SUPPORT_CONTACT_IP_LIMITER,
    SUPPORT_INBOUND_WEBHOOK_IP_LIMITER,
    enforce_window,
)
from ..models import (
    AISettings,
    Learner,
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
)

log = logging.getLogger(__name__)

public_router = APIRouter(prefix="/api", tags=["support"])
admin_router = APIRouter(
    prefix="/api/admin/support",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


# ---------------------------------------------------------------------------
# Background triage
# ---------------------------------------------------------------------------


def _triage_later(ticket_id: int) -> None:
    """Run triage on its own session, swallowing everything.

    A background task that raises is invisible — FastAPI logs it and moves
    on, and the ticket sits untouched forever. process_ticket already
    escalates on internal failure; this layer only guards against the
    session itself failing to open.
    """
    db = SessionLocal()
    try:
        svc.process_ticket(db, ticket_id)
    except Exception:
        log.exception("[support] background triage crashed for ticket id=%s", ticket_id)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _ticket_row(t: SupportTicket, *, unread_from_customer: bool = False) -> dict:
    now = datetime.now(timezone.utc)
    tray = svc.tray(t.status)
    since_customer = svc._aware(t.last_customer_message_at or t.created_at or now)
    last_activity = svc._aware(t.last_message_at or t.created_at or now)
    return {
        "tray": tray,
        # Still new or mid-triage long after it arrived: triage never finished.
        "stuck": t.status in ("new", "ai_handling")
        and now - since_customer > svc.TRIAGE_STUCK_AFTER,
        # Waiting on the customer long enough to nudge them, or close it.
        "follow_up": tray == "waiting" and now - last_activity > svc.FOLLOW_UP_AFTER,
        "ref": t.ref,
        "subject": t.subject,
        "submitter_email": t.submitter_email,
        "submitter_name": t.submitter_name or "",
        "category": t.category,
        "category_label": svc.CATEGORY_LABEL.get(t.category, t.category),
        "priority": t.priority,
        "status": t.status,
        "source": t.source,
        "is_spam": t.is_spam,
        "ai_attempt_count": t.ai_attempt_count,
        "summary": (t.ai_result or {}).get("summary", "") if t.ai_result else "",
        "created_at": _iso(t.created_at),
        "last_message_at": _iso(t.last_message_at or t.created_at),
        "last_customer_message_at": _iso(t.last_customer_message_at),
        "first_responded_at": _iso(t.first_responded_at),
        "resolved_at": _iso(t.resolved_at),
        "needs_reply": unread_from_customer,
    }


def _message_row(m: SupportTicketMessage) -> dict:
    return {
        "id": m.id,
        "sender_kind": m.sender_kind,
        "sender_name": m.sender_name or "",
        "body_text": m.body_text or "",
        "body_html": m.body_html or "",
        "direction": m.direction,
        "email_delivered": m.email_delivered,
        "created_at": _iso(m.created_at),
    }


def _event_row(e: SupportTicketEvent) -> dict:
    return {
        "id": e.id,
        "event_type": e.event_type,
        "actor": e.actor or "",
        "payload": e.payload or {},
        "created_at": _iso(e.created_at),
    }


def _get_ticket(db: Session, ref: str) -> SupportTicket:
    t = db.execute(
        select(SupportTicket).where(SupportTicket.ref == ref.strip().upper())
    ).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    return t


def _messages(db: Session, ticket_id: int) -> list[SupportTicketMessage]:
    return list(
        db.execute(
            select(SupportTicketMessage)
            .where(SupportTicketMessage.ticket_id == ticket_id)
            .order_by(SupportTicketMessage.created_at, SupportTicketMessage.id)
        )
        .scalars()
        .all()
    )


def _awaiting_us(db: Session, ticket: SupportTicket) -> bool:
    """True when the newest message on the thread came from the customer."""
    last = db.execute(
        select(SupportTicketMessage)
        .where(SupportTicketMessage.ticket_id == ticket.id)
        .order_by(desc(SupportTicketMessage.created_at), desc(SupportTicketMessage.id))
        .limit(1)
    ).scalar_one_or_none()
    return bool(last is not None and last.sender_kind == "customer")


# ---------------------------------------------------------------------------
# Public intake
# ---------------------------------------------------------------------------


class ContactIn(BaseModel):
    name: str = Field(default="", max_length=200)
    email: EmailStr
    subject: str = Field(default="", max_length=300)
    message: str = Field(min_length=1, max_length=20_000)
    # Which form sent it. "team_training" (the Training page's team request
    # form) is always filed as a corporate training enquiry and escalated to
    # Bassam: a sales lead must reach a human, never an automated answer.
    kind: str = Field(default="", max_length=40)
    # Honeypot. A real browser leaves it blank; bots fill every field they
    # find. Filled means "accept and discard" — telling a bot it failed
    # just teaches it to try again.
    website: str = ""


class ContactOut(BaseModel):
    ok: bool = True
    ref: str
    message: str


def _create_ticket(
    db: Session,
    *,
    email: str,
    name: str,
    subject: str,
    message: str,
    source: str,
    meta: dict,
) -> SupportTicket:
    ticket = SupportTicket(
        ref=svc.new_ref(),
        submitter_email=email.lower().strip(),
        submitter_name=(name or "").strip()[:200],
        subject=(subject or "").strip()[:500] or "Support request",
        body=message.strip(),
        status="new",
        source=source,
        last_customer_message_at=datetime.now(timezone.utc),
        meta=meta,
    )
    db.add(ticket)
    db.flush()
    svc.add_message(
        db,
        ticket,
        sender_kind="customer",
        sender_name=(name or email)[:200],
        body_text=message.strip(),
        direction="form",
    )
    svc.emit_event(db, ticket, "created", payload={"source": source})
    db.commit()
    return ticket


def _request_meta(request: Request) -> dict:
    return {
        "ip": rate_limit.client_ip(request)[:64],
        "ua": request.headers.get("user-agent", "")[:400],
        "referer": request.headers.get("referer", "")[:400],
    }


@public_router.post("/support/contact", response_model=ContactOut, status_code=201)
def contact(
    payload: ContactIn,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> ContactOut:
    """The public website contact form. Creates a ticket and triages it."""
    enforce_window(
        SUPPORT_CONTACT_IP_LIMITER,
        rate_limit.client_ip(request),
        "Too many support requests in a short time. Please wait a few minutes and try again.",
    )
    if payload.website.strip():
        # Honeypot tripped. Look exactly like success.
        return ContactOut(ref="00000000", message="Thanks — your message has been sent.")

    meta = _request_meta(request)
    if payload.kind.strip() in svc.FORM_KINDS:
        meta["kind"] = payload.kind.strip()
    ticket = _create_ticket(
        db,
        email=str(payload.email),
        name=payload.name,
        subject=payload.subject,
        message=payload.message,
        source="contact_form",
        meta=meta,
    )
    background.add_task(_triage_later, ticket.id)
    log.info("[support] ticket %s created from contact form (%s)", ticket.ref, ticket.submitter_email)
    return ContactOut(
        ref=ticket.ref,
        message="Thanks — your message has reached us. We'll reply by email shortly.",
    )


class PortalContactIn(BaseModel):
    subject: str = Field(default="", max_length=300)
    message: str = Field(min_length=1, max_length=20_000)
    context: str = Field(default="", max_length=200)
    website: str = ""


@public_router.post("/support/contact-portal", response_model=ContactOut, status_code=201)
def contact_portal(
    payload: PortalContactIn,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    learner: Learner = Depends(require_learner),
) -> ContactOut:
    """Signed-in learner support form.

    Identity comes from the session, never the request body — a learner
    must not be able to open a ticket as somebody else and read the reply.
    """
    if payload.website.strip():
        return ContactOut(ref="00000000", message="Thanks — your message has been sent.")

    meta = _request_meta(request)
    meta["portal_context"] = payload.context.strip()
    meta["learner_id"] = learner.id

    ticket = _create_ticket(
        db,
        email=learner.email,
        name=learner.full_name or learner.email,
        subject=payload.subject,
        message=payload.message,
        source="portal",
        meta=meta,
    )
    background.add_task(_triage_later, ticket.id)
    return ContactOut(
        ref=ticket.ref,
        message="Thanks — your message has reached us. We'll reply by email shortly.",
    )


# ---------------------------------------------------------------------------
# Inbound email webhook
# ---------------------------------------------------------------------------


def _pick(data: dict, body: dict, *names: str) -> str:
    """First non-empty value across both payload shapes and several spellings.

    Resend has shipped this webhook flat ({"from": …}) and wrapped
    ({"data": {"from": …}}), and field names vary between the inbound and
    the standard email object. Reading defensively is cheaper than
    breaking every time the payload shape moves.
    """
    for src in (data, body):
        if not isinstance(src, dict):
            continue
        for n in names:
            v = src.get(n)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _fetch_received_email(email_id: str) -> Optional[dict]:
    """Pull the full inbound message from Resend's receiving API.

    Returns None on any failure — the caller stores what it has and the
    ticket still reaches the inbox. A dropped body is recoverable (the
    ref, sender and subject are all there); a dropped ticket is not.
    """
    if not isinstance(email_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", email_id):
        log.warning("[support] inbound body fetch skipped for invalid email_id %r", str(email_id)[:128])
        return None
    key = (get_settings().RESEND_API_KEY or "").strip()
    if not key:
        log.warning("[support] cannot fetch inbound body: RESEND_API_KEY is unset")
        return None
    encoded_id = urllib.parse.quote(email_id, safe="")
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                f"https://api.resend.com/emails/receiving/{encoded_id}",
                headers={"Authorization": f"Bearer {key}"},
            )
    except httpx.HTTPError as e:
        log.error("[support] inbound body fetch failed for %s: %s", email_id, e)
        return None
    if resp.status_code >= 300:
        log.error(
            "[support] inbound body fetch for %s returned %s: %s",
            email_id,
            resp.status_code,
            resp.text[:300],
        )
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _hdr_lookup(headers: dict, *names: str) -> str:
    """Case-insensitive header read across the shapes Resend has used."""
    for n in names:
        for key in (n, n.lower(), n.title(), n.upper()):
            v = headers.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _parse_from(raw: str, headers: dict) -> tuple[str, str]:
    """Split a From header into (email, display name)."""
    src = raw or ""
    if "<" in src and ">" in src:
        name = src.split("<", 1)[0].strip().strip('"')
        addr = src.split("<", 1)[1].split(">", 1)[0].strip()
        return addr.lower(), name
    addr = src.strip().lower()
    hdr = headers.get("from") or headers.get("From") or ""
    if hdr and "<" in hdr:
        return addr, hdr.split("<", 1)[0].strip().strip('"')
    return addr, ""


@public_router.post("/webhooks/resend-inbound", status_code=200)
async def resend_inbound(
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Receive an inbound email from Resend and thread it onto a ticket.

    Always returns 200, whatever happens. A non-2xx makes Resend retry the
    same message on a schedule, and a payload we can't parse will fail
    identically on every retry — so a bad message would be redelivered
    forever. Failures are logged and swallowed instead.

    Async only to read the request body; the handler is synchronous ORM
    work, so it runs in the threadpool rather than blocking the loop.
    """
    enforce_window(
        SUPPORT_INBOUND_WEBHOOK_IP_LIMITER,
        rate_limit.client_ip(request),
        "Too many inbound webhook requests in a short time.",
    )
    raw = await request.body()
    # Signed by Resend (Svix) exactly like the delivery-events webhook. Checked
    # once the signing secret is configured; until then the endpoint behaves as
    # before and says so in the log. A bad signature is the one case answered
    # with an error: it is not Resend, so there is nothing to make retry.
    secret = (get_settings().RESEND_INBOUND_WEBHOOK_SECRET or "").strip()
    if secret:
        if not verify_signature(
            secret,
            request.headers.get("svix-id", ""),
            request.headers.get("svix-timestamp", ""),
            raw,
            request.headers.get("svix-signature", ""),
        ):
            raise HTTPException(status_code=401, detail="Bad signature.")
    else:
        log.warning(
            "[support] inbound webhook accepted WITHOUT a signature check: "
            "set RESEND_INBOUND_WEBHOOK_SECRET"
        )
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        log.warning("[support] inbound webhook: body was not JSON")
        return {"ok": True}
    if not isinstance(body, dict):
        log.warning("[support] inbound webhook: body was %s, not an object", type(body).__name__)
        return {"ok": True}
    return await run_in_threadpool(_handle_inbound, body, background, db)


def _handle_inbound(body: dict, background: BackgroundTasks, db: Session) -> dict:
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    headers = data.get("headers") or body.get("headers") or {}
    if not isinstance(headers, dict):
        headers = {}
    # Some providers send headers as a list of {name, value} pairs.
    if isinstance(data.get("headers"), list):
        headers = {
            str(h.get("name", "")).lower(): str(h.get("value", ""))
            for h in data["headers"]
            if isinstance(h, dict)
        }

    from_email, from_name = _parse_from(_pick(data, body, "from"), headers)
    if not from_email:
        log.warning("[support] inbound webhook: no sender; keys=%s", list(body)[:12])
        return {"ok": True}

    # Who was this addressed to? Resend delivers every `email.received` in
    # the account to every endpoint subscribed to that event — there is no
    # per-domain filter — and this account also serves promechdirectory.com.
    # Without checking the recipient, each brand's desk would ingest the
    # other's customers. `received_for` is Resend's own "which of your
    # addresses caught this" field, so it is the most reliable signal.
    recipients: list[str] = []
    for key in ("received_for", "to", "cc", "bcc"):
        for src in (data, body):
            if not isinstance(src, dict):
                continue
            v = src.get(key)
            if isinstance(v, str) and v.strip():
                recipients.append(v)
            elif isinstance(v, list):
                recipients.extend(x for x in v if isinstance(x, str))
    if not recipients:
        hdr_to = _hdr_lookup(headers, "to", "delivered-to", "x-original-to")
        if hdr_to:
            recipients.append(hdr_to)

    subject = _pick(data, body, "subject") or "(no subject)"
    body_text = _pick(data, body, "text", "plain", "textBody", "text_body")
    body_html = _pick(data, body, "html", "htmlBody", "html_body")

    def _hdr(*names: str) -> str:
        for n in names:
            v = headers.get(n) or headers.get(n.lower()) or headers.get(n.title())
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    in_reply_to = _hdr("in-reply-to", "In-Reply-To") or _pick(
        data, body, "inReplyTo", "in_reply_to"
    )
    references = _hdr("references", "References") or _pick(data, body, "references")
    message_id = _hdr("message-id", "Message-ID") or _pick(
        data, body, "messageId", "message_id"
    )

    # Resend's email.received webhook carries metadata ONLY — no body, no
    # headers. The full message has to be fetched by id, or every inbound
    # reply lands as an empty message. (Older/other payload shapes do
    # include the body inline, hence the check rather than an
    # unconditional fetch.)
    email_id = _pick(data, body, "email_id", "id")
    if (not body_text and not body_html) and email_id:
        fetched = _fetch_received_email(email_id)
        if fetched:
            subject = fetched.get("subject") or subject
            body_text = fetched.get("text") or body_text
            body_html = fetched.get("html") or body_html
            for key in ("received_for", "to"):
                fv = fetched.get(key)
                if isinstance(fv, str) and fv.strip():
                    recipients.append(fv)
                elif isinstance(fv, list):
                    recipients.extend(x for x in fv if isinstance(x, str))
            fh = fetched.get("headers")
            if isinstance(fh, dict):
                lowered = {str(k).lower(): str(v) for k, v in fh.items()}
                in_reply_to = in_reply_to or lowered.get("in-reply-to", "")
                references = references or lowered.get("references", "")
                message_id = message_id or lowered.get("message-id", "")

    if not body_text and not body_html:
        log.warning(
            "[support] inbound from %s had no body (subject=%r, email_id=%r) — "
            "stored empty; check RESEND_API_KEY and the receiving API",
            from_email,
            subject[:80],
            email_id,
        )

    try:
        ticket, needs_triage = svc.ingest_inbound(
            db,
            from_email=from_email,
            from_name=from_name,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
            message_id=message_id,
            to=recipients,
        )
        db.commit()
    except Exception:
        log.exception("[support] inbound ingest failed for %s", from_email)
        db.rollback()
        return {"ok": True}

    if ticket is not None and needs_triage:
        background.add_task(_triage_later, ticket.id)
    if ticket is not None:
        log.info(
            "[support] inbound from %s -> ticket %s (triage=%s)",
            from_email,
            ticket.ref,
            needs_triage,
        )
    return {"ok": True}


# ---------------------------------------------------------------------------
# Admin — inbox
# ---------------------------------------------------------------------------


@admin_router.get("/stats")
def support_stats(db: Session = Depends(get_db)) -> dict:
    """Counts for the sidebar badge and the inbox filter chips."""
    rows = db.execute(
        select(SupportTicket.status, func.count(SupportTicket.id)).group_by(
            SupportTicket.status
        )
    ).all()
    by_status = {str(s): int(n) for s, n in rows}

    cat_rows = db.execute(
        select(SupportTicket.category, func.count(SupportTicket.id))
        .where(SupportTicket.status.notin_(["archived", "spam"]))
        .group_by(SupportTicket.category)
    ).all()

    now = datetime.now(timezone.utc)
    activity = func.coalesce(SupportTicket.last_message_at, SupportTicket.created_at)
    follow_up = db.execute(
        select(func.count(SupportTicket.id)).where(
            SupportTicket.status.in_(svc.WAITING_STATUSES),
            activity < now - svc.FOLLOW_UP_AFTER,
        )
    ).scalar() or 0
    ai_answered = db.execute(
        select(func.count(SupportTicket.id)).where(
            SupportTicket.status == "auto_resolved",
            activity >= now - svc.AI_ANSWERED_WINDOW,
        )
    ).scalar() or 0

    open_statuses = ["new", "ai_handling", "escalated", "awaiting_customer"]
    needs_you = sum(by_status.get(s, 0) for s in svc.NEEDS_YOU_STATUSES)
    return {
        "by_status": by_status,
        "by_category": {str(c): int(n) for c, n in cat_rows},
        "open": sum(by_status.get(s, 0) for s in open_statuses),
        # The number that actually matters, and the sidebar badge: tickets
        # where it is Bassam's move.
        "needs_you": needs_you,
        "needs_human": needs_you,
        "waiting": sum(by_status.get(s, 0) for s in svc.WAITING_STATUSES),
        "follow_up": int(follow_up),
        "ai_answered_recent": int(ai_answered),
        "total": sum(by_status.values()),
        "ai": svc.ai_health(db),
    }


@admin_router.post("/ai-check")
def ai_check(db: Session = Depends(get_db)) -> dict:
    """Try the model now — after topping up credit or changing the key."""
    result = svc.check_ai(db)
    return {**result, "ai": svc.ai_health(db)}


@admin_router.get("/tickets")
def list_tickets(
    status_filter: str = "",
    category: str = "",
    q: str = "",
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
) -> dict:
    """Inbox listing.

    `inbox` is the admin page's default: whose move is it? Everything that
    needs Bassam, then what is waiting on the customer, then what the
    assistant answered in the last two weeks — each tray newest first, so
    a message that just arrived is at the top rather than under a stale
    P1 from last month. `needs_you` and `waiting` are those trays alone.

    With no status filter, archived and spam are hidden — an inbox that
    shows everything ever received is not an inbox.
    """
    limit = max(1, min(limit, 500))
    stmt = select(SupportTicket)
    activity = func.coalesce(SupportTicket.last_message_at, SupportTicket.created_at)

    if status_filter == "inbox":
        stmt = stmt.where(
            SupportTicket.status.in_(svc.NEEDS_YOU_STATUSES + svc.WAITING_STATUSES)
            | (
                (SupportTicket.status == "auto_resolved")
                & (activity >= datetime.now(timezone.utc) - svc.AI_ANSWERED_WINDOW)
            )
        )
    elif status_filter == "needs_you":
        stmt = stmt.where(SupportTicket.status.in_(svc.NEEDS_YOU_STATUSES))
    elif status_filter == "waiting":
        stmt = stmt.where(SupportTicket.status.in_(svc.WAITING_STATUSES))
    elif status_filter == "open":
        stmt = stmt.where(
            SupportTicket.status.in_(["new", "ai_handling", "escalated", "awaiting_customer"])
        )
    elif status_filter:
        stmt = stmt.where(SupportTicket.status == status_filter)
    else:
        stmt = stmt.where(SupportTicket.status.notin_(["archived", "spam"]))

    if category:
        stmt = stmt.where(SupportTicket.category == category)

    if q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            func.lower(SupportTicket.subject).like(like)
            | func.lower(SupportTicket.submitter_email).like(like)
            | func.lower(SupportTicket.submitter_name).like(like)
            | (SupportTicket.ref == q.strip().upper())
        )

    total = db.execute(
        select(func.count()).select_from(stmt.subquery())
    ).scalar() or 0

    tray_rank = case(
        (SupportTicket.status.in_(svc.NEEDS_YOU_STATUSES), 0),
        (SupportTicket.status.in_(svc.WAITING_STATUSES), 1),
        (SupportTicket.status == "auto_resolved", 2),
        else_=3,
    )
    rows = (
        db.execute(
            stmt.order_by(tray_rank, desc(activity), desc(SupportTicket.id))
            .offset(max(0, offset))
            .limit(limit)
        )
        .scalars()
        .all()
    )

    # One query for "who spoke last" across the whole page, rather than one
    # per ticket — the inbox is the most-hit admin view there is.
    ids = [t.id for t in rows]
    awaiting: set[int] = set()
    if ids:
        newest = (
            select(
                SupportTicketMessage.ticket_id.label("tid"),
                func.max(SupportTicketMessage.id).label("mid"),
            )
            .where(SupportTicketMessage.ticket_id.in_(ids))
            .group_by(SupportTicketMessage.ticket_id)
            .subquery()
        )
        for tid, kind in db.execute(
            select(SupportTicketMessage.ticket_id, SupportTicketMessage.sender_kind).join(
                newest, SupportTicketMessage.id == newest.c.mid
            )
        ).all():
            if kind == "customer":
                awaiting.add(int(tid))

    return {
        "total": total,
        "items": [_ticket_row(t, unread_from_customer=t.id in awaiting) for t in rows],
    }


@admin_router.get("/tickets/{ref}")
def get_ticket(ref: str, db: Session = Depends(get_db)) -> dict:
    """One ticket: the thread, the audit trail, and who the customer is."""
    t = _get_ticket(db, ref)
    return {
        "ticket": _ticket_row(t, unread_from_customer=_awaiting_us(db, t)),
        "ai_result": t.ai_result or {},
        "meta": t.meta or {},
        "messages": [_message_row(m) for m in _messages(db, t.id)],
        "events": [
            _event_row(e)
            for e in db.execute(
                select(SupportTicketEvent)
                .where(SupportTicketEvent.ticket_id == t.id)
                .order_by(SupportTicketEvent.created_at, SupportTicketEvent.id)
            )
            .scalars()
            .all()
        ],
        "customer": svc.customer_context(db, t.submitter_email),
        # Personal free-call links made on this conversation, and the call
        # lengths a new one may have.
        "free_calls": invites.for_ticket(db, t.id),
        "free_call_minutes": invites.allowed_minutes(db),
    }


# ---------------------------------------------------------------------------
# Admin — actions
# ---------------------------------------------------------------------------


class ReplyIn(BaseModel):
    body_html: str = Field(min_length=1, max_length=100_000)
    # What the ticket becomes after sending. 'resolved' closes it;
    # 'awaiting_customer' keeps it open pending their answer.
    set_status: str = Field(default="awaiting_customer")


@admin_router.post("/tickets/{ref}/reply")
def reply(
    ref: str,
    payload: ReplyIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Send an admin reply on the thread. A free-call link in it gets its
    footnote here, and starts to work once the email has gone out."""
    t = _get_ticket(db, ref)
    now = invites.utcnow()
    try:
        body_html, free_calls = invites.prepare_reply(db, t, payload.body_html, now)
    except invites.InviteRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    delivered, mid = svc.send_ticket_email(db, t, body_html=body_html)
    if delivered:
        invites.mark_sent(db, free_calls, now)

    svc.add_message(
        db,
        t,
        sender_kind="admin",
        sender_name="Bassam Sabry",
        body_html=body_html,
        body_text=svc._html_to_text(body_html),
        direction="outbound",
        email_message_id=mid,
        email_delivered=delivered,
    )
    if not t.first_responded_at:
        t.first_responded_at = datetime.now(timezone.utc)

    new_status = payload.set_status if payload.set_status in svc.STATUSES else "awaiting_customer"
    # A reply that Resend refused has not reached anyone. Marking the
    # ticket resolved on the strength of a send that failed is how a
    # customer ends up ignored with the ticket closed.
    if not delivered:
        new_status = "escalated"
    was, t.status = t.status, new_status
    if new_status == "resolved":
        t.resolved_at = datetime.now(timezone.utc)

    svc.emit_event(
        db,
        t,
        "admin_reply",
        actor=admin,
        payload={
            "delivered": delivered, "from": was, "to": new_status,
            **({"free_calls": [inv.code for inv, _ in free_calls]} if free_calls else {}),
        },
    )
    db.commit()
    return {
        "ok": True,
        "delivered": delivered,
        "status": t.status,
        "warning": "" if delivered else
        "The email could not be sent (Resend rejected it or the API key is unset). "
        "The message is saved on the thread and the ticket was left open.",
    }


class FreeCallIn(BaseModel):
    minutes: int = Field(default=30, ge=1, le=1440)


@admin_router.post("/tickets/{ref}/free-call")
def make_free_call_link(
    ref: str,
    payload: FreeCallIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """A personal link for this conversation's customer to book one free
    call. It does nothing until a reply carrying it is sent; from then it
    works for a week (consult_invites.py)."""
    t = _get_ticket(db, ref)
    if not (t.submitter_email or "").strip():
        raise HTTPException(status_code=422, detail="This conversation has no email address to send a link to.")
    try:
        invite = invites.create(db, t, payload.minutes, actor=admin)
    except consult.InvalidInput as exc:
        raise HTTPException(status_code=422, detail=exc.message) from exc
    svc.emit_event(db, t, "free_call_link", actor=admin,
                   payload={"code": invite.code, "minutes": invite.minutes})
    db.commit()
    url = invites.url_for(invite)
    return {
        "code": invite.code,
        "url": url,
        "minutes": invite.minutes,
        "text": f"Book your free {invite.minutes}-minute call here: {url}",
        "footnote_preview": invites.footnote_preview(db, invite),
    }


class NoteIn(BaseModel):
    body: str = Field(min_length=1, max_length=20_000)


@admin_router.post("/tickets/{ref}/note")
def add_note(
    ref: str,
    payload: NoteIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Attach an internal note. Never emailed, never shown to the AI."""
    t = _get_ticket(db, ref)
    svc.add_message(
        db,
        t,
        sender_kind="note",
        sender_name=admin,
        body_text=payload.body,
        direction="internal",
    )
    svc.emit_event(db, t, "note", actor=admin, payload={})
    db.commit()
    return {"ok": True}


class DraftIn(BaseModel):
    instruction: str = Field(default="", max_length=4000)


@admin_router.post("/tickets/{ref}/draft")
def draft(
    ref: str,
    payload: DraftIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Ask the AI for a reply draft. Never sends — the editor gets it."""
    t = _get_ticket(db, ref)
    result = svc.draft_reply(db, t, payload.instruction)
    db.commit()
    if not result.get("ok"):
        raise HTTPException(status_code=412, detail=result.get("error", "Draft failed."))
    return result


class PatchIn(BaseModel):
    status: Optional[str] = None
    category: Optional[str] = None
    priority: Optional[int] = None


@admin_router.patch("/tickets/{ref}")
def patch_ticket(
    ref: str,
    payload: PatchIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Override what the classifier decided, or move the ticket's status."""
    t = _get_ticket(db, ref)
    changes: dict[str, Any] = {}

    if payload.category is not None:
        if payload.category not in svc.CATEGORIES:
            raise HTTPException(status_code=400, detail=f"Unknown category '{payload.category}'.")
        changes["category"] = {"from": t.category, "to": payload.category}
        t.category = payload.category
        # Priority follows category unless the same request overrides it.
        if payload.priority is None:
            t.priority = svc.CATEGORY_PRIORITY[payload.category]

    if payload.priority is not None:
        if not 1 <= payload.priority <= 9:
            raise HTTPException(status_code=400, detail="Priority must be 1–9.")
        changes["priority"] = {"from": t.priority, "to": payload.priority}
        t.priority = payload.priority

    if payload.status is not None:
        if payload.status not in svc.STATUSES:
            raise HTTPException(status_code=400, detail=f"Unknown status '{payload.status}'.")
        changes["status"] = {"from": t.status, "to": payload.status}
        t.status = payload.status
        if payload.status == "resolved" and not t.resolved_at:
            t.resolved_at = datetime.now(timezone.utc)
        if payload.status == "spam":
            t.is_spam = True
        elif t.is_spam and payload.status != "archived":
            # Pulling a ticket out of spam clears the flag; otherwise it
            # would keep reading as spam everywhere else in the UI.
            t.is_spam = False

    if changes:
        svc.emit_event(db, t, "status_change", actor=admin, payload=changes)
    db.commit()
    return {"ok": True, "ticket": _ticket_row(t)}


@admin_router.post("/tickets/{ref}/retriage")
def retriage(
    ref: str,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Re-run the classifier — after editing the knowledge base, say.

    Resets the attempt counter so the AI is allowed to answer again; the
    admin asking for this is an explicit override of the exhaustion rule.
    """
    t = _get_ticket(db, ref)
    t.ai_attempt_count = 0
    svc.emit_event(db, t, "status_change", actor=admin, payload={"retriage": True})
    db.commit()
    background.add_task(_triage_later, t.id)
    return {"ok": True}


class BulkIn(BaseModel):
    refs: list[str] = Field(min_length=1, max_length=500)
    action: str  # 'archive' | 'resolve' | 'spam'


@admin_router.post("/tickets/bulk")
def bulk(
    payload: BulkIn,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
) -> dict:
    """Archive / resolve / spam several tickets at once.

    Explicitly enumerated refs only — no "apply to everything matching the
    current filter", which is the shape that turns a mis-click into a
    wiped inbox.
    """
    if payload.action not in ("archive", "resolve", "spam"):
        raise HTTPException(status_code=400, detail="action must be archive, resolve or spam.")
    target = {"archive": "archived", "resolve": "resolved", "spam": "spam"}[payload.action]

    refs = [r.strip().upper() for r in payload.refs if r.strip()]
    rows = (
        db.execute(select(SupportTicket).where(SupportTicket.ref.in_(refs)))
        .scalars()
        .all()
    )
    for t in rows:
        was = t.status
        t.status = target
        if target == "resolved" and not t.resolved_at:
            t.resolved_at = datetime.now(timezone.utc)
        if target == "spam":
            t.is_spam = True
        svc.emit_event(
            db, t, "status_change", actor=admin, payload={"from": was, "to": target, "bulk": True}
        )
    db.commit()
    return {"ok": True, "updated": len(rows)}


# ---------------------------------------------------------------------------
# Admin — support AI settings
# ---------------------------------------------------------------------------


class SupportSettingsIn(BaseModel):
    """Save payload: the knowledge text only. The model, URL and key are the
    website's one AI connection, set in Admin → AI Settings."""

    kb_text: str = Field(default="", max_length=60_000)


def _support_settings_row(db: Session) -> AISettings:
    row = db.execute(
        select(AISettings).where(AISettings.scope == "support").limit(1)
    ).scalar_one_or_none()
    if row is None:
        row = AISettings(scope="support")
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _settings_out(db: Session, row: AISettings) -> dict:
    active = svc.get_support_settings(db)
    return {
        "kb_text": row.kb_text or "",
        # The site-wide connection support runs on, shown read-only here.
        "llm_available": active is not None,
        "model_name": active.model_name if active is not None else "",
        "provider": svc._provider(active.api_url) if active is not None else "",
        "categories": [
            {
                "key": k,
                "label": svc.CATEGORY_LABEL[k],
                "priority": svc.CATEGORY_PRIORITY[k],
                "auto": k not in svc.ESCALATE_ALWAYS,
                "description": v,
            }
            for k, v in svc.CATEGORIES.items()
        ],
    }


@admin_router.get("/settings")
def get_support_settings(db: Session = Depends(get_db)) -> dict:
    return _settings_out(db, _support_settings_row(db))


@admin_router.put("/settings")
def put_support_settings(
    payload: SupportSettingsIn, db: Session = Depends(get_db)
) -> dict:
    row = _support_settings_row(db)
    row.kb_text = payload.kb_text
    db.commit()
    db.refresh(row)
    return _settings_out(db, row)
