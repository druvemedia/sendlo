"""The fixed catalog of `Plan.features` leaf paths the platform understands.
`Plan.features` itself stays a free JSONB dict, domain-grouped (workflow/
instagram/branding/support) — same "Super Admin can configure it without a
migration" design as `Plan.limits` — but nothing should silently accept a
feature key no consumer will ever read.

Mirrors `sendlo_shared.usage.metric_registry.is_known_metric` exactly, one
level down: `limits` keys are flat, `features` are nested/domain-grouped, so
this registry deals in dotted leaf paths (e.g. `"workflow.follow_gate"`)
rather than bare keys. `AdminPlanService`/`EntitlementOverrideService`
(payment-service) both reject an unrecognized path at the point `features`/
`features_override` is saved — the same "don't let Super Admin type an
arbitrary JSON key" principle already applied to `limits`, now closing the
gap that let `Plan.features.instagram.follow_gate` (never read by any
consumer — the real entitlement path is `workflow.follow_gate`, checked by
automation-service's `_validate_follow_gate_availability`) reach production
undetected.
"""

FEATURE_PATHS: frozenset[str] = frozenset(
    {
        "workflow.builder",
        "workflow.wait_step",
        "workflow.media_specific_automation",
        "workflow.follow_gate",
        "instagram.enabled",
        "instagram.interactive_buttons",
        "instagram.public_reply",
        "instagram.hide_comment",
        "branding.watermark.enabled",
        "branding.watermark.type",
        "branding.watermark.text",
        "branding.watermark.image",
        "branding.watermark.position",
        "branding.watermark.opacity",
        "branding.watermark.size",
        "support.priority",
    }
)


def _leaf_paths(features: dict, prefix: str = "") -> list[str]:
    paths: list[str] = []
    for key, value in features.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            paths.extend(_leaf_paths(value, prefix=f"{path}."))
        else:
            paths.append(path)
    return paths


def is_known_feature_path(path: str) -> bool:
    return path in FEATURE_PATHS


def find_unknown_feature_paths(features: dict) -> list[str]:
    """Every leaf path in `features` (dotted, nested dicts flattened) that
    isn't in `FEATURE_PATHS` — empty if `features` is fully recognized."""
    return [path for path in _leaf_paths(features) if not is_known_feature_path(path)]
