"""The open mail: tonight's add / reduce under the leverage rule, from live prices.

Runs every 10 minutes under launchd (scripts/market_open.sh) and acts only
inside 09:35-10:30 New York time, so daylight saving needs no handling. One
mail per New York day; a US holiday (the quote is from an earlier session)
sends nothing; a failure is retried on the next slot and reported once from
10:00, so a missing mail is never read as "nothing to do".

The live account comes from the margin watch's throwaway database, the live
signal price from a read-only quote snapshot. No rule state is written here:
the regime, assignment and event keys belong to the daily close run.
Nothing here can trade.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import signal
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import charts, mailview, notify, watch
from .analysis.leverage import settings, switch_preview
from .leverage_watch import MILESTONE_KEY, REGIME_KEY, evaluate_from
from .storage import repo
from .storage.db import Database

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
WINDOW = (time(9, 35), time(10, 30))
REPORT_FAILURE_FROM = time(10, 0)
SENT_KEY = "market_mail_open:"
HOLIDAY_KEY = "market_mail_open_holiday:"
FAILED_KEY = "market_mail_open_failed:"
# Below market_open.sh's 300 s hard kill, so a hung futu connect raises here
# and the failure notice still goes out.
OPEN_TIMEOUT = 240


@contextlib.contextmanager
def time_limit(seconds: int):
    """Raise TimeoutError in this (main) thread after `seconds`."""

    def _raise(signum, frame):
        raise TimeoutError(f"超过 {seconds} 秒")

    old = signal.signal(signal.SIGALRM, _raise)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def in_open_window(now: datetime) -> bool:
    ny = now.astimezone(NY)
    return ny.weekday() < 5 and WINDOW[0] <= ny.time() < WINDOW[1]


def _ny_day(now: datetime) -> str:
    return now.astimezone(NY).date().isoformat()


def _log_line(path: Path, now: datetime, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{now.astimezone(NY):%Y-%m-%d %H:%M} NY | {text}\n")


def _inline_images(html: str, images: dict[str, bytes]) -> str:
    """For a browser preview only: Gmail would drop these data: URIs."""
    for cid, png in images.items():
        html = html.replace(f"cid:{cid}", "data:image/png;base64," + base64.b64encode(png).decode())
    return html


def run_open(
    cfg,
    db: Database,
    gateway,
    now: datetime,
    sender=notify.send_mail,
    dry_run: bool = False,
    html_out: Path | None = None,
    log_path: Path = Path("reports/market_open.log"),
    echo=print,
) -> int:
    """One attempt. Raises on a data failure, so the caller can report it."""
    s = settings(getattr(cfg.analysis, "leverage_rule", None))
    if s is None:
        log.info("未配置 analysis.leverage_rule，跳过开盘邮件")
        return 0
    day = _ny_day(now)
    if not dry_run and (db.get_state(SENT_KEY + day) or db.get_state(HOLIDAY_KEY + day)):
        return 0

    codes = [c for c in (s["signal"], s.get("leveraged")) if c]
    quotes = {q["code"]: q for q in gateway.get_snapshot(codes).to_dict("records")}
    quote = quotes[s["signal"]]
    prices = {c: float(q["last_price"]) for c, q in quotes.items() if q.get("last_price")}
    quote_day = str(quote["update_time"])[:10]
    if quote_day != day:
        if not dry_run:
            _log_line(
                log_path, now, f"休市：{s['signal']} 报价停在 {quote['update_time']}，今天不发"
            )
            db.set_state(HOLIDAY_KEY + day, str(quote["update_time"]))
            return 0
        # A preview outside the session: show it as of the last quote.
        echo(f"演练：报价停在 {quote['update_time']}，按那天的价格预览")
        day = quote_day

    kl = repo.klines(db, s["signal"])
    closes = pd.Series(kl["close"].to_numpy(), index=kl["time_key"].astype(str).str[:10])
    closes = closes[closes.index < day]
    closes.loc[day] = float(quote["last_price"])
    prev_raw = db.get_state(REGIME_KEY)
    prev = None if prev_raw is None else prev_raw == "above"
    rep = watch._intraday_report(cfg, gateway, day)
    ev = evaluate_from(
        cfg,
        closes,
        prev,
        rep,
        pd.DataFrame(),
        day,
        prices=prices,
        milestone_latched=db.get_state(MILESTONE_KEY) is not None,
        now=now,
    )
    if ev is None or "error" in ev:
        raise RuntimeError((ev or {}).get("error", "没有杠杆规则配置"))

    preview = switch_preview(closes, ev["state"]["above"], ev["settings"])
    expiring = [c for c in ev["covered_calls"] if c.get("expiry") == day]
    subject, html, text = mailview.render_open(ev, preview, quote, expiring, now)
    try:
        images = {"signal": charts.signal_chart(closes, ev["settings"])}
    except Exception as exc:  # a chart must never cost the mail
        log.warning("开盘邮件图表生成失败：%s", exc)
        images = {}

    act = ev["actual"]["beta"] if ev["actual"] else None
    summary = f"目标 {ev['target']:.2f}x 实际 {act:.2f}x" if act is not None else "实际杠杆算不出"
    if dry_run:
        if html_out:
            Path(html_out).write_text(_inline_images(html, images), encoding="utf-8")
        _log_line(log_path, now, f"演练 | {summary} | {subject}")
        echo(subject + "\n\n" + text)
        return 0

    a = cfg.analysis.margin_alert or {}
    if not a.get("email_to") or not a.get("smtp_user"):
        log.warning("analysis.margin_alert 缺少 email_to / smtp_user，开盘邮件无法发信")
        return 1
    try:
        sender(
            a["email_to"],
            a["smtp_user"],
            subject,
            text,
            service=a.get("keychain_service", notify.DEFAULT_SERVICE),
            html=html,
            images=images,
        )
    except Exception as exc:
        log.error("开盘邮件发送失败：%s", exc)
        _log_line(log_path, now, f"发信失败：{type(exc).__name__}")
        return 1  # nothing recorded: the next slot tries again
    db.set_state(SENT_KEY + day, now.astimezone(NY).isoformat(timespec="minutes"))
    _log_line(log_path, now, f"{summary} | 发信 {subject}")
    log.info("已发送开盘邮件：%s", subject)
    return 0


def report_open_failure(
    cfg,
    db: Database,
    now: datetime,
    reason: str,
    sender=notify.send_mail,
    log_path: Path = Path("reports/market_open.log"),
) -> int:
    """Say once, from 10:00 New York, that today's open mail could not be made."""
    day = _ny_day(now)
    _log_line(log_path, now, f"未能生成：{reason}")
    if any(db.get_state(k + day) for k in (SENT_KEY, HOLIDAY_KEY, FAILED_KEY)):
        return 0
    if now.astimezone(NY).time() < REPORT_FAILURE_FROM:
        return 0  # the next slot may still succeed
    a = cfg.analysis.margin_alert or {}
    if not a.get("email_to") or not a.get("smtp_user"):
        return 0
    try:
        sender(
            a["email_to"],
            a["smtp_user"],
            f"【ftrade·开盘】未能生成：{reason}",
            f"时间：{now.astimezone(NY):%Y-%m-%d %H:%M} 纽约\n原因：{reason}\n\n"
            "今天的开盘提醒没有算出来，没收到不代表不用动。"
            "请看昨天的收盘邮件，或在富途 App 里自己核对杠杆。今天不会再为这个问题发信。",
            service=a.get("keychain_service", notify.DEFAULT_SERVICE),
        )
    except Exception as exc:
        log.error("开盘失败提醒发送失败：%s", exc)
        return 1
    db.set_state(FAILED_KEY + day, reason)
    return 0
