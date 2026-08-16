"""Dotted-leaf-path validation for `Plan.features`/`*_override` against the
DB-backed `payment.features` catalog — the payment-service-local
replacement for `sendlo_shared.feature_registry.find_unknown_feature_paths`,
which validated against a hardcoded frozenset. Same leaf-flattening logic
(deliberately duplicated, not imported, since the shared-lib version
operates on a module-level constant and has no parameter for an
externally-supplied key set); kept intentionally tiny so the duplication
is cheap to keep in sync if it ever needs to change.
"""


def _leaf_paths(features: dict, prefix: str = "") -> list[str]:
    paths: list[str] = []
    for key, value in features.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            paths.extend(_leaf_paths(value, prefix=f"{path}."))
        else:
            paths.append(path)
    return paths


def find_unknown_feature_paths(features: dict, *, known_keys: set[str]) -> list[str]:
    """Every leaf path in `features` (dotted, nested dicts flattened) not
    present in `known_keys` — empty if `features` is fully recognized.
    `known_keys` is expected to be `FeatureRepository.list_active_keys()` —
    a `DEPRECATED` feature key is treated as unknown here (rejected on new
    writes), even though it still resolves fine on read for a plan that
    already references it."""
    return [path for path in _leaf_paths(features) if path not in known_keys]
