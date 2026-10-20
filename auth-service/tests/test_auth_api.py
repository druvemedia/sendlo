"""API-layer tests for `/api/v1/auth/*`, run against the real app (real
Postgres/Redis/RabbitMQ via docker-compose) with the FastAPI lifespan
actually triggered. Email/SMS/Google are monkeypatched at the class level
(`EmailSender`/`SmsSender`/`GoogleOAuthClient`) since the running app's real
singletons would otherwise attempt real SMTP/MSG91/Google network calls
this environment can't make — same "fake the true external boundary, keep
everything else real" tiering as every other service's tests.
"""

import io
import uuid

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import get_settings
from app.main import app
from app.services.avatar_service import AvatarService
from app.services.email_sender import EmailSender
from app.services.google_oauth_client import GoogleOAuthClient, GoogleProfile
from app.services.sms_sender import SmsSender


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """Flushes Redis before every test — resets the register/login/otp IP
    rate limiters *and* OTP cooldown/daily-cap counters, so tests don't
    flake against each other's leftover state.

    Uses a plain synchronous client rather than the app's shared async
    `redis_client`: that singleton's connection pool gets bound to whichever
    event loop first uses it (the TestClient's internal loop, once the app
    starts), and touching it from a separate pytest-asyncio-managed loop in
    a fixture causes cross-loop connection errors. A throwaway sync
    connection sidesteps event loops entirely.
    """
    sync_redis.Redis.from_url(get_settings().redis_url).flushdb()
    yield


@pytest.fixture(autouse=True)
def _capture_otp_codes(monkeypatch):
    """Patched at the class level so every instance (including the ones
    already constructed and wired into the app's singletons) picks this up
    — no real SMTP/MSG91 calls happen in this environment.
    """
    captured = {"email": {}, "phone": {}}

    async def fake_send_otp_email(self, *, to, code):
        captured["email"][to] = code

    async def fake_send_security_notice(self, *, to, message):
        captured.setdefault("security_notices", []).append({"to": to, "message": message})

    async def fake_send_otp_sms(self, *, phone, code):
        captured["phone"][phone] = code

    monkeypatch.setattr(EmailSender, "send_otp_email", fake_send_otp_email)
    monkeypatch.setattr(EmailSender, "send_security_notice", fake_send_security_notice)
    monkeypatch.setattr(SmsSender, "send_otp_sms", fake_send_otp_sms)
    return captured


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _unique_email() -> str:
    return f"api-test-{uuid.uuid4().hex[:10]}@example.com"


def _unique_phone() -> str:
    # 10^8-wide, disjoint from fixed +1415555xxxx numbers: API tests commit
    # their users, so a 10k-wide range collided across tests (~9% per run).
    return f"+9198{uuid.uuid4().int % 10**8:08d}"


def _register_full_via_api(client, captured, *, name="Ada", password="correcthorse123"):
    email, phone = _unique_email(), _unique_phone()

    start = client.post("/api/v1/auth/register/start", json={"name": name, "email": email})
    assert start.status_code == 201
    registration_id = start.json()["data"]["registration_id"]

    verify = client.post(
        "/api/v1/auth/register/verify-otp",
        json={"registration_id": registration_id, "channel": "email", "code": captured["email"][email]},
    )
    assert verify.status_code == 200
    assert verify.json()["data"]["next_step"] == "add_missing_identifier"

    add = client.post(
        "/api/v1/auth/register/add-identifier", json={"registration_id": registration_id, "phone": phone}
    )
    assert add.status_code == 200

    verify2 = client.post(
        "/api/v1/auth/register/verify-otp",
        json={"registration_id": registration_id, "channel": "phone", "code": captured["phone"][phone]},
    )
    assert verify2.status_code == 200
    assert verify2.json()["data"]["next_step"] == "set_password"

    set_password = client.post(
        "/api/v1/auth/register/set-password",
        json={"registration_id": registration_id, "password": password},
    )
    assert set_password.status_code == 200
    return set_password.json()["data"], email, phone


def test_health_reports_all_dependencies_healthy(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["dependencies"] == {
        "database": "healthy",
        "redis": "healthy",
        "rabbitmq": "healthy",
    }


def test_full_registration_creates_account_and_auto_logs_in(client, _capture_otp_codes):
    tokens, email, _ = _register_full_via_api(client, _capture_otp_codes)

    assert tokens["access_token"]
    assert tokens["refresh_token"]

    me_response = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me_response.status_code == 200
    body = me_response.json()["data"]
    assert body["email"] == email
    assert body["email_verified"] is True
    assert body["phone_verified"] is True

    no_token_response = client.get("/api/v1/auth/me")
    assert no_token_response.status_code == 401


def test_register_start_rejects_duplicate_email(client, _capture_otp_codes):
    _, email, _ = _register_full_via_api(client, _capture_otp_codes)

    duplicate = client.post("/api/v1/auth/register/start", json={"name": "Eve", "email": email})
    assert duplicate.status_code == 409


def test_register_start_rejects_both_identifiers(client):
    response = client.post(
        "/api/v1/auth/register/start",
        json={"name": "Ada", "email": _unique_email(), "phone": _unique_phone()},
    )
    assert response.status_code == 422


def test_login_by_email_and_by_phone(client, _capture_otp_codes):
    _, email, phone = _register_full_via_api(client, _capture_otp_codes, password="correcthorse123")

    email_login = client.post("/api/v1/auth/login", json={"identifier": email, "password": "correcthorse123"})
    assert email_login.status_code == 200

    phone_login = client.post("/api/v1/auth/login", json={"identifier": phone, "password": "correcthorse123"})
    assert phone_login.status_code == 200


def test_refresh_rotation_and_reuse_detection(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    original_refresh_token = tokens["refresh_token"]

    refresh_response = client.post("/api/v1/auth/refresh", json={"refresh_token": original_refresh_token})
    assert refresh_response.status_code == 200
    rotated_refresh_token = refresh_response.json()["data"]["refresh_token"]
    assert rotated_refresh_token != original_refresh_token

    reuse_response = client.post("/api/v1/auth/refresh", json={"refresh_token": original_refresh_token})
    assert reuse_response.status_code == 401

    # Reuse detection revokes the whole session, so even the latest token is now dead.
    rotated_now_dead_response = client.post("/api/v1/auth/refresh", json={"refresh_token": rotated_refresh_token})
    assert rotated_now_dead_response.status_code == 401


def test_logout_revokes_current_session(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)

    logout_response = client.post(
        "/api/v1/auth/logout", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert logout_response.status_code == 200

    refresh_response = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh_response.status_code == 401


def test_login_rate_limit_by_ip(client):
    """The 11th login attempt within a minute from the same IP is rejected."""
    identifier = _unique_email()
    last_status = None
    for _ in range(11):
        response = client.post(
            "/api/v1/auth/login", json={"identifier": identifier, "password": "irrelevant123"}
        )
        last_status = response.status_code
    assert last_status == 429


def test_google_callback_creates_account_and_logs_in(client, monkeypatch):
    """`sub` must be unique per test run, not a hardcoded literal — this
    file hits the real app's real DB (real commits, not the rollback
    fixture), so a repeated run would otherwise find a leftover user from
    an earlier run via `get_by_google_id` and reuse it instead of creating
    a fresh one, which is correct production behavior but wrong for this
    test's "creates a new account" assertion.
    """
    profile = GoogleProfile(
        sub=f"g-api-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada Creator"
    )

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        return profile

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)

    response = client.post("/api/v1/auth/google/callback", json={"code": "auth-code"})
    assert response.status_code == 200
    tokens = response.json()["data"]

    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.json()["data"]["email"] == profile.email
    assert me.json()["data"]["google_linked"] is True


@pytest.mark.parametrize(
    ("body_extra", "expected"),
    [({}, None), ({"redirect_uri": None}, None), ({"redirect_uri": ""}, ""), ({"redirect_uri": "https://app.example/cb"}, "https://app.example/cb")],
    ids=["omitted", "null", "empty-string", "explicit"],
)
def test_google_callback_preserves_redirect_uri_through_the_request_path(client, monkeypatch, body_extra, expected):
    """Native Google Sign-In posts `redirect_uri: ""`. Request validation,
    the route and the service must hand that empty string to the OAuth
    client unchanged — distinct from an omitted/null field (None), which is
    the only case that falls back to GOOGLE_REDIRECT_URI."""
    profile = GoogleProfile(
        sub=f"g-api-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada Creator"
    )
    captured: dict = {}

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        captured["redirect_uri"] = redirect_uri
        return profile

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)

    response = client.post("/api/v1/auth/google/callback", json={"code": "auth-code", **body_extra})

    assert response.status_code == 200
    assert captured["redirect_uri"] == expected


def test_google_callback_forwards_code_verifier_for_pkce(client, monkeypatch):
    """Mobile PKCE: a caller-supplied code_verifier must reach the OAuth
    client's exchange_code call untouched."""
    profile = GoogleProfile(
        sub=f"g-api-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada Creator"
    )
    captured: dict = {}

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        captured["code_verifier"] = code_verifier
        return profile

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)

    response = client.post(
        "/api/v1/auth/google/callback",
        json={"code": "auth-code", "code_verifier": "pkce-verifier-mobile"},
    )
    assert response.status_code == 200
    assert captured["code_verifier"] == "pkce-verifier-mobile"


def test_google_unlink_requires_password(client, monkeypatch):
    profile = GoogleProfile(
        sub=f"g-api-{uuid.uuid4().hex[:8]}", email=_unique_email(), email_verified=True, name="Ada"
    )

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        return profile

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)
    login = client.post("/api/v1/auth/google/callback", json={"code": "auth-code"})
    tokens = login.json()["data"]

    response = client.post(
        "/api/v1/auth/google/unlink", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert response.status_code == 422


def test_forgot_and_reset_password(client, _capture_otp_codes):
    tokens, email, _ = _register_full_via_api(client, _capture_otp_codes, password="oldpassword123")

    # Registration already sent (and cooled down) an OTP to this same
    # email; clear that cooldown key so this test's own forgot_password
    # call isn't rejected by the real 60s cooldown it would otherwise hit.
    sync_redis.Redis.from_url(get_settings().redis_url).delete(f"otp:cooldown:email:{email}")

    forgot = client.post("/api/v1/auth/password/forgot", json={"identifier": email})
    assert forgot.status_code == 200
    code = _capture_otp_codes["email"][email]

    reset = client.post(
        "/api/v1/auth/password/reset",
        json={"identifier": email, "code": code, "new_password": "newpassword456"},
    )
    assert reset.status_code == 200

    # Old refresh token was revoked by the reset.
    old_refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert old_refresh.status_code == 401

    new_login = client.post("/api/v1/auth/login", json={"identifier": email, "password": "newpassword456"})
    assert new_login.status_code == 200


def test_change_password_keeps_current_session_revokes_others(client, _capture_otp_codes):
    tokens, email, _ = _register_full_via_api(client, _capture_otp_codes, password="oldpassword123")
    other_session = client.post(
        "/api/v1/auth/login", json={"identifier": email, "password": "oldpassword123"}
    ).json()["data"]

    change = client.post(
        "/api/v1/auth/password/change",
        json={"current_password": "oldpassword123", "new_password": "newpassword456"},
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert change.status_code == 200

    still_works = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert still_works.status_code == 200

    other_revoked = client.post("/api/v1/auth/refresh", json={"refresh_token": other_session["refresh_token"]})
    assert other_revoked.status_code == 401


def test_change_email_flow(client, _capture_otp_codes):
    tokens, old_email, _ = _register_full_via_api(client, _capture_otp_codes)
    new_email = _unique_email()

    start = client.post(
        "/api/v1/auth/email/change/start",
        json={"new_email": new_email},
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert start.status_code == 200
    code = _capture_otp_codes["email"][new_email]

    verify = client.post(
        "/api/v1/auth/email/change/verify",
        json={"code": code},
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert verify.status_code == 200

    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.json()["data"]["email"] == new_email


def test_sessions_list_and_revoke_all(client, _capture_otp_codes):
    tokens, email, _ = _register_full_via_api(client, _capture_otp_codes)
    client.post("/api/v1/auth/login", json={"identifier": email, "password": "correcthorse123"})

    sessions = client.get("/api/v1/auth/sessions", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert sessions.status_code == 200
    assert len(sessions.json()["data"]) == 2
    assert any(s["is_current"] for s in sessions.json()["data"])

    revoke_all = client.post(
        "/api/v1/auth/sessions/revoke-all", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert revoke_all.status_code == 200

    refresh_after = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh_after.status_code == 401


def test_login_history_redacts_ip(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)

    history = client.get(
        "/api/v1/auth/login-history", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert history.status_code == 200
    entries = history.json()["data"]
    assert len(entries) == 1
    assert "ip_address" not in entries[0]
    assert entries[0]["login_method"] == "EMAIL_PASSWORD"


# ----------------------------------------------------------------------
# Profile Management (name + avatar) — the avatar tests hit the real
# MinIO container (already proven reachable at auth-service boot), same
# "real infra, faked only at the true external boundary" tiering as the
# rest of this file; Google's own network is what's faked, not MinIO.
# ----------------------------------------------------------------------


def _png_bytes(size=(120, 120), color=(10, 20, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color=color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_update_profile_name_via_api(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    response = client.patch("/api/v1/auth/me", json={"name": "  Renamed Creator  "}, headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["name"] == "Renamed Creator"

    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["data"]["name"] == "Renamed Creator"


def test_update_profile_name_requires_authentication(client):
    response = client.patch("/api/v1/auth/me", json={"name": "Someone"})
    assert response.status_code == 401


def test_update_profile_name_rejects_empty(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    response = client.patch("/api/v1/auth/me", json={"name": "   "}, headers=headers)

    assert response.status_code == 422


def test_upload_avatar_via_api(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    response = client.post(
        "/api/v1/auth/me/avatar",
        headers=headers,
        files={"file": ("avatar.png", _png_bytes(), "image/png")},
    )

    assert response.status_code == 200
    avatar_url = response.json()["data"]["avatar_url"]
    assert avatar_url is not None
    assert avatar_url.endswith(".webp")

    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["data"]["avatar_url"] == avatar_url


def test_upload_avatar_requires_authentication(client):
    response = client.post("/api/v1/auth/me/avatar", files={"file": ("a.png", _png_bytes(), "image/png")})
    assert response.status_code == 401


def test_upload_avatar_rejects_non_image_file(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    response = client.post(
        "/api/v1/auth/me/avatar",
        headers=headers,
        files={"file": ("not-an-image.txt", b"just some text", "text/plain")},
    )

    assert response.status_code == 422


def test_upload_avatar_replaces_previous_url(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    first = client.post(
        "/api/v1/auth/me/avatar", headers=headers, files={"file": ("a.png", _png_bytes(color=(1, 2, 3)), "image/png")}
    )
    second = client.post(
        "/api/v1/auth/me/avatar", headers=headers, files={"file": ("b.png", _png_bytes(color=(4, 5, 6)), "image/png")}
    )

    assert first.json()["data"]["avatar_url"] != second.json()["data"]["avatar_url"]


def test_delete_avatar_via_api(client, _capture_otp_codes):
    tokens, _, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    client.post("/api/v1/auth/me/avatar", headers=headers, files={"file": ("a.png", _png_bytes(), "image/png")})

    response = client.delete("/api/v1/auth/me/avatar", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["avatar_url"] is None
    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["data"]["avatar_url"] is None


def test_delete_avatar_requires_authentication(client):
    response = client.delete("/api/v1/auth/me/avatar")
    assert response.status_code == 401


def test_google_login_syncs_avatar_via_api(client, monkeypatch):
    """Google's own network is faked (no real IdP in this environment);
    MinIO storage/processing is real, so this proves the whole
    download-validate-store pipeline end to end, not just the DB write.
    """
    profile = GoogleProfile(
        sub=f"g-api-avatar-{uuid.uuid4().hex[:8]}",
        email=_unique_email(),
        email_verified=True,
        name="Ada Creator",
        picture="https://lh3.googleusercontent.com/a/fake-photo.jpg",
    )

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        return profile

    async def fake_fetch_google_picture(self, url):
        assert url == profile.picture
        return _png_bytes()

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)
    monkeypatch.setattr(AvatarService, "fetch_google_picture", fake_fetch_google_picture)

    response = client.post("/api/v1/auth/google/callback", json={"code": "auth-code"})
    assert response.status_code == 200
    tokens = response.json()["data"]

    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    body = me.json()["data"]
    assert body["avatar_url"] is not None
    assert body["avatar_url"].endswith(".webp")


def test_google_login_avatar_failure_does_not_block_login(client, monkeypatch):
    profile = GoogleProfile(
        sub=f"g-api-avatarfail-{uuid.uuid4().hex[:8]}",
        email=_unique_email(),
        email_verified=True,
        name="Ada Creator",
        picture="https://lh3.googleusercontent.com/a/unreachable.jpg",
    )

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        return profile

    async def fake_fetch_google_picture(self, url):
        raise RuntimeError("simulated network failure")

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)
    monkeypatch.setattr(AvatarService, "fetch_google_picture", fake_fetch_google_picture)

    response = client.post("/api/v1/auth/google/callback", json={"code": "auth-code"})

    assert response.status_code == 200
    tokens = response.json()["data"]
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.json()["data"]["avatar_url"] is None


def test_uploaded_avatar_survives_a_later_google_login_via_email_account(client, _capture_otp_codes, monkeypatch):
    """A creator who registered by email/password, uploaded their own
    avatar, then links/logs in with Google (same email) must keep their
    own picture — Google must never silently overwrite it."""
    tokens, email, _ = _register_full_via_api(client, _capture_otp_codes)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    upload = client.post(
        "/api/v1/auth/me/avatar", headers=headers, files={"file": ("a.png", _png_bytes(), "image/png")}
    )
    uploaded_url = upload.json()["data"]["avatar_url"]

    profile = GoogleProfile(
        sub=f"g-api-{uuid.uuid4().hex[:8]}", email=email, email_verified=True,
        name="Ada", picture="https://lh3.googleusercontent.com/a/should-be-ignored.jpg",
    )

    async def fake_exchange_code(self, *, code, redirect_uri=None, code_verifier=None):
        return profile

    fetch_calls = []

    async def fake_fetch_google_picture(self, url):
        fetch_calls.append(url)
        return _png_bytes()

    monkeypatch.setattr(GoogleOAuthClient, "exchange_code", fake_exchange_code)
    monkeypatch.setattr(AvatarService, "fetch_google_picture", fake_fetch_google_picture)

    client.post("/api/v1/auth/google/callback", json={"code": "auth-code"})

    assert fetch_calls == []  # never even attempted — avatar_source was UPLOADED
    me = client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["data"]["avatar_url"] == uploaded_url
