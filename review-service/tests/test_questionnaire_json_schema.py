"""PH-1-FIX-A: `questionnaire_json_schema()` must be valid for OpenAI
strict structured outputs — every key in `properties` of every object
node must appear in that node's `required`, and `additionalProperties`
must be `False`. Production traffic returned HTTP 400
("... 'required' ... must ... include every key in properties. Missing
'max_length'") before this was fixed.
"""

import pytest

from app.services.ai.prompts import questionnaire_json_schema
from app.services.ai.router_generators import questionnaire_raw_from_result
from app.services.ai.questionnaire_input import (
    GeneratedOption,
    GeneratedQuestion,
    QuestionnaireGenerationResult,
)
from app.services.catalog_content import validate_and_normalize_questions


def _assert_strict(node, path="$"):
    """Recursively assert OpenAI-strict shape for every object node."""
    if not isinstance(node, dict):
        return
    t = node.get("type")
    if t == "object" or "properties" in node:
        props = node.get("properties", {})
        req = node.get("required", [])
        assert node.get("additionalProperties") is False, f"{path}: additionalProperties must be False"
        assert set(req) == set(props), (
            f"{path}: required {sorted(req)} != properties {sorted(props)} "
            f"(strict mode requires every property in required)"
        )
        for k, v in props.items():
            _assert_strict(v, f"{path}.{k}")
    if t == "array" and isinstance(node.get("items"), dict):
        _assert_strict(node["items"], f"{path}[]")


def test_questionnaire_schema_is_openai_strict_compatible():
    _assert_strict(questionnaire_json_schema())


def test_max_length_is_required_and_nullable():
    schema = questionnaire_json_schema()
    item = schema["properties"]["questions"]["items"]
    assert "max_length" in item["required"]
    assert item["properties"]["max_length"]["type"] == ["integer", "null"]
    # every declared property is in required
    assert set(item["required"]) == set(item["properties"])


def test_normalisation_unchanged_for_strict_shaped_output():
    """A payload shaped like strict mode now produces it — every question
    carries an explicit `max_length` (null for selects) — still normalises
    exactly as before."""
    result = QuestionnaireGenerationResult(
        questions=[
            GeneratedQuestion(
                kind="SINGLE_SELECT", prompt="How was the result?", required=True,
                max_length=None,
                options=[GeneratedOption(value="great", label="Great"),
                         GeneratedOption(value="ok", label="OK")],
            ),
            GeneratedQuestion(
                kind="TEXT", prompt="Anything else to add?", required=False,
                max_length=500, options=[],
            ),
            GeneratedQuestion(
                kind="TEXT", prompt="What stood out most?", required=False,
                max_length=None, options=[],
            ),
        ],
        provider="OPENAI", model="gpt-4o-mini",
    )
    raw = questionnaire_raw_from_result(result)
    # explicit null max_length is present on the select question
    assert raw[0]["max_length"] is None and raw[1]["max_length"] == 500

    normalized = validate_and_normalize_questions(raw, max_questions=6)
    assert [q["kind"].value for q in normalized] == ["SINGLE_SELECT", "TEXT", "TEXT"]
    assert normalized[0]["max_length"] is None      # select -> forced None
    assert normalized[1]["max_length"] == 500       # TEXT with limit preserved
    assert normalized[2]["max_length"] is None      # TEXT, no limit
    assert len(normalized[0]["options"]) == 2


@pytest.mark.parametrize("bad_max_length", [0, -1, 50001])
def test_out_of_range_text_max_length_still_rejected(bad_max_length):
    raw = [{"kind": "TEXT", "prompt": "q?", "required": False,
            "max_length": bad_max_length, "options": []}]
    with pytest.raises(Exception):
        validate_and_normalize_questions(raw, max_questions=6)
