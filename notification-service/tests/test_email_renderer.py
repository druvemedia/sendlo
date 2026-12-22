"""`render_email` — variable substitution then HTML-escaping (never the
other way around, so a variable value can never inject markup), block
palette coverage, unsupported-block-type rejection (plan §11/§14)."""

import pytest

from app.core.config import get_settings
from app.services.email_renderer import render_email
from sendlo_shared.exceptions import ValidationException

_CONTENT = {
    "subject": "Hi {{name}}",
    "blocks": [
        {"type": "heading", "text": "Hello {{name}}"},
        {"type": "text", "text": "Error: {{error}}"},
        {"type": "button", "label": "Go", "url": "{{url}}"},
        {"type": "divider"},
        {"type": "footer"},
    ],
}


def test_render_email_substitutes_variables():
    app_url = get_settings().frontend_base_url + "/billing"
    subject, html, text = render_email(content=_CONTENT, variables={"name": "Ada", "error": "boom", "url": app_url})
    assert subject == "Hi Ada"
    assert "Hello Ada" in html
    assert "Error: boom" in html
    assert f'href="{app_url}"' in html
    assert "Go" in html
    assert "HELLO ADA" in text  # plain-text headings are upper-cased for visual hierarchy, no HTML available
    assert app_url in text


def test_render_email_resolves_a_relative_button_url_against_the_app_origin():
    _, html, text = render_email(content=_CONTENT, variables={"name": "A", "error": "e", "url": "/instagram"})
    expected = get_settings().frontend_base_url.rstrip("/") + "/instagram"
    assert f'href="{expected}"' in html
    assert expected in text


@pytest.mark.parametrize("unsafe", ["https://example.com/x", "javascript:alert(1)", "http://app.sendlo.app.evil.example/"])
def test_render_email_renders_an_unsafe_button_as_plain_text(unsafe):
    """Unified Notifications Phase 0: a button only links to the app origin."""
    _, html, text = render_email(content=_CONTENT, variables={"name": "A", "error": "e", "url": unsafe})
    assert "href=" not in html
    assert "<p>Go</p>" in html
    assert unsafe not in text


def test_render_email_escapes_variable_values_not_the_template():
    """A malicious/adversarial variable value must never inject markup —
    the fixed template text around it is untouched."""
    subject, html, text = render_email(
        content={"subject": "s", "blocks": [{"type": "text", "text": "Error: {{error}}"}]},
        variables={"error": "<script>alert(1)</script>"},
    )
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    # Plain text body is never HTML-escaped — it's not embedded in markup.
    assert "<script>alert(1)</script>" in text


def test_render_email_missing_variable_leaves_token_untouched():
    subject, html, text = render_email(content={"subject": "Hi {{missing}}", "blocks": []}, variables={})
    assert subject == "Hi {{missing}}"


def test_render_email_unsupported_block_type_raises():
    content = {"subject": "s", "blocks": [{"type": "dynamic_table", "rows": []}]}
    with pytest.raises(ValidationException):
        render_email(content=content, variables={})


def test_render_email_empty_blocks_list():
    subject, html, text = render_email(content={"subject": "s", "blocks": []}, variables={})
    assert subject == "s"
    assert html == ""
    assert text == ""
