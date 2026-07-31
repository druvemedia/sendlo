"""Renders `{{placeholder}}` tokens in a template string. Deliberately
dumb: plain regex substitution, no Jinja2/templating engine, no code
execution — the whole surface area a malicious or careless template could
exploit is whatever tokens the caller chooses to supply.

Shared between automation-service (renders a legacy automation's
`message_template` directly) and instagram-service (renders a workflow
step's message using variables merged from both services — see
`VariableResolver`, added when the workflow engine itself is built).
Neither service duplicates this substitution logic.
"""

import re
from collections.abc import Mapping
from typing import Any

_TOKEN_PATTERN = re.compile(r"\{\{(\w+)\}\}")


class TemplateRenderer:
    def render(self, template: str, variables: Mapping[str, Any]) -> str:
        """Replaces every `{{key}}` found in `variables` (`None` renders as
        an empty string, everything else via `str()` — callers don't need
        to pre-stringify numbers, dates, UUIDs, booleans, etc). A token with
        no matching key is left untouched rather than raising — the caller
        (e.g. `MessageTemplateService`'s create/update-time validation) is
        responsible for ensuring every token a template uses is one it
        actually knows how to fill in.
        """

        def _substitute(match: re.Match) -> str:
            key = match.group(1)
            if key not in variables:
                return match.group(0)
            value = variables[key]
            return "" if value is None else str(value)

        return _TOKEN_PATTERN.sub(_substitute, template)
