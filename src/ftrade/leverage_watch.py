"""Daily leverage-rule check: the close mail, one per US session.

Runs after the daily sync (scripts/daily_report.sh), on the main database:
the signal's daily closes and the day's position snapshot are both there.
Sends one HTML mail per signal date (``mailview.render_close``) with the
recap, and puts due events on top: the trend state switching, actual beta
more than ``drift`` away from the target, call assignments, the call sleeve
(and, if ``min_fall_to_call`` is set, the index fall to a call below it).
Each event is recorded once per week unless it gets clearly worse.

Nothing here can trade; the mail states numbers and a share count, not orders.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from . import notify
from .analysis import build_report
from .analysis.fx import FX
from .analysis.leverage import (
    actual_beta,
    assignments,
    calm_settings,
    covered_calls,
    market_state,
    milestone_profile,
    rebalance_hint,
    settings,
    settle_expired,
    sleeve_summary,
    split_sleeve,
    target_beta,
)
from .storage import repo
from .storage.db import Database

log = logging.getLogger(__name__)

REGIME_KEY = "lev_rule_regime"
MILESTONE_KEY = "lev_rule_milestone"  # date the net-asset milestone was first reached
CLOSE_KEY = "lev_rule_close"  # one close mail per signal date
ASSIGN_KEY = "lev_rule_assign_seen"  # create_time of the newest deal already checked
ASSIGN_LOOKBACK_DAYS = 4  # first run only: how far back to look for assignments
WORSE_DRIFT = 0.25  # re-mail the same week only when the gap grows this much
WORSE_FALL = 0.05  # ... or the fall-to-call distance shrinks this much
REVIEW_DAYS = 7  # how long after its date a review note is repeated


def _report_base(cfg) -> str | None:
    rates = cfg.analysis.fx_rates or {}
    return "USD" if "USD" in rates else None


def _fx(cfg, base: str | None) -> FX:
    a = cfg.analysis
    fx = FX(a.fx_rates, a.base_currency)
    return fx.rebase(base) if base else fx


def _week(day: str) -> str:
    y, w, _ = date.fromisoformat(day).isocalendar()
    return f"{y}-W{w:02d}"


def _short(code: str) -> str:
    return code.split(".", 1)[-1]


def _close_on(db: Database, code: str, day: str) -> float | None:
    kl = repo.klines(db, code)
    if kl.empty:
        return None
    row = kl[kl["time_key"].astype(str).str[:10] == day]
    return None if row.empty else float(row["close"].iloc[-1])


def hint_text(h: dict) -> str:
    """One line of the "back to target" list."""
    name = _short(h["code"])
    if h["shares"] is None:
        return f"{h['side']} {name}：缺少现价，算不出股数"
    text = f"{h['side']} {name} 约 {h['shares']} 股（现价 {h['price']:.2f}）"
    if h.get("locked"):
        note = f"另有 {h['locked']} 股要留给卖出的看涨期权，等它交收或先买回才能卖"
        text = f"{text}；{note}" if h["shares"] else f"{name}：{note}"
    return text


def evaluate(cfg, db: Database, now: datetime | None = None) -> dict | None:
    """Everything the mail needs, computed from the main database. No writes."""
    s = settings(getattr(cfg.analysis, "leverage_rule", None))
    if s is None:
        return None
    kl = repo.klines(db, s["signal"])
    if kl.empty:
        return {"settings": s, "error": f"没有 {s['signal']} 的日线"}
    closes = pd.Series(kl["close"].to_numpy(), index=kl["time_key"].astype(str).str[:10])
    prev_raw = db.get_state(REGIME_KEY)
    prev = None if prev_raw is None else prev_raw == "above"
    if market_state(closes, prev, s) is None:
        return {"settings": s, "error": f"{s['signal']} 日线不足 {s['ma_days']} 天"}
    rep = build_report(db, cfg, base=_report_base(cfg))
    prices = {}
    if s.get("leveraged"):
        lev = repo.klines(db, s["leveraged"])
        if not lev.empty:
            prices[s["leveraged"]] = float(lev["close"].iloc[-1])
    # The daily run comes before the broker books last night's exercises.
    deals = repo.deals(db)
    unsettled = settle_expired(
        rep.get("options_unsettled") or [], deals, lambda c, d: _close_on(db, c, d), now
    )
    rep = {**rep, "options_monitor": (rep.get("options_monitor") or []) + unsettled}
    return evaluate_from(
        cfg,
        closes,
        prev,
        rep,
        deals,
        db.get_state(ASSIGN_KEY),
        prices=prices,
        milestone_latched=db.get_state(MILESTONE_KEY) is not None,
        now=now,
    )


def evaluate_from(
    cfg,
    closes: pd.Series,
    prev_above: bool | None,
    rep: dict,
    deals: pd.DataFrame,
    assign_seen: str | None,
    prices: dict | None = None,
    milestone_latched: bool = False,
    now: datetime | None = None,
) -> dict | None:
    """The rule's numbers from given inputs: daily closes (oldest first, the
    last one may be a live price), the previous regime, a built report and
    the deals. `prices` quotes ETFs that may not be held; `now` (aware, default
    the clock) decides whether an expiring option is still open.
    The open mail feeds it live data; `evaluate` the main DB."""
    s = settings(getattr(cfg.analysis, "leverage_rule", None))
    if s is None:
        return None
    state = market_state(closes, prev_above, s)
    if state is None:
        return {"settings": s, "error": f"{s['signal']} 日线不足 {s['ma_days']} 天"}

    base = _report_base(cfg)
    fx = _fx(cfg, base)
    rates = cfg.analysis.margin_rates or {}
    holdings = (rep.get("portfolio") or {}).get("holdings_detail", [])
    net = (rep.get("equity") or {}).get("total_assets")
    rule_opts, sleeve_opts = split_sleeve(rep.get("options_monitor"), s)
    sleeve = sleeve_summary(sleeve_opts, rates, fx, state["vol"], s, now=now)
    # The sleeve is written off in advance: the rule sizes the rest without it.
    net_rule = net - sleeve["value"] if net is not None and sleeve else net
    actual = actual_beta(holdings, rule_opts, net_rule, rates, fx, state["vol"], now=now)
    s, at_milestone = milestone_profile(s, rep.get("milestone"), latched=milestone_latched)
    target = target_beta(state["above"], state["vol"], s)
    hint = (
        rebalance_hint(
            actual["beta"],
            target,
            net_rule,
            holdings,
            rates,
            fx,
            s["signal"],
            signal_price=state["close"],
            leveraged=s.get("leveraged"),
            prices=prices,
            options=rule_opts,
            now=now,
        )
        if actual
        else []
    )
    seen = assign_seen or (
        (date.fromisoformat(state["date"]) - pd.Timedelta(days=ASSIGN_LOOKBACK_DAYS)).isoformat()
    )
    fresh = deals[deals["create_time"].astype(str) > seen] if not deals.empty else deals
    return {
        "settings": s,
        "state": state,
        "target": target,
        "actual": actual,
        "net_assets": net,
        "net_rule": net_rule,
        "sleeve": sleeve,
        "total_beta": (actual["exposure"] + sleeve["exposure"]) / net
        if actual and sleeve and net
        else None,
        "base": rep.get("base_currency") or fx.base,
        "fall_to_call": (rep.get("margin_model") or {}).get("index_fall_to_call"),
        "hint": hint,
        "at_milestone": at_milestone,
        "milestone": rep.get("milestone"),
        "covered_calls": covered_calls(rule_opts, hint),
        "assigned": assignments(fresh),
        "equity_curve": rep.get("equity_curve") or [],
        "assign_upto": str(fresh["create_time"].astype(str).max()) if not fresh.empty else seen,
    }


def due_events(ev: dict, db: Database, force_summary: bool = False) -> list[dict]:
    """The events worth a mail this run, each with the state key it is filed under."""
    s, state = ev["settings"], ev["state"]
    week = _week(state["date"])
    out = []
    if state["switched"]:
        out.append({"kind": "regime", "key": f"lev_rule_regime_sent:{state['date']}", "value": "1"})
    if ev.get("assigned"):
        out.append({"kind": "assigned", "key": ASSIGN_KEY, "value": ev["assign_upto"]})
    sleeve = ev.get("sleeve")
    if sleeve and (ev.get("milestone") or {}).get("reached"):
        key = f"lev_rule_sleeve_goal:{week}"
        if db.get_state(key) is None:
            out.append({"kind": "sleeve_goal", "key": key, "value": state["date"]})
    for r in (sleeve or {}).get("rows", []):
        key = f"lev_rule_sleeve_roll:{r['code']}"
        if r["roll_due"] and db.get_state(key) is None:
            out.append({"kind": "sleeve_roll", "key": key, "value": state["date"]})
    fall, floor = ev["fall_to_call"], s.get("min_fall_to_call")
    if fall is not None and floor is not None and fall < floor:
        key = f"lev_rule_fall:{week}"
        last = db.get_state(key)
        if last is None or fall <= float(last) - WORSE_FALL:
            out.append({"kind": "fall", "key": key, "value": f"{fall:.4f}"})
    if ev["actual"]:
        gap = ev["actual"]["beta"] - ev["target"]
        if abs(gap) > s["drift"]:
            key = f"lev_rule_drift:{week}:{'high' if gap > 0 else 'low'}"
            last = db.get_state(key)
            if last is None or abs(gap) >= float(last) + WORSE_DRIFT:
                out.append({"kind": "drift", "key": key, "value": f"{abs(gap):.4f}"})
    key = f"lev_rule_summary:{week}"
    weekday = date.fromisoformat(state["date"]).weekday()
    if force_summary or (weekday >= s["summary_weekday"] and db.get_state(key) is None):
        out.append({"kind": "summary", "key": key, "value": state["date"]})
    return out


def review_note(ev: dict) -> dict | None:
    """The owner's own review date (``leverage_rule.review``), once it is due.

    ``{"due": bool, "text": str}``: due from that session for REVIEW_DAYS, until
    beta is back within ``drift``. An unreadable date is reported in every mail
    instead (not due), so a typo cannot silently lose the reminder."""
    raw = ev["settings"].get("review")
    if not raw:
        return None
    try:
        day = date.fromisoformat(str(raw["date"]))
    except (KeyError, TypeError, ValueError):
        return {"due": False, "text": f"leverage_rule.review 的日期看不懂（要 YYYY-MM-DD）：{raw}"}
    if not day <= date.fromisoformat(ev["state"]["date"]) <= day + timedelta(days=REVIEW_DAYS):
        return None
    act = ev["actual"]["beta"] if ev["actual"] else None
    if act is not None and abs(act - ev["target"]) <= ev["settings"]["drift"]:
        return None
    return {"due": True, "text": f"你约定的日期 {day} 到了：{raw.get('note') or '按规则调整杠杆'}"}


def flag_review(subject: str, note: dict | None) -> str:
    """`subject` with the due review put right after its 【ftrade】 tag."""
    return subject.replace("】", "】约定日到了｜", 1) if note and note["due"] else subject


def compose(ev: dict, events: list[dict], now: datetime) -> tuple[str, str]:
    s, st, base = ev["settings"], ev["state"], ev["base"]
    act = ev["actual"]["beta"] if ev["actual"] else None
    tgt, fall = ev["target"], ev["fall_to_call"]
    kinds = {e["kind"] for e in events}
    side = "上方" if st["above"] else "下方"
    sig = _short(s["signal"])
    act_s = f"{act:.2f}x" if act is not None else "—"
    if "regime" in kinds:
        verb = "站上" if st["above"] else "跌破"
        subject = f"【ftrade】杠杆规则：{sig} {verb} 200 日均线，目标 {tgt:.2f}x（现在 {act_s}）"
    elif "assigned" in kinds:
        n = sum(a["shares"] for a in ev["assigned"])
        names = "/".join(sorted({_short(a["code"]) for a in ev["assigned"]}))
        subject = f"【ftrade】杠杆规则：{names} 被行权卖出 {n} 股，{_rebuy_verdict(act, tgt, s)}"
    elif "sleeve_goal" in kinds:
        subject = (
            f"【ftrade】杠杆规则：净资产已到里程碑，看涨期权现值 "
            f"{notify._money(ev['sleeve']['value'], base)}，可以考虑卖出锁定"
        )
    elif "fall" in kinds:
        subject = f"【ftrade】杠杆规则：离追保 {notify._pct(fall)}，低于底线 {notify._pct(s['min_fall_to_call'])}"
    elif "sleeve_roll" in kinds:
        names = "/".join(_short(r["code"]) for r in ev["sleeve"]["rows"] if r["roll_due"])
        roll = s["sleeve"]["roll_days"]
        subject = f"【ftrade】杠杆规则：看涨期权 {names} 离到期不到 {roll} 天，考虑卖出或展期"
    elif "drift" in kinds:
        word = "偏高" if act > tgt else "偏低"
        subject = f"【ftrade】杠杆规则：实际 {act_s}，目标 {tgt:.2f}x，{word} {abs(act - tgt):.2f}x"
    else:
        subject = f"【ftrade】杠杆周报：实际 {act_s} / 目标 {tgt:.2f}x"

    p = s["above"] if st["above"] else s["below"]
    note = review_note(ev)
    lines = [
        *([note["text"], ""] if note else []),
        f"行情日期：{st['date']}（纽约收盘）　发送：{now:%Y-%m-%d %H:%M}",
        "",
        "【市场状态】",
        f"{sig} 收盘 {st['close']:.2f}，{s['ma_days']} 日均线 {st['ma']:.2f}，"
        f"偏离 {st['gap'] * 100:+.1f}%：均线{side}"
        f"（连续 {s['confirm_days']} 天超出 ±{s['band'] * 100:.0f}% 才切换）",
        f"{s['vol_days']} 日实际波动率（年化）：{st['vol'] * 100:.1f}%",
        f"规则目标：均线{side} → min({p['cap']:.2f}, {p['vol_target'] * 100:.0f}% ÷ "
        f"{st['vol'] * 100:.1f}%) = {tgt:.2f}x",
        *_milestone_lines(ev),
        "",
        f"【账户（{base}）】",
        f"净资产：{notify._money(ev['net_assets'], base)}",
        *_sleeve_net_lines(ev, base),
        f"实际指数杠杆：{act_s}",
    ]
    parts = (ev["actual"] or {}).get("parts", [])
    if any("delta" in p for p in parts):
        # A short call near the money cuts beta by its delta today, but it is
        # gone (or the shares are) at expiry; show the book without it too.
        stock_only = sum(p["beta_contribution"] for p in parts if "delta" not in p)
        lines.append(f"不计期权（期权到期或被行权前后会接近这个数）：{stock_only:.2f}x")
    for part in (ev["actual"] or {}).get("parts", []):
        extra = f"（按 {part['beta']:g} 倍计）" if part["beta"] != 1 else ""
        if "delta" in part:
            extra = f"（Delta {part['delta']:.2f}/股）"
        lines.append(f"  - {_short(part['code'])} {part['beta_contribution']:+.2f}x{extra}")
    floor = s.get("min_fall_to_call")
    floor_s = f"（底线 {notify._pct(floor)}）" if floor is not None else ""
    lines.append(f"离追保（指数再跌）：{notify._pct(fall)}{floor_s}")
    lines += _sleeve_lines(ev, base)
    if ev.get("assigned"):
        lines += ["", "【被行权】"]
        lines += [
            f"- {_short(a['option'])}：按 {a['price']:g} 卖出 {_short(a['code'])} {a['shares']} 股"
            for a in ev["assigned"]
        ]
        lines.append(f"规则建议：{_rebuy_verdict(act, tgt, s)}")
    if ev.get("covered_calls"):
        lines += ["", "【卖出的看涨期权】"]
        for c in ev["covered_calls"]:
            where = "价内" if c["is_itm"] else "价外"
            left = f"还剩 {c['days_to_expiry']} 天"
            if c.get("settle_price") is not None:
                left = f"到期日收盘 {c['settle_price']:.2f}，等券商交收"
            head = f"- {_short(c['code'])}（{where}，{left}）覆盖 {c['shares']} 股："
            if c["excess"] == 0:
                lines.append(head + "都在规则建议减仓的范围内，被行权等于按计划减仓。")
            else:
                lines.append(
                    head + f"其中 {c['excess']} 股超出规则建议减仓的数量；这部分被行权后杠杆"
                    "会低于目标，想回到目标就得在更高的价格买回。"
                )
    lines += ["", "【回到目标大约需要】"]
    if act is None or abs(act - tgt) <= s["drift"]:
        lines.append(f"偏差在 ±{s['drift']:.2f}x 以内，不需要调整。")
    elif ev["hint"]:
        lines += [f"- {hint_text(h)}" for h in ev["hint"]]
        if act < tgt:
            lines.append("  加仓前请确认融资额度（初始保证金）够用。")
    else:
        lines.append("算不出股数（缺少现价）。")
    lines += [
        "",
        "以上是按规则和配置里的保证金率算出的数字，不是交易建议；下单请在富途 App 里自己操作。",
    ]
    return subject, "\n".join(lines)


def _sleeve_net_lines(ev: dict, base: str) -> list[str]:
    if not ev.get("sleeve"):
        return []
    return [
        f"其中看涨期权 {notify._money(ev['sleeve']['value'], base)}（单独一部分）；"
        f"规则按其余 {notify._money(ev['net_rule'], base)} 计算杠杆"
    ]


def _sleeve_lines(ev: dict, base: str) -> list[str]:
    sl = ev.get("sleeve")
    if not sl:
        return []
    roll = ev["settings"]["sleeve"]["roll_days"]
    out = ["", "【看涨期权（单独一部分，不计入规则）】"]
    for r in sl["rows"]:
        mult = f"（{r['multiple']:.2f} 倍）" if r["multiple"] is not None else ""
        delta = f"，Delta {r['delta']:.2f}" if r["delta"] is not None else ""
        out.append(
            f"- {_short(r['code'])} × {r['qty']:g}：成本 {notify._money(r['cost'], base)}，"
            f"现值 {notify._money(r['value'], base)}{mult}{delta}，还剩 {r['days_to_expiry']} 天"
        )
    out.append(
        f"合计：成本 {notify._money(sl['cost'], base)}，现值 {notify._money(sl['value'], base)}"
    )
    if ev.get("total_beta") is not None:
        out.append(f"含看涨期权的总指数杠杆：{ev['total_beta']:.2f}x（上面的离追保已含全部持仓）")
    out.append(
        f"卖出时机：净资产到里程碑，或离到期不到 {roll} 天，两者先到为准。"
        "中途赚到几倍就卖，回测里会错过大涨的那几年。"
    )
    return out


def _rebuy_verdict(act: float | None, tgt: float, s: dict) -> str:
    if act is None:
        return "算不出实际杠杆"
    if act > tgt + s["drift"]:
        return f"不建议买回（目标 {tgt:.2f}x，现在 {act:.2f}x）"
    if act < tgt - s["drift"]:
        return f"可以买回到目标（目标 {tgt:.2f}x，现在 {act:.2f}x）"
    return f"在目标附近，不需要买回（目标 {tgt:.2f}x，现在 {act:.2f}x）"


def _profile_text(p: dict) -> str:
    a, b = p["above"], p["below"]
    return (
        f"均线上方 min({a['cap']:.2f}, {a['vol_target'] * 100:.0f}% ÷ 波动率)，"
        f"下方 min({b['cap']:.2f}, {b['vol_target'] * 100:.0f}% ÷ 波动率)"
    )


def _milestone_lines(ev: dict) -> list[str]:
    m, s = ev.get("milestone"), ev["settings"]
    if not m or not s.get("at_milestone"):
        return []
    if ev.get("at_milestone"):
        return [f"已达过净资产里程碑 {m['target']:,.0f}，一直用稳健档：{_profile_text(s)}"]
    return [
        f"净资产里程碑 {m['target']:,.0f}：已完成 {m['progress_pct']:.1f}%"
        f"（达到后一直用稳健档：{_profile_text(calm_settings(s))}）"
    ]


def _log_line(path: Path, now: datetime, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{now:%Y-%m-%d %H:%M} | {text}\n")


def _session_of(snap_date: str) -> str:
    """The New York session a snapshot closes: the daily sync runs on the
    Tokyo morning after it, so the previous weekday (Sat-Mon -> Friday)."""
    d = date.fromisoformat(snap_date) - pd.Timedelta(days=1)
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d.isoformat()


def equity_changes(curve: list[dict], day: str) -> tuple[float | None, float | None]:
    """Net-asset change since the previous session, and on a Friday since a week before."""
    by_session: dict[str, float] = {}
    for p in curve or []:
        v = p.get("total_assets")
        session = _session_of(str(p["snap_date"])[:10])
        if v and session <= day:
            by_session[session] = float(v)  # curve is date-ordered: the last one wins
    pts = sorted(by_session.items())
    if len(pts) < 2:
        return None, None
    last = pts[-1][1]
    prev_weekday = _session_of(pts[-1][0])  # the session before the last one
    day_change = last / pts[-2][1] - 1 if pts[-2][0] == prev_weekday else None
    week_change = None
    if date.fromisoformat(day).weekday() == 4:
        cutoff = (date.fromisoformat(day) - pd.Timedelta(days=7)).isoformat()
        earlier = [v for d, v in pts if d <= cutoff]
        if earlier:
            week_change = last / earlier[-1] - 1
    return day_change, week_change


def _close_images(ev: dict, closes: pd.Series | None) -> dict[str, bytes]:
    from . import charts

    images = {}
    for cid, draw in (
        ("signal", lambda: charts.signal_chart(closes, ev["settings"])),
        ("equity", lambda: charts.equity_chart(ev["equity_curve"])),
    ):
        try:
            images[cid] = draw()
        except Exception as exc:  # a chart must never cost the mail
            log.warning("收盘邮件图表 %s 生成失败：%s", cid, exc)
    return images


def run_leverage_check(
    cfg,
    db: Database,
    now: datetime,
    sender=notify.send_mail,
    dry_run: bool = False,
    force_summary: bool = False,
    log_path: Path = Path("reports/leverage_rule.log"),
    echo=print,
    html_out: Path | None = None,
) -> int:
    """The daily close mail: one per signal date, with any due events on top.

    Returns 1 only when the mail failed to send; then nothing is recorded and
    the next run tries again."""
    ev = evaluate(cfg, db)
    if ev is None:
        log.info("未配置 analysis.leverage_rule，跳过杠杆规则检查")
        return 0
    if "error" in ev:
        log.warning("杠杆规则检查跳过：%s", ev["error"])
        _log_line(log_path, now, f"跳过：{ev['error']}")
        return 0

    # Recorded whether or not the mail goes out: reached once, it stays on.
    if ev["at_milestone"] and not dry_run and db.get_state(MILESTONE_KEY) is None:
        db.set_state(MILESTONE_KEY, ev["state"]["date"])

    events = due_events(ev, db, force_summary=force_summary)
    st, act = ev["state"], ev["actual"]
    close_key = f"{CLOSE_KEY}:{st['date']}"
    due = dry_run or db.get_state(close_key) is None
    kinds = ",".join(e["kind"] for e in events) or "收盘"
    # A dry run sends nothing; saying "发信" there read as a mail that never came.
    mail = (f" | 演练，会发信 {kinds}" if dry_run else f" | 发信 {kinds}") if due else ""
    _log_line(
        log_path,
        now,
        f"{st['date']} {'上方' if st['above'] else '下方'} 偏离 {st['gap'] * 100:+.1f}% "
        f"波动 {st['vol'] * 100:.1f}% | 目标 {ev['target']:.2f}x 实际 {act['beta']:.2f}x{mail}"
        if act
        else "实际杠杆算不出（缺净资产）",
    )
    from . import mailview

    day_change, week_change = equity_changes(ev["equity_curve"], st["date"])
    subject, html, body = mailview.render_close(
        ev,
        events,
        day_change,
        week_change,
        now,
        stale=db.get_state("last_sync_status") == "partial",
    )
    if due:
        kl = repo.klines(db, ev["settings"]["signal"])
        closes = pd.Series(kl["close"].to_numpy(), index=kl["time_key"].astype(str).str[:10])
        images = _close_images(ev, closes)
    if dry_run:
        if html_out:
            from .market_mail import _inline_images

            Path(html_out).write_text(_inline_images(html, images), encoding="utf-8")
        echo(subject + "\n\n" + body)
        return 0
    if due:
        a = cfg.analysis.margin_alert or {}
        if not a.get("email_to") or not a.get("smtp_user"):
            log.warning("analysis.margin_alert 缺少 email_to / smtp_user，杠杆提醒无法发信")
            return 1
        try:
            sender(
                a["email_to"],
                a["smtp_user"],
                subject,
                body,
                service=a.get("keychain_service", notify.DEFAULT_SERVICE),
                html=html,
                images=images,
            )
        except Exception as exc:
            log.error("杠杆提醒邮件发送失败：%s", exc)
            _log_line(log_path, now, f"发信失败：{type(exc).__name__}")
            return 1  # nothing recorded: the next run tries again
        for e in events:
            db.set_state(e["key"], e["value"])
        db.set_state(close_key, now.isoformat(timespec="minutes"))
        # Only with a sent mail: a regime switch or an assignment seen on a
        # run that sends nothing must still reach the next session's mail.
        db.set_state(REGIME_KEY, "above" if st["above"] else "below")
        db.set_state(ASSIGN_KEY, ev["assign_upto"])
        log.info("已发送杠杆提醒：%s", subject)
    return 0
