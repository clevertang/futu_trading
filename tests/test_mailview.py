"""HTML renderers for the open and close mails."""

from datetime import date, datetime

from ftrade import leverage_watch, mailview
from ftrade.analysis import leverage

S = leverage.settings({"signal": "US.QQQ"})
NOW = datetime(2026, 12, 21, 23, 40)


def _ev(actual=2.59, target=0.56, hint=None, net=26893.0, **extra):
    act = (
        None
        if actual is None
        else {
            "beta": actual,
            "exposure": actual * net,
            "parts": [
                {"code": "US.TQQQ", "beta": 3, "beta_contribution": actual - 0.76},
                {"code": "US.QQQ", "beta": 1, "beta_contribution": 0.76},
            ],
        }
    )
    ev = {
        "settings": S,
        "state": {
            "date": "2026-12-21",
            "close": 680.1,
            "ma": 685.17,
            "gap": -0.0074,
            "vol": 0.444,
            "above": False,
            "switched": False,
        },
        "target": target,
        "actual": act,
        "net_assets": net,
        "net_rule": net,
        "sleeve": None,
        "total_beta": None,
        "base": "USD",
        "fall_to_call": 0.142,
        "hint": [{"code": "US.TQQQ", "side": "卖出", "shares": 120, "price": 54.67}]
        if hint is None
        else hint,
        "at_milestone": False,
        "milestone": {"target": 50000, "progress_pct": 53.8, "reached": False},
        "covered_calls": [],
        "assigned": [],
        "equity_curve": [],
    }
    ev.update(extra)
    return ev


PREVIEW = {"side": "above", "price": 692.0, "days_left": 2, "target_after": 0.9, "vol": 0.444}
QUOTE = {"last_price": 680.1, "prev_close": 676.72}


def test_open_reduce_subject_and_orange_banner():
    subject, html, text = mailview.render_open(_ev(), PREVIEW, QUOTE, [], NOW)
    assert subject == "【ftrade·开盘】减仓 TQQQ 约 120 股｜目标 0.56x / 实际 2.59x"
    assert "#f97316" in html and "cid:signal" in html
    assert "<style" not in html and "<svg" not in html
    assert "不是交易建议" in html and "不是交易建议" in text


def test_open_add_is_blue():
    ev = _ev(
        actual=0.2,
        target=0.9,
        hint=[{"code": "US.QQQ", "side": "买入", "shares": 9, "price": 680.0}],
    )
    subject, html, _ = mailview.render_open(ev, PREVIEW, QUOTE, [], NOW)
    assert subject.startswith("【ftrade·开盘】加仓 QQQ 约 9 股")
    assert "#3b82f6" in html


def test_open_hold_when_within_drift():
    subject, html, _ = mailview.render_open(_ev(actual=0.7, hint=[]), PREVIEW, QUOTE, [], NOW)
    assert subject == "【ftrade·开盘】不动｜目标 0.56x / 实际 0.70x"
    assert "#6b7280" in html


def test_open_lists_an_in_the_money_option_expiring_today():
    exp = [
        {
            "code": "US.TQQQ261221C54000",
            "underlying": "US.TQQQ",
            "shares": 200,
            "strike": 54.0,
            "days_to_expiry": 0,
            "is_itm": True,
            "reducible": 120,
            "excess": 80,
        }
    ]
    _, html, _ = mailview.render_open(_ev(), PREVIEW, QUOTE, exp, NOW)
    assert "TQQQ261221C54000" in html and "200 股" in html and "价内" in html


def test_switch_preview_copy():
    _, html, _ = mailview.render_open(_ev(), PREVIEW, QUOTE, [], NOW)
    assert "收盘若≥ 692.00，连续 2 天就切到均线上方，目标变为 0.90x" in html


def test_renderers_survive_unknown_net_assets():
    ev = _ev(actual=None, hint=[], net=None)
    s1, h1, _ = mailview.render_open(ev, PREVIEW, QUOTE, [], NOW)
    s2, h2, _ = mailview.render_close(ev, [], None, None, NOW)
    assert s1 and s2 and "—" in h1 and "—" in h2


def test_close_recap_subject_and_text_part_is_compose_body():
    ev = _ev()
    subject, html, text = mailview.render_close(ev, [], 0.012, None, NOW)
    assert subject == "【ftrade·收盘】净资产 26,893（+1.2%）｜实际 2.59x / 目标 0.56x"
    assert text == leverage_watch.compose(ev, [], NOW)[1]
    assert "cid:signal" in html and "cid:equity" in html


def test_close_event_subject_unchanged():
    ev = _ev()
    events = [{"kind": "regime", "key": "k", "value": "v"}]
    subject, html, _ = mailview.render_close(ev, events, 0.0, None, NOW)
    assert subject == leverage_watch.compose(ev, events, NOW)[0]


def test_close_friday_week_line():
    _, html, _ = mailview.render_close(_ev(), [], 0.01, -0.034, NOW)
    assert "本周 -3.4%" in html


def test_dynamic_text_is_escaped():
    ev = _ev(hint=[{"code": "US.<b>", "side": "卖出", "shares": 1, "price": 1.0}])
    _, html, _ = mailview.render_open(ev, PREVIEW, QUOTE, [], NOW)
    assert "<b>" not in html


def test_unknown_net_assets_is_not_read_as_hold():
    ev = _ev(actual=None, hint=[], net=None)
    subject, html, _ = mailview.render_open(ev, PREVIEW, QUOTE, [], NOW)
    assert subject == "【ftrade·开盘】算不出｜目标 0.56x / 实际 —"
    assert "不动" not in subject and "不动" not in html
    assert "今晚：算不出" in html


def test_open_says_when_the_shares_to_sell_cover_a_call():
    locked = {"code": "US.TQQQ", "side": "卖出", "shares": 0, "price": 54.0, "locked": 200}
    subject, html, text = mailview.render_open(_ev(hint=[locked]), PREVIEW, QUOTE, [], NOW)
    assert "减仓 TQQQ｜" in subject  # no "约 0 股"
    assert "先买回才能卖" in html and "先买回才能卖" in text


def _reviewed(session="2027-01-05", when="2027-01-05", **kw):
    """An evaluation for `session` with a review date the owner set for `when`."""
    ev = _ev(**kw)
    ev["settings"] = leverage.settings(
        {"review": {"date": when, "note": "圣诞窗口结束，按规则减仓"}}
    )
    ev["state"] = {**ev["state"], "date": session}
    return ev


def test_open_flags_the_review_date_in_subject_banner_and_text():
    subject, html, text = mailview.render_open(_reviewed(), PREVIEW, QUOTE, [], NOW)
    assert subject == "【ftrade·开盘】约定日到了｜减仓 TQQQ 约 120 股｜目标 0.56x / 实际 2.59x"
    for part in (html, text):
        assert "2027-01-05" in part and "圣诞窗口结束，按规则减仓" in part


def test_close_flags_the_review_date_with_and_without_events():
    ev = _reviewed()
    recap, html, text = mailview.render_close(ev, [], 0.012, None, NOW)
    assert recap.startswith("【ftrade·收盘】约定日到了｜净资产 26,893")
    assert "圣诞窗口结束，按规则减仓" in html and "圣诞窗口结束，按规则减仓" in text
    drift = [{"kind": "drift", "key": "k", "value": "v"}]
    subject, _, _ = mailview.render_close(ev, drift, 0.012, None, NOW)
    assert subject.startswith("【ftrade】约定日到了｜杠杆规则：实际 2.59x")


def test_review_note_runs_from_its_date_for_a_week():
    def due(session):
        return leverage_watch.review_note(_reviewed(session=session)) is not None

    assert not due("2027-01-04")
    assert due("2027-01-05") and due("2027-01-12")
    assert not due("2027-01-13")


def test_review_note_stops_once_back_within_drift():
    assert leverage_watch.review_note(_reviewed(actual=0.9)) is None
    # Unknown leverage is not "back in line".
    assert leverage_watch.review_note(_reviewed(actual=None, net=None)) is not None


def test_review_date_reads_a_yaml_date():
    assert leverage_watch.review_note(_reviewed(when=date(2027, 1, 5))) is not None


def test_unreadable_review_date_is_said_in_the_mail_not_swallowed():
    ev = _reviewed(session="2026-12-28", when="1月5日")
    subject, html, _ = mailview.render_open(ev, PREVIEW, QUOTE, [], NOW)
    assert "约定日到了" not in subject
    assert "1月5日" in html and "YYYY-MM-DD" in html
