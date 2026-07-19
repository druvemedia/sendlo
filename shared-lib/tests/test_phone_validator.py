"""Unit tests for `normalize_phone`."""

import pytest

from sendlo_shared.exceptions import ValidationException
from sendlo_shared.validators import normalize_phone


def test_normalizes_domestic_indian_number_to_e164():
    assert normalize_phone("9876543210") == "+919876543210"


def test_normalizes_number_with_country_code_and_formatting():
    assert normalize_phone("+91 98765-43210") == "+919876543210"


def test_normalizes_us_number_with_explicit_country_code():
    assert normalize_phone("+14155552671") == "+14155552671"


def test_rejects_unparseable_input():
    with pytest.raises(ValidationException):
        normalize_phone("not-a-phone-number")


def test_rejects_too_short_number():
    with pytest.raises(ValidationException):
        normalize_phone("123")
