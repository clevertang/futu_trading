"""Market-state leverage rule: a target index beta from trend and volatility.

The rule, backtested on the Nasdaq-100 1986-2026 before it was adopted:

- trend: the signal ETF (QQQ) against its 200-day moving average. The state
  only switches after ``confirm_days`` closes all sit more than ``band`` past
  the average, so a close hovering on the line does not flip it daily;
- volatility: realized volatility of the last ``vol_days`` daily returns,
  annualized;
- target beta = min(cap, vol_target / volatility), with a larger cap and
  vol target above the average than below it;
- adds buy the signal ETF up to 100% of net assets and the 3x ETF beyond
  that, so little is borrowed; cuts sell the 3x ETF first.

"Beta" here is index exposure per unit of net assets: a 3x ETF counts three
times its market value (``beta`` in ``analysis.margin_rates``), and option
contracts count by a Black-Scholes delta. Everything is a what-if on today's
numbers: it states where the account sits against the rule and never trades.
"""

from __future__ import annotations

import math
from copy import deepcopy
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pandas as pd

from .fx import FX, currency_for_code
from .instruments import parse_option

DEFAULTS: dict = {
    "signal": "US.QQQ",
    # Bought once the signal ETF fills 100% of net assets. None: signal only.
    "leveraged": "US.TQQQ",
    "ma_days": 200,
    "vol_days": 20,
    "band": 0.01,
    "confirm_days": 2,
    "above": {"vol_target": 0.30, "cap": 2.0},
    "below": {"vol_target": 0.25, "cap": 1.25},
    # Mail when |actual - target| beta exceeds this.
    "drift": 0.5,
    # Mail when the index fall to a margin call is below this.
    # Optional alert when the index fall to a call drops below this; off by
    # default, the owner follows the rule alone (2026-12-21).
    "min_fall_to_call": None,
    # Weekly summary after this New York weekday's session (Mon=0 ... Fri=4).
    "summary_weekday": 4,
    # Once net assets have reached analysis.net_asset_milestone, these replace
    # `above` / `below` for good (falling back does not undo it). A side left
    # out keeps its line. None keeps one profile throughout.
    "at_milestone": {"below": {"vol_target": 0.15, "cap": 0.75}},
    # Long calls on these underlyings are a separate conviction bet, written
    # off in advance: the rule sizes the rest of the book without them, and
    # the mail tracks them on their own. Sell or roll `roll_days` before
    # expiry. None turns it off (they count like any other option).
    "sleeve": {"underlyings": ["US.QQQ"], "roll_days": 90},
    # A date the owner set to come back to the rule: {date: 2027-01-05, note: ...}.
    # Both mails flag it from that session on, while beta is still off target.
    "review": None,
}
CONTRACT_SIZE = 100  # US equity options
NEW_YORK = ZoneInfo("America/New_York")
EXPIRY_CLOSE = time(16, 0)
TRADING_DAYS = 252


def settings(raw: dict | None) -> dict | None:
    """The configured rule over the defaults, or None when it is not configured."""
    if not raw:
        return None
    return _merge(deepcopy(DEFAULTS), raw)


def _merge(base: dict, over: dict) -> dict:
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = _merge(base[key], value)
        else:
            base[key] = value
    return base


def market_state(closes: pd.Series, prev_above: bool | None, s: dict) -> dict | None:
    """Trend and volatility of the signal from daily closes (oldest first).

    `prev_above` is the state recorded by the previous run; None on the first
    run, when the side of the average alone decides.
    """
    closes = closes.dropna().astype(float)
    if len(closes) < max(s["ma_days"], s["vol_days"] + 1):
        return None
    ma = closes.rolling(s["ma_days"]).mean()
    gaps = (closes / ma - 1).dropna()
    recent = gaps.tail(s["confirm_days"])
    gap = float(gaps.iloc[-1])
    if len(recent) == s["confirm_days"] and (recent > s["band"]).all():
        above = True
    elif len(recent) == s["confirm_days"] and (recent < -s["band"]).all():
        above = False
    else:
        above = prev_above if prev_above is not None else gap > 0
    returns = closes.pct_change().dropna().tail(s["vol_days"])
    vol = float(returns.std() * math.sqrt(TRADING_DAYS))
    return {
        "date": str(closes.index[-1])[:10],
        "close": float(closes.iloc[-1]),
        "ma": float(ma.iloc[-1]),
        "gap": gap,
        "vol": vol,
        "above": bool(above),
        "switched": prev_above is not None and bool(above) != prev_above,
    }


def switch_preview(closes: pd.Series, above: bool, s: dict) -> dict:
    """Where today's close would have to be to count toward a regime switch.

    `closes` ends with today's provisional close. `price` puts today exactly
    on the far band of its own moving average (today's close is part of that
    average); `days_left` counts today among the closes still needed.
    """
    closes = closes.dropna().astype(float)
    n, band = s["ma_days"], s["band"]
    edge = 1 - band if above else 1 + band
    prior = closes.iloc[-n:-1].sum()  # the other n-1 closes in today's average
    price = edge * prior / (n - edge)
    gaps = (closes / closes.rolling(n).mean() - 1).iloc[:-1].dropna()
    past = gaps < -band if above else gaps > band
    streak = 0
    for hit in reversed(past.tolist()):
        if not hit:
            break
        streak += 1
    returns = closes.pct_change().dropna().tail(s["vol_days"])
    vol = float(returns.std() * math.sqrt(TRADING_DAYS))
    return {
        "side": "below" if above else "above",
        "price": float(price),
        "days_left": max(1, s["confirm_days"] - streak),
        "target_after": target_beta(not above, vol, s),
        "vol": vol,
    }


def target_beta(above: bool, vol: float, s: dict) -> float:
    p = s["above"] if above else s["below"]
    if vol <= 0:
        return float(p["cap"])
    return min(float(p["cap"]), float(p["vol_target"]) / vol)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def option_delta(kind: str, spot: float, strike: float, years: float, sigma: float) -> float:
    """Black-Scholes delta per share (rates ignored); intrinsic step at expiry."""
    if years <= 0 or sigma <= 0:
        itm = spot > strike if kind == "CALL" else spot < strike
        return (1.0 if kind == "CALL" else -1.0) if itm else 0.0
    d1 = (math.log(spot / strike) + sigma * sigma / 2 * years) / (sigma * math.sqrt(years))
    return _norm_cdf(d1) if kind == "CALL" else _norm_cdf(d1) - 1.0


def years_left(option: dict, now: datetime | None = None) -> float:
    """Years until the option stops trading: 16:00 New York on its expiry date.

    `days_to_expiry` counts whole local (Tokyo) dates, which calls a contract
    expired while its last session is still open; it is only the fallback for
    a row without an expiry date.
    """
    if not option.get("expiry"):
        return max(int(option.get("days_to_expiry") or 0), 0) / 365
    now = now or datetime.now(NEW_YORK)
    end = datetime.combine(date.fromisoformat(option["expiry"]), EXPIRY_CLOSE, NEW_YORK)
    return max((end - now).total_seconds(), 0.0) / (365 * 86400)


def _beta_of(rates: dict, code: str) -> float:
    r = (rates or {}).get(code) or {}
    try:
        return float(r.get("beta", 1.0))
    except (TypeError, ValueError):
        return 1.0


def actual_beta(
    holdings: list[dict],
    options: list[dict],
    net_assets: float,
    rates: dict,
    fx: FX,
    index_vol: float,
    now: datetime | None = None,
) -> dict | None:
    """Index exposure over net assets, with the share each position adds.

    `holdings` is portfolio.summary()'s holdings_detail (base currency);
    `options` is open_option_positions(). An option's volatility is taken as
    its underlying's beta times the index's realized volatility.
    """
    if not net_assets or net_assets <= 0:
        return None
    parts = []
    for h in holdings or []:
        code, value = h.get("code"), h.get("market_val_base")
        if not code or parse_option(code) or value is None:
            continue
        b = _beta_of(rates, code)
        parts.append({"code": code, "exposure": float(value) * b, "beta": b})
    for o in options or []:
        spot = o.get("underlying_price")
        if not spot:
            continue
        b = _beta_of(rates, o["underlying"])
        years = years_left(o, now)
        at = float(o.get("settle_price") or spot)
        delta = option_delta(o["kind"], at, float(o["strike"]), years, b * index_vol)
        sign = -1.0 if o["direction"] == "SHORT" else 1.0
        shares = sign * float(o["qty"]) * CONTRACT_SIZE * delta
        value = fx.to_base(shares * float(spot), currency_for_code(o["underlying"])) or 0.0
        parts.append({"code": o["code"], "exposure": value * b, "beta": b, "delta": delta})
    total = sum(p["exposure"] for p in parts)
    for p in parts:
        p["beta_contribution"] = p["exposure"] / net_assets
    return {"beta": total / net_assets, "exposure": total, "parts": parts}


def settle_expired(
    options: list[dict], deals: pd.DataFrame, close_on, now: datetime | None = None
) -> list[dict]:
    """Options past their last close, as the exercise will book them.

    Exercise goes by the regular close on the expiry date, not by a later
    mark: TQQQ closed at 54.19 and traded at 53.98 after hours on 2026-12-21,
    with a 54 call open. `close_on(code, day)` returns that close or None, and
    `settle_price` carries it. A contract whose closing fill is already in
    `deals` is settled (the broker lists it for a while longer) and dropped.
    """
    out = []
    for o in options or []:
        if years_left(o, now) > 0:
            out.append(o)
            continue
        if deals is not None and not deals.empty:
            mine = deals[deals["code"] == o["code"]]
            booked = mine["create_time"].astype(str).str[:10] >= o["expiry"]
            if (booked & (mine["price"].astype(float) == 0)).any():
                continue
        close = close_on(o["underlying"], o["expiry"])
        if close is None:
            out.append(o)
            continue
        strike = float(o["strike"])
        itm = close > strike if o["kind"] == "CALL" else close < strike
        out.append({**o, "settle_price": float(close), "is_itm": itm})
    return out


def _covering_shares(options: list[dict], now: datetime | None) -> tuple[dict, dict]:
    """Shares behind short calls, per underlying: (still tied up, already gone).

    Until the contract's last close the shares must stay to cover it, and
    after it too while the closing price is unknown. With it, a call in the
    money has taken them and one out of the money has not.
    """
    tied: dict[str, int] = {}
    gone: dict[str, int] = {}
    for o in options or []:
        if o.get("kind") != "CALL" or o.get("direction") != "SHORT":
            continue
        shares = int(float(o["qty"]) * CONTRACT_SIZE)
        if years_left(o, now) > 0 or o.get("settle_price") is None:
            tied[o["underlying"]] = tied.get(o["underlying"], 0) + shares
        elif o.get("is_itm"):
            gone[o["underlying"]] = gone.get(o["underlying"], 0) + shares
    return tied, gone


def rebalance_hint(
    actual: float,
    target: float,
    net_assets: float,
    holdings: list[dict],
    rates: dict,
    fx: FX,
    signal: str,
    signal_price: float | None = None,
    leveraged: str | None = None,
    prices: dict | None = None,
    options: list[dict] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Share counts that would move the account from `actual` to `target` beta.

    Reducing sells the highest-beta holding first (the 3x ETF before the
    plain one). Shares covering an open short call are not offered for sale
    -- that would leave the call naked -- but reported as `locked`, and no
    other holding is sold in their place. Adding buys the signal ETF until it
    is worth 100% of net assets, then `leveraged`; `prices` quotes whatever is
    not held, and a leg without a price has `shares` None.
    """
    gap = (target - actual) * net_assets  # index exposure to add (<0: to remove)
    rows: list[dict] = []
    stocks = [
        h
        for h in holdings or []
        if h.get("code")
        and not parse_option(h["code"])
        and float(h.get("qty") or 0) > 0
        and h.get("last_price")
    ]
    if gap < 0:
        left = -gap
        tied, gone = _covering_shares(options, now)
        for h in sorted(stocks, key=lambda h: -_beta_of(rates, h["code"])):
            if left <= 0:
                break
            b = _beta_of(rates, h["code"])
            per_share = (fx.to_base(float(h["last_price"]), h.get("currency")) or 0.0) * b
            if per_share <= 0:
                continue
            own = max(int(float(h["qty"])) - gone.get(h["code"], 0), 0)
            wanted = min(math.ceil(left / per_share - 1e-9), own)
            if wanted <= 0:
                continue
            shares = min(wanted, max(own - tied.get(h["code"], 0), 0))
            row = {
                "code": h["code"],
                "side": "卖出",
                "shares": shares,
                "price": float(h["last_price"]),
            }
            if wanted > shares:
                row["locked"] = wanted - shares
            rows.append(row)
            left -= wanted * per_share
    elif gap > 0:
        held = {h["code"]: h for h in stocks}
        quotes = {signal: signal_price, **(prices or {})}

        def leg(code: str, exposure: float, beta: float) -> dict:
            h = held.get(code)
            price = float(h["last_price"]) if h else quotes.get(code)
            cur = (h.get("currency") if h else None) or currency_for_code(code)
            per_share = (fx.to_base(price, cur) or 0.0) * beta if price else 0.0
            shares = int(exposure // per_share) if per_share > 0 else None
            return {"code": code, "side": "买入", "shares": shares, "price": price}

        beta = _beta_of(rates, leveraged) if leveraged else 1.0
        in_signal = gap
        if beta > 1:
            h = held.get(signal)
            value = float(h["qty"]) * float(h["last_price"]) if h else 0.0
            cur = (h.get("currency") if h else None) or currency_for_code(signal)
            room = max(net_assets - (fx.to_base(value, cur) or 0.0), 0.0)
            in_signal = min(gap, room)
        legs = [leg(signal, in_signal, 1.0)] if in_signal > 0 else []
        if gap > in_signal:
            legs.append(leg(leveraged, gap - in_signal, beta))
        rows = [r for r in legs if r["shares"] is None or r["shares"] > 0]
    return rows


def calm_settings(s: dict) -> dict:
    """`s` with `at_milestone` in place of the sides it names."""
    alt = s.get("at_milestone") or {}
    return {**s, "above": alt.get("above", s["above"]), "below": alt.get("below", s["below"])}


def milestone_profile(s: dict, milestone: dict | None, latched: bool = False) -> tuple[dict, bool]:
    """The settings in force: `at_milestone` applies once the net-asset
    milestone is reached, now or (`latched`) at any time before.
    Returns (settings, switched)."""
    if not s.get("at_milestone") or not (latched or (milestone or {}).get("reached")):
        return s, False
    return calm_settings(s), True


def split_sleeve(options: list[dict], s: dict) -> tuple[list[dict], list[dict]]:
    """(options the rule counts, long calls set aside as the sleeve)."""
    unders = set((s.get("sleeve") or {}).get("underlyings") or [])
    rule, sleeve = [], []
    for o in options or []:
        own = o["underlying"] in unders and o["kind"] == "CALL" and o["direction"] == "LONG"
        (sleeve if own else rule).append(o)
    return rule, sleeve


def sleeve_summary(
    sleeve: list[dict],
    rates: dict,
    fx: FX,
    index_vol: float,
    s: dict,
    now: datetime | None = None,
) -> dict | None:
    """Cost, value, delta and time left of the sleeve's calls (base currency)."""
    if not sleeve:
        return None
    roll = int((s.get("sleeve") or {}).get("roll_days") or 0)
    rows = []
    for o in sleeve:
        cur = currency_for_code(o["underlying"])
        n = float(o["qty"]) * CONTRACT_SIZE
        cost = fx.to_base(float(o.get("entry_price") or 0) * n, cur) or 0.0
        value = fx.to_base(float(o.get("current_price") or 0) * n, cur) or 0.0
        spot = o.get("underlying_price")
        b = _beta_of(rates, o["underlying"])
        years = years_left(o, now)
        delta = (
            option_delta("CALL", float(spot), float(o["strike"]), years, b * index_vol)
            if spot
            else None
        )
        exposure = (fx.to_base(n * delta * float(spot), cur) or 0.0) * b if delta else 0.0
        rows.append(
            {
                "code": o["code"],
                "qty": float(o["qty"]),
                "strike": float(o["strike"]),
                "days_to_expiry": int(o.get("days_to_expiry") or 0),
                "cost": cost,
                "value": value,
                "multiple": value / cost if cost else None,
                "delta": delta,
                "exposure": exposure,
                "roll_due": roll > 0 and int(o.get("days_to_expiry") or 0) <= roll,
            }
        )
    return {
        "rows": rows,
        "cost": sum(r["cost"] for r in rows),
        "value": sum(r["value"] for r in rows),
        "exposure": sum(r["exposure"] for r in rows),
    }


def covered_calls(options: list[dict], hint: list[dict]) -> list[dict]:
    """Each short call, with how many of its shares the rule wants sold anyway.

    Assignment on shares the rule would trim is the planned reduction, paid
    for. Shares beyond that would leave the account under target, and getting
    back means buying higher -- the pattern that cost more than the premium
    on TQQQ in 2026.
    """
    sells = {h["code"]: h["shares"] + h.get("locked", 0) for h in hint if h["side"] == "卖出"}
    rows = []
    for o in options or []:
        if o.get("kind") != "CALL" or o.get("direction") != "SHORT":
            continue
        shares = int(float(o["qty"]) * CONTRACT_SIZE)
        reducible = min(shares, int(sells.get(o["underlying"], 0)))
        rows.append(
            {
                "code": o["code"],
                "underlying": o["underlying"],
                "shares": shares,
                "strike": float(o["strike"]),
                "expiry": o.get("expiry"),
                "days_to_expiry": o.get("days_to_expiry"),
                "is_itm": o.get("is_itm"),
                "settle_price": o.get("settle_price"),
                "reducible": reducible,
                "excess": shares - reducible,
            }
        )
    return rows


def assignments(deals: pd.DataFrame) -> list[dict]:
    """Call assignments in `deals`: the contract closed at 0 beside a sale at the strike.

    Futu books an assignment as BUY_BACK of the call at 0.0 and, seconds later,
    a SELL of contracts x 100 shares of the underlying at the strike.
    """
    if deals is None or deals.empty:
        return []
    out = []
    stock_sells = deals[deals["trd_side"] == "SELL"]
    for _, d in deals.iterrows():
        opt = parse_option(d["code"])
        if not opt or opt["kind"] != "CALL" or d["trd_side"] != "BUY_BACK":
            continue
        if float(d["price"] or 0) != 0:
            continue
        shares = float(d["qty"]) * CONTRACT_SIZE
        match = stock_sells[
            (stock_sells["code"] == opt["underlying"])
            & (stock_sells["qty"].astype(float) == shares)
            & ((stock_sells["price"].astype(float) - opt["strike"]).abs() < 1e-6)
        ]
        if match.empty:
            continue
        out.append(
            {
                "code": opt["underlying"],
                "option": d["code"],
                "shares": int(shares),
                "price": float(opt["strike"]),
                "time": str(d["create_time"]),
            }
        )
    return out
