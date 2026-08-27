"""Tests for `RequestContextFilter`'s Phase 0C Stage 4 fix: an explicit
`extra={"user_id": ...}` / `extra={"request_id": ...}` on a log call must be
preserved, not silently overwritten by the request-scoped contextvar.

Previously the filter unconditionally overwrote both fields on every
record, which discarded any explicit value a caller passed (typically
clobbering it to `None` outside an active request context, e.g. in a
background/best-effort code path) — several call sites elsewhere in the
codebase worked around this with a differently-named field (`target_service`,
`notify_user_id`) instead of the root cause being fixed. This file proves
the root-cause fix directly against `RequestContextFilter`, independent of
any handler/formatter plumbing (a filter attached to one handler has no
effect on another, e.g. pytest's own log-capture handler, so testing via
`caplog` would not actually exercise this filter).
"""

import logging

from sendlo_shared.logging import (
    RequestContextFilter,
    clear_request_context,
    set_request_context,
)


def _make_record(**extra) -> logging.LogRecord:
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test message",
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_explicit_user_id_is_preserved_not_overwritten():
    clear_request_context()
    set_request_context(user_id="context-user")
    record = _make_record(user_id="explicit-user")

    RequestContextFilter("some-service").filter(record)

    assert record.user_id == "explicit-user"
    clear_request_context()


def test_explicit_request_id_is_preserved_not_overwritten():
    clear_request_context()
    set_request_context(request_id="context-request")
    record = _make_record(request_id="explicit-request")

    RequestContextFilter("some-service").filter(record)

    assert record.request_id == "explicit-request"
    clear_request_context()


def test_no_explicit_value_still_falls_back_to_context():
    """Regression guard: this is the dominant existing behavior across the
    whole fleet (the overwhelming majority of log calls don't pass
    request_id/user_id via extra) and must be completely unaffected."""
    clear_request_context()
    set_request_context(request_id="context-request", user_id="context-user")
    record = _make_record()

    RequestContextFilter("some-service").filter(record)

    assert record.request_id == "context-request"
    assert record.user_id == "context-user"
    clear_request_context()


def test_no_explicit_value_and_no_context_is_none():
    clear_request_context()
    record = _make_record()

    RequestContextFilter("some-service").filter(record)

    assert record.request_id is None
    assert record.user_id is None


def test_service_field_is_always_set_unconditionally():
    clear_request_context()
    record = _make_record()

    RequestContextFilter("my-service").filter(record)

    assert record.service == "my-service"


def test_explicit_user_id_preserved_even_when_context_has_a_different_value():
    """The exact bug shape: a background/best-effort code path explicitly
    logs a real user_id while the ambient request context (if any) belongs
    to something unrelated — the explicit value must win."""
    clear_request_context()
    set_request_context(user_id="ambient-context-user")
    record = _make_record(user_id="the-real-user-id")

    RequestContextFilter("some-service").filter(record)

    assert record.user_id == "the-real-user-id"
    clear_request_context()
