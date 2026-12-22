"""Stage 8 B: insolvency reporting and drawdown definitions (reporting only)."""
import pytest

from research_insolvency import insolvency_events, floored_drawdown, mathematical_drawdown


def test_solvent_curve_reports_no_events():
    ev = insolvency_events([10000.0, 9000.0, 11000.0])
    assert ev == {"first_nonpositive_index": None, "nonpositive_bars": 0,
                  "min_equity": 9000.0, "insolvent": False}


def test_first_nonpositive_bar_and_count():
    ev = insolvency_events([10000.0, 4000.0, 0.0, -500.0, 300.0, -10.0])
    assert ev["first_nonpositive_index"] == 2
    assert ev["nonpositive_bars"] == 3
    assert ev["min_equity"] == -500.0
    assert ev["insolvent"] is True


def test_empty_curve():
    ev = insolvency_events([])
    assert ev["insolvent"] is False and ev["min_equity"] is None


def test_mathematical_drawdown_exceeds_100_after_negative_equity():
    # peak 10000, trough -2098.10 -> drawdown 12098.10 = 120.981% of peak
    m = mathematical_drawdown([10000.0, 5000.0, -2098.10])
    assert m["max_drawdown_pct"] == pytest.approx(120.981, rel=1e-6)
    assert m["max_drawdown_usd"] == pytest.approx(12098.10)


def test_floored_drawdown_is_bounded_at_100_and_matches_zero_trough():
    f = floored_drawdown([10000.0, 5000.0, -2098.10])
    assert f["max_drawdown_pct"] == pytest.approx(100.0)
    assert f["max_drawdown_usd"] == pytest.approx(10000.0)


def test_floored_equals_mathematical_when_solvent():
    curve = [10000.0, 8000.0, 9500.0, 7000.0, 12000.0]
    assert floored_drawdown(curve) == mathematical_drawdown(curve)


def test_reporting_does_not_mutate_curve():
    curve = [10000.0, -5.0]
    floored_drawdown(curve)
    insolvency_events(curve)
    assert curve == [10000.0, -5.0]
