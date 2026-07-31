"""`WORKFLOW_SUPPORTED_VARIABLES` is the single source of truth shared
between automation-service's migration script and instagram-service's
`VariableResolver` — see `sendlo_shared/templates/variables.py`.
"""

from sendlo_shared.templates import WORKFLOW_SUPPORTED_VARIABLES


def test_is_exactly_the_legacy_parity_set():
    assert WORKFLOW_SUPPORTED_VARIABLES == {"username", "keyword", "comment", "link"}


def test_does_not_include_instagram_owned_variables():
    assert "creator_name" not in WORKFLOW_SUPPORTED_VARIABLES
    assert "media_caption" not in WORKFLOW_SUPPORTED_VARIABLES
