"""unified notifications phase 0: point seeded notification links at routes that exist

Five seeded templates link to pages that do not exist on the website or the mobile app
(docs/notifications/NOTIFICATION_ROUTE_MAP.md). Published template versions are never edited
(plan §5: history is never mutated), so for each one this publishes a NEW version with the
corrected link and archives the seeded version, exactly what the admin "publish" action does.

| Template | Field | From | To |
|---|---|---|---|
| workflow_failed PUSH | deep_link | sendlo://automations/{{automation_id}} | sendlo://instagram/automations |
| usage_threshold_reached IN_APP | action_url | /usage | /billing |
| usage_threshold_reached EMAIL | button url | https://app.sendlo.app/usage | /billing |
| instagram_token_expiring_soon IN_APP | action_url | /settings/instagram | /instagram |
| instagram_token_expiring_soon PUSH | deep_link | sendlo://settings/instagram | sendlo://connected-accounts |
| instagram_token_expiring_soon EMAIL | button url | https://app.sendlo.app/settings/instagram | /instagram |

(workflow_failed EMAIL and IN_APP use {{dashboard_url}}, corrected in code. Email button paths
are relative: the renderer resolves them against FRONTEND_BASE_URL.)

A template is changed only when its published version is still the seeded one AND that version
still holds the seeded link; one an admin has already republished is left alone. Re-running is
a no-op (the new version ids are fixed).

Downgrade: where the new version is still the published one, the seeded version is published
again and the new one archived, then deleted when no delivery references it.

Revision ID: c9a4d7e2f6b8
Revises: b5e2c8f1a9d3
Create Date: 2026-12-22 00:00:01.000000

"""
import json
import re
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c9a4d7e2f6b8'
down_revision: Union[str, None] = 'b5e2c8f1a9d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"
SYSTEM_SEED_ADMIN_ID = "00000000-0000-0000-0000-000000000000"

# (template_id, seeded_version_id, new_version_id, old_link, new_link)
LINK_FIXES = [
    ("8f14e45f-ceea-467e-adc9-15b90c3d0006", "8f14e45f-ceea-467e-adc9-15b90c3d0007",
     "8f14e45f-ceea-467e-adc9-15b90c3d0101", "sendlo://automations/{{automation_id}}", "sendlo://instagram/automations"),
    ("8f14e45f-ceea-467e-adc9-15b90c3d0011", "8f14e45f-ceea-467e-adc9-15b90c3d0012",
     "8f14e45f-ceea-467e-adc9-15b90c3d0102", "/usage", "/billing"),
    ("8f14e45f-ceea-467e-adc9-15b90c3d000f", "8f14e45f-ceea-467e-adc9-15b90c3d0010",
     "8f14e45f-ceea-467e-adc9-15b90c3d0103", "https://app.sendlo.app/usage", "/billing"),
    ("8f14e45f-ceea-467e-adc9-15b90c3d0018", "8f14e45f-ceea-467e-adc9-15b90c3d0019",
     "8f14e45f-ceea-467e-adc9-15b90c3d0104", "/settings/instagram", "/instagram"),
    ("8f14e45f-ceea-467e-adc9-15b90c3d001a", "8f14e45f-ceea-467e-adc9-15b90c3d001b",
     "8f14e45f-ceea-467e-adc9-15b90c3d0105", "sendlo://settings/instagram", "sendlo://connected-accounts"),
    ("8f14e45f-ceea-467e-adc9-15b90c3d0016", "8f14e45f-ceea-467e-adc9-15b90c3d0017",
     "8f14e45f-ceea-467e-adc9-15b90c3d0106", "https://app.sendlo.app/settings/instagram", "/instagram"),
]

_LINK_KEYS = ("deep_link", "action_url", "url")
_VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def _replace_link(node, old: str, new: str) -> tuple[object, int]:
    """Replace `old` with `new` only in link fields (deep_link / action_url / button url)."""
    if isinstance(node, dict):
        out, count = {}, 0
        for key, value in node.items():
            if key in _LINK_KEYS and value == old:
                out[key], count = new, count + 1
            else:
                out[key], n = _replace_link(value, old, new)
                count += n
        return out, count
    if isinstance(node, list):
        items, count = [], 0
        for value in node:
            item, n = _replace_link(value, old, new)
            items.append(item)
            count += n
        return items, count
    return node, 0


def _variables_used(node) -> list[str]:
    found: list[str] = []

    def walk(value) -> None:
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str):
            for name in _VARIABLE.findall(value):
                if name not in found:
                    found.append(name)

    walk(node)
    return found


def upgrade() -> None:
    connection = op.get_bind()
    for template_id, seeded_version_id, new_version_id, old_link, new_link in LINK_FIXES:
        if connection.execute(
            sa.text(f"SELECT 1 FROM {SCHEMA}.notification_template_versions WHERE id = :id"), {"id": new_version_id}
        ).first():
            continue
        published = connection.execute(
            sa.text(
                f"SELECT id::text, content FROM {SCHEMA}.notification_template_versions "
                f"WHERE template_id = :t AND status = 'PUBLISHED'"
            ),
            {"t": template_id},
        ).first()
        if published is None or published[0] != seeded_version_id:
            continue
        content = published[1] if isinstance(published[1], dict) else json.loads(published[1])
        new_content, replaced = _replace_link(content, old_link, new_link)
        if not replaced:
            continue
        next_number = connection.execute(
            sa.text(
                f"SELECT COALESCE(MAX(version_number), 0) + 1 FROM {SCHEMA}.notification_template_versions "
                f"WHERE template_id = :t"
            ),
            {"t": template_id},
        ).scalar_one()
        connection.execute(
            sa.text(
                f"UPDATE {SCHEMA}.notification_template_versions "
                f"SET status = CAST('ARCHIVED' AS {SCHEMA}.notification_template_version_status_enum) WHERE id = :id"
            ),
            {"id": seeded_version_id},
        )
        connection.execute(
            sa.text(
                f"""
                INSERT INTO {SCHEMA}.notification_template_versions (
                    id, template_id, version_number, status, content, variables_used, created_by, published_at
                ) VALUES (
                    :id, :template_id, :version_number,
                    CAST('PUBLISHED' AS {SCHEMA}.notification_template_version_status_enum),
                    CAST(:content AS jsonb), CAST(:variables_used AS jsonb), :created_by, now()
                )
                """
            ),
            {
                "id": new_version_id, "template_id": template_id, "version_number": next_number,
                "content": json.dumps(new_content), "variables_used": json.dumps(_variables_used(new_content)),
                "created_by": SYSTEM_SEED_ADMIN_ID,
            },
        )


def downgrade() -> None:
    connection = op.get_bind()
    for template_id, seeded_version_id, new_version_id, _old, _new in LINK_FIXES:
        status = connection.execute(
            sa.text(f"SELECT status::text FROM {SCHEMA}.notification_template_versions WHERE id = :id"),
            {"id": new_version_id},
        ).scalar_one_or_none()
        if status != "PUBLISHED":
            continue
        connection.execute(
            sa.text(
                f"UPDATE {SCHEMA}.notification_template_versions "
                f"SET status = CAST('ARCHIVED' AS {SCHEMA}.notification_template_version_status_enum) WHERE id = :id"
            ),
            {"id": new_version_id},
        )
        connection.execute(
            sa.text(
                f"UPDATE {SCHEMA}.notification_template_versions "
                f"SET status = CAST('PUBLISHED' AS {SCHEMA}.notification_template_version_status_enum) "
                f"WHERE id = :id AND template_id = :t"
            ),
            {"id": seeded_version_id, "t": template_id},
        )
        connection.execute(
            sa.text(
                f"DELETE FROM {SCHEMA}.notification_template_versions v WHERE v.id = :id "
                f"AND NOT EXISTS (SELECT 1 FROM {SCHEMA}.notification_deliveries d WHERE d.template_version_id = v.id)"
            ),
            {"id": new_version_id},
        )
