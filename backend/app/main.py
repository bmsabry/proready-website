"""FastAPI application entrypoint."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import date

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import inspect, select, text

from .academy_seed import seed_academy
from .config import get_settings
from .db import Base, SessionLocal, engine
from .models import Course, SoftwareProduct
from .access_log import install as install_access_log_filter
from .origin_guard import install as install_origin_guard
from .progress_guard import install as install_progress_guard
from .sim_runtime import host as sim_host
from .routes import academy as academy_routes
from .routes import academy_admin as academy_admin_routes
from .routes import activity_admin as activity_admin_routes
from .routes import traffic_admin as traffic_admin_routes
from .routes import certification as certification_routes
from .routes import certification_admin as certification_admin_routes
from .routes import oral_exam_admin as oral_exam_admin_routes
from .routes import admin as admin_routes
from .routes import ai as ai_routes
from .routes import auth as auth_routes
# Public AI assistant. Importing the routes also registers the chat_* tables
# (app/chat_models.py) before create_all runs below.
from .routes import chat as chat_routes
from .routes import checkout as checkout_routes
from .routes import comms as comms_routes
# Consulting calls. Importing the routes also registers the consult_* tables
# (app/consult_models.py) before create_all runs below.
from .routes import consult as consult_routes
from .routes import compat as compat_routes
from .routes import courses as courses_routes
from .routes import exam_calendar_admin as exam_calendar_admin_routes
from .routes import downloads as downloads_routes
from .routes import interest as interest_routes
from .routes import payments as payments_routes
from .routes import register as register_routes
from .routes import reminders as reminders_routes
from .routes import delivery as delivery_routes
from .routes import seats as seats_routes
from .routes import sim as sim_routes
from .routes import software as software_routes
from .routes import software_billing as software_billing_routes
from .routes import stats as stats_routes
from .routes import support as support_routes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger(__name__)


def _register_gate_handler(application: FastAPI) -> None:
    """Serialize a sequential-gate refusal so old and new clients both cope.

    Body: {"detail": "<readable sentence>", "gate": {…structured…}}. A client
    that only knows `detail` shows a proper message; the current UI reads
    `gate` and links straight to the evaluation that unlocks the section.
    """
    from fastapi.responses import JSONResponse

    from .routes.academy import GateLocked

    @application.exception_handler(GateLocked)
    async def _gate_locked_handler(request, exc: GateLocked):  # noqa: ANN001
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "gate": exc.blocker},
        )

settings = get_settings()

# Create tables on startup. Safe for a single-table schema; swap to
# Alembic if the model grows.
Base.metadata.create_all(bind=engine)

# Learner history (progress, quiz attempts, quiz-app state) can never be
# deleted by a content update — see progress_guard.py.
install_progress_guard(engine)


def _ensure_column(table: str, column: str, ddl: str) -> None:
    """Add `column` to an existing `table` if it isn't there yet.

    create_all() does NOT alter existing tables, so when we ship a new
    column to a DB that already has the table (Render Postgres), we have
    to migrate manually. This helper is idempotent — it inspects the
    current schema and only ALTERs when the column is missing. Brand-new
    tables need nothing: create_all makes them with every column.
    """
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return  # create_all just made it with the column already
    cols = {c["name"] for c in inspector.get_columns(table)}
    if column in cols:
        return
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    log.info("Migrated: added %s.%s column", table, column)


def _backfill_session_time_local() -> None:
    """Give every course that only has a UTC start an instructor-clock start.

    The UTC time is read on the course's FIRST session date, so the instant
    registrants were told for that cohort does not move. Only rows with an
    empty session_time_local are touched, and clearing a course's time
    clears session_time_utc too, so this can never bring a cleared time back.
    """
    from .local_times import set_session_time_from_utc, valid_hhmm

    with SessionLocal() as db:
        rows = db.execute(
            select(Course).where(Course.session_time_local == "", Course.session_time_utc != "")
        ).scalars().all()
        changed = 0
        for course in rows:
            if not valid_hhmm(course.session_time_utc):
                continue
            before = course.session_time_utc
            set_session_time_from_utc(course, before)
            changed += 1
            log.info(
                "Backfilled %s: %s UTC -> %s %s",
                course.code, before, course.session_time_local, course.session_timezone,
            )
        if changed:
            db.commit()


def _widen_column(table: str, column: str, length: int) -> None:
    """Grow a VARCHAR(n) column to VARCHAR(length) if it is narrower.

    Postgres enforces the declared length; a value longer than it fails the
    write. SQLite ignores the length (and has no ALTER COLUMN), so this is
    a no-op there.
    """
    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    col = next((c for c in inspector.get_columns(table) if c["name"] == column), None)
    if col is None:
        return
    current = getattr(col["type"], "length", None)
    if current is None or current >= length:
        return
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE VARCHAR({length})"))
    log.info("Migrated: widened %s.%s to VARCHAR(%d)", table, column, length)


def _run_column_migrations() -> None:
    # courses.day_dates — the JSON default needs a ::json cast on Postgres
    # but not on SQLite's TEXT-backed JSON.
    if engine.dialect.name == "postgresql":
        _ensure_column("courses", "day_dates", "JSON NOT NULL DEFAULT '[]'::json")
    else:
        _ensure_column("courses", "day_dates", "JSON NOT NULL DEFAULT '[]'")
    # courses.recorded_product_code — nullable link to the academy Product
    # that carries this course's recorded counterpart.
    _ensure_column("courses", "recorded_product_code", "VARCHAR(64)")
    # academy_products.sequential_gate — False = cohort mode (admin grants
    # decide access; daily evaluations don't lock the next module).
    _ensure_column(
        "academy_products", "sequential_gate", "BOOLEAN NOT NULL DEFAULT TRUE"
    )
    # academy_slides.video_asset — AssetBlob key of a movie embedded on the
    # slide; the viewer swaps the still image for a gated player.
    _ensure_column(
        "academy_slides", "video_asset", "VARCHAR(128) NOT NULL DEFAULT ''"
    )
    # academy_modules.gate_exempt — support modules (simulator, resources)
    # sit outside the sequential chain.
    _ensure_column(
        "academy_modules", "gate_exempt", "BOOLEAN NOT NULL DEFAULT FALSE"
    )
    # courses price — online seat price for live cohorts (0 = invoice-only).
    _ensure_column("courses", "price_cents", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column("courses", "currency", "VARCHAR(8) NOT NULL DEFAULT 'usd'")
    # registrations payment audit trail (PayPal/Stripe live-cohort payments).
    _ensure_column(
        "registrations", "payment_provider", "VARCHAR(16) NOT NULL DEFAULT ''"
    )
    _ensure_column("registrations", "payment_ref", "VARCHAR(128) NOT NULL DEFAULT ''")
    _ensure_column("registrations", "amount_cents", "INTEGER")
    # academy_enrollments settlement tracking (ACH delayed-notification).
    _ensure_column(
        "academy_enrollments",
        "settlement_status",
        "VARCHAR(16) NOT NULL DEFAULT 'settled'",
    )
    _ensure_column(
        "academy_enrollments", "settlement_deadline", "TIMESTAMP WITH TIME ZONE"
    )
    # Asset provenance. These tables ship new, but a column added to them in a
    # LATER release still needs migrating — create_all made the table on the
    # first deploy and will never touch it again. Shipping origin_host without
    # this line 500'd the simulator in production for ten minutes.
    _ensure_column(
        "academy_asset_deliveries", "origin_host", "VARCHAR(200) NOT NULL DEFAULT ''"
    )
    _ensure_column(
        "academy_asset_pings", "reviewed_at", "TIMESTAMP WITH TIME ZONE"
    )
    _ensure_column(
        "academy_asset_pings", "reviewed_note", "VARCHAR(300) NOT NULL DEFAULT ''"
    )
    # Run-lock (2026-09): per-copy key, revocation and key-fetch counters.
    _ensure_column(
        "academy_asset_deliveries", "key_b64", "VARCHAR(64) NOT NULL DEFAULT ''"
    )
    _ensure_column(
        "academy_asset_deliveries", "revoked_at", "TIMESTAMP WITH TIME ZONE"
    )
    _ensure_column(
        "academy_asset_deliveries", "revoke_reason", "VARCHAR(200) NOT NULL DEFAULT ''"
    )
    _ensure_column(
        "academy_asset_deliveries", "key_fetches", "INTEGER NOT NULL DEFAULT 0"
    )
    _ensure_column(
        "academy_asset_deliveries", "key_denied", "INTEGER NOT NULL DEFAULT 0"
    )
    _ensure_column(
        "academy_asset_deliveries", "last_key_at", "TIMESTAMP WITH TIME ZONE"
    )
    # Support desk. support_tickets/_messages/_events are brand-new tables,
    # so create_all builds them complete — but ai_settings already exists in
    # production and needs the two new columns added by hand.
    #   scope   — 'assistant' (the admin chat) vs 'support' (the desk). The
    #             existing row predates the column and must become
    #             'assistant', which the DEFAULT gives us.
    #   kb_text — admin-authored facts the auto-replier may state.
    _ensure_column(
        "ai_settings", "scope", "VARCHAR(16) NOT NULL DEFAULT 'assistant'"
    )
    _ensure_column("ai_settings", "kb_text", "TEXT NOT NULL DEFAULT ''")
    # registrations.attendance_confirmed_at — set when a registrant replies
    # to confirm their seat; null means they have not answered yet.
    _ensure_column(
        "registrations", "attendance_confirmed_at", "TIMESTAMP WITH TIME ZONE"
    )
    # courses session time — empty string means "not set"; the assistant is
    # told to ask rather than invent a time of day.
    _ensure_column("courses", "session_time_utc", "VARCHAR(5) NOT NULL DEFAULT ''")
    _ensure_column(
        "courses", "session_duration_minutes", "INTEGER NOT NULL DEFAULT 0"
    )
    # Session start on the instructor's own clock (2026-09). Backfilled from
    # session_time_utc so every existing session keeps its exact instant.
    _ensure_column("courses", "session_time_local", "VARCHAR(5) NOT NULL DEFAULT ''")
    _ensure_column(
        "courses", "session_timezone", "VARCHAR(64) NOT NULL DEFAULT 'America/New_York'"
    )
    _backfill_session_time_local()
    # Joining instructions for the live sessions (2026-09). Empty = no
    # meeting set, so the reminder job leaves the course alone.
    _ensure_column("courses", "meeting_info", "TEXT NOT NULL DEFAULT ''")
    # Certification tiers (2026-09). academy_advanced_certifications is a new
    # table (create_all builds it complete); the columns below land on tables
    # that already exist in production.
    json_empty_list = "'[]'::json" if engine.dialect.name == "postgresql" else "'[]'"
    _ensure_column("academy_products", "certificate_descriptor", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(
        "academy_products", "certificate_competencies",
        f"JSON NOT NULL DEFAULT {json_empty_list}",
    )
    _ensure_column(
        "academy_products", "advanced_cert_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"
    )
    _ensure_column(
        "academy_products", "advanced_cert_price_cents", "INTEGER NOT NULL DEFAULT 30000"
    )
    _ensure_column(
        "academy_advanced_certifications", "exam_item_codes",
        f"JSON NOT NULL DEFAULT {json_empty_list}",
    )
    # Fee waivers (2026-10). Existing rows get fee_status '' — settled at
    # registration — so nothing that is open today becomes "fee due".
    for column, ddl in (
        ("fee_status", "VARCHAR(8) NOT NULL DEFAULT ''"),
        ("waiver_reason", "VARCHAR(32) NOT NULL DEFAULT ''"),
        ("waiver_note", "TEXT NOT NULL DEFAULT ''"),
        ("waiver_requested_at", "TIMESTAMP WITH TIME ZONE"),
        ("waiver_decision", "VARCHAR(16) NOT NULL DEFAULT ''"),
        ("waiver_decided_at", "TIMESTAMP WITH TIME ZONE"),
        ("waiver_decided_by", "VARCHAR(320) NOT NULL DEFAULT ''"),
        ("waiver_admin_note", "TEXT NOT NULL DEFAULT ''"),
        ("fee_log", f"JSON NOT NULL DEFAULT {json_empty_list}"),
        # Oral examination on the instructor's calendar (2026-10). The
        # calendar settings themselves are a new table (create_all).
        ("calendar_event_id", "VARCHAR(256) NOT NULL DEFAULT ''"),
        ("booked_via", "VARCHAR(16) NOT NULL DEFAULT ''"),
        # The open paper kept on the server (2026-11-27): autosaved answers
        # and the record of every hand-in, refused or graded.
        ("exam_opened_at", "TIMESTAMP WITH TIME ZONE"),
        ("exam_draft", "JSON NOT NULL DEFAULT "
         + ("'{}'::json" if engine.dialect.name == "postgresql" else "'{}'")),
        ("exam_draft_saved_at", "TIMESTAMP WITH TIME ZONE"),
        ("exam_stale_alerted_at", "TIMESTAMP WITH TIME ZONE"),
        ("exam_log", f"JSON NOT NULL DEFAULT {json_empty_list}"),
        # The candidate's request for a different interview time (2026-12).
        ("postpone_requested_at", "TIMESTAMP WITH TIME ZONE"),
        ("postpone_reason", "TEXT NOT NULL DEFAULT ''"),
    ):
        _ensure_column("academy_advanced_certifications", column, ddl)
    # The admin's test booking on the oral-exam calendar (2026-10-18).
    for column, ddl in (
        ("test_event_id", "VARCHAR(256) NOT NULL DEFAULT ''"),
        ("test_event_start", "TIMESTAMP WITH TIME ZONE"),
        ("test_guest_email", "VARCHAR(320) NOT NULL DEFAULT ''"),
        ("test_meeting_url", "VARCHAR(500) NOT NULL DEFAULT ''"),
        ("test_event_link", "VARCHAR(1000) NOT NULL DEFAULT ''"),
    ):
        _ensure_column("academy_exam_calendar", column, ddl)
    _ensure_column("academy_orders", "kind", "VARCHAR(16) NOT NULL DEFAULT 'course'")
    _ensure_column("academy_quiz_items", "product_code", "VARCHAR(64) NOT NULL DEFAULT ''")
    _ensure_column("academy_quiz_attempts", "product_code", "VARCHAR(64) NOT NULL DEFAULT ''")
    for column, ddl in [
        ("tier", "VARCHAR(16) NOT NULL DEFAULT 'completion'"),
        ("status", "VARCHAR(16) NOT NULL DEFAULT 'issued'"),
        ("revoke_reason", "VARCHAR(300) NOT NULL DEFAULT ''"),
        ("course_title", "VARCHAR(200) NOT NULL DEFAULT ''"),
        ("signature_b64", "TEXT NOT NULL DEFAULT ''"),
        ("signature_fingerprint", "VARCHAR(24) NOT NULL DEFAULT ''"),
        ("pdf_sha256", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("pdf_key", "VARCHAR(128) NOT NULL DEFAULT ''"),
        ("preview_key", "VARCHAR(128) NOT NULL DEFAULT ''"),
        ("exam_date", "DATE"),
        ("exam_minutes", "INTEGER NOT NULL DEFAULT 0"),
        ("competencies", f"JSON NOT NULL DEFAULT {json_empty_list}"),
        ("email_sent_at", "TIMESTAMP WITH TIME ZONE"),
    ]:
        _ensure_column("academy_certificates", column, ddl)
    # academy_certificates cohort span — the live cohort an attendance
    # certificate records (printed as its held-on dates).
    _ensure_column("academy_certificates", "cohort_start", "DATE")
    _ensure_column("academy_certificates", "cohort_end", "DATE")
    # registrations.attended_at — a moderator's record that the registrant
    # attended the full live course (issues the Certificate of Attendance).
    _ensure_column("registrations", "attended_at", "TIMESTAMP WITH TIME ZONE")
    # registrations.phone — optional WhatsApp/phone, for when email fails.
    _ensure_column("registrations", "phone", "VARCHAR(40) NOT NULL DEFAULT ''")
    # academy_asset_blobs.content_type — the Office MIME types (an .xlsx
    # workbook, a .docx handout) are 65-71 characters; VARCHAR(64) refused
    # them.
    _widen_column("academy_asset_blobs", "content_type", 128)
    # email_log keeps a copy of each email (Resend deletes its own after 30
    # days), why a send failed, and the delivery status Resend reports.
    for column, ddl in (
        ("from_addr", "VARCHAR(320) NOT NULL DEFAULT ''"),
        ("reply_to", "VARCHAR(320) NOT NULL DEFAULT ''"),
        ("cc", "VARCHAR(640) NOT NULL DEFAULT ''"),
        ("bcc", "VARCHAR(640) NOT NULL DEFAULT ''"),
        ("body_html", "TEXT NOT NULL DEFAULT ''"),
        ("body_text", "TEXT NOT NULL DEFAULT ''"),
        ("attachments", "VARCHAR(1000) NOT NULL DEFAULT ''"),
        ("copy_source", "VARCHAR(16) NOT NULL DEFAULT ''"),
        ("error", "VARCHAR(500) NOT NULL DEFAULT ''"),
        ("delivery", "VARCHAR(32) NOT NULL DEFAULT ''"),
        ("delivery_checked_at", "TIMESTAMP WITH TIME ZONE"),
        ("delivery_detail", "VARCHAR(1000) NOT NULL DEFAULT ''"),
    ):
        _ensure_column("email_log", column, ddl)
    # Consulting (2026-11). The consult_* tables are new (create_all builds
    # them complete); these lines are for a database that already holds the
    # consult tables from before the settlement work added these columns.
    _ensure_column("consult_settings", "last_tick_at", "TIMESTAMP WITH TIME ZONE")
    _ensure_column("consult_settings", "tick_alert_at", "TIMESTAMP WITH TIME ZONE")
    _ensure_column("consult_bookings", "card_event_at", "TIMESTAMP WITH TIME ZONE")
    _ensure_column("consult_bookings", "owner_notified_at", "TIMESTAMP WITH TIME ZONE")
    _ensure_column("consult_bookings", "email_tries", "JSON")
    _ensure_column("consult_charges", "card_brand", "VARCHAR(32) NOT NULL DEFAULT ''")
    _ensure_column("consult_charges", "card_last4", "VARCHAR(8) NOT NULL DEFAULT ''")
    _ensure_column("consult_settings", "reminder_before_deadline_hours", "INTEGER NOT NULL DEFAULT 24")
    _ensure_column("consult_settings", "reminder_before_start_hours", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column("consult_bookings", "disputed_cents", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column("consult_bookings", "dispute_lost_cents", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column("consult_bookings", "dispute_state", "VARCHAR(16) NOT NULL DEFAULT ''")
    # Free calls from support links (2026-12): consult_invites is new
    # (create_all builds it); these two land on the existing bookings table.
    _ensure_column("consult_bookings", "complimentary", "BOOLEAN NOT NULL DEFAULT FALSE")
    _ensure_column("consult_bookings", "invite_id", "INTEGER")
    # Public assistant (2026-11). The chat_* tables are new (create_all builds
    # them complete); these lines are for a database that already holds them
    # from before retention and the admin test were added.
    _ensure_column("chat_settings", "retention_days", "INTEGER NOT NULL DEFAULT 90")
    _ensure_column("chat_settings", "last_purge_at", "TIMESTAMP WITH TIME ZONE")
    _ensure_column("chat_conversations", "admin_test", "BOOLEAN NOT NULL DEFAULT FALSE")
    _ensure_column("chat_conversations", "admin_email", "VARCHAR(320) NOT NULL DEFAULT ''")
    _ensure_column("software_licenses", "last_stripe_event_created", "INTEGER")


_run_column_migrations()


# Default day-by-day schedule for the legacy Gas Turbine course. Admins
# can override these any time via PATCH /api/admin/courses/{code}.
_DEFAULT_GAS_TURBINE_DAY_DATES = [
    "2026-05-16",
    "2026-05-17",
    "2026-05-23",
    "2026-05-24",
    "2026-05-30",
]


def _seed_default_course() -> None:
    """Ensure the legacy Gas Turbine Emissions Mapping course row exists.

    The Course table is new; existing Registration rows already reference
    settings.COURSE_CODE. Without this seed, the public /api/courses/{code}
    endpoint would 404 on first boot after the Course table lands.

    Also backfills day_dates for the seeded course if the row already exists
    but predates the day_dates column (i.e. came in as []). We never overwrite
    a non-empty admin-set list.
    """
    db = SessionLocal()
    try:
        existing = db.execute(
            select(Course).where(Course.code == settings.COURSE_CODE)
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                Course(
                    code=settings.COURSE_CODE,
                    title="Gas Turbine Emissions Mapping",
                    start_date=date(2026, 5, 15),
                    total_seats=settings.COURSE_CAPACITY,
                    status="open",
                    day_dates=list(_DEFAULT_GAS_TURBINE_DAY_DATES),
                )
            )
            db.commit()
            log.info("Seeded default course %s", settings.COURSE_CODE)
        elif not existing.day_dates:
            existing.day_dates = list(_DEFAULT_GAS_TURBINE_DAY_DATES)
            db.commit()
            log.info(
                "Backfilled day_dates on existing course %s",
                settings.COURSE_CODE,
            )
    finally:
        db.close()


_seed_default_course()


def _seed_software_products() -> None:
    """Ensure the software registry knows about Pro3DWorks and its Tauri installer.

    The registry replaces the old hardcoded KNOWN_PRODUCTS whitelist in
    routes/downloads.py; without this seed, telemetry from Pro3DWorks
    builds already in the wild would start 400ing after deploy. Idempotent
    — never overwrites admin edits to existing rows.
    """
    db = SessionLocal()
    try:
        seeds = [
            SoftwareProduct(
                slug="pro3dworks",
                name="Pro3DWorks",
                asset_path="/downloads/Pro3DWorks-Setup-x64.exe",
                latest_version="3.2.15",
            ),
            SoftwareProduct(
                slug="pro3dworks-installer",
                name="Pro3DWorks Desktop Installer (Windows x64)",
                asset_path="/downloads/Pro3DWorks-Setup-x64.exe",
                latest_version="3.2.15",
            ),
            SoftwareProduct(
                slug="pro3dworks-native-kit",
                name="Pro3DWorks Windows Native Kit",
                asset_path="/downloads/Pro3DWorks-Windows-Native-Kit.zip",
                latest_version="3.2.15",
            ),
        ]
        added = 0
        for row in seeds:
            existing = db.execute(
                select(SoftwareProduct).where(SoftwareProduct.slug == row.slug)
            ).scalar_one_or_none()
            if existing is None:
                db.add(row)
                added += 1
        if added:
            db.commit()
            log.info("Seeded %d software product row(s)", added)
    finally:
        db.close()


_seed_software_products()

# Academy content (products/modules/lessons/quiz items) is seeded from the
# JSON manifests bundled in app/data/. Idempotent — safe on every boot.
seed_academy()

@asynccontextmanager
async def _lifespan(_application: FastAPI):
    try:
        yield
    finally:
        await asyncio.to_thread(sim_host.shutdown)


app = FastAPI(
    title="ProReadyEngineer Training API",
    version="1.0.0",
    description="Registration + seat management for ProReadyEngineer training cohorts.",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,  # required so /api/admin/* cookies survive
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

_NO_STORE_EXACT = frozenset({"/api/academy/me"})
_NO_STORE_PREFIXES = (
    "/api/admin/",
    "/api/academy/auth/",
    "/auth/",
    "/api/software/",
    "/learning/",
    "/api/academy/checkout/",
    "/api/academy/offer/",
    "/api/academy/my-courses",
    "/api/academy/course/",
    "/api/academy/certification/",
    "/api/academy/advanced/",
    "/api/consult/free/",
)


def _is_sensitive_no_store_path(method: str, path: str) -> bool:
    if method == "GET" and path == "/api/software/plans":
        return False
    return path in _NO_STORE_EXACT or path.startswith(_NO_STORE_PREFIXES)


def _request_carries_auth(request: Request) -> bool:
    if request.headers.get("authorization"):
        return True
    cookies = request.cookies
    return bool(cookies.get("admin_session") or cookies.get("learner_session"))


def _install_no_store_headers(application: FastAPI) -> None:
    @application.middleware("http")
    async def _no_store_sensitive_responses(request: Request, call_next):  # noqa: ANN001
        response = await call_next(request)
        path = request.url.path
        if _is_sensitive_no_store_path(request.method, path) or _request_carries_auth(request):
            cc = response.headers.get("Cache-Control", "")
            cc_lower = cc.lower()
            is_private_slide_media = (
                (
                    path.startswith("/api/academy/slide-image/")
                    or path.startswith("/api/academy/slide-video/")
                )
                and "private" in cc_lower
            )
            if not is_private_slide_media:
                if "no-store" not in cc_lower:
                    response.headers["Cache-Control"] = "no-store"
                response.headers["Pragma"] = "no-cache"
        return response


# Cross-site request protection for the cookie sessions (see origin_guard.py).
install_origin_guard(app)
_install_no_store_headers(app)
# Signed tokens that travel in a URL are kept out of the access log.
install_access_log_filter()

_register_gate_handler(app)

app.include_router(seats_routes.router)
app.include_router(sim_routes.router)
app.include_router(sim_routes.admin_router)
app.include_router(activity_admin_routes.router)
app.include_router(traffic_admin_routes.router)
app.include_router(register_routes.router)
app.include_router(auth_routes.router)
app.include_router(admin_routes.router)
app.include_router(courses_routes.public_router)
app.include_router(courses_routes.admin_router)
app.include_router(reminders_routes.router)
app.include_router(delivery_routes.router)
app.include_router(delivery_routes.webhook_router)
app.include_router(interest_routes.public_router)
app.include_router(interest_routes.admin_router)
app.include_router(ai_routes.router)
app.include_router(downloads_routes.router)
app.include_router(software_routes.public_router)
app.include_router(software_routes.admin_router)
app.include_router(software_billing_routes.public_router)
app.include_router(software_billing_routes.admin_router)
app.include_router(stats_routes.router)
app.include_router(academy_routes.router)
app.include_router(certification_routes.router)
app.include_router(certification_admin_routes.router)
app.include_router(oral_exam_admin_routes.router)
app.include_router(exam_calendar_admin_routes.router)
app.include_router(checkout_routes.router)
app.include_router(payments_routes.router)
app.include_router(academy_admin_routes.router)
app.include_router(comms_routes.router)
app.include_router(support_routes.public_router)
app.include_router(support_routes.admin_router)
app.include_router(consult_routes.public_router)
app.include_router(consult_routes.admin_router)
app.include_router(chat_routes.public_router)
app.include_router(chat_routes.admin_router)
# Legacy contract for the standalone quiz apps. Mounted at /auth and
# /learning (no /api prefix) because that is what those apps already call.
app.include_router(compat_routes.auth_router)
app.include_router(compat_routes.learning_router)


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "proreadyengineer-training-api",
        "cohort": settings.COHORT_LABEL,
        "capacity": settings.COURSE_CAPACITY,
    }


@app.get("/healthz", tags=["meta"])
def healthz() -> dict:
    # Render sets RENDER_GIT_COMMIT on the running instance; surfacing it is
    # how a deploy is confirmed live without dashboard access.
    return {"ok": True, "commit": os.environ.get("RENDER_GIT_COMMIT", "")[:12]}
