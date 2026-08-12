"""The `automation.automations` table: a creator's "if comment matches X, send DM Y" rule.

Cross-service note: `user_id` and `instagram_account_id` are plain UUID
columns with no database foreign key — see `app/models/user.py` in
auth-service for why. `instagram_account_id` scopes an automation to one of
a creator's connected accounts (a creator may connect more than one), which
the original table sketch didn't list but the matching engine needs to know
which account's comments to watch.

Milestone 7 renamed `message` -> `message_template` (it now supports
`{{placeholder}}` substitution — see `sendlo_shared.templates.TemplateRenderer`) and
`url` -> `link`, and added `trigger_type`, `cooldown_seconds`,
`max_triggers_per_user`, and `dry_run`.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import MatchType, MediaScope, TriggerType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Automation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A trigger -> match -> DM automation rule owned by one user's Instagram account."""

    __tablename__ = "automations"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    instagram_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )

    # instagram-service's Meta-assigned media ID (CreatorMedia.platform_media_id),
    # not our internal CreatorMedia row UUID — the comment-matching hot path
    # (see AutomationMatcher) compares this directly against
    # CommentReceivedEvent.media_id with no cross-service lookup. Plain string,
    # no DB FK, same reasoning as instagram_account_id above. NULL when
    # media_scope is ALL_MEDIA.
    instagram_media_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    media_scope: Mapped[MediaScope] = mapped_column(
        Enum(
            MediaScope,
            name="media_scope_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=MediaScope.ALL_MEDIA,
        server_default=MediaScope.ALL_MEDIA.value,
    )

    # Which published `Workflow` version currently runs when this automation
    # matches. Both NULL until a workflow is attached — the legacy
    # message_template/link fields above keep firing exactly as before
    # (see AutomationMatchedEvent's additive fields); once set,
    # workflow_version denormalizes Workflow.version onto this row so
    # building AutomationMatchedEvent needs no join at match time.
    # Reassigned (not mutated in place) every time a new version is
    # published — see Workflow's docstring.
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("automation.workflows.id"), nullable=True
    )
    workflow_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    trigger_type: Mapped[TriggerType] = mapped_column(
        Enum(
            TriggerType,
            name="trigger_type_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=TriggerType.COMMENT,
        server_default=TriggerType.COMMENT.value,
    )

    keyword: Mapped[str] = mapped_column(String(255), nullable=False)
    # Populated by the service layer via `sendlo_shared.validators.normalize_keyword`
    # before insert/update for EXACT/CONTAINS/STARTS_WITH/ENDS_WITH matching
    # and the uniqueness constraint below. Not used for REGEX (the raw
    # `keyword` is the pattern itself — normalizing would corrupt it).
    normalized_keyword: Mapped[str] = mapped_column(String(255), nullable=False)
    match_type: Mapped[MatchType] = mapped_column(
        Enum(
            MatchType,
            name="match_type_enum",
            # Must match Base.metadata.schema — see the same note on
            # instagram-service's InstagramAccount.account_type.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=MatchType.CONTAINS,
        server_default=MatchType.CONTAINS.value,
    )

    message_template: Mapped[str] = mapped_column(Text, nullable=False)
    link: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Tie-breaker when more than one enabled automation on the same account
    # could match a comment; higher runs first.
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # 0 = no cooldown. Enforced in Redis by `CooldownManager`, not here.
    cooldown_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # NULL = unlimited. Enforced in Redis by `TriggerCounter`, not here.
    max_triggers_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # When true, a match is logged but no `AutomationMatchedEvent` is
    # published — lets a creator test a rule without actually messaging anyone.
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # Follow to Get Link: DERIVED, not creator-settable directly (absent
    # from AutomationCreateRequest/AutomationUpdateRequest — present only
    # in AutomationResponse, read-only). `WorkflowService.publish_workflow`
    # sets this automatically from whether the just-published step set
    # contains an active FOLLOW_GATE step — the single place the "is follow
    # gating on" toggle actually lives conceptually, so there's no way for
    # this flag to say "on" while the published workflow doesn't actually
    # enforce it, or vice versa. Used for admin/analytics filtering only.
    follow_gate_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Optimistic concurrency control: two concurrent PATCH /automation/{id}
    # requests should not silently overwrite each other. SQLAlchemy bumps
    # this on every UPDATE and raises `StaleDataError` if the row changed
    # since it was read.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    # Soft delete: NULL means active. See the same note on auth-service's
    # `User` model for why there's no separate `is_deleted` boolean.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __mapper_args__ = {"version_id_col": version}

    __table_args__ = (
        # Prevents two *active* ALL_MEDIA automations on the same account
        # from claiming the same normalized keyword. A soft-deleted row's
        # keyword becomes reusable. (For REGEX automations, normalized_keyword
        # is still populated — see the service layer — so this constraint
        # still meaningfully prevents exact pattern-string duplicates.)
        # Split in two (rather than one index including instagram_media_id)
        # because Postgres unique indexes treat NULL as distinct per-row —
        # a single index wouldn't actually prevent two ALL_MEDIA rows
        # (both instagram_media_id=NULL) from sharing a keyword.
        Index(
            "ux_automations_account_keyword_active_all_media",
            "instagram_account_id",
            "normalized_keyword",
            unique=True,
            postgresql_where=(deleted_at.is_(None)) & (media_scope == MediaScope.ALL_MEDIA),
        ),
        # Same guarantee, scoped per specific media — the same keyword can
        # be reused across different media_ids on the same account.
        Index(
            "ux_automations_account_media_keyword_active",
            "instagram_account_id",
            "instagram_media_id",
            "normalized_keyword",
            unique=True,
            postgresql_where=(deleted_at.is_(None)) & (media_scope == MediaScope.SPECIFIC_MEDIA),
        ),
        # The matching engine's hot-path query: "give me this account's
        # enabled automations, ordered by priority".
        Index("ix_automations_account_enabled", "instagram_account_id", "enabled"),
    )
