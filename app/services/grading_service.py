"""
Correction-assistant service — AI-powered batch feedback on written answers.

Two modes, chosen per job (GradingJob.GradingMode, snapshotted by TutoriaApi):

  feedback (default for every institution) — formative feedback drafts only. The
      AI never assigns or suggests a grade: the CSV has NO grade column at all; the
      teacher assigns the grade in Moodle.
  score (corporate training, or an education institution whose safeguards
      attestation was recorded — see grading_scoring.py) — the AI also maps each
      answer to rubric criteria; this code adds the points into a suggested grade,
      with confidence, review reasons and per-criterion evidence. A person confirms
      (for an education institution the professor reads every answer and decides).
      Re-checked against the university at processing time.

Input  : JSON file uploaded to S3 (Moodle-compatible format)
Output : CSV  → S3
  feedback: matricula,email,cmid,slot,attemptid,comentario,max_mark,name,question_text,answer
  score   : the same + nota,confianca,revisar,justificativa

Flow:
  1. Load GradingJob from DB, set status → processing
  2. Download input JSON from S3
  3. Parse JSON with field normalizer (handles snake/camel/Pascal)
  4. Load course context: all modules → all active files → extracted text
  5. For each student: batch-grade all non-empty answers in ONE AI call
     - Empty answers → comentario="Resposta não fornecida" (no AI call)
  6. Build CSV and upload to S3
  7. Update DB: status=completed or failed
"""

import asyncio
import csv
import io
import json
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from botocore.exceptions import ClientError
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.models import Module, File
from app.models.ai_model import AIModel
from app.models.grading_job import GradingJob
from app.services import grading_scoring as scoring

logger = logging.getLogger(__name__)

# Maximum course context characters sent to the AI (prevents context window overflow)
MAX_CONTEXT_CHARS = 25_000

# Pricing v3: TutoriaApi marks answers beyond the first 10 open answers of a test.
QUESTION_LIMIT = "question_limit"
QUESTION_LIMIT_NOTE = (
    "Não analisada: a Tutoria analisa até 10 questões discursivas por prova "
    "(as 10 primeiras encontradas). Corrija esta questão sem a sugestão."
)


# ---------------------------------------------------------------------------
# HTML stripper + base64 image extractor
# ---------------------------------------------------------------------------

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_SLUG_UNSAFE_RE = re.compile(r"[^\w\s-]")
_SLUG_WHITESPACE_RE = re.compile(r"[\s_-]+")

_BASE64_IMG_RE = re.compile(
    r'<img[^>]+src=["\']?(data:image/[^;]+;base64,[A-Za-z0-9+/=]+)["\']?',
    re.IGNORECASE,
)
# Cap images per question to avoid blowing API limits (base64 images are large)
_MAX_IMAGES_PER_QUESTION = 3


def _strip_html(html: str) -> str:
    """Remove HTML tags and collapse whitespace."""
    text = _HTML_TAG_RE.sub(" ", html)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _slugify(name: str, max_len: int = 40) -> str:
    """Convert a course name into a safe filename slug."""
    slug = _SLUG_UNSAFE_RE.sub("", name.lower())
    slug = _SLUG_WHITESPACE_RE.sub("_", slug)
    return slug.strip("_")[:max_len] or "course"


def _extract_base64_images(html: str) -> list[str]:
    """Return a list of data URIs ('data:image/png;base64,...') found in HTML."""
    return _BASE64_IMG_RE.findall(html)[:_MAX_IMAGES_PER_QUESTION]


def _get_question_text(q: dict) -> str:
    """
    Return the best available question text.
    Prefers plain-text 'question_text'; falls back to stripping HTML from
    'question_text_html' (present in newer Moodle exports).
    """
    plain = str(q.get("question_text") or "").strip()
    if plain:
        return plain
    html = str(q.get("question_text_html") or "").strip()
    return _strip_html(html) if html else ""


def _get_question_images(q: dict) -> list[str]:
    """
    Extract base64 images embedded in the question HTML and/or answer HTML.
    Covers both question context images and image-based student answers.
    """
    images: list[str] = []
    for field in ("question_text_html", "answer_html"):
        html = str(q.get(field) or "").strip()
        if html:
            images.extend(_extract_base64_images(html))
    # Also handle plain answer field if it looks like HTML with an img tag
    answer_raw = str(q.get("answer") or q.get("answer_text") or "").strip()
    if answer_raw and "<img" in answer_raw:
        images.extend(_extract_base64_images(answer_raw))
    return images[:_MAX_IMAGES_PER_QUESTION]


def _get_answer(q: dict) -> str:
    """
    Return the student's answer, accepting several field names used across
    Moodle export versions. Strips HTML if the answer contains markup.
    """
    raw = str(
        q.get("answer")
        or q.get("answer_text")
        or q.get("response")
        or q.get("responsesummary")
        or ""
    ).strip()
    # If the answer is HTML (e.g. rich text editor output), strip tags for the text portion
    if raw and ("<" in raw and ">" in raw):
        return _strip_html(raw)
    return raw


def _get_gabarito(q: dict) -> str:
    """
    Return the question's reference answer / rubric (Moodle "general feedback"),
    which typically holds the "Gabarito orientador" + expected feedback. Used as
    the primary grading reference when present. HTML is stripped.
    """
    raw = str(
        q.get("feedback")
        or q.get("general_feedback")
        or q.get("generalfeedback")
        or q.get("gabarito")
        or ""
    ).strip()
    return _strip_html(raw) if raw else ""


def _get_rubric(q: dict) -> str:
    """The question's rubric for score mode: Moodle's "Informações para avaliadores"
    (grader info) on essay questions, sent by the plugin as grader_info."""
    raw = str(q.get("grader_info") or q.get("graderinfo") or q.get("rubric") or "").strip()
    return _strip_html(raw) if raw else ""


_EMAIL_PREFIX_RE = re.compile(r"^\s*\d+\s*,\s*")


def _clean_email(email: str) -> str:
    """
    Strip the leading "<n>, " sequence prefix some Moodle exports prepend
    (e.g. "1, aluno@example.com" → "aluno@example.com"). Emails never start
    with digits+comma, so this is safe.
    """
    return _EMAIL_PREFIX_RE.sub("", str(email or "")).strip()


# ---------------------------------------------------------------------------
# Key normalizer
# ---------------------------------------------------------------------------

def _to_snake(key: str) -> str:
    """Convert camelCase / PascalCase / _prefixed to snake_case."""
    key = key.lstrip("_")          # strip Moodle's internal _ prefix
    key = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", key)
    key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    return key.lower()


def _normalize(obj: Any) -> Any:
    """Recursively normalize dict keys to snake_case."""
    if isinstance(obj, dict):
        return {_to_snake(k): _normalize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize(i) for i in obj]
    return obj


# ---------------------------------------------------------------------------
# Course context builder
# ---------------------------------------------------------------------------

async def _build_course_context(course_id: int, db: Session) -> str:
    """
    Load extracted text from all active files across all active modules of
    the course. Prefers summarized_text for large files to stay under token limits.
    """
    modules = (
        db.query(Module)
        .options(joinedload(Module.files))
        .filter(Module.course_id == course_id, Module.is_active == True)
        .all()
    )

    parts: list[str] = []
    total_chars = 0

    for module in modules:
        active_files: list[File] = [f for f in (module.files or []) if f.is_active]
        for file in active_files:
            if total_chars >= MAX_CONTEXT_CHARS:
                break

            # Pick best available text
            text = file.summarized_text if (
                file.summarized_text and
                file.extracted_text and
                len(file.extracted_text) > 25_000
            ) else file.extracted_text

            if not text and file.transcript_text:
                text = file.transcript_text

            if not text:
                continue

            remaining = MAX_CONTEXT_CHARS - total_chars
            snippet = text[:remaining]
            parts.append(f"=== {file.name} ===\n{snippet}\n")
            total_chars += len(snippet)

        if total_chars >= MAX_CONTEXT_CHARS:
            break

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# AI provider chain (mirrors quiz_extractor.py pattern)
# ---------------------------------------------------------------------------

def _get_provider_chain(db: Session) -> list[dict]:
    """DB-configured UseForFileExtraction models first, then config fallback."""
    try:
        db_models = (
            db.query(AIModel)
            .filter(
                AIModel.use_for_file_extraction == True,
                AIModel.is_active == True,
                AIModel.is_deprecated == False,
            )
            .all()
        )
        if db_models:
            chain = [{"provider": m.provider.lower(), "model": m.model_name} for m in db_models]
            logger.info("Grading using DB-configured models: %s", [c["model"] for c in chain])
            return chain
    except Exception as exc:
        logger.warning("Failed to query DB for extraction models: %s", exc)

    primary = settings.FILE_PROCESSING_PROVIDER.lower()
    fallback_str = getattr(settings, "FILE_PROCESSING_FALLBACK_CHAIN", "openai")
    fallbacks = [p.strip().lower() for p in fallback_str.split(",") if p.strip()]
    chain = [{"provider": p, "model": None} for p in [primary] + fallbacks]
    logger.info("Grading using config-based chain: %s", [c["provider"] for c in chain])
    return chain


def _build_user_content(user_prompt: str, images: list[str], provider: str) -> Any:
    """
    Build the user message content for the given provider.
    Returns a plain string when there are no images (universal compatibility).
    Returns a multimodal list when images are present, formatted per provider.
    DeepSeek has no vision support — images are ignored (noted in prompt instead).
    """
    if not images or provider == "deepseek":
        return user_prompt

    if provider == "anthropic":
        content: list = []
        for data_uri in images:
            try:
                header, b64data = data_uri.split(";base64,", 1)
                media_type = header.split(":", 1)[1]   # e.g. "image/png"
                content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64data},
                })
            except Exception:
                pass  # malformed URI — skip
        content.append({"type": "text", "text": user_prompt})
        return content

    # OpenAI-compatible format (openai, gemini, xai)
    content = [{"type": "text", "text": user_prompt}]
    for data_uri in images:
        content.append({"type": "image_url", "image_url": {"url": data_uri}})
    return content


async def _call_provider(
    provider: str,
    model_name: Optional[str],
    system_prompt: str,
    user_prompt: str,
    db: Session,
    images: Optional[list[str]] = None,
) -> Optional[str]:
    """Call a single AI provider and return raw text response."""
    from types import SimpleNamespace

    images = images or []
    dummy = SimpleNamespace(id=0, ai_model=None, ai_model_id=None, name="grading")

    if provider == "anthropic":
        try:
            from app.services.anthropic_service import AnthropicService
        except ImportError:
            logger.error("anthropic package not installed; skipping")
            return None
        svc = AnthropicService(module=dummy, model_name=model_name, db=db)
        user_content = _build_user_content(user_prompt, images, "anthropic")
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}]
        result = await svc.answer_question_with_history(messages)
        return result.get("response", "")

    if provider == "openai":
        from app.services.ai_service import AIService
        svc = AIService(module=dummy, db=db)
        if model_name:
            svc.model_name = model_name
        client = svc.async_client
    elif provider == "deepseek":
        from app.services.deepseek_service import DeepSeekService
        svc = DeepSeekService(module=dummy, model_name=model_name, db=db)
        client = svc.client
    elif provider == "gemini":
        from app.services.gemini_service import GeminiService
        svc = GeminiService(module=dummy, model_name=model_name, db=db)
        client = svc.client
    elif provider == "xai":
        from app.services.xai_service import XAIService
        svc = XAIService(module=dummy, model_name=model_name, db=db)
        client = svc.client
    else:
        logger.warning("Unsupported grading provider: %s", provider)
        return None

    user_content = _build_user_content(user_prompt, images, provider)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    response = await client.chat.completions.create(
        model=svc.model_name,
        messages=messages,
        max_tokens=8192,
        temperature=0.1,
    )
    return response.choices[0].message.content


async def _call_ai(system_prompt: str, user_prompt: str, db: Session, images: Optional[list[str]] = None) -> str:
    """Try each provider in the chain; raise if all fail. (Also used by ai_summary_worker.)"""
    text, _model = await _call_ai_with_model(system_prompt, user_prompt, db, images)
    return text


async def _call_ai_with_model(system_prompt: str, user_prompt: str, db: Session,
                              images: Optional[list[str]] = None) -> tuple:
    """Like _call_ai, but also returns which model answered: (text, "provider:model")."""
    chain = _get_provider_chain(db)
    last_error = None
    for entry in chain:
        try:
            result = await _call_provider(
                entry["provider"], entry.get("model"), system_prompt, user_prompt, db, images
            )
            if result:
                return result, f"{entry['provider']}:{entry.get('model') or 'default'}"
        except Exception as exc:
            last_error = exc
            logger.warning("Grading: provider %s failed: %s", entry["provider"], exc)
    raise RuntimeError(f"Grading: all AI providers failed. Last error: {last_error}")


# ---------------------------------------------------------------------------
# Parse AI grading response
# ---------------------------------------------------------------------------

def _parse_grading_response(text: str, questions: list[dict]) -> list[dict]:
    """
    Parse the AI JSON response into [{slot, grade, comment}].
    Handles code fences and partial responses.
    Falls back to 0/error-comment for any question the AI didn't cover.
    """
    cleaned = text.strip()
    code_block = re.search(r"```(?:json)?\s*\n?(.*?)```", cleaned, re.DOTALL)
    if code_block:
        cleaned = code_block.group(1).strip()

    parsed: list[dict] = []
    try:
        data = json.loads(cleaned)
        if isinstance(data, list):
            parsed = data
        elif isinstance(data, dict) and "grades" in data:
            parsed = data["grades"]
        elif isinstance(data, dict) and "results" in data:
            parsed = data["results"]
    except json.JSONDecodeError:
        # Try to extract JSON array from partial response
        start = cleaned.find("[")
        end = cleaned.rfind("]") + 1
        if start >= 0 and end > start:
            try:
                parsed = json.loads(cleaned[start:end])
            except json.JSONDecodeError:
                pass

    # Index by slot for O(1) lookup
    by_slot: dict[int, dict] = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        slot = item.get("slot")
        if slot is not None:
            by_slot[int(slot)] = item

    results: list[dict] = []
    for q in questions:
        slot = int(q["slot"])
        if slot in by_slot:
            item = by_slot[slot]
            # Compliance: no grade is parsed or produced — only formative feedback.
            # Accept 'feedback' (current) or 'comment' (legacy) as the text.
            comment = str(item.get("feedback", item.get("comment", ""))).strip() or "—"
        else:
            comment = "Não avaliado"
        results.append({"slot": slot, "comment": comment})

    return results


def _parse_decimal(value: str) -> Decimal:
    try:
        return Decimal(str(value).replace(",", "."))
    except InvalidOperation:
        return Decimal("0")


def _sanitize_comment(text: str) -> str:
    """
    Strip newlines and excessive whitespace from AI-generated comments.
    Newlines inside a CSV field would break row parsing in most tools.
    """
    if not text:
        return "—"
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# S3 helpers
# ---------------------------------------------------------------------------

def _get_s3():
    # AWS S3 or the S3-compatible store at S3_ENDPOINT_URL (app/core/aws.py).
    from app.core.aws import s3_client

    return s3_client()


async def _download_s3_json(s3_key: str) -> list:
    s3 = _get_s3()
    response = await asyncio.to_thread(
        s3.get_object, Bucket=settings.S3_BUCKET_NAME, Key=s3_key
    )
    raw = response["Body"].read()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("Input JSON must be an array of student submissions")
    return _normalize(data)


async def _upload_s3_csv(s3_key: str, csv_bytes: bytes) -> None:
    s3 = _get_s3()
    await asyncio.to_thread(
        s3.put_object,
        Bucket=settings.S3_BUCKET_NAME,
        Key=s3_key,
        Body=csv_bytes,
        ContentType="text/csv",
    )


# ---------------------------------------------------------------------------
# Main grading logic
# ---------------------------------------------------------------------------

class GradingService:
    def __init__(self, db: Session):
        self.db = db

    def _get_course_name(self, course_id: int) -> str:
        from app.models import Course
        course = self.db.query(Course).filter(Course.id == course_id).first()
        return course.name if course else f"course_{course_id}"

    async def process_job(self, job_id: int, course_id: int) -> None:
        """
        Full processing cycle for one grading job.
        Updates DB status throughout. Catches all errors to ensure DB is always updated.
        """
        job: Optional[GradingJob] = self.db.query(GradingJob).filter(GradingJob.id == job_id).first()
        if not job:
            logger.error("GradingJob %s not found in DB", job_id)
            return

        logger.info("🎓 Starting grading job %s for course %s", job_id, course_id)

        # Mark processing
        job.status = "processing"
        job.updated_at = datetime.now(timezone.utc)
        self.db.commit()

        try:
            await self._run(job, course_id)
        except Exception as exc:
            logger.error("❌ Grading job %s failed: %s", job_id, exc, exc_info=True)
            job.status = "failed"
            job.error_message = str(exc)[:2000]
            job.processed_at = datetime.now(timezone.utc)
            job.updated_at = datetime.now(timezone.utc)
            self.db.commit()
            # Nothing was delivered: the job's corrections go back (pricing v3).
            from app.services.correction_refund import give_back
            give_back(self.db, job_id)

    async def _run(self, job: GradingJob, course_id: int) -> None:
        # 1. Download + parse input JSON
        if not job.input_s3_key:
            raise ValueError("GradingJob has no input_s3_key")

        logger.info("Downloading input JSON: %s", job.input_s3_key)
        submissions = await _download_s3_json(job.input_s3_key)
        logger.info("Parsed %d student submission(s)", len(submissions))

        job.total_submissions = len(submissions)
        self.db.commit()

        # 2. Build course context (all modules, all files)
        logger.info("Building course context for course %s…", course_id)
        course_context = await _build_course_context(course_id, self.db)
        logger.info("Course context: %d chars", len(course_context))

        # 3. Which mode? Score only when the job AND the university (re-read now)
        #    both allow it — an education institution needs a recorded attestation.
        #    _score_mode_allowed also records the institution type (prompt wording).
        self._institution_type = None
        score_mode = self._score_mode_allowed(job, course_id)
        self._models_used = set()
        job.prompt_version = (
            scoring.score_prompt_version(self._institution_type) if score_mode
            else scoring.FEEDBACK_PROMPT_VERSION
        )
        self.db.commit()
        logger.info("Grading job %s mode: %s", job.id, "score" if score_mode else "feedback")

        # 4. Grade each student (pass grading_criteria from job)
        grading_criteria: Optional[str] = getattr(job, "grading_criteria", None)
        csv_rows: list[dict] = []
        processed = 0
        failed_tests: list[str] = []

        for submission in submissions:
            try:
                rows = await self._grade_submission(submission, course_context, grading_criteria, score_mode)
                csv_rows.extend(rows)
                processed += 1
                job.processed_submissions = processed
                self.db.commit()
            except Exception as exc:
                logger.error(
                    "Failed to grade submission for student %s: %s",
                    submission.get("id") or submission.get("matricula", "?"),
                    exc,
                    exc_info=True,
                )
                from app.services.correction_refund import attempt_key
                failed_tests.append(attempt_key(submission))
                # Add zero-graded rows with error comment so the CSV is still complete
                matricula = str(
                    submission.get("id") or submission.get("matricula")
                    or submission.get("userid") or submission.get("idnumber") or ""
                )
                email = str(submission.get("email", ""))
                sub_cmid = str(submission.get("quiz_cmid") or submission.get("cmid") or "")
                sub_name = str(submission.get("name", ""))
                for q in submission.get("questions", []):
                    q_cmid = sub_cmid or str(q.get("quiz_cmid") or q.get("cmid") or "")
                    row = {
                        "matricula": matricula,
                        "email": email,
                        "cmid": q_cmid,
                        "slot": str(q.get("slot", "")),
                        "attemptid": str(q.get("attemptid") or ""),
                        "comentario": _sanitize_comment(f"Erro ao processar: {str(exc)[:200]}"),
                        "max_mark": str(q.get("max_mark", "") or ""),
                        "name": sub_name,
                        "question_text": _get_question_text(q),
                        "answer": _get_answer(q),
                    }
                    if score_mode:
                        row.update({"nota": "", "confianca": "baixa",
                                    "revisar": scoring.REVIEW_ERROR, "justificativa": ""})
                    csv_rows.append(row)
                processed += 1
                job.processed_submissions = processed
                self.db.commit()

        # Tests that failed got no feedback: their analyses (and a first unit) go back.
        if failed_tests:
            from app.services.correction_refund import give_back
            give_back(self.db, job.id, failed_tests)

        # 5. Build and upload CSV — filename: COURSENAME_DATEUTC_JOBID.csv
        course_slug = _slugify(self._get_course_name(course_id))
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        result_filename = f"{course_slug}_{date_str}_{job.id}.csv"
        result_key = f"grading-jobs/{course_id}/{job.id}/{result_filename}"
        csv_bytes = _build_csv(csv_rows, score_mode=score_mode)
        logger.info("Uploading result CSV (%d bytes) to %s", len(csv_bytes), result_key)
        await _upload_s3_csv(result_key, csv_bytes)

        # 6. Mark completed (+ audit: which model(s) produced this result)
        job.status = "completed"
        job.result_s3_key = result_key
        job.model_used = (", ".join(sorted(self._models_used)) or None) if self._models_used else None
        if job.model_used and len(job.model_used) > 200:
            job.model_used = job.model_used[:200]
        job.processed_at = datetime.now(timezone.utc)
        job.updated_at = datetime.now(timezone.utc)
        self.db.commit()

        # Audit trail: state plainly which mode ran. In feedback mode the AI produced
        # formative feedback only and no grade (the teacher assigns grades — CNE).
        logger.info(
            "✅ Grading job %s completed — %d submissions, %d CSV rows (%s, prompt %s, model %s)",
            job.id, processed, len(csv_rows),
            f"suggested grades for human confirmation — score mode ({self._institution_type})" if score_mode
            else "formative feedback only, no grade produced by the AI",
            job.prompt_version, job.model_used,
        )

    def _score_mode_allowed(self, job: GradingJob, course_id: int) -> bool:
        """Re-check the university now: the job snapshot alone is not enough."""
        if getattr(job, "grading_mode", "feedback") != scoring.GRADING_MODE_SCORE:
            return False
        from app.models import Course, University
        course = self.db.query(Course).filter(Course.id == course_id).first()
        university = (
            self.db.query(University).filter(University.id == course.university_id).first()
            if course else None
        )
        allowed = university is not None and scoring.score_mode_allowed(
            job.grading_mode, university.institution_type, university.grading_mode,
            getattr(university, "score_attested_at", None),
        )
        if allowed:
            self._institution_type = university.institution_type
        if not allowed:
            logger.warning(
                "Grading job %s asked for score mode but the university no longer allows it — "
                "running feedback only", job.id,
            )
        return allowed

    async def _grade_submission(self, submission: dict, course_context: str, grading_criteria: Optional[str] = None,
                                score_mode: bool = False) -> list[dict]:
        """
        Produce formative feedback for all questions of one student. Returns a
        list of CSV-row dicts (no grade column — the teacher assigns the grade).
        Empty answers get a "Resposta não fornecida" note without an AI call.
        All non-empty answers are batched into a single AI call per student.
        """
        # Accept several common field names for student identifier
        matricula = str(
            submission.get("id")
            or submission.get("matricula")
            or submission.get("userid")
            or submission.get("idnumber")
            or submission.get("student_id")
            or ""
        )
        name = str(submission.get("name", ""))
        email = _clean_email(submission.get("email", ""))
        # Submission-level cmid (falls back to question-level per question)
        submission_cmid = str(submission.get("quiz_cmid") or submission.get("cmid") or "")
        questions: list[dict] = submission.get("questions", [])

        rows: list[dict] = []
        ai_questions: list[dict] = []

        for q in questions:
            slot = str(q.get("slot", ""))
            answer = _get_answer(q)
            max_mark = str(q.get("max_mark", "1") or "1")
            question_text = _get_question_text(q)
            # Prefer question-level cmid when submission-level is absent
            cmid = submission_cmid or str(q.get("quiz_cmid") or q.get("cmid") or "")

            if q.get("skip_reason") == QUESTION_LIMIT and answer:
                # Beyond the first 10 open answers of the test: a system limitation, the
                # professor is told (TutoriaApi marks these answers; nothing is spent on them).
                row = {
                    "matricula": matricula,
                    "email": email,
                    "cmid": cmid,
                    "slot": slot,
                    "attemptid": str(q.get("attemptid") or ""),
                    "comentario": QUESTION_LIMIT_NOTE,
                    "max_mark": max_mark,
                    "name": name,
                    "question_text": question_text,
                    "answer": answer,
                }
                if score_mode:
                    row.update({"nota": "", "confianca": "",
                                "revisar": scoring.REVIEW_NOT_GRADED, "justificativa": ""})
                rows.append(row)
            elif not answer:
                # Empty answer — no AI needed
                row = {
                    "matricula": matricula,
                    "email": email,
                    "cmid": cmid,
                    "slot": slot,
                    "attemptid": str(q.get("attemptid") or ""),
                    "comentario": "Resposta não fornecida",
                    "max_mark": max_mark,
                    "name": name,
                    "question_text": question_text,
                    "answer": answer,
                }
                if score_mode:
                    # Nothing to assess: 0, flagged so a person still sees it.
                    row.update({"nota": "0", "confianca": "alta",
                                "revisar": scoring.REVIEW_EMPTY, "justificativa": ""})
                rows.append(row)
            else:
                ai_questions.append({
                    "slot": q.get("slot"),
                    "question_text": question_text,
                    "answer": answer,
                    "max_mark": max_mark,
                    "cmid": cmid,
                    "attemptid": str(q.get("attemptid") or ""),
                    "gabarito": _get_gabarito(q),
                    "rubric": _get_rubric(q) if score_mode else "",
                    "images": _get_question_images(q),
                })

        if not ai_questions:
            return rows

        # Single AI call for all non-empty answers of this student
        if score_mode:
            graded = await self._score_student(ai_questions, course_context, grading_criteria)
        else:
            graded = await self._call_ai_for_student(ai_questions, course_context, grading_criteria)

        for result in graded:
            # Retrieve the original question data for this slot
            orig_q = next(
                (q for q in ai_questions if str(q["slot"]) == str(result["slot"])),
                {},
            )
            row = {
                "matricula": matricula,
                "email": email,
                "cmid": orig_q.get("cmid", submission_cmid),
                "slot": str(result["slot"]),
                "attemptid": orig_q.get("attemptid", ""),
                # Feedback mode: no grade column — the teacher assigns the grade; the AI never suggests one.
                "comentario": _sanitize_comment(result["comment"]),
                "max_mark": orig_q.get("max_mark", ""),
                "name": name,
                "question_text": orig_q.get("question_text", ""),
                "answer": orig_q.get("answer", ""),
            }
            if score_mode:
                row.update({
                    "nota": result.get("nota", ""),
                    "confianca": result.get("confianca", "baixa"),
                    "revisar": ";".join(result.get("revisar") or []),
                    "justificativa": _sanitize_comment(result.get("justificativa", "")) if result.get("justificativa") else "",
                })
            rows.append(row)

        return rows

    async def _call_ai_for_student(
        self, questions: list[dict], course_context: str, grading_criteria: Optional[str] = None
    ) -> list[dict]:
        """
        One AI call that grades all questions for a single student.
        Returns [{slot, grade, comment}] — one entry per question.
        Passes base64 images (from question HTML or answer HTML) as multimodal content.
        """
        # Collect all images across this student's questions, tagged by slot
        all_images: list[str] = []
        for q in questions:
            imgs = q.get("images") or []
            all_images.extend(imgs)

        # Build questions payload; note image presence per slot so the model knows
        questions_payload = []
        for q in questions:
            entry: dict = {
                "slot": q["slot"],
                "question": q["question_text"],
                "answer": q["answer"],
                "max_mark": q["max_mark"],
            }
            # The reference answer / rubric ("gabarito") from the question, when present —
            # the AI should grade primarily against this.
            if q.get("gabarito"):
                entry["reference_answer"] = q["gabarito"]
            if q.get("images"):
                entry["note"] = f"This question/answer includes {len(q['images'])} image(s) attached to this message."
            questions_payload.append(entry)

        questions_json = json.dumps(questions_payload, ensure_ascii=False, indent=2)

        context_section = (
            f"Course content:\n{course_context}\n\n" if course_context.strip() else ""
        )

        criteria_section = (
            f"Grading criteria defined by the professor:\n{grading_criteria.strip()}\n\n"
            if grading_criteria and grading_criteria.strip()
            else ""
        )

        image_note = (
            f"\nNote: {len(all_images)} image(s) are attached to this message. "
            "Use them to evaluate questions/answers that reference visual content.\n"
            if all_images else ""
        )

        # Compliance (CNE Guidelines for AI in Education, 2026): the AI must NOT
        # correct, evaluate or suggest a grade on discursive answers — not even a
        # draft for the teacher. It only produces formative feedback and, when a
        # rubric is given, a qualitative per-criterion attendance analysis. The
        # grade is the teacher's exclusive responsibility.
        system_prompt = (
            "You are a PEDAGOGICAL CORRECTION ASSISTANT — NOT a grader. You help the teacher "
            "by writing FORMATIVE, CONSTRUCTIVE feedback on each student answer, and, when "
            "grading criteria (a rubric) are provided, a per-criterion analysis of whether each "
            "criterion was met. "
            "You MUST NOT assign, suggest, imply or mention ANY grade, score, mark, number of "
            "points, percentage or letter — not as a value, a range, or a draft. The grade is the "
            "teacher's exclusive decision. Do not say things like 'this deserves', 'worth X', "
            "'X out of Y' or similar. "
            "If a 'reference_answer' (gabarito) is provided, use it ONLY to point out, formatively, "
            "what the answer addressed well and what it missed — never to compute a score. Use the "
            "course content only as supporting context; when images are attached, use them to "
            "interpret visual questions or answers. "
            "For each rubric criterion, state qualitatively whether it was 'atendido', "
            "'parcialmente atendido' or 'não atendido', with a short justification — no numbers or weights. "
            "Write in the SAME LANGUAGE as the question. "
            "Return ONLY valid JSON — no markdown, no explanation outside JSON."
        )

        user_prompt = (
            f"{context_section}"
            f"{criteria_section}"
            f"{image_note}"
            f"Analyse the following student answers and write formative feedback (and, when a "
            f"rubric is given, a per-criterion attended/partially/not-attended analysis) WITHOUT "
            f"any grade:\n{questions_json}\n\n"
            "Return a JSON array:\n"
            '[{"slot": <number>, "feedback": "<formative feedback; no grade, score or number>"}]\n'
            "One entry per question. No other text."
        )

        response_text, model_label = await _call_ai_with_model(system_prompt, user_prompt, self.db, images=all_images or None)
        self._note_model(model_label)
        return _parse_grading_response(response_text, questions)

    async def _score_student(
        self, questions: list[dict], course_context: str, grading_criteria: Optional[str] = None
    ) -> list[dict]:
        """Score mode: rubric points per criterion → suggested grade (prompt per institution type)."""
        all_images: list[str] = []
        for q in questions:
            all_images.extend(q.get("images") or [])
        user_prompt = scoring.build_score_user_prompt(
            questions, course_context, grading_criteria, len(all_images)
        )
        response_text, model_label = await _call_ai_with_model(
            scoring.score_system_prompt(getattr(self, "_institution_type", None)), user_prompt, self.db,
            images=all_images or None
        )
        self._note_model(model_label)
        return scoring.parse_score_response(response_text, questions)

    def _note_model(self, label: Optional[str]) -> None:
        if not hasattr(self, "_models_used"):
            self._models_used = set()
        if label:
            self._models_used.add(label)


# ---------------------------------------------------------------------------
# CSV builder
# ---------------------------------------------------------------------------

FEEDBACK_CSV_FIELDS = ["matricula", "email", "cmid", "slot", "attemptid", "comentario",
                       "max_mark", "name", "question_text", "answer"]
SCORE_CSV_FIELDS = FEEDBACK_CSV_FIELDS + ["nota", "confianca", "revisar", "justificativa"]


def _build_csv(rows: list[dict], score_mode: bool = False) -> bytes:
    """
    Serialize rows to UTF-8-with-BOM CSV bytes.

    Feedback mode has NO grade column — the AI never suggests a grade (CNE
    Guidelines); the teacher assigns it in Moodle. Only score mode (corporate, or an
    attested education institution) adds nota/confianca/revisar/justificativa. Consumers read columns
    by header name, so the extra columns are safe.

    - UTF-8 BOM (﻿) ensures Excel on Windows (Portuguese locale) opens correctly.
    - QUOTE_ALL ensures every field is quoted, preventing any in-field comma from
      being misinterpreted as a column separator.
    """
    output = io.StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=SCORE_CSV_FIELDS if score_mode else FEEDBACK_CSV_FIELDS,
        extrasaction="ignore",
        lineterminator="\r\n",   # Windows-style line endings for Excel compatibility
        quoting=csv.QUOTE_ALL,
    )
    writer.writeheader()
    writer.writerows(rows)
    # Prepend UTF-8 BOM so Excel auto-detects encoding
    return "﻿".encode("utf-8") + output.getvalue().encode("utf-8")
