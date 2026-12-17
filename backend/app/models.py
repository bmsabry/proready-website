"""Database models.

Tables:
  courses        — one row per cohort/course offering
  registrations  — one row per registration attempt, linked to a course by `course_code`

Registration status transitions:
  pending -> paid      (admin marks paid after invoice clears)
  pending -> cancelled (admin releases a stale lead)

Only `paid` rows count toward a course's seat cap.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class Course(Base):
    __tablename__ = "courses"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)

    # URL-friendly identifier used in registrations.course_code and public API.
    code: Mapped[str] = mapped_column(String(128), unique=True, index=True)

    title: Mapped[str] = mapped_column(String(200))
    start_date: Mapped[date] = mapped_column(Date)
    total_seats: Mapped[int] = mapped_column(Integer, default=15)

    # Online seat price in minor units (cents). 0 means "no online payment"
    # — the cohort stays on the manual invoice flow (register → admin
    # invoices by hand → admin marks paid).
    price_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="usd")

    # ISO date strings, ordered Day 1 -> Day N. Number of days = len(day_dates).
    # Stored as JSON for portability (Postgres uses native json, SQLite text).
    day_dates: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Optional link to the academy Product (academy_products.code) that
    # carries this course's recorded, on-demand counterpart. Powers the
    # 'recorded' notify audience and the live-vs-recorded stats split.
    # Plain string, not a real FK, for the same reason as
    # Registration.course_code — courses and products can be renamed or
    # replaced without cascading migrations.
    recorded_product_code: Mapped[str | None] = mapped_column(
        String(64), default=None
    )

    # Session start time in UTC, "HH:MM", and how long a session runs.
    # Empty means "not set" — and the assistant is required to say so rather
    # than invent a time, which is exactly what it did before this existed.
    session_time_utc: Mapped[str] = mapped_column(String(5), default="")
    session_duration_minutes: Mapped[int] = mapped_column(Integer, default=0)
    # The start as set on the instructor's own clock ("HH:MM" in
    # session_timezone). This is the source of truth: each session date's UTC
    # instant is derived from it with that date's DST rules (local_times.
    # session_start_utc), so a US clock change never moves his start and every
    # other country follows its own rules. session_time_utc above is kept as
    # the Day 1 mirror for older readers.
    session_time_local: Mapped[str] = mapped_column(String(5), default="")
    session_timezone: Mapped[str] = mapped_column(String(64), default="America/New_York")

    # Joining instructions for the live sessions, exactly as the admin pasted
    # them (video link, dial-in number, PIN). Admin-only: it is never part of
    # the public CourseOut. Empty means "no meeting set", and the session
    # reminder job sends nothing for the course until it is filled in.
    meeting_info: Mapped[str] = mapped_column(Text, default="")

    # 'open' | 'closed' — 'closed' rejects new registrations.
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Registration(Base):
    __tablename__ = "registrations"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)

    # Foreign-key-by-string to Course.code. String chosen over a real FK so
    # admins can rename/replace courses without cascading migrations.
    course_code: Mapped[str] = mapped_column(String(128), index=True)

    # Applicant fields mirror the frontend form.
    full_name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320), index=True)
    job_title: Mapped[str] = mapped_column(String(200))
    company: Mapped[str] = mapped_column(String(200))
    years_experience: Mapped[str] = mapped_column(String(16))
    location: Mapped[str] = mapped_column(String(200))
    # Optional WhatsApp/phone — the way to reach a registrant whose
    # confirmation email bounced. Empty when not given.
    phone: Mapped[str] = mapped_column(String(40), default="")

    # 'pending' | 'paid' | 'cancelled'
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)

    # Online-payment audit trail. Empty provider means the row was paid by
    # manual invoice (or is not paid yet) — the pre-payments behavior.
    # 'paypal' | 'stripe' | ''
    payment_provider: Mapped[str] = mapped_column(String(16), default="")
    # PayPal order id / Stripe Checkout Session id.
    payment_ref: Mapped[str] = mapped_column(String(128), default="")
    amount_cents: Mapped[int | None] = mapped_column(Integer, default=None)

    # When the registrant replied confirming they will attend. Set by the
    # support desk when it recognises a confirmation reply, or by hand.
    # Null means "has not answered" — which is the list Bassam chases.
    attendance_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )

    # When a moderator recorded that the registrant attended the full live
    # course. Distinct from attendance_confirmed_at (a pre-course "I will
    # attend" reply): this is presence, after the fact, and issuing it hands
    # the learner a Certificate of Attendance.
    attended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )

    # Free-text admin notes (optional, nullable).
    admin_notes: Mapped[str | None] = mapped_column(String(2000), default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


# Composite index: common "count paid rows for this course" query.
Index(
    "ix_registrations_course_status",
    Registration.course_code,
    Registration.status,
)


class CourseInterest(Base):
    """A public "notify me" signup for an upcoming course that does not
    exist yet as a Course row. No auth, no email on signup — just a named
    counter the admin can review and broadcast to once the course ships.

    course_slug is free-form (validated ^[a-z0-9-]{3,64}$ at the API edge)
    precisely so interest can be collected BEFORE anything else about the
    course is built.
    """

    __tablename__ = "course_interest"
    __table_args__ = (
        Index(
            "ix_course_interest_unique",
            "course_slug",
            "email",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    course_slug: Mapped[str] = mapped_column(String(64), index=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    full_name: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AISettings(Base):
    """LLM credentials + model preference for the admin AI assistant.

    Single-row table — there's only ever one config (the admin's). The API
    key is stored Fernet-encrypted using the AI_SETTINGS_KEY env var; the
    plaintext never touches the DB or the wire after entry.
    """

    __tablename__ = "ai_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Which consumer this row configures: 'assistant' = the admin chat,
    # 'support' = the support-desk classifier and auto-reply writer. Two
    # rows so triage can run on a cheap fast model while the assistant runs
    # on a stronger one. A missing 'support' row falls back to 'assistant',
    # so support works the moment the assistant is configured.
    scope: Mapped[str] = mapped_column(String(16), default="assistant", index=True)
    api_url: Mapped[str] = mapped_column(String(500), default="")
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    model_name: Mapped[str] = mapped_column(String(200), default="")
    # Support scope only: admin-authored facts the auto-replier is allowed to
    # state (refund window, prerequisites, what a seat includes…). The model
    # is told to answer from this and from live DB state, and to escalate
    # rather than invent when the answer isn't in either.
    kb_text: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AIAudit(Base):
    """One row per tool call (or attempted tool call) made by the AI agent.

    Captures enough to reconstruct what the agent did, when, with what
    parameters, and whether it succeeded — so a compromised admin chat
    can be reviewed and undone.
    """

    __tablename__ = "ai_audit"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # 'tool' for an executed tool call; 'chat' for a plain assistant turn;
    # 'cap_hit' when the daily spend cap rejected a request.
    kind: Mapped[str] = mapped_column(String(32), index=True, default="tool")
    tool_name: Mapped[str] = mapped_column(String(64), default="")
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    summary: Mapped[str] = mapped_column(String(500), default="")
    error: Mapped[str | None] = mapped_column(String(2000), default=None)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd_micro: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(200), default="")


class AIPendingAction(Base):
    """A tool call the agent wants to take but that requires admin sign-off.

    Created when the agent emits a 'high-stakes' tool call (any notify
    email send, or bulk mark-paid/cancel ≥ 3 rows). The admin clicks
    Approve in the chat UI; backend then re-validates the row, executes,
    and marks it consumed. Expires after 10 minutes.
    """

    __tablename__ = "ai_pending_actions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tool_name: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    summary: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class AIUsageDaily(Base):
    """Per-day rollup of token usage so the daily spend cap can be enforced.

    A single row per UTC date. Token counts come from the LLM provider's
    `usage` block. Cost is estimated using rates configured below in
    routes/ai.py — conservative defaults that overestimate slightly so we
    fail closed rather than fail rich.
    """

    __tablename__ = "ai_usage_daily"

    date: Mapped[date] = mapped_column(Date, primary_key=True)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd_micro: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ProductDownload(Base):
    """One row per download of a free product (e.g. Pro3DWorks).

    Logged by the Cloudflare Pages Function that serves the file: it sees the
    visitor's edge geo (country/region/city/timezone) and forwards it here.
    The API never stores IP addresses — geo granularity stops at city, which
    keeps the table safe to expose in aggregate on the public site.
    """

    __tablename__ = "product_downloads"
    __table_args__ = (
        Index("ix_product_downloads_product_ts", "product", "ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    country: Mapped[str] = mapped_column(String(8), default="")
    region: Mapped[str] = mapped_column(String(128), default="")
    city: Mapped[str] = mapped_column(String(128), default="")
    timezone: Mapped[str] = mapped_column(String(64), default="")
    colo: Mapped[str] = mapped_column(String(8), default="")
    referrer: Mapped[str] = mapped_column(Text, default="")
    user_agent: Mapped[str] = mapped_column(Text, default="")


# =============================================================================
# Academy — self-serve, on-demand course platform
# =============================================================================
# These tables are deliberately namespaced `academy_*` and kept independent of
# the cohort `courses`/`registrations` tables above. A cohort registration is a
# lead for a live class; an academy enrollment is a paid, permanent grant of
# access to recorded material. They never share rows.
#
# Access rule enforced everywhere: a learner may read a lesson's protected
# payload only if an Enrollment row exists with status='active' for that
# lesson's product AND (expires_at IS NULL OR expires_at > now).


class Learner(Base):
    """A person who bought (or was granted) access to an academy product.

    Separate from Registration on purpose: a learner is an identity that
    persists across purchases, whereas a registration is one lead for one
    cohort. Email is the natural key — lowercased on write so lookups are
    case-insensitive without a functional index.
    """

    __tablename__ = "academy_learners"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")

    # Optional bcrypt hash. Empty for anyone who only ever uses the magic
    # link; populated for learners migrated from the legacy quiz-app login,
    # whose bcrypt hashes port across verbatim. Both paths resolve to the
    # same Learner row, so one purchase unlocks both surfaces.
    password_hash: Mapped[str] = mapped_column(String(128), default="")

    # Grants the legacy /learning admin views. Not the academy admin — that
    # is still ADMIN_EMAIL + ADMIN_PASSWORD_HASH and entirely separate.
    is_staff: Mapped[bool] = mapped_column(Boolean, default=False)

    # 'active' | 'blocked'. Blocked learners keep their rows but fail auth.
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class LoginToken(Base):
    """A single-use magic-link token for passwordless learner sign-in.

    Only the SHA-256 hash of the token is stored, so a database leak does
    not hand out live sign-in links. Tokens are consumed on first use
    (`used_at` set) and expire via `expires_at` regardless.
    """

    __tablename__ = "academy_login_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # Where to land the learner after a successful exchange (relative path).
    next_path: Mapped[str] = mapped_column(String(300), default="/learn")


class LearnerDevice(Base):
    """One browser/device that has carried a learner's session.

    Learner sessions are stateless signed cookies, so without this table the
    server has no idea how many devices are using one account — exactly the
    blind spot account sharing hides in. A random `learner_device` cookie
    identifies the browser; every authenticated request refreshes the row's
    `last_seen_at` (throttled, see device_tracking.py). Detect-and-alert
    only: nothing here blocks anyone.
    """

    __tablename__ = "academy_learner_devices"
    __table_args__ = (
        Index(
            "ix_learner_device_unique",
            "learner_id",
            "device_id",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    # Random 32-hex id minted into the `learner_device` cookie.
    device_id: Mapped[str] = mapped_column(String(32), index=True)

    user_agent: Mapped[str] = mapped_column(String(400), default="")
    # Most recent IP seen from this device (client addr behind the proxy).
    ip: Mapped[str] = mapped_column(String(64), default="")

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # Throttled touches — a rough activity-volume proxy, not a request count.
    seen_count: Mapped[int] = mapped_column(Integer, default=0)


class LearnerOverlapEvent(Base):
    """Two different devices used one learner account at the same time.

    The strongest single account-sharing signal: one human is rarely on two
    devices in the same ten-minute window, a group always is. Recorded at
    most once per learner per dedup window so a long shared session doesn't
    flood the table. Append-only evidence for the admin Integrity tab.
    """

    __tablename__ = "academy_learner_overlap_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)

    device_a: Mapped[str] = mapped_column(String(32), default="")
    device_b: Mapped[str] = mapped_column(String(32), default="")
    ip_a: Mapped[str] = mapped_column(String(64), default="")
    ip_b: Mapped[str] = mapped_column(String(64), default="")

    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class LearnerVisit(Base):
    """One stretch of signed-in use from one browser.

    A learner session is a 30-day cookie, so "signed in" happens rarely; what
    the instructor wants to see is each time a trainee actually came back.
    A visit opens on the first authenticated request from a device after
    30 minutes of silence (or on any fresh sign-in) and is extended by
    every later request from that device (throttled with the device
    registry, see activity.py). The quiz apps sign in with a password and a
    bearer token; their visits carry device_id 'app'.
    """

    __tablename__ = "academy_learner_visits"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    device_id: Mapped[str] = mapped_column(String(32), default="", index=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(400), default="")
    # How the visit began: 'link' (email sign-in link), 'password' (quiz
    # app), or '' (the browser was still signed in).
    sign_in: Mapped[str] = mapped_column(String(16), default="")


class LearnerActivity(Base):
    """Something a learner did that no other table records.

    Lesson completions, evaluation attempts, simulator launches, certificates
    and integrity pings already have their own tables; the admin activity
    report reads those directly. This table holds the rest: sign-ins and
    failed passwords, which lesson or course page was opened, time spent on
    a lesson (one row per visit and lesson, `amount` = seconds), evaluation
    sets opened (for timing), simulator sessions and refusals.
    """

    __tablename__ = "academy_learner_activity"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    visit_id: Mapped[int | None] = mapped_column(Integer, index=True, default=None)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    product_code: Mapped[str] = mapped_column(String(64), default="")
    module_id: Mapped[int] = mapped_column(Integer, default=0)
    lesson_id: Mapped[int] = mapped_column(Integer, default=0)
    label: Mapped[str] = mapped_column(String(300), default="")
    amount: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    ip: Mapped[str] = mapped_column(String(64), default="")
    device_id: Mapped[str] = mapped_column(String(32), default="")


class IpLookup(Base):
    """Where an IP address is and what kind of network it belongs to.

    One row per address, filled from ipapi.is the first time the admin
    Student Activity page shows it (never on a learner's request). The
    network flags are None when the address was looked up without an API
    key, which returns location and provider only; such rows are looked up
    again once a key is configured.
    """

    __tablename__ = "ip_lookups"

    id: Mapped[int] = mapped_column(primary_key=True)
    ip: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    city: Mapped[str] = mapped_column(String(120), default="")
    region: Mapped[str] = mapped_column(String(120), default="")
    country: Mapped[str] = mapped_column(String(120), default="")
    country_code: Mapped[str] = mapped_column(String(4), default="")
    # Who operates the network: the provider's organisation, and the name of
    # the specific block (e.g. TELUS-FIBRE-KTMTBC01, which says fibre).
    provider: Mapped[str] = mapped_column(String(200), default="")
    netname: Mapped[str] = mapped_column(String(200), default="")
    asn: Mapped[int] = mapped_column(Integer, default=0)
    # isp | business | education | government | banking | hosting | ""
    company_type: Mapped[str] = mapped_column(String(24), default="")
    is_mobile: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    is_datacenter: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    is_vpn: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    is_proxy: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    is_tor: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    is_satellite: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # 'ipapi.is' (with key, flags filled) | 'ipapi.is-keyless'
    source: Mapped[str] = mapped_column(String(24), default="")
    looked_up_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Product(Base):
    """A sellable course. One row per thing a visitor can buy."""

    __tablename__ = "academy_products"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    subtitle: Mapped[str] = mapped_column(String(300), default="")
    summary: Mapped[str] = mapped_column(Text, default="")

    price_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="usd")
    # Optional: a pre-made Stripe Price. When empty we build price_data
    # inline at Checkout time from price_cents/currency.
    stripe_price_id: Mapped[str] = mapped_column(String(120), default="")

    total_hours: Mapped[float] = mapped_column(Float, default=0.0)

    # Sequential mastery gating. True (the on-demand default): module N
    # unlocks only after module N-1's formative gate is passed. False (live
    # cohort mode): every module a learner is entitled to is open at once —
    # access is decided by the admin's grants, not by quiz results. Daily
    # evaluations still exist and still feed the certificate; they just
    # don't lock the next day's material.
    sequential_gate: Mapped[bool] = mapped_column(Boolean, default=True)

    # 'draft' — visible to nobody but admin; 'live' — purchasable.
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)

    # --- Certification -------------------------------------------------
    # One sentence describing the programme, printed on both certificates.
    # Empty = derived from the product summary at issue time.
    certificate_descriptor: Mapped[str] = mapped_column(Text, default="")
    # The competency areas the instructor examines, printed on the
    # Certificate of Verified Competency. Empty = derived from module titles.
    certificate_competencies: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list
    )
    # The paid, instructor-examined tier. Off until the advanced exam bank
    # exists and the owner switches it on in the admin UI.
    advanced_cert_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    advanced_cert_price_cents: Mapped[int] = mapped_column(Integer, default=30000)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Order(Base):
    """One payment attempt for one product.

    The email is captured here as well as on Learner because an order can
    exist before we have ever seen the buyer — Stripe Checkout collects the
    address, and we only mint the Learner when the webhook confirms payment.
    """

    __tablename__ = "academy_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int | None] = mapped_column(Integer, index=True, default=None)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True, default="")

    # 'stripe' | 'paypal' | 'manual'
    provider: Mapped[str] = mapped_column(String(16), default="stripe")
    # 'course' — buys the enrollment; 'advanced_cert' — buys the examined
    # certification for a course the learner already holds. A refund of the
    # latter must never touch the enrollment.
    kind: Mapped[str] = mapped_column(String(16), default="course", index=True)
    # Stripe Checkout Session id — unique so webhook replays are idempotent.
    provider_ref: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    payment_ref: Mapped[str] = mapped_column(String(200), default="")

    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="usd")

    # 'pending' | 'paid' | 'refunded' | 'failed'
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class CourseOffer(Base):
    """A private price on one course for one buyer (2026-11-27).

    The instructor sets the price in the admin panel; the site makes a link
    only that buyer can pay through: Stripe Checkout opens with their email
    fixed and the offer price, and the paid session grants access like any
    other purchase. The link is single-use and lapses at `expires_at`.
    """

    __tablename__ = "academy_offers"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The secret in the link; unguessable (token_urlsafe(24)).
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    price_cents: Mapped[int] = mapped_column(Integer)
    # The course's regular price when the offer was made, for the "was" line.
    list_price_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="usd")
    # Shown to the buyer on the offer page and in the email.
    note: Mapped[str] = mapped_column(String(500), default="")
    # 'open' | 'paid' | 'revoked' ('expired' is worked out from expires_at)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    order_id: Mapped[int | None] = mapped_column(Integer, default=None)
    created_by: Mapped[str] = mapped_column(String(320), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class Enrollment(Base):
    """The access grant itself. This row is what gates every protected read.

    `expires_at IS NULL` means lifetime access, which is what a purchase
    buys. Time-boxed grants exist so comp/trial access can be handed out
    without a code change.
    """

    __tablename__ = "academy_enrollments"
    __table_args__ = (
        Index(
            "ix_academy_enrollment_unique",
            "learner_id",
            "product_code",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)

    # 'stripe' | 'manual' | 'invite' | 'comp'
    source: Mapped[str] = mapped_column(String(16), default="stripe")
    order_id: Mapped[int | None] = mapped_column(Integer, default=None)

    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # 'active' | 'revoked'
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    note: Mapped[str] = mapped_column(String(500), default="")

    # Delayed-notification (ACH) tracking. 'settled' — funds confirmed (cards
    # settle instantly); 'pending' — provisional access while the bank debit
    # clears; 'failed' — the debit bounced or the deadline lapsed unconfirmed.
    settlement_status: Mapped[str] = mapped_column(String(16), default="settled")
    # Drop-dead date for a 'pending' row; NULL once settled/failed.
    settlement_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class ModuleGrant(Base):
    """A per-module access grant — one training day, or one element (the
    simulator), for one learner.

    This is the fine-grained sibling of Enrollment. The access rule is a
    strict union: a learner may open a module when they hold EITHER an
    active product Enrollment (= "access to everything", which is what a
    purchase or a cohort mark-paid writes) OR an active ModuleGrant for
    that specific module. Revoking a module grant never touches a product
    enrollment, and vice versa — the admin UI surfaces both.

    Same soft-revoke convention as Enrollment: status flips between
    'active' and 'revoked'; re-granting reactivates the same row.
    """

    __tablename__ = "academy_module_grants"
    __table_args__ = (
        Index(
            "ix_academy_module_grant_unique",
            "learner_id",
            "module_id",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    module_id: Mapped[int] = mapped_column(Integer, index=True)

    # 'manual' (admin panel) | 'cohort' (registration flow) | 'comp'
    source: Mapped[str] = mapped_column(String(16), default="manual")
    # 'active' | 'revoked'
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    note: Mapped[str] = mapped_column(String(500), default="")

    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SlideImage(Base):
    """The rendered pixels for one slide, one size. Postgres is the asset
    store, deliberately: images live next to the entitlement they're gated
    by, survive redeploys (Render's disk doesn't), and never exist at a
    public URL. Served exclusively through the watermarking endpoint in
    routes/academy.py.
    """

    __tablename__ = "academy_slide_images"
    __table_args__ = (
        Index(
            "ix_academy_slide_image_unique",
            "module_id",
            "number",
            "size",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column(Integer, index=True)
    number: Mapped[int] = mapped_column(Integer, default=0)
    # 'lg' (viewer) | 'sm' (thumbnail strip)
    size: Mapped[str] = mapped_column(String(4), default="lg")
    content_type: Mapped[str] = mapped_column(String(64), default="image/png")
    data: Mapped[bytes] = mapped_column(LargeBinary)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AssetBlob(Base):
    """A protected file served only through the entitlement-checked asset
    endpoint — the mapping simulator today, any future lab or handout
    tomorrow. Stored in the DB for the same reasons as SlideImage; the
    public repo and the public site never carry these bytes.

    Lessons reference a blob as asset_path = 'blob:{key}'.
    """

    __tablename__ = "academy_asset_blobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    filename: Mapped[str] = mapped_column(String(300), default="")
    # 128: the Office MIME types alone run to 71 characters.
    content_type: Mapped[str] = mapped_column(String(128), default="text/html")
    data: Mapped[bytes] = mapped_column(LargeBinary)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TermsAcceptance(Base):
    """One click-wrap acceptance of the training terms by one learner.

    The row is the evidence: who accepted, which document version, and when.
    Written once per (learner, version) — re-accepting is a no-op. The
    course UI refuses to open protected material until the current version
    has a row here, which is what makes the liability notice enforceable
    rather than decorative.
    """

    __tablename__ = "academy_terms_acceptances"
    __table_args__ = (
        Index(
            "ix_academy_terms_unique", "learner_id", "doc_version", unique=True
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    doc_version: Mapped[str] = mapped_column(String(32))
    accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    user_agent: Mapped[str] = mapped_column(String(400), default="")


class Module(Base):
    """A top-level unit of a product — one GT session (GT-05, GT-06, ...)."""

    __tablename__ = "academy_modules"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    code: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(300))
    summary: Mapped[str] = mapped_column(Text, default="")
    position: Mapped[int] = mapped_column(Integer, default=0, index=True)
    hours: Mapped[float] = mapped_column(Float, default=0.0)

    # Marketing/curriculum detail, rendered on the sales page and in-app.
    objectives: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    topics: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # The standalone interactive quiz app for this session, if one exists.
    quiz_app_url: Mapped[str] = mapped_column(String(300), default="")

    # Exempt from sequential gating. A support module — the simulator, a
    # resource pack, a glossary — is a tool the learner reaches for while
    # working through the course, not a step in it. An exempt module opens
    # as soon as the learner is entitled to it, and never blocks a later
    # module. Without this, the simulator (ordered last) would demand every
    # day's quiz before it could be used in the class it belongs to.
    gate_exempt: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Lesson(Base):
    """A single playable/readable unit inside a module."""

    __tablename__ = "academy_lessons"

    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column(Integer, index=True)
    code: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(300))
    position: Mapped[int] = mapped_column(Integer, default=0, index=True)

    # 'video' | 'slides' | 'reading' | 'lab' | 'calculator' | 'quiz'
    kind: Mapped[str] = mapped_column(String(16), default="video", index=True)

    duration_s: Mapped[int] = mapped_column(Integer, default=0)

    # Cloudflare Stream UID. Empty until the upload pipeline fills it in,
    # which is why lessons can be seeded before any video exists.
    video_uid: Mapped[str] = mapped_column(String(64), default="")
    # Source filename on Bassam's library — the join key for the uploader.
    source_file: Mapped[str] = mapped_column(String(300), default="")
    # For labs/simulators/decks: a path served behind the entitlement check.
    asset_path: Mapped[str] = mapped_column(String(300), default="")
    body: Mapped[str] = mapped_column(Text, default="")

    # A preview lesson is readable by anyone — the free sample on the
    # sales page. Everything else requires an active enrollment.
    is_preview: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Chapter(Base):
    """A named, seekable span inside one continuous lecture recording.

    The source recordings arrive split into a dozen or more files, but those
    splits are an artefact of upload size limits — a boundary can land
    mid-sentence — so they are rejoined into one master per module and
    navigated by chapter instead. Chapter names come from the deck's own
    section structure ('Slip Factor', 'Disc Stress'), and the timestamps come
    from matching what is on screen to the slides, so they mark where a topic
    is genuinely taught rather than where a file happened to be cut.
    """

    __tablename__ = "academy_chapters"

    id: Mapped[int] = mapped_column(primary_key=True)
    lesson_id: Mapped[int] = mapped_column(Integer, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0, index=True)

    title: Mapped[str] = mapped_column(String(300))
    start_s: Mapped[int] = mapped_column(Integer, default=0)
    end_s: Mapped[int] = mapped_column(Integer, default=0)

    # Slide numbers covered, so the player can show the deck alongside.
    slides: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Slide(Base):
    """One rendered slide, and the moment it appears in the recording.

    Slides ship as images, never as the .pptx: the deck is the intellectual
    property the whole platform exists to protect, so it is served through a
    signed, watermarked endpoint and there is no file to hand around.

    `text` is kept for two jobs that pay for themselves later — grounding the
    course assistant in what was actually taught, and letting a learner search
    the deck rather than scrub the video.
    """

    __tablename__ = "academy_slides"
    __table_args__ = (
        Index("ix_academy_slide_unique", "module_id", "number", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column(Integer, index=True)
    number: Mapped[int] = mapped_column(Integer, default=0)

    title: Mapped[str] = mapped_column(String(300), default="")
    section: Mapped[str] = mapped_column(String(200), default="")
    text: Mapped[str] = mapped_column(Text, default="")

    # Where this slide first appears in the master recording. -1 when the
    # module has no recording (GT-03 and GT-12 today) or the alignment could
    # not place it — the slide is still shown, just not seekable.
    appears_at_s: Mapped[int] = mapped_column(Integer, default=-1)

    # Stored asset keys, resolved to signed URLs at request time.
    image_lg: Mapped[str] = mapped_column(String(300), default="")
    image_sm: Mapped[str] = mapped_column(String(300), default="")

    # AssetBlob key of a movie embedded on this slide (empty = none). The
    # deck's own animations don't survive rendering to images, but embedded
    # videos do matter — the viewer swaps the still for a player, and the
    # bytes serve only through the entitlement-checked slide-video endpoint.
    video_asset: Mapped[str] = mapped_column(String(128), default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LessonProgress(Base):
    """Per-learner, per-lesson watch state. Upserted by the player heartbeat."""

    __tablename__ = "academy_lesson_progress"
    __table_args__ = (
        Index(
            "ix_academy_progress_unique",
            "learner_id",
            "lesson_id",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    lesson_id: Mapped[int] = mapped_column(Integer, index=True)

    # Where the player should resume from.
    position_s: Mapped[int] = mapped_column(Integer, default=0)
    # Monotonic count of seconds actually watched — the honest completion
    # signal. Seeking to the end does not inflate it.
    watched_s: Mapped[int] = mapped_column(Integer, default=0)

    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class QuizItem(Base):
    """One assessment item, seeded from the signed-off assessment bank.

    `answer` never leaves the server: the learner-facing serializer strips
    it, and grading happens in-process. That keeps the bank usable as a
    real gate rather than a formality.
    """

    __tablename__ = "academy_quiz_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column(Integer, index=True)
    code: Mapped[str] = mapped_column(String(32), index=True)

    # 'formative' (gates the next module) | 'summative' (counts toward final)
    # | 'advanced' (the product-level written examination of the paid tier;
    #   module_id is 0 and product_code names the course)
    item_set: Mapped[str] = mapped_column(String(16), default="formative", index=True)
    product_code: Mapped[str] = mapped_column(String(64), default="", index=True)
    # 'mcq' | 'numeric' | 'short' | 'match'
    kind: Mapped[str] = mapped_column(String(16), default="mcq")

    stem: Mapped[str] = mapped_column(Text)
    options: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    answer: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    rubric: Mapped[str] = mapped_column(Text, default="")
    explanation: Mapped[str] = mapped_column(Text, default="")

    cognitive_level: Mapped[str] = mapped_column(String(32), default="")
    outcome_id: Mapped[str] = mapped_column(String(32), default="")
    position: Mapped[int] = mapped_column(Integer, default=0, index=True)


class QuizAttempt(Base):
    """One submitted attempt at a module's formative or summative set."""

    __tablename__ = "academy_quiz_attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    module_id: Mapped[int] = mapped_column(Integer, index=True)
    item_set: Mapped[str] = mapped_column(String(16), default="formative", index=True)
    # Set for product-level sets ('advanced'), where module_id is 0.
    product_code: Mapped[str] = mapped_column(String(64), default="", index=True)

    # Percentage over auto-gradable items only (mcq/numeric/match). Short
    # answers are stored for tutor review and excluded from the gate so a
    # learner is never blocked waiting on a human/AI grade.
    score_pct: Mapped[float] = mapped_column(Float, default=0.0)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    auto_total: Mapped[int] = mapped_column(Integer, default=0)
    auto_correct: Mapped[int] = mapped_column(Integer, default=0)

    # {item_code: {"response": ..., "correct": bool|None}}
    responses: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class Certificate(Base):
    """One issued credential.

    Two tiers share the table:
      'completion' — issued automatically the moment every lesson is complete
                     and every module evaluation and mastery check is passed.
      'verified'   — the instructor-examined tier; issued ONLY by an explicit
                     admin outcome on an AdvancedCertification, never by code.

    Every row is signed: `signature_b64` is an Ed25519 signature over the
    canonical facts (see certificate_signing.canonical_payload) and the
    rendered PDF is stored as an AssetBlob so the file anyone downloads is
    byte-identical to `pdf_sha256`.
    """

    __tablename__ = "academy_certificates"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    # Public verification code shown on the certificate and checkable at
    # /verify/{code} without authentication.
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    learner_name: Mapped[str] = mapped_column(String(200), default="")
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    tier: Mapped[str] = mapped_column(String(16), default="completion", index=True)
    # 'issued' | 'revoked'
    status: Mapped[str] = mapped_column(String(16), default="issued", index=True)
    revoke_reason: Mapped[str] = mapped_column(String(300), default="")

    course_title: Mapped[str] = mapped_column(String(200), default="")
    signature_b64: Mapped[str] = mapped_column(Text, default="")
    signature_fingerprint: Mapped[str] = mapped_column(String(24), default="")
    pdf_sha256: Mapped[str] = mapped_column(String(64), default="")
    # AssetBlob keys of the rendered PDF and its PNG preview.
    pdf_key: Mapped[str] = mapped_column(String(128), default="")
    preview_key: Mapped[str] = mapped_column(String(128), default="")

    # Verified tier only.
    exam_date: Mapped[date | None] = mapped_column(Date, default=None)
    exam_minutes: Mapped[int] = mapped_column(Integer, default=0)
    competencies: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Attendance tier only — the live cohort the holder attended, printed on
    # the certificate as its held-on span.
    cohort_start: Mapped[date | None] = mapped_column(Date, default=None)
    cohort_end: Mapped[date | None] = mapped_column(Date, default=None)

    email_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class AdvancedCertification(Base):
    """A learner's journey through the paid, instructor-examined tier.

    Strict state machine; nothing here issues a certificate by itself:

      purchased        paid (or comped); the advanced written exam is open
      exam_passed      written exam passed; learner proposes interview slots
      slots_proposed   waiting for the instructor to confirm one
      scheduled        interview booked (scheduled_at + meeting_url)
      retake_pending   'not yet' outcome; one complimentary re-examination
                       may be proposed on or after retake_after
      passed           instructor recorded a pass → Certificate(tier=verified)
      failed           did not demonstrate mastery on the re-examination
      exam_failed      written exam attempts exhausted; admin may reset
      cancelled        refunded / withdrawn

    Fee waivers (2026-10) — a candidate may ask the instructor to waive the
    fee instead of paying at registration. The request is a row of its own:

      waiver_requested the instructor has not decided yet; the candidate may
                       still pay by card, which closes the request
      waiver_declined  the instructor asked them to pay; nothing opened
      waiver_withdrawn they paid (or were comped) while the request waited

    Waive or "pay before the interview" turns the request row itself into an
    open examination ('purchased'), so the decision stays on the row that
    carries it. `fee_status` says where the money stands on an open row:
    '' (rows from before waivers: settled at registration) | 'paid' |
    'waived' | 'due' (written exam open, interview locked until paid).
    """

    __tablename__ = "academy_advanced_certifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    order_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # 'stripe' | 'paypal' | 'manual'
    source: Mapped[str] = mapped_column(String(16), default="stripe")
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="usd")

    status: Mapped[str] = mapped_column(String(16), default="purchased", index=True)

    exam_attempts: Mapped[int] = mapped_column(Integer, default=0)
    exam_best_pct: Mapped[float] = mapped_column(Float, default=0.0)
    exam_passed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # The item codes drawn for the attempt currently open, in the order they
    # are served. Each attempt draws its own balanced paper from the bank, so
    # the codes are stored the moment the paper is handed out and cleared when
    # it is handed in — a reload must not reshuffle the questions, and grading
    # must score the paper the candidate actually sat.
    exam_item_codes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # The open paper, kept on the server so it cannot be lost (2026-11-27).
    # A candidate once answered a 100-question paper for hours and the answers
    # lived only in the browser tab: a reload or a dropped session took them
    # with no trace on the server, and nobody could tell what had happened.
    #   exam_opened_at       when the open paper was drawn
    #   exam_draft           the answers saved so far, autosaved every few
    #                        seconds while the candidate works
    #   exam_draft_saved_at  the last autosave
    #   exam_stale_alerted_at  the "paper open but not handed in" alert went
    #                        out for this paper (once per paper)
    #   exam_log             every paper drawn, hand-in, refused hand-in and
    #                        alert, oldest first: {at, event, ...}
    exam_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    exam_draft: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    exam_draft_saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    exam_stale_alerted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    exam_log: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Learner's proposed 60-minute windows, ISO-8601 UTC, plus their IANA zone
    # so the admin sees both clocks.
    proposed_slots: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    learner_timezone: Mapped[str] = mapped_column(String(64), default="")
    learner_note: Mapped[str] = mapped_column(Text, default="")

    scheduled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    meeting_url: Mapped[str] = mapped_column(String(500), default="")
    # 1 = first examination, 2 = the complimentary re-examination.
    interview_no: Mapped[int] = mapped_column(Integer, default=1)
    retake_after: Mapped[date | None] = mapped_column(Date, default=None)

    # Instructor's private notes on the outcome; never shown to the learner.
    outcome_note: Mapped[str] = mapped_column(Text, default="")
    outcome_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    certificate_id: Mapped[int | None] = mapped_column(Integer, default=None)

    # Where the fee stands — see the docstring. For 'due', amount_cents holds
    # the amount owed (fixed when the instructor deferred it); once paid it
    # holds the amount paid, as on every paid row.
    fee_status: Mapped[str] = mapped_column(String(8), default="")
    # The candidate's request: 'employer' | 'training_contract' | 'other'.
    waiver_reason: Mapped[str] = mapped_column(String(32), default="")
    waiver_note: Mapped[str] = mapped_column(Text, default="")
    waiver_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # The instructor's answer: 'waived' | 'deferred' | 'declined', or how the
    # request closed without one: 'paid' | 'comped'.
    waiver_decision: Mapped[str] = mapped_column(String(16), default="")
    waiver_decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    waiver_decided_by: Mapped[str] = mapped_column(String(320), default="")
    # The instructor's message to the candidate (it goes into their email).
    waiver_admin_note: Mapped[str] = mapped_column(Text, default="")
    # Every money event on this row, oldest first: {at, event, by, note,
    # amount_cents}. The record of who waived what, when and why.
    fee_log: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # The oral examination on the instructor's Google Calendar (2026-10):
    # the event id when the booking created one, and who booked it —
    # 'candidate' (picked an open slot) or 'admin' (confirmed by hand).
    calendar_event_id: Mapped[str] = mapped_column(String(256), default="")
    booked_via: Mapped[str] = mapped_column(String(16), default="")

    # The candidate asked for a different interview time (2026-12): when,
    # and why. Cleared when the instructor moves the booking or releases it.
    postpone_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    postpone_reason: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class OralQuestion(Base):
    """The instructor's question bank for the oral examination (2026-12).

    Admin-only, one bank per course, reused for every candidate. Each
    question is written to be read aloud: `ask` is what the examiner says,
    `look_for` the points a passing answer covers, `model_answer` the
    examiner's reference answer, `probes` the follow-ups, `red_flags` the
    misconceptions to listen for, `source` the module and slides it rests
    on. `core` marks the suggested set for a 60-minute interview. Nothing
    here is ever served to a learner.
    """

    __tablename__ = "academy_oral_questions"
    __table_args__ = (Index("ux_oral_question_code", "product_code", "code", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    code: Mapped[str] = mapped_column(String(32))
    position: Mapped[int] = mapped_column(Integer, default=0)
    competency: Mapped[str] = mapped_column(String(16), default="")
    module: Mapped[str] = mapped_column(String(32), default="")
    module_title: Mapped[str] = mapped_column(String(200), default="")
    topic: Mapped[str] = mapped_column(String(200), default="")
    level: Mapped[str] = mapped_column(String(32), default="")
    core: Mapped[bool] = mapped_column(Boolean, default=False)
    ask: Mapped[str] = mapped_column(Text, default="")
    look_for: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    model_answer: Mapped[str] = mapped_column(Text, default="")
    probes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    red_flags: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(300), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class OralRecord(Base):
    """What happened in one oral examination: the examiner's record (2026-12).

    One row per candidate per sitting (`cert_row_id`, `interview_no`). The
    examiner's screen saves it as the interview runs: the questions asked,
    in order, each with its result ('met' | 'part' | 'not'), the points the
    candidate covered and the examiner's note. Each item keeps a copy of the
    question as it was asked, so a later edit to the bank never rewrites a
    record. Recording the outcome stamps the row (`outcome`, `outcome_at`,
    `certificate_id`) and freezes it.
    """

    __tablename__ = "academy_oral_records"
    __table_args__ = (Index("ux_oral_record_sitting", "cert_row_id", "interview_no", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    cert_row_id: Mapped[int] = mapped_column(Integer, index=True)
    interview_no: Mapped[int] = mapped_column(Integer, default=1)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    items: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # The examiner's decision while the record is open: '' | pass | retake | fail.
    decision: Mapped[str] = mapped_column(String(16), default="")
    overall_note: Mapped[str] = mapped_column(Text, default="")
    # Set when the outcome is recorded; the record is read-only from then on.
    outcome: Mapped[str] = mapped_column(String(16), default="")
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    certificate_id: Mapped[int | None] = mapped_column(Integer, default=None)
    saved_by: Mapped[str] = mapped_column(String(320), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ExamCalendar(Base):
    """The instructor's calendar for oral examinations — one row (id 1).

    Google Calendar, connected once from the admin panel with OAuth. Busy
    time on every calendar in `check_calendars` blocks a slot ('primary' is
    the connected account's own; others are calendars shared with it, at
    least free/busy). Candidates are offered only slots inside `weekly_hours`
    that are free, `buffer_minutes` clear of anything else, at least
    `min_notice_hours` ahead, within `horizon_days`, and on days with fewer
    than `max_per_day` examinations. A booking becomes an event on
    `event_calendar` with a Google Meet link and the candidate as guest.

    Secrets are stored encrypted (app/crypto.py); only busy times are ever
    read from the calendars, never what the events are.
    """

    __tablename__ = "academy_exam_calendar"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(16), default="google")
    client_id: Mapped[str] = mapped_column(String(300), default="")
    client_secret_encrypted: Mapped[str] = mapped_column(Text, default="")
    refresh_token_encrypted: Mapped[str] = mapped_column(Text, default="")
    account_email: Mapped[str] = mapped_column(String(320), default="")
    scopes: Mapped[str] = mapped_column(String(500), default="")
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    check_calendars: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    event_calendar: Mapped[str] = mapped_column(String(320), default="primary")
    timezone: Mapped[str] = mapped_column(String(64), default="America/New_York")
    # {"mon": [["09:00", "17:00"]], ..., "sun": []} on the instructor's clock.
    weekly_hours: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    buffer_minutes: Mapped[int] = mapped_column(Integer, default=30)
    min_notice_hours: Mapped[int] = mapped_column(Integer, default=48)
    horizon_days: Mapped[int] = mapped_column(Integer, default=21)
    max_per_day: Mapped[int] = mapped_column(Integer, default=2)
    step_minutes: Mapped[int] = mapped_column(Integer, default=30)
    # Candidates pick their own slot when on and connected; otherwise they
    # propose windows and the instructor confirms one (the older flow).
    self_booking: Mapped[bool] = mapped_column(Boolean, default=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_error: Mapped[str] = mapped_column(String(500), default="")
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # A test booking made from the admin card (2026-10-18): the same event,
    # Google invitation and emails as a candidate's booking, marked TEST,
    # until he removes it. One at a time; no candidate or exam row behind it.
    test_event_id: Mapped[str] = mapped_column(String(256), default="")
    test_event_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    test_guest_email: Mapped[str] = mapped_column(String(320), default="")
    test_meeting_url: Mapped[str] = mapped_column(String(500), default="")
    test_event_link: Mapped[str] = mapped_column(String(1000), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ModuleState(Base):
    """Opaque per-learner, per-module blob owned by the standalone quiz apps.

    The five `smallgasturbine.gt-XX` apps PUT their whole progress object here
    and GET it back verbatim. The shape is the app's business, not ours — we
    deliberately do not parse or validate it, so their behaviour is unchanged
    by the backend swap. `academy_quiz_attempts` remains the server-graded
    store for assessments the platform itself runs.
    """

    __tablename__ = "academy_module_state"
    __table_args__ = (
        Index(
            "ix_academy_module_state_unique", "learner_id", "module_id", unique=True
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    # Legacy lowercase id as the apps use it, e.g. 'gt-05'.
    module_id: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    last_active_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LearnerRequest(Base):
    """A learner asking the instructor for something the platform will not
    do on its own — and the instructor's answer.

    kind:
      'completion' — mark every requirement of the course complete (the
                     learner lost their answers to a site problem) so the
                     Certificate of Completion can issue.
      'answers'    — email the answer key (every module's evaluation and
                     mastery check, with answers and explanations) as a PDF.

    Nothing happens on creation except an email to the owner with a link to
    the admin panel; the effect is applied only by an admin session pressing
    Approve there. That keeps a mail scanner opening the link from approving
    anything (see SignIn.tsx for why that is not hypothetical).
    """

    __tablename__ = "academy_learner_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    product_code: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    # 'pending' | 'approved' | 'declined'
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # What the learner wrote, if anything.
    note: Mapped[str] = mapped_column(String(1000), default="")
    # What the admin wrote when deciding; sent to the learner on a decline.
    decision_note: Mapped[str] = mapped_column(String(1000), default="")
    decided_by: Mapped[str] = mapped_column(String(320), default="")
    # What approving did: the certificate code issued, 'awaiting_name',
    # 'answer_key_sent' …; shown in the admin list.
    result: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class AppLaunch(Base):
    """One anonymous launch signal from the Pro3DWorks in-app update check.

    The app sends only its name and version; geography comes from the edge
    at city level. No IP addresses are ever stored.
    """

    __tablename__ = "app_launches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    version: Mapped[str | None] = mapped_column(String(24))
    country: Mapped[str | None] = mapped_column(String(8))
    region: Mapped[str | None] = mapped_column(String(128))
    city: Mapped[str | None] = mapped_column(String(128))


Index("ix_app_launches_product_ts", AppLaunch.product, AppLaunch.ts)


class AppUsage(Base):
    """One anonymous, opt-in usage ping from a closing Pro3DWorks session.

    Counts only: which features ran, and for how many minutes the app was
    open. No identifiers, no file names, no model data; location stops at
    city level and no IP addresses are ever stored.
    """

    __tablename__ = "app_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    version: Mapped[str | None] = mapped_column(String(24))
    minutes: Mapped[int | None] = mapped_column(Integer)
    features: Mapped[str | None] = mapped_column(String(1024))  # JSON counts: {"bom": 2, ...}
    country: Mapped[str | None] = mapped_column(String(8))
    region: Mapped[str | None] = mapped_column(String(128))
    city: Mapped[str | None] = mapped_column(String(128))


Index("ix_app_usage_product_ts", AppUsage.product, AppUsage.ts)


class SoftwareProduct(Base):
    """A downloadable software product (Pro3DWorks and successors).

    This registry replaces the hardcoded KNOWN_PRODUCTS whitelist that used
    to live in routes/downloads.py: rows here are the single source of truth
    for which slugs the download/launch/usage telemetry endpoints accept,
    and they power the public products list plus the admin CRUD. 'hidden'
    products stay valid for tracking — installed apps keep phoning home
    after a product is unlisted — they just drop off the public list.
    """

    __tablename__ = "software_products"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    blurb: Mapped[str] = mapped_column(Text, default="")
    # Site-relative path the download button serves, e.g.
    # '/downloads/Pro3DWorks.html'.
    asset_path: Mapped[str] = mapped_column(String(300), default="")
    latest_version: Mapped[str] = mapped_column(String(24), default="")
    # 'live' — shown on the public products list; 'hidden' — admin-only.
    status: Mapped[str] = mapped_column(String(16), default="live", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AICallLog(Base):
    """One row per call the support desk makes to the AI model.

    What "Automatic replies are ON/OFF" is read from (with the triage
    events on tickets). It has to live in the database: the server restarts
    on every deploy and whenever it has been idle, and a status kept in
    memory silently fell back to an old failure each time — the banner
    said OFF although the model had answered minutes before.
    """

    __tablename__ = "ai_call_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    # Why it failed, in words ("openrouter.ai: out of credit (HTTP 402)").
    error: Mapped[str] = mapped_column(String(500), default="")
    # 'triage' | 'draft' | 'check' (Support's "Check again") | 'test' (AI Settings)
    purpose: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(200), default="")


class EmailLog(Base):
    """One row per outbound email attempt, success or failure.

    Written by emailer.send_email / send_broadcast whenever a db session is
    supplied. scope_kind/scope_code tie the row back to what triggered it
    (a course broadcast, a product announcement, a transactional system
    mail), so the admin comms log can answer "who did we email about X,
    and did it actually go out?" without grepping Resend's dashboard.
    """

    __tablename__ = "email_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # 'course' | 'product' | 'system'
    scope_kind: Mapped[str] = mapped_column(String(16), default="system")
    scope_code: Mapped[str] = mapped_column(String(128), default="", index=True)
    # Which segment was targeted ('all', 'paid', 'recorded', 'buyers', ...).
    # Free-form so transactional sends can label themselves too.
    audience: Mapped[str] = mapped_column(String(32), default="")
    template: Mapped[str] = mapped_column(String(64), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    recipient: Mapped[str] = mapped_column(String(320), index=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    # Resend message id when the API accepted the send — empty otherwise.
    provider_id: Mapped[str] = mapped_column(String(64), default="")

    # A copy of what was sent, so any email can be opened from the admin
    # later: Resend itself keeps copies for 30 days only. Sign-in tokens are
    # blanked before storing (email_copies.redact_secrets).
    from_addr: Mapped[str] = mapped_column(String(320), default="")
    reply_to: Mapped[str] = mapped_column(String(320), default="")
    cc: Mapped[str] = mapped_column(String(640), default="")
    bcc: Mapped[str] = mapped_column(String(640), default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    # Attachment file names, comma-separated (the files themselves aren't kept).
    attachments: Mapped[str] = mapped_column(String(1000), default="")
    # Where the copy came from: 'sent' (kept when it was sent), 'resend'
    # (fetched back from Resend later), 'gone' (Resend no longer has it),
    # '' (not looked for yet).
    copy_source: Mapped[str] = mapped_column(String(16), default="")
    # Why a send failed, in words — empty when it went out.
    error: Mapped[str] = mapped_column(String(500), default="")
    # What happened after it left, as Resend last reported it ('delivered',
    # 'bounced', 'opened', …), refreshed when the email is opened in admin.
    delivery: Mapped[str] = mapped_column(String(32), default="")
    delivery_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The receiving server's own words when it refused the email (from the
    # Resend webhook) — e.g. "550 5.7.1 Message rejected: …". Empty when
    # delivered or not reported.
    delivery_detail: Mapped[str] = mapped_column(String(1000), default="")


class AssetDelivery(Base):
    """One row per *download* of a protected HTML asset.

    Not per learner and not per session — per copy. The token in this row is
    stamped into the bytes that were sent (see app/provenance.py), so a file
    that turns up somewhere it should not be can be traced back to the exact
    account, minute and IP that fetched it.

    `learner_email` is denormalised on purpose: the evidence has to survive
    the learner row being edited or deleted later.
    """

    __tablename__ = "academy_asset_deliveries"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(32), unique=True, index=True)

    learner_id: Mapped[int] = mapped_column(Integer, index=True)
    learner_email: Mapped[str] = mapped_column(String(320), default="", index=True)
    lesson_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    module_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    product_code: Mapped[str] = mapped_column(String(64), default="", index=True)
    asset_key: Mapped[str] = mapped_column(String(128), default="")

    served_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(400), default="")
    bytes_sent: Mapped[int] = mapped_column(Integer, default=0)

    # The host this copy was actually served from. Recorded rather than
    # configured: a ping from the host that issued the file is by definition
    # on-site, so "where does my API live" is never a thing to get wrong.
    origin_host: Mapped[str] = mapped_column(String(200), default="")

    # Rolled up when a ping arrives, so the admin list can sort by "noisy"
    # without a join: count of pings and the worst status seen.
    ping_count: Mapped[int] = mapped_column(Integer, default=0)
    worst_status: Mapped[str] = mapped_column(String(16), default="")

    # Run-lock (app/asset_lock.py). The copy's scripts were encrypted with
    # this key; the copy has to come back for it every time it opens, and
    # it only gets it while the row is live. Empty for copies served before
    # the lock existed or with the lock switched off.
    key_b64: Mapped[str] = mapped_column(String(64), default="")
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    revoke_reason: Mapped[str] = mapped_column(String(200), default="")
    key_fetches: Mapped[int] = mapped_column(Integer, default=0)
    key_denied: Mapped[int] = mapped_column(Integer, default=0)
    last_key_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class AssetPing(Base):
    """A stamped copy calling home when it was opened.

    Every delivered copy pings once per open. A ping from our own site by the
    account it was issued to is `ok` and boring. A ping carrying a `file://`
    URL, or another host, or a different signed-in account, is the thing this
    table exists to catch: it means a copy is alive somewhere it was never
    supposed to be, and it names the account it came from.
    """

    __tablename__ = "academy_asset_pings"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(32), index=True)
    delivery_id: Mapped[int | None] = mapped_column(Integer, index=True, default=None)

    seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # ok | anonymous | other_account | offsite | unknown_token
    status: Mapped[str] = mapped_column(String(16), default="", index=True)

    page_url: Mapped[str] = mapped_column(String(500), default="")
    origin: Mapped[str] = mapped_column(String(300), default="")
    referrer: Mapped[str] = mapped_column(String(300), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(400), default="")
    screen: Mapped[str] = mapped_column(String(32), default="")
    timezone: Mapped[str] = mapped_column(String(64), default="")
    # Who was signed in on the machine that pinged, if anyone.
    session_learner_id: Mapped[int | None] = mapped_column(Integer, default=None)
    session_email: Mapped[str] = mapped_column(String(320), default="")

    # An alert is an inbox item: once looked at, it stops shouting. Reviewing
    # never deletes the row — the evidence outlives the admin's attention.
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    reviewed_note: Mapped[str] = mapped_column(String(300), default="")


# ---------------------------------------------------------------------------
# Support desk
# ---------------------------------------------------------------------------
#
# Three tables, one thread per customer issue:
#   support_tickets          — the thread itself (state, classification, routing)
#   support_ticket_messages  — every message on it, whoever sent it
#   support_ticket_events    — immutable audit trail of what happened and why
#
# Ported from the ProMechDirectory support panel, adapted to this codebase's
# sync-session/int-PK conventions and to a training business (the categories
# are courses/enrolment/access rather than RFQ/NDA).


class SupportTicket(Base):
    """One customer issue, from first contact through resolution.

    Tickets arrive from three places — the public contact form, the
    signed-in learner portal, and inbound email (a customer replying to a
    support message threads back into the ticket it came from).

    `ref` is the short code the customer sees ("Ticket 7A3C91B2"). The
    integer id stays internal: a sequential id in a customer-facing string
    leaks how many tickets exist, and is guessable by anyone who wants to
    fish for someone else's thread.
    """

    __tablename__ = "support_tickets"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)

    # Customer-facing opaque reference. Uppercase hex, generated at creation.
    ref: Mapped[str] = mapped_column(String(16), unique=True, index=True)

    # --- Who -------------------------------------------------------------
    # Always captured, from the form field or the email From header. Not a
    # real FK to learners/registrations: someone can write in before they
    # have an account, and their account shouldn't vanish their history.
    submitter_email: Mapped[str] = mapped_column(String(320), index=True)
    submitter_name: Mapped[str] = mapped_column(String(200), default="")

    # --- What ------------------------------------------------------------
    subject: Mapped[str] = mapped_column(String(500))
    # First message body. Everything after it lives in support_ticket_messages.
    body: Mapped[str] = mapped_column(Text, default="")

    # --- Classification (LLM-assigned, admin-overridable) -----------------
    # See support_service.CATEGORIES. 'general' is the safe default.
    category: Mapped[str] = mapped_column(String(32), default="general", index=True)
    # 1 = most urgent. Derived from category; see CATEGORY_PRIORITY.
    priority: Mapped[int] = mapped_column(Integer, default=8, index=True)
    # 'new' | 'ai_handling' | 'awaiting_customer' | 'escalated'
    # | 'auto_resolved' | 'resolved' | 'archived' | 'spam'
    status: Mapped[str] = mapped_column(String(32), default="new", index=True)

    # --- Email threading --------------------------------------------------
    # Message-ID of the first outbound mail we sent for this ticket. Inbound
    # replies quote it in In-Reply-To/References, which is how we match a
    # reply back to its thread instead of opening a duplicate ticket.
    email_message_id: Mapped[str] = mapped_column(String(500), default="", index=True)

    # 'contact_form' | 'portal' | 'inbound_email' | 'admin'
    source: Mapped[str] = mapped_column(String(32), default="contact_form")

    # --- AI state ---------------------------------------------------------
    # Last classifier output, kept whole for auditing why it decided what it did.
    ai_result: Mapped[dict | None] = mapped_column(JSON, default=None)
    # Auto-reply attempts so far. Past SUPPORT_MAX_AI_ATTEMPTS the ticket is
    # escalated regardless of category — a customer going round in circles
    # with a bot is worse than a slower human answer.
    ai_attempt_count: Mapped[int] = mapped_column(Integer, default=0)

    is_spam: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    # --- Timestamps -------------------------------------------------------
    first_responded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    last_customer_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )

    # IP, user-agent, referrer, portal course context — whatever the entry
    # point knew at the time.
    meta: Mapped[dict | None] = mapped_column(JSON, default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# The inbox's default sort and its most common filter, in one index.
Index(
    "ix_support_tickets_status_priority",
    SupportTicket.status,
    SupportTicket.priority,
)


class SupportTicketMessage(Base):
    """One message on a ticket thread.

    sender_kind:
      'customer' — they wrote in (form submission or email reply)
      'ai'       — the assistant answered automatically
      'admin'    — Bassam replied from the panel
      'note'     — internal note, never emailed to the customer
    """

    __tablename__ = "support_ticket_messages"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    ticket_id: Mapped[int] = mapped_column(Integer, index=True)

    sender_kind: Mapped[str] = mapped_column(String(16), default="customer")
    sender_name: Mapped[str] = mapped_column(String(200), default="")

    body_text: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str] = mapped_column(Text, default="")

    # 'inbound' | 'outbound' | 'form' | 'internal'
    direction: Mapped[str] = mapped_column(String(16), default="form")

    # RFC 2822 Message-ID of this specific email, when there was one. Also
    # the dedupe key for webhook retries — Resend redelivers on any non-2xx.
    email_message_id: Mapped[str] = mapped_column(String(500), default="", index=True)
    # None = not an email at all. False = we tried to send and Resend refused.
    email_delivered: Mapped[bool | None] = mapped_column(Boolean, default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class SupportTicketEvent(Base):
    """Append-only record of everything that happened to a ticket.

    Every status change, classification, escalation, auto-reply and admin
    action lands here. Nothing in this table is ever updated or deleted —
    when a customer asks "why did nobody answer me for two days", this is
    the answer.
    """

    __tablename__ = "support_ticket_events"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    ticket_id: Mapped[int] = mapped_column(Integer, index=True)

    # 'created' | 'ai_classified' | 'ai_replied' | 'auto_resolved'
    # | 'escalated' | 'admin_reply' | 'status_change' | 'note'
    # | 'spam_flagged' | 'customer_reply' | 'reopened' | 'ai_draft'
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    # Admin email when a human did it; empty when the system did.
    actor: Mapped[str] = mapped_column(String(320), default="")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


# ---------------------------------------------------------------------------
# Desktop software licensing (Pro3DWorks & future desktop products)
# ---------------------------------------------------------------------------


class SoftwareTrial(Base):
    """One 15-day full-Pro desktop trial per (product, email) AND (product, machine).

    Enforces single-trial integrity without blocking legitimate reinstalls during
    an active trial window for the exact same (email, machine_id) pair.
    """

    __tablename__ = "software_trials"
    __table_args__ = (
        Index("ix_software_trials_prod_email", "product", "email", unique=True),
        Index("ix_software_trials_prod_machine", "product", "machine_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    product: Mapped[str] = mapped_column(String(64), default="pro3dworks", index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    company: Mapped[str] = mapped_column(String(200), default="")
    machine_id: Mapped[str] = mapped_column(String(128), index=True)
    machine_name: Mapped[str] = mapped_column(String(200), default="")
    app_version: Mapped[str] = mapped_column(String(32), default="")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    token_jti: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SoftwareLicense(Base):
    """Commercial license record for Pro3DWorks / future desktop software.

    Provisioned idempotently from Stripe webhooks (`checkout.session.completed`,
    `invoice.paid`, `customer.subscription.*`, `charge.refunded`/`dispute`) or by
    an admin comp/air-gapped grant.
    """

    __tablename__ = "software_licenses"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    product: Mapped[str] = mapped_column(String(64), default="pro3dworks", index=True)
    license_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # pro_monthly | pro_yearly | shop_monthly | shop_yearly | perpetual
    plan: Mapped[str] = mapped_column(String(32), index=True)
    # active | past_due | canceled | revoked
    status: Mapped[str] = mapped_column(String(24), default="active", index=True)

    email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    company: Mapped[str] = mapped_column(String(200), default="")
    max_seats: Mapped[int] = mapped_column(Integer, default=3)

    stripe_customer_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    stripe_checkout_session_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    stripe_payment_intent_id: Mapped[str] = mapped_column(
        String(128), default="", index=True
    )
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="usd")

    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    updates_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    valid_major_version: Mapped[int] = mapped_column(Integer, default=3)
    allow_offline_file: Mapped[bool] = mapped_column(Boolean, default=False)
    last_stripe_event_created: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    notes: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SoftwareActivation(Base):
    """Per-PC activation seat against a SoftwareLicense (capped by max_seats)."""

    __tablename__ = "software_activations"
    __table_args__ = (
        Index("ix_software_act_lic_machine", "license_id", "machine_id"),
        Index(
            "ix_software_activations_active_lic_machine",
            "license_id",
            "machine_id",
            unique=True,
            sqlite_where=text("deactivated_at IS NULL"),
            postgresql_where=text("deactivated_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    license_id: Mapped[int] = mapped_column(Integer, index=True)
    machine_id: Mapped[str] = mapped_column(String(128), index=True)
    machine_name: Mapped[str] = mapped_column(String(200), default="")
    app_version: Mapped[str] = mapped_column(String(32), default="")
    first_activated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    deactivated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class SoftwarePayment(Base):
    """Historical Stripe payment/invoice/charge references per SoftwareLicense."""

    __tablename__ = "software_payments"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    license_id: Mapped[int] = mapped_column(Integer, index=True)
    stripe_payment_intent_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    stripe_charge_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    stripe_invoice_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    stripe_subscription_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    stripe_customer_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SoftwareWebhookEvent(Base):
    """Idempotency ledger for processed software Stripe webhook events."""

    __tablename__ = "software_webhook_events"

    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), default="")
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
