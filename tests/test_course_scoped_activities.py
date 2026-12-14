"""The worker speaks the course-scoped contract of TutoriaApi migration
MoveActivitiesToCourseScope (TutoriaApi/TODO.md, "tutoria-worker follow-up"):

- quiz-upload jobs arrive as {job_id, course_id} (SqsMessagingService.SendQuizUploadJobAsync,
  also the WorkerJobs payload) and the old {job_id, module_id} shape is rejected;
- QuizUploadJobs is read by CourseId (the model has no ModuleId);
- QuizExtractorService takes a Course and writes Quiz.course_id with module_id NULL,
  numbering after the course's highest question;
- AI generation stays module-triggered but writes course_id = the module's course, keeps
  module_id only as provenance, and numbers after the course's highest question.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Assignment, Course, File, Module, Quiz, QuizDifficulty, QuizUploadJob
from app.services.quiz_extractor import QuizExtractorService
from app.services.quiz_generator import QuizGeneratorService
from app.workers import sqs_worker


def _question(text="Q?"):
    opts = {k: {"text": f"{k} text", "explanation": f"{k} why"} for k in "ABCD"}
    return {"question": text, "options": opts, "correct_answer": "B", "difficulty": "easy", "concepts": ["x"]}


@pytest.fixture
def db_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [t.__table__ for t in (Course, Module, File, Quiz, QuizUploadJob, Assignment)]
    Course.metadata.create_all(engine, tables=tables)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture
def world(db_factory):
    db = db_factory()
    course = Course(name="Cálculo", code="CALC", university_id=1)
    other = Course(name="Outro", code="OUT", university_id=1)
    db.add_all([course, other])
    db.flush()
    m1 = Module(name="M1", code="M1", system_prompt="p", course_id=course.id, semester=1, year=2026)
    m2 = Module(name="M2", code="M2", system_prompt="p", course_id=course.id, semester=1, year=2026)
    db.add_all([m1, m2])
    db.flush()
    # A question generated earlier from module 1 (#12) and one in another course (#90).
    base = dict(question_text="old", difficulty="easy", option_a="a", option_b="b", option_c="c", option_d="d",
                correct_answer="A", explanation_a="a", explanation_b="b", explanation_c="c", explanation_d="d")
    db.add(Quiz(course_id=course.id, module_id=m1.id, question_number=12, **base))
    db.add(Quiz(course_id=other.id, module_id=None, question_number=90, **base))
    db.commit()
    return SimpleNamespace(db=db, course=course, other=other, m1=m1, m2=m2)


def test_schema_contract_is_course_scoped():
    assert "CourseId" in QuizUploadJob.__table__.c and "ModuleId" not in QuizUploadJob.__table__.c
    # The course owns the task; ModuleId (TutoriaApi AddCourseOutline) is only an optional placement in the outline.
    assert Assignment.__table__.c.CourseId.nullable is False
    assert Assignment.__table__.c.ModuleId.nullable is True
    assert Quiz.__table__.c.CourseId.nullable is False
    assert Quiz.__table__.c.ModuleId.nullable is True


def test_quiz_upload_message_is_processed_by_course(db_factory, world):
    job = QuizUploadJob(course_id=world.course.id, status="pending", input_s3_key="quiz-uploads/1/a.pdf",
                        original_filename="a.pdf")
    world.db.add(job)
    world.db.commit()

    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"pdf"))}
    seen = {}

    async def fake_extract(self, text, name):
        seen["course_id"] = self.course.id
        return [_question()]

    with patch.object(sqs_worker, "SessionLocal", db_factory), \
            patch("app.core.aws.s3_client", return_value=s3), \
            patch("app.services.quiz_extractor.extract_text_from_file", return_value="texto"), \
            patch.object(QuizExtractorService, "extract_from_text", fake_extract):
        asyncio.run(sqs_worker._process_quiz_upload_message({"job_id": job.id, "course_id": world.course.id}))

    stored = db_factory().get(QuizUploadJob, job.id)
    assert stored.status == "completed"
    assert stored.extracted_count == 1
    assert json.loads(stored.extracted_questions_json)[0]["question"] == "Q?"
    assert seen["course_id"] == world.course.id


@pytest.mark.parametrize("body", [{"job_id": 1, "module_id": 5}, {"job_id": 1}])
def test_quiz_upload_message_without_course_id_is_rejected(body):
    with pytest.raises(ValueError, match="course_id"):
        asyncio.run(sqs_worker._process_quiz_upload_message(body))


def test_extractor_saves_into_the_course_bank_without_module(world):
    saved = QuizExtractorService(world.course, world.db).save_extracted_questions([_question("A"), _question("B")])
    assert [(q.course_id, q.module_id, q.question_number, q.source) for q in saved] == [
        (world.course.id, None, 13, "uploaded"),
        (world.course.id, None, 14, "uploaded"),
    ]


def test_generation_writes_course_id_and_module_provenance(world):
    # The worker loads the Module with its files; only these attributes are read.
    module = SimpleNamespace(id=world.m2.id, course_id=world.m2.course_id, name="M2", description="",
                             tutor_language="pt-br", files=[SimpleNamespace(is_active=True, name="a.pdf")])
    service = QuizGeneratorService(module, world.db)
    context = MagicMock()
    context.build_context_for_prompt = AsyncMock(return_value={"context": "material", "files_used": ["a.pdf"]})

    with patch("app.services.quiz_generator.DocumentContextService", return_value=context), \
            patch.object(service, "_call_ai_for_quiz", AsyncMock(return_value="[]")), \
            patch.object(service, "_parse_ai_response", side_effect=lambda _t: [_question("n1"), _question("n2")]), \
            patch.object(service, "_randomize_option_order", side_effect=lambda q: q):
        quizzes = asyncio.run(service.generate_quiz_bank(count=5))

    assert {(q.course_id, q.module_id) for q in quizzes} == {(world.course.id, world.m2.id)}
    # Numbering continues after the course's #12 (from module 1), not after module 2's own questions
    # and not after the other course's #90.
    assert min(q.question_number for q in quizzes) == 13
    assert {q.difficulty for q in quizzes} == {d.value for d in QuizDifficulty}
