"""Every sign-in endpoint that takes a phone number accepts Indian mobile
numbers (+91) only, and accounts that already have another number keep their
data and a way in. Which numbers count is covered in shared-lib's
`test_phone_validator.py`.
"""

import uuid

import pytest

from tests.test_account_deletion_api import enabled  # noqa: F401 - fixture
from tests.test_auth_api import _login_via_api, _register_full_via_api, _unique_phone
from tests.test_otp_only_auth import (  # noqa: F401 - fixtures
    A, _age_session, _bearer, _legacy_user, _recover, _sql, _wait_for, captured, client, redis_sync,
)

FOREIGN_OR_LANDLINE = ["+14155552671", "+447911123456", "+912223456789", "08023456789"]
INVALID = ["987654321", "98765432101", "98765ABCDE"]


def _recovery_token(client, captured, email: str) -> str:
    client.post(f"{A}/recovery/request", json={"email": email})
    code = _wait_for(captured["email"], email)
    return client.post(f"{A}/recovery/verify", json={"email": email, "code": code}).json()["data"]["recovery_token"]


def _unique_foreign_phone() -> str:
    return f"+1415555{uuid.uuid4().int % 10**4:04d}"


@pytest.mark.parametrize("number", FOREIGN_OR_LANDLINE + INVALID)
def test_every_endpoint_refuses_the_number_and_sends_nothing(client, captured, number):
    tokens, email, _ = _register_full_via_api(client, captured)
    recovery_token = _recovery_token(client, captured, email)
    captured["phone"].clear()

    responses = {
        "registration": client.post(f"{A}/register/start", json={"name": "Asha", "phone": number}),
        "sign-in request": client.post(f"{A}/login/otp/request", json={"phone": number}),
        "sign-in verify": client.post(f"{A}/login/otp/verify", json={"phone": number, "code": "123456"}),
        "recovery": client.post(
            f"{A}/recovery/phone/request", json={"recovery_token": recovery_token, "phone": number}
        ),
        "number change": client.post(f"{A}/phone/change/start", json={"new_phone": number}, headers=_bearer(tokens)),
    }

    message = "Invalid phone number" if number in INVALID else "Only Indian mobile numbers (+91) are supported"
    for name, response in responses.items():
        assert response.status_code == 422, name
        # The envelope clients already handle for a bad number.
        assert response.json()["message"] == "Validation failed", name
        assert response.json()["errors"] == [{"field": "phone", "message": message}], name
    assert captured["phone"] == {}


def test_an_indian_number_still_works_in_every_flow(client, captured):
    tokens, email, phone = _register_full_via_api(client, captured)
    assert _login_via_api(client, captured, phone).status_code == 200
    started = client.post(
        f"{A}/phone/change/start", json={"new_phone": _unique_phone().removeprefix("+91")}, headers=_bearer(tokens)
    )
    assert started.status_code == 200


# ------------------------------------------------------------------
# Accounts from before the rule
# ------------------------------------------------------------------
def test_a_foreign_number_account_keeps_its_data_and_recovers_by_email(client, captured):
    foreign = _unique_foreign_phone()
    email = _legacy_user(phone=foreign, phone_verified=True)
    user_id = _sql("SELECT id FROM auth.users WHERE email = :e", e=email)

    refused = client.post(f"{A}/login/otp/request", json={"phone": foreign})
    assert refused.status_code == 422
    assert _sql("SELECT phone FROM auth.users WHERE id = :i AND phone_verified_at IS NOT NULL", i=user_id) == foreign

    phone = _unique_phone()
    assert _recover(client, captured, email, phone).status_code == 200
    assert _sql("SELECT id FROM auth.users WHERE phone = :p", p=phone) == user_id


def test_a_signed_in_foreign_number_account_can_switch_to_an_indian_number(client, captured):
    tokens, email, _ = _register_full_via_api(client, captured)
    foreign = _unique_foreign_phone()
    _sql("UPDATE auth.users SET phone = :p WHERE email = :e", p=foreign, e=email)
    assert client.get(f"{A}/me", headers=_bearer(tokens)).json()["data"]["phone"] == foreign

    # The confirmation code still goes to the number on the account.
    _age_session(tokens)
    client.post(f"{A}/step-up/request", headers=_bearer(tokens))
    code, phone = _wait_for(captured["phone"], foreign), _unique_phone()
    body = {"new_phone": phone, "otp_code": code}
    assert client.post(f"{A}/phone/change/start", json=body, headers=_bearer(tokens)).status_code == 200
    body = {"code": _wait_for(captured["phone"], phone)}
    assert client.post(f"{A}/phone/change/verify", json=body, headers=_bearer(tokens)).status_code == 200
    assert _sql("SELECT phone FROM auth.users WHERE email = :e", e=email) == phone


def test_a_foreign_number_account_can_still_be_deleted_by_its_owner(client, captured, enabled):  # noqa: F811
    foreign = _unique_foreign_phone()
    _legacy_user(phone=foreign, phone_verified=True)
    requested = client.post(f"{A}/public/deletion-request/otp", json={"identifier": foreign})
    assert requested.status_code == 202
    assert _wait_for(captured["phone"], foreign)
