"""The variable vocabulary the workflow engine's `VariableResolver` (in
instagram-service) can actually fill in today — defined once here so
automation-service's migration script and instagram-service's resolver can
never drift apart on what "supported" means. See instagram-service's
`app/services/variable_resolver.py` for what each one resolves to.

Deliberately narrow (parity with the legacy execution path, not a general
variable system): Instagram-owned variables (`creator_name`,
`media_caption`, ...) aren't in this set — they require data the workflow
engine doesn't have yet, and adding one here without also implementing it
in `VariableResolver` would silently break a migrated automation's messages.
"""

WORKFLOW_SUPPORTED_VARIABLES = frozenset({"username", "keyword", "comment", "link"})
