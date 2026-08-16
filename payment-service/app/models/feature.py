"""The `payment.features` table: the feature catalog. Replaces the
hardcoded `sendlo_shared.feature_registry.FEATURE_PATHS` frozenset as the
source of truth for which `Plan.features`/`*_override` leaf paths are
valid — `AdminPlanService`/`EntitlementOverrideService` now validate
against this table instead of the frozenset (Admin Control Plane project).

Deliberately NOT a `Plan`<->`Feature` junction table: `Plan.features` stays
JSONB (see that model's own docstring for why). This table is a catalog of
*what feature keys exist and what they mean* — assigning/configuring one on
a plan remains a JSONB write, validated against `key` here. `default_value`
fills a gap only when a plan's `features` JSON is silent on a key entirely;
an explicit value on the plan always wins (see `compute_effective_features`
— unchanged by this table's existence).

No `DELETE` operation exists for a feature (see the internal API) — a key
that has ever appeared in any `Plan.features`/`*_override` JSON cannot be
safely removed without risking silently orphaning that JSON. `status =
DEPRECATED` is the safe-destructive-operation substitute.
"""

from sqlalchemy import Boolean, Enum, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import FeatureStatus, FeatureType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Feature(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "features"

    # Dotted leaf path, e.g. "workflow.follow_gate" — same namespace
    # convention the frozenset already used. Creation-only, like `Plan.slug`
    # — never edited after creation (a key rename would silently orphan
    # every plan already referencing the old path).
    key: Mapped[str] = mapped_column(String(150), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    type: Mapped[FeatureType] = mapped_column(
        Enum(
            FeatureType,
            name="feature_type_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # Value assumed effective when a plan's `features` JSON has no entry at
    # all for `key`. Does NOT change behavior for any plan that already sets
    # this key explicitly — only fills the gap for one that's silent.
    default_value: Mapped[dict] = mapped_column(JSONB, nullable=False, default=lambda: False, server_default="false")
    status: Mapped[FeatureStatus] = mapped_column(
        Enum(
            FeatureStatus,
            name="feature_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=FeatureStatus.ACTIVE,
        server_default=FeatureStatus.ACTIVE.value,
    )
    # Whether a plan may attach a `{"enabled": ..., "configuration": {...}}`
    # object at this leaf instead of a bare value — admin-UI rendering hint
    # only; JSONB storage/merge mechanics don't care about the leaf's shape
    # either way.
    is_configurable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (UniqueConstraint("key", name="uq_features_key"),)
