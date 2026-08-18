"""Per-`notification_key` fixed variable allowlists (plan §11) — kept in
sync with what the triggering event/check actually supplies, on purpose:
a template using any other `{{token}}` can never render with real data, so
it's rejected at save time rather than silently storing dead text. Same
"validate at the edge, not at use-time" principle already applied by
automation-service's `MessageTemplateService._extract_and_validate_variables`
(the shared `TemplateRenderer`'s own docstring cites that as the
established precedent this module follows).
"""

import re

from sendlo_shared.exceptions import ValidationException

_VARIABLE_PATTERN = re.compile(r"\{\{(\w+)\}\}")

# One entry per notification_key, independent of channel — the same
# trigger's event data backs every channel's template, so the same
# variables are available regardless of whether it's rendered for EMAIL,
# PUSH, IN_APP, or SMS.
NOTIFICATION_VARIABLE_ALLOWLIST: dict[str, frozenset[str]] = {
    # Gate 2 seed template — see plan's Gate 2 status note and the
    # `workflow_step.failed` -> `workflow_failed` rule seeded by migration
    # `f3a1c8e2b479`. Sourced entirely from `WorkflowStepFailedEvent`'s own
    # fields plus one constant (`dashboard_url`, built from
    # `settings.frontend_base_url`) — deliberately does NOT include a
    # human-readable automation name or user name/email, since neither is
    # carried on that event and resolving them would require a new
    # cross-service enrichment call out of scope for this gate.
    "workflow_failed": frozenset({"automation_id", "workflow_id", "error_message", "step_type", "attempts", "dashboard_url"}),
    # Gate 6 — sourced entirely from payment-service's `GET /internal/
    # subscriptions/expiring-soon` response fields, see
    # `ScheduledCheckService.check_subscription_expiring_soon`.
    "subscription_expiring_soon": frozenset({"status", "current_period_end", "plan_id"}),
    # Gate 6 — sourced entirely from usage-service's `GET /internal/usage/
    # threshold-check` response fields, see `ScheduledCheckService.
    # check_usage_threshold_reached`.
    "usage_threshold_reached": frozenset({"metric", "used", "limit", "percent"}),
    # Gate 6 — sourced entirely from instagram-service's `GET /internal/
    # instagram-accounts/token-expiring-soon` response fields, see
    # `ScheduledCheckService.check_instagram_token_expiring_soon`.
    "instagram_token_expiring_soon": frozenset({"username", "token_expires_at"}),
}


def extract_and_validate_variables(*, notification_key: str, text: str) -> list[str]:
    """Extracts every `{{token}}` in `text` and rejects any not in
    `notification_key`'s allowlist. Returns the de-duplicated,
    first-occurrence-order list of tokens found (stored as
    `NotificationTemplateVersion.variables_used`)."""
    allowed = NOTIFICATION_VARIABLE_ALLOWLIST.get(notification_key, frozenset())
    found = _VARIABLE_PATTERN.findall(text)
    unknown = sorted(set(found) - allowed)
    if unknown:
        raise ValidationException(
            f"Unknown template variable(s) for {notification_key!r}: {', '.join(unknown)}. "
            f"Supported: {', '.join(sorted(allowed)) or '(none)'}",
            errors=[{"field": "content", "message": f"unknown_variable:{v}"} for v in unknown],
        )
    seen: list[str] = []
    for token in found:
        if token not in seen:
            seen.append(token)
    return seen
