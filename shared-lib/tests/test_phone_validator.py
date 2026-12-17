"""Unit tests for `normalize_phone`: Indian mobile numbers (+91) only."""

import pytest

from sendlo_shared.exceptions import ValidationException
from sendlo_shared.validators import normalize_phone, normalize_phone_any_country


def test_normalizes_domestic_indian_number_to_e164():
    assert normalize_phone("9876543210") == "+919876543210"


def test_normalizes_number_with_country_code_and_formatting():
    assert normalize_phone("+91 98765-43210") == "+919876543210"


@pytest.mark.parametrize("raw", ["09876543210", "919876543210", "00919876543210", "(98765) 43210", " 98765 43210 "])
def test_normalizes_the_other_ways_people_write_it(raw):
    assert normalize_phone(raw) == "+919876543210"


@pytest.mark.parametrize("first_digit", "6789")
def test_accepts_every_mobile_series(first_digit):
    assert normalize_phone(f"{first_digit}000000000") == f"+91{first_digit}000000000"


@pytest.mark.parametrize(
    "raw",
    [
        "+14155552671",  # US
        "+447911123456",  # UK
        "+971501234567",  # UAE
        "+912223456789",  # Mumbai landline
        "08023456789",  # Bengaluru landline: starts with 8 after the 0
        "5876543210",
    ],
)
def test_rejects_other_countries_and_landlines(raw):
    with pytest.raises(ValidationException) as excinfo:
        normalize_phone(raw)
    assert excinfo.value.status_code == 422
    assert excinfo.value.errors == [
        {"field": "phone", "message": "Only Indian mobile numbers (+91) are supported"}
    ]


@pytest.mark.parametrize(
    "raw", ["", "   ", "987654321", "98765432101", "+9198765432101", "98765ABCDE", "9876543210 ext 5", "tel:9876543210"]
)
def test_rejects_anything_that_is_not_ten_digits(raw):
    with pytest.raises(ValidationException) as excinfo:
        normalize_phone(raw)
    assert excinfo.value.errors[0]["field"] == "phone"


def test_existing_foreign_numbers_can_still_be_looked_up():
    assert normalize_phone_any_country("+1 415-555-2671") == "+14155552671"


def test_rejects_unparseable_input():
    with pytest.raises(ValidationException):
        normalize_phone("not-a-phone-number")


def test_rejects_too_short_number():
    with pytest.raises(ValidationException):
        normalize_phone("123")
