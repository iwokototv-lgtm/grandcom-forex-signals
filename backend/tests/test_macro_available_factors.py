import pandas as pd

from ml_engine import macro_filter as mf


def _dxy_df(rising: bool):
    closes = [100 + i for i in range(60)] if rising else [160 - i for i in range(60)]
    return pd.DataFrame({"close": closes, "datetime": pd.date_range("2026-01-01", periods=60, freq="D")})


def test_dxy_only_is_not_diluted(monkeypatch):
    f = mf.MacroFilter()
    monkeypatch.setattr(f, "_score_dxy", lambda df: 1)
    res = f.analyze(signal_vote="BUY", corr_dfs={"DXY": _dxy_df(True)}, fetch_live=False)
    assert res["dxy_available"] is True
    assert res["macro_score"] == 1.0


def test_no_inputs_scores_zero(monkeypatch):
    f = mf.MacroFilter()
    res = f.analyze(signal_vote="BUY", corr_dfs=None, fetch_live=False)
    assert res["macro_score"] == 0.0
