"""
Corrections (pricing v3): give back what a grading job never delivered.

TutoriaApi records the analyses of a job when it is created (CorrectionAnalyses with
RequestRef "job:{id}", under one CorrectionLedgers row per student test). When the whole
job fails, or one student's test fails inside it, those analyses are deleted here; a test
left with no analyses at all gives its unit back to the contract's balance.

Raw SQL on the shared Postgres (TutoriaApi owns the tables). Never raises: a failed
give-back is logged and the grading result is unaffected.
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Iterable, Optional

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def _str(value) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def attempt_key(submission: dict) -> str:
    """The test's key as TutoriaApi builds it (CorrectionRules.Parse)."""
    for q in submission.get("questions") or []:
        if isinstance(q, dict) and _str(q.get("attemptid")):
            return f"attempt:{_str(q.get('attemptid'))}"[:100]
    for name in ("id", "matricula", "userid", "idnumber", "student_id", "email", "name"):
        if _str(submission.get(name)):
            return f"student:{_str(submission.get(name))}"[:100]
    return "student:?"


def give_back(db: Session, job_id: int, attempt_keys: Optional[Iterable[str]] = None) -> int:
    """Deletes the job's analyses (of these tests only, when given). Returns the analyses removed."""
    ref = f"job:{job_id}"
    keys = list(attempt_keys) if attempt_keys is not None else None
    if keys is not None and not keys:
        return 0
    try:
        sql = (
            'SELECT a."Id", a."LedgerId" FROM "CorrectionAnalyses" a '
            'JOIN "CorrectionLedgers" l ON l."Id" = a."LedgerId" WHERE a."RequestRef" = :ref'
        )
        params: dict = {"ref": ref}
        stmt = text(sql)
        if keys is not None:
            stmt = text(sql + ' AND l."AttemptKey" IN :keys').bindparams(bindparam("keys", expanding=True))
            params["keys"] = keys
        rows = db.execute(stmt, params).fetchall()
        if not rows:
            return 0
        ids = [r[0] for r in rows]
        ledgers = sorted({r[1] for r in rows})
        db.execute(text('DELETE FROM "CorrectionAnalyses" WHERE "Id" IN :ids').bindparams(
            bindparam("ids", expanding=True)), {"ids": ids})
        for ledger_id in ledgers:
            reset_at = db.execute(text('SELECT "LastResetAt" FROM "CorrectionLedgers" WHERE "Id" = :id'),
                                  {"id": ledger_id}).scalar()
            left = db.execute(text('SELECT "AnswerKey", "AnalysedAt" FROM "CorrectionAnalyses" WHERE "LedgerId" = :id'),
                              {"id": ledger_id}).fetchall()
            if not left:
                db.execute(text('UPDATE "CorrectionLedgers" SET "UnitsConsumed" = 0, "ContractId" = NULL, '
                                '"Analyses" = 0 WHERE "Id" = :id'), {"id": ledger_id})
                continue
            since = [r[0] for r in left if reset_at is None or _after(r[1], reset_at)]
            highest = max(Counter(since).values()) if since else 0
            db.execute(text('UPDATE "CorrectionLedgers" SET "Analyses" = :n WHERE "Id" = :id'),
                       {"n": highest, "id": ledger_id})
        db.commit()
        logger.info("Gave back %d analysis(es) of grading job %s (%d test(s))", len(ids), job_id, len(ledgers))
        return len(ids)
    except Exception:
        db.rollback()
        logger.warning("Giving back the corrections of grading job %s failed", job_id, exc_info=True)
        return 0


def _after(at, reset_at) -> bool:
    try:
        if getattr(at, "tzinfo", None) is None and getattr(reset_at, "tzinfo", None) is not None:
            reset_at = reset_at.replace(tzinfo=None)
        if getattr(at, "tzinfo", None) is not None and getattr(reset_at, "tzinfo", None) is None:
            at = at.replace(tzinfo=None)
        return at > reset_at
    except TypeError:
        return str(at) > str(reset_at)
