# Open and close mails — design

Date: 2026-12-21. Status: proposed.

## Intent

The owner finds the current plain-text daily mail flat and wants two mails a
trading day, nicer to look at, arriving as a phone notification:

- **Open mail** (owner's words: "开盘当然是今天的操作建议，应该加还是减"):
  tonight's action under the leverage rule — add, reduce or hold, and how
  many shares — computed from live prices shortly after the US open.
- **Close mail**: the day's recap — net assets, beta vs target, distance to a
  call, recent trend — plus any leverage-rule events.

"Message reminder" is met by email: the owner gets Gmail notifications on
the phone ("实在不行就邮件吧"; they picked the HTML-mail option). No
third-party push service sees account data.

## Goals

- One open mail and one close mail per US trading day, HTML with a
  plain-text alternative part.
- The open mail's first screen answers one question: add or reduce, which
  ETF, roughly how many shares. Everything else is supporting detail.
- Charts embedded in the mail (render in Gmail web and the Gmail iOS app).
- Same rule numbers as `leverage-check` — one source of truth (`evaluate`
  and `analysis/leverage.py`), not a second implementation.

## Non-goals

- No new strategy logic, no swing or covered-call suggestions (owner
  declined them; see the leverage rule memory).
- No push services (Bark, Telegram, Pushover), no SMS.
- No change to the intraday margin watch (`margin-watch`, every 10 min).

## Anti-goals

- Anything that can trade. Only read-only quote/account queries; the
  read-only scan must stay green. Mails state numbers and share counts,
  never orders, and keep the existing "不是交易建议；下单请在富途 App 里自己操作" line.
- A pretty mail whose numbers differ from `leverage-check --dry-run` for
  the same data.
- More mail noise: the close mail **replaces** the current leverage-check
  mails, it does not add to them.

## Constraints

- Read-only invariant (`FORBIDDEN_CALLS`, `tests/test_readonly.py`).
- Futu rate limits: every query goes through `_request()`.
- Intraday numbers must never overwrite the daily snapshots: reuse
  `watch._intraday_report`'s throwaway-DB approach.
- SMTP password stays in the Keychain; `notify.send_mail` is the only sender.
- Gmail strips `<svg>`, `<style>` in some clients, `data:` image URIs and
  external CSS. Use inline styles, table layout, and PNG charts attached as
  `multipart/related` parts referenced by `cid:`.
- Owner is in Tokyo; US open is 22:30 JST in US summer time, 23:30 in winter.
- Repo artifacts in English; mail text in Chinese, matching existing mails.

## Approaches considered

1. **HTML email with inline-styled cards and embedded PNG charts — chosen.**
   Looks like a dashboard, works on the phone through Gmail notifications,
   no data leaves the existing mail path.
2. HTML email plus a one-line push (e.g. Bark). Louder notification, but
   holdings pass through a third-party server. Owner chose 1.
3. Better-formatted plain text. Smallest change, does not meet "酷炫".

## Design

### Open mail — `ftrade market-mail --session open`

- **When:** launchd every 10 minutes (like margin-watch); the command acts
  only when New York time is within 09:35–10:30 on a weekday, so DST needs
  no special handling, and sends at most once per New York date (state key
  `market_mail_open:<ny-date>` means *sent*). Holiday (the live quote's
  session date is not today): log, no mail, and no retry that day. Error
  (OpenD down, sync or quote failure): log and retry on the next slot; if
  still failing at 10:00 NY, send one short `【ftrade·开盘】未能生成：<reason>`
  mail (once per day, like `watch.report_blind`), so a missing mail is
  never read as "nothing to do".
- **Data:**
  - Live account: positions and account info via the same throwaway-DB sync
    as `watch._intraday_report`.
  - Live signal price: a new read-only gateway method
    `get_snapshot(codes) -> DataFrame` (code, last_price, prev_close,
    update_time) wrapping Futu's `get_market_snapshot`, through
    `_request()` and the K-line throttle; `MockGateway` implements it
    deterministically. `get_market_snapshot` is a quote call, not in
    `FORBIDDEN_CALLS`.
  - Daily closes from the main DB (read-only), with today's live price
    appended as a provisional close.
- **Computation:** refactor `leverage_watch.evaluate` so its core takes the
  closes series, the report and the previous regime as inputs; the open
  mail calls it with the provisional series and the intraday report. It
  writes no rule state (regime, assignment and event keys stay owned by the
  close run).
- **Content, top to bottom:**
  1. Verdict banner: 加仓 / 减仓 / 不动 (hold when |actual − target| ≤
     `drift`), with the share count from `rebalance_hint` in large type.
  2. Target vs actual beta as a horizontal bar gauge.
  3. QQQ live price and change, the 200-day MA, gap to the band edge, and a
     switch preview: the close price at which today would count toward a
     regime switch, and the target the other side would give.
  4. Options expiring today: in/out of the money, shares that would be
     assigned (from `covered_calls` / option monitor).
  5. Call sleeve value and multiple (if any).
  6. Chart: QQQ last 120 sessions with the 200-day MA and ±band.
- **Subject:** `【ftrade·开盘】减仓 TQQQ 约 120 股｜目标 0.56x / 实际 2.59x` (or 加仓 / 不动).

### Close mail — replaces the current leverage-check mail

- **When:** unchanged — `daily_report.sh` at 08:30 JST after the sync
  (≈ 2.5 h after the US close; uses settled data). Sent **every** trading
  day, not only on events.
- `leverage-check` keeps `evaluate` / `due_events` and its state keys; what
  changes is that it always sends, renders HTML, and puts due events
  (regime switch, assignment, drift, sleeve roll/goal) as coloured banners
  at the top. The subject keeps the existing priority order for events and
  falls back to a recap subject: `【ftrade·收盘】净资产 26,893（+1.2%）｜实际 2.59x / 目标 0.56x`.
  The Friday weekly summary becomes the Friday close mail with a week-over-
  week line (net assets and beta vs last Friday).
- **Content:** event banners; net assets and day change; beta gauge;
  per-holding beta contributions; distance to a call; rebalance hint;
  sleeve; milestone progress bar; charts: QQQ vs MA (as open) and net
  assets over the last 90 days from `account_snapshots`.

### Rendering — new module `ftrade/mailview.py`

- Pure functions: `render_open(ev) -> (subject, html, text)` and
  `render_close(ev, events) -> (subject, html, text)`. The text part is the
  existing `compose()` output (kept, so plain-text clients and tests keep
  working).
- Visual style: dark card (#111827 background, light text), one accent per
  verdict: reduce = orange, add = blue, hold = grey. Red/green avoided on
  purpose (Futu's CN convention is red = up, US is the opposite).
  Inline styles only, table layout, max width 600px, system fonts.
- Charts: matplotlib (new dependency, Agg backend) to PNG bytes at 2× for
  retina, attached as related parts. If chart rendering fails, the mail
  goes out without the chart.
- `notify.send_mail` gains optional `html` and `images: dict[cid, bytes]`
  parameters; with `html` it builds `multipart/alternative` (text + HTML)
  inside `multipart/related`.
- `--dry-run --html-out PATH` writes the HTML (with images inlined as data
  URIs for the browser preview only) so the owner can look before it goes
  live.

### Scheduling

- `install_launchd.sh` gains a third agent `com.ftrade.marketopen` running
  `scripts/market_open.sh` (OpenD reachability check, lock, logs to
  `reports/market_open.log`, like `daily_report.sh`).

- Subjects keep the `【ftrade` prefix (as `【ftrade·开盘】` / `【ftrade·收盘】`,
  and event subjects keep their current `【ftrade】杠杆规则：…` wording) so any
  existing mail filter still matches.
- The close mail sends once per signal date: the Monday 08:30 JST run and
  post-holiday runs, which follow no new session, do not repeat a recap.
  A partial sync still sends, with a stale-data banner.
- "Unchanged for the same data" means the computed numbers and the
  plain-text body; subjects change as described above.

## Decided by the owner

- Two mails: open = tonight's add/reduce action; close = recap.
- Delivery by email, HTML with charts; no push service.

## My calls (owner may override)

- Close mail stays at 08:30 JST inside the daily job rather than at the
  actual 06:00 close, so it uses the settled sync; and it replaces the
  event-only leverage mails, so the owner still gets two mails a day.
- Orange/blue instead of red/green.
- matplotlib as a dependency for charts.
- Open window 09:35–10:30 NY, first successful run sends; failure notice at 10:00 NY.

## Left to the builder

- Exact layout, spacing, font sizes; chart styling within the palette.
- Test structure (pure render functions are unit-tested; the snapshot
  method through the fake SDK in `tests/test_futu_gw.py`).
- How `evaluate` is split, as long as `leverage-check --dry-run` output is
  unchanged for the same data.
