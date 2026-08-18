"""`render_in_app` — variable substitution for title/body/action_url; icon
is a fixed identifier, never templated (plan §11, Gate 3)."""

from app.services.in_app_renderer import render_in_app

_CONTENT = {"title": "Hi {{name}}", "body": "{{msg}}", "icon": "warning", "action_url": "https://x/{{id}}"}


def test_render_in_app_substitutes_variables():
    title, body, icon_url, action_url = render_in_app(
        content=_CONTENT, variables={"name": "Ada", "msg": "hello", "id": "42"}
    )
    assert title == "Hi Ada"
    assert body == "hello"
    assert icon_url == "warning"
    assert action_url == "https://x/42"


def test_render_in_app_missing_action_url_is_none():
    content = {"title": "t", "body": "b", "icon": "info"}
    _, _, icon_url, action_url = render_in_app(content=content, variables={})
    assert icon_url == "info"
    assert action_url is None


def test_render_in_app_missing_variable_leaves_token_untouched():
    title, *_ = render_in_app(content={"title": "Hi {{missing}}", "body": "b"}, variables={})
    assert title == "Hi {{missing}}"
