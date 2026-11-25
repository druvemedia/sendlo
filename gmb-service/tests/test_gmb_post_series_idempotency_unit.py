"""Idempotency for series creation — the pure parts (no database, no Redis): the
`Idempotency-Key` rules, the request fingerprint, the conflict error, the stored model's
schema and the migration's place in the revision chain. The behaviour against Postgres
(replay, mismatch, concurrency, rollback, ownership) is in `test_gmb_post_series_idempotency.py`."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.models.enums import GmbPostCtaActionType
from app.models.gmb_post_series import GmbPostSeriesCreateKey
from app.schemas.post_series import GmbPostSeriesCreateRequest
from app.services.series_idempotency import (
    FINGERPRINT_VERSION,
    IdempotencyKeyMismatch,
    key_hash,
    request_fingerprint,
    validate_key,
)
from sendlo_shared.exceptions import ValidationException

_ROOT = Path(__file__).resolve().parents[1]
KEY = "7d0f6a3e-4b1c-4f0e-9a5b-2c8d1e6f3a90"


def _request(**kw) -> GmbPostSeriesCreateRequest:
    d = dict(frequency_unit="WEEK", interval=1, weekdays=["MON", "THU"], local_time="09:00", time_zone="Asia/Kolkata",
             start_date="2026-11-02", max_occurrences=12,
             template={"topic_mode": "MANUAL", "topic": "Autumn menu", "cta_action_type": "BOOK", "cta_url": "https://example.com/book"})
    d.update(kw)
    return GmbPostSeriesCreateRequest(**d)


class TestKey:
    @pytest.mark.parametrize("key", [KEY, "a" * 16, "A" * 128, "client:2026-10-29.attempt_1-x"])
    def test_accepted(self, key):
        assert validate_key(key) == key

    def test_absent_is_none(self):
        assert validate_key(None) is None

    @pytest.mark.parametrize("key", ["", "short", "a" * 15, "a" * 129, "has space in it 123", "üñíçødé-key-123456", "semi;colon;key;1234", "x\n" * 10])
    def test_refused_without_echoing_the_value(self, key):
        with pytest.raises(ValidationException) as caught:
            validate_key(key)
        assert caught.value.errors[0]["code"] == "INVALID_IDEMPOTENCY_KEY"
        if key:
            assert key not in caught.value.message and all(key not in str(e) for e in caught.value.errors)

    def test_only_a_hash_is_kept(self):
        h = key_hash(KEY)
        assert len(h) == 64 and KEY not in h and h == key_hash(KEY) and h != key_hash(KEY.upper())


class TestFingerprint:
    def test_python_and_json_dumps_agree_and_are_versioned(self):
        req = _request()
        fp = request_fingerprint(req.model_dump())
        assert fp == request_fingerprint(req.model_dump(mode="json"))
        assert fp.startswith(f"{FINGERPRINT_VERSION}:")

    def test_weekday_order_means_nothing(self):
        assert request_fingerprint(_request(weekdays=["THU", "MON"]).model_dump()) == request_fingerprint(_request().model_dump())

    def test_defaults_count(self):
        # approval_mode defaults to MANUAL; sending it explicitly is the same request.
        assert request_fingerprint(_request(approval_mode="MANUAL").model_dump()) == request_fingerprint(_request().model_dump())
        assert request_fingerprint(_request(approval_mode="AUTO").model_dump()) != request_fingerprint(_request().model_dump())

    @pytest.mark.parametrize("change", [
        {"frequency_unit": "DAY", "weekdays": []},
        {"interval": 2},
        {"weekdays": ["MON"]},
        {"local_time": "10:00"},
        {"time_zone": "Asia/Dubai"},
        {"time_zone": None},
        {"start_date": "2026-11-03"},
        {"end_date": "2026-12-31", "max_occurrences": None},
        {"max_occurrences": 13},
        {"template": {"topic_mode": "AUTO"}},
        {"template": {"topic_mode": "MANUAL", "topic": "Winter menu", "cta_action_type": "BOOK", "cta_url": "https://example.com/book"}},
        {"template": {"topic_mode": "MANUAL", "topic": "Autumn menu", "details": "x", "cta_action_type": "BOOK", "cta_url": "https://example.com/book"}},
        {"template": {"topic_mode": "MANUAL", "topic": "Autumn menu", "cta_action_type": "CALL"}},
        {"template": {"topic_mode": "MANUAL", "topic": "Autumn menu", "cta_action_type": "BOOK", "cta_url": "https://example.com/other"}},
        {"template": {"topic_mode": "MANUAL", "topic": "Autumn menu", "cta_text": "Hi", "cta_action_type": "BOOK", "cta_url": "https://example.com/book"}},
    ])
    def test_every_semantic_field_changes_it(self, change):
        assert request_fingerprint(_request(**change).model_dump()) != request_fingerprint(_request().model_dump())

    def test_enums_and_dates_are_canonical(self):
        raw = {"start_date": date(2026, 11, 2), "template": {"cta_action_type": GmbPostCtaActionType("BOOK")}}
        json_form = {"start_date": "2026-11-02", "template": {"cta_action_type": "BOOK"}}
        assert request_fingerprint(raw) == request_fingerprint(json_form)


def test_mismatch_is_a_stable_409():
    err = IdempotencyKeyMismatch()
    assert (err.status_code, err.error_code) == (409, "IDEMPOTENCY_KEY_MISMATCH")
    assert err.errors == [{"code": "IDEMPOTENCY_KEY_MISMATCH", "message": "Idempotency-Key reused with a different request body"}]


def test_model_schema():
    table = GmbPostSeriesCreateKey.__table__
    assert table.fullname == "gmb.gmb_post_series_create_keys"
    assert {c.name for c in table.columns} == {
        "id", "user_id", "gmb_location_id", "key_hash", "request_fingerprint", "series_id", "response_status", "response_body", "created_at",
    }
    assert all(not c.nullable for c in table.columns)
    indexes = {i.name: ([c.name for c in i.columns], i.unique) for i in table.indexes}
    assert indexes["uq_gmb_post_series_create_keys_scope"] == (["user_id", "gmb_location_id", "key_hash"], True)
    assert indexes["ix_gmb_post_series_create_keys_series_id"] == (["series_id"], False)
    assert {(fk.target_fullname, fk.ondelete) for fk in table.foreign_keys} == {
        ("gmb.gmb_locations.id", "CASCADE"), ("gmb.gmb_post_series.id", "CASCADE"),
    }


def test_replays_go_through_the_same_auth_and_rate_limit_as_every_create():
    """Both run as dependencies BEFORE the handler — so a replay (decided inside the handler) is
    authenticated, ownership-checked by the service and counted by `gmb-post-series-create`."""
    from fastapi.routing import APIRoute

    from app.api.deps import get_current_user_id, get_unrestricted_user_id
    from app.api.v1.post_series import router, series_create_rate_limit

    route = next(r for r in router.routes if isinstance(r, APIRoute) and r.path == "/gmb/locations/{location_id}/post-series" and "POST" in r.methods)
    calls = {d.call for d in route.dependant.dependencies}
    # H1 (2026-11-25): the user comes from `get_unrestricted_user_id`, which IS `get_current_user_id` plus the
    # account-restriction check — the same authentication as before, with the restriction refused first.
    assert series_create_rate_limit in calls and get_unrestricted_user_id in calls
    (user_dep,) = [d for d in route.dependant.dependencies if d.call is get_unrestricted_user_id]
    assert {d.call for d in user_dep.dependencies} == {get_current_user_id}
    headers = [p.alias for p in route.dependant.header_params]
    assert headers == ["Idempotency-Key"]


def test_migration_is_the_single_head_after_the_audit_schedules_revision():
    script = ScriptDirectory.from_config(Config(str(_ROOT / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1  # one linear chain; later revisions (e.g. GMB-PHOTOS-1) build on this one
    assert "c6e2f9a4b8d1" in {rev.revision for rev in script.walk_revisions("base", heads[0])}
    assert script.get_revision("c6e2f9a4b8d1").down_revision == "a9d4e2f7c1b3"
