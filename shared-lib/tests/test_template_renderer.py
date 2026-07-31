"""Pure unit tests for `TemplateRenderer` — plain string substitution, no DB/Redis."""

from sendlo_shared.templates import TemplateRenderer


def test_renders_all_placeholders():
    renderer = TemplateRenderer()
    result = renderer.render(
        "Hi {{username}}! Thanks for commenting {{keyword}} on: {{comment}}. Here: {{link}}",
        {"username": "alice", "comment": "give me the guide", "keyword": "guide", "link": "https://sendlo.app/x"},
    )
    assert result == "Hi alice! Thanks for commenting guide on: give me the guide. Here: https://sendlo.app/x"


def test_none_value_renders_empty_string():
    renderer = TemplateRenderer()
    result = renderer.render("Hi {{username}}!", {"username": None})
    assert result == "Hi !"


def test_missing_key_leaves_token_untouched():
    renderer = TemplateRenderer()
    result = renderer.render("Hi {{username}}!", {})
    assert result == "Hi {{username}}!"


def test_template_without_placeholders_is_unchanged():
    renderer = TemplateRenderer()
    result = renderer.render("Just a plain message", {"username": "a"})
    assert result == "Just a plain message"


def test_does_not_execute_code_in_template():
    """No Jinja, no code execution — a template containing Python/Jinja-like
    syntax must pass through completely literally.
    """
    renderer = TemplateRenderer()
    dangerous = "{{ __import__('os').system('echo pwned') }} and {%raw%}"
    result = renderer.render(dangerous, {"username": "a"})
    assert result == dangerous


def test_non_string_values_are_stringified():
    """Mapping[str, Any] — callers shouldn't have to pre-convert numbers,
    booleans, or other non-string values.
    """
    renderer = TemplateRenderer()
    result = renderer.render(
        "Count: {{count}}, active: {{active}}", {"count": 3, "active": True}
    )
    assert result == "Count: 3, active: True"
