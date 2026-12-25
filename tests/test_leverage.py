"""Leverage rule: trend/vol state, target and actual beta, and the mail cadence."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from ftrade import leverage_watch
from ftrade.analysis import leverage
from ftrade.analysis.fx import FX
from ftrade.config import load_config
from ftrade.gateway.mock import MockGateway
from ftrade.storage.db import Database
from ftrade.sync import SyncService

S = leverage.settings({"signal": "US.QQQ"})
RATES = {"US.TQQQ": {"initial": 0.5, "maintenance": 0.45, "beta": 3}, "US.QQQ": {}}
FX_USD = FX({"USD": 1.0}, "USD")


def _closes(values) -> pd.Series:
    days = pd.bdate_range("2025-01-01", periods=len(values))
    return pd.Series(values, index=days.strftime("%Y-%m-%d"))


def _flat_then(tail: list[float]) -> pd.Series:
    """200 closes at 100 with a small wiggle, then `tail`."""
    base = [100 + (0.5 if i % 2 else -0.5) for i in range(200)]
    return _closes(base + tail)


def test_settings_disabled_when_empty_and_merges_nested():
    assert leverage.settings({}) is None
    s = leverage.settings({"above": {"cap": 1.5}})
    assert s["above"] == {"vol_target": 0.30, "cap": 1.5}
    assert s["below"] == {"vol_target": 0.25, "cap": 1.25}


def test_state_needs_two_closes_past_the_band_to_switch():
    # One close 3% under the average: not confirmed, the previous state holds.
    st = leverage.market_state(_flat_then([101, 97]), prev_above=True, s=S)
    assert st["above"] is True and st["switched"] is False
    # Two closes beyond -1%: switches.
    st = leverage.market_state(_flat_then([97, 96]), prev_above=True, s=S)
    assert st["above"] is False and st["switched"] is True
    # Hovering within the band keeps whatever it was.
    st = leverage.market_state(_flat_then([99.6, 100.2]), prev_above=False, s=S)
    assert st["above"] is False and st["switched"] is False


def test_first_run_takes_the_side_of_the_average_without_a_switch():
    st = leverage.market_state(_flat_then([100.4, 100.3]), prev_above=None, s=S)
    assert st["above"] is True and st["switched"] is False


def test_state_none_without_enough_history():
    assert leverage.market_state(_closes([100.0] * 150), None, S) is None


def test_volatility_is_annualized_stdev_of_last_20_returns():
    rng = np.random.default_rng(0)
    r = rng.normal(0, 0.02, 260)
    closes = _closes(100 * np.cumprod(1 + r))
    st = leverage.market_state(closes, None, S)
    expected = pd.Series(r[-20:]).std() * np.sqrt(252)
    assert st["vol"] == pytest.approx(expected, rel=1e-6)


@pytest.mark.parametrize(
    ("above", "vol", "expected"),
    [(True, 0.20, 1.5), (True, 0.10, 2.0), (False, 0.44, 0.25 / 0.44), (False, 0.15, 1.25)],
)
def test_target_beta(above, vol, expected):
    assert leverage.target_beta(above, vol, S) == pytest.approx(expected)


def test_option_delta_limits():
    assert leverage.option_delta("CALL", 60, 50, 0, 0.5) == 1.0
    assert leverage.option_delta("CALL", 40, 50, 0, 0.5) == 0.0
    assert leverage.option_delta("PUT", 40, 50, 0, 0.5) == -1.0
    assert 0.45 < leverage.option_delta("CALL", 50, 50, 30 / 365, 0.6) < 0.6


def _holdings():
    return [
        {
            "code": "US.QQQ",
            "qty": 30,
            "last_price": 680.0,
            "currency": "USD",
            "market_val_base": 20400.0,
        },
        {
            "code": "US.TQQQ",
            "qty": 315,
            "last_price": 54.0,
            "currency": "USD",
            "market_val_base": 17010.0,
        },
        # Option rows in holdings are skipped; their exposure comes from `options`.
        {
            "code": "US.TQQQ261221C54000",
            "qty": -2,
            "last_price": 0.67,
            "currency": "USD",
            "market_val_base": -134.0,
        },
    ]


def test_actual_beta_counts_3x_etf_three_times_and_nets_short_calls():
    plain = leverage.actual_beta(_holdings(), [], 26400.0, RATES, FX_USD, 0.40)
    assert plain["beta"] == pytest.approx((20400 + 3 * 17010) / 26400)
    short = [
        {
            "code": "US.TQQQ261221C54000",
            "underlying": "US.TQQQ",
            "kind": "CALL",
            "direction": "SHORT",
            "qty": 2,
            "strike": 54.0,
            "days_to_expiry": 0,
            "underlying_price": 60.0,  # in the money at expiry: delta 1
        }
    ]
    hedged = leverage.actual_beta(_holdings(), short, 26400.0, RATES, FX_USD, 0.40)
    assert hedged["beta"] == pytest.approx(plain["beta"] - 3 * 200 * 60.0 / 26400)
    ev = {
        "settings": S,
        "state": {
            "date": "2026-12-16",
            "close": 680.0,
            "ma": 690.0,
            "gap": -0.0145,
            "vol": 0.4,
            "above": False,
            "switched": False,
        },
        "target": 0.5,
        "actual": hedged,
        "net_assets": 26400.0,
        "base": "USD",
        "fall_to_call": 0.3,
        "hint": [],
    }
    _, body = leverage_watch.compose(ev, [], datetime(2026, 12, 17, 8, 30))
    assert f"不计期权（期权到期或被行权前后会接近这个数）：{plain['beta']:.2f}x" in body


def test_actual_beta_none_without_net_assets():
    assert leverage.actual_beta(_holdings(), [], 0, RATES, FX_USD, 0.4) is None


def test_reduce_sells_the_3x_etf_first_then_the_plain_one():
    hint = leverage.rebalance_hint(2.69, 0.0, 26400.0, _holdings(), RATES, FX_USD, "US.QQQ")
    assert [h["code"] for h in hint] == ["US.TQQQ", "US.QQQ"]
    assert hint[0]["shares"] == 315  # all of it, capped at what is held
    assert hint[1]["shares"] == 30


def test_small_reduce_stays_in_tqqq_and_rounds_up():
    hint = leverage.rebalance_hint(2.0, 1.9, 10000.0, _holdings(), RATES, FX_USD, "US.QQQ")
    # 1,000 of index exposure / (54 * 3) per share = 6.2 -> 7 shares.
    assert hint == [{"code": "US.TQQQ", "side": "卖出", "shares": 7, "price": 54.0}]


def test_add_buys_the_signal_etf_even_when_not_held():
    hint = leverage.rebalance_hint(
        0.5, 1.5, 10000.0, _holdings()[1:2], RATES, FX_USD, "US.QQQ", signal_price=500.0
    )
    assert hint == [{"code": "US.QQQ", "side": "买入", "shares": 20, "price": 500.0}]


# ---------- the daily check against a synced mock account ----------


class Outbox:
    def __init__(self, fail=False):
        self.mails, self.fail = [], fail

    def __call__(self, to, user, subject, body, **kw):
        if self.fail:
            raise OSError("smtp down")
        self.mails.append((subject, body, kw))


def _cfg(**rule):
    cfg = load_config()
    cfg.analysis.margin_alert = {"email_to": "me@example.com", "smtp_user": "me@example.com"}
    cfg.analysis.leverage_rule = {"signal": "US.QQQ", **rule}
    return cfg


def _db(tmp_path, cfg, closes: list[float], last_day: date):
    db = Database(tmp_path / "main.db")
    SyncService(db, MockGateway(cfg), cfg).sync_all(full=True, with_klines=False)
    days = [last_day - timedelta(days=len(closes) - 1 - i) for i in range(len(closes))]
    with db.tx() as conn:
        conn.execute("DELETE FROM klines WHERE code = 'US.QQQ'")
    db.upsert(
        "klines",
        [
            {
                "code": "US.QQQ",
                "time_key": f"{d} 00:00:00",
                "close": c,
                "open": c,
                "high": c,
                "low": c,
                "volume": 0,
            }
            for d, c in zip(days, closes, strict=True)
        ],
    )
    return db


NOW = datetime(2026, 12, 17, 8, 30)
WED = date(2026, 12, 16)
FRI = date(2026, 12, 18)
CALM_UP = [100 * 1.001**i for i in range(260)]  # steady rise: above the average, low vol


def test_first_run_records_state_and_mails_on_drift(tmp_path):
    cfg = _cfg(drift=0.01)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    out = Outbox()
    assert (
        leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
        == 0
    )
    assert db.get_state("lev_rule_regime") == "above"
    assert len(out.mails) == 1 and "杠杆规则" in out.mails[0][0]
    assert "规则目标：均线上方 → min(2.00" in out.mails[0][1]
    # Same numbers again the same week: no second mail.
    assert (
        leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
        == 0
    )
    assert len(out.mails) == 1


def test_on_target_midweek_sends_only_the_recap(tmp_path):
    cfg = _cfg(drift=50)  # never drifts
    db = _db(tmp_path, cfg, CALM_UP, WED)
    out = Outbox()
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1
    subject, _body, kw = out.mails[0]
    assert subject.startswith("【ftrade·收盘】净资产")
    assert "cid:signal" in kw["html"] and "cid:equity" in kw["html"]
    assert set(kw["images"]) == {"signal", "equity"}


def test_close_mail_not_repeated_for_the_same_signal_date(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    out = Outbox()
    for _ in range(2):  # e.g. the Monday 08:30 run after Friday's session
        leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1


def test_friday_close_mail_has_the_week_line(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, FRI)
    out = Outbox()
    for _ in range(2):
        leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1 and out.mails[0][0].startswith("【ftrade·收盘】")


def test_equity_changes_map_tokyo_snapshots_to_their_session():
    # Snapshots carry the Tokyo date of the morning after the session; the
    # Saturday-to-Monday ones all hold Friday's close, and the last one wins.
    curve = [
        {"snap_date": "2026-12-12", "total_assets": 100.0},  # Fri 12-11 session
        {"snap_date": "2026-12-15", "total_assets": 104.0},  # Mon 12-14
        {"snap_date": "2026-12-18", "total_assets": 108.0},  # Thu 12-17
        {"snap_date": "2026-12-19", "total_assets": 109.0},  # Fri 12-18
        {"snap_date": "2026-12-21", "total_assets": 110.0},  # Fri 12-18, Monday re-sync
    ]
    day, week = leverage_watch.equity_changes(curve, "2026-12-18")
    assert day == pytest.approx(110 / 108 - 1)
    assert week == pytest.approx(110 / 100 - 1)
    day17, week17 = leverage_watch.equity_changes(curve, "2026-12-17")
    assert day17 is None  # 12-15 and 12-16 are missing
    assert week17 is None  # not a Friday
    assert leverage_watch.equity_changes([], "2026-12-18") == (None, None)
    # A missing session in between: no "today" figure rather than a mislabelled one.
    gap = [curve[1], curve[4]]  # 12-14 then 12-18
    assert leverage_watch.equity_changes(gap, "2026-12-18")[0] is None


def test_partial_sync_banner(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    db.set_state("last_sync_status", "partial")
    out = Outbox()
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert "数据可能不完整" in out.mails[0][2]["html"]


def test_regime_switch_mails_and_names_the_cross(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    db.set_state("lev_rule_regime", "below")
    out = Outbox()
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1 and "站上 200 日均线" in out.mails[0][0]
    assert db.get_state("lev_rule_regime") == "above"


def test_failed_send_records_nothing_so_the_next_run_retries(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    db.set_state("lev_rule_regime", "below")
    rc = leverage_watch.run_leverage_check(
        cfg, db, NOW, sender=Outbox(fail=True), log_path=tmp_path / "l.log"
    )
    assert rc == 1
    assert db.get_state("lev_rule_regime") == "below"
    out = Outbox()
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1


def test_dry_run_prints_and_writes_no_state(tmp_path):
    cfg = _cfg(drift=0.01)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    printed, out = [], Outbox()
    leverage_watch.run_leverage_check(
        cfg, db, NOW, sender=out, dry_run=True, echo=printed.append, log_path=tmp_path / "l.log"
    )
    assert out.mails == [] and len(printed) == 1
    assert db.get_state("lev_rule_regime") is None
    line = (tmp_path / "l.log").read_text(encoding="utf-8").strip()
    assert "演练，会发信 drift" in line and "| 发信" not in line


def test_real_run_logs_the_mail_it_sent(tmp_path):
    cfg = _cfg(drift=0.01)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=Outbox(), log_path=tmp_path / "l.log")
    assert "| 发信 drift" in (tmp_path / "l.log").read_text(encoding="utf-8")


def test_disabled_without_config(tmp_path):
    cfg = _cfg()
    cfg.analysis.leverage_rule = {}
    db = _db(tmp_path, cfg, CALM_UP, WED)
    out = Outbox()
    assert (
        leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
        == 0
    )
    assert out.mails == []


# ---------- milestone cap, covered calls, assignments ----------


def test_milestone_switches_to_the_calmer_profile_only_once_reached():
    same, switched = leverage.milestone_profile(S, {"reached": False})
    assert same is S and not switched
    calm, switched = leverage.milestone_profile(S, {"reached": True})
    assert switched
    assert calm["above"] == {"vol_target": 0.30, "cap": 2.0}
    assert calm["below"] == {"vol_target": 0.15, "cap": 0.75}
    # Reached once is enough: a later fall below the milestone changes nothing.
    again, switched = leverage.milestone_profile(S, {"reached": False}, latched=True)
    assert switched and again == calm
    off = leverage.settings({"at_milestone": None})
    assert leverage.milestone_profile(off, {"reached": True}) == (off, False)


def test_mail_names_the_profile_before_and_after_the_milestone():
    before = {"settings": S, "milestone": {"target": 50000, "progress_pct": 53.1}}
    (line,) = leverage_watch._milestone_lines(before)
    assert "53.1%" in line and "min(2.00, 30%" in line and "min(0.75, 15%" in line
    calm, _ = leverage.milestone_profile(S, {"reached": True})
    after = {"settings": calm, "milestone": {"target": 50000}, "at_milestone": True}
    (line,) = leverage_watch._milestone_lines(after)
    assert "已达" in line and "min(2.00, 30%" in line


def test_at_milestone_merges_partial_overrides():
    s = leverage.settings({"at_milestone": {"below": {"cap": 0.5}}})
    assert s["at_milestone"]["below"] == {"vol_target": 0.15, "cap": 0.5}
    assert "above" not in s["at_milestone"]  # the above-average line stays as it is
    s = leverage.settings({"at_milestone": {"above": {"vol_target": 0.2, "cap": 1.5}}})
    calm, _ = leverage.milestone_profile(s, {"reached": True})
    assert calm["above"] == {"vol_target": 0.2, "cap": 1.5}


def _short_call(qty=2, strike=54.0, itm=False):
    return {
        "code": "US.TQQQ261221C54000",
        "underlying": "US.TQQQ",
        "kind": "CALL",
        "direction": "SHORT",
        "qty": qty,
        "strike": strike,
        "days_to_expiry": 1,
        "is_itm": itm,
    }


def test_covered_call_shares_split_into_planned_reduction_and_excess():
    sell = [{"code": "US.TQQQ", "side": "卖出", "shares": 150, "price": 54.0}]
    (row,) = leverage.covered_calls([_short_call()], sell)
    assert (row["shares"], row["reducible"], row["excess"]) == (200, 150, 50)
    (row,) = leverage.covered_calls([_short_call()], [])  # rule wants no reduction
    assert row["excess"] == 200


def _deal(code, side, qty, price, t):
    return {"code": code, "trd_side": side, "qty": qty, "price": price, "create_time": t}


def test_assignment_is_a_zero_buy_back_beside_a_sale_at_the_strike():
    deals = pd.DataFrame(
        [
            _deal("US.TQQQ261218C50000", "BUY_BACK", 2, 0.0, "2026-12-19 02:05:53"),
            _deal("US.TQQQ", "SELL", 200, 50.0, "2026-12-19 02:05:53"),
            # A paid buy-back is not an assignment, nor is an ordinary sale.
            _deal("US.TQQQ261218C49000", "BUY_BACK", 1, 0.35, "2026-12-18 10:00:00"),
            _deal("US.TQQQ", "SELL", 25, 54.1, "2026-12-18 10:01:00"),
        ]
    )
    assert leverage.assignments(deals) == [
        {
            "code": "US.TQQQ",
            "option": "US.TQQQ261218C50000",
            "shares": 200,
            "price": 50.0,
            "time": "2026-12-19 02:05:53",
        }
    ]


def test_an_assignment_mails_once_with_the_rebuy_verdict(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    db.upsert(
        "deals",
        [
            {
                "deal_id": "a1",
                "acc_id": 1,
                "code": "US.TQQQ261211C50000",
                "trd_side": "BUY_BACK",
                "qty": 1,
                "price": 0.0,
                "create_time": "2026-12-15 02:05:53",
            },
            {
                "deal_id": "a2",
                "acc_id": 1,
                "code": "US.TQQQ",
                "trd_side": "SELL",
                "qty": 100,
                "price": 50.0,
                "create_time": "2026-12-15 02:05:54",
            },
        ],
    )
    out = Outbox()
    for _ in range(2):
        leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1
    subject, body, _kw = out.mails[0]
    assert "TQQQ 被行权卖出 100 股" in subject and "【被行权】" in body
    assert db.get_state(leverage_watch.ASSIGN_KEY) >= "2026-12-15 02:05:54"


# ---------- the call sleeve: a written-off bet kept out of the rule ----------


def _long_call(code="US.QQQ271217C800000", dte=361, entry=29.44, current=31.0):
    return {
        "code": code,
        "underlying": "US.QQQ",
        "kind": "CALL",
        "direction": "LONG",
        "qty": 1,
        "strike": 800.0,
        "days_to_expiry": dte,
        "underlying_price": 680.0,
        "entry_price": entry,
        "current_price": current,
    }


def test_sleeve_takes_long_qqq_calls_and_leaves_short_calls_to_the_rule():
    short = {**_short_call(), "underlying": "US.TQQQ"}
    put = {**_long_call(), "kind": "PUT"}
    rule, sleeve = leverage.split_sleeve([_long_call(), short, put], S)
    assert [o["code"] for o in sleeve] == ["US.QQQ271217C800000"]
    assert short in rule and put in rule
    off = leverage.settings({"sleeve": None})
    assert leverage.split_sleeve([_long_call()], off) == ([_long_call()], [])


def test_sleeve_summary_values_cost_delta_and_roll_window():
    sl = leverage.sleeve_summary([_long_call()], RATES, FX_USD, 0.22, S)
    (row,) = sl["rows"]
    assert row["cost"] == pytest.approx(2944.0) and row["value"] == pytest.approx(3100.0)
    assert row["multiple"] == pytest.approx(3100 / 2944)
    assert 0.2 < row["delta"] < 0.45 and not row["roll_due"]
    assert sl["exposure"] == pytest.approx(100 * row["delta"] * 680.0)
    late = leverage.sleeve_summary([_long_call(dte=80)], RATES, FX_USD, 0.22, S)
    assert late["rows"][0]["roll_due"]
    assert leverage.sleeve_summary([], RATES, FX_USD, 0.22, S) is None


def _sleeve_ev(dte=361, reached=False):
    sl = leverage.sleeve_summary([_long_call(dte=dte)], RATES, FX_USD, 0.22, S)
    actual = leverage.actual_beta(_holdings(), [], 26400.0 - sl["value"], RATES, FX_USD, 0.22)
    return {
        "settings": S,
        "state": {
            "date": "2026-12-16",
            "close": 680.0,
            "ma": 690.0,
            "gap": -0.0145,
            "vol": 0.22,
            "above": False,
            "switched": False,
        },
        "target": actual["beta"],
        "actual": actual,
        "net_assets": 26400.0,
        "net_rule": 26400.0 - sl["value"],
        "sleeve": sl,
        "total_beta": (actual["exposure"] + sl["exposure"]) / 26400.0,
        "base": "USD",
        "fall_to_call": 0.6,
        "hint": [],
        "milestone": {"target": 50000, "progress_pct": 52.8, "reached": reached},
    }


def test_sleeve_mails_once_at_the_roll_window_and_weekly_at_the_milestone(tmp_path):
    db = Database(tmp_path / "s.db")
    assert leverage_watch.due_events(_sleeve_ev(), db) == []
    (roll,) = leverage_watch.due_events(_sleeve_ev(dte=85), db)
    assert roll["kind"] == "sleeve_roll"
    db.set_state(roll["key"], roll["value"])
    assert leverage_watch.due_events(_sleeve_ev(dte=60), db) == []  # once per contract
    (goal,) = leverage_watch.due_events(_sleeve_ev(reached=True), db)
    assert goal["kind"] == "sleeve_goal"
    subject, _ = leverage_watch.compose(_sleeve_ev(reached=True), [goal], NOW)
    assert "可以考虑卖出锁定" in subject


def test_mail_shows_the_sleeve_apart_from_the_rule():
    ev = _sleeve_ev()
    _, body = leverage_watch.compose(ev, [], NOW)
    assert "其中看涨期权 3,100 USD（单独一部分）；规则按其余 23,300 USD 计算杠杆" in body
    assert "【看涨期权（单独一部分，不计入规则）】" in body
    assert "QQQ271217C800000 × 1：成本 2,944 USD，现值 3,100 USD（1.05 倍）" in body
    assert f"含看涨期权的总指数杠杆：{ev['total_beta']:.2f}x" in body
    assert "离到期不到 90 天" in body


def test_fall_to_call_alerts_only_when_a_floor_is_configured(tmp_path):
    db = Database(tmp_path / "f.db")
    ev = {**_sleeve_ev(), "fall_to_call": 0.14}
    assert leverage_watch.due_events(ev, db) == []  # off by default: the rule alone
    _, body = leverage_watch.compose(ev, [], NOW)
    assert "离追保（指数再跌）：14.0%\n" in body
    ev["settings"] = {**S, "min_fall_to_call": 0.25}
    (fall,) = leverage_watch.due_events(ev, db)
    assert fall["kind"] == "fall"
    subject, body = leverage_watch.compose(ev, [fall], NOW)
    assert "低于底线 25.0%" in subject
    assert "离追保（指数再跌）：14.0%（底线 25.0%）" in body


# ---------- evaluate from inputs, and the switch preview ----------


def test_evaluate_from_matches_evaluate_on_the_mock_db(tmp_path):
    from ftrade.analysis import build_report
    from ftrade.storage import repo

    cfg = _cfg()
    db = _db(tmp_path, cfg, CALM_UP, WED)
    kl = repo.klines(db, "US.QQQ")
    closes = pd.Series(kl["close"].to_numpy(), index=kl["time_key"].astype(str).str[:10])
    rep = build_report(db, cfg, base="USD")
    got = leverage_watch.evaluate_from(cfg, closes, None, rep, repo.deals(db), None)
    want = leverage_watch.evaluate(cfg, db)
    assert got.keys() == want.keys()
    for k in want:
        assert got[k] == want[k], k


def _flat_closes(n=200, px=100.0, yesterday=None, today=100.0):
    vals = [px] * (n - 1)
    if yesterday is not None:
        vals[-1] = yesterday
    vals.append(today)
    return pd.Series(vals, index=[f"d{i:03d}" for i in range(n)])


def test_switch_preview_price_puts_today_exactly_on_the_band():
    p = leverage.switch_preview(_flat_closes(), False, S)
    assert p["side"] == "above"
    assert p["price"] == pytest.approx(1.01 * 199 * 100 / (200 - 1.01))
    assert p["days_left"] == 2
    assert p["target_after"] == pytest.approx(leverage.target_beta(True, p["vol"], S))
    # The price really is the band edge: today at that close sits at +1.00%.
    c = _flat_closes(today=p["price"])
    assert c.iloc[-1] / c.mean() - 1 == pytest.approx(0.01)


def test_switch_preview_counts_yesterday_already_past_the_band():
    p = leverage.switch_preview(_flat_closes(n=260, yesterday=103.0), False, S)
    assert p["days_left"] == 1


def test_switch_preview_from_above_looks_at_the_lower_band():
    p = leverage.switch_preview(_flat_closes(), True, S)
    assert p["side"] == "below"
    assert p["price"] == pytest.approx(0.99 * 199 * 100 / (200 - 0.99))


def test_assignment_seen_after_the_close_mail_waits_for_the_next_one(tmp_path):
    cfg = _cfg(drift=50)
    db = _db(tmp_path, cfg, CALM_UP, WED)
    # Mock deals are dated relative to today; one newer than the assignment
    # below would already have moved the "seen" mark past it.
    with db.tx() as conn:
        conn.execute("DELETE FROM deals WHERE create_time >= '2026-12-16'")
    out = Outbox()
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    db.upsert(
        "deals",
        [
            {
                "deal_id": "a1",
                "acc_id": 1,
                "code": "US.TQQQ261211C50000",
                "trd_side": "BUY_BACK",
                "qty": 1,
                "price": 0.0,
                "create_time": "2026-12-16 23:05:53",
            },
            {
                "deal_id": "a2",
                "acc_id": 1,
                "code": "US.TQQQ",
                "trd_side": "SELL",
                "qty": 100,
                "price": 50.0,
                "create_time": "2026-12-16 23:05:54",
            },
        ],
    )
    # Same signal date (the Monday 08:30 run): no mail, and the assignment
    # must still be there for the next session's mail.
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=out, log_path=tmp_path / "l.log")
    assert len(out.mails) == 1
    assert leverage_watch.evaluate(cfg, db)["assigned"]


# ---------- rule v2: buy order, covered shares, expiry clock, sticky milestone ----------

NY = ZoneInfo("America/New_York")
EXPIRY_MORNING = datetime(2026, 12, 21, 9, 40, tzinfo=NY)
EXPIRY_EVENING = datetime(2026, 12, 21, 16, 30, tzinfo=NY)


def _expiring_call(spot=54.67, qty=2):
    return {
        **_short_call(qty=qty, itm=spot > 54.0),
        "expiry": "2026-12-21",
        "days_to_expiry": -1,  # the Tokyo date is already past it
        "underlying_price": spot,
    }


def test_option_counts_by_delta_until_the_new_york_close_on_expiry_day():
    def delta(now, spot=54.67):
        got = leverage.actual_beta(
            _holdings(), [_expiring_call(spot)], 26400.0, RATES, FX_USD, 0.44, now=now
        )
        return got["parts"][-1]["delta"]

    assert 0.5 < delta(EXPIRY_MORNING) < 0.8  # near the money, undecided
    assert delta(EXPIRY_EVENING) == 1.0
    assert delta(EXPIRY_EVENING, spot=53.0) == 0.0


def test_add_fills_the_signal_to_net_assets_then_buys_the_3x_etf():
    # 10,000 net, 6,000 of QQQ held: 4,000 of room, the other 6,000 through TQQQ.
    held = [{"code": "US.QQQ", "qty": 12, "last_price": 500.0, "currency": "USD"}]
    kw = {"signal_price": 500.0, "leveraged": "US.TQQQ"}
    args = (10000.0, held, RATES, FX_USD, "US.QQQ")
    hint = leverage.rebalance_hint(0.6, 1.6, *args, prices={"US.TQQQ": 50.0}, **kw)
    assert [(h["code"], h["side"], h["shares"]) for h in hint] == [
        ("US.QQQ", "买入", 8),
        ("US.TQQQ", "买入", 40),
    ]
    # Within the room: QQQ alone.
    hint = leverage.rebalance_hint(0.6, 0.9, *args, prices={"US.TQQQ": 50.0}, **kw)
    assert [(h["code"], h["shares"]) for h in hint] == [("US.QQQ", 6)]
    # No TQQQ price: the leg is named, never dropped in silence.
    hint = leverage.rebalance_hint(0.6, 1.6, *args, **kw)
    assert hint[-1]["code"] == "US.TQQQ" and hint[-1]["shares"] is None
    assert "缺少现价" in leverage_watch.hint_text(hint[-1])


def test_cut_leaves_shares_that_cover_an_open_call():
    args = (26400.0, _holdings(), RATES, FX_USD, "US.QQQ")
    call = _expiring_call()
    hint = leverage.rebalance_hint(2.5, 0.6, *args, options=[call], now=EXPIRY_MORNING)
    # 310 wanted of 315 held, 200 cover the calls: 115 can go, and QQQ is not
    # sold in place of the other 195.
    assert [(h["code"], h["shares"], h["locked"]) for h in hint] == [("US.TQQQ", 115, 195)]
    assert "买回" in leverage_watch.hint_text(hint[0])
    (row,) = leverage.covered_calls([call], hint)
    assert row["reducible"] == 200  # assignment would still be the planned reduction
    # Expired, closing price unknown: still held back.
    hint = leverage.rebalance_hint(2.5, 0.6, *args, options=[call], now=EXPIRY_EVENING)
    assert (hint[0]["shares"], hint[0]["locked"]) == (115, 195)
    # Expired in the money: those 200 are as good as sold, the rest comes from QQQ.
    call = {**call, "settle_price": 54.19}
    hint = leverage.rebalance_hint(1.4, 0.6, *args, options=[call], now=EXPIRY_EVENING)
    assert [h["code"] for h in hint] == ["US.TQQQ", "US.QQQ"]
    assert hint[0]["shares"] == 115 and "locked" not in hint[0]
    # Expired worthless: nothing is tied up.
    otm = {**_expiring_call(spot=53.0), "settle_price": 53.0}
    hint = leverage.rebalance_hint(2.6, 0.6, *args, options=[otm], now=EXPIRY_EVENING)
    assert hint[0]["shares"] == 315


def test_milestone_stays_on_after_net_assets_fall_back(tmp_path):
    cfg = _cfg(drift=50)
    cfg.analysis.net_asset_milestone = {"amount": 1, "currency": "USD"}
    db = _db(tmp_path, cfg, CALM_UP, WED)
    log = tmp_path / "l.log"
    leverage_watch.run_leverage_check(
        cfg, db, NOW, sender=Outbox(), dry_run=True, echo=lambda _: None, log_path=log
    )
    assert db.get_state(leverage_watch.MILESTONE_KEY) is None  # a dry run records nothing
    # Recorded even when the mail fails: the switch must not depend on SMTP.
    leverage_watch.run_leverage_check(cfg, db, NOW, sender=Outbox(fail=True), log_path=log)
    assert db.get_state(leverage_watch.MILESTONE_KEY)
    cfg.analysis.net_asset_milestone = {"amount": 1e12, "currency": "USD"}
    ev = leverage_watch.evaluate(cfg, db)
    assert ev["at_milestone"] and ev["settings"]["below"]["cap"] == 0.75


def test_sync_asks_for_the_3x_etf_klines_even_when_not_held(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg, CALM_UP, WED)
    asked = []

    class Spy(MockGateway):
        def get_klines(self, code, start, end):
            asked.append(code)
            return super().get_klines(code, start, end)

    with db.tx() as conn:
        conn.execute("DELETE FROM position_snapshots")
        conn.execute("DELETE FROM deals")
    SyncService(db, Spy(cfg), cfg).sync_klines()
    assert {"US.QQQ", "US.TQQQ"} <= set(asked)


def test_exercise_goes_by_the_expiry_close_not_the_after_hours_mark():
    # Closed at 54.19, marked 53.98 after hours: the 54 call is exercised.
    call = _expiring_call(spot=53.98)
    none = pd.DataFrame(columns=["code", "trd_side", "qty", "price", "create_time"])
    asked = []

    def close_on(code, day):
        asked.append((code, day))
        return 54.19

    (got,) = leverage.settle_expired([call], none, close_on, EXPIRY_EVENING)
    assert asked == [("US.TQQQ", "2026-12-21")]
    assert got["is_itm"] and got["settle_price"] == 54.19
    beta = leverage.actual_beta(
        _holdings(), [got], 26400.0, RATES, FX_USD, 0.44, now=EXPIRY_EVENING
    )
    assert beta["parts"][-1]["delta"] == 1.0
    # Before the close the option is left alone.
    assert leverage.settle_expired([call], none, close_on, EXPIRY_MORNING) == [call]
    # Already booked, though the broker still lists it: counted once, in the shares.
    booked = pd.DataFrame([_deal(call["code"], "BUY_BACK", 2, 0.0, "2026-12-22 02:05:54")])
    assert leverage.settle_expired([call], booked, close_on, EXPIRY_EVENING) == []


def test_close_run_keeps_shares_of_a_call_that_expired_overnight(tmp_path):
    cfg = _cfg(drift=0.01, above={"cap": 0.1})
    cfg.analysis.margin_rates = RATES
    db = _db(tmp_path, cfg, CALM_UP, date(2026, 12, 21))
    snap = "2026-12-22"  # the Tokyo morning after the expiry session
    with db.tx() as conn:
        conn.execute("DELETE FROM position_snapshots")
        conn.execute("DELETE FROM deals")
        conn.execute(
            "DELETE FROM account_snapshots WHERE acc_id != (SELECT MIN(acc_id) FROM account_snapshots)"
        )
        conn.execute(
            "UPDATE account_snapshots SET snap_date = ?, currency = 'USD', total_assets = 26500",
            (snap,),
        )
        conn.execute("UPDATE sync_state SET value = ? WHERE key LIKE 'positions_date:%'", (snap,))
        acc = conn.execute("SELECT acc_id FROM account_snapshots LIMIT 1").fetchone()[0]
        for code, qty, price in (("US.TQQQ", 500, 53.98), ("US.TQQQ261221C54000", -2, 0.01)):
            conn.execute(
                "INSERT INTO position_snapshots (snap_date, acc_id, code, position_side,"
                " currency, qty, nominal_price, cost_price, market_val, synced_at)"
                " VALUES (?, ?, ?, ?, 'USD', ?, ?, 0.2, ?, ?)",
                (snap, acc, code, "LONG" if qty > 0 else "SHORT", qty, price, qty * price, snap),
            )
        conn.execute("DELETE FROM klines WHERE code = 'US.TQQQ'")
        conn.execute(
            "INSERT INTO klines (code, time_key, close) VALUES ('US.TQQQ', '2026-12-21 00:00:00', 54.19)"
        )
    ev = leverage_watch.evaluate(cfg, db, now=datetime(2026, 12, 21, 18, 30, tzinfo=NY))
    (call,) = [p for p in ev["actual"]["parts"] if p["code"] == "US.TQQQ261221C54000"]
    assert call["delta"] == 1.0
    (sell,) = [h for h in ev["hint"] if h["code"] == "US.TQQQ"]
    # 500 listed, but 200 are gone already: never more than the other 300.
    assert sell["side"] == "卖出" and sell["shares"] == 284
