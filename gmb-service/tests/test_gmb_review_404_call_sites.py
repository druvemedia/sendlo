"""Structural guard: no review GET / updateReply path can fall back to the
untyped `GoogleResourceNotFoundError` (which would re-enter the old
PUBLISH_FAILED -> regenerate-AI retry loop).

Static (AST) on purpose — same posture as `test_gmb_reply_publishing_boundary.py`:
behaviour tests prove today's call sites; this proves NEW ones cannot silently
skip the typed handling. Synchronous and in its own file for the same
`pytestmark` reason documented there. No message-string matching anywhere.
"""

import ast
import pathlib

_APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"
_SERVICE = _APP_DIR / "services" / "gmb_reply_generation_service.py"
_CLIENT = _APP_DIR / "services" / "google_client.py"

_RAW_CLIENT_CALLS = {"get_review", "update_review_reply"}
_SERVICE_HELPERS = {"_fetch_google_review_with_retry", "_publish_to_google"}
# Handlers that would swallow a review 404 if listed BEFORE the typed one.
_BROADER_THAN_TYPED = {"GoogleResourceNotFoundError", "ExternalServiceException", "Exception", "BaseException"}


def _parse(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _attach_parents(tree: ast.AST) -> None:
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            child._parent = parent  # type: ignore[attr-defined]


def _called_attr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _handler_names(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"BaseException"}  # bare `except:`
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {n.id for n in nodes if isinstance(n, ast.Name)}


def _enclosing_function(node: ast.AST) -> str | None:
    while node is not None:
        node = getattr(node, "_parent", None)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            return node.name
    return None


def test_raw_review_client_calls_only_happen_inside_the_two_service_helpers():
    """Any other code that called `get_review`/`update_review_reply` directly would
    bypass the audited handling below."""
    offenders = []
    for path in _APP_DIR.rglob("*.py"):
        tree = _parse(path)
        _attach_parents(tree)
        for node in ast.walk(tree):
            if _called_attr(node) in _RAW_CLIENT_CALLS:
                offenders.append((path.relative_to(_APP_DIR).as_posix(), _enclosing_function(node)))
    assert sorted(offenders) == sorted(
        [("services/gmb_reply_generation_service.py", "_fetch_google_review_with_retry")] * 2
        + [("services/gmb_reply_generation_service.py", "_publish_to_google")] * 2
    )


def test_every_service_helper_call_sits_in_a_try_that_handles_the_typed_404_before_any_broader_handler():
    tree = _parse(_SERVICE)
    _attach_parents(tree)
    checked = 0
    for node in ast.walk(tree):
        if _called_attr(node) not in _SERVICE_HELPERS or _enclosing_function(node) in _SERVICE_HELPERS:
            continue
        # walk up to the Try whose BODY (not handler/finally) contains this call
        child, parent = node, getattr(node, "_parent", None)
        try_node = None
        while parent is not None:
            if isinstance(parent, ast.Try) and any(child is s or child in ast.walk(s) for s in parent.body):
                try_node = parent
                break
            child, parent = parent, getattr(parent, "_parent", None)
        assert try_node is not None, f"{_called_attr(node)} called outside a try at line {node.lineno}"

        order = [_handler_names(h) for h in try_node.handlers]
        typed_at = next((i for i, names in enumerate(order) if "GoogleReviewNotFoundError" in names), None)
        assert typed_at is not None, f"no typed review-404 handler for the call at line {node.lineno}"
        for earlier in order[:typed_at]:
            assert not (earlier & _BROADER_THAN_TYPED), f"line {node.lineno}: a broader handler precedes the typed one"
        checked += 1
    # publish(): GET; _reconcile_unknown_outcome(): GET; _automated_publish(): GET;
    # _recover_reply_write_404(): GET; _write_approved_reply(): the ONE shared write (used by both flows).
    assert checked == 5


def test_only_the_two_review_operations_pass_a_review_typed_not_found_error_to_the_client():
    tree = _parse(_CLIENT)
    _attach_parents(tree)
    typed_by_method: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                # Concrete classes only: `_request` merely forwards its own parameter.
                if kw.arg == "not_found_error" and isinstance(kw.value, ast.Name) and kw.value.id.startswith("Google"):
                    typed_by_method[_enclosing_function(node)] = kw.value.id
    assert typed_by_method == {
        "get_review": "GoogleReviewReadNotFoundError",
        "update_review_reply": "GoogleReviewReplyNotFoundError",
    }


def test_review_resource_urls_are_only_built_by_the_two_typed_client_methods():
    """`{review_resource}` appears in an f-string only inside `get_review` /
    `update_review_reply` — so no third review GET/PUT helper can exist unnoticed."""
    tree = _parse(_CLIENT)
    _attach_parents(tree)
    builders = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            names = {n.id for v in node.values if isinstance(v, ast.FormattedValue) for n in ast.walk(v) if isinstance(n, ast.Name)}
            if "review_resource" in names:
                builders.add(_enclosing_function(node))
    assert builders == {"get_review", "update_review_reply"}
