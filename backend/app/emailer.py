"""Resend transactional email wrapper + outbound email log.

Kept intentionally thin — POSTs to Resend's /emails and /emails/batch
endpoints through one seam (_resend_post) so tests can fake the wire.
If the API key is unset (e.g. local dev), the would-have-been email is
logged and the send reports failure: a message that never left must not
read as delivered in broadcast counts or the admin comms log.

Every send can optionally record an EmailLog row (pass db=...); that log
is what GET /api/admin/comms/log serves.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from html import escape as escape_html, unescape
from typing import Callable, Optional, Sequence

import httpx
from sqlalchemy.orm import Session

from .config import get_settings
from .email_copies import redact_secrets
from .models import EmailLog

log = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"
RESEND_BATCH_URL = "https://api.resend.com/emails/batch"

# Resend's documented cap on items per /emails/batch call.
BATCH_CHUNK_SIZE = 100


def _resend_post(
    url: str, payload: dict | list, api_key: str
) -> Optional[httpx.Response]:
    """Single HTTP seam for every Resend call — tests monkeypatch this.

    Returns the response, or None on a network-level failure (callers
    treat None like a non-2xx status).
    """
    try:
        with httpx.Client(timeout=15.0) as client:
            return client.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        log.error("Resend network error: %s", exc)
        return None


def _log_email(
    db: Optional[Session],
    *,
    scope_kind: str,
    scope_code: str,
    audience: str,
    template: str,
    subject: str,
    recipient: str,
    ok: bool,
    provider_id: str = "",
    from_addr: str = "",
    reply_to: str = "",
    cc: str = "",
    bcc: str = "",
    html: str = "",
    text: str = "",
    attachments: Optional[list] = None,
    error: str = "",
) -> None:
    """Best-effort EmailLog write. Never raises — logging must not be the
    reason a send (or the request around it) fails.

    Keeps a copy of the email itself, so the admin can open it later
    (Resend deletes its own copies after 30 days), minus any sign-in token.
    """
    if db is None:
        return
    try:
        names = ", ".join(
            str(a.get("filename") or "attachment") for a in (attachments or []) if isinstance(a, dict)
        )
        db.add(
            EmailLog(
                scope_kind=scope_kind,
                scope_code=scope_code,
                audience=audience,
                template=template,
                subject=_redact(subject)[:500],
                recipient=recipient,
                ok=ok,
                provider_id=provider_id[:64],
                from_addr=(from_addr or "")[:320],
                reply_to=(reply_to or "")[:320],
                cc=(cc or "")[:640],
                bcc=(bcc or "")[:640],
                body_html=_redact(html or ""),
                body_text=_redact(text or ""),
                attachments=names[:1000],
                copy_source="sent" if (html or text) else "",
                error=_redact(error or "")[:500],
            )
        )
        db.commit()
    except Exception:
        log.exception("EmailLog write failed for recipient=%s", recipient)
        db.rollback()


# The manage link of a consulting booking carries its token as ?t=…; like a
# sign-in token, it is blanked in the copy kept in the email log.
_CONSULT_TOKEN_RE = re.compile(r"(/consult/booking/[A-Za-z0-9-]+\?t=)[A-Za-z0-9_\-]+")


def _redact(body: str) -> str:
    """What is kept of an email body: no sign-in token, no manage token."""
    return redact_secrets(_CONSULT_TOKEN_RE.sub(r"\1(hidden)", body or ""))


_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_END_RE = re.compile(r"</(p|div|tr|h1|h2|h3|table)>", re.I)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
# A label cell followed by its value cell: "Credential ID PRE-C-…", not
# "Credential IDPRE-C-…".
_CELL_END_RE = re.compile(r"</t[dh]>", re.I)
_HEAD_RE = re.compile(r"<(head|style|script|title)[^>]*>.*?</\1>", re.I | re.S)


def html_to_text(html: str) -> str:
    """A readable plain-text alternative derived from the HTML body.

    Not cosmetic. A multipart message scores better with spam filters than an
    HTML-only one, some corporate gateways strip HTML outright, and a screen
    reader or a text-mode client gets something usable. Link URLs are kept
    inline, because a text part whose call to action is the bare word "Open
    the course" is useless.
    """
    body = _HEAD_RE.sub(" ", html)
    # Keep the destination of every link — the label alone is not actionable.
    def _flatten_link(m: "re.Match[str]") -> str:
        href = m.group(1)
        label = _TAG_RE.sub("", m.group(2)).strip()
        bare = href[len("mailto:") :] if href.lower().startswith("mailto:") else href
        # "info@x.com (mailto:info@x.com)" is noise — only append the URL when
        # it actually tells the reader something the label doesn't.
        if not label or label == bare:
            return bare
        return f"{label} ({bare})"

    body = re.sub(
        r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        _flatten_link,
        body,
        flags=re.I | re.S,
    )
    body = _BR_RE.sub("\n", body)
    body = _CELL_END_RE.sub(" ", body)
    body = _BLOCK_END_RE.sub("\n\n", body)
    body = _TAG_RE.sub("", body)
    body = unescape(body)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in body.split("\n")]
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip()


def send_email(
    to: str,
    subject: str,
    html: str,
    *,
    reply_to: Optional[str] = None,
    bcc: Optional[str] = None,
    cc: Optional[str] = None,
    db: Optional[Session] = None,
    scope_kind: str = "system",
    scope_code: str = "",
    audience: str = "",
    template: str = "",
    headers: Optional[dict] = None,
    from_override: Optional[str] = None,
    text: Optional[str] = None,
    attachments: Optional[list] = None,
) -> bool:
    """Send one email via Resend. Returns True on 2xx, False otherwise.

    Failures are logged but NOT raised — registration success shouldn't
    depend on the email making it out. Admin notifications include the
    applicant's full payload so Bassam can follow up manually if the
    applicant's email bounces.

    When `db` is supplied, the outcome (including stubbed/failed sends)
    is recorded as an EmailLog row tagged with scope_kind/scope_code/
    audience/template — the raw material for the admin comms log.

    `headers` passes RFC-2822 headers straight through to Resend. The
    support desk uses it for Message-ID/In-Reply-To/References so a
    customer's reply threads back onto its ticket instead of opening a
    new one; nothing else needs it. `from_override` lets the support desk
    send as its own address while the rest of the platform keeps
    EMAIL_FROM, and `text` supplies a plain-text alternative part.
    `attachments` is a list of {"filename", "content" (base64)} dicts in
    Resend's own shape — certificates ride along as PDFs. `cc` is a visible
    copy (the recipient sees the address); `bcc` is not.
    """
    settings = get_settings()

    ok = False
    provider_id = ""
    error = ""
    sender = from_override or settings.EMAIL_FROM
    reply_addr = reply_to or settings.EMAIL_REPLY_TO or ""
    # Always send multipart. An explicit `text` wins (the support desk
    # passes the customer's own wording); otherwise derive one.
    body_text = text or html_to_text(html)

    if not settings.RESEND_API_KEY:
        # Deliberately False (changed 2026-08; used to fake success): a
        # send that never happened must not inflate broadcast counts or
        # show as delivered in the comms log.
        log.warning(
            "[email stub] RESEND_API_KEY unset; would have sent to=%s subject=%r",
            to,
            subject,
        )
        error = "Not sent: the email service key (RESEND_API_KEY) is not set on the server."
    else:
        payload: dict = {
            "from": sender,
            "to": [to],
            "subject": subject,
            "html": html,
        }
        if body_text:
            payload["text"] = body_text
        if reply_addr:
            payload["reply_to"] = reply_addr
        if bcc:
            payload["bcc"] = [bcc]
        if cc:
            # Visible copy — the certificate emails put the instructor on
            # cc so the learner sees he received it too.
            payload["cc"] = [cc]
        if headers:
            # Drop empties: Resend rejects a header whose value is null, and
            # an absent In-Reply-To is normal on the first mail of a thread.
            clean = {k: v for k, v in headers.items() if v}
            if clean:
                payload["headers"] = clean
        if attachments:
            payload["attachments"] = list(attachments)

        r = _resend_post(RESEND_URL, payload, settings.RESEND_API_KEY)
        if r is None:
            # network failure already logged by the seam
            error = "Not sent: Resend could not be reached (network error)."
        elif r.status_code >= 300:
            log.error(
                "Resend send failed: status=%s body=%s", r.status_code, r.text[:500]
            )
            error = f"Resend refused it (HTTP {r.status_code}): {_resend_error(r)}"
        else:
            ok = True
            try:
                provider_id = str((r.json() or {}).get("id") or "")
            except Exception:
                provider_id = ""

    _log_email(
        db,
        scope_kind=scope_kind,
        scope_code=scope_code,
        audience=audience,
        template=template,
        subject=subject,
        recipient=to,
        ok=ok,
        provider_id=provider_id,
        from_addr=sender,
        reply_to=reply_addr,
        cc=cc or "",
        bcc=bcc or "",
        html=html,
        text=body_text,
        attachments=attachments,
        error=error,
    )
    return ok


def _resend_error(r: httpx.Response) -> str:
    """Resend's own words for a refused send ({"message": …} or {"error": …})."""
    try:
        body = r.json()
    except ValueError:
        return (r.text or "")[:200]
    if isinstance(body, dict):
        msg = body.get("message") or body.get("error") or body.get("name") or ""
        if isinstance(msg, dict):
            msg = msg.get("message") or ""
        return str(msg)[:200]
    return ""


def send_broadcast(
    db: Session,
    recipients: Sequence[str],
    subject: str,
    html_builder: Callable[[str], str],
    scope: dict,
    reply_to: Optional[str] = None,
) -> tuple[int, list[str]]:
    """Send one subject to many recipients via Resend's batch endpoint.

    Why batch: the old notify path POSTed once per registrant, which is
    slow and rate-limit-prone at cohort size. Batch sends up to 100
    messages per call; each recipient still gets an individual message
    (their address alone in `to`) and an individual EmailLog row.

    If a batch POST fails outright, that chunk falls back to per-recipient
    send_email — a transient batch error degrades to the old behavior
    instead of dropping the broadcast. `html_builder(email)` produces the
    body per recipient so future templates can personalize; today's
    builders ignore the argument.

    `reply_to` overrides EMAIL_REPLY_TO for this broadcast. Broadcasts that
    ask a question ("confirm your attendance") pass the support desk address
    so the answers arrive as tickets instead of scattering into a personal
    inbox where nobody can count them.

    scope keys: scope_kind, scope_code, audience, template.
    Returns (sent_count, failed_addresses).
    """
    settings = get_settings()
    recipients = list(recipients)
    scope_kwargs = dict(
        scope_kind=scope.get("scope_kind", "system"),
        scope_code=scope.get("scope_code", ""),
        audience=scope.get("audience", ""),
        template=scope.get("template", ""),
    )

    sent = 0
    failed: list[str] = []

    def _fallback(chunk: list[str]) -> None:
        nonlocal sent
        for addr in chunk:
            if send_email(
                to=addr,
                subject=subject,
                html=html_builder(addr),
                db=db,
                reply_to=reply_to,
                **scope_kwargs,
            ):
                sent += 1
            else:
                failed.append(addr)

    if not settings.RESEND_API_KEY:
        _fallback(recipients)  # stub mode: logs every recipient as not sent
        return sent, failed

    for i in range(0, len(recipients), BATCH_CHUNK_SIZE):
        chunk = recipients[i : i + BATCH_CHUNK_SIZE]
        payload = []
        for addr in chunk:
            item: dict = {
                "from": settings.EMAIL_FROM,
                "to": [addr],
                "subject": subject,
                "html": html_builder(addr),
            }
            if reply_to or settings.EMAIL_REPLY_TO:
                item["reply_to"] = reply_to or settings.EMAIL_REPLY_TO
            payload.append(item)

        r = _resend_post(RESEND_BATCH_URL, payload, settings.RESEND_API_KEY)
        if r is None or r.status_code >= 300:
            log.error(
                "Resend batch failed (status=%s); falling back to single sends "
                "for %d recipients",
                "network" if r is None else r.status_code,
                len(chunk),
            )
            _fallback(chunk)
            continue

        ids: list = []
        try:
            ids = (r.json() or {}).get("data") or []
        except Exception:
            ids = []
        for idx, addr in enumerate(chunk):
            provider_id = ""
            if idx < len(ids) and isinstance(ids[idx], dict):
                provider_id = str(ids[idx].get("id") or "")
            item = payload[idx]
            _log_email(
                db,
                subject=subject,
                recipient=addr,
                ok=True,
                provider_id=provider_id,
                from_addr=item["from"],
                reply_to=item.get("reply_to", ""),
                html=item["html"],
                text=html_to_text(item["html"]),
                **scope_kwargs,
            )
            sent += 1

    return sent, failed


# -----------------------------------------------------------------------------
# Message templates
# -----------------------------------------------------------------------------
# Email is not a browser. Two rules here are not style preferences, they are the
# reason a real "your course is ready" email arrived unreadable:
#
#   1. EVERY piece of text carries its own explicit `color`. Gmail, Yahoo and
#      Outlook.com rewrite or drop the <body> element, so any colour inherited
#      from <body> is gone by the time the message renders — leaving the
#      client's default near-black text. On the old dark-navy card that was
#      black on navy: the greeting, the paragraph and the button label were
#      invisible, while the few elements that did set their own colour showed
#      up fine. Use the _p()/_kv_table() helpers below and it cannot recur.
#
#   2. The call-to-action is a table cell with a `bgcolor`, not an <a> with a
#      CSS gradient. Gradients are unsupported in most mail clients; the old
#      button fell back to a transparent background behind near-black label
#      text, on a dark card.
#
# The palette is light-on-white for the same reason: clients that auto-invert
# handle light designs far better than dark ones, and a light card cannot fail
# into dark-on-dark. Brand identity lives in the navy header band and the cyan
# eyebrow, both of which are solid colours every client can render.

FONT = (
    "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,"
    "'Helvetica Neue',sans-serif"
)
PAGE_BG = "#eef2f7"
CARD_BG = "#ffffff"
CARD_BORDER = "#e2e8f0"
BAND_BG = "#0f172a"
BAND_TEXT = "#ffffff"
EYEBROW = "#67e8f9"
HEADING = "#0f172a"
INK = "#334155"
MUTED = "#64748b"
LINK = "#0369a1"
BUTTON_BG = "#0e7490"
BUTTON_TEXT = "#ffffff"
FOOTER_BG = "#f8fafc"
SUPPORT_EMAIL = "info@proreadyengineer.com"


def _p(
    html: str,
    *,
    size: int = 15,
    color: str = INK,
    margin: str = "0 0 16px",
    weight: int = 400,
) -> str:
    """A paragraph that always states its own colour. See rule 1 above."""
    return (
        f'<p style="margin:{margin};font-family:{FONT};font-size:{size}px;'
        f'line-height:1.6;font-weight:{weight};color:{color};">{html}</p>'
    )


def _kv_table(rows: "list[tuple[str, str]]", *, size: int = 15) -> str:
    """Label/value rows — every cell states its own colour."""
    body = "".join(
        f'<tr>'
        f'<td style="padding:5px 18px 5px 0;font-family:{FONT};font-size:{size}px;'
        f'line-height:1.5;color:{MUTED};vertical-align:top;">{k}</td>'
        f'<td style="padding:5px 0;font-family:{FONT};font-size:{size}px;'
        f'line-height:1.5;color:{HEADING};vertical-align:top;">{v}</td>'
        f'</tr>'
        for k, v in rows
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:0 0 18px;border-collapse:collapse;">{body}</table>'
    )


def _link(url: str, label: str = "") -> str:
    return (
        f'<a href="{url}" style="color:{LINK};text-decoration:underline;'
        f'word-break:break-word;">{label or url}</a>'
    )


def _cta_button(label: str, url: str) -> str:
    """Bulletproof button: colour lives on the <td>, not in a CSS gradient.

    `bgcolor` as an attribute AND as a style is deliberate — Outlook reads the
    attribute, everything else reads the style, and if both are somehow lost
    the label is still dark-on-white rather than invisible, because the
    fallback colour below is never the card background.
    """
    return f"""\
      <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 24px;">
        <tr>
          <td align="center" bgcolor="{BUTTON_BG}" style="background-color:{BUTTON_BG};border-radius:8px;">
            <a href="{url}" style="display:inline-block;padding:14px 30px;font-family:{FONT};font-size:16px;font-weight:700;line-height:1;color:{BUTTON_TEXT};text-decoration:none;border-radius:8px;">{label}</a>
          </td>
        </tr>
      </table>"""


def _shell(eyebrow: str, heading: str, body_html: str, *, width: int = 560) -> str:
    """The one wrapper every outbound email uses.

    One shell rather than a copy per template: the dark-on-dark bug shipped
    because four near-identical wrappers had drifted, and a fix to one of them
    would not have reached the others.
    """
    safe_eyebrow = escape_html(eyebrow)
    safe_heading = escape_html(heading)
    return f"""\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{safe_heading}</title>
</head>
<body style="margin:0;padding:0;background-color:{PAGE_BG};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{PAGE_BG}" style="background-color:{PAGE_BG};margin:0;padding:0;width:100%;">
  <tr>
    <td align="center" style="padding:24px 12px;">
      <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="{width}" style="width:100%;max-width:{width}px;background-color:{CARD_BG};border:1px solid {CARD_BORDER};border-radius:12px;">
        <tr>
          <td bgcolor="{BAND_BG}" style="background-color:{BAND_BG};padding:18px 28px;border-radius:12px 12px 0 0;">
            <div style="font-family:{FONT};font-size:15px;font-weight:700;line-height:1.2;color:{BAND_TEXT};">ProReadyEngineer</div>
            <div style="font-family:{FONT};font-size:11px;font-weight:600;line-height:1.4;letter-spacing:0.16em;text-transform:uppercase;color:{EYEBROW};padding-top:5px;">{safe_eyebrow}</div>
          </td>
        </tr>
        <tr>
          <td style="padding:28px;">
            <h1 style="margin:0 0 18px;font-family:{FONT};font-size:22px;font-weight:700;line-height:1.3;color:{HEADING};">{safe_heading}</h1>
{body_html}
            {_p(f'Questions? Reply to this email or write to {_link("mailto:" + SUPPORT_EMAIL, SUPPORT_EMAIL)}.', size=13, color=MUTED, margin="24px 0 0")}
          </td>
        </tr>
        <tr>
          <td bgcolor="{FOOTER_BG}" style="background-color:{FOOTER_BG};border-top:1px solid {CARD_BORDER};padding:14px 28px;border-radius:0 0 12px 12px;font-family:{FONT};font-size:12px;line-height:1.5;color:{MUTED};">
            ProReadyEngineer &middot; Thermal Fluid Sciences &amp; AI
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>"""


def applicant_confirmation_html(
    full_name: str,
    course_title: str,
    cohort: str,
    price_display: str,
    payment_instructions: str,
) -> str:
    body = _p(
        f"We've received your registration for the <strong>{course_title}</strong> "
        f"cohort starting <strong>{cohort}</strong>."
    )
    if price_display:
        body += _kv_table([("Course fee", f"<strong>{price_display}</strong>")])
    body += _p(f"<strong>Next step:</strong> {payment_instructions}")
    body += _p(
        "Your seat is <strong>pending</strong> and counts toward the cohort only "
        "once payment clears. If the cohort fills before your payment arrives, "
        "we'll move you to the waitlist and refund any overlap."
    )
    heading = (
        f"Thanks, {full_name}. Your seat is pending"
        if full_name
        else "Your seat is pending"
    )
    return _shell("Registration received", heading, body)


def _fmt_date(d: date) -> str:
    """Format a date like 'May 15, 2026' — matches the COHORT_LABEL style."""
    if hasattr(d, "strftime") and hasattr(d, "day"):
        return d.strftime(f"%B {d.day}, %Y")
    return str(d)


def start_date_updated_html(
    course_title: str, old_start_date: date, new_start_date: date
) -> str:
    """Stock template auto-sent when an admin changes a course's start date."""
    body = _p("The start date for your cohort has been updated.")
    body += _kv_table(
        [
            ("Previous start", _fmt_date(old_start_date)),
            ("New start", f"<strong>{_fmt_date(new_start_date)}</strong>"),
        ]
    )
    body += _p(
        "No action is required from your side; your registration remains active. "
        "If the new schedule doesn't work for you, reply to this email and we'll "
        "sort it out."
    )
    return _shell("Start date updated", f"{course_title}: new start date", body)


_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def _meeting_block(meeting_info: str) -> str:
    """The admin's joining instructions, verbatim but safe and clickable.

    Escaped first (the text is admin-typed, but a pasted invite can carry
    angle brackets), then every http(s) URL becomes a link and line breaks
    are kept, so "click this link: https://meet.google.com/..." renders as
    the admin pasted it with the link live. A trailing ".", "," or ")" is
    left outside the link — invites end sentences with the URL.
    """
    lines = []
    for raw in meeting_info.strip().splitlines():
        text = escape_html(raw)
        out, pos = [], 0
        for m in _URL_RE.finditer(text):
            url = m.group(0)
            trail = ""
            while url and url[-1] in ".,;:)":
                trail = url[-1] + trail
                url = url[:-1]
            out.append(text[pos:m.start()])
            out.append(_link(url) + trail)
            pos = m.end()
        out.append(text[pos:])
        lines.append("".join(out) or "&nbsp;")
    body = "<br>".join(lines)
    return (
        f'<div style="margin:0 0 18px;padding:14px 16px;background-color:{FOOTER_BG};'
        f'border:1px solid {CARD_BORDER};border-radius:8px;font-family:{FONT};'
        f'font-size:15px;line-height:1.7;color:{HEADING};word-break:break-word;">'
        f"{body}</div>"
    )


def session_reminder_html(
    full_name: str,
    course_title: str,
    day: int,
    total_days: int,
    when_lines: "list[str]",
    meeting_info: str,
    lead_minutes: int,
) -> str:
    """Joining instructions, sent to confirmed registrants before a session.

    `when_lines` is the start time in UTC followed, when the registrant's
    location resolved to a time zone, by their own local time — the
    arithmetic is done by local_times.py, never here.
    """
    greeting = f"Hi {escape_html(full_name.split(' ')[0])}," if full_name.strip() else "Hi,"
    when = f"in about {lead_minutes} minutes" if lead_minutes != 60 else "in about an hour"
    body = _p(greeting)
    body += _p(
        f"<strong>{course_title}</strong> — Day {day} of {total_days} — starts {when}."
    )
    body += _kv_table([("Starts", "<br>".join(escape_html(line) for line in when_lines))])
    body += _p("Here is how to join:", margin="0 0 10px", weight=600, color=HEADING)
    body += _meeting_block(meeting_info)
    body += _p(
        "Please join a few minutes early so we can start on time. If the link "
        "does not open for you, reply to this email straight away.",
    )
    return _shell(
        f"Day {day} of {total_days} starts soon",
        f"{course_title}: joining instructions",
        body,
    )


def broadcast_html(course_title: str, body_html: str) -> str:
    """Wrap admin-composed HTML in a branded shell for course broadcasts.

    The colour is set on the wrapping div AND by the composer that produced
    body_html, because either one alone would leave some clients rendering the
    admin's own words in their default colour.
    """
    wrapped = (
        f'<div style="font-family:{FONT};font-size:15px;line-height:1.6;'
        f'color:{INK};">{body_html}</div>'
    )
    return _shell("Course update", course_title, wrapped, width=600)


def admin_notification_html(reg: dict, taken_after: int, capacity: int) -> str:
    body = _p(
        f"Seats held now: {taken_after} of {capacity} (paid and pending together). "
        "Mark the row paid from the Registrations tab once payment clears.",
        size=13,
        color=MUTED,
    )
    body += _kv_table([(str(k), escape_html(str(v))) for k, v in reg.items()], size=14)
    return _shell("New registration", "New registration (pending)", body)


# -----------------------------------------------------------------------------
# Academy templates
# -----------------------------------------------------------------------------
# Same shell as the cohort emails above, so a buyer who has also registered for
# a live course sees one consistent sender identity.


def login_link_html(full_name: str, link: str, minutes: int) -> str:
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        "Here's your sign-in link. It works once and expires in "
        f"<strong>{minutes} minutes</strong>.",
        margin="0 0 22px",
    )
    body += _cta_button("Sign in to your courses", link)
    body += _p(
        "If the button doesn't work, paste this into your browser:<br>"
        f"{_link(link)}",
        size=13,
        color=MUTED,
    )
    body += _p(
        "Didn't ask for this? You can ignore this email; nobody can sign in "
        "without the link above.",
        size=13,
        color=MUTED,
        margin="0",
    )
    return _shell("Sign in", "Your sign-in link", body)


def purchase_welcome_html(
    full_name: str, course_title: str, link: str, minutes: int,
    bank_pending: bool = False,
) -> str:
    greeting = f"Welcome aboard, {escape_html(full_name)}." if full_name else "Welcome aboard."
    body = _p(greeting)
    body += _p(
        f"Your payment for <strong>{course_title}</strong> went through and your "
        "access is live. It's yours for good; there's no subscription and no "
        "expiry date.",
        margin="0 0 22px",
    )
    body += _cta_button("Start the course", link)
    body += _p(
        f"That link signs you in and expires in {ttl_phrase(minutes * 60)}. After that, "
        "request a fresh one any time from the sign-in page, same email "
        "address, no password to remember.",
        size=13,
        color=MUTED,
    )
    body += _p("What's inside:", weight=700, margin="0 0 8px")
    body += _p(
        "Recorded sessions you can work through at your own pace, the slide decks "
        "and design spreadsheets, the interactive labs, and the module quizzes. "
        "Each module unlocks the next once you clear its check, and your progress "
        "is saved as you go.",
        size=14,
    )
    if bank_pending:
        # ACH: the debit is initiated but unconfirmed for a few business days.
        # Access is provisional; academy.settlement_ok pulls it if the payment
        # never clears, and _payment_failed emails them if the bank says no.
        body += f"""\
      <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="margin:0 0 16px;">
        <tr>
          <td bgcolor="#fffbeb" style="background-color:#fffbeb;border:1px solid #fcd34d;border-radius:8px;padding:12px 14px;font-family:{FONT};font-size:13px;line-height:1.6;color:#92400e;">
            One note: you paid by bank transfer, which takes a few business days
            to clear. Your access is active now and will be fully confirmed once
            the payment clears, and there is nothing more for you to do. If it doesn't go
            through, we'll email you right away.
          </td>
        </tr>
      </table>"""
    return _shell(
        "Bank payment processing" if bank_pending else "Payment confirmed",
        "You're in",
        body,
    )


def ttl_phrase(seconds: int) -> str:
    """'30 minutes', '2 hours', '7 days' — for 'this link expires in …'."""
    if seconds >= 86400 and seconds % 86400 == 0:
        n = seconds // 86400
        return f"{n} day" + ("" if n == 1 else "s")
    if seconds >= 3600 and seconds % 3600 == 0:
        n = seconds // 3600
        return f"{n} hour" + ("" if n == 1 else "s")
    n = max(1, seconds // 60)
    return f"{n} minute" + ("" if n == 1 else "s")


def enrollment_granted_html(
    full_name: str, course_title: str, link: str, valid_for: str = ""
) -> str:
    """Access provisioned for someone — a paid cohort seat or an admin grant.

    `valid_for` is the link lifetime as words ("7 days"); when given, the
    footer says so instead of leaving the reader to discover an expired link.
    """
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"You've been given access to <strong>{course_title}</strong> on the "
        "ProReadyEngineer training platform.",
        margin="0 0 22px",
    )
    body += _cta_button("Open the course", link)
    lifetime = f" and works for the next {valid_for}" if valid_for else ""
    body += _p(
        f"This link signs you in once{lifetime}. After that, request a new one any "
        "time from the sign-in page using this same email address.",
        size=13,
        color=MUTED,
        margin="0",
    )
    return _shell("Access granted", "Your course is ready", body)


def course_offer_html(
    full_name: str,
    course_title: str,
    price_display: str,
    list_price_display: str,
    link: str,
    expires_display: str,
    note: str = "",
) -> str:
    """A private price on a course for one buyer, with the link to pay it.

    The link works only for this email address and only once; the page it
    opens shows the same price before sending them to the card form.
    """
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Here is your personal price for <strong>{escape_html(course_title)}</strong>.",
        margin="0 0 16px",
    )
    if note:
        body += _p(escape_html(note), color=MUTED, size=14)
    rows = [("Course", escape_html(course_title)),
            ("Your price", f"<strong>{price_display}</strong>")]
    if list_price_display:
        rows.append(("Regular price", list_price_display))
    rows.append(("Valid until", escape_html(expires_display)))
    body += _kv_table(rows, size=14)
    body += _cta_button("See the offer and pay", link)
    body += _p(
        "The link is for this email address only and works once. After payment you "
        "get a sign-in link straight away; lifetime access, no subscription.",
        size=13,
        color=MUTED,
        margin="0",
    )
    return _shell("Private offer", f"Your price for {course_title}", body)


def payment_receipt_html(
    full_name: str, course_title: str, amount_display: str, reference: str
) -> str:
    """Receipt for a live-cohort seat paid online (PayPal or Stripe)."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    rows = [("Course", course_title)]
    if amount_display:
        rows.append(("Amount", f"<strong>{amount_display}</strong>"))
    if reference:
        rows.append(("Reference", reference))

    body = _p(greeting)
    body += _p(
        f"Your payment for <strong>{course_title}</strong> went through and your "
        "seat is now <strong>confirmed</strong>."
    )
    body += _kv_table(rows)
    body += _p(
        "Keep this email as your receipt. We'll follow up with the joining "
        "details and schedule before the course begins.",
        margin="0",
    )
    return _shell("Payment received", "Your seat is confirmed", body)


def settlement_failed_html(
    full_name: str, course_title: str, course_url: str
) -> str:
    """Recorded product: the bank debit never cleared — access is paused."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Your bank payment for <strong>{course_title}</strong> didn't clear, so "
        "your course access is paused for now. Your progress is saved; nothing "
        "is lost."
    )
    body += _p(
        "To get back in, pay by card from the course page (it takes a minute and "
        "access is restored instantly), or simply reply to this email and we'll "
        "sort it out and reinstate you.",
        margin="0 0 22px",
    )
    body += _cta_button("Pay by card", course_url)
    body += _p(
        f"Course page: {_link(course_url)}", size=13, color=MUTED, margin="0"
    )
    return _shell("Payment issue", "Your bank payment didn't clear", body)


def live_bank_failed_html(
    full_name: str, course_title: str, course_url: str
) -> str:
    """Live cohort seat: the bank debit never cleared — the seat is still held."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Your bank payment for <strong>{course_title}</strong> didn't clear. "
        "Don't worry: <strong>your seat is still held</strong> for you."
    )
    body += _p(
        "To confirm it, pay by card from the course page, or reply to this email "
        "and we'll arrange another way to settle it.",
        margin="0 0 22px",
    )
    body += _cta_button("Pay by card", course_url)
    body += _p(
        f"Course page: {_link(course_url)}", size=13, color=MUTED, margin="0"
    )
    return _shell("Payment issue", "Your bank payment didn't clear", body)


def settlement_failed_admin_html(
    buyer_email: str, course_title: str, detail: str
) -> str:
    """Owner heads-up when a bank payment fails or times out unconfirmed."""
    body = _p("A bank (ACH) payment did not clear.")
    body += _kv_table(
        [("Buyer", buyer_email), ("Course", course_title), ("Outcome", detail)],
        size=14,
    )
    body += _p(
        "The buyer has been emailed with card-payment and contact options.",
        size=13,
        color=MUTED,
        margin="0",
    )
    return _shell("Payments", "Bank payment failed", body)


def payment_needs_owner_html(
    *,
    provider: str,
    reference: str,
    buyer: str,
    item: str,
    amount_display: str,
    problem: str,
    what_to_do: str,
) -> str:
    """Owner heads-up: money arrived and nothing was delivered for it."""
    esc = escape_html
    body = _p("A payment went through, but the site could not deliver what it was for.")
    body += _kv_table(
        [
            ("Buyer", esc(buyer or "not stated")),
            ("Paid for", esc(item or "not stated")),
            ("Amount", esc(amount_display)),
            ("Paid with", esc(provider)),
            ("Reference", esc(reference)),
            ("What happened", esc(problem)),
        ],
        size=14,
    )
    body += _p(f"<strong>What to do:</strong> {esc(what_to_do)}")
    return _shell("Payments", "Payment received, nothing delivered", body)


# -----------------------------------------------------------------------------
# Certification
# -----------------------------------------------------------------------------

_TIER_TITLES = {
    "completion": "Certificate of Completion",
    "verified": "Certificate of Verified Competency",
    "attendance": "Certificate of Attendance",
}


def sender_as(display_name: str, mailbox: str = "") -> str:
    """A sender on EMAIL_FROM's verified domain under a different name.

    The certificate emails go out as the instructor rather than as the
    platform: the learner has just finished his course and the note is his.
    `mailbox` replaces the local part (bassam@…) — needed, not cosmetic: the
    support desk already sends from info@, and a mail client that has that
    address on file shows its saved contact name ("ProReadyEngineer Support")
    whatever display name the message carries. The domain stays the verified
    one, so DKIM/SPF alignment is unchanged.
    """
    configured = get_settings().EMAIL_FROM
    m = re.search(r"<([^>]+)>", configured)
    address = m.group(1) if m else configured.strip()
    if mailbox and "@" in address:
        address = f"{mailbox}@{address.split('@', 1)[1]}"
    name = display_name.replace('"', "").strip()
    return f'"{name}" <{address}>' if name else configured


def first_name(full_name: str) -> str:
    """'Ada Lovelace' -> 'Ada'; 'Eng. Ahmed Ali' -> 'Ahmed'; '' -> ''."""
    for token in (full_name or "").split():
        if not token.endswith("."):
            return token
    return ""


def examined_tier_rows(offer: dict) -> "list[tuple[str, str]]":
    """The facts of the Certificate of Verified Competency as the course page
    publishes them — one table for every email that offers the tier."""
    n = offer.get("exam_item_count") or 0
    written = (
        f"{n} analysis-level questions, taken from your course page. "
        if n else "Analysis-level questions, taken from your course page. "
    ) + f"Pass mark {offer['exam_threshold_pct']:g}%, {offer['exam_max_attempts']} attempts."
    rows = [
        ("Written examination", written),
        (
            "Oral examination",
            f"{offer['interview_minutes']} minutes, live and one-on-one with me by "
            "video, scheduled around your time zone. Questions without notice, "
            "design cases not covered in the material, reasoning out loud.",
        ),
        (
            "Certificate",
            "Signed by me after the examination, naming every key principle you "
            "demonstrated. Digitally signed, publicly verifiable, LinkedIn-ready.",
        ),
    ]
    if offer.get("price_display"):
        rows.append(
            (
                "Fee",
                f"<strong>{offer['price_display']}</strong>. It pays for the "
                "examination, not the outcome; if mastery is not shown the first "
                "time, one complimentary re-examination is offered after a study "
                "period.",
            )
        )
    return rows


def examined_tier_invitation_html(
    full_name: str,
    course_title: str,
    offer: dict,
    *,
    instructor_name: str,
    instructor_credentials: str,
    instructor_title: str,
) -> str:
    """The instructor's note to a finisher whose course opened the examined
    tier after their Certificate of Completion was issued (their completion
    email could only offer to request it): the examination is open now, with
    the same facts and the same button as the completion email."""
    name_raw = first_name(full_name)
    name = escape_html(name_raw)
    body = _p(f"Dear {name}," if name else "Dear learner,")
    body += _p(
        f"When you completed <strong>{course_title}</strong>, I mentioned the second "
        "credential I offer on it, the <strong>Certificate of Verified Competency</strong> — "
        "the one a hiring manager can trust, because it is examined rather than completed. "
        "Its examination is now open, and your Certificate of Completion is the "
        "prerequisite, so you can register whenever you are ready. Here is what it involves:"
    )
    body += _kv_table(examined_tier_rows(offer))
    body += _p(
        "Getting started takes a minute. The button below opens the examination section "
        "of your course page; register there and the written examination opens "
        "immediately. " + _booking_sentence(offer)
    )
    body += _cta_button("Book my examination", offer["booking_url"])
    body += _p(
        "There is no deadline on this. Your course access and your Certificate of "
        "Completion are yours either way.",
        size=13,
        color=MUTED,
    )
    body += _p(
        "With best regards,<br>"
        f"<strong>{instructor_name}</strong><br>"
        f"{instructor_credentials}<br>"
        f"{instructor_title}",
        margin="26px 0 0",
    )
    return _shell("Certificate of Verified Competency", "Your examination is open", body)


def certificate_issued_html(
    full_name: str,
    course_title: str,
    tier: str,
    code: str,
    verify_url: str,
    dashboard_url: str,
    *,
    instructor_name: str,
    instructor_credentials: str,
    instructor_title: str,
    mastery_threshold_pct: float,
    offer: Optional[dict] = None,
) -> str:
    """The certificate is attached as a PDF; this is the instructor's note.

    Written in the first person and sent under his name (see `sender_as`),
    with him on cc. `offer` — present for a completion certificate unless the
    learner already holds the examined tier — carries the facts the course
    page publishes about the Certificate of Verified Competency (price,
    written exam size and pass mark, oral exam length). When the tier is open
    on the course (`bookable`), the button opens the examination card on the
    learner's course page; when it is not open yet, the button starts an
    email asking the instructor to open it — never a link to a dead end:
      {bookable, price_display, exam_item_count, exam_threshold_pct,
       exam_max_attempts, interview_minutes, booking_url, request_mailto}
    """
    name_raw = first_name(full_name)
    name = escape_html(name_raw)
    greeting = f"Dear {name}," if name else "Dear learner,"
    title = _TIER_TITLES.get(tier, "Certificate")
    body = _p(greeting)

    if tier == "verified":
        body += _p(
            f"You were examined live, one-on-one, and you demonstrated a verified "
            f"command of <strong>{course_title}</strong>. Your "
            f"<strong>{title}</strong> is attached, signed by me; it lists each "
            "principle you were examined on. My sincere congratulations."
        )
    elif tier == "attendance":
        body += _p(
            f"Thank you for attending <strong>{course_title}</strong> live. I appreciate "
            "the time you gave it and your engagement throughout."
        )
        body += _p(
            f"Your <strong>{title}</strong> is attached as a PDF, issued in your name and "
            "digitally signed. It records your attendance and the topics the course "
            "covered, and anyone can verify it in seconds:"
        )
    else:
        body += _p(
            f"You have completed every lesson of <strong>{course_title}</strong> and "
            f"passed every module evaluation and mastery check at the "
            f"{mastery_threshold_pct:g}% threshold. That is the whole programme, and "
            "I know what it takes. Well done."
        )
        body += _p(
            f"Your <strong>{title}</strong> is attached as a PDF. It is issued in your "
            "name and digitally signed, and anyone can verify it in seconds:"
        )
    body += _kv_table(
        [
            ("Credential ID", f"<strong>{code}</strong>"),
            ("Verify at", _link(verify_url)),
        ]
    )
    body += _p(
        f"From {_link(dashboard_url, 'your course page')} you can download the PDF "
        "again, add the credential to your LinkedIn profile in one click, or share it."
    )

    if tier == "attendance":
        body += (
            f'<hr style="border:0;border-top:1px solid {CARD_BORDER};margin:26px 0 22px;">'
        )
        body += _p(
            "Two ways to take it further, if you want them", size=17, weight=700,
            color=HEADING, margin="0 0 10px",
        )
        body += _p(
            "<strong>Step two — the Certificate of Completion.</strong> Work through the "
            "recorded course on your own time. When you have completed every lesson and "
            f"passed every module evaluation and mastery check at the {mastery_threshold_pct:g}% "
            "threshold, your Certificate of Completion is issued automatically — a stronger "
            "credential, because it says you were assessed, not only present."
        )
        body += _cta_button("Open my course", dashboard_url)
        if offer:
            fee = f" The fee is {offer['price_display']}." if offer.get("price_display") else ""
            body += _p(
                "<strong>Step three — the Certificate of Verified Competency.</strong> After "
                "you complete the course, you can choose to be examined by me: a written "
                "examination followed by a live, one-on-one oral examination by video. It is "
                "the credential a hiring manager can trust, because it is examined rather than "
                f"completed.{fee} You do not need to decide now — it opens once you have "
                "completed the course.",
                size=13, color=MUTED,
            )
        body += _p(
            "There is no deadline on either of these. Your Certificate of Attendance is "
            "yours to keep regardless.",
            size=13, color=MUTED,
        )
    elif offer:
        body += (
            f'<hr style="border:0;border-top:1px solid {CARD_BORDER};margin:26px 0 22px;">'
        )
        body += _p(
            "The next step, if you want it: the "
            "<strong>Certificate of Verified Competency</strong>",
            size=17,
            weight=700,
            color=HEADING,
            margin="0 0 10px",
        )
        body += _p(
            "You now hold the prerequisite for the second credential I offer on this "
            "course — the one a hiring manager can trust, because it is examined "
            "rather than completed. Here is what it involves:"
        )
        body += _kv_table(examined_tier_rows(offer))
        if offer.get("bookable"):
            body += _p(
                "Getting started takes a minute. The button below opens the examination "
                "section of your course page; register there and the written examination "
                "opens immediately. " + _booking_sentence(offer)
            )
            body += _cta_button("Book my examination", offer["booking_url"])
        else:
            body += _p(
                "The examined tier opens on each course once its first learners complete "
                "it — which is now you. If you would like to sit it, press the button below "
                "(or simply reply to this email) and I will open the examination for you and "
                "send you the link to register."
            )
            body += _cta_button("Request my examination", offer["request_mailto"])
        body += _p(
            "There is no deadline on this. Your course access and your Certificate of "
            "Completion are yours either way.",
            size=13,
            color=MUTED,
        )

    body += _p(
        "With my congratulations,<br>"
        f"<strong>{instructor_name}</strong><br>"
        f"{instructor_credentials}<br>"
        f"{instructor_title}",
        margin="26px 0 0",
    )
    heading = f"Congratulations, {name_raw}" if name_raw else "Congratulations"
    return _shell(title, heading, body)


# -----------------------------------------------------------------------------
# Learner requests (start over / completion marks / answer key)
# -----------------------------------------------------------------------------

def learner_request_admin_html(
    *,
    kind: str,
    learner_name: str,
    learner_email: str,
    course_title: str,
    note: str,
    progress: dict,
    cohort: Optional[dict],
    review_url: str,
    request_id: int,
) -> str:
    """To the owner. States what the learner asks and where they stand, and
    sends him to the admin panel to decide — the email itself approves
    nothing."""
    who = f"{escape_html(learner_name)} ({escape_html(learner_email)})" if learner_name else escape_html(learner_email)
    if kind == "completion":
        ask = (
            f"{who} asks you to mark every requirement of <strong>{escape_html(course_title)}"
            "</strong> as completed so the Certificate of Completion can be issued — "
            "there was an issue with the site that made them lose their answers."
        )
        heading = "A learner asks for completion marks"
    else:
        ask = (
            f"{who} asks for the answer key of <strong>{escape_html(course_title)}</strong> — "
            "every module evaluation and mastery check with answers and explanations, as a PDF."
        )
        heading = "A learner asks for the answer key"
    body = _p(ask)
    if note:
        body += _p(f"Their note: <em>{escape_html(note)}</em>")
    standing = (
        f"{progress.get('lessons_done', 0)} of {progress.get('lessons_total', 0)} lessons · "
        f"{progress.get('sets_passed', 0)} of {progress.get('sets_total', 0)} evaluations and "
        f"mastery checks passed"
        + (" · course complete" if progress.get("complete") else "")
    )
    if cohort:
        how = "Live-cohort registrant"
        if cohort.get("course_title"):
            how += f" — {escape_html(cohort['course_title'])}"
        how += f" ({escape_html(cohort.get('registration_status', ''))}"
        how += ", attendance confirmed)" if cohort.get("attendance_confirmed") else ")"
    else:
        how = "Self-study access (no live-cohort registration on file)"
    body += _kv_table(
        [
            ("Request", f"#{request_id}"),
            ("Standing", standing),
            ("Access", how),
        ]
    )
    body += _p(
        "Approve or decline in the admin panel. Approving a completion request marks every "
        "lesson and evaluation complete and issues the certificate at once; approving an "
        "answer-key request emails the PDF to the learner. A decline sends them your note."
    )
    body += _cta_button("Review the request", review_url)
    return _shell("Learner request", heading, body)


def request_approved_awaiting_name_html(full_name: str, course_title: str, dashboard_url: str) -> str:
    greeting = f"Hi {escape_html(first_name(full_name))}," if first_name(full_name) else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Your request was approved: every requirement of <strong>{escape_html(course_title)}"
        "</strong> is now marked complete. One thing is missing before your Certificate of "
        "Completion can be issued — the name to print on it."
    )
    body += _p("Add it on your course page and the certificate is issued and emailed immediately.")
    body += _cta_button("Add my name and get my certificate", dashboard_url)
    return _shell("Request approved", "Your requirements are marked complete", body)


def answer_key_html(full_name: str, course_title: str) -> str:
    greeting = f"Hi {escape_html(first_name(full_name))}," if first_name(full_name) else "Hi,"
    body = _p(greeting)
    body += _p(
        f"As you requested, the answer key for <strong>{escape_html(course_title)}</strong> is "
        "attached: every module evaluation and mastery check, with the answer to each item and "
        "the explanation where one is recorded."
    )
    body += _p(
        "It is prepared for you personally, for your own study. Please do not share or "
        "forward it.",
        size=13,
        color=MUTED,
    )
    return _shell("Answer key", "Your answer key is attached", body)


def request_declined_html(full_name: str, course_title: str, what: str, note: str) -> str:
    greeting = f"Hi {escape_html(first_name(full_name))}," if first_name(full_name) else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Your request for {escape_html(what)} on <strong>{escape_html(course_title)}</strong> "
        "was not approved."
    )
    if note:
        body += _p(f"From the instructor: <em>{escape_html(note)}</em>")
    body += _p("If you think something was missed, reply to this email and say what happened.")
    return _shell("Learner request", f"About your request for {what}", body)


def _booking_sentence(offer: dict) -> str:
    """How the oral examination gets booked, in the instructor's voice."""
    if offer.get("self_booking"):
        return (
            "When you pass it, you pick one of my open times for the oral examination, and "
            "the calendar invitation with the video link arrives at once."
        )
    return "When you pass it, you propose three windows that suit you, and I confirm one and send the meeting link."


def _advanced_next_steps(self_booking: bool = False) -> str:
    if self_booking:
        middle = (
            "2. Book a 60-minute time for your live oral examination from the instructor's "
            "open calendar.<br>"
            "3. The calendar invitation with the video link arrives at once.<br>"
        )
    else:
        middle = (
            "2. Propose three 60-minute windows for your live oral examination.<br>"
            "3. Your examiner confirms one and sends the meeting link.<br>"
        )
    return (
        "1. Pass the advanced written examination from your course page.<br>"
        + middle
        + "4. After the examination, a pass issues your signed Certificate of Verified Competency."
    )


_ADVANCED_NEXT_STEPS = _advanced_next_steps(False)


def _advanced_retake_footnote(paid: bool = True) -> str:
    lead = "The fee pays for the examination, not the outcome. " if paid else ""
    return _p(
        f"{lead}If you do not demonstrate mastery at the first session, one "
        "complimentary re-examination is offered after a study period.",
        size=13,
        color=MUTED,
        margin="0",
    )


def advanced_purchased_html(
    full_name: str, course_title: str, exam_url: str, price_display: str,
    *, self_booking: bool = False,
) -> str:
    """Registration confirmed. With no price this is a complimentary place
    the instructor opened — it must not thank anyone for a payment."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    if price_display:
        body += _p(
            f"Thank you. Your payment for the <strong>instructor-examined "
            f"certification</strong> in <strong>{course_title}</strong> went through."
        )
    else:
        body += _p(
            f"The instructor has opened the <strong>instructor-examined "
            f"certification</strong> in <strong>{course_title}</strong> for you, "
            "at no charge."
        )
    body += _p("<strong>What happens next</strong>", margin="0 0 8px")
    body += _p(_advanced_next_steps(self_booking), margin="0 0 22px")
    if price_display:
        body += _kv_table([("Amount", price_display)])
    body += _cta_button("Start the written examination", exam_url)
    body += _advanced_retake_footnote(paid=bool(price_display))
    return _shell("Instructor-examined certification", "You're registered for the examination", body)


def advanced_exam_passed_html(
    full_name: str, course_title: str, score: float | None, slots_url: str, fee_due_display: str = "",
    *, self_booking: bool = False,
) -> str:
    """`score` None: the instructor recorded the pass himself (no graded paper)."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    if score is None:
        body += _p(
            f"Your instructor has recorded the advanced written examination for "
            f"<strong>{course_title}</strong> as <strong>passed</strong>. "
            "The next step is your live oral examination."
        )
    else:
        body += _p(
            f"You passed the advanced written examination for <strong>{course_title}</strong> "
            f"with <strong>{score:g}%</strong>. The next step is your live oral examination."
        )
    if fee_due_display:
        # The instructor let them start before paying: the fee is due now.
        body += _p(
            f"Your <strong>{fee_due_display}</strong> examination fee is due before you "
            "book: pay it from your course page, then "
            + ("pick one of the instructor's open 60-minute times; the calendar invitation "
               "with the video link arrives at once." if self_booking else
               "propose three 60-minute windows that suit you. Your examiner will confirm "
               "one and you will receive the meeting link by email."),
            margin="0 0 22px",
        )
        body += _cta_button("Pay and book your interview", slots_url)
    else:
        if self_booking:
            body += _p(
                "From your course page, pick one of the instructor's open 60-minute times. "
                "The calendar invitation with the video link arrives at once.",
                margin="0 0 22px",
            )
            body += _cta_button("Book your interview time", slots_url)
        else:
            body += _p(
                "From your course page, propose three 60-minute windows that suit you. "
                "Your examiner will confirm one and you will receive the meeting link by email.",
                margin="0 0 22px",
            )
            body += _cta_button("Propose your interview times", slots_url)
    return _shell("Written examination passed", "Now book your oral examination", body)


def advanced_slots_admin_html(
    learner_name: str, learner_email: str, course_title: str,
    slots_lines: "list[str]", note: str, admin_url: str,
) -> str:
    body = _p(
        f"<strong>{escape_html(learner_name or learner_email)}</strong> ({escape_html(learner_email)}) passed the "
        f"written examination for <strong>{course_title}</strong> and proposed these "
        "windows for the live oral examination:"
    )
    body += _p("<br>".join(slots_lines), margin="0 0 18px")
    if note:
        body += _p(f"Note from the candidate: <em>{escape_html(note)}</em>")
    body += _cta_button("Confirm a slot in the admin panel", admin_url)
    return _shell("Oral examination requested", "A candidate is waiting for a time", body)


def advanced_scheduled_html(
    full_name: str, course_title: str, when_lines: "list[str]", meeting_url: str,
    minutes: int, interview_no: int, dashboard_url: str,
    *, invite_from: str = "", moved: bool = False,
) -> str:
    """The booking, to the candidate. `invite_from`: the examination is on
    the instructor's Google Calendar and Google has sent the invitation from
    that address (no .ics attached then). `moved`: a new time for an
    examination that was already booked."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    what = "re-examination" if interview_no > 1 else "oral examination"
    if moved:
        body += _p(
            f"Your live {what} for <strong>{course_title}</strong> has moved to a new time."
        )
    else:
        body += _p(
            f"Your live {what} for <strong>{course_title}</strong> is confirmed."
        )
    body += _kv_table(
        [("When", "<br>".join(when_lines)), ("Duration", f"{minutes} minutes"),
         ("Meeting link", _link(meeting_url) if meeting_url
          else ("In the calendar invitation" if invite_from else "Sent separately"))]
    )
    if invite_from:
        body += _p(
            f"A calendar invitation from {escape_html(invite_from)} is on its way: accept it "
            "and the examination is in your calendar with the link."
        )
    body += _p(
        "Please join from a quiet place with your camera on. You will be asked to "
        "show a photo ID at the start. Questions are asked without notice and you "
        "may be given design cases not covered in the course. Think aloud; the "
        "reasoning is what is being examined.",
    )
    if meeting_url:
        body += _cta_button("Join the examination", meeting_url)
    body += _p(f"Your course page: {_link(dashboard_url)}", size=13, color=MUTED, margin="0")
    heading = "Your examination has a new time" if moved else "Your examination is booked"
    return _shell("Oral examination confirmed", heading, body)


def advanced_released_html(
    full_name: str, course_title: str, dashboard_url: str,
    *, interview_no: int = 1, self_booking: bool = False,
    note: str = "", invitation_cancelled: bool = False,
) -> str:
    """To the candidate when the instructor releases a booked interview time
    (a postponement, or a time that fell through): choose a new one."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    what = "re-examination" if interview_no > 1 else "oral examination"
    body = _p(greeting)
    body += _p(
        f"The time booked for your {what} in <strong>{escape_html(course_title)}</strong> "
        "has been released, so it no longer stands"
        + (" and its calendar invitation has been cancelled." if invitation_cancelled else ".")
    )
    if note.strip():
        body += _p("<strong>A note from your instructor</strong>", margin="0 0 6px")
        body += _p(escape_html(note.strip()).replace("\n", "<br>"))
    body += _p(
        "Choose a new time from your instructor's open times on your course page."
        if self_booking else
        "Propose new times on your course page and your instructor will confirm one.",
        margin="0 0 22px",
    )
    body += _cta_button("Choose a new time" if self_booking else "Propose new times", dashboard_url)
    return _shell("Oral examination", "Please choose a new time", body)


def advanced_outcome_retake_html(
    full_name: str, course_title: str, retake_after: str, dashboard_url: str,
    *, self_booking: bool = False,
) -> str:
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Thank you for your oral examination in <strong>{course_title}</strong>. "
        "Your examiner concluded that mastery was not yet demonstrated across all "
        "of the principles examined."
    )
    body += _p(
        f"One complimentary re-examination is included. Take some time with the "
        f"material and, on or after <strong>{retake_after}</strong>, "
        + ("book a new time" if self_booking else "propose new")
        + " "
        "windows from your course page.",
        margin="0 0 22px",
    )
    body += _cta_button("Open your course page", dashboard_url)
    return _shell("Oral examination", "Not yet: a re-examination is available", body)


def advanced_outcome_failed_html(full_name: str, course_title: str) -> str:
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Thank you for your re-examination in <strong>{course_title}</strong>. "
        "Your examiner concluded that mastery was not demonstrated, so no "
        "Certificate of Verified Competency is issued at this time."
    )
    body += _p(
        "Your Certificate of Completion stands, and you keep full access to the "
        "course. If you would like to be examined again in the future, reply to "
        "this email.",
        margin="0",
    )
    return _shell("Oral examination", "Outcome of your re-examination", body)


# -----------------------------------------------------------------------------
# Examined tier — alerts to the instructor about the oral examination
# -----------------------------------------------------------------------------

def _who(learner_name: str, learner_email: str) -> str:
    return (
        f"<strong>{escape_html(learner_name)}</strong> ({escape_html(learner_email)})"
        if learner_name else f"<strong>{escape_html(learner_email)}</strong>"
    )


def _competency_rows(breakdown: "list[dict]") -> str:
    """Per-competency result, weakest first, as label/value rows."""
    if not breakdown:
        return ""
    rows = [
        (escape_html(str(b.get("label", ""))), f"{b.get('correct', 0)}/{b.get('total', 0)} · {b.get('pct', 0):g}%")
        for b in breakdown
    ]
    return _p("<strong>Competency by competency, weakest first</strong>", margin="0 0 8px") + _kv_table(rows, size=14)


def advanced_exam_passed_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    score: float,
    attempt_no: int,
    breakdown: "list[dict]",
    next_step: str,
    admin_url: str,
) -> str:
    """To the instructor the moment a candidate passes the written exam, so
    he can prepare the oral examination around their weak points."""
    body = _p(
        f"{_who(learner_name, learner_email)} passed the written examination for "
        f"<strong>{escape_html(course_title)}</strong> with <strong>{score:g}%</strong>"
        f" (attempt {attempt_no})."
    )
    body += _competency_rows(breakdown)
    body += _p(f"<strong>Next:</strong> {escape_html(next_step)}")
    body += _cta_button("Open the candidate", admin_url)
    return _shell("Written examination passed", "A candidate is ready for the oral examination", body)


def advanced_exam_not_passed_html(
    full_name: str, course_title: str, score: float, threshold: float,
    attempts_used: int, attempts_max: int, course_url: str,
) -> str:
    """To the candidate after a hand-in below the pass mark: the result, and
    what is left. Every hand-in gets an email, so a candidate always has a
    written record of what the site received."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    left = max(0, attempts_max - attempts_used)
    body = _p(greeting)
    body += _p(
        f"Your written examination for <strong>{escape_html(course_title)}</strong> was received "
        f"and graded: <strong>{score:g}%</strong>. The pass mark is {threshold:g}%."
    )
    body += _kv_table([
        ("Attempt", f"{attempts_used} of {attempts_max}"),
        ("Attempts left", str(left)),
    ], size=14)
    if left:
        body += _p(
            "Your next attempt draws a new paper. Review the course material first; "
            "you can start it from your course page whenever you are ready."
        )
        body += _cta_button("Open your course", course_url)
    else:
        body += _p(
            "Both attempts are used. Reply to this email if you would like to discuss "
            "the next step with your instructor."
        )
    return _shell("Written examination result", f"{score:g}% on {course_title}", body)


def advanced_exam_not_passed_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    score: float,
    threshold: float,
    attempt_no: int,
    attempts_max: int,
    breakdown: "list[dict]",
    handed_in_by: str,
    admin_url: str,
) -> str:
    """To the instructor on every hand-in below the pass mark."""
    body = _p(
        f"{_who(learner_name, learner_email)} handed in the written examination for "
        f"<strong>{escape_html(course_title)}</strong>: <strong>{score:g}%</strong> "
        f"(pass mark {threshold:g}%), attempt {attempt_no} of {attempts_max}."
    )
    if handed_in_by:
        body += _p(f"Handed in by {escape_html(handed_in_by)}.", color=MUTED, size=14)
    body += _competency_rows(breakdown)
    body += _cta_button("Open the candidate", admin_url)
    return _shell("Written examination not passed", "A candidate's written examination result", body)


def exam_paper_open_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    opened_display: str,
    answered: int,
    questions: int,
    saved_display: str,
    admin_url: str,
) -> str:
    """To the instructor: a written examination has been open for a day and
    was never handed in. If the candidate believes they handed it in, this is
    the record that they did not, and what they had saved."""
    body = _p(
        f"{_who(learner_name, learner_email)} opened the written examination for "
        f"<strong>{escape_html(course_title)}</strong> and has not handed it in."
    )
    body += _kv_table([
        ("Opened", escape_html(opened_display)),
        ("Answers saved on the site", f"{answered} of {questions}"),
        ("Last saved", escape_html(saved_display) if saved_display else "Nothing saved yet"),
    ], size=14)
    body += _p(
        "Nothing has been graded and no attempt is used. If the candidate tells you they handed "
        "it in, they did not reach the site: a hand-in is graded and emailed the moment it "
        "arrives. From the candidate's card you can hand in the answers they saved."
    )
    body += _cta_button("Open the candidate", admin_url)
    return _shell("Written examination not handed in", "A paper has been open for a day", body)


def exam_paper_open_reminder_html(
    full_name: str, course_title: str, answered: int, questions: int, exam_url: str,
) -> str:
    """To the candidate: their paper is open and not handed in."""
    greeting = f"Hi {escape_html(full_name)}," if full_name else "Hi,"
    body = _p(greeting)
    body += _p(
        f"Your written examination for <strong>{escape_html(course_title)}</strong> is open but "
        "<strong>has not been handed in</strong>, so it has not been graded."
    )
    body += _p(
        f"Answers saved so far: <strong>{answered} of {questions}</strong>. Open the examination, "
        "finish it, and press <strong>Submit for grading</strong>. You will see your score on the "
        "page and receive it by email; until then, nothing has been handed in."
    )
    body += _cta_button("Continue the examination", exam_url)
    return _shell("Not handed in yet", f"Your {course_title} written examination", body)


def advanced_booked_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    when_lines: "list[str]",
    meeting_url: str,
    interview_no: int,
    calendar_account: str,
    breakdown: "list[dict]",
    admin_url: str,
) -> str:
    """To the instructor when a candidate books a slot from his calendar."""
    what = "re-examination" if interview_no > 1 else "oral examination"
    body = _p(
        f"{_who(learner_name, learner_email)} booked their {what} for "
        f"<strong>{escape_html(course_title)}</strong>."
    )
    body += _kv_table([
        ("When", "<br>".join(escape_html(x) for x in when_lines)),
        ("Meeting link", _link(meeting_url) if meeting_url else "In the calendar event"),
        ("Calendar", f"On your calendar ({escape_html(calendar_account)}); they have the invitation"
         if calendar_account else "On your calendar; they have the invitation"),
    ])
    body += _competency_rows(breakdown)
    body += _cta_button("Open the candidate", admin_url)
    return _shell("Oral examination booked", "A candidate booked a time", body)


def advanced_postpone_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    when_lines: "list[str]",
    reason: str,
    interview_no: int,
    admin_url: str,
) -> str:
    """To the instructor when a booked candidate asks for a different time."""
    what = "re-examination" if interview_no > 1 else "oral examination"
    body = _p(
        f"{_who(learner_name, learner_email)} asked for a different time for their {what} in "
        f"<strong>{escape_html(course_title)}</strong>."
    )
    body += _kv_table([
        ("Booked for", "<br>".join(escape_html(x) for x in when_lines) or "-"),
        ("Their reason", escape_html(reason).replace("\n", "<br>")),
    ])
    body += _p(
        "The booked time stands until you act. On the candidate's card: <strong>Move to this "
        "time</strong> if you have agreed a new one (they are emailed it), or <strong>release "
        "this time</strong> so they choose again (they are emailed to)."
    )
    body += _cta_button("Open the candidate", admin_url)
    return _shell("New interview time requested", "A candidate asked to postpone", body)


def exam_calendar_problem_html(error: str, admin_url: str) -> str:
    """To the instructor: booking from his calendar stopped working. One
    calendar connection serves oral examinations and consulting calls, so
    the email says what stops for each."""
    body = _p(
        "Your Google calendar could not be read, so nothing can be booked from it right now."
    )
    body += _p(
        "<strong>Oral examinations:</strong> candidates cannot pick a time from your calendar. "
        "Until this is fixed they are asked to propose times instead, and you confirm one as before."
    )
    body += _p(
        "<strong>Consulting calls:</strong> the booking page shows no open times and takes no new "
        "bookings until the calendar can be read again. Calls that are already booked are not affected."
    )
    body += _kv_table([("What Google said", escape_html(error or "unknown error"))], size=14)
    body += _p(
        "Open Certification in the admin panel to test the connection or connect the "
        "calendar again. You get this email at most twice a day."
    )
    body += _cta_button("Open Certification", admin_url)
    return _shell("Calendar", "Booking from your calendar has stopped", body)


def delivery_problem_html(
    *,
    recipient: str,
    what: str,
    subject: str,
    sent: str,
    outcome: str,
    explanation: str,
    person: "list[tuple[str, str]]",
    resend_url: str,
    comms_url: str,
    canary_domain: str = "",
    sign_in_link: bool = False,
) -> str:
    """To the instructor: an email to a customer did not reach them.

    `person` is what the site knows about the recipient (registration,
    learner account) as label/value pairs, in plain words. `canary_domain`
    is set when the refused email was the daily test to his own mailbox.
    `sign_in_link` is set for sign-in and welcome links: the person is locked
    out until they get one, so the advice is how to let them in today.
    """
    who = next((v for k, v in person if k == "Name" and v), "") or recipient
    if canary_domain:
        body = _p(
            f"The daily test email to your own mailbox at <strong>{escape_html(canary_domain)}</strong> "
            "was refused. Trainees who use that provider are probably not receiving the "
            "website's emails either (registration confirmations, sign-in links, reminders)."
        )
    else:
        body = _p(
            f"<strong>{escape_html(who)}</strong> did not receive "
            f"&ldquo;{escape_html(subject)}&rdquo;. They may be waiting for it."
        )
    rows = [
        ("Sent to", escape_html(recipient)),
        ("Email", escape_html(what)),
        ("Sent", escape_html(sent)),
        ("What happened", f"<strong>{escape_html(outcome)}</strong> &mdash; {escape_html(explanation)}"),
    ]
    rows += [(escape_html(k), escape_html(v)) for k, v in person if v and k != "Name"]
    if who != recipient:
        rows.insert(0, ("Name", escape_html(who)))
    body += _kv_table(rows, size=14)
    if canary_domain:
        body += _p(
            "<strong>What to do:</strong> open it in Resend and read the provider's reply "
            "(click <em>See details</em>). It usually names what they want: an "
            "authentication record, a blocked sending address, or a content rule."
        )
    elif sign_in_link:
        body += _p(
            "<strong>They cannot sign in until this is solved.</strong> The provider may "
            "keep retrying for up to 14 hours (a link they ask for expires after 30 "
            "minutes), and asking for another link will not help. If the provider says "
            "the inbox is full, ask them to free space in their mailbox."
        )
        body += _p(
            "<strong>To let them in now:</strong> Admin &rarr; Academy &rarr; their row "
            "&rarr; <em>Sign-in link</em>. That copies a single-use link that stays valid "
            "for 24 hours; send it to them by WhatsApp, text or LinkedIn."
        )
    else:
        body += _p(
            "<strong>What to do:</strong> check the address for a typo, then reach them another "
            "way (phone, WhatsApp, LinkedIn) and ask for an address that works."
        )
    if resend_url:
        body += _p(
            "If several people at the same provider (Hotmail/Outlook, Yahoo&hellip;) are "
            "refused, the problem is on our side, not theirs. Resend shows the provider's "
            "exact reply: open the email there and click <em>See details</em>.",
            size=14,
        )
        body += _cta_button("Open it in Resend", resend_url)
    body += _p(
        f"It is also marked in {_link(comms_url, 'Admin &rarr; Comms')} (Problems only).",
        size=14,
    )
    heading = (
        "A provider refused our daily test email" if canary_domain
        else "An email to a customer was not delivered"
    )
    return _shell("Email problem", heading, body)


def delivery_canary_html(day: str) -> str:
    """The daily test email to the instructor's own mailboxes."""
    body = _p(
        "This is the website's automatic daily email check. If it reached you, this "
        "provider is accepting ProReadyEngineer's emails today. No action is needed; "
        "you can filter these into a folder."
    )
    body += _p(
        "If a provider ever refuses it, you get an &ldquo;Email problem&rdquo; alert "
        "within minutes.", size=14,
    )
    return _shell("Daily email check", f"Email check for {day}", body)


def email_setup_problem_html(failures: "list[tuple[str, str, str]]") -> str:
    """To the instructor: a DNS record that email depends on is missing or changed.

    `failures` holds (record, what it is for, what DNS answers now).
    """
    body = _p(
        "One or more DNS records that ProReadyEngineer's email depends on no longer "
        "look right. Until fixed, some providers may refuse the website's emails or "
        "the support desk may stop receiving."
    )
    for record, why, now in failures:
        body += _kv_table([
            ("Record", escape_html(record)),
            ("What it is for", escape_html(why)),
            ("DNS answers now", escape_html(now)),
        ], size=14)
    body += _p(
        "Check the record in Cloudflare (DNS &rarr; Records for proreadyengineer.com). "
        "This alert repeats at most once a day while the problem lasts."
    )
    return _shell("Email setup", "A DNS record for email is missing or changed", body)


def webhook_problem_html(problems: "list[tuple[str, str]]") -> str:
    """To the instructor: Resend's delivery reports (the webhook) cannot get in.

    `problems` holds (what is wrong, what it means and what to do).
    """
    body = _p(
        "Resend reports what happens to every email (delivered, delayed, bounced) "
        "to the website within seconds. Those reports are not getting through, so "
        "a customer whose sign-in link never arrives is only noticed later, by the "
        "10-minute check, and without the provider's reason."
    )
    for what, meaning in problems:
        body += _kv_table([
            ("Problem", escape_html(what)),
            ("What it means", escape_html(meaning)),
        ], size=14)
    body += _p(
        "This alert repeats at most once a day while the problem lasts.", size=14,
    )
    return _shell("Email setup", "Resend's delivery reports are not getting through", body)


# -----------------------------------------------------------------------------
# Examined tier — fee waivers
# -----------------------------------------------------------------------------

def _book_now_sentence(self_booking: bool) -> str:
    if self_booking:
        return (
            "You can now book your interview time from your course page: pick one of the "
            "instructor's open times and the calendar invitation arrives at once."
        )
    return (
        "You can now propose your interview windows from your course page. Your "
        "examiner confirms one and sends the meeting link."
    )


def _hi(full_name: str) -> str:
    first = first_name(full_name)
    return _p(f"Hi {escape_html(first)}," if first else "Hi,")


def _from_instructor(note: str) -> str:
    return _p(f"From the instructor: <em>{escape_html(note)}</em>") if note else ""


def advanced_waiver_request_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    price_display: str,
    reason_label: str,
    note: str,
    completion_line: str,
    request_id: int,
    review_url: str,
) -> str:
    """To the instructor. The email decides nothing: the three choices are
    buttons in the admin panel, never links here (a mail scanner opening a
    link must not waive a fee)."""
    who = (
        f"<strong>{escape_html(learner_name)}</strong> ({escape_html(learner_email)})"
        if learner_name else f"<strong>{escape_html(learner_email)}</strong>"
    )
    body = _p(
        f"{who} asks you to waive the {escape_html(price_display)} fee for the "
        f"instructor-examined certification in <strong>{escape_html(course_title)}</strong>."
    )
    rows = [("Reason", escape_html(reason_label))]
    if note:
        rows.append(("Their note", f"<em>{escape_html(note)}</em>"))
    if completion_line:
        rows.append(("Completion", escape_html(completion_line)))
    rows.append(("Request", f"#{request_id}"))
    body += _kv_table(rows)
    body += _p("<strong>Your three choices in the admin panel</strong>", margin="0 0 8px")
    body += _p(
        "<strong>Waive</strong>: the written examination opens at no charge.<br>"
        "<strong>Pay before the interview</strong>: the written examination opens now; "
        "they pay the fee before they can book the oral examination.<br>"
        "<strong>Ask them to pay now</strong>: they get an email with a link to register "
        "and pay; nothing opens until they do.",
        margin="0 0 16px",
    )
    body += _p(
        "Until you decide, they can still pay by card themselves, which closes the request.",
        size=14,
        color=MUTED,
    )
    body += _cta_button("Decide in the admin panel", review_url)
    return _shell("Fee-waiver request", "A candidate asks you to waive the fee", body)


def advanced_fee_waived_html(
    full_name: str,
    course_title: str,
    price_display: str,
    note: str,
    course_url: str,
    *,
    stage: str,
    self_booking: bool = False,
) -> str:
    """The instructor waived the fee.

    stage 'exam'      — on the candidate's request: the written exam opens now
    stage 'book'      — a fee that was due; they can book the interview now
    stage 'continue'  — a fee that was due; still sitting the written exam
    """
    fee = f"the {escape_html(price_display)} fee" if price_display else "the fee"
    course = f"<strong>{escape_html(course_title)}</strong>"
    body = _hi(full_name)
    if stage == "exam":
        body += _p(
            f"Good news: the instructor has waived {fee} for the instructor-examined "
            f"certification in {course}. Your written examination is open now."
        )
    else:
        body += _p(
            f"Good news: the instructor has waived {fee} that was due for your "
            f"instructor-examined certification in {course}. Nothing is owed."
        )
    body += _from_instructor(note)
    if stage == "exam":
        body += _p("<strong>What happens next</strong>", margin="0 0 8px")
        body += _p(_advanced_next_steps(self_booking), margin="0 0 22px")
        body += _cta_button("Start the written examination", course_url)
    elif stage == "book":
        body += _p(_book_now_sentence(self_booking), margin="0 0 22px")
        body += _cta_button(
            "Book your interview time" if self_booking else "Propose your interview times", course_url
        )
    else:
        body += _p(
            "Once you pass the written examination you can book your oral examination "
            "straight away.",
            margin="0 0 22px",
        )
        body += _cta_button("Open your course page", course_url)
    body += _advanced_retake_footnote(paid=False)
    return _shell("Instructor-examined certification", "Your examination fee is waived", body)


def advanced_fee_deferred_html(
    full_name: str, course_title: str, price_display: str, note: str, course_url: str
) -> str:
    """'Pay before the interview': the written exam opens now, the fee waits."""
    body = _hi(full_name)
    body += _p(
        "The instructor has agreed that you can start now and pay the examination fee "
        "later. Your written examination for the instructor-examined certification in "
        f"<strong>{escape_html(course_title)}</strong> is open."
    )
    body += _from_instructor(note)
    body += _kv_table(
        [("Fee", f"{escape_html(price_display)}, due before you book your oral examination")]
    )
    body += _p(
        "When you pass the written examination, your course page asks you to pay the "
        "fee and then lets you book your interview. You can also pay it any "
        "time before that.",
        margin="0 0 22px",
    )
    body += _cta_button("Start the written examination", course_url)
    body += _advanced_retake_footnote()
    return _shell("Instructor-examined certification", "Your written examination is open", body)


def advanced_waiver_declined_html(
    full_name: str, course_title: str, price_display: str, note: str, register_url: str
) -> str:
    """'Ask them to pay now'. The button opens the course page, where the
    candidate registers with a click; nothing is charged by the link."""
    body = _hi(full_name)
    body += _p(
        f"Thank you for your request. The instructor could not waive the "
        f"{escape_html(price_display)} fee for the instructor-examined certification in "
        f"<strong>{escape_html(course_title)}</strong>."
    )
    body += _from_instructor(note)
    body += _p(
        "You can still take the examination: register and pay from your course page, "
        "and your written examination opens as soon as the payment goes through.",
        margin="0 0 22px",
    )
    body += _cta_button("Register for the examination", register_url)
    return _shell("Fee-waiver request", "About your fee-waiver request", body)


def advanced_fee_paid_html(
    full_name: str, course_title: str, price_display: str, course_url: str, *, can_book: bool,
    self_booking: bool = False,
) -> str:
    """A fee the instructor had deferred has been paid."""
    body = _hi(full_name)
    body += _p(
        f"Thank you. Your {escape_html(price_display)} payment for the instructor-examined "
        f"certification in <strong>{escape_html(course_title)}</strong> went through."
    )
    if can_book:
        body += _p(_book_now_sentence(self_booking), margin="0 0 22px")
        body += _cta_button(
            "Book your interview time" if self_booking else "Propose your interview times", course_url
        )
    else:
        body += _p(
            "Once you pass the written examination you can book your oral examination "
            "straight away.",
            margin="0 0 22px",
        )
        body += _cta_button("Open your course page", course_url)
    return _shell("Instructor-examined certification", "Payment received", body)


def advanced_extra_payment_admin_html(
    *,
    learner_name: str,
    learner_email: str,
    course_title: str,
    amount_display: str,
    fee_state: str,
    order_ref: str,
    admin_url: str,
) -> str:
    """To the instructor: money arrived for an examination that owed none."""
    who = (
        f"<strong>{escape_html(learner_name)}</strong> ({escape_html(learner_email)})"
        if learner_name else f"<strong>{escape_html(learner_email)}</strong>"
    )
    body = _p(
        f"{who} paid <strong>{escape_html(amount_display)}</strong> for the "
        f"instructor-examined certification in <strong>{escape_html(course_title)}</strong>, "
        f"but nothing was owed: the fee on their examination was already {escape_html(fee_state)}."
    )
    body += _kv_table([("Payment", escape_html(amount_display)), ("Order", escape_html(order_ref))])
    body += _p(
        "Refund it in Stripe if it should not stand. Refunding this payment does not "
        "cancel their examination."
    )
    body += _cta_button("Open the candidate", admin_url)
    return _shell("Examination fee", "A payment arrived that nothing was owed for", body)


# -----------------------------------------------------------------------------
# Integrity alerts (to the instructor)
# -----------------------------------------------------------------------------

def integrity_alert_html(
    headline: str,
    meaning: str,
    facts: "list[tuple[str, str]]",
    *,
    next_steps: str,
    integrity_url: str,
) -> str:
    """One shape for every alert about protected material.

    The headline says what happened in plain words; the facts table is the
    evidence as recorded; `next_steps` tells the instructor what the
    platform already did and what is his to decide. Kept factual: an alert
    is not a verdict, and the person named may turn out to be innocent.
    """
    body = _p(meaning)
    # The page address and time zone come from whoever opened the copy, so
    # they are shown as text, never as markup.
    body += _kv_table([(k, escape_html(str(v))) for k, v in facts], size=14)
    body += _p(next_steps, size=14)
    body += _cta_button("Open the Integrity tab", integrity_url)
    body += _p(
        "You receive one alert per copy per day; every further signal is "
        "listed in the Integrity tab.",
        size=13, color=MUTED, margin="0",
    )
    return _shell("Integrity alert", headline, body)


# -----------------------------------------------------------------------------
# Consulting calls
# -----------------------------------------------------------------------------
# Every value in these four is typed by a stranger (name, company, topic) or
# built from what they typed, so every value is escaped here, at the point it
# meets the markup. Callers pass plain text.

def _list(items: "list[str]", *, size: int = 14) -> str:
    """Plain-text lines as bulleted paragraphs (escaped here). Paragraphs,
    not <li>, so the plain-text part keeps one line per item."""
    lines = "".join(
        f'<p style="margin:0 0 8px;padding:0 0 0 14px;font-family:{FONT};font-size:{size}px;'
        f'line-height:1.55;color:{INK};">&bull; {escape_html(str(item))}</p>'
        for item in items
    )
    return f'<div style="margin:0 0 18px;">{lines}</div>'


def consult_confirmed_html(
    *,
    full_name: str,
    when: str,
    minutes: int,
    meet_url: str,
    manage_url: str,
    ref: str,
    total: str,
    card: str,
    hold_when: str,
    free_cancel_until: str,
    fee: str,
    fee_percent: int,
    terms: "list[str]",
    invite_from: str = "",
    expert: str = "",
) -> str:
    """To the client: the call is booked. Their time, the Meet link, what
    they agreed to, and the link to manage the booking."""
    e = escape_html
    meet = e(meet_url)
    manage = e(manage_url)
    body = _hi(full_name)
    body += _p(
        f"Your one-to-one consulting call{' with ' + e(expert) if expert else ''} is confirmed. "
        "Nothing has been charged."
    )
    body += _kv_table([
        ("When", e(when)),
        ("Length", f"{int(minutes)} minutes"),
        ("Where", _link(meet, meet) if meet_url else "Google Meet: the link is in the calendar invitation"),
        ("Total", f"<strong>{e(total)}</strong>, charged only after the meeting"),
        ("Card", e(card) if card else "Saved with Stripe"),
        ("Reference", e(ref)),
    ])
    if meet_url:
        body += _cta_button("Join on Google Meet", meet)
    if invite_from:
        body += _p(
            f"A calendar invitation from {e(invite_from)} is on its way: accept it and the "
            "call is in your calendar with the link."
        )
    body += _p("<strong>What happens with your card</strong>", margin="0 0 8px", color=HEADING)
    body += _list([
        f"A temporary hold for {total} is placed on your card on {hold_when}. A hold is not a charge."
        if hold_when != "shortly"
        else f"A temporary hold for {total} is placed on your card shortly. A hold is not a charge.",
        f"You can cancel free of charge until {free_cancel_until}.",
        f"After that, or if you do not join the call, the fee is {int(fee_percent)}% of the booked "
        f"amount ({fee}).",
    ])
    body += _p("<strong>To cancel or to replace your card</strong>", margin="0 0 8px", color=HEADING)
    body += _cta_button("Manage your booking", manage)
    body += _p(
        f"If the button does not work, paste this into your browser:<br>{_link(manage, manage)}",
        size=13, color=MUTED,
    )
    if terms:
        body += _p("<strong>The terms you agreed to</strong>", margin="0 0 8px", color=HEADING)
        body += _list(terms, size=13)
    return _shell("Consulting call confirmed", "Your call is booked", body)


def consult_free_confirmed_html(
    *,
    full_name: str,
    when: str,
    minutes: int,
    meet_url: str,
    manage_url: str,
    ref: str,
    terms: "list[str]",
    invite_from: str = "",
    expert: str = "",
) -> str:
    """To the client: the free call they booked with a personal support link
    is confirmed. No price and no card: their time, the Meet link and the
    link to cancel."""
    e = escape_html
    meet = e(meet_url)
    manage = e(manage_url)
    body = _hi(full_name)
    body += _p(
        f"Your free one-to-one call{' with ' + e(expert) if expert else ''} is confirmed. "
        "There is nothing to pay and no card is needed."
    )
    body += _kv_table([
        ("When", e(when)),
        ("Length", f"{int(minutes)} minutes"),
        ("Where", _link(meet, meet) if meet_url else "Google Meet: the link is in the calendar invitation"),
        ("Price", "<strong>Free</strong>"),
        ("Reference", e(ref)),
    ])
    if meet_url:
        body += _cta_button("Join on Google Meet", meet)
    if invite_from:
        body += _p(
            f"A calendar invitation from {e(invite_from)} is on its way: accept it and the "
            "call is in your calendar with the link."
        )
    body += _p("<strong>If you cannot make it</strong>", margin="0 0 8px", color=HEADING)
    body += _p("Please cancel, so the time can go to someone else. Cancelling is free.")
    body += _cta_button("Manage your booking", manage)
    body += _p(
        f"If the button does not work, paste this into your browser:<br>{_link(manage, manage)}",
        size=13, color=MUTED,
    )
    if terms:
        body += _p("<strong>About this call</strong>", margin="0 0 8px", color=HEADING)
        body += _list(terms, size=13)
    return _shell("Free consulting call confirmed", "Your free call is booked", body)


def consult_cancelled_html(
    *,
    full_name: str,
    when: str,
    kind: str,
    money_line: str,
    note: str = "",
    rebook_url: str = "",
    ref: str = "",
) -> str:
    """To the client: the call is off. kind 'client' (they cancelled),
    'owner' (we did), 'slot_lost' (by the time the card was saved the time
    was no longer free, so the booking was never confirmed), 'hold_failed'
    (no hold could be placed on their card in time)."""
    e = escape_html
    body = _hi(full_name)
    if kind == "slot_lost":
        heading = "We could not confirm your call"
        body += _p(
            "The time you chose is held for a short while during card entry. By the time "
            "your card was saved, that time was no longer free, so the call could not be "
            "confirmed."
        )
    elif kind == "hold_failed":
        heading = "Your call has been cancelled"
        body += _p(
            "We could not place the temporary hold on your card, and no other card was "
            "provided in time, so your consulting call has been cancelled."
        )
    elif kind == "owner":
        heading = "Your call has been cancelled"
        body += _p("We are sorry: we have had to cancel your consulting call.")
    else:
        heading = "Your call is cancelled"
        body += _p("Your consulting call is cancelled, as you asked.")
    body += _kv_table([("Was booked for", e(when)), ("Reference", e(ref))])
    if note:
        body += _p(f"A note from us: <em>{e(note)}</em>")
    body += _p(e(money_line))
    if rebook_url:
        body += _p("You are welcome to pick another time.", margin="0 0 18px")
        body += _cta_button("See open times", e(rebook_url))
    eyebrow = "Consulting call not confirmed" if kind == "slot_lost" else "Consulting call cancelled"
    return _shell(eyebrow, heading, body)


def consult_owner_new_html(
    *,
    rows: "list[tuple[str, str]]",
    topic: str,
    meet_url: str = "",
    calendar_problem: str = "",
    admin_url: str = "",
    intro: str = "",
) -> str:
    """To the owner: a client booked a call and saved a card (or, with
    `intro`, booked a free call with a support link)."""
    e = escape_html
    body = _p(e(intro) if intro else "A client booked a consulting call and saved a card. Nothing has been charged.")
    body += _kv_table([(e(str(k)), e(str(v))) for k, v in rows], size=14)
    body += _p("<strong>What they want to talk about</strong>", margin="0 0 8px", color=HEADING)
    body += (
        f'<div style="margin:0 0 18px;padding:14px 16px;background-color:{FOOTER_BG};'
        f'border:1px solid {CARD_BORDER};border-radius:8px;font-family:{FONT};font-size:15px;'
        f'line-height:1.6;color:{HEADING};word-break:break-word;">'
        f'{"<br>".join(e(line) for line in (topic or "").splitlines()) or "(nothing written)"}</div>'
    )
    if calendar_problem:
        body += _p(f"<strong>Needs your attention:</strong> {e(calendar_problem)}")
    elif meet_url:
        body += _p(f"Meeting link: {_link(e(meet_url), e(meet_url))}. It is on your calendar; they have the invitation.")
    if admin_url:
        body += _cta_button("Open Consulting in the admin panel", e(admin_url))
    return _shell("Consulting", "New consulting booking", body)


def consult_owner_update_html(
    *,
    headline: str,
    detail: str,
    rows: "list[tuple[str, str]]",
    admin_url: str = "",
    extra_link: "tuple[str, str] | None" = None,
) -> str:
    """To the owner: what happened to a booking's money (a charge went
    through or failed, a fee, a refund), that a client cancelled, that a
    hold failed, or that a payment is disputed. `extra_link` is a second
    button, (label, url)."""
    e = escape_html
    body = "".join(_p(e(part)) for part in (detail or "").split("\n\n") if part.strip())
    body += _kv_table([(e(str(k)), e(str(v))) for k, v in rows], size=14)
    if admin_url:
        body += _cta_button("Open the booking", e(admin_url))
    if extra_link:
        body += _cta_button(e(extra_link[0]), e(extra_link[1]))
    return _shell("Consulting", headline, body)


# -- Consulting: what follows a confirmed booking (app/consult_auto.py) --------
# Same rule as above: callers pass plain text, every value is escaped here.

def consult_reminder_html(
    *,
    full_name: str,
    when: str,
    minutes: int,
    kind: str,
    in_words: str,
    meet_url: str,
    manage_url: str,
    ref: str,
    cancel_line: str = "",
    expert: str = "",
    free: bool = False,
) -> str:
    """To the client: the call is coming up. kind 'first' (sent while
    cancelling is still free; `in_words` is "in two days") or 'last' (shortly
    before the start; `in_words` is "in about an hour"). `free`: a free call
    from a support link, which has no card."""
    e = escape_html
    meet = e(meet_url)
    manage = e(manage_url)
    soon = kind == "last"
    body = _hi(full_name)
    who = f" with {e(expert)}" if expert else ""
    body += _p(
        f"Your consulting call{who} starts {e(in_words)}." if soon
        else f"A reminder that your consulting call{who} is {e(in_words)}."
    )
    body += _kv_table([
        ("When", e(when)),
        ("Length", f"{int(minutes)} minutes"),
        ("Where", _link(meet, meet) if meet_url else "Google Meet: the link is in your calendar invitation"),
        ("Reference", e(ref)),
    ])
    if meet_url:
        body += _cta_button("Join on Google Meet", meet)
    body += _p(
        "Please do not share third-party proprietary or export-controlled information, in the "
        "call or in any message.",
        size=14,
    )
    if cancel_line:
        body += _p(e(cancel_line), size=14 if soon else 15)
    body += _p(
        f"To cancel: {_link(manage, 'manage your booking')}." if free
        else f"To cancel or to replace your card: {_link(manage, 'manage your booking')}.",
        size=14,
    )
    return _shell(
        "Consulting call reminder",
        f"Your call starts {in_words}" if soon else f"Your call is {in_words}",
        body,
    )


def consult_hold_placed_html(
    *,
    full_name: str,
    when: str,
    amount: str,
    card: str,
    manage_url: str,
    ref: str,
    fee_percent: int,
    fee: str,
) -> str:
    """To the client: the temporary hold is on their card. Not a charge."""
    e = escape_html
    manage = e(manage_url)
    body = _hi(full_name)
    body += _p(
        f"As set out in your booking terms, a temporary hold for <strong>{e(amount)}</strong> has "
        f"been placed on your card{' (' + e(card) + ')' if card else ''} ahead of your consulting call."
    )
    body += _kv_table([("Call", e(when)), ("Hold", e(amount)), ("Reference", e(ref))])
    body += _list([
        "A hold is not a charge. Your bank may show it as pending.",
        "After the call the booked amount is charged from this hold.",
        f"If you cancel after your free-cancellation time, or do not join the call, the fee of "
        f"{int(fee_percent)}% ({fee}) is charged and the rest of the hold is released.",
        "If the call does not take place because of us, the whole hold is released.",
    ])
    body += _p(f"Your booking: {_link(manage, 'manage your booking')}.", size=14)
    return _shell("Consulting call", "A temporary hold is on your card", body)


def consult_hold_failed_html(
    *,
    full_name: str,
    when: str,
    amount: str,
    card: str,
    reason: str,
    deadline: str,
    manage_url: str,
    ref: str,
) -> str:
    """To the client: the hold was refused; here is the link to give
    another card, and until when."""
    e = escape_html
    manage = e(manage_url)
    body = _hi(full_name)
    body += _p(
        f"We tried to place the temporary hold for <strong>{e(amount)}</strong> on your card"
        f"{' (' + e(card) + ')' if card else ''} for your consulting call, and the card did not "
        "accept it. Nothing was charged."
    )
    rows = [("Call", e(when)), ("Reference", e(ref))]
    if reason:
        rows.insert(1, ("What the bank said", e(reason)))
    body += _kv_table(rows)
    body += _p(
        f"<strong>Please add another card by {e(deadline)}.</strong> The hold is placed on the new "
        "card as soon as you save it. If no hold can be placed by then, the call is cancelled "
        "and nothing is charged."
    )
    body += _cta_button("Replace your card", manage)
    body += _p(
        f"If the button does not work, paste this into your browser:<br>{_link(manage, manage)}",
        size=13, color=MUTED,
    )
    return _shell("Consulting call", "Your card needs attention", body)


def consult_receipt_html(
    *,
    full_name: str,
    kind: str,
    when: str,
    amount: str,
    card: str,
    charged_on: str,
    ref: str,
    minutes_line: str = "",
    fee_percent: int = 0,
    from_hold: bool = False,
) -> str:
    """To the client, after money was taken. kind 'meeting' (the receipt for
    the call), 'no_show_fee' or 'late_cancel_fee' (the fee notice). Each says
    how to contest the charge."""
    e = escape_html
    body = _hi(full_name)
    paid_with = f" to your card ({e(card)})" if card else " to your card"
    if kind == "no_show_fee":
        eyebrow, heading = "Consulting call: no-show fee", "No-show fee charged"
        body += _p(
            "Our records show that nobody joined your consulting call from your side. As set out in "
            f"the terms you agreed to when booking, the no-show fee of {int(fee_percent)}% of the "
            f"booked amount, <strong>{e(amount)}</strong>, was charged{paid_with}."
        )
        what = "No-show fee"
    elif kind == "late_cancel_fee":
        eyebrow, heading = "Consulting call: cancellation fee", "Late-cancellation fee charged"
        body += _p(
            "Your consulting call was cancelled after the free-cancellation time. As set out in the "
            f"terms you agreed to when booking, the fee of {int(fee_percent)}% of the booked amount, "
            f"<strong>{e(amount)}</strong>, was charged{paid_with}."
        )
        what = "Late-cancellation fee"
    else:
        eyebrow, heading = "Consulting call: receipt", "Your receipt"
        body += _p(
            f"Thank you for your consulting call. <strong>{e(amount)}</strong> was charged{paid_with}."
        )
        what = "Consulting call"
    rows = [("For", e(what)), ("Call", e(when))]
    if minutes_line:
        rows.append(("Billed", e(minutes_line)))
    rows += [("Amount charged", f"<strong>{e(amount)}</strong>"), ("Charged on", e(charged_on)), ("Reference", e(ref))]
    body += _kv_table(rows)
    if from_hold:
        body += _p(
            "The amount was taken from the temporary hold on your card. Any part of the hold "
            "that was not charged has been released; your bank may take a few days to show that.",
            size=14,
        )
    body += _p(
        "<strong>To contest this charge</strong>, reply to this email and say why. Our support "
        "team handles every request.",
        size=14,
    )
    return _shell(eyebrow, heading, body)


def consult_owner_summary_html(
    *,
    intro: str,
    rows: "list[tuple[str, str]]",
    participants: "list[str]",
    default_line: str,
    deadline: str,
    choices: "list[tuple[str, str]]",
    admin_url: str = "",
) -> str:
    """To the owner, at the scheduled end of a call: who joined, what will
    happen by itself and when, and three links to decide otherwise. Each
    link opens a page that asks for a click; opening it changes nothing."""
    e = escape_html
    body = _p(e(intro))
    body += _kv_table([(e(str(k)), e(str(v))) for k, v in rows], size=14)
    if participants:
        body += _p("<strong>Who joined, according to Google Meet</strong>", margin="0 0 8px", color=HEADING)
        body += _list(participants)
    body += _p(f"<strong>If you do nothing:</strong> {e(default_line)}")
    if choices:
        body += _p(
            f"<strong>To decide yourself</strong>, choose one before {e(deadline)}. Each link opens "
            "a page that asks you to confirm; nothing happens until you press the button there.",
        )
        for label, url in choices:
            body += _cta_button(e(label), e(url))
    if admin_url:
        body += _p(
            f"You can also decide, or charge for fewer minutes, in the admin panel: "
            f"{_link(e(admin_url), 'open the booking')}.",
            size=14,
        )
    return _shell("Consulting", "Your call has ended: confirm the outcome", body)


def _fmt_dt_utc(dt: "Optional[object]") -> str:
    if dt is None:
        return "Never"
    if hasattr(dt, "strftime") and hasattr(dt, "day"):
        return f"{dt.strftime('%B')} {dt.day}, {dt.year}"
    return str(dt)


def software_trial_welcome_html(
    *,
    full_name: str,
    product_name: str,
    expires_at: object,
    machine_name: str,
    buy_url: str,
    download_url: str,
) -> str:
    e = escape_html
    greeting = f"Hi {e(full_name)}," if full_name else "Welcome,"
    body = _p(greeting)
    body += _p(
        f"Your <strong>15-day full-feature trial of {e(product_name)}</strong> is active. "
        "All CAD geometry, PDF-to-DXF/DWG conversions, DFM audits, tolerance stack-ups, and "
        "renders run 100% locally on your workstation."
    )
    body += _kv_table(
        [
            ("Plan", "15-Day Free Pro Trial (No Card Required)"),
            ("Workstation", e(machine_name or "Windows x64 PC")),
            ("Trial ends", f"<strong>{e(_fmt_dt_utc(expires_at))}</strong>"),
        ]
    )
    body += _p(
        "When your 15 days wrap up, purchase a Founding Launch license below to keep all Pro "
        "&amp; Waterjet exports active, or keep using Free Basic 3D Viewing at zero cost.",
        size=14,
    )
    body += _cta_button("View Founding Plans", buy_url)
    body += _p(f"Need to reinstall? {_link(download_url, 'Download Pro3DWorks Installer')}.", size=13, color=MUTED)
    return _shell(f"{product_name} · Trial Active", "Your 15-day trial is ready", body)


def software_license_delivered_html(
    *,
    full_name: str,
    product_name: str,
    plan_label: str,
    license_key: str,
    max_seats: int,
    download_url: str,
    portal_url: str,
    current_period_end: object = None,
    updates_until: object = None,
) -> str:
    e = escape_html
    greeting = f"Thank you, {e(full_name)}." if full_name else "Thank you for your purchase."
    body = _p(greeting)
    body += _p(
        f"Your license for <strong>{e(product_name)} ({e(plan_label)})</strong> is active. "
        "Open Pro3DWorks on your PC, open <strong>Help &rarr; License, 15-Day Trial &amp; Billing&hellip;</strong> "
        "(or click the License pill in the top right), paste the key below, and click <strong>Activate Key</strong>:"
    )
    body += (
        '<div style="margin:0 0 20px;padding:16px 20px;background:#f1f5f9;border:1px solid #cbd5e1;'
        f'border-radius:10px;font-family:Consolas,Monaco,monospace;font-size:18px;font-weight:700;'
        f'letter-spacing:0.06em;color:{HEADING};text-align:center;">{e(license_key)}</div>'
    )
    rows: list[tuple[str, str]] = [
        ("Plan", e(plan_label)),
        ("Activations", f"Up to {int(max_seats)} workstations (transferable)"),
    ]
    if current_period_end is not None:
        rows.append(("Current billing period ends", e(_fmt_dt_utc(current_period_end))))
    if updates_until is not None:
        rows.append(("Free updates included through", e(_fmt_dt_utc(updates_until))))
    body += _kv_table(rows)
    body += _cta_button("Download Pro3DWorks Desktop", download_url)
    if portal_url:
        body += _p(
            f"Manage billing, VAT/tax receipts, or cancel anytime: {_link(portal_url, 'Customer License & Billing Portal')}.",
            size=13,
            color=MUTED,
        )
    return _shell(f"{product_name} · License Key", "Your license key is ready", body)


def software_payment_failed_html(
    *,
    full_name: str,
    product_name: str,
    plan_label: str,
    license_key: str,
    portal_url: str,
) -> str:
    e = escape_html
    greeting = f"Hi {e(full_name)}," if full_name else "Hello,"
    body = _p(greeting)
    body += _p(
        f"We couldn't process the renewal payment for your <strong>{e(product_name)}</strong> subscription "
        f"(<code>{e(license_key)}</code>, {e(plan_label)}). "
        "Your desktop app remains active through up to 7 days of offline grace past your next 30-day check-in "
        "(or 14 days past renewal for offline-file seats) so shop work isn't interrupted."
    )
    body += _p("Please update your payment method in Stripe to avoid falling back to Free Basic Viewer mode.")
    body += _cta_button("Update Payment Method", portal_url)
    return _shell(f"{product_name} · Billing", "Action needed: renewal payment failed", body)


def software_billing_portal_html(
    *,
    product_name: str,
    license_key: str,
    plan_label: str,
    portal_url: str,
) -> str:
    e = escape_html
    body = _p(
        f"Here is your secure link to manage your <strong>{e(product_name)}</strong> subscription, "
        "download invoices, or update your card in Stripe:"
    )
    body += _kv_table([("License Key", f"<code>{e(license_key)}</code>"), ("Plan", e(plan_label))])
    body += _cta_button("Open Billing & Invoices Portal", portal_url)
    return _shell(f"{product_name} · Billing Portal", "Manage your subscription", body)


def software_admin_sale_html(
    *,
    product_name: str,
    plan_label: str,
    license_key: str,
    buyer_email: str,
    amount_display: str,
) -> str:
    e = escape_html
    body = _p(f"New commercial software purchase for <strong>{e(product_name)}</strong>:")
    body += _kv_table(
        [
            ("Customer", e(buyer_email)),
            ("Plan", e(plan_label)),
            ("Amount", f"<strong>{e(amount_display)}</strong>"),
            ("License Key", f"<code>{e(license_key)}</code>"),
        ]
    )
    return _shell("Software Sale", f"New {product_name} order", body)
