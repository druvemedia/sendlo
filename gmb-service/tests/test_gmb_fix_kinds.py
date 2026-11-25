"""GMB-AUTOFIX P3.0: the fix worker's per-kind interface (`app.services.fix.kinds`).

What P3.0 must guarantee:
- only registered kinds execute; today that is DESCRIPTION alone (SERVICE_ITEMS is not registered until P3.2+),
  and any other `fix_kind` fails closed with NO Google call;
- DESCRIPTION behaves exactly as before (the whole P2 suite is the regression proof; here the per-kind pieces
  are pinned one by one, and a recording wrapper proves the executor really goes through the interface, in the
  P2 order);
- `GMB_SERVICES_FIX_ENABLED` and `GMB_FIX_ENABLED` are independent.

The worker-level tests reuse the P2 harness (`tests.fix_test_utils`): real Postgres/Redis with committed rows that
are cleaned up, and `FixFakeGoogle` — never real Google.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.models.gmb_audit_fix import FIX_KIND_DESCRIPTION
from app.services.fix import description as D
from app.services.fix.kinds import FIX_KINDS, DescriptionFixKind, MalformedRead, Match, Observation
from app.services.google_client import GoogleBusinessProfileClient
from tests.fix_test_utils import (
    ENABLED,
    FixFakeGoogle,
    _cleanup,
    _seed,
    approve,
    create,
    fix_row,
    grant_plan,
    install,
    run,
    seed_action,
    set_fix,
    uninstall,
    worker_pass,
)


class _Fix:
    def __init__(self, *, before: str | None, approved: str | None):
        self.before_hash, self.approved_value_hash = D.content_hash(before), D.content_hash(approved)


# ======================================================================================= registry
def test_exactly_description_and_services_are_executable():
    """P3.6 registers SERVICE_ITEMS (through `app.services.fix.registry`, which the executor imports)."""
    import app.services.fix.executor  # noqa: F401 - the executor's registry
    from app.services.fix.service_kind import ServiceItemsFixKind

    assert set(FIX_KINDS) == {FIX_KIND_DESCRIPTION, "SERVICE_ITEMS"}
    assert isinstance(FIX_KINDS[FIX_KIND_DESCRIPTION], DescriptionFixKind)
    assert isinstance(FIX_KINDS["SERVICE_ITEMS"], ServiceItemsFixKind)


# ======================================================================================= the description kind
def test_description_kind_writes_only_the_description_mask():
    assert DescriptionFixKind.update_mask == GoogleBusinessProfileClient.DESCRIPTION_UPDATE_MASK == "profile.description"
    assert DescriptionFixKind.kind == FIX_KIND_DESCRIPTION


@pytest.mark.parametrize("fix_on, services_on, expected", [
    (False, False, False), (True, False, True), (False, True, False), (True, True, True)])
def test_description_kind_follows_gmb_fix_enabled_only(fix_on, services_on, expected):
    s = get_settings().model_copy(update={"gmb_fix_enabled": fix_on, "gmb_services_fix_enabled": services_on})
    assert DescriptionFixKind().enabled(s) is expected


def test_both_flags_are_off_by_default_and_independent_settings():
    s = get_settings()
    assert s.gmb_fix_enabled is False and s.gmb_services_fix_enabled is False
    assert ENABLED.gmb_fix_enabled is True and ENABLED.gmb_services_fix_enabled is False  # the P2 harness
    env = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "GMB_FIX_ENABLED=false" in env and "GMB_SERVICES_FIX_ENABLED=false" in env


def test_description_value_hash_is_the_p2_content_hash():
    k = DescriptionFixKind()
    for text in ("A description.", "  spaced   out  ", "", None):
        assert k.value_hash(text) == D.content_hash(text)


@pytest.mark.parametrize("raw", [None, [], "x", {}, {"name": ""}, {"profile": {"description": "no name"}}])
def test_description_kind_never_interprets_a_malformed_read(raw):
    with pytest.raises(MalformedRead):
        DescriptionFixKind().observe(raw)


def test_description_kind_observes_the_normalised_description_and_pending_flag():
    obs = DescriptionFixKind().observe({"name": "locations/1", "profile": {"description": "  Hello   world "},
                                        "metadata": {"hasPendingEdits": True}})
    assert obs == Observation(value=D.normalize("  Hello   world "), pending=True)
    assert DescriptionFixKind().observe({"name": "locations/1"}) == Observation(value=D.normalize(None), pending=False)


def test_description_kind_match_compares_with_the_before_and_approved_hashes():
    k, fix = DescriptionFixKind(), _Fix(before="Old text.", approved="New text.")
    assert k.match(fix, Observation("New text.", False)) is Match.APPROVED
    assert k.match(fix, Observation("Old text.", True)) is Match.BEFORE
    assert k.match(fix, Observation("Someone else's text.", False)) is Match.OTHER


# ======================================================================================= worker level (P2 harness)
@pytest.fixture()
def w(monkeypatch):
    owner, g = uuid.uuid4(), FixFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g)
    try:
        with TestClient(app) as client:
            action = seed_action(client, owner, loc)
            grant_plan(client, redis, owner)
            run(client, lambda: redis.client.delete(f"ratelimit:gmb-fix-edits:{loc}"))
            yield {"client": client, "owner": owner, "loc": loc, "action": action, "g": g}
    finally:
        uninstall()
        _cleanup(loc)


def _approved(w) -> dict:
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    out = approve(w["client"], w["owner"], fix)
    assert out.status_code == 200, out.text
    w["g"].fix_calls.clear()
    return out.json()["data"]


def test_an_unregistered_fix_kind_is_never_claimed_and_never_reaches_google(w):
    """Since P3.6 only enabled, registered kinds are claimed: an unknown kind isn't even picked up."""
    fix = _approved(w)
    set_fix(w["client"], fix["id"], fix_kind="SOMETHING_ELSE", update_mask="something")
    worker_pass(w["client"], w["g"])
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0 and row.claimed_at is None
    assert w["g"].fix_calls == [] and w["g"].patched_values == []


def test_the_executor_still_fails_an_unregistered_kind_closed_if_it_ever_runs_one(w):
    """Defence in depth: even an executor asked directly to run a kind it doesn't know fails it, with no Google
    call (an executor with an EMPTY registry treats the description fix as unknown)."""
    from app.db.session import database
    from app.workers import gmb_fix_worker

    fix = _approved(w)

    async def _impl():
        async with database.session_scope() as session:
            executor = gmb_fix_worker.build_executor(session, ENABLED, google=w["g"])
            executor._kinds = {"DESCRIPTION": FIX_KINDS["DESCRIPTION"]}
            claimed = await executor.claim_due()
        (fix_id, token), = [c for c in claimed if str(c[0]) == fix["id"]]
        async with database.session_scope() as session:
            executor = gmb_fix_worker.build_executor(session, ENABLED, google=w["g"])
            executor._kinds = {}
            return await executor.execute(fix_id, token)

    assert run(w["client"], _impl) == "FAILED"
    row = fix_row(w["client"], fix["id"])
    assert row.failure_code == "fix_kind_unsupported" and w["g"].fix_calls == []


class _Recording:
    """Wraps the real DESCRIPTION kind and records every call the executor makes through the interface."""

    def __init__(self, inner: DescriptionFixKind):
        self.inner, self.calls = inner, []
        self.kind, self.update_mask = inner.kind, inner.update_mask

    def enabled(self, settings):
        self.calls.append("enabled")
        return self.inner.enabled(settings)

    def value_hash(self, value):
        self.calls.append("value_hash")
        return self.inner.value_hash(value)

    async def read(self, google, **kw):
        self.calls.append("read")
        return await self.inner.read(google, **kw)

    def observe(self, raw):
        self.calls.append("observe")
        return self.inner.observe(raw)

    def match(self, fix, observation):
        self.calls.append("match")
        return self.inner.match(fix, observation)

    async def validate(self, fix, raw, **kw):
        self.calls.append("validate")
        return await self.inner.validate(fix, raw, **kw)

    async def write(self, google, *, validate_only, **kw):
        self.calls.append(f"write:{validate_only}")
        return await self.inner.write(google, validate_only=validate_only, **kw)


def test_execution_goes_through_the_kind_interface_in_the_p2_order(w, monkeypatch):
    rec = _Recording(DescriptionFixKind())
    monkeypatch.setitem(FIX_KINDS, FIX_KIND_DESCRIPTION, rec)
    fix = _approved(w)
    worker_pass(w["client"], w["g"])
    assert fix_row(w["client"], fix["id"]).status == "APPLIED"
    # `enabled` is also asked by the claim / reconciliation filters (P3.6); the execution sequence is the P2 one.
    assert "enabled" in rec.calls
    assert [c for c in rec.calls if c != "enabled"] == ["value_hash", "read", "observe", "match", "validate",
                                                        "write:True", "write:False", "read", "observe", "match"]
    assert [k for k, _ in w["g"].fix_calls] == ["read", "validate", "patch", "read"]  # what Google saw: unchanged


def test_the_services_flag_alone_never_executes_a_description_fix(w):
    fix = _approved(w)
    only_services = ENABLED.model_copy(update={"gmb_fix_enabled": False, "gmb_services_fix_enabled": True})
    worker_pass(w["client"], w["g"], settings=only_services)
    assert fix_row(w["client"], fix["id"]).status == "APPROVED"
    assert w["g"].fix_calls == []
