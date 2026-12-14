"""Assignment feedback follows the course-wide assistant instructions when the module has none
(tutoria_shared.utils.assistant_instructions, mirrored by TutoriaApi AssistantInstructionsRule)."""
from types import SimpleNamespace

from app.services.feedback_service import _build_feedback_prompt


def _assignment():
    return SimpleNamespace(title="Ensaio", description="Escreva", keywords=None)


def _module(prompt, course_instructions=None):
    return SimpleNamespace(id=1, tutor_language="pt-br", system_prompt=prompt,
                           course=SimpleNamespace(assistant_instructions=course_instructions))


def _prompt(module):
    return _build_feedback_prompt(_assignment(), module, "texto da tarefa", "texto do aluno", "")


def test_module_without_prompt_uses_course_default():
    assert "INSTRUCOES-DO-CURSO" in _prompt(_module("", "INSTRUCOES-DO-CURSO"))


def test_module_prompt_wins_over_course_default():
    text = _prompt(_module("INSTRUCOES-DO-MODULO", "INSTRUCOES-DO-CURSO"))
    assert "INSTRUCOES-DO-MODULO" in text
    assert "INSTRUCOES-DO-CURSO" not in text


def test_without_any_instructions_prompt_is_unchanged():
    # Before course instructions existed an empty module prompt added no block.
    assert _prompt(_module("", None)) == _prompt(SimpleNamespace(id=1, tutor_language="pt-br", system_prompt="", course=None))


def test_worker_models_map_the_new_columns():
    from app.models.assignment import Assignment
    from app.models.course import Course
    from app.models.module import Module

    assert Course.__table__.c.AssistantInstructions.nullable
    assert not Module.__table__.c.Position.nullable
    assert Assignment.__table__.c.ModuleId.nullable
