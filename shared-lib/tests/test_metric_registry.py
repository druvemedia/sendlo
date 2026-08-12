"""Usage & Limits Tracking, Phase 1: the metric registry is what stops an
admin-authored `Plan.limits`/`internal_plan.py` mutation from introducing a
key nothing downstream understands (see `internal_plan.py`'s Phase 2
validation, wired in a later phase) — these tests pin the registry's
current contents and the total+sub-breakdown resolution rules the usage
gate depends on.
"""

import pytest

from sendlo_shared.usage import METRIC_REGISTRY, get_metric, is_known_metric, resolve_consumption_keys


def test_registry_contains_every_currently_seeded_plan_limits_key():
    """Payment Service 2.0's seeded plans (Starter/Gold) and Free's fallback
    already configure these keys (seed_plans.py) — the registry must
    recognize every one of them or a real, already-configured limit would
    be silently unenforceable."""
    seeded_keys = {
        "accounts",
        "automations",
        "workflow_steps",
        "message_templates",
        "active_workflows",
        "monthly_messages",
        "monthly_comments",
        "monthly_dm",
    }
    assert seeded_keys.issubset(METRIC_REGISTRY.keys())


def test_automation_runs_is_registered_though_not_yet_seeded_on_any_plan():
    metric = get_metric("automation_runs")
    assert metric is not None
    assert metric.type == "usage"
    assert metric.reset == "monthly"


@pytest.mark.parametrize("key", ["accounts", "automations", "workflow_steps", "message_templates", "active_workflows"])
def test_resource_metrics_never_reset_and_resolve_to_only_themselves(key):
    metric = get_metric(key)
    assert metric.type == "resource"
    assert metric.reset == "never"
    assert resolve_consumption_keys(key) == [key]


def test_monthly_dm_consumes_itself_and_the_total_pool():
    assert resolve_consumption_keys("monthly_dm") == ["monthly_dm", "monthly_messages"]


def test_monthly_comments_consumes_itself_and_the_total_pool():
    assert resolve_consumption_keys("monthly_comments") == ["monthly_comments", "monthly_messages"]


def test_monthly_messages_itself_has_no_further_total_pool():
    """The overall pool doesn't chain into anything else - resolving it
    consumes only itself, avoiding infinite/duplicate chaining."""
    assert resolve_consumption_keys("monthly_messages") == ["monthly_messages"]


def test_unknown_metric_key_raises_rather_than_silently_consuming_nothing():
    with pytest.raises(KeyError):
        resolve_consumption_keys("abc123")


def test_is_known_metric():
    assert is_known_metric("monthly_dm") is True
    assert is_known_metric("abc123") is False
