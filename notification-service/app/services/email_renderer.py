"""Renders a `NotificationTemplateVersion.content` blob (channel=EMAIL
shape: `{subject, preheader, blocks: [...]}`, plan §11) into a final
`(subject, html_body, text_body)` tuple.

Two-step rendering per string field: variable substitution via the shared
`TemplateRenderer` (dumb `{{key}}` regex, no code execution), THEN
HTML-escaping of the substituted result before embedding it in markup —
never the other way around, so a variable value can never inject markup of
its own (e.g. a workflow's `error_message`, which can contain arbitrary
user-authored text). Block content is always plain text, never raw HTML —
the fixed block-to-HTML mapping below is the entire markup surface a
template can ever produce.

Only the block types Gate 2's seed template (`workflow_failed`) actually
uses are implemented (heading/text/button/divider/footer) — the fuller
palette from plan §11 (Image, Logo, Spacer, Social links, OTP code, Plan
card, Invoice summary, Security warning, Feature list, Dynamic table) is
added incrementally as templates need them, not built speculatively ahead
of any template using it.
"""

from collections.abc import Callable
from html import escape

from app.core.config import get_settings
from app.core.notification_links import safe_email_url
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.templates import TemplateRenderer

_renderer = TemplateRenderer()


def _render_text(raw: str, variables: dict) -> str:
    return _renderer.render(raw, variables)


def _html_heading(block: dict, variables: dict) -> str:
    return f"<h2>{escape(_render_text(block['text'], variables))}</h2>"


def _html_text(block: dict, variables: dict) -> str:
    return f"<p>{escape(_render_text(block['text'], variables))}</p>"


def _button_url(block: dict, variables: dict) -> str | None:
    """Unified Notifications Phase 0: a button only links to the app origin (or an approved extra
    origin); anything else renders the label as plain text."""
    settings = get_settings()
    return safe_email_url(
        _render_text(block["url"], variables),
        app_origin=settings.frontend_base_url, extra_origins=settings.email_link_extra_origins,
    )


def _html_button(block: dict, variables: dict) -> str:
    safe_url = _button_url(block, variables)
    label = escape(_render_text(block["label"], variables))
    if safe_url is None:
        return f"<p>{label}</p>"
    url = escape(safe_url)
    return (
        f'<p><a href="{url}" '
        f'style="display:inline-block;padding:10px 20px;background:#111;color:#fff;'
        f'text-decoration:none;border-radius:4px;">{label}</a></p>'
    )


def _html_divider(block: dict, variables: dict) -> str:
    return "<hr/>"


def _html_footer(block: dict, variables: dict) -> str:
    return '<p style="color:#888;font-size:12px;">Sendlo</p>'


_HTML_BLOCK_RENDERERS: dict[str, Callable[[dict, dict], str]] = {
    "heading": _html_heading,
    "text": _html_text,
    "button": _html_button,
    "divider": _html_divider,
    "footer": _html_footer,
}


def _text_heading(block: dict, variables: dict) -> str:
    return _render_text(block["text"], variables).upper()


def _text_text(block: dict, variables: dict) -> str:
    return _render_text(block["text"], variables)


def _text_button(block: dict, variables: dict) -> str:
    label = _render_text(block["label"], variables)
    url = _button_url(block, variables)
    return label if url is None else f"{label}: {url}"


def _text_divider(block: dict, variables: dict) -> str:
    return "---"


def _text_footer(block: dict, variables: dict) -> str:
    return "Sendlo"


_TEXT_BLOCK_RENDERERS: dict[str, Callable[[dict, dict], str]] = {
    "heading": _text_heading,
    "text": _text_text,
    "button": _text_button,
    "divider": _text_divider,
    "footer": _text_footer,
}


def render_email(*, content: dict, variables: dict) -> tuple[str, str, str]:
    """Returns `(subject, html_body, text_body)`. Raises `ValidationException`
    if `content` references a block type this renderer doesn't (yet)
    support — fails loudly at render time rather than silently dropping a
    block, since that's a template-authoring error, not a runtime
    condition to degrade gracefully from."""
    subject = _render_text(content["subject"], variables)

    html_parts = []
    text_parts = []
    for block in content.get("blocks", []):
        block_type = block.get("type")
        html_fn = _HTML_BLOCK_RENDERERS.get(block_type)
        text_fn = _TEXT_BLOCK_RENDERERS.get(block_type)
        if html_fn is None or text_fn is None:
            raise ValidationException(f"Unsupported email block type: {block_type!r}")
        html_parts.append(html_fn(block, variables))
        text_parts.append(text_fn(block, variables))

    html_body = "\n".join(html_parts)
    text_body = "\n\n".join(text_parts)
    return subject, html_body, text_body
