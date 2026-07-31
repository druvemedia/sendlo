"""Pure unit tests for `VariableResolver` — no DB, plain dataclass-shaped
stand-ins for `WorkflowExecution`/`WorkflowExecutionStep`.
"""

from dataclasses import dataclass, field

from app.services.variable_resolver import SUPPORTED_VARIABLES, VariableResolver


@dataclass
class _FakeExecution:
    commenter_username: str | None
    matched_keyword: str
    comment_text: str | None


@dataclass
class _FakeStep:
    config: dict = field(default_factory=dict)


def test_resolves_username_keyword_comment_from_execution():
    resolver = VariableResolver()
    execution = _FakeExecution(commenter_username="alice", matched_keyword="guide", comment_text="send it")
    step = _FakeStep(config={})

    variables = resolver.resolve(execution, step)

    assert variables["username"] == "alice"
    assert variables["keyword"] == "guide"
    assert variables["comment"] == "send it"


def test_resolves_link_from_step_config_not_execution():
    resolver = VariableResolver()
    execution = _FakeExecution(commenter_username="alice", matched_keyword="guide", comment_text="send it")
    step = _FakeStep(config={"link": "https://sendlo.app/x"})

    variables = resolver.resolve(execution, step)

    assert variables["link"] == "https://sendlo.app/x"


def test_missing_username_resolves_to_none():
    resolver = VariableResolver()
    execution = _FakeExecution(commenter_username=None, matched_keyword="guide", comment_text="send it")
    step = _FakeStep(config={})

    variables = resolver.resolve(execution, step)

    assert variables["username"] is None


def test_supported_variables_is_exactly_the_legacy_set():
    assert SUPPORTED_VARIABLES == {"username", "keyword", "comment", "link"}
