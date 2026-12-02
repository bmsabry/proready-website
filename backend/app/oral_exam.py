"""The oral examination: the instructor's question bank and the record of each sitting.

The examined tier ends in a 60-minute oral examination with the instructor.
This module keeps two things for it, both admin-only:

  OralQuestion  a reusable bank per course: what to ask (read aloud), what a
                passing answer covers, a model answer, follow-up probes, red
                flags and the slides each question rests on.
  OralRecord    one per sitting: the questions asked, in order, each scored
                met / partly / not met with the examiner's note, the overall
                note and the decision.

Recording the outcome still goes through advanced_cert.record_outcome, the
only path to a verified certificate. This module composes the examiner's
note from the record, calls it, and then stamps and freezes the record.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import AdvancedCertification, OralQuestion, OralRecord

RESULTS = ("met", "part", "not")
RESULT_LABEL = {"met": "Met", "part": "Partly met", "not": "Not met"}
DECISIONS = ("", "pass", "retake", "fail")
# Statuses after which a sitting can no longer be written to.
CLOSED_STATUSES = ("passed", "failed", "cancelled")

MAX_ITEMS = 80
MAX_TEXT = 4000


def _s(v, n: int) -> str:
    return str(v or "").strip()[:n]


def _str_list(v, n: int = 600, k: int = 12) -> list[str]:
    if not isinstance(v, list):
        return []
    return [_s(x, n) for x in v if _s(x, n)][:k]


# -----------------------------------------------------------------------------
# Question bank
# -----------------------------------------------------------------------------

def question_out(q: OralQuestion) -> dict:
    return {
        "code": q.code, "position": q.position, "competency": q.competency,
        "module": q.module, "module_title": q.module_title, "topic": q.topic,
        "level": q.level, "core": bool(q.core), "ask": q.ask,
        "look_for": list(q.look_for or []), "model_answer": q.model_answer,
        "probes": list(q.probes or []), "red_flags": list(q.red_flags or []),
        "source": q.source, "active": bool(q.active),
    }


def questions(db: Session, product_code: str, include_inactive: bool = False) -> list[OralQuestion]:
    stmt = select(OralQuestion).where(OralQuestion.product_code == product_code)
    if not include_inactive:
        stmt = stmt.where(OralQuestion.active.is_(True))
    return list(db.execute(stmt.order_by(OralQuestion.position, OralQuestion.id)).scalars())


def clean_question(raw: dict) -> dict:
    """Validate one question from an import or an edit; raises ValueError."""
    code = _s(raw.get("code"), 32)
    if not code:
        raise ValueError("Every question needs a code.")
    ask = _s(raw.get("ask"), MAX_TEXT)
    if not ask:
        raise ValueError(f"Question {code}: the text to ask is empty.")
    look_for = _str_list(raw.get("look_for"))
    if not look_for:
        raise ValueError(f"Question {code}: list at least one point a passing answer covers.")
    return {
        "code": code,
        "competency": _s(raw.get("competency"), 16),
        "module": _s(raw.get("module"), 32),
        "module_title": _s(raw.get("module_title"), 200),
        "topic": _s(raw.get("topic"), 200) or code,
        "level": _s(raw.get("level"), 32),
        "core": bool(raw.get("core")),
        "ask": ask,
        "look_for": look_for,
        "model_answer": _s(raw.get("model_answer"), MAX_TEXT),
        "probes": _str_list(raw.get("probes")),
        "red_flags": _str_list(raw.get("red_flags")),
        "source": _s(raw.get("source"), 300),
        "active": bool(raw.get("active", True)),
    }


def load_questions(db: Session, product_code: str, items: list[dict], replace: bool) -> int:
    """Add or update questions by code. `replace` removes the codes not supplied."""
    cleaned = [clean_question(i) for i in items]
    codes = [c["code"] for c in cleaned]
    if len(codes) != len(set(codes)):
        raise ValueError("Two questions in the import share a code.")
    if replace:
        db.execute(
            delete(OralQuestion).where(
                OralQuestion.product_code == product_code, OralQuestion.code.not_in(codes)
            )
        )
    existing = {
        q.code: q for q in db.execute(
            select(OralQuestion).where(OralQuestion.product_code == product_code)
        ).scalars()
    }
    next_pos = max([q.position for q in existing.values()] + [0])
    for i, c in enumerate(cleaned):
        q = existing.get(c["code"])
        position = items[i].get("position") or items[i].get("seq")
        if q is None:
            next_pos += 1
            q = OralQuestion(product_code=product_code, position=int(position or next_pos))
            db.add(q)
        elif position:
            q.position = int(position)
        for k, v in c.items():
            setattr(q, k, v)
    db.commit()
    return len(questions(db, product_code))


def update_question(db: Session, product_code: str, code: str, changes: dict) -> OralQuestion:
    q = db.execute(
        select(OralQuestion).where(OralQuestion.product_code == product_code, OralQuestion.code == code)
    ).scalar_one_or_none()
    if q is None:
        raise LookupError("No such question.")
    merged = question_out(q) | {k: v for k, v in changes.items() if v is not None}
    merged["code"] = code
    for k, v in clean_question(merged).items():
        setattr(q, k, v)
    if changes.get("position") is not None:
        q.position = int(changes["position"])
    db.commit()
    return q


# -----------------------------------------------------------------------------
# Records
# -----------------------------------------------------------------------------

def _iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat()


def summary(rec: OralRecord) -> dict:
    items = list(rec.items or [])
    count = {r: sum(1 for i in items if i.get("result") == r) for r in RESULTS}
    return {
        "id": rec.id, "interview_no": rec.interview_no, "asked": len(items),
        "met": count["met"], "part": count["part"], "not": count["not"],
        "unscored": sum(1 for i in items if i.get("result") not in RESULTS),
        "decision": rec.decision, "outcome": rec.outcome,
        "outcome_at": _iso(rec.outcome_at), "updated_at": _iso(rec.updated_at),
    }


def record_out(rec: OralRecord) -> dict:
    return summary(rec) | {
        "items": list(rec.items or []), "started_at": _iso(rec.started_at),
        "ended_at": _iso(rec.ended_at), "overall_note": rec.overall_note,
        "certificate_id": rec.certificate_id, "saved_by": rec.saved_by,
        "locked": bool(rec.outcome),
    }


def record_for(db: Session, row_id: int, interview_no: int) -> OralRecord | None:
    return db.execute(
        select(OralRecord).where(
            OralRecord.cert_row_id == row_id, OralRecord.interview_no == interview_no
        )
    ).scalar_one_or_none()


def records_for(db: Session, row_id: int) -> list[OralRecord]:
    return list(db.execute(
        select(OralRecord).where(OralRecord.cert_row_id == row_id).order_by(OralRecord.interview_no)
    ).scalars())


def summaries(db: Session, row_ids: list[int]) -> dict[int, list[dict]]:
    if not row_ids:
        return {}
    out: dict[int, list[dict]] = {}
    for rec in db.execute(
        select(OralRecord).where(OralRecord.cert_row_id.in_(row_ids)).order_by(OralRecord.interview_no)
    ).scalars():
        out.setdefault(rec.cert_row_id, []).append(summary(rec))
    return out


def _when(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        d = v
    else:
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def clean_items(db: Session, product_code: str, raw: list) -> list[dict]:
    """The asked questions, each with a frozen copy of what was asked."""
    if not isinstance(raw, list):
        raise ValueError("items must be a list.")
    if len(raw) > MAX_ITEMS:
        raise ValueError(f"A record holds at most {MAX_ITEMS} questions.")
    bank = {q.code: q for q in questions(db, product_code, include_inactive=True)}
    out, seen = [], set()
    for r in raw:
        if not isinstance(r, dict):
            continue
        code = _s(r.get("code"), 32)
        if not code or code in seen:
            continue
        seen.add(code)
        q = bank.get(code)
        result = r.get("result") if r.get("result") in RESULTS else None
        ticks = [bool(t) for t in (r.get("ticks") or [])][:12]
        try:
            seconds = max(0, min(int(float(r.get("seconds") or 0)), 36000))
        except (TypeError, ValueError):
            seconds = 0
        out.append({
            "code": code,
            "competency": q.competency if q else _s(r.get("competency"), 16),
            "topic": q.topic if q else _s(r.get("topic"), 200),
            "ask": q.ask if q else _s(r.get("ask"), MAX_TEXT),
            "look_for": list(q.look_for or []) if q else _str_list(r.get("look_for")),
            "result": result,
            "ticks": ticks,
            "note": _s(r.get("note"), MAX_TEXT),
            "seconds": seconds,
        })
    return out


def save_record(
    db: Session, row: AdvancedCertification, payload: dict, by: str
) -> OralRecord:
    if row.status in CLOSED_STATUSES:
        raise ValueError("This candidate's examination is closed; the record can no longer change.")
    rec = record_for(db, row.id, row.interview_no)
    if rec is not None and rec.outcome:
        raise ValueError("The outcome is recorded; this interview record is final.")
    decision = payload.get("decision") or ""
    if decision not in DECISIONS:
        raise ValueError("decision must be pass, retake, fail or empty.")
    items = clean_items(db, row.product_code, payload.get("items") or [])
    if rec is None:
        rec = OralRecord(
            cert_row_id=row.id, interview_no=row.interview_no,
            product_code=row.product_code, learner_id=row.learner_id,
        )
        db.add(rec)
    rec.items = items
    rec.started_at = _when(payload.get("started_at"))
    rec.ended_at = _when(payload.get("ended_at"))
    rec.decision = decision
    rec.overall_note = _s(payload.get("overall_note"), MAX_TEXT)
    rec.saved_by = _s(by, 320)
    db.commit()
    db.refresh(rec)
    return rec


def compose_note(rec: OralRecord | None, overall_note: str) -> str:
    """The examiner's outcome note: their words first, then the record in brief."""
    parts = [overall_note.strip()] if overall_note and overall_note.strip() else []
    if rec is not None and rec.items:
        s = summary(rec)
        lines = [
            f"Oral examination record: {s['asked']} questions; "
            f"met {s['met']}, partly {s['part']}, not met {s['not']}"
            + (f", not scored {s['unscored']}" if s["unscored"] else "") + "."
        ]
        for i in rec.items:
            label = RESULT_LABEL.get(i.get("result") or "", "Not scored")
            covered = sum(1 for t in i.get("ticks") or [] if t)
            total = len(i.get("look_for") or [])
            line = f"{i['code']} {i.get('topic', '')}: {label}"
            if total:
                line += f" ({covered}/{total} points)"
            if i.get("note"):
                line += f". {i['note']}"
            lines.append(line)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def stamp_outcome(
    db: Session, row_id: int, interview_no: int, result: str, certificate_id: int | None
) -> OralRecord | None:
    rec = record_for(db, row_id, interview_no)
    if rec is None or rec.outcome:
        return rec
    rec.outcome = result
    rec.outcome_at = datetime.now(timezone.utc)
    rec.certificate_id = certificate_id
    if not rec.decision:
        rec.decision = result
    if rec.ended_at is None:
        rec.ended_at = rec.outcome_at
    db.commit()
    return rec
