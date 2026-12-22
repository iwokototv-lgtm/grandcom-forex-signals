"""Stage 8 A: the overfit verdict separates profitability from IS->OOS stability."""
from backtest_production_signal import SplitStats, overfit_verdict


def _s(label, n, ret, wr, net):
    return SplitStats(label=label, total_trades=n, return_pct=ret, win_rate=wr, net_pnl=net)


def test_profitable_and_stable_is_not_validation_wording():
    v = overfit_verdict(_s("IS", 200, 12.0, 40.0, 1200.0), _s("OOS", 150, 10.0, 38.0, 1000.0))
    assert v.startswith("PROFITABLE OOS, STABLE")
    assert "validation" in v and "GENERALISES" not in v


def test_profitable_but_unstable_is_flagged():
    v = overfit_verdict(_s("IS", 200, 60.0, 50.0, 6000.0), _s("OOS", 150, 15.0, 38.0, 1500.0))
    assert v == "PROFITABLE OOS BUT UNSTABLE: POSSIBLE OVERFIT"


def test_unprofitable_oos_never_positive_even_when_stable():
    v = overfit_verdict(_s("IS", 200, -20.0, 30.0, -2000.0), _s("OOS", 150, -18.0, 29.0, -1800.0))
    assert "NOT PROFITABLE OOS" in v
    assert "GENERALISES" not in v and "PROFITABLE OOS," not in v and "STABLE" not in v


def test_deteriorating_unprofitable_is_flagged_negative():
    v = overfit_verdict(_s("IS", 200, 5.0, 45.0, 500.0), _s("OOS", 150, -30.0, 25.0, -3000.0))
    assert v == "NOT PROFITABLE OOS; DETERIORATING IS->OOS (no strategy verdict)"


def test_zero_net_is_not_profitable():
    v = overfit_verdict(_s("IS", 200, 0.0, 40.0, 0.0), _s("OOS", 150, 0.0, 40.0, 0.0))
    assert v.startswith("NOT PROFITABLE OOS")


def test_insufficient_oos_sample_gives_no_verdict_regardless_of_return():
    v = overfit_verdict(_s("IS", 200, 50.0, 60.0, 5000.0), _s("OOS", 29, 40.0, 70.0, 4000.0))
    assert v.startswith("INSUFFICIENT SAMPLE")
    assert "PROFITABLE" not in v and "GENERALISES" not in v


def test_min_trades_parameter_respected():
    v = overfit_verdict(_s("IS", 10, 1.0, 40.0, 100.0), _s("OOS", 10, 1.0, 40.0, 100.0), min_trades=10)
    assert v.startswith("PROFITABLE OOS, STABLE")


def test_printer_uses_new_verdict(capsys):
    from backtest_production_signal import _print_overfit_check
    _print_overfit_check(_s("IS", 200, -120.98, 25.2, -4000.0), _s("OOS", 150, -24.61, 27.6, -2000.0))
    out = capsys.readouterr().out
    assert "GENERALISES WELL" not in out
    assert "NOT PROFITABLE OOS" in out
