"""The `SEND_DM` step's `StepExecutor`. Routes through `DeliveryManager`
rather than `InstagramGraphClient` directly — eligibility, account lookup,
rate limiting, and Meta error handling are real, already-battle-tested
behavior worth not duplicating (see `DeliveryManager`'s module docstring).

Milestone M1.5: renders `step.config["message_template"]` via the shared
`TemplateRenderer`, using `VariableResolver`'s minimal
username/keyword/comment/link set — the same tokens the legacy path
supports, resolved from data captured on the execution/step at snapshot
time rather than any live lookup. Instagram-owned variables
(`creator_name`, `media_caption`) aren't resolvable yet; a template using
one renders with that token left literally in place (see
`TemplateRenderer`'s own docstring) until a media-aware step type adds them.

Transport (confirmed live, not just from docs): `execution.conversation_open`
picks Private Reply (before any real reply — comment-id keyed, valid up to
7 days, one-shot per comment) vs. the regular Send API (once a real
conversation has opened, e.g. after a WAIT_FOR_MESSAGE resume). This is a
capability decision keyed on conversation state, not on a step's position
in the workflow: a later SEND_DM before any reply still needs Private
Reply, and a future DM-triggered workflow's first SEND_DM would need the
Send API from the start.

Buttons (`step.config["buttons"]`, optional): a generic capability, not a
one-off "Follow" feature — each item is passed through to Meta verbatim,
shaped `{"type": "web_url"|"postback", "title": ..., "url"|"payload": ...}`.
Confirmed live on *both* transports: a real Button Template sent via
Private Reply rendered correctly and a real tap delivered a real
`messaging_postbacks` webhook. Meta documents at most 3 buttons per Button
Template — validated here, not in `InstagramGraphClient` (that's a thin
API-shape wrapper; this is where step authoring mistakes should surface).
"""

from app.services.delivery_manager import DeliveryManager
from app.services.variable_resolver import VariableResolver
from app.services.workflow_context import WorkflowContext
from sendlo_shared.templates import TemplateRenderer

MAX_BUTTONS = 3
ALLOWED_BUTTON_TYPES = {"web_url", "postback"}


def _validate_buttons(buttons: list[dict]) -> None:
    if len(buttons) > MAX_BUTTONS:
        raise ValueError(f"SEND_DM step config has {len(buttons)} buttons; Meta allows at most {MAX_BUTTONS}")
    for button in buttons:
        button_type = button.get("type")
        if button_type not in ALLOWED_BUTTON_TYPES:
            raise ValueError(f"SEND_DM step config has an unsupported button type: {button_type!r}")


class SendDMExecutor:
    def __init__(
        self,
        *,
        delivery_manager: DeliveryManager,
        renderer: TemplateRenderer | None = None,
        resolver: VariableResolver | None = None,
    ) -> None:
        self._delivery_manager = delivery_manager
        self._renderer = renderer or TemplateRenderer()
        self._resolver = resolver or VariableResolver()

    async def execute(self, context: WorkflowContext, step) -> None:
        template = step.config.get("message_template")
        if not template:
            raise ValueError("SEND_DM step config is missing 'message_template'")

        buttons = step.config.get("buttons")
        if buttons:
            _validate_buttons(buttons)

        execution = context.execution
        variables = self._resolver.resolve(execution, step)
        message = self._renderer.render(template, variables)

        if execution.conversation_open:
            await self._delivery_manager.send_message_now(
                instagram_account_id=execution.instagram_account_id,
                user_id=execution.user_id,
                recipient_id=execution.recipient_id,
                message=message,
                buttons=buttons,
            )
        else:
            await self._delivery_manager.send_dm_now(
                instagram_account_id=execution.instagram_account_id,
                user_id=execution.user_id,
                comment_id=execution.comment_id,
                comment_created_at=execution.comment_created_at,
                message=message,
                buttons=buttons,
            )
