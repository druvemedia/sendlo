"""Resolves `template_id` references inside SEND_DM/PUBLIC_REPLY step
config into a materialized `message_template` snapshot, so every
downstream consumer (validation, publishing, execution) only ever needs
to know about `message_template` — never about `MessageTemplate` itself.

Runs before `validate_workflow`/persistence in both `WorkflowService.
publish_workflow` and the `/automation/workflow/analyze` preview
endpoint, so a creator sees the same "template not found" / "unsupported
variable" errors while previewing as they would at publish time.

Each run always re-reads the template's *current* content — a creator
who selects a template is bound to it live until the moment they publish;
the resulting snapshot is what gets frozen into that published version,
never a live pointer (see `MessageTemplate`/`Workflow` immutability
notes).
"""

import uuid

from app.services.message_template_service import MessageTemplateService
from sendlo_shared.enums import StepType
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.templates import WORKFLOW_SUPPORTED_VARIABLES

_TEMPLATE_STEP_TYPES = {StepType.SEND_DM, StepType.PUBLIC_REPLY}


def _error(step_order, message: str) -> dict:
    return {"step": step_order, "field": "template_id", "message": message}


async def resolve_step_templates(
    steps: list[dict], *, user_id: uuid.UUID, template_service: MessageTemplateService
) -> list[dict]:
    """Mutates each step's `config` in place when it carries a
    `template_id`, replacing it with a materialized `message_template`.
    Returns every problem found across every step (not fail-fast on the
    first), same convention as `workflow_validation.validate_step_configs`.
    """
    errors: list[dict] = []

    for step in steps:
        try:
            step_type = StepType(step.get("step_type"))
        except ValueError:
            continue
        if step_type not in _TEMPLATE_STEP_TYPES:
            continue

        config = step.get("config") or {}
        template_id = config.get("template_id")
        if not template_id:
            continue

        try:
            template_uuid = uuid.UUID(str(template_id))
        except (ValueError, AttributeError):
            errors.append(_error(step.get("step_order"), "template_id must be a valid UUID"))
            continue

        try:
            template = await template_service.get_template(user_id=user_id, template_id=template_uuid)
        except NotFoundException:
            errors.append(_error(step.get("step_order"), "Template not found"))
            continue

        unsupported = sorted(set(template.variables) - WORKFLOW_SUPPORTED_VARIABLES)
        if unsupported:
            errors.append(
                _error(
                    step.get("step_order"),
                    f"Template uses variable(s) not supported in workflow steps: {', '.join(unsupported)}",
                )
            )
            continue

        config["template_id"] = str(template.id)
        config["message_template"] = template.content
        step["config"] = config

    return errors
