"""The one growth-percentage formula used everywhere in this service —
approved plan, Phase 5. Centralized so no endpoint/worker ever reinvents a
slightly different (and subtly wrong) version.
"""


def growth_pct(current: float, previous: float | None) -> float | None:
    """Percentage change from `previous` to `current`.

    Returns `None` — never `0` and never `inf` — when `previous` is `None`
    or `0`: there is no meaningful percentage change from nothing, and a
    caller/UI should render "New" or "—", not a fabricated number.

    Divides by `abs(previous)` rather than `previous` so a sign-flip case
    (e.g. MRR swinging from a negative adjustment back to positive) still
    produces a numerically sane, correctly-signed percentage instead of an
    inverted one.
    """
    if previous is None or previous == 0:
        return None
    return round((current - previous) / abs(previous) * 100, 2)
