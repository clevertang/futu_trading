"""PNG charts for the market mails."""

import pandas as pd

from ftrade import charts
from ftrade.analysis import leverage

S = leverage.settings({"signal": "US.QQQ"})


def _closes(n):
    return pd.Series(
        [100 + i * 0.1 for i in range(n)],
        index=[str(d.date()) for d in pd.bdate_range("2025-01-01", periods=n)],
    )


def test_signal_chart_is_a_png():
    assert charts.signal_chart(_closes(260), S).startswith(b"\x89PNG")


def test_signal_chart_without_enough_history_still_draws_the_price():
    assert charts.signal_chart(_closes(50), S).startswith(b"\x89PNG")


def test_equity_chart_is_a_png():
    curve = [
        {"snap_date": f"2026-12-{d:02d}", "total_assets": 26000 + d * 50} for d in range(1, 20)
    ]
    assert charts.equity_chart(curve).startswith(b"\x89PNG")
