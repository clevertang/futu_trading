"""The open mail: window, once per New York day, holidays and failures."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from ftrade import market_mail
from ftrade.config import load_config
from ftrade.gateway.mock import MockGateway
from ftrade.storage.db import Database
from ftrade.sync import SyncService

NY = ZoneInfo("America/New_York")
MON = date(2026, 12, 21)


def _ny(h, m, day=MON):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=NY)


class Outbox:
    def __init__(self):
        self.mails = []

    def __call__(self, to, user, subject, body, **kw):
        self.mails.append((subject, body, kw))


class StubGateway(MockGateway):
    """The mock account, with a QQQ quote stamped on a chosen date."""

    def __init__(self, cfg, quote_day: date, price=680.0):
        super().__init__(cfg)
        self.quote_day, self.price, self.snapshots = quote_day, price, 0

    def get_snapshot(self, codes):
        self.snapshots += 1
        return pd.DataFrame(
            [
                {
                    "code": c,
                    "last_price": self.price,
                    "prev_close": 676.72,
                    "update_time": f"{self.quote_day} 09:36:00",
                }
                for c in codes
            ]
        )


def _cfg():
    cfg = load_config()
    cfg.analysis.margin_alert = {"email_to": "me@example.com", "smtp_user": "me@example.com"}
    cfg.analysis.leverage_rule = {"signal": "US.QQQ"}
    return cfg


def _db(tmp_path, cfg, last_day=MON - timedelta(days=3)):
    db = Database(tmp_path / "main.db")
    SyncService(db, MockGateway(cfg), cfg).sync_all(full=True, with_klines=False)
    closes = [600 * 1.0005**i for i in range(260)]
    days = [last_day - timedelta(days=len(closes) - 1 - i) for i in range(len(closes))]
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


def test_open_window_is_0935_to_1030_new_york():
    assert not market_mail.in_open_window(_ny(9, 34))
    assert market_mail.in_open_window(_ny(9, 35))
    assert market_mail.in_open_window(_ny(10, 29))
    assert not market_mail.in_open_window(_ny(10, 30))
    assert not market_mail.in_open_window(_ny(9, 40, date(2026, 12, 19)))  # Saturday
    summer = datetime(2026, 7, 15, 22, 40, tzinfo=ZoneInfo("Asia/Tokyo"))  # 09:40 EDT
    assert market_mail.in_open_window(summer)


def test_open_sends_once_per_new_york_day(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    out = Outbox()
    gw = StubGateway(cfg, MON)
    log = tmp_path / "o.log"
    assert market_mail.run_open(cfg, db, gw, _ny(9, 40), sender=out, log_path=log) == 0
    assert market_mail.run_open(cfg, db, gw, _ny(9, 50), sender=out, log_path=log) == 0
    assert len(out.mails) == 1
    subject, body, kw = out.mails[0]
    assert subject.startswith("【ftrade·开盘】")
    assert "cid:signal" in kw["html"] and kw["images"]["signal"].startswith(b"\x89PNG")
    assert db.get_state("market_mail_open:2026-12-21")


def test_open_holiday_quote_sends_nothing_and_stops_retrying(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    out = Outbox()
    gw = StubGateway(cfg, MON - timedelta(days=3))  # Friday's quote on Monday
    log = tmp_path / "o.log"
    market_mail.run_open(cfg, db, gw, _ny(9, 40), sender=out, log_path=log)
    market_mail.run_open(cfg, db, gw, _ny(9, 50), sender=out, log_path=log)
    assert out.mails == []
    assert db.get_state("market_mail_open_holiday:2026-12-21")
    assert gw.snapshots == 1
    # A failure later that day is not reported either: nothing was due.
    market_mail.report_open_failure(cfg, db, _ny(10, 5), "x", sender=out, log_path=log)
    assert out.mails == []


def test_open_failure_mails_once_after_ten(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    out = Outbox()
    log = tmp_path / "o.log"
    market_mail.report_open_failure(cfg, db, _ny(9, 45), "OpenD 未连接", sender=out, log_path=log)
    assert out.mails == []
    market_mail.report_open_failure(cfg, db, _ny(10, 5), "OpenD 未连接", sender=out, log_path=log)
    market_mail.report_open_failure(cfg, db, _ny(10, 15), "OpenD 未连接", sender=out, log_path=log)
    assert len(out.mails) == 1
    assert out.mails[0][0] == "【ftrade·开盘】未能生成：OpenD 未连接"


def test_open_failure_is_silent_once_the_mail_went_out(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    db.set_state("market_mail_open:2026-12-21", "sent")
    out = Outbox()
    market_mail.report_open_failure(
        cfg, db, _ny(10, 5), "x", sender=out, log_path=tmp_path / "o.log"
    )
    assert out.mails == []


def test_open_dry_run_writes_html_and_no_state(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    out = Outbox()
    html = tmp_path / "open.html"
    market_mail.run_open(
        cfg,
        db,
        StubGateway(cfg, MON),
        _ny(9, 40),
        sender=out,
        dry_run=True,
        html_out=html,
        log_path=tmp_path / "o.log",
        echo=lambda *_: None,
    )
    assert out.mails == []
    text = html.read_text()
    assert "FTRADE · 开盘" in text and "data:image/png;base64," in text
    assert db.get_state("market_mail_open:2026-12-21") is None


def test_open_uses_the_live_price_as_todays_close(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    out = Outbox()
    market_mail.run_open(
        cfg,
        db,
        StubGateway(cfg, MON, price=123.0),
        _ny(9, 40),
        sender=out,
        log_path=tmp_path / "o.log",
    )
    assert "123.00" in out.mails[0][2]["html"]


def test_cli_outside_the_window_never_connects(monkeypatch):
    from ftrade import cli

    def boom(*a, **k):
        raise AssertionError("connected outside the window")

    monkeypatch.setattr(cli, "build_gateway", boom)
    monkeypatch.setattr(market_mail, "in_open_window", lambda now: False)
    assert cli.main(["market-mail", "--session", "open"]) == 0


def test_dry_run_previews_a_stale_quote_instead_of_skipping(tmp_path):
    cfg = _cfg()
    db = _db(tmp_path, cfg)
    seen = []
    html = tmp_path / "open.html"
    market_mail.run_open(
        cfg,
        db,
        StubGateway(cfg, MON - timedelta(days=3)),
        _ny(2, 0),
        dry_run=True,
        html_out=html,
        log_path=tmp_path / "o.log",
        echo=seen.append,
    )
    assert html.exists() and seen and "2026-12-18" in seen[0]
    assert db.get_state("market_mail_open_holiday:2026-12-21") is None


def test_a_hung_query_times_out_into_the_failure_notice(monkeypatch, tmp_path):
    import time as _time

    from ftrade import cli

    class Hung:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_snapshot(self, codes):
            _time.sleep(5)

    reasons = []
    monkeypatch.setattr(cli, "build_gateway", lambda cfg, source: Hung())
    monkeypatch.setattr(market_mail, "in_open_window", lambda now: True)
    monkeypatch.setattr(market_mail, "OPEN_TIMEOUT", 1)
    monkeypatch.setattr(
        market_mail,
        "report_open_failure",
        lambda cfg, db, now, reason, **kw: reasons.append(reason),
    )
    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text(
        f"storage:\n  db_path: {tmp_path / 'm.db'}\n"
        "analysis:\n  leverage_rule: {signal: US.QQQ}\n",
        encoding="utf-8",
    )
    start = _time.monotonic()
    assert cli.main(["-c", str(cfg_path), "market-mail", "--session", "open"]) == 1
    assert _time.monotonic() - start < 4
    assert reasons == ["查询出错：TimeoutError"]
    assert (tmp_path / "m.db").exists()  # the scratch DB, never the real one
