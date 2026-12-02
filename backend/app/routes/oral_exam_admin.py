"""Admin API for the oral examination — question bank and interview records.

  GET   /api/admin/academy/oral/{product_code}/questions        the bank
  POST  /api/admin/academy/oral/{product_code}/questions        import / update
  PATCH /api/admin/academy/oral/{product_code}/questions/{code} edit one
  GET   /api/admin/academy/oral/record/{row_id}                 the candidate's
                                                                  record, the
                                                                  bank, history
  PUT   /api/admin/academy/oral/record/{row_id}                 save (autosave)
  POST  /api/admin/academy/oral/record/{row_id}/outcome         pass | retake |
                                                                  fail: issues the
                                                                  certificate on a
                                                                  pass, freezes
                                                                  the record

Everything here is the examiner's: nothing is ever served to a learner.
"""
from __future__ import annotations

import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import advanced_cert as adv
from .. import oral_exam as oral
from ..db import get_db
from ..deps import require_admin
from .certification_admin import _cert_admin_out, _product, _row

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/academy/oral", tags=["academy-admin-oral"])


class QuestionsIn(BaseModel):
    questions: list[dict] = Field(min_length=1, max_length=500)
    replace: bool = False


class QuestionPatch(BaseModel):
    position: int | None = None
    competency: str | None = None
    module: str | None = None
    module_title: str | None = None
    topic: str | None = None
    level: str | None = None
    core: bool | None = None
    ask: str | None = None
    look_for: list[str] | None = None
    model_answer: str | None = None
    probes: list[str] | None = None
    red_flags: list[str] | None = None
    source: str | None = None
    active: bool | None = None


@router.get("/{product_code}/questions")
def list_questions(
    product_code: str, include_inactive: bool = False,
    db: Session = Depends(get_db), _: str = Depends(require_admin),
) -> dict:
    _product(db, product_code)
    qs = oral.questions(db, product_code, include_inactive=include_inactive)
    return {
        "product_code": product_code,
        "count": len(qs),
        "core_count": sum(1 for q in qs if q.core and q.active),
        "questions": [oral.question_out(q) for q in qs],
    }


@router.post("/{product_code}/questions")
def load_questions(
    product_code: str, body: QuestionsIn,
    db: Session = Depends(get_db), _: str = Depends(require_admin),
) -> dict:
    _product(db, product_code)
    try:
        n = oral.load_questions(db, product_code, body.questions, body.replace)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.info("Oral question bank for %s now holds %d questions", product_code, n)
    return {"ok": True, "product_code": product_code, "count": n}


@router.patch("/{product_code}/questions/{code}")
def edit_question(
    product_code: str, code: str, body: QuestionPatch,
    db: Session = Depends(get_db), _: str = Depends(require_admin),
) -> dict:
    _product(db, product_code)
    try:
        q = oral.update_question(db, product_code, code, body.model_dump())
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return oral.question_out(q)


def _candidate(row, learner, product) -> dict:
    return {
        "id": row.id, "full_name": learner.full_name or "", "email": learner.email,
        "status": row.status, "interview_no": row.interview_no,
        "scheduled_at": oral._iso(row.scheduled_at), "meeting_url": row.meeting_url,
        "product_code": product.code, "product_title": product.title,
    }


@router.get("/record/{row_id}")
def get_record(row_id: int, db: Session = Depends(get_db), _: str = Depends(require_admin)) -> dict:
    row, learner, product = _row(db, row_id)
    current = oral.record_for(db, row.id, row.interview_no)
    history = [oral.record_out(r) for r in oral.records_for(db, row.id) if r.interview_no != row.interview_no]
    return {
        "candidate": _candidate(row, learner, product),
        "record": oral.record_out(current) if current else None,
        "history": history,
        "writable": row.status not in oral.CLOSED_STATUSES and not (current and current.outcome),
        "questions": [oral.question_out(q) for q in oral.questions(db, product.code)],
    }


class RecordIn(BaseModel):
    items: list[dict] = Field(default_factory=list, max_length=oral.MAX_ITEMS)
    started_at: str | None = None
    ended_at: str | None = None
    decision: str = ""
    overall_note: str = Field(default="", max_length=oral.MAX_TEXT)


@router.put("/record/{row_id}")
def save_record(
    row_id: int, body: RecordIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    row, _learner, _product_row = _row(db, row_id)
    try:
        rec = oral.save_record(db, row, body.model_dump(), admin)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return oral.record_out(rec)


class OralOutcomeIn(BaseModel):
    result: str  # 'pass' | 'retake' | 'fail'
    overall_note: str | None = Field(default=None, max_length=oral.MAX_TEXT)
    retake_after: date | None = None


@router.post("/record/{row_id}/outcome")
def record_outcome(
    row_id: int, body: OralOutcomeIn, db: Session = Depends(get_db), admin: str = Depends(require_admin)
) -> dict:
    """Close the interview: the outcome goes through the one certification path."""
    row, learner, product = _row(db, row_id)
    if body.result not in ("pass", "retake", "fail"):
        raise HTTPException(status_code=400, detail="result must be 'pass', 'retake' or 'fail'.")
    sitting = row.interview_no
    rec = oral.record_for(db, row.id, sitting)
    if rec is not None and rec.outcome:
        raise HTTPException(status_code=409, detail="The outcome of this interview is already recorded.")
    if rec is not None and body.overall_note is not None:
        rec.overall_note = body.overall_note.strip()[: oral.MAX_TEXT]
        rec.decision = body.result
        db.commit()
    overall = body.overall_note if body.overall_note is not None else (rec.overall_note if rec else "")
    note = oral.compose_note(rec, overall or "")
    try:
        cert = adv.record_outcome(db, learner, product, row, body.result, note, body.retake_after)
    except (ValueError, RuntimeError) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    rec = oral.stamp_outcome(db, row.id, sitting, body.result, cert.id if cert else None)
    log.info("Oral outcome %s recorded for row %s by %s", body.result, row.id, admin)
    out = {"candidate": adv.admin_out(db, row), "record": oral.record_out(rec) if rec else None}
    if cert is not None:
        out["certificate"] = _cert_admin_out(db, cert)
    return out
