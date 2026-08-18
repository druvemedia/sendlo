"""Renders a `NotificationTemplateVersion.content` blob (channel=PUSH
shape: `{title, body, deep_link, image_url}`, plan §11) into the fields
push providers send. `title`/`body`/`deep_link` go through variable
substitution (`TemplateRenderer`, same primitive `email_renderer`/
`in_app_renderer` use); `image_url` is a static asset URL, not user-facing
text assembled from a template — no substitution, matching `in_app_
renderer.render_in_app`'s treatment of `icon`.
"""

from sendlo_shared.templates import TemplateRenderer

_renderer = TemplateRenderer()


def render_push(*, content: dict, variables: dict) -> tuple[str, str, str | None, str | None]:
    """Returns `(title, body, deep_link, image_url)`."""
    title = _renderer.render(content["title"], variables)
    body = _renderer.render(content["body"], variables)
    deep_link = _renderer.render(content["deep_link"], variables) if content.get("deep_link") else None
    image_url = content.get("image_url")
    return title, body, deep_link, image_url
