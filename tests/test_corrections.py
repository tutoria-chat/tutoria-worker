"""
Pricing v3 in the worker: answers beyond the first 10 of a test get a note instead of
the AI, and a failed job (or a failed student test) gives its corrections back.
"""
import asyncio
import json
from datetime import datetime, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services import correction_refund as cr
from app.services import grading_scoring as scoring
from app.services import grading_service as gs


class _Fake(gs.GradingService):
    def __init__(self):
        super().__init__(db=None)
        self.sent = []

    async def _call_ai_for_student(self, questions, course_context, grading_criteria=None):
        self.sent = [q["slot"] for q in questions]
        return [{"slot": q["slot"], "comment": "ok"} for q in questions]

    async def _score_student(self, questions, course_context, grading_criteria=None):
        self.sent = [q["slot"] for q in questions]
        return [{"slot": q["slot"], "comment": "ok", "nota": "1", "confianca": "alta", "revisar": "",
                 "justificativa": ""} for q in questions]


SUB = {
    "id": "M1", "name": "Ana", "quiz_cmid": 7,
    "questions": [
        {"slot": 10, "attemptid": 55, "answer": "dez", "max_mark": 1},
        {"slot": 11, "attemptid": 55, "answer": "onze", "max_mark": 1, "skip_reason": "question_limit"},
    ],
}


def test_answers_over_the_limit_get_the_note_and_never_reach_the_ai():
    svc = _Fake()
    rows = asyncio.run(svc._grade_submission(SUB, "", None, score_mode=False))
    assert svc.sent == [10]
    by_slot = {r["slot"]: r for r in rows}
    assert by_slot["11"]["comentario"] == gs.QUESTION_LIMIT_NOTE
    assert "10 questões discursivas" in by_slot["11"]["comentario"]


def test_answers_over_the_limit_in_score_mode_have_no_grade():
    svc = _Fake()
    rows = asyncio.run(svc._grade_submission(SUB, "", None, score_mode=True))
    row = {r["slot"]: r for r in rows}["11"]
    assert row["nota"] == "" and row["revisar"] == scoring.REVIEW_NOT_GRADED


def test_attempt_key_matches_tutoriaapi():
    assert cr.attempt_key(SUB) == "attempt:55"
    assert cr.attempt_key({"matricula": "2024-1", "questions": [{"slot": 1}]}) == "student:2024-1"


def _db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as c:
        c.execute(text('CREATE TABLE "CorrectionLedgers" ("Id" INTEGER PRIMARY KEY, "AttemptKey" TEXT, '
                       '"UnitsConsumed" INT, "ContractId" INT, "Analyses" INT, "LastResetAt" TIMESTAMP)'))
        c.execute(text('CREATE TABLE "CorrectionAnalyses" ("Id" INTEGER PRIMARY KEY, "LedgerId" INT, '
                       '"AnswerKey" TEXT, "AnalysedAt" TIMESTAMP, "RequestRef" TEXT)'))
    return sessionmaker(bind=engine)()


def _seed(db):
    t0 = datetime(2026, 12, 18, 10, 0)
    db.execute(text('INSERT INTO "CorrectionLedgers" VALUES (1, \'attempt:55\', 1, 3, 2, NULL), '
                    '(2, \'attempt:56\', 1, 3, 1, NULL)'))
    db.execute(text('INSERT INTO "CorrectionAnalyses" ("LedgerId", "AnswerKey", "AnalysedAt", "RequestRef") VALUES '
                    '(1, \'1\', :a, \'job:7\'), (1, \'1\', :b, \'job:8\'), (2, \'1\', :b, \'job:8\')'),
               {"a": t0, "b": t0 + timedelta(hours=1)})
    db.commit()


def _ledger(db, i):
    return db.execute(text('SELECT "UnitsConsumed", "ContractId", "Analyses" FROM "CorrectionLedgers" WHERE "Id" = :i'),
                      {"i": i}).fetchone()


def test_failed_job_gives_everything_back_and_frees_first_units():
    db = _db()
    _seed(db)
    assert cr.give_back(db, 8) == 2
    assert tuple(_ledger(db, 1)) == (1, 3, 1)      # job 7 still analysed it: unit stays, 1 analysis left
    assert tuple(_ledger(db, 2)) == (0, None, 0)   # only job 8 touched it: the unit goes back


def test_failed_student_gives_back_only_that_test():
    db = _db()
    _seed(db)
    assert cr.give_back(db, 8, ["attempt:56"]) == 1
    assert tuple(_ledger(db, 1)) == (1, 3, 2)
    assert tuple(_ledger(db, 2)) == (0, None, 0)


def test_give_back_without_tables_never_raises():
    engine = create_engine("sqlite://")
    db = sessionmaker(bind=engine)()
    assert cr.give_back(db, 1) == 0
