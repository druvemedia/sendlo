"""GMB-AUTOFIX M2.1: strict Google location identity, the versioned resource-key keyring, configuration validation and
the fail-closed guards (API startup, proposal creation).

Pure unit tests, plus API-level guard tests on the throwaway local Postgres / Redis through the existing fix harness
with an in-memory fake Google. Every secret here is generated at run time; none is committed. Never real Google.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets

import pytest
from pydantic import SecretStr

import app.api.deps as deps
from app.core.config import Settings, get_settings
from app.services.fix import resource_key as rk
from app.services.fix.resource_key import (
    InvalidLocationResource,
    ResourceKey,
    ResourceKeyConfigError,
    ResourceKeyring,
    canonical_location_resource,
    check_resource_key_config_at_startup,
    digests_equal,
)
from tests.fix_test_utils import API, ENABLED, _auth_header, code_of, create, fix_row, run, seed_action


def _secret(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def _settings(secrets_value: str = "", current: str = "", *, fix: bool = False, services: bool = False, **extra):
    return get_settings().model_copy(update={
        "gmb_fix_enabled": fix, "gmb_services_fix_enabled": services,
        "gmb_fix_resource_key_secrets": SecretStr(secrets_value), "gmb_fix_resource_key_current": current, **extra})


def _keyring(secrets_value: str, current: str) -> ResourceKeyring:
    return ResourceKeyring.from_settings(_settings(secrets_value, current))


# =========================================================================================== canonical identity
@pytest.mark.parametrize("raw,expected", [
    ("locations/123", "locations/123"),
    ("accounts/45/locations/123", "locations/123"),
    ("  locations/123\n", "locations/123"),
    ("\taccounts/9/locations/0 ", "locations/0"),
    ("locations/12345678901234567890", "locations/12345678901234567890"),
])
def test_valid_location_resources_are_canonical(raw, expected):
    assert canonical_location_resource(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "   ", "\n",                                   # empty
    None, 123, 1.5, b"locations/1", ["locations/1"],    # not a string
    "locations/abc", "locations/12a", "locations/-1", "locations/+1", "locations/1.0",
    "locations/１２３",                                  # non-ASCII digits
    "locations/", "locations",                         # no id
    "locations/1/extra", "locations/1/", "locations/1?x", "accounts/1/locations/1/reviews/2",  # suffixes
    "location/1", "/locations/1", "x/locations/1", "accounts/x/locations/1", "accounts//locations/1",
    "accounts/1/", "accounts/1/locations", "projects/1/locations/1",  # malformed prefixes
    "locations/1/locations/2", "accounts/1/locations/2/locations/3",  # several location segments
    "Locations/1", "LOCATIONS/1", "accounts/1/Locations/1", "Accounts/1/locations/1",  # case mismatch
    "locations/1 2", "locations/ 1", "locations /1", "accounts/1 /locations/2", "locations/1\t2",  # inner space
])
def test_invalid_location_resources_are_refused(raw):
    with pytest.raises(InvalidLocationResource) as err:
        canonical_location_resource(raw)
    assert str(err.value) == "not a valid Google location resource"  # never echoes the value


def test_the_strict_identity_never_falls_back_to_the_lenient_url_helper(monkeypatch):
    from app.services import location_service

    def boom(*_a, **_k):
        raise AssertionError("the lenient helper must not be used for coordination")

    monkeypatch.setattr(location_service, "_bare_location_resource", boom)
    assert canonical_location_resource("accounts/1/locations/2") == "locations/2"
    with pytest.raises(InvalidLocationResource):
        canonical_location_resource("locations/2/extra")  # the lenient helper would have returned it


# =========================================================================================== HMAC derivation
def test_keys_are_hmac_sha256_of_the_domain_tagged_canonical_resource():
    s = _secret()
    ring = _keyring(f"v1:{s}", "v1")
    key = ring.current_key("accounts/7/locations/42")
    expected = hmac.new(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)), b"gmb-location:locations/42",
                        hashlib.sha256).hexdigest()
    assert key == ResourceKey(version="v1", digest=expected)
    assert len(key.digest) == 64 and key.digest == key.digest.lower() and int(key.digest, 16) >= 0


def test_derivation_is_deterministic_and_identity_based():
    ring = _keyring(f"v1:{_secret()}", "v1")
    a = ring.current_key("locations/42")
    assert a == ring.current_key("locations/42") == ring.current_key(" accounts/9/locations/42 ")
    assert a.digest != ring.current_key("locations/43").digest


def test_a_different_secret_version_gives_a_different_key():
    ring = _keyring(f"v1:{_secret()},v2:{_secret()}", "v2")
    assert ring.key_for("v1", "locations/42").digest != ring.key_for("v2", "locations/42").digest
    assert ring.current_key("locations/42").version == "v2"


def test_candidate_keys_cover_every_accepted_version_current_first():
    ring = _keyring(f"v1:{_secret()},v3:{_secret()},v2:{_secret()}", "v2")
    keys = ring.candidate_keys("locations/42")
    assert [k.version for k in keys] == ["v2", "v1", "v3"]
    assert ring.accepted_versions == ("v2", "v1", "v3")
    assert ring.matches("locations/42", keys[1]) and ring.matches("accounts/1/locations/42", keys[2])
    assert not ring.matches("locations/43", keys[1])


def test_a_missing_version_is_an_error_never_a_fallback():
    ring = _keyring(f"v2:{_secret()}", "v2")
    with pytest.raises(ResourceKeyConfigError) as err:
        ring.key_for("v1", "locations/42")
    assert err.value.code == "accepted_version_missing"
    with pytest.raises(ResourceKeyConfigError):
        ring.matches("locations/42", ResourceKey(version="v1", digest="0" * 64))
    with pytest.raises(ResourceKeyConfigError) as err:
        ring.require_versions({"v1", "v2", None})
    assert err.value.code == "accepted_version_missing" and "v1" in str(err.value)
    ring.require_versions({"v2", None})  # all loaded: fine


def test_an_invalid_resource_never_gets_a_key():
    ring = _keyring(f"v1:{_secret()}", "v1")
    for raw in ("locations/1/extra", "", None, "Locations/1"):
        with pytest.raises(InvalidLocationResource):
            ring.current_key(raw)


def test_digests_are_compared_in_constant_time(monkeypatch):
    ring = _keyring(f"v1:{_secret()}", "v1")
    d = ring.current_key("locations/42").digest
    other = ring.current_key("locations/43").digest
    calls = []
    real = hmac.compare_digest
    monkeypatch.setattr(rk.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b))
    assert digests_equal(d, d) is True and digests_equal(d, other) is False
    assert len(calls) == 2  # every well-formed comparison goes through hmac.compare_digest
    for bad in (d.upper(), d[:-1], d + "0", None, 42, b"x" * 64, "g" * 64):
        assert digests_equal(d, bad) is False and digests_equal(bad, d) is False


def test_identical_configuration_on_two_instances_derives_identical_keys(monkeypatch):
    value = f"v1:{_secret()},v2:{_secret()}"
    monkeypatch.setenv("GMB_FIX_RESOURCE_KEY_SECRETS", value)
    monkeypatch.setenv("GMB_FIX_RESOURCE_KEY_CURRENT", "v2")
    first, second = Settings(), Settings()  # two independently loaded processes' settings
    a, b = ResourceKeyring.from_settings(first), ResourceKeyring.from_settings(second)
    assert a.candidate_keys("accounts/5/locations/42") == b.candidate_keys("locations/42")


# =========================================================================================== no leaks
def test_secrets_keys_and_identifiers_never_appear_in_reprs_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    s = _secret()
    ring = _keyring(f"v1:{s}", "v1")
    key = ring.current_key("locations/987654321")
    assert s not in repr(ring) and key.digest not in repr(key) and "987654321" not in repr(key)
    assert repr(ResourceKeyring) and "v1" in repr(ring)
    settings_repr = repr(_settings(f"v1:{s}", "v1"))
    assert s not in settings_repr  # SecretStr
    for raw in ("locations/987654321/x", "accounts/1/locations/98765432a"):
        with pytest.raises(InvalidLocationResource) as err:
            ring.current_key(raw)
        assert "98765432" not in str(err.value)
    weak = _secret(8)
    for bad in (f"v1:{weak}", f"v1:{s},v1:{s}", f"v1:{s},v2:{s}", f"vX:{s}"):
        with pytest.raises(ResourceKeyConfigError) as err:
            _keyring(bad, "v1")
        assert s not in str(err.value) and weak not in str(err.value)
    assert s not in caplog.text and key.digest not in caplog.text and "987654321" not in caplog.text


# =========================================================================================== configuration
def test_a_valid_single_version():
    ring = _keyring(f"v1:{_secret()}", "v1")
    assert ring.current_version == "v1" and ring.accepted_versions == ("v1",)


def test_valid_multiple_versions_with_whitespace_and_padding():
    s1 = _secret()
    s2 = base64.urlsafe_b64encode(secrets.token_bytes(33)).decode()  # with "=" padding
    ring = _keyring(f" v1:{s1} , v12:{s2} ", " v12 ")
    assert ring.current_version == "v12" and set(ring.accepted_versions) == {"v1", "v12"}


@pytest.mark.parametrize("value,current,code", [
    ("", "v1", "secrets_missing"),
    ("   ", "v1", "secrets_missing"),
    ("v1:{s}", "", "current_version_missing"),
    ("v1:{s}", "1", "current_version_invalid"),
    ("v1:{s}", "v2", "current_version_not_accepted"),
    ("v1:{s},v2:", "v1", "secret_missing"),            # a retained version without its secret
    ("v1:", "v1", "secret_missing"),
    ("v1", "v1", "entry_malformed"),
    ("v1:{s},", "v1", "entry_malformed"),
    ("version1:{s}", "v1", "version_invalid"),
    ("v0:{s}", "v1", "version_invalid"),
    ("v01:{s}", "v1", "version_invalid"),
    ("V1:{s}", "v1", "version_invalid"),
    ("v12345:{s}", "v1", "version_invalid"),
    ("v1:{s},v1:{t}", "v1", "version_duplicate"),
    ("v1:{weak}", "v1", "secret_too_weak"),
    ("v1:not base64!!", "v1", "secret_invalid_encoding"),
    ("v1:{s}===", "v1", "secret_invalid_encoding"),
    ("v1:{s},v2:{s}", "v1", "secret_duplicate"),
])
def test_invalid_configurations_are_refused(value, current, code):
    value = value.format(s=_secret(), t=_secret(), weak=_secret(16))
    with pytest.raises(ResourceKeyConfigError) as err:
        _keyring(value, current)
    assert err.value.code == code


def test_the_token_encryption_key_is_never_accepted_as_a_resource_key_secret():
    token_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    s = _settings(f"v1:{token_key}", "v1", token_encryption_key=token_key)
    with pytest.raises(ResourceKeyConfigError) as err:
        ResourceKeyring.from_settings(s)
    assert err.value.code == "secret_reused" and token_key not in str(err.value)


def test_no_default_secret_exists():
    fresh = get_settings()
    assert fresh.gmb_fix_resource_key_secrets.get_secret_value() == "" and fresh.gmb_fix_resource_key_current == ""


# =========================================================================================== startup
def test_with_both_flags_off_nothing_is_required():
    assert check_resource_key_config_at_startup(_settings()) is None
    assert check_resource_key_config_at_startup(_settings("garbage", "nope")) is None


@pytest.mark.parametrize("flags", [{"fix": True}, {"services": True}, {"fix": True, "services": True}])
def test_each_flag_alone_requires_a_valid_configuration(flags):
    with pytest.raises(ResourceKeyConfigError) as err:
        check_resource_key_config_at_startup(_settings(**flags))
    assert err.value.code == "secrets_missing"
    ring = check_resource_key_config_at_startup(_settings(f"v1:{_secret()}", "v1", **flags))
    assert isinstance(ring, ResourceKeyring) and ring.current_version == "v1"


def test_api_startup_fails_closed_before_opening_anything(monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "settings", _settings(fix=True))
    touched = []
    monkeypatch.setattr(main.shared_provider_config_cache, "get_raw_chain",
                        lambda: touched.append("warm-up") or asyncio.sleep(0))

    async def start():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(ResourceKeyConfigError):
        asyncio.run(start())
    assert touched == []  # failed before any warm-up or connection


def test_the_worker_reports_an_invalid_configuration_but_keeps_reconciling(caplog):
    from app.workers import gmb_fix_worker

    caplog.set_level(logging.CRITICAL, logger="gmb-service.fix_worker")
    assert gmb_fix_worker.report_resource_key_config(_settings(services=True)) is False
    assert "gmb_fix_worker.resource_key_config_invalid" in caplog.text
    caplog.clear()
    assert gmb_fix_worker.report_resource_key_config(_settings(f"v1:{_secret()}", "v1", services=True)) is True
    assert gmb_fix_worker.report_resource_key_config(_settings()) is True  # flags off: nothing required
    assert caplog.text == ""


# =========================================================================================== proposal creation guards
NO_KEY = {"gmb_fix_resource_key_secrets": SecretStr(""), "gmb_fix_resource_key_current": ""}


def test_a_description_proposal_is_refused_without_a_resource_key(w, monkeypatch):
    monkeypatch.setattr(deps, "settings", ENABLED.model_copy(update=NO_KEY))
    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    w["g"].fix_calls.clear()
    before = _fixes_at(w)
    response = create(w["client"], w["owner"], action, source="OWNER", text="Skyra Dental is a dentist in Badlapur.")
    assert response.status_code == 409 and code_of(response) == "FIX_DISABLED"
    assert before == 0
    assert w["g"].fix_calls == []  # nothing read from Google
    assert _fixes_at(w) == 0  # nothing stored


def _fixes_at(w) -> int:
    import uuid

    from sqlalchemy import func, select

    from app.db.session import database
    from app.models.gmb_audit_fix import GmbAuditFix

    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(func.count()).select_from(GmbAuditFix)
                                        .where(GmbAuditFix.gmb_location_id == uuid.UUID(w["loc"])))
    return run(w["client"], _impl)


def test_regeneration_is_refused_without_a_resource_key(w, monkeypatch):
    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    fix = create(w["client"], w["owner"], action, source="AI").json()["data"]["fix"]
    monkeypatch.setattr(deps, "settings", ENABLED.model_copy(update=NO_KEY))
    response = w["client"].post(f"{API}/fixes/{fix['id']}/regenerate", headers=_auth_header(w["owner"]))
    assert response.status_code == 409 and code_of(response) == "FIX_DISABLED"
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"  # untouched


def test_a_services_proposal_is_refused_without_a_resource_key(w, monkeypatch):
    from tests.test_gmb_services_fix_execution import BODY, SERVICES_ON

    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update=NO_KEY))
    reads = w["g"].services_reads
    response = w["client"].post(f"{API}/actions/{w['action']}/services-fixes", json=BODY,
                                headers=_auth_header(w["owner"]))
    assert response.status_code == 409 and code_of(response) == "SERVICES_FIX_DISABLED"
    assert w["g"].services_reads == reads  # refused before reading Google


def test_proposals_still_work_with_a_valid_resource_key(w):
    from tests.test_gmb_services_fix_execution import _approved

    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    assert create(w["client"], w["owner"], action, source="OWNER",
                  text="Skyra Dental is a dentist in Badlapur.").status_code == 201
    assert _approved(w)["status"] == "APPROVED"


from tests.test_gmb_services_fix_execution import w  # noqa: E402,F401 - the shared P3.6 fixture
