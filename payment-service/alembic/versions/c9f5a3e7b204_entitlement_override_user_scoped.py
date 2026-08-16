"""entitlement override user scoped

Revision ID: c9f5a3e7b204
Revises: b7e2d9a4c815
Create Date: 2026-08-16 00:00:02.000000

Admin Control Plane project — the L4 fix: generalizes
`subscription_entitlement_overrides` from subscription-keyed to user-keyed,
so an admin can grant/revoke a feature/limit override for a user who has no
`Subscription` row at all (every free-tier user, today, cannot receive an
override). Full precedence/lifecycle rationale in
`docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` §8a.

Sequenced as: add `user_id` nullable -> backfill from the existing
`subscription_id` FK (1:1, since `subscription_id` was already unique, so
every existing row backfills to exactly one `user_id`) -> tighten `user_id`
to NOT NULL + UNIQUE -> relax `subscription_id` to nullable (kept only as
denormalized audit context, no longer the join key) -> drop the old unique
index on `subscription_id`, replace with a plain index.

Safe to run as a single migration (not split across a deploy boundary):
this table has no application traffic between "add column" and "backfill"
within one migration transaction — no new-code deploy that would insert a
`user_id`-less row can land before this migration completes, since
migrations run ahead of the application code that depends on them, per this
repo's existing deployment convention (every prior migration in this chain
assumes the same ordering).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9f5a3e7b204"
down_revision: Union[str, None] = "b7e2d9a4c815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "subscription_entitlement_overrides",
        sa.Column("user_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
        schema="payment",
    )

    connection = op.get_bind()
    connection.execute(
        sa.text(
            """
            UPDATE payment.subscription_entitlement_overrides AS o
            SET user_id = s.user_id
            FROM payment.subscriptions AS s
            WHERE o.subscription_id = s.id
            """
        )
    )

    op.alter_column("subscription_entitlement_overrides", "user_id", nullable=False, schema="payment")
    op.create_unique_constraint(
        "uq_entitlement_overrides_user_id", "subscription_entitlement_overrides", ["user_id"], schema="payment"
    )
    op.create_index(
        "ix_entitlement_overrides_user_id", "subscription_entitlement_overrides", ["user_id"], schema="payment"
    )

    op.drop_index(
        "ix_entitlement_overrides_subscription_id",
        table_name="subscription_entitlement_overrides",
        schema="payment",
    )
    op.alter_column("subscription_entitlement_overrides", "subscription_id", nullable=True, schema="payment")
    op.create_index(
        "ix_entitlement_overrides_subscription_id",
        "subscription_entitlement_overrides",
        ["subscription_id"],
        unique=False,
        schema="payment",
    )


def downgrade() -> None:
    # Any row created after the user-keyed migration whose user_id has no
    # backing subscription_id (a free-tier override) has no valid
    # subscription_id to downgrade to — deleted rather than left violating
    # the restored NOT NULL constraint, since a downgrade path exists only
    # to support emergency rollback of the migration itself, not to
    # preserve data that only makes sense in the new model.
    connection = op.get_bind()
    connection.execute(
        sa.text("DELETE FROM payment.subscription_entitlement_overrides WHERE subscription_id IS NULL")
    )

    op.drop_index(
        "ix_entitlement_overrides_subscription_id",
        table_name="subscription_entitlement_overrides",
        schema="payment",
    )
    op.alter_column("subscription_entitlement_overrides", "subscription_id", nullable=False, schema="payment")
    op.create_index(
        "ix_entitlement_overrides_subscription_id",
        "subscription_entitlement_overrides",
        ["subscription_id"],
        unique=True,
        schema="payment",
    )

    op.drop_index("ix_entitlement_overrides_user_id", table_name="subscription_entitlement_overrides", schema="payment")
    op.drop_constraint(
        "uq_entitlement_overrides_user_id", "subscription_entitlement_overrides", schema="payment", type_="unique"
    )
    op.drop_column("subscription_entitlement_overrides", "user_id", schema="payment")
