"""Renders a `NotificationTemplateVersion.content` blob (channel=IN_APP
shape: `{title, body, icon, action_url}`, plan §11) into the fields
`InAppNotification` stores. `title`/`body`/`action_url` go through
variable substitution (`TemplateRenderer`, same primitive `email_renderer`
uses); `icon` is a fixed identifier (e.g. `"warning"`), not user-facing
text assembled from a template — no substitution, no escaping.

Unlike email, there's no HTML to escape into — `InAppNotification.title`/
`body` are plain text fields the frontend renders itself, so no
`html.escape` step is needed here.
"""

from app.core.config import get_settings
from app.core.notification_links import safe_action_url
from sendlo_shared.templates import TemplateRenderer

_renderer = TemplateRenderer()


def render_in_app(*, content: dict, variables: dict) -> tuple[str, str, str | None, str | None]:
    """Returns `(title, body, icon_url, action_url)`."""
    title = _renderer.render(content["title"], variables)
    body = _renderer.render(content["body"], variables)
    icon = content.get("icon")
    raw_action_url = _renderer.render(content["action_url"], variables) if content.get("action_url") else None
    # Unified Notifications Phase 0: only a safe relative path (or the app origin, reduced to its path) is kept.
    action_url = safe_action_url(raw_action_url, app_origin=get_settings().frontend_base_url)
    return title, body, icon, action_url
