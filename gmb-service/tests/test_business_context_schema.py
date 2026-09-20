"""Request-validation tests for `BusinessContextUpsertRequest` (no database).

The 255/16-character limits are the `gmb_business_context` column widths: they are enforced at request
validation so an oversized value is an ordinary 422 rather than a PostgreSQL error (HTTP 500). See
`test_business_context_repository.py` for the parity check against the real migrated table.
"""

import pytest
from pydantic import ValidationError

from app.models.business_context import (
    DEFAULT_LANGUAGE,
    LANGUAGE_MAX_LENGTH,
    SHORT_TEXT_MAX_LENGTH,
    GmbBusinessContext,
)
from app.schemas.business_context import BusinessContextUpsertRequest

SHORT_TEXT_FIELDS = ["business_name", "category", "brand_tone", "sign_off", "escalation_contact"]
SHORT_TEXT_LIST_FIELDS = ["forbidden_topics", "preferred_phrases"]
UNLIMITED_TEXT_FIELDS = ["description", "brand_instructions"]  # `Text` columns


def test_the_limits_are_the_documented_column_widths():
    assert SHORT_TEXT_MAX_LENGTH == 255
    assert LANGUAGE_MAX_LENGTH == 16
    assert DEFAULT_LANGUAGE == "en"


def test_the_orm_columns_use_exactly_those_widths():
    table = GmbBusinessContext.__table__
    for name in SHORT_TEXT_FIELDS:
        assert table.c[name].type.length == SHORT_TEXT_MAX_LENGTH, name
    for name in SHORT_TEXT_LIST_FIELDS:
        assert table.c[name].type.item_type.length == SHORT_TEXT_MAX_LENGTH, name
    assert table.c.language.type.length == LANGUAGE_MAX_LENGTH
    assert table.c.language.nullable is False  # NOT NULL stays: `null` is mapped to the default, never stored


@pytest.mark.parametrize("field", SHORT_TEXT_FIELDS)
def test_short_text_field_accepts_exactly_255_and_rejects_256(field):
    assert getattr(BusinessContextUpsertRequest(**{field: "x" * 255}), field) == "x" * 255
    with pytest.raises(ValidationError) as exc:
        BusinessContextUpsertRequest(**{field: "x" * 256})
    (error,) = exc.value.errors()
    assert error["loc"] == (field,)
    assert error["type"] == "string_too_long"


def test_language_accepts_exactly_16_and_rejects_17():
    assert BusinessContextUpsertRequest(language="x" * 16).language == "x" * 16
    with pytest.raises(ValidationError) as exc:
        BusinessContextUpsertRequest(language="x" * 17)
    (error,) = exc.value.errors()
    assert error["loc"] == ("language",)
    assert error["type"] == "string_too_long"


@pytest.mark.parametrize("field", SHORT_TEXT_LIST_FIELDS)
def test_every_list_element_is_validated_individually(field):
    ok = ["a", "x" * 255, "b"]
    assert getattr(BusinessContextUpsertRequest(**{field: ok}), field) == ok

    with pytest.raises(ValidationError) as exc:
        BusinessContextUpsertRequest(**{field: ["a", "b", "x" * 256, "c"]})
    (error,) = exc.value.errors()
    assert error["loc"] == (field, 2)  # the offending element, by index
    assert error["type"] == "string_too_long"

    with pytest.raises(ValidationError) as exc:
        BusinessContextUpsertRequest(**{field: ["x" * 256, "y" * 300]})
    assert [e["loc"] for e in exc.value.errors()] == [(field, 0), (field, 1)]  # each one is reported


@pytest.mark.parametrize("field", UNLIMITED_TEXT_FIELDS)
def test_text_columns_keep_no_limit(field):
    assert getattr(BusinessContextUpsertRequest(**{field: "x" * 100_000}), field) == "x" * 100_000


def test_length_is_counted_in_characters_not_bytes():
    # 255 multi-byte characters are 255 characters (Postgres `varchar(255)` counts characters too).
    assert BusinessContextUpsertRequest(business_name="é" * 255).business_name == "é" * 255
    assert BusinessContextUpsertRequest(business_name="😀" * 255).business_name == "😀" * 255
    with pytest.raises(ValidationError):
        BusinessContextUpsertRequest(business_name="😀" * 256)


def test_oversized_input_is_rejected_not_truncated_or_normalised():
    with pytest.raises(ValidationError):
        BusinessContextUpsertRequest(sign_off="  " + "x" * 254)  # 256 chars incl. spaces: nothing is stripped to fit


def test_null_and_omitted_keep_their_existing_semantics():
    # Omitted: not in `model_fields_set`, so `exclude_unset` leaves the stored value alone.
    empty = BusinessContextUpsertRequest()
    assert empty.model_fields_set == set()
    assert empty.model_dump(exclude_unset=True) == {}

    # Explicit null: accepted for EVERY field (including `language`), and still "set" so it reaches the write.
    every_field = SHORT_TEXT_FIELDS + SHORT_TEXT_LIST_FIELDS + UNLIMITED_TEXT_FIELDS + ["language"]
    body = BusinessContextUpsertRequest(**{name: None for name in every_field})
    assert body.model_fields_set == set(every_field)
    assert body.model_dump(exclude_unset=True) == {name: None for name in every_field}

    # Empty string / empty list are ordinary values.
    assert BusinessContextUpsertRequest(business_name="", forbidden_topics=[]).model_dump(exclude_unset=True) == {
        "business_name": "",
        "forbidden_topics": [],
    }


def test_existing_request_rules_are_unchanged():
    with pytest.raises(ValidationError) as exc:
        BusinessContextUpsertRequest(unknown_key="x")
    assert exc.value.errors()[0]["type"] == "extra_forbidden"
    with pytest.raises(ValidationError):
        BusinessContextUpsertRequest(forbidden_topics=["ok", None])  # a null ELEMENT is still invalid
    with pytest.raises(ValidationError):
        BusinessContextUpsertRequest(business_name=123)
