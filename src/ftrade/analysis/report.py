"""把各个分析模块拼成一份完整报告（dict），供 CLI / Web / 后续建议引擎消费。"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd

from ..storage import repo
from ..storage.db import Database
from . import cash as cash_mod
from . import corporate, equity, margin, metrics, portfolio, todate, trades
from . import fees as fees_mod
from .fx import FX, currency_for_code
from .instruments import option_expiry, parse_option, underlying_of
from .options_monitor import open_option_positions
from .pnl import fifo_round_trips, open_lots


def _merge_unrealized(
    by_code: list[dict], holdings: list[dict], dividends: dict[str, float] | None = None
) -> list[dict]:
    """Add open-position P&L to each symbol's realised figure.

    Realised alone answers "what did I bank"; the broker's own per-symbol view
    answers "how has this name done", which includes what is still open. A name
    sitting on a large unrealised loss otherwise ranks as a winner.
    """
    unrealized: dict[str, float] = {}
    for h in holdings or []:
        code = underlying_of(h.get("code"))
        value = h.get("pl_val_base")
        if code and value is not None:
            unrealized[code] = unrealized.get(code, 0.0) + float(value)

    div = dict(dividends or {})
    merged = []
    for row in by_code or []:
        code = row.get("code")
        open_pl = unrealized.pop(code, 0.0)
        paid = div.pop(code, 0.0)
        merged.append(
            {
                **row,
                "unrealized": round(open_pl, 2),
                "dividends": round(paid, 2),
                "total": round(float(row.get("pnl") or 0.0) + open_pl + paid, 2),
            }
        )
    # Names held but never closed have no realised row of their own.
    for code in set(unrealized) | set(div):
        open_pl = unrealized.get(code, 0.0)
        paid = div.get(code, 0.0)
        merged.append(
            {
                "code": code,
                "pnl": 0.0,
                "unrealized": round(open_pl, 2),
                "dividends": round(paid, 2),
                "total": round(open_pl + paid, 2),
            }
        )
    return sorted(merged, key=lambda r: r["total"], reverse=True)


def _with_net_of_fees(behavior: dict, fee_stats: dict) -> dict:
    """Attach a fees-inclusive realised figure beside the gross one.

    Kept as a separate field rather than folded into `realized_pnl`: the fee
    total covers every order, including those that opened positions still held,
    so it is a whole-account cost rather than a per-round-trip one.
    """
    total = fee_stats.get("total") or 0.0
    gross = behavior.get("realized_pnl")
    behavior["fees_total"] = round(total, 2)
    if gross is not None:
        behavior["realized_pnl_net"] = round(gross - total, 2)
    return behavior


def _recent_trips(trips, start: str | None, end: str | None) -> list[dict]:
    """The 50 most recently closed round trips, scoped to the same range."""
    if trips is None or trips.empty:
        return []
    t = trips
    if start or end:
        t = t[trades._in_range(t["close_time"].astype(str), start, end)]
    if t.empty:
        return []
    return t.sort_values("close_time", ascending=False).head(50).to_dict("records")


def _long_option_value(pos, fx: FX) -> float:
    """Market value of options held long, in fx's base: no loan value at the broker."""
    if pos.empty:
        return 0.0
    total = 0.0
    for code, qty, mv, cur in zip(
        pos["code"], pos["qty"], pos["market_val"], pos["currency"], strict=True
    ):
        if parse_option(code) and float(qty or 0) > 0:
            total += fx.to_base(float(mv or 0), cur) or 0.0
    return total


def _last_prices(db, pos, codes) -> dict[str, float]:
    """Last price per symbol: the broker's quote if held, else the latest daily close."""
    held = (
        {c: float(p) for c, p in zip(pos["code"], pos["nominal_price"], strict=True) if p}
        if not pos.empty
        else {}
    )
    out = {}
    for code in codes:
        if code in held:
            out[code] = held[code]
            continue
        kl = repo.klines(db, code)
        if not kl.empty:
            out[code] = float(kl["close"].iloc[-1])
    return out


def reconcile(lots, pos) -> list[dict]:
    """Codes where the locally rebuilt book and the broker disagree on quantity.

    Both directions count: a holding the broker reports with no deal history
    behind it (a transfer-in, an allotment, history not pulled far enough) is
    exactly the gap this check exists to surface. The broker side is summed
    per code, since the same symbol can sit in more than one account. With
    no position snapshot at all there is nothing to compare against.
    """
    if pos is None or pos.empty:
        return []
    local = (
        {}
        if lots is None or lots.empty
        else lots.groupby("code")["qty"].sum().astype(float).to_dict()
    )
    broker = (
        {}
        if pos is None or pos.empty
        else pd.to_numeric(pos["qty"], errors="coerce")
        .fillna(0.0)
        .groupby(pos["code"])
        .sum()
        .to_dict()
    )
    out = []
    for code in sorted(set(local) | set(broker)):
        lq, bq = float(local.get(code, 0.0)), float(broker.get(code, 0.0))
        if abs(lq - bq) > 1e-6:
            out.append({"code": code, "local_fifo_qty": lq, "broker_qty": bq})
    return out


def _drop_expired(pos):
    """Positions without option contracts already past expiry on the snapshot date.

    Futu books an expired contract's settlement fill overnight but keeps it in
    the position list for about another day. open_lots() already treats it as
    gone; left in, it showed on the holdings image as held with -1 days to go.
    """
    if pos.empty:
        return pos
    day = date.fromisoformat(str(pos["snap_date"].iloc[0])[:10])
    return pos[~pos["code"].map(lambda c: (option_expiry(c) or day) < day)]


def build_report(
    db: Database,
    cfg,
    acc_id: int | None = None,
    base: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    """Assemble the full report, optionally scoped to [start, end].

    The range applies only to *period* figures -- realised P&L, win rate,
    turnover, fees, cash flows, the realised/equity curves. Current-state
    facts (open positions, account equity, the milestone tracker, options
    monitor, broker reconciliation) always reflect today regardless of the
    range, because "what do I hold right now" isn't a period question.
    """
    a = cfg.analysis
    fx = FX(a.fx_rates, a.base_currency).rebase(base) if base else FX(a.fx_rates, a.base_currency)

    listed = repo.positions(db, acc_id=acc_id)
    pos = _drop_expired(listed)
    dls = corporate.apply_actions(repo.deals(db, acc_id=acc_id), corporate.from_config(cfg))
    snaps = repo.account_snapshots(db, acc_id=acc_id)

    cur_map = (
        dict(zip(pos.get("code", []), pos.get("currency", []), strict=True))
        if not pos.empty
        else {}
    )

    def currency_of(code):
        # Current holdings carry the broker's own currency; everything else --
        # which is most of the history -- falls back to the market prefix.
        return cur_map.get(code) or currency_for_code(code)

    trips = fifo_round_trips(dls, currency_of=currency_of)
    # trades.behavior() needs the same per-deal currency to convert turnover
    # before summing; deals carries no currency column of its own.
    dls = dls.assign(currency=dls["code"].map(currency_of)) if not dls.empty else dls

    order_fees = repo.order_fees(db, acc_id=acc_id)
    fee_stats = fees_mod.fee_summary(order_fees, fx, start=start, end=end)
    flows = repo.cash_flows(db, acc_id=acc_id)
    cash_stats = cash_mod.cash_summary(flows, fx, start=start, end=end)
    dividends = cash_mod.dividends_by_symbol(
        flows, fx, set(dls.get("code", [])), start=start, end=end
    )
    curve = metrics.equity_curve(snaps, fx, start=start, end=end)

    # 本地 FIFO 推算的持仓 vs 券商返回的持仓，对不上通常意味着历史成交没拉全
    reconciliation = reconcile(open_lots(dls), pos)

    per_position_risk = {}
    for code in pos["code"].tolist() if not pos.empty else []:
        # Volatility and drawdown of an option's own premium series are not a
        # position's risk in the sense the holdings table means; computed
        # anyway they came out at 2,576% and 4,562% for short weeklies.
        if parse_option(code):
            continue
        kl = repo.klines(db, code)
        m = metrics.position_volatility(kl)
        if m:
            per_position_risk[code] = m

    # Only the underlyings behind currently open option positions are needed
    # here -- not the full deal history, which per_position_risk below already
    # covers separately for every held code.
    option_underlyings = {underlying_of(c) for c in pos.get("code", []) if underlying_of(c) != c}
    klines_by_code = {u: repo.klines(db, u) for u in option_underlyings}
    options = open_option_positions(pos, klines_by_code)
    # Expired but still listed: the shares behind them may not have moved yet.
    gone = set(listed.get("code", [])) - set(pos.get("code", []))
    unsettled = [o for o in open_option_positions(listed, klines_by_code) if o["code"] in gone]

    acct = equity.account_equity(
        snaps, fx, a.base_currency, long_option_value=_long_option_value(pos, fx)
    )
    pf = portfolio.summary(pos, fx, a.concentration_warn)
    bh = _with_net_of_fees(trades.behavior(trips, dls, fx, start=start, end=end), fee_stats)
    net = acct.get("total_assets")
    pf["holdings_detail"] = equity.net_asset_weights(pf.get("holdings_detail", []), net)
    margin_model = margin.margin_model(
        pf.get("holdings_detail", []),
        acct,
        getattr(a, "margin_rates", None),
        fx,
        prices=_last_prices(db, pos, getattr(a, "margin_rates", None) or {}),
        currency_of=currency_of,
        alert=getattr(a, "margin_alert", None),
    )
    bh["realized_by_code"] = _merge_unrealized(
        bh.get("realized_by_code", []), pf.get("holdings_detail", []), dividends
    )
    pf["concentrated"] = equity.net_asset_weights(pf.get("concentrated", []), net)
    if net:
        pf["net_assets"] = net
        top = pf.get("top1_weight")
        mv = pf.get("market_value") or 0.0
        pf["top1_weight_of_net"] = round(top * mv / net, 4) if top is not None else None
        pf["gross_exposure"] = acct.get("gross_exposure")

    snapshot_date = repo.latest_snapshot_date(db, acc_id)
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "snapshot_date": snapshot_date,
        "last_sync_at": db.get_state("last_sync_at"),
        "base_currency": fx.base,
        "available_currencies": fx.currencies(),
        "accounts": repo.accounts(db).to_dict("records"),
        "equity": acct,
        "portfolio": pf,
        "risk": metrics.risk_metrics(curve, a.risk_free_rate),
        "equity_curve": curve[["snap_date", "total_assets", "drawdown"]].to_dict("records")
        if not curve.empty
        else [],
        "behavior": bh,
        "fees": fee_stats,
        "cash_flows": cash_stats,
        "realized_curve": trades.realized_curve(trips, fx, start=start, end=end),
        "pnl_distribution": trades.pnl_distribution(trips, start=start, end=end),
        "round_trips": _recent_trips(trips, start, end),
        "position_risk": per_position_risk,
        "reconciliation": reconciliation,
        "options_monitor": options,
        "options_unsettled": unsettled,
        # Today-relative like `equity`: this year and this month to the latest
        # snapshot, whatever range the rest of the report is scoped to.
        "to_date": todate.to_date(
            trips,
            dls,
            order_fees,
            flows,
            snaps,
            fx,
            str(snapshot_date) if snapshot_date else None,
            positions=pos,
            year_end=repo.year_end_prices(
                db, int(str(snapshot_date)[:4]) - 1 if snapshot_date else 0
            ),
            currency_of=currency_of,
        ),
        "margin_model": margin_model,
        "milestone": equity.milestone_progress(net, getattr(a, "net_asset_milestone", None), fx),
    }
