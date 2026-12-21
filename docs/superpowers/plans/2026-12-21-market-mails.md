# Open and Close Market Mails Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Two HTML mails per US trading day: an open mail saying whether to add or reduce tonight, and a close mail with the day's recap, both computed from the existing leverage rule.

**Architecture:** `leverage_watch.evaluate` is split so its core takes closes, report and previous regime as inputs. The open run feeds it live data: a throwaway intraday sync plus a new read-only `get_snapshot` quote. The close run is the existing `leverage-check`, now sending daily. A pure `mailview` module renders HTML from the evaluation, `charts` draws PNGs, and `notify.send_mail` gains HTML and inline images.

**Tech Stack:** Python 3.11+, pandas, matplotlib (Agg, new dependency), stdlib `email`, launchd, the Futu SDK (`get_market_snapshot`).

**Spec:** `docs/superpowers/specs/2026-12-21-market-mails-design.md`

## Global Constraints

- Read-only: no `place_order`, `modify_order`, `cancel_order`, `unlock_trade` or `acctradinginfo_query`; `tests/test_readonly.py` must stay green. Every Futu query goes through `FutuGateway._request()`.
- Intraday numbers never touch the main DB's snapshots: reuse `watch._intraday_report`.
- Mail text is Chinese; code, comments and commits are English. Every mail keeps the line `以上是按规则和配置里的保证金率算出的数字，不是交易建议；下单请在富途 App 里自己操作。`
- Subjects start with `【ftrade`: `【ftrade·开盘】…`, `【ftrade·收盘】…`. Event subjects keep their current `【ftrade】杠杆规则：…` wording.
- HTML is inline-styled tables, max width 600px, system fonts, dark card `#111827`. Accents: reduce `#f97316` (orange), add `#3b82f6` (blue), hold `#6b7280` (grey). Never red or green for add/reduce.
- Charts are PNGs at 2× in `multipart/related`, referenced by `cid:`. A chart failure drops the chart, never the mail.
- `leverage-check --dry-run` keeps the same numbers and plain-text body for the same data; only the recap subject changes.
- The SMTP password is read only through `notify.keychain_password`.
- Run the suite twice, then `ruff check src tests scripts && ruff format --check src tests scripts`.

## Review Focus

1. US holiday at the open: the quote's session date is not today. Expect no mail, no failure notice and no retries that day. *(Task 6 test)*
2. OpenD down or the quote failing all window. Expect retries every slot, then exactly one `【ftrade·开盘】未能生成：…` mail at or after 10:00 NY. *(Task 6 test)*
3. The Monday 08:30 JST run, or the day after a holiday: the signal date is the same as the last close mail. Expect no second close mail. *(Task 7 test)*
4. Net assets unknown (`actual` is None) or no hint rows. Expect both renderers to produce a mail showing "—", not a crash. *(Task 5 test)*
5. An option expiring today, in the money. The open mail lists it with the shares that would be assigned. *(Task 5 test)*

---

### Task 1: Read-only snapshot quote in the gateway

**Files:**
- Modify: `src/ftrade/gateway/base.py` (Protocol), `src/ftrade/gateway/futu_gw.py`, `src/ftrade/gateway/mock.py`
- Test: `tests/test_futu_gw.py`, `tests/test_mock_gateway.py` (create if absent; else the existing mock test file)

**Interfaces:**
- Produces: `Gateway.get_snapshot(codes: list[str]) -> pd.DataFrame` with columns `code, last_price, prev_close, update_time` (`update_time` is a `"YYYY-MM-DD HH:MM:SS"` New York string).

- [ ] **Step 1: Write the failing tests**

```python
def test_snapshot_goes_through_the_kline_throttle_and_normalizes(gw):
    _QuoteCtx.snapshots = [(RET_OK, pd.DataFrame([{"code": "US.QQQ", "last_price": 680.1,
        "prev_close_price": 676.72, "update_time": "2026-12-21 09:36:02"}]))]
    df = gw.get_snapshot(["US.QQQ"])
    assert df.to_dict("records") == [{"code": "US.QQQ", "last_price": 680.1,
        "prev_close": 676.72, "update_time": "2026-12-21 09:36:02"}]

def test_mock_snapshot_is_deterministic_and_uses_the_last_mock_price():
    a = MockGateway(cfg).get_snapshot(["US.QQQ"]); b = MockGateway(cfg).get_snapshot(["US.QQQ"])
    assert a.equals(b) and list(a.columns) == ["code", "last_price", "prev_close", "update_time"]
```

Add a `get_market_snapshot(self, codes)` method to the fake `_QuoteCtx` in `tests/test_futu_gw.py` that pops from `_QuoteCtx.snapshots`.

- [ ] **Step 2: Run `pytest tests/test_futu_gw.py -q -k snapshot`.** Expect FAIL: `AttributeError: get_snapshot`.
- [ ] **Step 3: Implement.** `FutuGateway.get_snapshot` calls `self._request(self._th_kline, "获取行情快照", lambda: ctx.get_market_snapshot(codes))` and renames `prev_close_price` to `prev_close`. `MockGateway` takes the last price in `self.prices[code]`, uses the previous one as `prev_close`, and today's date at `09:35:00`. Add the method to the `Gateway` Protocol.
- [ ] **Step 4: Run the whole suite.** Expect PASS, including `tests/test_readonly.py`.
- [ ] **Step 5: Commit:** `feat(gateway): read-only market snapshot quote`.

### Task 2: HTML mail with inline images

**Files:**
- Modify: `src/ftrade/notify.py`
- Test: `tests/test_notify.py`

**Interfaces:**
- Produces: `send_mail(to, user, subject, body, password_fn=..., smtp_factory=..., service=..., html: str | None = None, images: dict[str, bytes] | None = None) -> None`. With `html`, the message is `multipart/alternative`: text first, then HTML, with each image attached as a related `image/png` part with `Content-ID: <cid>`.

- [ ] **Step 1: Write the failing test** `test_send_mail_with_html_attaches_text_html_and_cid_images`. Use the existing fake SMTP. Assert:
  - the sent message `is_multipart()`;
  - `get_body(("plain",)).get_content()` equals body;
  - `get_body(("html",))` contains `cid:qqq`;
  - one part has `Content-ID` `<qqq>` and type `image/png`.
  Keep the existing plain-text test unchanged; it proves the old path.
- [ ] **Step 2: Run `pytest tests/test_notify.py -q`.** Expect FAIL: unexpected keyword `html`.
- [ ] **Step 3: Implement** with `EmailMessage.add_alternative(html, subtype="html")`, then `get_payload()[1].add_related(png, "image", "png", cid=f"<{cid}>")` for each image.
- [ ] **Step 4: Run.** Expect PASS.
- [ ] **Step 5: Commit:** `feat(notify): HTML mail with inline images`.

### Task 3: Split `evaluate`; add the switch preview

**Files:**
- Modify: `src/ftrade/leverage_watch.py`, `src/ftrade/analysis/leverage.py`
- Test: `tests/test_leverage.py`

**Interfaces:**
- Produces:
  - `leverage_watch.evaluate_from(cfg, closes: pd.Series, prev_above: bool | None, rep: dict, fresh_deals: pd.DataFrame, assign_seen: str) -> dict`. This is today's `evaluate` body after the DB reads; it returns the same dict.
  - `evaluate(cfg, db)` becomes: the DB reads, then `evaluate_from`.
  - `leverage.switch_preview(closes: pd.Series, above: bool, s: dict) -> dict` returns `{"side": "above" | "below", "price": float, "days_left": int, "target_after": float, "vol": float}`.
    - `closes` ends with today's provisional close.
    - `price` is the close today that would put today past the other band. Solve `c / ((sum of the previous ma_days−1 closes + c) / ma_days) = 1 ± band` for `c`.
    - `days_left` = `confirm_days` − (the number of consecutive closes before today already past that band), floored at 1. It counts today.
    - `target_after = target_beta(not above, vol, s)`.

- [ ] **Step 1: Write the failing tests.**
  - `test_evaluate_from_matches_evaluate_on_the_mock_db`: build the DB like `_db(...)` in the existing tests, then assert `evaluate(cfg, db)` equals `evaluate_from(...)` called with the same inputs, key by key.
  - `test_switch_preview_price_puts_today_exactly_on_the_band`: closes 199×100 then today 100, `above=False`, band 0.01, ma_days 200. Assert `price == pytest.approx(1.01 * 199 * 100 / (200 - 1.01))`, `days_left == 2`, `side == "above"`.
  - `test_switch_preview_counts_yesterday_already_past_the_band`: as above, but yesterday's close is past +1% of its MA. Assert `days_left == 1`.
- [ ] **Step 2: Run `pytest tests/test_leverage.py -q`.** Expect FAIL: missing names.
- [ ] **Step 3: Implement** both, moving code without changing it. The `rep` passed in is the `build_report` result.
- [ ] **Step 4: Run the whole suite twice and `ftrade -c config.yaml leverage-check --dry-run`.** Expect the same output as before the change; compare against a copy saved before Step 3.
- [ ] **Step 5: Commit:** `refactor(leverage): evaluate from inputs; switch preview`.

### Task 4: Charts

**Files:**
- Create: `src/ftrade/charts.py`
- Modify: `pyproject.toml` (add `matplotlib>=3.8` to `dependencies`)
- Test: `tests/test_charts.py`

**Interfaces:**
- Produces:
  - `signal_chart(closes: pd.Series, s: dict, sessions: int = 120) -> bytes`: closes, the `ma_days` average and the ±band lines, last `sessions` sessions.
  - `equity_chart(curve: list[dict], days: int = 90) -> bytes`: the `snap_date` and `total_assets` records from `rep["equity_curve"]`.
  - Both return PNG bytes: Agg backend, dark background `#111827`, 1200×500 px (600×250 at dpi 200), no title (the mail carries it).

- [ ] **Step 1: Write the failing tests.** Both functions return bytes starting with `b"\x89PNG"`. `signal_chart` with fewer than `ma_days` closes still returns a PNG, showing the price line only.
- [ ] **Step 2: Run.** Expect FAIL: no module.
- [ ] **Step 3: Implement.** Call `matplotlib.use("Agg")` before importing pyplot. Close every figure.
- [ ] **Step 4: Run `pip install -e ".[dev]"`, then the tests.** Expect PASS.
- [ ] **Step 5: Commit:** `feat: PNG charts for the market mails`.

### Task 5: `mailview` renderers

**Files:**
- Create: `src/ftrade/mailview.py`
- Test: `tests/test_mailview.py`

**Interfaces:**
- Consumes: the evaluation dict (Task 3), `switch_preview` (Task 3), `compose` from `leverage_watch` for the text part.
- Produces:
  - `render_open(ev: dict, preview: dict, quote: dict, expiring: list[dict], now: datetime) -> tuple[str, str, str]` returns `(subject, html, text)`.
    - `quote` is `{"last_price", "prev_close"}`.
    - `expiring` holds the option rows with `days_to_expiry == 0`, with `itm` and `shares` fields.
    - The HTML references `cid:signal`.
  - `render_close(ev: dict, events: list[dict], day_change: float | None, week_change: float | None, now: datetime) -> tuple[str, str, str]`. The HTML references `cid:signal` and `cid:equity`.
  - `verdict(ev: dict) -> tuple[str, str]` returns `("减仓" | "加仓" | "不动", accent hex)`. It is "不动" when `actual` is None or `abs(actual.beta − target) <= settings.drift`.

Fixed copy:
- Open subject: `【ftrade·开盘】{verdict} {ETF} 约 {n} 股｜目标 {t:.2f}x / 实际 {a:.2f}x`. On 不动 it is `【ftrade·开盘】不动｜目标 … / 实际 …`.
- Close recap subject: `【ftrade·收盘】净资产 {net:,.0f}（{day:+.1%}）｜实际 {a:.2f}x / 目标 {t:.2f}x`.
- Event subjects come from `compose()` unchanged.
- Switch preview line: `收盘若{'≥' if side=='above' else '≤'} {price:.2f}，{'今天' if days_left==1 else f'连续 {days_left} 天'}就切到均线{'上方' if side=='above' else '下方'}，目标变为 {target_after:.2f}x`.

Close mail sections, in order:
1. Event banners.
2. Net assets and day change; on Fridays, a week-change line: `本周 {week:+.1%}`.
3. Beta gauge.
4. Holding contributions.
5. Distance to a call.
6. Rebalance hint.
7. Sleeve.
8. Milestone bar.
9. Both charts.

Open mail sections: the five listed in the spec, then the chart.

- [ ] **Step 1: Write the failing tests.**
  - `test_open_reduce_subject_and_orange_banner`: start from `_sleeve_ev`-style data with actual 2.59 and target 0.56. Assert the subject starts `【ftrade·开盘】减仓 TQQQ 约`, the HTML contains `#f97316` and `cid:signal`, and the HTML does not contain `<style` or `<svg`.
  - `test_open_hold_when_within_drift`: grey accent; subject `【ftrade·开盘】不动｜`.
  - `test_open_lists_an_in_the_money_option_expiring_today`: the HTML contains `TQQQ261221C54000` and `200 股`.
  - `test_renderers_survive_unknown_net_assets`: `actual=None`, `hint=[]`, `net_assets=None`. Both return a subject, and the HTML contains `—`.
  - `test_close_recap_subject_and_text_part_is_compose_body`: no events. Assert the subject starts `【ftrade·收盘】净资产`, and that `text == compose(ev, [], now)[1]`.
  - `test_close_event_subject_unchanged`: with a `regime` event, the subject equals `compose(ev, events, now)[0]`.
  - `test_switch_preview_copy`: the open HTML contains `收盘若≥ 692.00，连续 2 天就切到均线上方，目标变为 0.90x` for a matching preview dict.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.** Use small helpers: `_card`, `_row`, `_gauge(target, actual, max_beta=4.0)` (a two-cell table whose widths are percentages), `_banner(text, accent)` and `_money`, which reuses `notify._money`. Escape every dynamic string with `html.escape`.
- [ ] **Step 4: Run.** Expect PASS. Then write a sample to `/tmp` with a tiny script and open it in a browser to eyeball it. Remove the script afterwards.
- [ ] **Step 5: Commit:** `feat: HTML renderers for the open and close mails`.

### Task 6: The open run, CLI, script and launchd job

**Files:**
- Create: `src/ftrade/market_mail.py`, `scripts/market_open.sh`, `scripts/install_market_open.sh`. These mirror `margin_watch.sh` and `install_margin_watch.sh`: an every-600s agent `com.ftrade.marketopen`. This is my call; it replaces the spec's note about `install_launchd.sh`, to match the existing per-job installer pattern.
- Modify: `src/ftrade/cli.py`
- Test: `tests/test_market_mail.py`

**Interfaces:**
- Consumes: `watch._intraday_report`, `gateway.get_snapshot`, `evaluate_from`, `switch_preview`, `render_open`, `charts.signal_chart`, `send_mail(html=, images=)`.
- Produces:
  - `in_open_window(now: datetime) -> bool`: a weekday, 09:35 ≤ NY time < 10:30.
  - `run_open(cfg, db, gateway, now, sender=notify.send_mail, dry_run=False, html_out: Path | None = None, log_path=Path("reports/market_open.log")) -> int`.
  - `report_open_failure(cfg, db, now, reason, sender=notify.send_mail, log_path=...) -> int`.
  - State keys: `market_mail_open:<ny-date>` = sent; `market_mail_open_holiday:<ny-date>`; `market_mail_open_failed:<ny-date>`.
  - CLI: `ftrade market-mail --session open [--dry-run] [--html-out PATH] [--force] [--source futu|mock] [--opend-down]`. Outside the window it returns 0 without connecting, unless `--force` is given.

Flow of `run_open`:
1. Return 0 if the `sent` or `holiday` key is set.
2. Get the quote for `signal`. If the date of `update_time` is not the NY date, set the `holiday` key, log, and return 0.
3. Take the main-DB closes up to yesterday and append today's `last_price` under the NY date.
4. Call `evaluate_from` with `rep = _intraday_report(...)`, `prev_above` from `REGIME_KEY`, and empty deals.
5. Compute `switch_preview`. `expiring` = the option rows with `days_to_expiry == 0`, with the assigned share count from `covered_calls`.
6. Render, then send with `images={"signal": signal_chart(...)}`; if the chart raises, use `{}`.
7. Set `sent`.

Errors: the CLI catches them, logs, and calls `report_open_failure`. That function mails once per NY date, only when NY time ≥ 10:00, using the subject `【ftrade·开盘】未能生成：{reason}`.

`market_open.sh`:
- When OpenD is unreachable, it runs `ftrade market-mail --session open --opend-down`, which calls `report_open_failure(..., "OpenD 未连接")`.
- Otherwise it runs under the same 300-second perl alarm as `margin_watch.sh`.

- [ ] **Step 1: Write the failing tests.** Use the mock gateway and a frozen `now`.
  - `test_open_window_is_0935_to_1030_new_york`: check 09:34, 09:35, 10:29 and 10:30 EST, a Saturday, and a summer-time date.
  - `test_open_sends_once_per_new_york_day`: run twice; the sender is called once and the sent key is set.
  - `test_open_holiday_quote_sends_nothing_and_stops_retrying`: the stub gateway's quote is dated yesterday. Expect no sender call, the holiday key set, and that a second run doesn't call `get_snapshot`.
  - `test_open_failure_mails_once_after_ten`: `report_open_failure` at 09:45 sends nothing; at 10:05 and 10:15 it sends exactly once.
  - `test_open_dry_run_writes_html_and_no_state`: `html_out` exists and contains `【ftrade·开盘】`; no keys are set.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement** `market_mail.py` and the CLI wiring, following `cmd_margin_watch`. Write both scripts and `chmod +x` them.
- [ ] **Step 4: Run the suite twice, ruff, and `ftrade -c config.yaml market-mail --session open --force --dry-run --html-out /tmp/open.html`.** Expect the HTML written. Then open `/tmp/open.html` in a browser and look at it.
- [ ] **Step 5: Commit:** `feat: open mail with tonight's add/reduce verdict`.

### Task 7: Close mail replaces the event-only leverage mail

**Files:**
- Modify: `src/ftrade/leverage_watch.py` (`run_leverage_check`), `src/ftrade/cli.py` (`--html-out` on `leverage-check`)
- Test: `tests/test_leverage.py`

**Interfaces:**
- Consumes: `render_close`, `charts.signal_chart`, `charts.equity_chart`, `send_mail(html=, images=)`.
- Produces:
  - `run_leverage_check(..., html_out: Path | None = None)` sends one mail per signal date: state key `lev_rule_close:<state date>`. It sends even when `events` is empty, records the event keys as today, and leaves `REGIME_KEY` and `ASSIGN_KEY` handling unchanged.
  - `day_change` and `week_change` come from `ev`'s report `equity_curve`. `day_change` is last vs previous point. `week_change` is set only when the state date is a Friday: last vs the last point at or before 7 days earlier.
  - Both values are None when the points are missing. `evaluate_from` adds `ev["equity_curve"] = rep["equity_curve"]`.
  - A partial sync shows the banner `数据可能不完整：今天的同步只完成了一部分`. It is driven by `db.get_state("last_sync_status") == "partial"`.

- [ ] **Step 1: Write the failing tests.**
  - `test_close_mail_sends_daily_without_events`: midweek, on target. The sender is called once with `html` and both images.
  - `test_close_mail_not_repeated_for_the_same_signal_date`: a second run with the same closes sends nothing. This covers the Monday 08:30 JST run.
  - `test_failed_send_records_nothing_so_the_next_run_retries` is the existing test; it must still pass.
  - `test_friday_close_mail_has_the_week_line`.
  - `test_partial_sync_banner`.
  Update `test_quiet_when_on_target_midweek`: it now expects one recap mail. Rename it `test_on_target_midweek_sends_only_the_recap`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.** In `compose`, the no-event fallback subject becomes the `render_close` recap subject. The `summary` kind no longer changes the subject; it only adds the week line.
- [ ] **Step 4: Run the suite twice, ruff, and `ftrade -c config.yaml leverage-check --dry-run`.** Expect the same body numbers as before, with the new recap subject. Then run `--html-out /tmp/close.html` and look at the result.
- [ ] **Step 5: Commit:** `feat: daily HTML close mail`.

### Task 8: Docs, mirror files and install

**Files:**
- Modify: `CLAUDE.md` and `AGENTS.md`, changed together. In the scripts paragraph, add `market_open.sh` / `install_market_open.sh`. In the `leverage` bullet, say the close mail is sent daily and the open mail comes from `market-mail --session open`.
- Modify: `config.example.yaml`, the leverage-rule comment: "每天收盘后发一封收盘邮件（有事件时标题写事件）；开盘邮件见 ftrade market-mail".
- Modify: `README.md`, if it lists the mails; match its Chinese prose.

- [ ] **Step 1: Make the edits.** Run `git diff --stat` and check that both mirror files changed.
- [ ] **Step 2: Run the suite twice and ruff.** Expect PASS.
- [ ] **Step 3: Commit:** `docs: open and close mails`.
- [ ] **Step 4: Merge and push.** Run `git switch main && git merge --no-ff feat/market-mails`, push `main`, and delete the branch.
- [ ] **Step 5: Ask the owner before installing the launchd job.** It needs their login session for the Keychain. They run `scripts/install_market_open.sh` themselves, or we run it with their approval. Check `reports/market_open.log` after the first window.
