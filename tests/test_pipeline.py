"""用 Mock 网关跑通 同步 -> 分析 -> 报告 的完整链路。"""

import pandas as pd
import pytest

from ftrade.advice import observations
from ftrade.analysis import build_report
from ftrade.config import load_config
from ftrade.gateway.mock import MockGateway
from ftrade.storage.db import Database
from ftrade.sync import SyncService


def test_end_to_end(tmp_path):
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    stats = SyncService(db, MockGateway(cfg), cfg).sync_all(full=True)

    assert stats["accounts"] == 1
    assert stats["deals"] > 0
    assert stats["positions"] > 0

    rep = build_report(db, cfg)
    assert rep["portfolio"]["holdings"] > 0
    assert rep["portfolio"]["market_value"] > 0
    assert rep["behavior"]["deal_count"] == stats["deals"]
    # Weights are rounded to 4 dp per holding, so the sum can drift by up to
    # 0.00005 per holding -- assert within that bound rather than exact equality.
    detail = rep["portfolio"]["holdings_detail"]
    total_w = sum(h["weight"] or 0 for h in detail)
    assert abs(total_w - 1) < 5e-5 * len(detail) + 1e-9

    obs = observations(rep, cfg)
    assert obs and all(o.level in ("info", "warn") for o in obs)
    db.close()


def test_incremental_sync_is_idempotent(tmp_path):
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    gw = MockGateway(cfg)
    svc = SyncService(db, gw, cfg)
    svc.sync_all(full=True)
    n1 = db.scalar("SELECT COUNT(*) FROM deals")
    svc.sync_all(full=False)
    assert db.scalar("SELECT COUNT(*) FROM deals") == n1
    db.close()


def test_big_ints_survive_the_json_boundary():
    from ftrade.web.app import _clean

    # Futu account ids are 18 digits -- past JavaScript's 2**53-1, where
    # JSON.parse silently rewrites the trailing digits. Synthetic on purpose:
    # any value above 2**53 exercises the path, and a real one has no place
    # in a public repository.
    acc = 123456789012345678
    out = _clean({"accounts": [{"acc_id": acc, "qty": 1200}], "nested": [[acc]]})

    assert out["accounts"][0]["acc_id"] == "123456789012345678"
    assert out["nested"][0][0] == "123456789012345678"
    assert out["accounts"][0]["qty"] == 1200  # small ints stay numeric


def _snapshot(**over):
    row = {
        "snap_date": "2026-09-10",
        "acc_id": 1,
        "currency": "HKD",
        "total_assets": 269701.08,
        "securities_assets": 269697.92,
        "cash": -195614.90,
        "market_val": 465312.82,
        "power": 12837.50,
        "risk_status": "LEVEL5",
    }
    row.update(over)
    return row


def test_account_equity_reports_leverage_in_the_requested_currency():
    import pandas as pd

    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    # Snapshots are stored in HKD; ask for the same figures in USD.
    fx = FX({"HKD": 1.0, "USD": 7.8}, "HKD").rebase("USD")
    eq = account_equity(pd.DataFrame([_snapshot()]), fx, "HKD")

    assert eq["total_assets"] == 34577.06
    assert eq["cash"] == -25078.83  # negative cash is a margin loan
    # Exposure is gross market value over net assets, NOT securities_assets --
    # Futu reports that as net securities equity, ~= total assets on margin.
    assert eq["gross_exposure"] == 1.7253
    assert eq["cash_ratio"] == -0.7253
    assert eq["is_leveraged"] is True
    assert eq["risk_status"] == "LEVEL5"


def test_account_equity_ignores_placeholder_risk_status():
    import pandas as pd

    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    rows = pd.DataFrame(
        [
            _snapshot(
                acc_id=2,
                total_assets=0,
                securities_assets=0,
                cash=0,
                market_val=0,
                power=0,
                risk_status="N/A",
            ),
            _snapshot(acc_id=1),
        ]
    )
    eq = account_equity(rows, FX({"HKD": 1.0}, "HKD"), "HKD")

    assert eq["risk_status"] == "LEVEL5"  # the empty account must not mask it
    assert eq["total_assets"] == 269701.08  # summed across accounts


def test_unleveraged_account_is_not_flagged():
    import pandas as pd

    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    eq = account_equity(
        pd.DataFrame([_snapshot(total_assets=1000.0, cash=200.0, market_val=800.0)]),
        FX({"HKD": 1.0}, "HKD"),
        "HKD",
    )
    assert eq["gross_exposure"] == 0.8
    assert eq["is_leveraged"] is False


def test_net_asset_weights_diverge_from_securities_weights_under_margin():
    from ftrade.analysis.equity import net_asset_weights

    holdings = [{"code": "US.TQQQ", "market_val_base": 51164.0}]
    out = net_asset_weights(holdings, net_assets=34577.06)

    assert out[0]["weight_of_net"] == 1.4797  # 148% of the money actually owned


def test_fee_summary_converts_and_breaks_down():
    import pandas as pd

    from ftrade.analysis.fees import fee_summary
    from ftrade.analysis.fx import FX

    rows = pd.DataFrame(
        [
            {
                "fee_amount": 3.04,
                "currency": "USD",
                "code": "US.TQQQ260911C75000",
                "create_time": "2026-09-08 10:00:00",
            },
            {
                "fee_amount": 2.05,
                "currency": "USD",
                "code": "US.TQQQ",
                "create_time": "2026-09-08 11:00:00",
            },
            {
                "fee_amount": 78.00,
                "currency": "HKD",
                "code": "HK.00700",
                "create_time": "2024-05-02 10:00:00",
            },
        ]
    )
    out = fee_summary(rows, FX({"HKD": 1.0, "USD": 7.8}, "HKD").rebase("USD"))

    assert out["base_currency"] == "USD"
    assert out["total"] == 15.09  # 3.04 + 2.05 + 78/7.8
    assert out["by_currency"] == {"HKD": 78.0, "USD": 5.09}  # raw, not converted
    assert out["by_year"] == {"2024": 10.0, "2026": 5.09}
    # Sorted by converted amount, so the HKD row leads once converted.
    assert out["top_symbols"][0] == {"code": "HK.00700", "fees": 10.0}
    # Option fees roll up to their underlying rather than to each contract:
    # the two US rows are one contract and its underlying, and they merge.
    assert out["top_symbols"][1] == {"code": "US.TQQQ", "fees": 5.09}


def test_fee_summary_is_safe_when_no_fees_are_synced():
    import pandas as pd

    from ftrade.analysis.fees import fee_summary
    from ftrade.analysis.fx import FX

    out = fee_summary(pd.DataFrame(), FX({"USD": 1.0}, "USD"))
    assert out["total"] == 0.0 and out["count"] == 0


def test_realized_net_of_fees_is_reported_separately():
    from ftrade.analysis.report import _with_net_of_fees

    bh = _with_net_of_fees({"realized_pnl": 9806.11}, {"total": 4806.13})

    assert bh["realized_pnl"] == 9806.11  # gross stays untouched
    assert bh["fees_total"] == 4806.13
    assert bh["realized_pnl_net"] == 4999.98


def test_symbol_pnl_adds_open_positions_to_realized():
    from ftrade.analysis.report import _merge_unrealized

    by_code = [
        {"code": "US.TQQQ", "pnl": 17480.53},
        {"code": "US.NVDA", "pnl": 10010.83},
    ]
    holdings = [
        {"code": "US.TQQQ", "pl_val_base": -6207.13},
        # An option's open P&L belongs to the stock it is written on.
        {"code": "US.TQQQ260911C75000", "pl_val_base": 294.00},
        # Held but never closed, so it has no realised row at all.
        {"code": "US.PDD", "pl_val_base": 500.0},
    ]
    out = {r["code"]: r for r in _merge_unrealized(by_code, holdings)}

    assert out["US.TQQQ"]["unrealized"] == -5913.13
    assert out["US.TQQQ"]["total"] == 11567.40
    assert out["US.NVDA"]["unrealized"] == 0.0  # nothing open
    assert out["US.PDD"] == {
        "code": "US.PDD",
        "pnl": 0.0,
        "unrealized": 500.0,
        "dividends": 0.0,
        "total": 500.0,
    }
    # Ranked by the combined figure, not by realised alone.
    assert [r["code"] for r in _merge_unrealized(by_code, holdings)][0] == "US.TQQQ"


def test_symbol_pnl_includes_dividends():
    """Futu's per-symbol figure is trade P&L minus fees plus dividends."""
    from ftrade.analysis.report import _merge_unrealized

    out = {
        r["code"]: r
        for r in _merge_unrealized(
            [{"code": "US.TQQQ", "pnl": 17480.53}],
            [{"code": "US.TQQQ", "pl_val_base": -6207.13}],
            {"US.TQQQ": 245.95, "US.KO": 30.0},
        )
    }
    assert out["US.TQQQ"]["dividends"] == 245.95
    assert out["US.TQQQ"]["total"] == round(17480.53 - 6207.13 + 245.95, 2)
    # A name only ever held for its dividend still gets a row.
    assert out["US.KO"]["total"] == 30.0


def test_cash_flow_direction_and_ticker_parsing():
    import pandas as pd

    from ftrade.analysis.cash import cash_summary, dividends_by_symbol, ticker_from_remark
    from ftrade.analysis.fx import FX

    assert ticker_from_remark("TQQQ 680.00000000 SHARES DIVIDENDS 0.17 USD PER SHARE") == "TQQQ"
    assert ticker_from_remark("") is None

    flows = pd.DataFrame(
        [
            {
                "cashflow_type": "Cash Dividend",
                "direction": "IN",
                "amount": 116.44,
                "currency": "USD",
                "clearing_date": "2026-06-30",
                "remark": "TQQQ 680.00000000 SHARES DIVIDENDS",
            },
            {
                "cashflow_type": "Dividend Tax",
                "direction": "OUT",
                "amount": 11.64,
                "currency": "USD",
                "clearing_date": "2026-06-30",
                "remark": "TQQQ 680.00000000 SHARES WITHHOLDING TAX",
            },
        ]
    )
    fx = FX({"USD": 1.0}, "USD")

    # An OUT row reported as a positive magnitude must still subtract.
    assert dividends_by_symbol(flows, fx, {"US.TQQQ"}) == {"US.TQQQ": 104.80}
    summary = cash_summary(flows, fx)
    assert summary["dividends"] == 116.44
    assert summary["dividend_tax"] == -11.64
    assert summary["total"] == 104.80


def test_equity_curve_converts_currency_per_row():
    """Snapshots are stored in whatever base_currency was configured at sync
    time. A currency change between syncs (or simply requesting a report in a
    different base than that config) must not silently mix currencies or
    display the wrong figures unconverted -- this is exactly what happened on
    the real dashboard: the chart showed raw HKD (~270K) beside cards showing
    USD (~34K), with no currency label to explain the mismatch.
    """
    import pandas as pd

    from ftrade.analysis.fx import FX
    from ftrade.analysis.metrics import equity_curve

    snaps = pd.DataFrame(
        [
            {"snap_date": "2026-09-10", "acc_id": 1, "currency": "HKD", "total_assets": 269701.08},
            {"snap_date": "2026-09-10", "acc_id": 2, "currency": "HKD", "total_assets": 0.0},
            {"snap_date": "2026-09-11", "acc_id": 1, "currency": "HKD", "total_assets": 259172.93},
        ]
    )
    fx = FX({"HKD": 1.0, "USD": 7.8}, "HKD").rebase("USD")
    curve = equity_curve(snaps, fx)

    # Not rounded here -- rounding happens when the report is serialized.
    assert curve.iloc[0]["total_assets"] == pytest.approx(269701.08 / 7.8)
    assert curve.iloc[1]["total_assets"] == pytest.approx(259172.93 / 7.8)

    # Without fx, the old (buggy) behaviour is preserved rather than silently
    # changed again -- callers must opt in by passing fx.
    raw = equity_curve(snaps, fx=None)
    assert raw.iloc[0]["total_assets"] == 269701.08


def test_turnover_converts_currency_before_summing():
    """The deals table has no currency column, so a mixed HK/US history would
    otherwise add HKD notional straight onto USD -- exactly the bug already
    fixed once for round-trip P&L (pnl.py), just not caught here until now.
    Quantified against real data: 25 of 75 months were affected, overstating
    total turnover across the account's history by over $1M (28%).
    """
    import pandas as pd

    from ftrade.analysis.fx import FX
    from ftrade.analysis.trades import behavior

    deals = pd.DataFrame(
        [
            {
                "code": "HK.00700",
                "trd_side": "SELL",
                "qty": 200,
                "price": 383.0,
                "currency": "HKD",
                "create_time": "2024-06-19 10:00:00",
            },
            {
                "code": "US.NVDA",
                "trd_side": "BUY",
                "qty": 10,
                "price": 120.0,
                "currency": "USD",
                "create_time": "2024-06-20 10:00:00",
            },
        ]
    )
    fx = FX({"HKD": 1.0, "USD": 7.8}, "HKD").rebase("USD")
    out = behavior(pd.DataFrame(), deals, fx=fx)

    # 200*383 HKD -> USD, plus 10*120 USD outright.
    expected = (200 * 383.0 / 7.8) + (10 * 120.0)
    assert out["turnover_by_month"]["2024-06"] == pytest.approx(expected, abs=0.01)


def test_account_equity_handles_a_currency_change_between_syncs():
    """If analysis.base_currency in config.yaml is changed and the tool is
    re-synced, older snapshot rows keep whatever currency they were written
    in. Summing raw values across accounts before converting once (the old
    approach) would silently misconvert any row using a different currency
    than the one passed in -- convert per row instead, using each row's own
    `currency` column.
    """
    import pandas as pd

    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    rows = pd.DataFrame(
        [
            _snapshot(acc_id=1, total_assets=100000.0, cash=0, market_val=100000.0),
            # A second account synced after the config's base_currency moved
            # to USD, still on the same snap_date.
            _snapshot(acc_id=2, currency="USD", total_assets=1000.0, cash=0, market_val=1000.0),
        ]
    )
    fx = FX({"HKD": 1.0, "USD": 7.8}, "HKD")  # base_currency requested: HKD
    eq = account_equity(rows, fx, "HKD")

    # 100,000 HKD + (1,000 USD -> 7,800 HKD) = 107,800, not 101,000.
    assert eq["total_assets"] == 107800.0


def test_quotable_codes_drops_expired_contracts_and_adds_their_underlyings():
    from datetime import date

    from ftrade.sync.service import quotable_codes

    codes = [
        "US.TQQQ",  # traded as stock
        "US.TQQQ250815C75000",  # expired contract: no quotes exist for it
        "US.QQQ260918C600000",  # live contract, and QQQ was never traded directly
        "HK.00700",
    ]
    out = quotable_codes(codes, as_of=date(2026, 9, 14))

    # The expired contract is gone; its underlying was already in the list.
    assert "US.TQQQ250815C75000" not in out
    # A live contract still quotes, so it stays.
    assert "US.QQQ260918C600000" in out
    # The underlying of an option only ever traded as an option gets pulled in,
    # which is what makes strike-versus-spot computable later.
    assert "US.QQQ" in out
    assert set(out) == {"US.TQQQ", "US.QQQ", "US.QQQ260918C600000", "HK.00700"}


def test_quotable_codes_keeps_plain_symbols_untouched():
    from datetime import date

    from ftrade.sync.service import quotable_codes

    codes = ["US.AAPL", "HK.00700", "US.SPY"]
    assert quotable_codes(codes, as_of=date(2026, 9, 14)) == ["HK.00700", "US.AAPL", "US.SPY"]


class _FlakyQuotes:
    """Gateway stub whose K-line fetch fails for a named set of symbols."""

    def __init__(self, dead: set[str]):
        self.dead = dead
        self.asked: list[str] = []

    def get_klines(self, code, start, end):
        self.asked.append(code)
        if code in self.dead:
            raise RuntimeError(f"获取 {code} 日线 失败：Unknown stock. {code.split('.')[-1]}")
        return pd.DataFrame(
            [
                {
                    "time_key": "2026-09-15 00:00:00",
                    "open": 1,
                    "high": 1,
                    "low": 1,
                    "close": 1,
                    "volume": 10,
                }
            ]
        )


def _svc(db, gw):
    from ftrade.config import load_config
    from ftrade.sync import SyncService

    return SyncService(db, gw, load_config())


def test_a_dead_symbol_is_dropped_only_after_repeated_failures(tmp_path):
    """One failure could be an OpenD hiccup; a streak is a delisting."""
    from ftrade.storage.db import Database
    from ftrade.sync.service import DEAD_CODE_FAILURES

    db = Database(tmp_path / "t.db")
    gw = _FlakyQuotes({"US.QTT"})
    svc = _svc(db, gw)

    for _ in range(DEAD_CODE_FAILURES):
        gw.asked.clear()
        svc.sync_klines(["US.TQQQ", "US.QTT"])
        assert "US.QTT" in gw.asked  # still being tried while under the threshold

    # Threshold reached: the dead symbol is no longer requested, the live one is.
    gw.asked.clear()
    svc.sync_klines(["US.TQQQ", "US.QTT"])
    assert gw.asked == ["US.TQQQ"]
    db.close()


def test_a_recovered_symbol_clears_its_failure_streak(tmp_path):
    from ftrade.storage.db import Database

    db = Database(tmp_path / "t.db")
    gw = _FlakyQuotes({"US.QTT"})
    svc = _svc(db, gw)
    svc.sync_klines(["US.QTT"])
    svc.sync_klines(["US.QTT"])

    gw.dead = set()  # it quotes again
    svc.sync_klines(["US.QTT"])

    from ftrade.storage import repo

    row = repo.quote_status(db).set_index("code").loc["US.QTT"]
    assert int(row["fail_count"]) == 0
    assert row["last_ok_at"]
    db.close()


def test_recording_an_outcome_keeps_the_other_timestamp(tmp_path):
    """upsert is INSERT OR REPLACE, so a partial write would blank the rest."""
    from ftrade.storage import repo
    from ftrade.storage.db import Database

    db = Database(tmp_path / "t.db")
    gw = _FlakyQuotes(set())
    svc = _svc(db, gw)

    svc.sync_klines(["US.QTT"])  # succeeds -> last_ok_at set
    gw.dead = {"US.QTT"}
    svc.sync_klines(["US.QTT"])  # now fails -> last_failed_at set

    row = repo.quote_status(db).set_index("code").loc["US.QTT"]
    assert row["last_ok_at"], "the earlier success must survive a later failure"
    assert row["last_failed_at"]
    assert int(row["fail_count"]) == 1
    assert "Unknown stock" in str(row["last_error"])
    db.close()


def test_drop_to_margin_call_matches_the_closed_form():
    from ftrade.analysis.equity import drop_to_margin_call

    # 2026-10-02, HKD: market value, net assets, margin-call line.
    assert drop_to_margin_call(458804, 299336, 183305.8) == pytest.approx(0.4212, abs=1e-4)
    assert drop_to_margin_call(1000, 1200, 400) is None  # no margin debt
    assert drop_to_margin_call(1000, 700, None) is None  # requirement not on record
    assert drop_to_margin_call(1000, 300, 400) == 0.0  # already below the line


def test_account_equity_carries_margin_fields_and_treats_missing_as_unknown():
    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    fx = FX({"HKD": 1.0}, "HKD")
    with_margin = account_equity(
        pd.DataFrame(
            [
                _snapshot(
                    maintenance_margin=180000.0,
                    margin_call_margin=180000.0,
                    initial_margin=200000.0,
                    exposure_level="MODERATE",
                )
            ]
        ),
        fx,
        "HKD",
    )
    assert with_margin["maintenance_margin"] == 180000.0
    assert with_margin["exposure_level"] == "MODERATE"
    assert with_margin["drop_to_margin_call"] is not None

    older = account_equity(pd.DataFrame([_snapshot()]), fx, "HKD")
    assert "maintenance_margin" not in older  # unknown, not 0
    assert older["drop_to_margin_call"] is None


def test_sync_records_margin_fields(tmp_path):
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    SyncService(db, MockGateway(cfg), cfg).sync_all(full=True)
    row = db.query(
        "SELECT maintenance_margin, margin_call_margin, exposure_level FROM account_snapshots"
    )
    db.close()
    assert row["maintenance_margin"].notna().all()
    assert (row["exposure_level"] == "SAFE").all()


def test_report_carries_this_year_and_this_month_regardless_of_range(tmp_path):
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    SyncService(db, MockGateway(cfg), cfg).sync_all(full=True)

    full = build_report(db, cfg)["to_date"]
    scoped = build_report(db, cfg, start="2021-01-01", end="2021-06-30")["to_date"]
    db.close()

    assert full == scoped  # today-relative, like equity
    assert full["year"]["since"] == full["as_of"][:4] + "-01-01"
    assert full["month"]["since"] == full["as_of"][:7] + "-01"
    for p in (full["year"], full["month"]):
        assert p["net"] == round(p["realized"] - p["fees"] + p["dividends"], 2)
    # A single day of snapshots has nothing before either period to start
    # from. The year is rebuilt from its opening holdings; the month, with no
    # month-end prices stored, is left absent rather than valued at year-end.
    nav = full["year"]["nav"]
    assert nav["method"] == "rebuilt"
    assert nav["start"] + nav["pnl"] == pytest.approx(nav["end"])
    assert full["month"]["nav"] is None


def test_sync_stores_year_end_closes_once(tmp_path):
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    svc = SyncService(db, MockGateway(cfg), cfg)
    svc.sync_all(full=True)

    first = db.query("SELECT * FROM year_end_prices")
    again = svc.sync_year_end_prices()
    db.close()

    assert again == 0  # already stored for that year
    assert not first.empty
    assert (first["close"] > 0).all()
    assert all(str(d).endswith("12-31") or str(d)[5:7] == "12" for d in first["close_date"])


def test_an_expired_contract_the_broker_still_lists_is_not_shown_as_held(tmp_path):
    # Futu keeps an expired contract in its position list for about a day
    # after booking its settlement; the holdings image showed it at -1 days.
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    SyncService(db, MockGateway(cfg), cfg).sync_all(full=True)
    snap_date, acc_id = db.query(
        "SELECT snap_date, acc_id FROM position_snapshots ORDER BY snap_date DESC LIMIT 1"
    ).iloc[0]
    expiry = pd.Timestamp(snap_date) - pd.Timedelta(days=1)
    code = f"US.TQQQ{expiry:%y%m%d}C85000"
    db.upsert(
        "position_snapshots",
        [
            {
                "snap_date": snap_date,
                "acc_id": int(acc_id),
                "code": code,
                "currency": "USD",
                "qty": -1.0,
                "market_val": -1.0,
            }
        ],
    )

    rep = build_report(db, cfg)
    db.close()

    assert code not in [h["code"] for h in rep["portfolio"]["holdings_detail"]]
    assert code not in [o["code"] for o in rep["options_monitor"]]


def test_long_options_count_toward_net_assets_but_not_toward_the_margin_check():
    # 2026-10-30, HKD: Futu called "危险" -- equity with loan value at or under
    # maintenance -- while net assets still stood 111k above it, because 7 long
    # PDD calls (no loan value) made up the difference. Futu asked for 1,064.
    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    snap = _snapshot(
        snap_date="2026-10-30",
        total_assets=253329.91,
        market_val=433575.95,
        maintenance_margin=142312.78,
        margin_call_margin=141844.93,
    )
    eq = account_equity(
        pd.DataFrame([snap]), FX({"HKD": 1.0}, "HKD"), "HKD", long_option_value=112312.75
    )
    assert eq["total_assets"] == 253329.91  # net assets are unchanged
    assert eq["equity_with_loan"] == pytest.approx(141017.16)
    assert eq["margin_cushion"] == pytest.approx(-1295.62)
    assert eq["drop_to_margin_call"] == 0.0


def test_without_long_options_the_margin_check_uses_net_assets():
    from ftrade.analysis.equity import account_equity
    from ftrade.analysis.fx import FX

    snap = _snapshot(maintenance_margin=180000.0, margin_call_margin=180000.0)
    eq = account_equity(pd.DataFrame([snap]), FX({"HKD": 1.0}, "HKD"), "HKD")
    assert eq["equity_with_loan"] == eq["total_assets"]
    assert eq["margin_cushion"] == pytest.approx(269701.08 - 180000.0)


class _LateLedgerGateway(MockGateway):
    """Futu posts a clearing date's ledger entries a day or two after that date."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.posted: dict[str, list[dict]] = {}

    def get_cash_flow(self, acc_id: int, clearing_date: str) -> pd.DataFrame:
        return pd.DataFrame(self.posted.get(clearing_date, []))


def test_cash_flow_posted_after_its_date_was_first_queried_is_still_stored(tmp_path):
    # The daily job queried 2026-10-01 before Futu had posted September's
    # margin interest there, so the checkpoint moved past it and the charge
    # was never stored.
    cfg = load_config()
    db = Database(tmp_path / "t.db")
    gw = _LateLedgerGateway(cfg)
    svc = SyncService(db, gw, cfg)

    svc.sync_cash_flows(1, "2026-10-01", end="2026-10-01")  # nothing posted yet
    gw.posted["2026-10-01"] = [
        {
            "cashflow_id": "618608",
            "clearing_date": "2026-10-01",
            "settlement_date": "2026-10-01",
            "currency": "USD",
            "cashflow_type": "Others",
            "cashflow_direction": "OUT",
            "cashflow_amount": -94.51,
            "cashflow_remark": "Interest In Sep.",
        }
    ]
    svc.sync_cash_flows(1, "2026-10-01", end="2026-10-02")
    stored = db.query("SELECT remark, amount FROM cash_flows")
    db.close()

    assert stored.to_dict("records") == [{"remark": "Interest In Sep.", "amount": -94.51}]


def test_report_carries_the_alert_trigger_when_configured(tmp_path):
    cfg = load_config()
    codes = MockGateway(cfg).get_positions(1)["code"].tolist()
    cfg.analysis.margin_rates = {c: {"initial": 0.5, "maintenance": 0.4} for c in codes}
    cfg.analysis.margin_alert = {"trigger": 0.03, "target": 0.05}
    db = Database(tmp_path / "t.db")
    SyncService(db, MockGateway(cfg), cfg).sync_all(full=True)
    alert = build_report(db, cfg)["margin_model"]["alert"]
    db.close()

    assert alert["triggered"] is False  # the mock account holds plenty of cash
    assert alert["trigger_fall"] > 0.03


def test_option_turnover_includes_the_contract_multiplier():
    from ftrade.analysis.trades import behavior

    deals = pd.DataFrame(
        [
            {
                "code": "US.TQQQ261113C57000",
                "trd_side": "SELL_SHORT",
                "qty": 1,
                "price": 2.5,
                "create_time": "2026-11-09 10:00:00",
            }
        ]
    )
    out = behavior(pd.DataFrame(), deals)
    assert out["turnover_by_month"]["2026-11"] == pytest.approx(250.0)
