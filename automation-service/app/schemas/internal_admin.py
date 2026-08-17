"""Response shapes for `/internal/automations/*` — the admin-scoped API
consumed only by admin-service (Super Admin Control Plane project). Same
`InternalXResponse` naming convention payment-service/usage-service already
use for their own `/internal/*` schemas.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class InternalAutomationResponse(BaseModel):
    """A superset of the creator-facing `AutomationResponse` for admin
    listing/detail — adds `deleted_at`/`workflow_id`/`workflow_version` so
    an admin can see soft-deleted rows and which workflow (if any) is
    attached, neither of which a creator's own view needs."""

    id: UUID
    user_id: UUID
    instagram_account_id: UUID
    trigger_type: str
    keyword: str
    match_type: str
    message_template: str
    link: str | None
    instagram_media_id: str | None
    media_scope: str
    enabled: bool
    priority: int
    cooldown_seconds: int
    max_triggers_per_user: int | None
    dry_run: bool
    follow_gate_enabled: bool
    workflow_id: UUID | None
    workflow_version: int | None
    version: int
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class InternalAutomationSummaryResponse(BaseModel):
    """`GET /internal/automations/summary` — the Admin Panel's Automations
    overview tile (total/active/paused/deleted), one query, not client-side
    aggregation over a paginated list."""

    total: int
    active: int
    paused: int
    deleted: int
