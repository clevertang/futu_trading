"""ftrade 命令行入口。"""

from __future__ import annotations

import argparse
import fcntl
import json
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .advice import observations
from .analysis import build_report
from .config import load_config, project_root
from .gateway import build_gateway
from .logging_conf import setup_logging
from .storage import repo
from .storage.db import Database
from .sync import SyncService

console = Console()


# `ftrade sync` when some account or step failed; the data that did come
# through is stored.
EXIT_PARTIAL = 3

LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _db(cfg) -> Database:
    return Database(cfg.db_path)


def _fmt(v, digits: int = 2) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.{digits}f}"
    return str(v)


# ---------- 子命令 ----------


def cmd_init(args, cfg) -> int:
    root = project_root()
    src, dst = root / "config.example.yaml", root / "config.yaml"
    if dst.exists():
        console.print(f"[yellow]config.yaml 已存在，未覆盖：{dst}")
    else:
        shutil.copy(src, dst)
        console.print(f"[green]已生成 {dst}，按需修改后再跑 sync")
    _db(cfg).close()
    console.print(f"[green]数据库已就绪：{cfg.db_path}")
    return 0


@contextmanager
def _sync_lock(cfg):
    """Exclusive, non-blocking lock beside the DB file; yields False if held.

    Two syncs writing one SQLite file is how this database got corrupted
    once. The lock is advisory and dies with the process, so a crashed run
    never leaves it stuck.
    """
    path = Path(str(cfg.db_path) + ".sync.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def cmd_sync(args, cfg) -> int:
    with _sync_lock(cfg) as acquired:
        if not acquired:
            console.print("[red]另一个 sync 正在运行（同一个数据库），本次跳过。")
            return 1
        return _run_sync(args, cfg)


def _run_sync(args, cfg) -> int:
    if args.source == "mock":
        with _db(cfg) as db:
            real = db.scalar("SELECT COUNT(*) FROM accounts WHERE trd_env = 'REAL'")
        if real:
            # Nothing downstream filters by account type: mock deals and
            # snapshots would merge straight into the real report.
            console.print(
                f"[red]{cfg.db_path} 里已有真实账户数据，拒绝写入模拟数据。"
                "请用另一个配置（-c）指向单独的 db_path。"
            )
            return 1
    with _db(cfg) as db, build_gateway(cfg, args.source) as gw:
        stats = SyncService(db, gw, cfg).sync_all(
            full=args.full,
            with_klines=not args.no_klines,
            with_cash_flow=args.cash_flow,
        )
    if stats.get("failed"):
        # Not 0: a scheduled run must not log a partial pull as a success.
        console.print("[yellow]同步部分失败：", stats)
        return EXIT_PARTIAL
    console.print("[green]同步完成：", stats)
    return 0


def cmd_positions(args, cfg) -> int:
    with _db(cfg) as db:
        rep = build_report(db, cfg, args.acc_id)
    pf = rep["portfolio"]
    if not pf.get("holdings"):
        console.print("[yellow]本地没有持仓数据，先跑 `ftrade sync`")
        return 1

    t = Table(title=f"持仓 @ {rep['snapshot_date']}（本位币 {pf['base_currency']}）")
    for col in ("代码", "名称", "市场", "数量", "成本", "现价", "市值", "权重", "浮盈", "浮盈%"):
        t.add_column(col, justify="right" if col not in ("代码", "名称", "市场") else "left")
    for h in pf["holdings_detail"]:
        t.add_row(
            h["code"],
            str(h["name"] or ""),
            str(h["market"] or ""),
            _fmt(h["qty"], 0),
            _fmt(h["cost_price"], 3),
            _fmt(h["last_price"], 3),
            _fmt(h["market_val"]),
            f"{h['weight']:.1%}" if h["weight"] is not None else "-",
            _fmt(h["pl_val"]),
            f"{h['pl_ratio']:.2f}%" if h["pl_ratio"] is not None else "-",
        )
    console.print(t)
    console.print(
        f"总市值 {_fmt(pf['market_value'])} {pf['base_currency']}｜"
        f"浮动盈亏 {_fmt(pf['unrealized_pl'])}（{_fmt(pf.get('unrealized_pl_pct'))}%）｜"
        f"有效持仓数 {pf.get('effective_positions')}"
    )
    return 0


def cmd_deals(args, cfg) -> int:
    with _db(cfg) as db:
        df = repo.deals(db, start=args.start, end=args.end, code=args.code, acc_id=args.acc_id)
    if df.empty:
        console.print("[yellow]没有成交记录")
        return 1
    df = df.tail(args.limit)
    t = Table(title=f"成交记录（最近 {len(df)} 条）")
    for col in ("时间", "代码", "名称", "方向", "数量", "价格", "金额"):
        t.add_column(col)
    for _, r in df.iterrows():
        t.add_row(
            str(r["create_time"])[:16],
            r["code"],
            str(r["stock_name"] or ""),
            str(r["trd_side"]).replace("TrdSide.", ""),
            _fmt(r["qty"], 0),
            _fmt(r["price"], 3),
            _fmt(float(r["qty"] or 0) * float(r["price"] or 0)),
        )
    console.print(t)
    return 0


def cmd_trips(args, cfg) -> int:
    with _db(cfg) as db:
        rep = build_report(db, cfg, args.acc_id)
    trips = rep["round_trips"]
    if not trips:
        console.print("[yellow]还没有已平仓的完整交易")
        return 1
    t = Table(title=f"已平仓交易（FIFO 配对，最近 {args.limit} 笔）")
    for col in (
        "代码",
        "名称",
        "开仓",
        "平仓",
        "数量",
        "开仓价",
        "平仓价",
        "盈亏",
        "盈亏%",
        "持有天",
    ):
        t.add_column(col)
    for r in trips[: args.limit]:
        color = "green" if r["pnl"] > 0 else "red"
        t.add_row(
            r["code"],
            str(r["stock_name"] or ""),
            r["open_time"],
            r["close_time"],
            _fmt(r["qty"], 0),
            _fmt(r["open_price"], 3),
            _fmt(r["close_price"], 3),
            f"[{color}]{_fmt(r['pnl'])}[/{color}]",
            f"[{color}]{r['pnl_pct']:.2f}%[/{color}]",
            str(r["holding_days"]),
        )
    console.print(t)
    b = rep["behavior"]
    console.print(
        f"胜率 {b.get('win_rate', 0):.1%}｜盈亏比 {b.get('profit_factor')}｜"
        f"已实现盈亏 {_fmt(b.get('realized_pnl'))}｜平均持有 {b.get('avg_holding_days')} 天"
    )
    return 0


def cmd_report(args, cfg) -> int:
    with _db(cfg) as db:
        rep = build_report(db, cfg, args.acc_id)
    obs = observations(rep, cfg)
    rep["observations"] = [o.__dict__ for o in obs]

    if args.json:
        Path(args.json).write_text(
            json.dumps(rep, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        console.print(f"[green]已写入 {args.json}")

    pf, risk, bh = rep["portfolio"], rep["risk"], rep["behavior"]
    console.rule(f"组合报告 {rep['generated_at']}")
    console.print(
        f"[bold]持仓[/bold] {pf.get('holdings', 0)} 只｜市值 {_fmt(pf.get('market_value'))} "
        f"{pf.get('base_currency')}｜浮盈 {_fmt(pf.get('unrealized_pl'))}"
    )
    console.print(f"[bold]市场分布[/bold] {pf.get('by_market')}")
    console.print(f"[bold]币种分布[/bold] {pf.get('by_currency')}")
    if "note" not in risk:
        console.print(
            f"[bold]净值[/bold] {risk['start_date']}~{risk['end_date']}｜"
            f"累计 {risk['total_return']:.2%}｜最大回撤 {risk['max_drawdown']:.2%}｜"
            f"Sharpe {risk.get('sharpe')}"
        )
    else:
        console.print(f"[bold]净值[/bold] {risk['note']}")
    console.print(
        f"[bold]交易[/bold] 成交 {bh.get('deal_count', 0)} 笔｜完整交易 {bh.get('round_trips', 0)} 笔｜"
        f"胜率 {bh.get('win_rate', 0):.1%}｜已实现 {_fmt(bh.get('realized_pnl'))}"
    )

    milestone = rep.get("milestone")
    if milestone:
        label = f"（{milestone['label']}）" if milestone.get("label") else ""
        console.print(
            f"[bold]里程碑{label}[/bold] {_fmt(milestone['current'])} / "
            f"{_fmt(milestone['target'])}｜进度 {milestone['progress_pct']:.1f}%｜"
            f"距离目标还差 {_fmt(milestone['remaining'])}"
        )

    options = rep.get("options_monitor") or []
    if options:
        console.rule("持仓期权")
        ot = Table(show_header=True, header_style="bold")
        for col in (
            "代码",
            "方向",
            "到期",
            "剩余天",
            "行权价",
            "标的现价",
            "实值/虚值",
            "权利金变动%",
        ):
            ot.add_column(col)
        for o in options:
            money = "-"
            if o["moneyness_pct"] is not None:
                money = f"{'实值' if o['is_itm'] else '虚值'} {o['moneyness_pct']:.1f}%"
            flags = []
            if o["near_expiry"]:
                flags.append("临近到期")
            if o["assignment_watch"]:
                flags.append("实值空头call·留意指派")
            flag_txt = f" [yellow]({', '.join(flags)})[/yellow]" if flags else ""
            pct = o["premium_change_pct"]
            ot.add_row(
                o["code"] + flag_txt,
                "空" if o["direction"] == "SHORT" else "多",
                o["expiry"],
                str(o["days_to_expiry"]),
                _fmt(o["strike"], 2),
                _fmt(o["underlying_price"], 2) if o["underlying_price"] else "-",
                money,
                f"{pct:+.1f}%" if pct is not None else "-",
            )
        console.print(ot)
        console.print(
            "[dim]以上为逐笔合约的到期日/实虚值/权利金变动等事实数据，"
            "不包含是否平仓或展期的建议——这是需要你自己判断的交易决策。"
        )

    console.rule("观察")
    for o in obs:
        style = "yellow" if o.level == "warn" else "cyan"
        console.print(f"[{style}]· [{o.topic}] {o.message}")
    console.print(
        "\n[dim]以上为基于历史数据的事实性统计，不构成投资建议。建议引擎见 ROADMAP 的 Phase 2。"
    )
    return 0


def cmd_serve(args, cfg) -> int:
    import uvicorn

    from .web.app import create_app

    host = args.host or cfg.web.host
    port = args.port or cfg.web.port
    if host not in LOOPBACK and not args.allow_remote:
        # The panel has no login: anyone who can reach it reads the account.
        console.print(
            f"[red]拒绝监听 {host}：面板没有登录保护，任何能访问的人都能看到账户数据。"
            "确实需要请加 --allow-remote。"
        )
        return 1
    if host not in LOOPBACK:
        console.print(f"[bold red]警告：面板对 {host} 开放，没有任何访问控制。")
    app = create_app(cfg, allow_remote=host not in LOOPBACK)
    console.print(f"[green]面板启动：http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


# ---------- 入口 ----------


def cmd_margin_watch(args, cfg) -> int:
    from datetime import datetime

    from . import watch

    if args.test_email:
        watch.send_test_mail(cfg)
        console.print("[green]测试邮件已发出，请查收")
        return 0
    now = datetime.now().astimezone()
    if not args.force and not watch.market_open(now):
        return 0  # outside US hours: do not even connect to OpenD
    log_path = project_root() / "reports" / "margin_watch.log"
    with _db(cfg) as db:
        if args.opend_down:
            return watch.report_blind(cfg, db, now, "OpenD 未连接", log_path=log_path)
        try:
            with build_gateway(cfg, args.source) as gw:
                return watch.run_watch(cfg, db, gw, now, force=args.force, log_path=log_path)
        except Exception as exc:
            watch.report_blind(cfg, db, now, f"查询出错：{type(exc).__name__}", log_path=log_path)
            raise


def cmd_market_mail(args, cfg) -> int:
    from datetime import datetime
    from pathlib import Path

    from . import market_mail

    now = datetime.now().astimezone()
    if not args.force and not market_mail.in_open_window(now):
        return 0  # outside 09:35-10:30 New York: do not even connect to OpenD
    log_path = project_root() / "reports" / "market_open.log"
    with _db(cfg) as db:
        if args.opend_down:
            return market_mail.report_open_failure(cfg, db, now, "OpenD 未连接", log_path=log_path)
        try:
            with (
                market_mail.time_limit(market_mail.OPEN_TIMEOUT),
                build_gateway(cfg, args.source) as gw,
            ):
                return market_mail.run_open(
                    cfg,
                    db,
                    gw,
                    now,
                    dry_run=args.dry_run,
                    html_out=Path(args.html_out) if args.html_out else None,
                    log_path=log_path,
                    echo=console.print,
                )
        except Exception as exc:
            if not args.dry_run:
                market_mail.report_open_failure(
                    cfg, db, now, f"查询出错：{type(exc).__name__}", log_path=log_path
                )
            raise


def cmd_leverage_check(args, cfg) -> int:
    from datetime import datetime
    from pathlib import Path

    from . import leverage_watch

    now = datetime.now().astimezone()
    log_path = project_root() / "reports" / "leverage_rule.log"
    with _db(cfg) as db:
        return leverage_watch.run_leverage_check(
            cfg,
            db,
            now,
            dry_run=args.dry_run,
            force_summary=args.summary,
            log_path=log_path,
            echo=console.print,
            html_out=Path(args.html_out) if args.html_out else None,
        )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ftrade", description="富途只读持仓/交易分析平台")
    p.add_argument("-c", "--config", help="配置文件路径")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--acc-id", type=int, default=None, help="只看某个账户")
    # Also accepted after the subcommand. SUPPRESS keeps a subcommand that
    # was not given --acc-id from resetting the top-level value to None.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--acc-id", type=int, default=argparse.SUPPRESS, help="只看某个账户")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="生成 config.yaml 并初始化数据库").set_defaults(func=cmd_init)

    s = sub.add_parser("sync", help="从富途增量同步数据到本地")
    s.add_argument("--full", action="store_true", help="忽略断点，全量重拉历史")
    s.add_argument("--no-klines", action="store_true", help="跳过日线同步")
    s.add_argument("--source", choices=["futu", "mock"], default="futu", help="数据源")
    s.add_argument(
        "--cash-flow",
        action="store_true",
        help="同步分红/利息/出入金（按清算日逐日拉取，首次回补较慢，可中断续传）",
    )
    s.set_defaults(func=cmd_sync)

    sub.add_parser("positions", parents=[common], help="查看当前持仓").set_defaults(
        func=cmd_positions
    )

    s = sub.add_parser("deals", parents=[common], help="查看成交记录")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--code")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_deals)

    s = sub.add_parser("trips", parents=[common], help="查看 FIFO 配对后的完整交易")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(func=cmd_trips)

    s = sub.add_parser("report", parents=[common], help="输出组合分析报告")
    s.add_argument("--json", help="同时导出 JSON")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("margin-watch", help="美股盘中检查追保距离，过近时发邮件提醒")
    s.add_argument("--force", action="store_true", help="不在交易时段也检查一次")
    s.add_argument("--test-email", action="store_true", help="只发一封测试邮件")
    s.add_argument("--opend-down", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--source", choices=["futu", "mock"], default="futu", help="数据源")
    s.set_defaults(func=cmd_margin_watch)

    s = sub.add_parser("market-mail", help="美股开盘后发一封今晚加仓/减仓的提醒邮件")
    s.add_argument("--session", choices=["open"], default="open", help="目前只有开盘")
    s.add_argument("--dry-run", action="store_true", help="只打印邮件内容，不发信、不记状态")
    s.add_argument("--html-out", help="演练时把 HTML 写到这个文件，方便用浏览器预览")
    s.add_argument("--force", action="store_true", help="不在 9:35-10:30（纽约）也运行一次")
    s.add_argument("--opend-down", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--source", choices=["futu", "mock"], default="futu", help="数据源")
    s.set_defaults(func=cmd_market_mail)

    s = sub.add_parser("leverage-check", help="按均线+波动率规则检查杠杆，偏离时发邮件提醒")
    s.add_argument("--dry-run", action="store_true", help="只打印邮件内容，不发信、不记状态")
    s.add_argument("--summary", action="store_true", help="无论星期几都附上周报")
    s.add_argument("--html-out", help="演练时把 HTML 写到这个文件，方便用浏览器预览")
    s.set_defaults(func=cmd_leverage_check)

    s_serve = sub.add_parser("serve", help="启动本地 Web 面板")
    s_serve.add_argument("--host", help="覆盖配置里的监听地址")
    s_serve.add_argument("--port", type=int, help="覆盖配置里的端口")
    s_serve.add_argument(
        "--allow-remote", action="store_true", help="允许监听非本机地址（无登录保护，慎用）"
    )
    s_serve.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    cfg = load_config(args.config)
    try:
        return args.func(args, cfg)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        console.print(f"[red]出错：{exc}")
        if args.verbose:
            raise
        return 1


if __name__ == "__main__":
    sys.exit(main())
