"""Unit tests for `compute_effective_features` — pure function, no DB/HTTP.
`compute_effective_limits` (the pre-existing, unchanged sibling function in
this module) already has full indirect coverage via `test_subscription_service.py`'s
`_entitlement_event` tests; this file covers only the new function.
"""

from app.services.effective_limits import compute_effective_features


def test_no_override_returns_plan_features_unchanged():
    plan_features = {"workflow": {"follow_gate": False, "wait_step": True}}
    assert compute_effective_features(plan_features=plan_features) == plan_features


def test_empty_override_returns_plan_features_unchanged():
    plan_features = {"workflow": {"follow_gate": False}}
    assert compute_effective_features(plan_features=plan_features, override={}) == plan_features


def test_override_wins_per_leaf_key_deep_merge():
    """The whole point of a DEEP merge over compute_effective_limits'
    shallow one: overriding one leaf key must not wipe out sibling keys
    under the same domain."""
    plan_features = {"workflow": {"follow_gate": False, "wait_step": True, "builder": True}}
    override = {"workflow": {"follow_gate": True}}

    effective = compute_effective_features(plan_features=plan_features, override=override)

    assert effective == {"workflow": {"follow_gate": True, "wait_step": True, "builder": True}}


def test_override_can_introduce_a_new_domain_not_present_on_the_plan():
    plan_features = {"workflow": {"follow_gate": False}}
    override = {"support": {"priority": True}}

    effective = compute_effective_features(plan_features=plan_features, override=override)

    assert effective == {"workflow": {"follow_gate": False}, "support": {"priority": True}}


def test_override_does_not_mutate_the_original_plan_features_dict():
    plan_features = {"workflow": {"follow_gate": False, "wait_step": True}}
    original = {"workflow": {"follow_gate": False, "wait_step": True}}

    compute_effective_features(plan_features=plan_features, override={"workflow": {"follow_gate": True}})

    assert plan_features == original


def test_non_dict_override_value_replaces_rather_than_merges():
    """If a plan's value at some key is a dict but the override supplies a
    non-dict at that same key (or vice versa), the override simply wins
    outright at that key - there's no sensible way to "merge" a dict with
    a scalar."""
    plan_features = {"workflow": {"follow_gate": False}}
    override = {"workflow": "disabled"}

    effective = compute_effective_features(plan_features=plan_features, override=override)

    assert effective == {"workflow": "disabled"}
