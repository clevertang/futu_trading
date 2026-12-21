"""PNG charts for the market mails.

Gmail drops inline <svg> and data: URIs, so the mails carry PNGs as related
parts. Drawn at 600x250 CSS px and 2x for retina screens; labels stay ASCII
so no CJK font is needed. Pure functions: data in, PNG bytes out.
"""

from __future__ import annotations

import io

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

BG = "#111827"
GRID = "#374151"
TEXT = "#9ca3af"
PRICE = "#e5e7eb"
MA = "#3b82f6"
BAND = "#6b7280"
EQUITY = "#f59e0b"


def _figure():
    fig, ax = plt.subplots(figsize=(6, 2.5), dpi=200)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=TEXT, labelsize=7)
    ax.grid(color=GRID, linewidth=0.5, alpha=0.6)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
    return fig, ax


def _png(fig) -> bytes:
    buf = io.BytesIO()
    try:
        fig.tight_layout()
        fig.savefig(buf, format="png", facecolor=BG)
    finally:
        plt.close(fig)
    return buf.getvalue()


def _dates(index) -> pd.DatetimeIndex:
    return pd.to_datetime(pd.Index(index).astype(str).str[:10])


def signal_chart(closes: pd.Series, s: dict, sessions: int = 120) -> bytes:
    """The signal's closes with its moving average and the +/- band."""
    closes = closes.dropna().astype(float)
    ma = closes.rolling(s["ma_days"]).mean()
    tail = slice(-sessions, None)
    x = _dates(closes.index[tail])
    fig, ax = _figure()
    if ma.iloc[tail].notna().any():
        m = ma.iloc[tail].to_numpy()
        ax.fill_between(
            x, m * (1 - s["band"]), m * (1 + s["band"]), color=BAND, alpha=0.25, linewidth=0
        )
        ax.plot(x, m, color=MA, linewidth=1.2, label=f"MA{s['ma_days']}")
    ax.plot(x, closes.iloc[tail].to_numpy(), color=PRICE, linewidth=1.4, label="close")
    ax.scatter(x[-1:], closes.iloc[-1:], color=PRICE, s=10, zorder=3)
    ax.legend(loc="upper left", fontsize=7, frameon=False, labelcolor=TEXT)
    return _png(fig)


def equity_chart(curve: list[dict], days: int = 90) -> bytes:
    """Net assets over the last `days` snapshot dates."""
    df = pd.DataFrame(curve).tail(days)
    fig, ax = _figure()
    if not df.empty:
        x = _dates(df["snap_date"])
        y = df["total_assets"].astype(float).to_numpy()
        ax.plot(x, y, color=EQUITY, linewidth=1.4)
        ax.fill_between(x, y, y.min(), color=EQUITY, alpha=0.12, linewidth=0)
        ax.scatter(x[-1:], y[-1:], color=EQUITY, s=10, zorder=3)
    return _png(fig)
