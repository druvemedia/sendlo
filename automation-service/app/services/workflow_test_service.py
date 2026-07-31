"""Dry-run workflow simulation — backs `POST /automation/test`. Matches a
synthetic comment against a creator's real automations and renders each
step's message, without touching Redis cooldowns/trigger counters and
without sending anything real. Reuses `AutomationMatcher` (the real
matching logic) and `TemplateRenderer` (the real rendering logic) so the
simulation can never silently drift from what actually happens in
production — this is a *view* over real logic, not a reimplementation of it.
"""

import uuid

from app.repositories.workflow_repository import WorkflowRepository
from app.services.matcher import AutomationMatcher
from sendlo_shared.enums import StepType
from sendlo_shared.templates import TemplateRenderer


class WorkflowTestService:
    def __init__(
        self,
        *,
        matcher: AutomationMatcher,
        workflow_repo: WorkflowRepository,
        renderer: TemplateRenderer | None = None,
    ) -> None:
        self._matcher = matcher
        self._workflows = workflow_repo
        self._renderer = renderer or TemplateRenderer()

    async def simulate(
        self,
        *,
        instagram_account_id: uuid.UUID,
        comment_text: str,
        commenter_username: str | None = None,
        media_id: str = "",
    ) -> dict:
        automation = await self._matcher.find_match(
            instagram_account_id=instagram_account_id, comment_text=comment_text, media_id=media_id
        )
        if automation is None:
            return {"matched": False, "automation_id": None, "workflow_id": None, "steps": []}

        if automation.workflow_id is None:
            return {
                "matched": True,
                "automation_id": str(automation.id),
                "workflow_id": None,
                "note": "This automation has no published workflow yet — nothing would run.",
                "steps": [],
            }

        workflow = await self._workflows.get_active_for_automation(automation.id)
        steps = await self._workflows.get_steps_for_workflow(workflow.id) if workflow else []

        variables = {
            "username": commenter_username,
            "keyword": automation.keyword,
            "comment": comment_text,
        }

        active_steps = sorted((step for step in steps if step.is_active), key=lambda step: step.step_order)
        rendered_steps = [self._render_step(step, variables) for step in active_steps]

        return {
            "matched": True,
            "automation_id": str(automation.id),
            "workflow_id": str(workflow.id) if workflow else None,
            "workflow_version": workflow.version if workflow else None,
            "steps": rendered_steps,
        }

    def _render_step(self, step, variables: dict) -> dict:
        result: dict = {"step_order": step.step_order, "step_type": step.step_type.value}

        if step.step_type in (StepType.SEND_DM, StepType.PUBLIC_REPLY):
            template = step.config.get("message_template", "")
            step_variables = {**variables, "link": step.config.get("link")}
            result["rendered_message"] = self._renderer.render(template, step_variables)
            if step.config.get("buttons"):
                result["buttons"] = step.config["buttons"]
        elif step.step_type == StepType.WAIT_FOR_MESSAGE:
            result["note"] = "Waits for a reply or button tap before continuing."
            result["timeout_hours"] = step.config.get("timeout_hours")
            result["interaction_types"] = step.config.get("interaction_types", ["MESSAGE"])
        elif step.step_type == StepType.HIDE_COMMENT:
            result["note"] = "Hides the triggering comment."

        return result
