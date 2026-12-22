"""`render_in_app` — variable substitution for title/body/action_url; icon
is a fixed identifier, never templated (plan §11, Gate 3)."""

import pytest

from app.core.config import get_settings
from app.services.in_app_renderer import render_in_app

_CONTENT = {"title": "Hi {{name}}", "body": "{{msg}}", "icon": "warning", "action_url": "/reviews/{{id}}"}


def test_render_in_app_substitutes_variables():
    title, body, icon_url, action_url = render_in_app(
        content=_CONTENT, variables={"name": "Ada", "msg": "hello", "id": "42"}
    )
    assert title == "Hi Ada"
    assert body == "hello"
    assert icon_url == "warning"
    assert action_url == "/reviews/42"


def test_render_in_app_reduces_the_app_origin_to_a_relative_path():
    """Unified Notifications Phase 0: one `action_url` serves the website and the mobile app,
    so an absolute link on the app origin is stored as its path."""
    content = {**_CONTENT, "action_url": get_settings().frontend_base_url + "/instagram?tab=1"}
    *_, action_url = render_in_app(content=content, variables={"name": "a", "msg": "b"})
    assert action_url == "/instagram?tab=1"


@pytest.mark.parametrize(
    "unsafe",
    [
        "https://evil.example/phish",
        "javascript:alert(1)",
        "//evil.example/x",
        "/\\evil.example",
        "/../admin",
        "/%2e%2e/admin",
        "data:text/html,hi",
        "{{link}}",  # a variable that resolves to an external URL
    ],
)
def test_render_in_app_drops_unsafe_action_urls(unsafe):
    content = {**_CONTENT, "action_url": unsafe}
    *_, action_url = render_in_app(content=content, variables={"link": "https://evil.example"})
    assert action_url is None


def test_render_in_app_missing_action_url_is_none():
    content = {"title": "t", "body": "b", "icon": "info"}
    _, _, icon_url, action_url = render_in_app(content=content, variables={})
    assert icon_url == "info"
    assert action_url is None


def test_render_in_app_missing_variable_leaves_token_untouched():
    title, *_ = render_in_app(content={"title": "Hi {{missing}}", "body": "b"}, variables={})
    assert title == "Hi {{missing}}"
