"""
Effective assistant instructions of a module (course-wide default with module override).

The rule (mirrored by TutoriaApi ``Core/Utilities/AssistantInstructionsRule.cs``, keep both in sync):

1. the module's own ``SystemPrompt`` when it is non-empty after trimming;
2. otherwise the course's ``AssistantInstructions`` when non-empty after trimming;
3. otherwise ``fallback``: whatever the caller used before course instructions existed, so a
   module and course without instructions behave exactly as before.

Text is returned as stored (only all-blank text is skipped). Only real strings count: a value
of another type (a test double, a missing column) is treated as "no instructions".
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def effective_instructions(
    module_prompt: Optional[str],
    course_instructions: Optional[str],
    fallback: Optional[str] = None,
) -> Optional[str]:
    """The rule on plain values."""
    if _has_text(module_prompt):
        return module_prompt
    if _has_text(course_instructions):
        return course_instructions
    return fallback


def course_instructions_of(module: Any) -> Optional[str]:
    """``module.course.assistant_instructions``, or None when it cannot be read (no course, detached object)."""
    try:
        course = getattr(module, "course", None)
        value = getattr(course, "assistant_instructions", None) if course is not None else None
    except Exception as exc:  # e.g. DetachedInstanceError: keep the module's behaviour from before
        logger.warning("Could not read the course instructions of module %s: %s", getattr(module, "id", "?"), exc)
        return None
    return value if isinstance(value, str) else None


def effective_module_instructions(module: Any, fallback: Optional[str] = None) -> Optional[str]:
    """
    The rule for a Module ORM object. The course is only loaded when the module has no instructions
    of its own, so the common case costs no extra query.
    """
    own = getattr(module, "system_prompt", None)
    if _has_text(own):
        return own
    return effective_instructions(None, course_instructions_of(module), fallback)
