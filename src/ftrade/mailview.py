"""HTML for the open and close mails.

Pure functions from the leverage rule's evaluation (``leverage_watch``) to
``(subject, html, text)``. The text part is the existing plain-text mail, so
plain clients and the dry run show the same numbers.

Gmail strips <style>, <svg> and data: URIs, so everything is an inline-styled
table and the charts are ``cid:`` images the sender attaches. Add and reduce
are blue and orange, never red and green: the owner reads both Futu's CN
convention (red = up) and the US one (green = up).
"""

from __future__ import annotations

import html as _html
from datetime import datetime
from zoneinfo import ZoneInfo

from . import notify
from .leverage_watch import _short, compose, flag_review, hint_text, review_note

NY = ZoneInfo("America/New_York")

BG = "#0b1020"
CARD = "#111827"
TILE = "#1f2937"
LINE = "#374151"
TEXT = "#e5e7eb"
MUTED = "#9ca3af"
REDUCE = "#f97316"
ADD = "#3b82f6"
HOLD = "#6b7280"
EVENT = "#f59e0b"
FONT = "-apple-system,BlinkMacSystemFont,'PingFang SC','Helvetica Neue',Arial,sans-serif"
DISCLAIMER = "以上是按规则和配置里的保证金率算出的数字，不是交易建议；下单请在富途 App 里自己操作。"


def _e(x) -> str:
    return _html.escape(str(x))


def verdict(ev: dict) -> tuple[str, str]:
    """("减仓" | "加仓" | "不动" | "算不出", accent colour).

    "算不出" (net assets unknown) must never read as "nothing to do"."""
    act = ev["actual"]["beta"] if ev.get("actual") else None
    if act is None:
        return "算不出", HOLD
    if abs(act - ev["target"]) <= ev["settings"]["drift"]:
        return "不动", HOLD
    return ("减仓", REDUCE) if act > ev["target"] else ("加仓", ADD)


def _beta_pair(ev: dict) -> str:
    act = ev["actual"]["beta"] if ev.get("actual") else None
    act_s = f"{act:.2f}x" if act is not None else "—"
    return act_s, f"{ev['target']:.2f}x"


# ---------- building blocks ----------


def _page(inner: str) -> str:
    return (
        f'<!DOCTYPE html><html><body style="margin:0;padding:0;background:{BG};">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{BG};"><tr><td align="center" style="padding:16px 8px;">'
        f'<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        f'style="max-width:600px;width:100%;background:{CARD};border-radius:14px;'
        f'font-family:{FONT};color:{TEXT};">{inner}</table></td></tr></table></body></html>'
    )


def _row(content: str, pad: str = "8px 20px") -> str:
    return f'<tr><td style="padding:{pad};">{content}</td></tr>'


def _header(kind: str, when: str) -> str:
    return _row(
        f'<div style="font-size:12px;letter-spacing:2px;color:{MUTED};">'
        f"FTRADE · {_e(kind)} · {_e(when)}</div>",
        "18px 20px 4px",
    )


def _banner(title: str, detail: str, accent: str) -> str:
    return _row(
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{accent};border-radius:12px;"><tr><td style="padding:18px 20px;">'
        f'<div style="font-size:34px;font-weight:800;color:#ffffff;line-height:1.1;">'
        f"{_e(title)}</div>"
        f'<div style="font-size:16px;color:#ffffff;opacity:0.92;margin-top:6px;">'
        f"{_e(detail)}</div></td></tr></table>"
    )


def _event(text: str) -> str:
    return _row(
        f'<div style="border-left:4px solid {EVENT};background:{TILE};border-radius:8px;'
        f'padding:10px 14px;font-size:14px;color:{TEXT};">{_e(text)}</div>',
        "6px 20px",
    )


def _tiles(items: list[tuple[str, str, str]]) -> str:
    """A row of tiles: (label, value, sub-line)."""
    width = f"{100 // max(1, len(items))}%"
    cells = "".join(
        f'<td width="{width}" style="padding:4px;" valign="top">'
        f'<div style="background:{TILE};border-radius:10px;padding:10px 12px;">'
        f'<div style="font-size:11px;color:{MUTED};">{_e(label)}</div>'
        f'<div style="font-size:20px;font-weight:700;margin-top:2px;">{_e(value)}</div>'
        f'<div style="font-size:11px;color:{MUTED};margin-top:2px;">{_e(sub)}</div>'
        f"</div></td>"
        for label, value, sub in items
    )
    return _row(
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        f"<tr>{cells}</tr></table>",
        "4px 16px",
    )


def _bar(label: str, value: float | None, scale: float, colour: str) -> str:
    pct = 0 if value is None else max(1, min(100, round(value / scale * 100)))
    value_s = "—" if value is None else f"{value:.2f}x"
    rest = 100 - pct
    filled = (
        f'<td width="{pct}%" style="background:{colour};height:10px;border-radius:5px;"></td>'
        if pct
        else ""
    )
    empty = f'<td width="{rest}%" style="height:10px;"></td>' if rest else ""
    return (
        f'<tr><td width="56" style="font-size:12px;color:{MUTED};padding:4px 0;">{_e(label)}</td>'
        f'<td style="padding:4px 8px;"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="background:{LINE};border-radius:5px;"><tr>{filled}{empty}'
        f"</tr></table></td>"
        f'<td width="56" align="right" style="font-size:13px;font-weight:700;">{value_s}</td></tr>'
    )


def _gauge(ev: dict, accent: str) -> str:
    act = ev["actual"]["beta"] if ev.get("actual") else None
    scale = max(4.0, act or 0.0, ev["target"])
    return _row(
        f'<div style="font-size:12px;color:{MUTED};margin-bottom:2px;">指数杠杆（TQQQ 按 3 倍计）</div>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        f"{_bar('目标', ev['target'], scale, MUTED)}{_bar('实际', act, scale, accent)}</table>"
    )


def _section(title: str, lines: list[str]) -> str:
    if not lines:
        return ""
    body = "".join(
        f'<div style="font-size:14px;line-height:1.6;color:{TEXT};">{_e(x)}</div>' for x in lines
    )
    return _row(
        f'<div style="font-size:12px;color:{MUTED};border-top:1px solid {LINE};'
        f'padding-top:10px;margin-bottom:4px;">{_e(title)}</div>{body}'
    )


def _chart(cid: str, alt: str) -> str:
    return _row(
        f'<img src="cid:{cid}" alt="{_e(alt)}" width="560" '
        f'style="display:block;width:100%;max-width:560px;border-radius:8px;">',
        "6px 20px",
    )


def _footer() -> str:
    return _row(
        f'<div style="font-size:11px;color:{MUTED};line-height:1.5;">{_e(DISCLAIMER)}</div>',
        "12px 20px 20px",
    )


# ---------- shared content ----------


def _hint_lines(ev: dict) -> list[str]:
    act = ev["actual"]["beta"] if ev.get("actual") else None
    s = ev["settings"]
    if act is None:
        return ["算不出实际杠杆（缺净资产），没有调仓数字。"]
    if abs(act - ev["target"]) <= s["drift"]:
        return [f"偏差在 ±{s['drift']:.2f}x 以内，不需要调整。"]
    if not ev["hint"]:
        return ["算不出股数（缺少现价）。"]
    out = [hint_text(h) for h in ev["hint"]]
    if act < ev["target"]:
        out.append("加仓前请确认融资额度（初始保证金）够用。")
    return out


def _parts_lines(ev: dict) -> list[str]:
    out = []
    for p in (ev.get("actual") or {}).get("parts", []):
        if "delta" in p:
            extra = f"（Delta {p['delta']:.2f}/股）"
        elif p["beta"] != 1:
            extra = f"（按 {p['beta']:g} 倍计）"
        else:
            extra = ""
        out.append(f"{_short(p['code'])} {p['beta_contribution']:+.2f}x{extra}")
    return out


def _sleeve_section(ev: dict) -> str:
    sl, base = ev.get("sleeve"), ev["base"]
    if not sl:
        return ""
    lines = []
    for r in sl["rows"]:
        mult = f"（{r['multiple']:.2f} 倍）" if r["multiple"] is not None else ""
        lines.append(
            f"{_short(r['code'])} × {r['qty']:g}：现值 {notify._money(r['value'], base)}{mult}，"
            f"还剩 {r['days_to_expiry']} 天"
        )
    lines.append(
        f"合计：成本 {notify._money(sl['cost'], base)}，现值 {notify._money(sl['value'], base)}"
    )
    return _section("看涨期权（单独一部分，不计入规则）", lines)


def _milestone(ev: dict) -> str:
    m = ev.get("milestone")
    if not m or not m.get("target"):
        return ""
    pct = max(0.0, min(100.0, float(m.get("progress_pct") or 0.0)))
    filled = (
        f'<td width="{pct:.0f}%" style="background:{EVENT};height:8px;border-radius:4px;"></td>'
    )
    empty = '<td style="height:8px;"></td>' if pct < 100 else ""
    return _row(
        f'<div style="font-size:12px;color:{MUTED};margin-bottom:4px;">'
        f"净资产里程碑 {m['target']:,.0f}：已完成 {pct:.1f}%</div>"
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{LINE};border-radius:4px;"><tr>{filled}{empty}</tr></table>'
    )


def _signal_tiles(ev: dict, price: float, change: float | None) -> str:
    st, s = ev["state"], ev["settings"]
    side = "均线上方" if st["above"] else "均线下方"
    change_s = "—" if change is None else f"{change * 100:+.2f}%"
    return _tiles(
        [
            (_short(s["signal"]), f"{price:.2f}", f"今日 {change_s}"),
            (f"{s['ma_days']} 日均线", f"{st['ma']:.2f}", f"{side} {st['gap'] * 100:+.1f}%"),
            (f"{s['vol_days']} 日波动率", f"{st['vol'] * 100:.1f}%", "年化"),
            ("离追保", notify._pct(ev.get("fall_to_call")), "指数再跌"),
        ]
    )


# ---------- the two mails ----------


def render_open(
    ev: dict, preview: dict, quote: dict, expiring: list[dict], now: datetime
) -> tuple[str, str, str]:
    word, accent = verdict(ev)
    act_s, tgt_s = _beta_pair(ev)
    h = ev["hint"][0] if ev["hint"] and word in ("减仓", "加仓") else None
    what = f" {_short(h['code'])}" if h else ""
    if h and h["shares"]:
        what += f" 约 {h['shares']} 股"
    note = review_note(ev)
    subject = flag_review(f"【ftrade·开盘】{word}{what}｜目标 {tgt_s} / 实际 {act_s}", note)

    if h:
        detail = "；".join(hint_text(x) for x in ev["hint"])
    elif word == "算不出":
        detail = "缺净资产，实际杠杆算不出；请在富途 App 里自己核对"
    elif word == "不动":
        detail = f"偏差在 ±{ev['settings']['drift']:.2f}x 以内"
    else:
        detail = "算不出股数（缺少现价）"
    last, prev = quote.get("last_price"), quote.get("prev_close")
    change = last / prev - 1 if last and prev else None
    up = preview["side"] == "above"
    days = preview["days_left"]
    when = "今天" if days == 1 else f"连续 {days} 天"
    switch = (
        f"收盘若{'≥' if up else '≤'} {preview['price']:.2f}，{when}"
        f"就切到均线{'上方' if up else '下方'}，目标变为 {preview['target_after']:.2f}x"
    )
    exp_lines = [
        f"{_short(c['code'])}（{'价内' if c['is_itm'] else '价外'}）："
        + (
            f"{c['shares']} 股会被行权卖出"
            if c["is_itm"]
            else f"{c['shares']} 股，按现价不会被行权"
        )
        for c in expiring
    ]
    inner = (
        _header("开盘", f"{now.astimezone(NY):%Y-%m-%d %H:%M} 纽约")
        + (_event(note["text"]) if note else "")
        + _banner(f"今晚：{word}", detail, accent)
        + _gauge(ev, accent)
        + _signal_tiles(ev, last if last else ev["state"]["close"], change)
        + _section("均线切换预估（用实时价格当作今天收盘）", [switch])
        + _section("今天到期的期权", exp_lines)
        + _section("回到目标大约需要", _hint_lines(ev))
        + _sleeve_section(ev)
        + _chart("signal", "QQQ 与 200 日均线")
        + _footer()
    )
    text = "开盘提醒（用实时价格估算）\n\n" + compose(ev, [], now)[1]
    return subject, _page(inner), text


def render_close(
    ev: dict,
    events: list[dict],
    day_change: float | None,
    week_change: float | None,
    now: datetime,
    stale: bool = False,
) -> tuple[str, str, str]:
    word, accent = verdict(ev)
    act_s, tgt_s = _beta_pair(ev)
    real = [e for e in events if e["kind"] != "summary"]
    event_subject, text = compose(ev, events, now)
    net = ev.get("net_assets")
    if real:
        subject = event_subject
    else:
        net_s = f"{net:,.0f}" if net is not None else "—"
        day_s = f"（{day_change * 100:+.1f}%）" if day_change is not None else ""
        subject = f"【ftrade·收盘】净资产 {net_s}{day_s}｜实际 {act_s} / 目标 {tgt_s}"

    note = review_note(ev)
    subject = flag_review(subject, note)
    banners = _event(note["text"]) if note else ""
    if stale:
        banners += _event("数据可能不完整：今天的同步只完成了一部分")
    if real:
        banners += _event(event_subject.replace("【ftrade】", ""))
    sub = "今日 —" if day_change is None else f"今日 {day_change * 100:+.1f}%"
    if week_change is not None:
        sub += f" · 本周 {week_change * 100:+.1f}%"
    st = ev["state"]
    inner = (
        _header("收盘", f"行情 {st['date']} · 发送 {now:%m-%d %H:%M}")
        + banners
        + _banner(
            notify._money(net, ev["base"]), sub, TILE if word in ("不动", "算不出") else accent
        )
        + _gauge(ev, accent)
        + _signal_tiles(ev, st["close"], None)
        + _section("各持仓的指数杠杆", _parts_lines(ev))
        + _section("回到目标大约需要", _hint_lines(ev))
        + _sleeve_section(ev)
        + _milestone(ev)
        + _chart("signal", "QQQ 与 200 日均线")
        + _chart("equity", "净资产走势")
        + _footer()
    )
    return subject, _page(inner), text
