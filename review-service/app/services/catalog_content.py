"""Shared question-set content validation + persistence.

Both write paths — the admin bulk-upsert (`CatalogService`) and the
AI draft generator (`QuestionnaireDraftService`) — run every question tree
through `validate_and_normalize_questions` and persist it with
`persist_questions`, so AI-generated data is held to exactly the same
domain rules as manually supplied catalog data (RC-2 AI plan §5).
"""

import uuid

from app.models.enums import QuestionKind
from app.repositories.catalog_repository import CatalogRepository
from sendlo_shared.exceptions import ValidationException

MAX_QUESTIONS = 50
MAX_OPTIONS = 30
MAX_PROMPT_CHARS = 4000
MAX_LABEL_CHARS = 500


def _require_str(value, field: str, *, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationException(f"{field} is required")
    v = value.strip()
    if len(v) > max_len:
        raise ValidationException(f"{field} must be at most {max_len} characters")
    return v


def _require_slug(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationException(f"{field} is required")
    v = value.strip()
    if len(v) > 120 or any(c.isspace() for c in v):
        raise ValidationException(f"{field} must be a slug (<=120 chars, no whitespace)")
    return v


def _parse_kind(value) -> QuestionKind:
    try:
        return QuestionKind(value)
    except ValueError as exc:
        raise ValidationException(
            f"question.kind must be one of {[k.value for k in QuestionKind]}"
        ) from exc


def validate_and_normalize_questions(
    questions, *, max_questions: int = MAX_QUESTIONS
) -> list[dict]:
    """Validate a raw question tree (from admin payload or AI output) and
    return a normalized list of dicts. Raises `ValidationException` on any
    problem; never partially accepts."""
    if not isinstance(questions, list) or not questions:
        raise ValidationException("A question set needs at least one question")
    if len(questions) > min(max_questions, MAX_QUESTIONS):
        raise ValidationException(
            f"A question set may have at most {min(max_questions, MAX_QUESTIONS)} questions"
        )

    normalized: list[dict] = []
    seen_prompts: set[str] = set()
    for idx, q in enumerate(questions):
        if not isinstance(q, dict):
            raise ValidationException("Each question must be an object")
        kind = _parse_kind(q.get("kind"))
        prompt = _require_str(q.get("prompt"), "question.prompt", max_len=MAX_PROMPT_CHARS)
        prompt_key = prompt.casefold()
        if prompt_key in seen_prompts:
            raise ValidationException(f"Duplicate question prompt: {prompt!r}")
        seen_prompts.add(prompt_key)

        raw_options = q.get("options") or []
        options: list[dict] = []
        if kind in (QuestionKind.SINGLE_SELECT, QuestionKind.MULTI_SELECT):
            if not isinstance(raw_options, list) or not raw_options:
                raise ValidationException(f"{kind.value} question {prompt!r} needs at least one option")
            if len(raw_options) > MAX_OPTIONS:
                raise ValidationException(f"A question may have at most {MAX_OPTIONS} options")
            seen_values: set[str] = set()
            for o_idx, opt in enumerate(raw_options):
                if not isinstance(opt, dict):
                    raise ValidationException("Each option must be an object")
                value = _require_slug(opt.get("value"), "option.value")
                if value in seen_values:
                    raise ValidationException(f"Duplicate option value {value!r} in question {prompt!r}")
                seen_values.add(value)
                options.append(
                    {
                        "value": value,
                        "label": _require_str(opt.get("label"), "option.label", max_len=MAX_LABEL_CHARS),
                        "position": int(opt.get("position", o_idx)),
                    }
                )
        elif raw_options:
            raise ValidationException("TEXT questions must not carry options")

        max_length = q.get("max_length") if kind is QuestionKind.TEXT else None
        if max_length is not None and (not isinstance(max_length, int) or max_length < 1 or max_length > 50000):
            raise ValidationException("question.max_length must be an integer 1..50000")

        normalized.append(
            {
                "kind": kind,
                "prompt": prompt,
                "position": int(q.get("position", idx)),
                "is_required": bool(q.get("required", q.get("is_required", False))),
                "max_length": max_length,
                "options": options,
            }
        )
    return normalized


async def persist_questions(
    catalog_repo: CatalogRepository, *, question_set_version_id: uuid.UUID, questions: list[dict]
) -> int:
    """Write the already-validated/normalized questions + options onto a
    version. Returns the question count."""
    for q in questions:
        question_row = await catalog_repo.create_question(
            question_set_version_id=question_set_version_id,
            kind=q["kind"],
            prompt=q["prompt"],
            position=q["position"],
            is_required=q["is_required"],
            max_length=q["max_length"],
        )
        for opt in q["options"]:
            await catalog_repo.create_option(
                question_id=question_row.id,
                value=opt["value"],
                label=opt["label"],
                position=opt["position"],
            )
    return len(questions)
