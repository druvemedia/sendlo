"""`render_push` — variable substitution for title/body/deep_link;
image_url is a static asset URL, never templated (plan §11, Gate 5)."""

from app.services.push_renderer import render_push

_CONTENT = {
    "title": "Hi {{name}}", "body": "{{msg}}", "deep_link": "sendlo://x/{{id}}", "image_url": "https://cdn/x.png",
}


def test_render_push_substitutes_variables():
    title, body, deep_link, image_url = render_push(
        content=_CONTENT, variables={"name": "Ada", "msg": "hello", "id": "42"}
    )
    assert title == "Hi Ada"
    assert body == "hello"
    assert deep_link == "sendlo://x/42"
    assert image_url == "https://cdn/x.png"


def test_render_push_missing_deep_link_is_none():
    content = {"title": "t", "body": "b"}
    _, _, deep_link, image_url = render_push(content=content, variables={})
    assert deep_link is None
    assert image_url is None


def test_render_push_missing_variable_leaves_token_untouched():
    title, *_ = render_push(content={"title": "Hi {{missing}}", "body": "b"}, variables={})
    assert title == "Hi {{missing}}"


import pytest  # noqa: E402


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("/usage", "sendlo://usage"),
        ("sendlo://instagram/automations", "sendlo://instagram/automations"),
        ("https://evil.example/x", None),
        ("otherapp://steal", None),
        ("sendlo://../x", None),
        ("sendlo:///evil", None),
        ("javascript:alert(1)", None),
    ],
)
def test_render_push_only_sends_safe_app_deep_links(raw, expected):
    """Unified Notifications Phase 0: the push payload only ever carries `sendlo://<safe path>`."""
    *_, deep_link, _image = render_push(content={"title": "t", "body": "b", "deep_link": raw}, variables={})
    assert deep_link == expected
