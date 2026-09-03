"""AI review generation — the anti-corruption boundary.

RC-1 ships only the port and the (unimplemented) factory. RC-4 adds a
concrete provider under `providers/` and wires it in `factory.py`.

The rule (RC-0 audit §3.7): provider-specific code — SDK imports, model
names, request/response shapes, keys — lives ONLY under
`app/services/ai/providers/`. Review sessions, questionnaire logic, API
handlers, database models, business context, and analytics depend on the
`ReviewGenerator` port and the plain dataclasses in `input.py`, never on a
provider type. Moving generation to the future shared AI service then
changes nothing outside this package.
"""

from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult
from app.services.ai.port import ReviewGenerator

__all__ = ["ReviewGenerationInput", "ReviewGenerationResult", "ReviewGenerator"]
