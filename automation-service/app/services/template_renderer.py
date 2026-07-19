"""Renders an automation's `message_template` by substituting
`{{placeholder}}` tokens. Deliberately dumb: plain string replacement, no
Jinja2/templating engine, no code execution — the whole surface area a
malicious or careless template could exploit is these four fixed tokens.
"""


class TemplateRenderer:
    """Supports `{{username}}`, `{{comment}}`, `{{keyword}}`, `{{link}}`."""

    def render(
        self,
        template: str,
        *,
        username: str | None,
        comment: str,
        keyword: str,
        link: str | None,
    ) -> str:
        return (
            template.replace("{{username}}", username or "")
            .replace("{{comment}}", comment)
            .replace("{{keyword}}", keyword)
            .replace("{{link}}", link or "")
        )
