from datetime import datetime, timedelta, timezone
import importlib

import pandas as pd

from d1_session import d1_close_utc, d1_open_utc


def _engine():
    mod = importlib.import_module("ml_engine.hybrid_portfolio_system_v3")
    cls = next(v for k, v in vars(mod).items() if isinstance(v, type) and hasattr(v, "_forming_row_is_open"))
    return cls.__new__(cls)


def _df(opens):
    return pd.DataFrame({"datetime": opens, "open": [1.0] * len(opens), "high": [1.0] * len(opens),
                         "low": [1.0] * len(opens), "close": [1.0] * len(opens)})


def test_h4_default_forming_rule_unchanged():
    eng = _engine()
    last_open = datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc)
    df = _df([last_open])
    # 4h rule: still forming at 11:00, closed at 12:00
    assert eng._forming_row_is_open(df, datetime(2026, 1, 5, 11, 0, tzinfo=timezone.utc)) is True
    assert eng._forming_row_is_open(df, datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)) is False


def test_d1_close_fn_forming_rule_uses_sydney_session_close():
    eng = _engine()
    open_utc = d1_open_utc(datetime(2026, 1, 5).date())
    close_utc = d1_close_utc(open_utc)  # 07:00 Sydney next day, 20:00Z on 2026-01-05
    df = _df([open_utc])
    # Just before the session close the D1 row is still forming
    assert eng._forming_row_is_open(df, close_utc - timedelta(minutes=1), close_fn=d1_close_utc) is True
    # At the close instant it is closed (a 4h rule would say closed much earlier)
    assert eng._forming_row_is_open(df, close_utc, close_fn=d1_close_utc) is False
    # A 4h rule would have called this closed; the D1 rule does not
    assert eng._forming_row_is_open(df, open_utc + timedelta(hours=5)) is False
    assert eng._forming_row_is_open(df, open_utc + timedelta(hours=5), close_fn=d1_close_utc) is True
