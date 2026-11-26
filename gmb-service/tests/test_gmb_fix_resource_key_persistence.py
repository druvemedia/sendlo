"""GMB-AUTOFIX M2.3: every new proposal records its Google profile's resource key; an existing proposal is checked
against its location's current identity before any Google call.

- P2 create (owner text and AI) and regenerate, and P3 services proposals store `resource_key` + `resource_key_version`
  (current secret version), derived from the authoritative location row — never the raw identifier.
- An idempotent replay returns the original fix with its key unchanged, and is refused `RESOURCE_CHANGED` when the
  location now points to a different Google profile; so is a regeneration. Nothing is read from Google, no quota is
  used, nothing is stored or changed.
- An invalid identity refuses the proposal (`LOCATION_IDENTITY_INVALID`); a missing current or retained secret keeps
  the existing "switched off" refusal.

On the disposable test database at migration 4bb17dfc6184, through the existing fix harness with an in-memory fake
Google. Secrets are generated at run time. Never real Google.
"""

from __future__ import annotations

import logging
import secrets
import uuid

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

import app.api.deps as deps
from app.db.session import database
from app.models.gmb_audit_fix import GmbAuditFix
from app.models.gmb_location import GmbLocation
from app.services.fix.resource_key import (
    ResourceKey,
    ResourceKeyConfigError,
    ResourceKeyring,
    canonical_location_resource,
    key_columns,
    stored_resource_key,
    version_label,
    version_number,
)
from tests.fix_test_utils import (
    API,
    ENABLED,
    _auth_header,
    approve,
    code_of,
    create,
    fix_row,
    run,
    seed_action,
    set_fix,
)
from tests.test_gmb_services_fix_execution import BODY, SERVICES_ON, w  # noqa: F401 - `w` is the shared fixture

TEXT = "Skyra Dental is a dentist in Badlapur."


def _key_settings(base, value: str, current: str):
    return base.model_copy(update={"gmb_fix_resource_key_secrets": SecretStr(value),
                                   "gmb_fix_resource_key_current": current})


def _ring(settings=ENABLED) -> ResourceKeyring:
    return ResourceKeyring.from_settings(settings)


def _resource(w) -> str:
    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(GmbLocation.google_location_resource)
                                        .where(GmbLocation.id == uuid.UUID(w["loc"])))
    return run(w["client"], _impl)


def _set_resource(w, value: str | None) -> None:
    async def _impl():
        async with database.session_scope() as session:
            await session.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(w["loc"]))
                                  .values(google_location_resource=value))
    run(w["client"], _impl)


def _rows(w) -> int:
    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(func.count()).select_from(GmbAuditFix)
                                        .where(GmbAuditFix.gmb_location_id == uuid.UUID(w["loc"])))
    return run(w["client"], _impl)


def _ai_units(w) -> int:
    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(func.count()).select_from(GmbAuditFix).where(
                GmbAuditFix.gmb_location_id == uuid.UUID(w["loc"]), GmbAuditFix.ai_requested_at.is_not(None)))
    return run(w["client"], _impl)


def _expected(w, settings=ENABLED) -> ResourceKey:
    return _ring(settings).current_key(_resource(w))


def _assert_keyed(w, fix_id: str, settings=ENABLED) -> GmbAuditFix:
    row = fix_row(w["client"], fix_id)
    expected = _expected(w, settings)
    assert row.resource_key == expected.digest and row.resource_key_version == version_number(expected.version)
    return row


def _description(w, *, check_id="PRF_002", source="OWNER", key=None):
    action = seed_action(w["client"], w["owner"], w["loc"], check_id=check_id)
    headers = {"Idempotency-Key": key} if key else None
    return action, create(w["client"], w["owner"], action, source=source, text=TEXT if source == "OWNER" else None,
                          headers=headers)


def _services(w, key=None):
    headers = {**_auth_header(w["owner"]), **({"Idempotency-Key": key} if key else {})}
    return w["client"].post(f"{API}/actions/{w['action']}/services-fixes", json=BODY, headers=headers)


def _regenerate(w, fix_id):
    return w["client"].post(f"{API}/fixes/{fix_id}/regenerate", headers=_auth_header(w["owner"]))


def _other_profile(w) -> str:
    """The location row now points to a DIFFERENT Google profile (another location id, same account form)."""
    current = canonical_location_resource(_resource(w))
    other = f"locations/{int(current.split('/')[1]) + 1}"
    _set_resource(w, _resource(w).replace(current, other))
    return other


# =========================================================================================== unit helpers
def test_version_labels_round_trip_and_are_strict():
    assert version_number("v1") == 1 and version_number("v9999") == 9999 and version_label(12) == "v12"
    for bad in ("1", "v0", "v01", "V1", "v10000", None, 3):
        with pytest.raises(ResourceKeyConfigError):
            version_number(bad)
    for bad in (0, 10000, -1, True, "1", None, 1.0):
        with pytest.raises(ResourceKeyConfigError):
            version_label(bad)


def test_key_columns_are_always_both_and_stored_keys_must_be_complete():
    ring = _ring()
    key = ring.current_key("locations/42")
    assert key_columns(key) == {"resource_key": key.digest, "resource_key_version": 1}
    with pytest.raises(ResourceKeyConfigError):
        key_columns(ResourceKey(version="v1", digest="not-a-digest"))
    assert stored_resource_key(None, None) is None
    assert stored_resource_key(key.digest, 1) == key
    for digest, number in ((key.digest, None), (None, 1), ("x" * 64, 1), (key.digest.upper(), 1), (key.digest, 0)):
        with pytest.raises(ResourceKeyConfigError):
            stored_resource_key(digest, number)


# =========================================================================================== P2 persistence
@pytest.mark.parametrize("source", ["OWNER", "AI"])
def test_a_description_proposal_records_its_resource_key(w, source):
    _, response = _description(w, source=source)
    assert response.status_code == 201, response.text
    row = _assert_keyed(w, response.json()["data"]["fix"]["id"])
    assert len(row.resource_key) == 64 and row.resource_key_version == 1


def test_bare_and_account_qualified_resources_give_the_same_stored_key(w):
    qualified = _resource(w)
    assert qualified.startswith("accounts/")  # stored fully qualified
    _, first = _description(w, check_id="PRF_002")
    _set_resource(w, canonical_location_resource(qualified))  # the same profile, bare form
    _, second = _description(w, check_id="PRF_003")
    a, b = (fix_row(w["client"], r.json()["data"]["fix"]["id"]) for r in (first, second))
    assert a.resource_key == b.resource_key and a.resource_key_version == b.resource_key_version


def test_a_new_key_uses_the_current_version_only(w, monkeypatch):
    settings = _key_settings(ENABLED, f"v1:{secrets.token_urlsafe(32)},v7:{secrets.token_urlsafe(32)}", "v7")
    monkeypatch.setattr(deps, "settings", settings.model_copy(update={"gmb_services_fix_enabled": True}))
    _, response = _description(w)
    row = _assert_keyed(w, response.json()["data"]["fix"]["id"], settings)
    assert row.resource_key_version == 7


# =========================================================================================== regeneration
def test_regeneration_gives_the_new_proposal_the_current_key_and_leaves_the_old_one(w):
    _, response = _description(w, source="AI")
    old = response.json()["data"]["fix"]
    before = fix_row(w["client"], old["id"])
    regenerated = _regenerate(w, old["id"])
    assert regenerated.status_code == 201, regenerated.text
    new_row = _assert_keyed(w, regenerated.json()["data"]["fix"]["id"])
    old_row = fix_row(w["client"], old["id"])
    assert old_row.status == "SUPERSEDED"
    assert (old_row.resource_key, old_row.resource_key_version) == (before.resource_key, before.resource_key_version)
    assert new_row.resource_key == before.resource_key  # same profile, same key


def test_regeneration_is_refused_when_the_location_points_to_another_profile(w):
    _, response = _description(w, source="AI")
    old = response.json()["data"]["fix"]
    before = fix_row(w["client"], old["id"])
    _other_profile(w)
    rows, units = _rows(w), _ai_units(w)
    w["g"].fix_calls.clear()
    refused = _regenerate(w, old["id"])
    assert refused.status_code == 409 and code_of(refused) == "RESOURCE_CHANGED"
    after = fix_row(w["client"], old["id"])
    assert after.status == before.status == "PROPOSED" and after.version == before.version  # nothing changed
    assert after.resource_key == before.resource_key  # the stored key is never rewritten
    assert w["g"].fix_calls == [] and _rows(w) == rows and _ai_units(w) == units  # no Google, no row, no quota


def test_regenerating_a_fix_created_before_keys_existed_works_and_keys_the_new_one(w):
    _, response = _description(w, source="AI")
    old = response.json()["data"]["fix"]
    set_fix(w["client"], old["id"], resource_key=None, resource_key_version=None)  # a pre-M2.3 row
    regenerated = _regenerate(w, old["id"])
    assert regenerated.status_code == 201, regenerated.text
    _assert_keyed(w, regenerated.json()["data"]["fix"]["id"])
    assert fix_row(w["client"], old["id"]).resource_key is None  # never backfilled


# =========================================================================================== idempotency
def test_an_idempotent_replay_returns_the_original_key_unchanged(w, monkeypatch):
    key = f"k-{uuid.uuid4()}"
    action, first = _description(w, key=key)
    fix_id = first.json()["data"]["fix"]["id"]
    original = fix_row(w["client"], fix_id)
    # The secret is rotated (v2 current, v1 retained) before the replay.
    rotated = _key_settings(ENABLED, f"{ENABLED.gmb_fix_resource_key_secrets.get_secret_value()},"
                                     f"v2:{secrets.token_urlsafe(32)}", "v2")
    monkeypatch.setattr(deps, "settings", rotated)
    rows = _rows(w)
    replay = create(w["client"], w["owner"], action, source="OWNER", text=TEXT, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json()["data"]["fix"]["id"] == fix_id
    again = fix_row(w["client"], fix_id)
    assert (again.resource_key, again.resource_key_version, again.version) == \
        (original.resource_key, 1, original.version)  # not re-keyed under v2
    assert _rows(w) == rows


def test_an_idempotent_replay_is_refused_when_the_location_points_to_another_profile(w):
    key = f"k-{uuid.uuid4()}"
    action, first = _description(w, key=key)
    fix_id = first.json()["data"]["fix"]["id"]
    _other_profile(w)
    w["g"].fix_calls.clear()
    replay = create(w["client"], w["owner"], action, source="OWNER", text=TEXT, headers={"Idempotency-Key": key})
    assert replay.status_code == 409 and code_of(replay) == "RESOURCE_CHANGED"
    assert w["g"].fix_calls == [] and fix_row(w["client"], fix_id).status == "PROPOSED"


def test_a_missing_retained_secret_is_detected_on_replay_and_regeneration(w, monkeypatch, caplog):
    key = f"k-{uuid.uuid4()}"
    action, first = _description(w, key=key, source="AI")
    fix_id = first.json()["data"]["fix"]["id"]
    # v1 (which this fix's key needs) is no longer loaded; only v2 is.
    monkeypatch.setattr(deps, "settings", _key_settings(ENABLED, f"v2:{secrets.token_urlsafe(32)}", "v2"))
    caplog.set_level(logging.ERROR, logger="gmb-service.fixes")
    w["g"].fix_calls.clear()
    replay = create(w["client"], w["owner"], action, source="AI", headers={"Idempotency-Key": key})
    assert replay.status_code == 409 and code_of(replay) == "FIX_DISABLED"
    refused = _regenerate(w, fix_id)
    assert refused.status_code == 409 and code_of(refused) == "FIX_DISABLED"
    assert any(getattr(r, "reason", None) == "accepted_version_missing" for r in caplog.records)
    assert w["g"].fix_calls == []
    assert fix_row(w["client"], fix_id).status == "PROPOSED"


# =========================================================================================== invalid identity
@pytest.mark.parametrize("value", ["accounts/1/locations/abc", "locations/1/extra", "Locations/1", "garbage"])
def test_an_invalid_location_identity_refuses_any_proposal_before_google(w, value):
    _set_resource(w, value)
    rows = _rows(w)
    w["g"].fix_calls.clear()
    reads = w["g"].services_reads
    _, response = _description(w)
    assert response.status_code == 409 and code_of(response) == "LOCATION_IDENTITY_INVALID"
    services = _services(w)
    assert services.status_code == 409 and code_of(services) == "LOCATION_IDENTITY_INVALID"
    assert w["g"].fix_calls == [] and w["g"].services_reads == reads and _rows(w) == rows


def test_a_missing_current_secret_keeps_the_existing_refusals(w, monkeypatch):
    no_key = {"gmb_fix_resource_key_secrets": SecretStr(""), "gmb_fix_resource_key_current": ""}
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update=no_key))
    _, response = _description(w)
    assert response.status_code == 409 and code_of(response) == "FIX_DISABLED"
    assert _services(w).json()["errors"][0]["code"] == "SERVICES_FIX_DISABLED"


# =========================================================================================== services
def test_a_services_proposal_records_the_same_key_as_a_description_for_the_profile(w):
    created = _services(w)
    assert created.status_code == 201, created.text
    services_row = _assert_keyed(w, created.json()["data"]["fix"]["id"])
    _, description = _description(w)
    description_row = fix_row(w["client"], description.json()["data"]["fix"]["id"])
    assert services_row.resource_key == description_row.resource_key  # one profile, one key, both kinds


def test_a_services_replay_keeps_its_key_and_is_refused_after_a_profile_change(w):
    key = f"k-{uuid.uuid4()}"
    first = _services(w, key=key)
    fix_id = first.json()["data"]["fix"]["id"]
    original = fix_row(w["client"], fix_id)
    again = _services(w, key=key)
    assert again.status_code in (200, 201) and again.json()["data"]["fix"]["id"] == fix_id
    assert fix_row(w["client"], fix_id).resource_key == original.resource_key
    _other_profile(w)
    reads = w["g"].services_reads
    refused = _services(w, key=key)
    assert refused.status_code == 409 and code_of(refused) == "RESOURCE_CHANGED"
    assert w["g"].services_reads == reads


# =========================================================================================== one profile, two rows
@pytest.fixture()
def same_profile():
    """A second owner's location row for the SAME Google profile (the fake reports the same location to every
    account). Seeded and cleaned up outside the test client's lifetime — request it BEFORE `w`."""
    from tests.test_gmb_audit_api import _cleanup, _seed
    from tests.test_gmb_services_fix_execution import ExecGoogle

    owner2 = uuid.uuid4()
    loc = _seed(owner2, ExecGoogle())
    try:
        yield {"owner": owner2, "loc": loc}
    finally:
        _cleanup(loc)


def test_one_google_profile_on_two_accounts_gets_one_key_and_one_executing_fix(same_profile, w):
    from tests.fix_test_utils import grant_plan
    from tests.test_gmb_fix_location_concurrency import _claim

    grant_plan(w["client"], w["redis"], same_profile["owner"])
    _, mine = _description(w)
    theirs_action = seed_action(w["client"], same_profile["owner"], same_profile["loc"], check_id="PRF_002")
    theirs = create(w["client"], same_profile["owner"], theirs_action, source="OWNER", text=TEXT)
    assert mine.status_code == theirs.status_code == 201, theirs.text
    a, b = (fix_row(w["client"], r.json()["data"]["fix"]["id"]) for r in (mine, theirs))
    assert a.gmb_location_id != b.gmb_location_id and a.user_id != b.user_id  # two accounts, two rows ...
    assert a.resource_key == b.resource_key  # ... one Google profile, one key
    for response, owner in ((mine, w["owner"]), (theirs, same_profile["owner"])):
        assert approve(w["client"], owner, response.json()["data"]["fix"]).status_code == 200
    claimed = _claim(w, ENABLED)
    # The M2.2 unique index already refuses a second EXECUTING fix for one stored key, across rows and accounts
    # (M2.4 adds the resource lock and same-field blocking on top).
    assert len(claimed) == 1 and claimed[0] in (str(a.id), str(b.id))
    statuses = sorted(fix_row(w["client"], str(r.id)).status for r in (a, b))
    assert statuses == ["APPROVED", "EXECUTING"]


# =========================================================================================== storage / exposure / logs
def test_the_key_and_version_can_never_be_stored_one_without_the_other(w):
    _, response = _description(w)
    fix_id = response.json()["data"]["fix"]["id"]
    for values in ({"resource_key": None}, {"resource_key_version": None}):
        with pytest.raises(IntegrityError):
            set_fix(w["client"], fix_id, **values)
    row = fix_row(w["client"], fix_id)
    assert row.resource_key is not None and row.resource_key_version == 1


def test_no_api_response_exposes_the_key(w):
    _, response = _description(w)
    fix_id = response.json()["data"]["fix"]["id"]
    digest = fix_row(w["client"], fix_id).resource_key
    services = _services(w)
    bodies = [response.text, services.text]
    for url in (f"{API}/fixes/{fix_id}", f"{API}/fixes/{services.json()['data']['fix']['id']}",
                f"{API}/locations/{w['loc']}/fixes"):
        bodies.append(w["client"].get(url, headers=_auth_header(w["owner"])).text)
    for body in bodies:
        assert digest not in body and "resource_key" not in body


def test_no_identifier_secret_or_key_reaches_the_logs(w, caplog):
    caplog.set_level(logging.DEBUG)
    resource = _resource(w)
    location_id_part = canonical_location_resource(resource).split("/")[1]
    secret = ENABLED.gmb_fix_resource_key_secrets.get_secret_value().split(":", 1)[1]
    _, response = _description(w, source="AI")
    fix_id = response.json()["data"]["fix"]["id"]
    digest = fix_row(w["client"], fix_id).resource_key
    _services(w)
    _other_profile(w)
    changed = _resource(w)  # the identifier the location has while the mismatch is detected
    assert _regenerate(w, fix_id).status_code == 409  # RESOURCE_CHANGED is logged by fix id only
    _set_resource(w, "accounts/1/locations/abc")
    _description(w, check_id="PRF_004")
    # Every record in full — message, arguments and structured `extra` fields (caplog.text omits the extras).
    text = "\n".join(f"{r.getMessage()} {r.__dict__!r}" for r in caplog.records)
    assert "gmb_fix.resource_changed" in text and "gmb_fix.location_identity_invalid" in text
    changed_id_part = canonical_location_resource(changed).split("/")[1]
    for forbidden in (resource, location_id_part, changed, changed_id_part, secret, digest, "locations/abc"):
        assert forbidden not in text
