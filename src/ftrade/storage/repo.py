"""面向业务的查询封装。"""

from __future__ import annotations

import pandas as pd

from .db import Database


def latest_snapshot_date(db: Database, acc_id: int | None = None) -> str | None:
    """The latest day positions were synced -- including a day with none held.

    An empty book writes no rows, so the row table alone would fall back to
    the last day something was held and present it as current. Each
    successful position sync also records its date in `sync_state`.
    """
    if acc_id is None:
        rows = db.scalar("SELECT MAX(snap_date) FROM position_snapshots")
        synced = db.scalar("SELECT MAX(value) FROM sync_state WHERE key LIKE 'positions_date:%'")
    else:
        rows = db.scalar(
            "SELECT MAX(snap_date) FROM position_snapshots WHERE acc_id = ?", (acc_id,)
        )
        synced = db.get_state(f"positions_date:{acc_id}")
    return max((d for d in (rows, synced) if d), default=None)


def positions(
    db: Database, snap_date: str | None = None, acc_id: int | None = None
) -> pd.DataFrame:
    snap_date = snap_date or latest_snapshot_date(db, acc_id)
    if not snap_date:
        return pd.DataFrame()
    sql = "SELECT * FROM position_snapshots WHERE snap_date = ?"
    params: list = [snap_date]
    if acc_id is not None:
        sql += " AND acc_id = ?"
        params.append(acc_id)
    return db.query(sql + " ORDER BY market_val DESC", params)


def account_snapshots(db: Database, acc_id: int | None = None) -> pd.DataFrame:
    sql = "SELECT * FROM account_snapshots"
    params: list = []
    if acc_id is not None:
        sql += " WHERE acc_id = ?"
        params.append(acc_id)
    return db.query(sql + " ORDER BY snap_date", params)


def deals(
    db: Database,
    start: str | None = None,
    end: str | None = None,
    code: str | None = None,
    acc_id: int | None = None,
) -> pd.DataFrame:
    sql = "SELECT * FROM deals WHERE 1=1"
    params: list = []
    if start:
        sql += " AND create_time >= ?"
        params.append(start)
    if end:
        sql += " AND create_time <= ?"
        params.append(end + " 23:59:59" if len(end) == 10 else end)
    if code:
        sql += " AND code = ?"
        params.append(code)
    if acc_id is not None:
        sql += " AND acc_id = ?"
        params.append(acc_id)
    return db.query(sql + " ORDER BY create_time, deal_id", params)


def accounts(db: Database) -> pd.DataFrame:
    return db.query("SELECT * FROM accounts ORDER BY acc_id")


def klines(db: Database, code: str, start: str | None = None) -> pd.DataFrame:
    sql = "SELECT * FROM klines WHERE code = ?"
    params: list = [code]
    if start:
        sql += " AND time_key >= ?"
        params.append(start)
    return db.query(sql + " ORDER BY time_key", params)


def held_codes(db: Database) -> list[str]:
    """曾经出现在持仓快照或成交里的所有标的。"""
    df = db.query(
        "SELECT DISTINCT code FROM position_snapshots UNION SELECT DISTINCT code FROM deals"
    )
    return sorted(c for c in df["code"].dropna().tolist() if c)


def codes_open_before(db: Database, before: str) -> list[str]:
    """Symbols with a non-zero net quantity from fills before `before`.

    A cheap net sum, not FIFO: it decides which year-end prices to fetch, and
    fetching one too many is harmless.
    """
    df = db.query(
        "SELECT code, SUM(CASE WHEN trd_side IN ('BUY', 'BUY_BACK') THEN qty ELSE -qty END) AS net "
        "FROM deals WHERE create_time < ? GROUP BY code",
        [before],
    )
    if df.empty:
        return []
    return sorted(
        c for c, n in zip(df["code"], df["net"], strict=True) if c and abs(float(n or 0)) > 1e-9
    )


def year_end_prices(db: Database, year: int) -> dict[str, float]:
    """Unadjusted close on `year`'s last trading day, by symbol."""
    df = db.query("SELECT code, close FROM year_end_prices WHERE year = ?", [year])
    return {c: float(v) for c, v in zip(df["code"], df["close"], strict=True) if v is not None}


def quote_status(db: Database) -> pd.DataFrame:
    """Per-symbol quote-fetch history: consecutive failures and last outcome."""
    return db.query("SELECT * FROM quote_status")


def order_fees(db: Database, acc_id: int | None = None) -> pd.DataFrame:
    """Fees joined onto their orders, so currency and date come along."""
    sql = (
        "SELECT f.order_id, f.acc_id, f.fee_amount, f.details, "
        "o.code, o.currency, o.create_time "
        "FROM order_fees f LEFT JOIN orders o ON o.order_id = f.order_id"
    )
    params: list = []
    if acc_id is not None:
        sql += " WHERE f.acc_id = ?"
        params.append(acc_id)
    return db.query(sql, params)


def cash_flows(db: Database, acc_id: int | None = None) -> pd.DataFrame:
    sql = "SELECT * FROM cash_flows"
    params: list = []
    if acc_id is not None:
        sql += " WHERE acc_id = ?"
        params.append(acc_id)
    return db.query(sql + " ORDER BY clearing_date", params)
