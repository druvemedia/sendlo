"""Pure unit tests for `TemplateRenderer` — plain string substitution, no DB/Redis."""

from app.services.template_renderer import TemplateRenderer


def test_renders_all_placeholders():
    renderer = TemplateRenderer()
    result = renderer.render(
        "Hi {{username}}! Thanks for commenting {{keyword}} on: {{comment}}. Here: {{link}}",
        username="alice",
        comment="give me the guide",
        keyword="guide",
        link="https://sendlo.app/x",
    )
    assert result == "Hi alice! Thanks for commenting guide on: give me the guide. Here: https://sendlo.app/x"


def test_missing_username_renders_empty_string():
    renderer = TemplateRenderer()
    result = renderer.render("Hi {{username}}!", username=None, comment="c", keyword="k", link=None)
    assert result == "Hi !"


def test_missing_link_renders_empty_string():
    renderer = TemplateRenderer()
    result = renderer.render("Link: {{link}}", username="a", comment="c", keyword="k", link=None)
    assert result == "Link: "


def test_template_without_placeholders_is_unchanged():
    renderer = TemplateRenderer()
    result = renderer.render("Just a plain message", username="a", comment="c", keyword="k", link="l")
    assert result == "Just a plain message"


def test_does_not_execute_code_in_template():
    """No Jinja, no code execution — a template containing Python/Jinja-like
    syntax must pass through completely literally.
    """
    renderer = TemplateRenderer()
    dangerous = "{{ __import__('os').system('echo pwned') }} and {%raw%}"
    result = renderer.render(dangerous, username="a", comment="c", keyword="k", link="l")
    assert result == dangerous
