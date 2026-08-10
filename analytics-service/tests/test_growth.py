"""Unit tests for the one growth-percentage formula used everywhere in this
service — the "don't calculate percentages incorrectly for zero/negative/
undefined previous values" requirement from the approved plan.
"""

from app.services.growth import growth_pct


def test_growth_pct_normal_increase():
    assert growth_pct(120, 100) == 20.0


def test_growth_pct_normal_decrease():
    assert growth_pct(80, 100) == -20.0


def test_growth_pct_previous_none_returns_none():
    assert growth_pct(50, None) is None


def test_growth_pct_previous_zero_returns_none_not_infinity():
    assert growth_pct(50, 0) is None


def test_growth_pct_current_zero_previous_nonzero():
    assert growth_pct(0, 50) == -100.0


def test_growth_pct_sign_flip_uses_absolute_denominator():
    # MRR swinging from -100 to +50: a naive (current-previous)/previous
    # would divide by a negative number and invert the sign. Using
    # abs(previous) keeps this a sane +150% (not -150%).
    assert growth_pct(50, -100) == 150.0


def test_growth_pct_no_change():
    assert growth_pct(100, 100) == 0.0
