"""M-A Phase 1: a device whose sign-in session was ended cannot register (or
re-validate) its push token, and an "every session revoked" event cannot be
lost to a registration in flight.

- `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED`, default off, and push delivery
  needing it (`Settings.push_delivery_enabled`);
- `AuthServiceClient.is_session_active` against a mock transport (the
  contract of auth-service's `POST /internal/sessions/status`);
- `POST /notifications/device-tokens` through the real app and Postgres: the
  check before any write, the second check before commit, 401
  `SESSION_INACTIVE`, 503 fail-closed, GET and DELETE unaffected;
- the per-user lock against real Postgres with concurrent transactions:
  the security-event consumer waits for a registration in flight and then
  invalidates it; a registration waits for the consumer and is then refused.

auth-service's side (which sessions answer active) is
auth-service/tests/test_internal_session_status_api.py.
"""

import asyncio
import contextlib
import json
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import create_async_engine

import app.api.deps as deps
from app.clients.auth_service_client import AuthServiceClient, SessionStatusUnavailable
from app.core.config import Settings, get_settings
from app.db.session import database
from app.main import app
from app.models.device_token import DeviceToken
from app.models.enums import Platform
from app.repositories.device_token_repository import DeviceTokenRepository
from app.services.device_token_service import DeviceTokenService
from app.services.session_validation import SessionInactiveException
from app.workers import notification_event_consumer
from sendlo_shared.event_bus import AuthSecurityEvent
from sendlo_shared.security import create_access_token

settings = get_settings()
URL = "/api/v1/notifications/device-tokens"


def _fcm(tag: str) -> str:
    return f"fcm:{tag}:" + "x" * 30


def _token(user_id: uuid.UUID, session_id: uuid.UUID | None) -> str:
    return create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(session_id) if session_id else None, issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )


def _headers(user_id: uuid.UUID, session_id: uuid.UUID | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(user_id, session_id)}"}


def _android(device_id: str, tag: str) -> dict:
    return {"platform": "ANDROID", "device_id": device_id, "credential": {"registration_token": _fcm(tag)}}


def _sql(statement: str, **params):
    """Committed reads/writes on a fresh engine, independent of the app's pool and event loop."""
    async def run():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement), params)
                return [tuple(r) for r in result] if result.returns_rows else None
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _rows(user_id: uuid.UUID) -> list[tuple]:
    return _sql(
        "SELECT device_id, is_valid, credential::text FROM notification.device_tokens WHERE user_id = :u "
        "ORDER BY device_id",
        u=user_id,
    )


def _cleanup(*user_ids: uuid.UUID) -> None:
    for user_id in user_ids:
        _sql("DELETE FROM notification.device_tokens WHERE user_id = :u", u=user_id)


class _FakeSessions:
    """Stands in for `deps.auth_service_client`. Each answer is True, False or an exception; the last one
    repeats."""

    def __init__(self, *answers) -> None:
        self._answers = list(answers)
        self.calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def is_session_active(self, *, session_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        self.calls.append((session_id, user_id))
        answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def sessions(monkeypatch):
    """Switches the check on and installs a fake auth-service: `sessions(True, False)`."""
    monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", True)

    def install(*answers) -> _FakeSessions:
        fake = _FakeSessions(*answers)
        monkeypatch.setattr(deps, "auth_service_client", fake)
        return fake

    return install


def _error_code(response) -> str:
    return response.json()["errors"][0]["code"]


# --- configuration ---------------------------------------------------------------------------------------------


def test_the_session_check_is_off_by_default(monkeypatch):
    monkeypatch.delenv("DEVICE_REGISTRATION_SESSION_CHECK_ENABLED", raising=False)
    assert Settings.model_fields["device_registration_session_check_enabled"].default is False
    assert Settings(_env_file=None).device_registration_session_check_enabled is False


def test_the_session_check_reads_its_environment_variable(monkeypatch):
    monkeypatch.setenv("DEVICE_REGISTRATION_SESSION_CHECK_ENABLED", "true")
    assert Settings(_env_file=None).device_registration_session_check_enabled is True
    monkeypatch.setenv("DEVICE_REGISTRATION_SESSION_CHECK_ENABLED", "false")
    assert Settings(_env_file=None).device_registration_session_check_enabled is False


@pytest.mark.parametrize(
    ("push", "check", "delivered"),
    [(False, False, False), (False, True, False), (True, False, False), (True, True, True)],
)
def test_push_is_delivered_only_with_both_switches_on(push, check, delivered):
    configured = Settings(
        _env_file=None, NOTIFICATIONS_PUSH_ENABLED=push, DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=check
    )
    assert configured.push_delivery_enabled is delivered
    assert configured.push_requested_without_session_check is (push and not check)


def test_by_default_push_is_off():
    assert Settings(_env_file=None).push_delivery_enabled is False


# --- the auth-service client -----------------------------------------------------------------------------------


def _client_with(handler) -> AuthServiceClient:
    return AuthServiceClient(settings=settings, transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_client_asks_the_internal_status_endpoint_with_the_service_credential():
    seen = {}
    session_id, user_id = uuid.uuid4(), uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(
            method=request.method, path=request.url.path, auth=request.headers.get("authorization"),
            body=json.loads(request.content),
        )
        return httpx.Response(200, json={"success": True, "data": {"active": True}})

    assert await _client_with(handler).is_session_active(session_id=session_id, user_id=user_id) is True
    assert seen == {
        "method": "POST", "path": "/api/v1/internal/sessions/status",
        "auth": f"Bearer {settings.admin_service_credential}",
        "body": {"session_id": str(session_id), "user_id": str(user_id)},
    }


@pytest.mark.asyncio
async def test_client_reports_an_ended_session():
    client = _client_with(lambda r: httpx.Response(200, json={"data": {"active": False}}))
    assert await client.is_session_active(session_id=uuid.uuid4(), user_id=uuid.uuid4()) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"data": {"active": True}}),
        httpx.Response(401, json={"success": False}),
        httpx.Response(404, json={"success": False}),
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"data": {}}),
        httpx.Response(200, json={"data": None}),
        httpx.Response(200, json={"data": {"active": "true"}}),
        httpx.Response(200, json={"data": {"active": 1}}),
        httpx.Response(200, json=[]),
    ],
    ids=["500", "401", "404", "503", "not-json", "no-active", "no-data", "string", "int", "list"],
)
async def test_client_never_guesses(response):
    client = _client_with(lambda r: response)
    with pytest.raises(SessionStatusUnavailable):
        await client.is_session_active(session_id=uuid.uuid4(), user_id=uuid.uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")], ids=["down", "timeout"])
async def test_client_reports_an_unreachable_auth_service(error):
    def handler(request):
        raise error

    with pytest.raises(SessionStatusUnavailable):
        await _client_with(handler).is_session_active(session_id=uuid.uuid4(), user_id=uuid.uuid4())


# --- registration through the app ------------------------------------------------------------------------------


def test_switched_off_registration_never_calls_auth_service(client, monkeypatch):
    monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", False)
    monkeypatch.setattr(deps, "auth_service_client", _FakeSessions(AssertionError("must not be called")))
    user = uuid.uuid4()
    try:
        response = client.post(URL, json=_android("d1", f"{user}-off"), headers=_headers(user, uuid.uuid4()))
        assert response.status_code == 200
        assert [r[:2] for r in _rows(user)] == [("d1", True)]
    finally:
        _cleanup(user)


def test_an_active_session_registers_after_two_checks(client, sessions):
    fake = sessions(True)
    user, sid = uuid.uuid4(), uuid.uuid4()
    try:
        response = client.post(URL, json=_android("d1", f"{user}-a"), headers=_headers(user, sid))
        assert response.status_code == 200, response.text
        assert response.json()["data"]["is_valid"] is True
        assert fake.calls == [(sid, user), (sid, user)]  # before the write, and again before the commit
        assert [r[:2] for r in _rows(user)] == [("d1", True)]
    finally:
        _cleanup(user)


def test_an_ended_session_is_refused_before_anything_is_written(client, sessions):
    fake = sessions(False)
    user, sid = uuid.uuid4(), uuid.uuid4()
    response = client.post(URL, json=_android("d1", f"{user}-ended"), headers=_headers(user, sid))
    assert response.status_code == 401
    assert _error_code(response) == "SESSION_INACTIVE"
    assert fake.calls == [(sid, user)]
    assert _rows(user) == []


def test_a_session_ended_between_the_checks_leaves_nothing_behind(client, sessions):
    fake = sessions(True, False)
    user, sid = uuid.uuid4(), uuid.uuid4()
    response = client.post(URL, json=_android("d1", f"{user}-race"), headers=_headers(user, sid))
    assert response.status_code == 401
    assert _error_code(response) == "SESSION_INACTIVE"
    assert len(fake.calls) == 2
    assert _rows(user) == []  # the insert was rolled back


def test_a_revoked_row_is_not_made_valid_again(client, sessions, monkeypatch):
    """The scenario M-A is about: "sign out everywhere" invalidated the row, and the signed-out device
    then tries to register again with its still-unexpired access token."""
    user, sid = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", False)
    try:
        assert client.post(URL, json=_android("d1", f"{user}-old"), headers=_headers(user, sid)).status_code == 200
        _sql("UPDATE notification.device_tokens SET is_valid = false WHERE user_id = :u", u=user)
        before = _rows(user)

        monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", True)
        for answers in [(False,), (True, False)]:
            sessions(*answers)
            response = client.post(URL, json=_android("d1", f"{user}-new"), headers=_headers(user, sid))
            assert response.status_code == 401
            assert _rows(user) == before  # still invalid, credential untouched
        assert before[0][1] is False
    finally:
        _cleanup(user)


def test_a_valid_row_is_not_rewritten_by_an_ended_session(client, sessions):
    user, sid = uuid.uuid4(), uuid.uuid4()
    sessions(True)
    try:
        assert client.post(URL, json=_android("d1", f"{user}-1"), headers=_headers(user, sid)).status_code == 200
        before = _rows(user)
        sessions(True, False)
        response = client.post(URL, json=_android("d1", f"{user}-2"), headers=_headers(user, sid))
        assert response.status_code == 401
        assert _rows(user) == before
    finally:
        _cleanup(user)


@pytest.mark.parametrize("answers", [(SessionStatusUnavailable("down"),), (True, SessionStatusUnavailable("down"))],
                         ids=["first-check", "second-check"])
def test_auth_service_unavailable_fails_closed(client, sessions, answers):
    sessions(*answers)
    user = uuid.uuid4()
    response = client.post(URL, json=_android("d1", f"{user}-503"), headers=_headers(user, uuid.uuid4()))
    assert response.status_code == 503
    assert _error_code(response) == "TEMPORARILY_UNAVAILABLE"
    assert _rows(user) == []


def test_a_token_without_a_session_id_is_refused(client, sessions):
    fake = sessions(True)
    user = uuid.uuid4()
    response = client.post(URL, json=_android("d1", f"{user}-nosid"), headers=_headers(user, None))
    assert response.status_code == 401
    assert _error_code(response) == "SESSION_INACTIVE"
    assert fake.calls == []
    assert _rows(user) == []


def test_refusals_reveal_nothing(client, sessions):
    sessions(False)
    user, sid = uuid.uuid4(), uuid.uuid4()
    token = _fcm(f"{user}-secret")
    response = client.post(
        URL, json={"platform": "ANDROID", "device_id": "d1", "credential": {"registration_token": token}},
        headers=_headers(user, sid),
    )
    assert response.status_code == 401
    for value in (token, str(user), str(sid)):
        assert value not in response.text


def test_list_and_delete_work_while_auth_service_is_down(client, sessions, monkeypatch):
    """Sign-out clean-up (GET by device id, then DELETE) never depends on auth-service."""
    user, sid = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", False)
    try:
        created = client.post(URL, json=_android("d1", f"{user}-gd"), headers=_headers(user, sid))
        assert created.status_code == 200
        fake = sessions(SessionStatusUnavailable("down"))

        listed = client.get(URL, headers=_headers(user, sid))
        assert listed.status_code == 200
        assert [t["device_id"] for t in listed.json()["data"]] == ["d1"]
        deleted = client.delete(f"{URL}/{created.json()['data']['id']}", headers=_headers(user, sid))
        assert deleted.status_code == 200
        assert fake.calls == []
        assert _rows(user) == []
    finally:
        _cleanup(user)


def test_list_and_delete_work_for_an_ended_session(client, sessions):
    user, sid = uuid.uuid4(), uuid.uuid4()
    sessions(True)
    try:
        created = client.post(URL, json=_android("d1", f"{user}-ge"), headers=_headers(user, sid))
        assert created.status_code == 200
        fake = sessions(False)
        assert client.get(URL, headers=_headers(user, sid)).status_code == 200
        assert client.delete(f"{URL}/{created.json()['data']['id']}", headers=_headers(user, sid)).status_code == 200
        assert fake.calls == []
    finally:
        _cleanup(user)


def test_token_ownership_moves_to_the_new_account_with_the_check_on(client, sessions):
    """Unchanged Phase 0 behaviour: one valid row per physical token."""
    sessions(True)
    first, second = uuid.uuid4(), uuid.uuid4()
    body = _android("shared-phone", f"{first}-shared")
    try:
        assert client.post(URL, json=body, headers=_headers(first, uuid.uuid4())).status_code == 200
        assert client.post(URL, json=body, headers=_headers(second, uuid.uuid4())).status_code == 200
        assert [r[1] for r in _rows(first)] == [False]
        assert [r[1] for r in _rows(second)] == [True]
    finally:
        _cleanup(first, second)


def test_a_refused_registration_leaves_the_previous_owner_untouched(client, sessions):
    """The second check rolls back the whole registration, including invalidating another account's row."""
    first, second = uuid.uuid4(), uuid.uuid4()
    body = _android("shared-phone", f"{first}-keep")
    sessions(True)
    try:
        assert client.post(URL, json=body, headers=_headers(first, uuid.uuid4())).status_code == 200
        sessions(True, False)
        assert client.post(URL, json=body, headers=_headers(second, uuid.uuid4())).status_code == 401
        assert [r[1] for r in _rows(first)] == [True]
        assert _rows(second) == []
    finally:
        _cleanup(first, second)


# --- the per-user lock, with real concurrent transactions -----------------------------------------------------

STILL_WAITING = 0.6  # seconds a blocked transaction is given to (wrongly) finish


async def _committed_token(user_id: uuid.UUID, device_id: str, *, valid: bool) -> None:
    async with database.session_scope() as session:
        session.add(DeviceToken(
            user_id=user_id, platform=Platform.ANDROID, device_id=device_id, is_valid=valid,
            credential={"registration_token": _fcm(f"{user_id}-{device_id}-seed")},
        ))


async def _validity(user_id: uuid.UUID) -> dict[str, bool]:
    async with database.session_scope() as session:
        rows = await session.execute(
            select(DeviceToken.device_id, DeviceToken.is_valid).where(DeviceToken.user_id == user_id)
        )
        return dict(rows.all())


async def _delete(*user_ids: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(DeviceToken).where(DeviceToken.user_id.in_(user_ids)))


async def _register(user_id: uuid.UUID, device_id: str, *, before_commit=None) -> None:
    """One registration in its own transaction, as the route runs it: lock, write, `before_commit`, commit."""
    async with database.session_factory() as session:
        service = DeviceTokenService(device_token_repo=DeviceTokenRepository(session), settings=settings)
        try:
            await service.register(
                user_id=user_id, platform=Platform.ANDROID, device_id=device_id,
                credential={"registration_token": _fcm(f"{user_id}-{device_id}-{uuid.uuid4().hex[:6]}")},
                before_commit=before_commit,
            )
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


def _paused_until(written: asyncio.Event, release: asyncio.Event, then=None):
    async def before_commit() -> None:
        written.set()
        await release.wait()
        if then is not None:
            await then()

    return before_commit


async def _revoke_all(user_id: uuid.UUID) -> None:
    await notification_event_consumer.handle_event(AuthSecurityEvent(user_id=str(user_id), action="SESSIONS_REVOKED"))


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [None, False, True], ids=["new-device", "invalid-row", "valid-row"])
async def test_revocation_waits_for_a_registration_in_flight_and_then_invalidates_it(existing):
    """Registration has written its row (valid, uncommitted) and is paused just before commit. The
    "sessions revoked" event arrives: the consumer must wait, then invalidate the committed row. Without
    the lock its UPDATE skips the row (it sees the committed version, or nothing) and the device keeps a
    valid token after every session was ended."""
    user = uuid.uuid4()
    if existing is not None:
        await _committed_token(user, "d1", valid=existing)
    written, release = asyncio.Event(), asyncio.Event()
    registration = asyncio.create_task(_register(user, "d1", before_commit=_paused_until(written, release)))
    consumer = None
    try:
        await asyncio.wait_for(written.wait(), 10)
        consumer = asyncio.create_task(_revoke_all(user))
        await asyncio.sleep(STILL_WAITING)
        assert not consumer.done(), "the consumer must wait for the registration's transaction"

        release.set()
        await asyncio.wait_for(registration, 10)
        await asyncio.wait_for(consumer, 10)
        assert await _validity(user) == {"d1": False}
    finally:
        release.set()
        for task in (registration, consumer):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await _delete(user)


@pytest.mark.asyncio
async def test_a_registration_waits_for_a_revocation_in_flight_and_is_then_refused():
    """The consumer holds the user's lock (its transaction is still open). A registration arriving now
    must not write until the consumer commits; its second session check then sees the ended session and
    nothing is stored."""
    user = uuid.uuid4()
    await _committed_token(user, "d1", valid=True)
    revoked = {"done": False}

    async def second_check() -> None:
        if revoked["done"]:
            raise SessionInactiveException()

    registration = None
    async with database.session_factory() as consumer_session:
        try:
            invalidated = await DeviceTokenRepository(consumer_session).invalidate_all_for_user(user)
            assert invalidated == 1
            registration = asyncio.create_task(_register(user, "d1", before_commit=second_check))
            await asyncio.sleep(STILL_WAITING)
            assert not registration.done(), "the registration must wait for the consumer's transaction"
            revoked["done"] = True  # auth-service revoked the session before it published the event
            await consumer_session.commit()

            with pytest.raises(SessionInactiveException):
                await asyncio.wait_for(registration, 10)
            assert await _validity(user) == {"d1": False}
        finally:
            if registration is not None and not registration.done():
                registration.cancel()
                with contextlib.suppress(BaseException):
                    await registration
            await _delete(user)


@pytest.mark.asyncio
async def test_a_registration_after_the_revocation_with_a_still_active_session_is_kept():
    """Phone change keeps the session that made it: that device registers again afterwards and must
    end up valid (the lock only orders the two, it never refuses)."""
    user = uuid.uuid4()
    await _committed_token(user, "kept", valid=True)
    await _committed_token(user, "other", valid=True)
    try:
        await notification_event_consumer.handle_event(AuthSecurityEvent(user_id=str(user), action="PHONE_CHANGED"))
        assert await _validity(user) == {"kept": False, "other": False}
        await _register(user, "kept")
        assert await _validity(user) == {"kept": True, "other": False}
    finally:
        await _delete(user)


@pytest.mark.asyncio
async def test_concurrent_registrations_of_one_device_still_produce_one_valid_row():
    user = uuid.uuid4()
    try:
        await asyncio.gather(*(_register(user, "same-device") for _ in range(4)))
        assert await _validity(user) == {"same-device": True}
    finally:
        await _delete(user)


@pytest.mark.asyncio
async def test_the_lock_is_per_user():
    """Another user's registration is never held up by this user's revocation."""
    user, other = uuid.uuid4(), uuid.uuid4()
    written, release = asyncio.Event(), asyncio.Event()
    paused = asyncio.create_task(_register(user, "d1", before_commit=_paused_until(written, release)))
    try:
        await asyncio.wait_for(written.wait(), 10)
        await asyncio.wait_for(_register(other, "d1"), 5)
        assert await _validity(other) == {"d1": True}
    finally:
        release.set()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(paused, 10)
        await _delete(user, other)
