"""Pins the feature registry's current contents and the exact production
bug it exists to catch: a plan's `features` JSON with `follow_gate` nested
under `instagram` instead of `workflow` (never read by any consumer) is
indistinguishable from a typo unless something validates the leaf path at
save time — see `AdminPlanService`/`EntitlementOverrideService`.
"""

from sendlo_shared.feature_registry import FEATURE_PATHS, find_unknown_feature_paths, is_known_feature_path


def test_registry_contains_every_currently_seeded_plan_feature_path():
    """seed_plans.py's Starter/Gold features and the watermark config's own
    field set must all be recognized, or a real, already-configured feature
    would look "unknown" to a validator that doesn't yet exist for them."""
    seeded_paths = {
        "workflow.builder",
        "workflow.wait_step",
        "workflow.media_specific_automation",
        "workflow.follow_gate",
        "instagram.enabled",
        "instagram.interactive_buttons",
        "instagram.public_reply",
        "instagram.hide_comment",
        "branding.watermark.enabled",
        "branding.watermark.text",
        "support.priority",
    }
    assert seeded_paths.issubset(FEATURE_PATHS)


def test_is_known_feature_path():
    assert is_known_feature_path("workflow.follow_gate") is True
    assert is_known_feature_path("instagram.follow_gate") is False


def test_find_unknown_feature_paths_on_the_canonical_shape_is_empty():
    features = {"workflow": {"follow_gate": True, "builder": True}, "support": {"priority": True}}
    assert find_unknown_feature_paths(features) == []


def test_find_unknown_feature_paths_catches_follow_gate_nested_under_the_wrong_domain():
    """The exact production shape from the entitlement/Follow Gate
    investigation: `follow_gate` under `instagram` instead of `workflow` -
    `instagram.follow_gate`/`instagram.require_follow`/
    `instagram.follow_verification` are none of them read by any consumer."""
    features = {
        "instagram": {
            "enabled": True, "follow_gate": True, "hide_comment": True, "public_reply": True,
            "require_follow": True, "follow_verification": True, "interactive_buttons": True,
        },
        "workflow": {"builder": True, "wait_step": True, "media_specific_automation": True},
        "branding": {"watermark": {"enabled": False, "text": "Powered by Sendlo"}},
        "support": {"priority": True},
    }
    assert find_unknown_feature_paths(features) == [
        "instagram.follow_gate", "instagram.require_follow", "instagram.follow_verification",
    ]


def test_find_unknown_feature_paths_on_empty_dict_is_empty():
    assert find_unknown_feature_paths({}) == []
