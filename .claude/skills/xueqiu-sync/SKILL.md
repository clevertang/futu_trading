---
name: xueqiu-sync
description: Draft posts for the owner's Xueqiu (雪球) account from this repo's trading data, and save them as Xueqiu drafts. Use when asked to sync operations to Xueqiu, write a 雪球 post or summary, catch up on posts, or after a sync shows new trades the owner wants to share. Covers per-operation posts and multi-month summaries, with a share-mode dashboard image.
---

# Xueqiu sync

Turn what happened in the account into a post in the owner's own voice, backed
by numbers that match an attached image, and leave it as a **draft** on
Xueqiu for the owner to finish and publish.

Account: https://xueqiu.com/u/7394617568 (`sz_tangxin`, real-name verified).
The owner is logged in to Xueqiu in their own Chrome; work through Claude in
Chrome (load the `claude-in-chrome` skill first).

## Hard rules

These exist because the post is public, under a real name, and permanent.

1. **Never publish.** Save as a Xueqiu draft only. Publish solely when the
   owner says so in chat for that specific post. If no draft option can be
   found, stop and ask — do not click 发布 as a fallback.
2. **Never invent the owner's reasoning.** Numbers and events come from the
   data; *why* something was done is theirs. Leave `【……】` placeholders
   (e.g. `【为什么减仓 PDD】`) and point them out when showing the draft.
3. **No recommendation language.** Posts say what was done and what resulted.
   No "建议", "应该", no forecasts presented as the account's view unless the
   owner writes them.
4. **Period figures describe the period only.** Everything under a period
   title comes from `scripts/xueqiu_facts.py` / share mode for exactly those
   dates. Today's holdings, net assets or leverage may appear only in a
   section explicitly headed 当前持仓 / 当前状态 with its date.
5. **Call broker events what they are.** A lapsed option is 到期作废, an
   exercise is 被行权 (提前被行权 if early) and the matching share fill is
   its delivery, not a sale the owner placed. Use the fact sheet's labels.
6. **Nothing that identifies the brokerage account.** No account numbers. No
   screenshots of the normal dashboard, and never of the 账户与数据 tab —
   images come only from share mode.
7. **Text and image must agree.** Same dates, same currency, same totals.
   If you round in the text, round from the fact-sheet figure.

## Workflow

### 1. Make the data current

```bash
source .venv/bin/activate
python -c "import sqlite3;from ftrade.config import load_config as l;c=l();print(sqlite3.connect(c.db_path).execute(\"select key, value from sync_state where key in ('last_sync_at','last_sync_status')\").fetchall())"
```

`last_sync_status` is `partial` when some account or step failed (the
sync then exits 3): `last_sync_at` moved, but not everything came
through. Check `reports/daily.log` for the failed list before writing.

If it is older than the last trading day and OpenD is up
(`nc -z 127.0.0.1 11111`), run `scripts/daily_report.sh` (it holds the sync
lock; do not run a second sync alongside it). The dashboard must be serving
for images: `ftrade serve --port 8791`.

### 2. Find where the last post left off

Open the profile in Chrome and read the date of the newest post. The new
period starts there. Trades dated on that same day may already be in the
last post — compare section 2 of the fact sheet for that date against the
post's text and say which way you resolved it.

### 3. Choose the shape

- **Per-operation post** (the normal case going forward): one post per
  batch of the owner's own orders — typically a day. Expiries alone are not
  worth a post unless the owner asks.
- **Summary post** (catching up a gap of months): one post per natural
  period — a half-year, a quarter, or a change of strategy. Two to three
  posts for a year is about right; do not produce a post per month.

### 4. Gather facts and the image

```bash
python scripts/xueqiu_facts.py --start START --end END
scripts/share_snapshot.sh START END reports/xueqiu/NAME.png      # period image
scripts/share_snapshot.sh holdings reports/xueqiu/holdings-DATE.png  # 当前持仓 image
```

**Every post ends with a 当前持仓 section**, at the owner's request: the
fact sheet's section 3 as text, headed with its snapshot date (`当前持仓（10
月 1 日）：`), and the holdings image under it. The holdings view shows
capital, weights, positions and options as of the latest snapshot and
nothing from any period, so it can follow period figures without being
mistaken for them. Sync first, or it shows yesterday.

The section also opens with this year's and this month's result -- the fact
sheet's section 4, which the holdings image shows as its first panel. The
owner asked for both on every post, **including open positions** (收益（含
浮盈）), not just realised. The month is read from net-asset snapshots. The
year has no snapshot before it (they start 2026-09-10), so it is rebuilt
from the holdings on Jan 1 at the traded year-end close; the sheet says so,
and the image marks it 按年初持仓重建. Quote the 含浮盈 figures as the
return and the 已实现 ones as what they are; never present realised as the
account's return.

Summary posts carry two
images (period, then holdings); per-operation posts usually only the
holdings one, since a one-day period image is nearly empty.

`share_snapshot.sh` renders the dashboard in share mode (period figures only,
exact dates in the banner, today's state hidden) at 2× through headless
Chrome with a throwaway profile. Headless Chrome here is slow and sometimes
never exits, so each call is capped (`CALL_TIMEOUT_S`, default 240) and
retried (`ATTEMPTS`, default 3): allow several minutes and run it in the
background. `reports/` is gitignored.

Look at the image before using it: confirm the banner dates and that the
headline figure equals the fact sheet's.

### 5. Draft in the owner's style

From the owner's 24 posts (2024-07 → 2025-05):

- **Title**: date first, then a short plain claim.
  `2024-11-26本周亏损20%` · `2024-11-05计划两周内清仓中概` ·
  `美股2024-10-17操作：无操作` · `2025-05-12美股纪实`
- **Body**: short lines, first person, no headings, no marketing tone.
  Concrete contracts: strike, expiry, premium, what happens if exercised
  (e.g. `卖了本周五255的call，8块钱`).
- **Candid about losses and mistakes** (`中概确实决策失误`); do not soften.
- Often opens with 当前持仓如下 / 昨日操作 and ends with the plan
  (`今晚计划……`) — the plan is the owner's to write: placeholder.
- Images: the holdings snapshot always; the period snapshot for summaries.

Per-operation skeleton:

```
YYYY-MM-DD 【一句话概括】

操作：
卖出开仓 TQQQ 10-09 81 call 1张，1.56
TQQQ 09-28 80 call 2张到期作废
【为什么这么做】

当前持仓（MM-DD）：
今年收益（含浮盈）+35.2%，本月 +8.5%；今年已实现 +7,681
TQQQ 600股，上面卖了……
```

**Choosing the title — test it against the owner's own history.** Run
`python scripts/xueqiu_stats.py report` (step 7 keeps its data current)
before proposing a title, and bring what it shows into the proposal, not
general advice about what gets read. Read the per-year tables, not just the
pooled one: 2024's posts drew several times 2026's reads whatever their
titles, so a pooled gap is often just the year (headline names looked like a
win pooled; within 2024 they made no difference). Change one thing per post,
record it with `xueqiu_stats.py note "TITLE" "what was tried"`, and judge it
only once the post is a few days old. A title still states the period's
facts — no loss, gain or drama the numbers do not show (hard rule 4).

**What actually decides reach (measured 2026-11-28).** The account has 18
followers. A post the feed does not pick up settles at 100–800 reads; one it
picks up gets 5,000–78,000, often **days later** (the 10-20 post had 45
reads two days in and 31,600 two weeks later). Likes and comments stay near
zero either way, so 阅读 is feed impressions, not engaged readers. Judge a
change by the report's 被推荐 (picked up / posts) columns, never by one
post's reads or by a median, and only after a week. What the data shows so
far, as hints, not rules:

- Every 2026 post naming PDD/拼多多 or another hot name in the title was
  picked up (3/3); posts naming only TQQQ/QQQ mostly were not. When the
  period genuinely involves a widely followed name or event (NVDA, 中期选举,
  加息), put it in the title — never invent a link (hard rule 4).
- The biggest hit (11-01) is the only post with a redacted original Futu App
  screenshot of a broker event (强平通知). Using one is the owner's call
  each time, redacted as then; it is not covered by hard rule 6's images.
- Six posts in a row about the same TQQQ loss story were all followers-only.
  Fresh angles (a tool story, a news event, a number people search for) did
  better than another day of the same log.
- Two posts ten hours apart (11-25 and 11-26) both stayed under 100. Merge
  same-day thoughts into one post; use a comment for a short follow-up.
- `$TQQQ$`-style stock tags (they put a post on the stock's discussion page)
  have been tried once, with unrelated names. Tagging the post's actual
  symbols was first tried on 2026-12-02 (`$TQQQ$ $QQQ$`, with Anthropic
  in the title; logged in `experiments.json`). Judge it around 12-09 and
  record the result here before repeating it.

### 6. Review, then save as draft

Show the complete title, body, image path and the list of `【】`
placeholders in chat. Only after the owner approves, write it in the
long-form editor, which **autosaves to drafts** — there is no save button:

1. Open https://mp.xueqiu.com/writeV2/?position=pc_creator_post (创作者中心 →
   发布长文). The editor has only 预览 and **发布**; never click 发布.
2. **Wait for the editor to finish loading** (take a screenshot) before
   typing. Text typed straight after navigation is silently dropped — that
   once produced an untitled, image-only draft.

   **The tab must be on screen.** Check `document.visibilityState`; if it
   is `hidden` (Chrome minimised, or the window behind others), Chrome
   freezes the page: screenshots, `find` and `file_upload` time out, typed
   keys are dropped, an upload never sends, and the editor never autosaves
   — the counter stays at `草稿 (0)`. Opening a new tab does not help. Ask
   the owner to bring that Chrome tab to the front and re-check before going
   on; nothing written while hidden is saved.
3. Click the title box (use its ref from `find`, "请输入标题") and type the
   title. Enter does **not** move to the body — it keeps typing into the
   title. Titles have a length cap: the editor shows
   `标题已超出N个字，无法发布`; shorten until it disappears.
4. Reach the body by script, not by clicking: screenshots of this page can
   come back tiled (four half-size copies), and then pixel coordinates miss.
   The body is the single `.ProseMirror` element:

   ```js
   const pm = document.querySelector('.ProseMirror'); pm.focus();
   const r = document.createRange(); r.selectNodeContents(pm); r.collapse(false);
   getSelection().removeAllRanges(); getSelection().addRange(r);
   ```

   Then type, one paragraph per `Enter` (a second `Enter` leaves a large
   gap); plain text only, the editor does not render Markdown.

   Faster and verified twice (2026-10-13, 10-19): paste the whole body in
   one synthetic event — a synthetic `⌘A` keydown first, so the editor's own
   selection covers the body (a DOM selection alone is ignored; the paste
   then lands at the end):

   ```js
   pm.dispatchEvent(new KeyboardEvent('keydown', {key: 'a', code: 'KeyA', keyCode: 65, metaKey: true, bubbles: true, cancelable: true}));
   const dt = new DataTransfer();
   dt.setData('text/plain', lines.join('\n'));
   dt.setData('text/html', lines.map(l => '<p>' + l + '</p>').join(''));
   pm.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
   ```

   The title takes the native setter: `Object.getOwnPropertyDescriptor(
   HTMLTextAreaElement.prototype, 'value').set.call(ta, title)` and then an
   `input` event. A whole-body paste is also the safe way to correct a draft
   — it replaces everything instead of typing over a selection. After typing,
   read `document.querySelector('.ProseMirror').innerText` back and compare
   it with the approved draft — do not trust the type action alone.

   To correct a published post (`https://mp.xueqiu.com/writeV2/edit/<id>`),
   paste a modified copy of `pm.innerHTML` so images and stock tags survive.
   Select all with a synthetic `Meta+A` keydown on the editor first; a DOM
   range selection is ignored and the paste lands *next to* the old body,
   doubling it (reload to discard). Copy only after the editor's `img`
   count matches the live post's: images load late, and copying early
   republishes the post without them.
5. Stock tags, if the post carries any, go in before the image. Click the
   end of the last paragraph, press `End Enter`, then click the toolbar's
   `$` button (tooltip 添加股票) and pick the stock from the list that
   opens (type a code into its box if it is not listed). The editor
   inserts a blue tag such as `$纳指3X做多-ProShares(TQQQ)$`; plain typed
   `$TQQQ$` text is not a tag. Repeat for each symbol, read the last line
   back, and confirm `tagsForWeb` on the live post (the timeline
   call under 7. Track how posts do) lists them, e.g. `";TQQQ,QQQ"`.
6. Upload the image **last**, through the first `type=file` input (the
   toolbar image button) with the file-upload tool — it lands at the cursor.
   Placing the cursor before an existing image does not work, so do not
   upload first. Xueqiu watermarks it with the account name.
7. Wait for `已经保存至草稿` and the `草稿 (N)` counter to go up, then open
   https://mp.xueqiu.com/draft/long and confirm the title is listed as 未发布.
8. Close the tabs you opened.

**Publishing** (only when the owner has said so in chat, for those posts):
the 发布 button does not respond to a ref click. Click it at its position in
a fresh screenshot's coordinate frame (that frame can differ from the page's
CSS pixels). Success shows as a redirect to https://mp.xueqiu.com/ — then
confirm on the profile that the post appears **once** before publishing the
next. If a click seems to do nothing, check the profile before clicking
again, so a slow publish is never doubled. Publish in reading order: a post
that refers to "上一篇" must go after the one it means.

A draft that went wrong is not deleted; reopen it with 修改 and fix it, and
tell the owner.

**Editing a paragraph in an existing draft** (e.g. filling a `【】`
placeholder):

- **Never type over a selection.** Doing so silently drops every ASCII
  character — digits, Latin letters, `%`, `-` — and keeps only the Chinese;
  `4,051` vanished and the garbled text autosaved.
- Select the paragraph with a real triple-click (its ref from `find`, or
  coordinates from a fresh screenshot), confirm with
  `getSelection().toString()`, press `Delete`, confirm the paragraph is now
  empty, then type on the empty line and read it back.
- A selection set by script is not honoured by key presses; keys need a real
  click first. If a click lands on the wrong paragraph, `cmd+z` undoes it.
- Edit bottom-up when changing several paragraphs, so earlier positions do
  not shift.
- When the same reasoning would appear in more than one post, say it once and
  refer back (`看好的逻辑上一篇说过`) rather than repeating it.

### 7. Track how posts do

Capture within a day of publishing as well as later: the day-one figure is
what shows whether a hit came from the feed at once or from a later wave.

Xueqiu shows only each post's running totals, so growth exists only if they
are captured repeatedly: capture on every sync, and again a few days after a
post goes out. Open https://mp.xueqiu.com/list/article/ (长文管理) and read
every page with this — tab-separated rows, because the tool truncates long
results; if it is cut off, read the remaining pages in a second call:

```js
const grab = () => { const t = document.body.innerText.split('\n').map(s => s.trim()).filter(Boolean); const rows = [];
  for (let i = 0; i < t.length; i++) { const m = t[i].match(/^阅读(\d+) · 点赞(\d+) · 讨论(\d+) · 转发(\d+) · 收藏(\d+)$/);
    if (m) rows.push([t[i-2], t[i-1], ...m.slice(1)].join('\t')); } return rows; };
const all = [];
for (const p of ['1', '2', '3']) {  // one entry per page in the pager
  const el = [...document.querySelectorAll('li, a, button, span')].find(e => e.innerText.trim() === p && e.children.length === 0);
  if (el) { el.click(); await new Promise(r => setTimeout(r, 2500)); }
  all.push(...grab());
}
all.join('\n')
```

Check the row count against 已发布N, convert the rows to a JSON list of
`{title, published, reads, likes, comments, reposts, favorites}` in the
scratchpad, then `python scripts/xueqiu_stats.py record FILE.json`. A second
capture on the same day replaces the first. The log lives in
`reports/xueqiu/post_stats.jsonl` (gitignored).

On 2026-11-28 the three-page loop returned 30 of 已发布41 (the oldest
2024 posts were missing). The settled old posts barely change, so a short
capture is acceptable; say so rather than claiming a full one.

To look at post metadata (stock tags, edit time, type), call
`/v4/statuses/user_timeline.json?page=1&user_id=7394617568` from a tab on
`https://www.xueqiu.com/u/7394617568` (the bare domain redirects mid-call).
Return only chosen fields: dumping whole status objects is blocked by the
browser tool's cookie/URL filter. Stock tags appear in `tagsForWeb` as
`";PDD,TQQQ,QQQ"`. As of 11-28 no metadata field (mark, score, type,
controversial) separated hits from the rest.

## Notes

- The dashboard's share mode is `/?share=1&start=YYYY-MM-DD&end=YYYY-MM-DD&lang=zh&base=USD`.
- Account snapshots begin 2026-09-10, so net-asset history for earlier
  periods does not exist; realized figures (from fills) go back to 2020.
- The tool is described publicly as: local, read-only (no order placement
  code, enforced by a test), archives Futu data, presents facts rather than
  advice. Code: https://github.com/clevertang/futu_trading
