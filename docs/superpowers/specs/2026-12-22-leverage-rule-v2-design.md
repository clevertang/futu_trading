# Leverage rule v2 — design

Date: 2026-12-22. Status: approved by the owner in conversation.

## Why

A review (corrected backtests, three independent reviewers) found no rule that
clearly earns more, but a simpler one with shallower drawdowns and more margin
room. The growth differences between the variants are mostly within noise; do
not cite this change as raising expected return.

## The rule

- Signals unchanged: QQQ against its 200-day average (two closes beyond 1%),
  20-day realized volatility, trade when |actual - target| > 0.5.
- Above the average: beta = min(2.0, 30% / vol). Below: min(1.25, 25% / vol).
- Adds: QQQ up to 100% of net assets, then TQQQ. Cuts: TQQQ first.
  At 2.0x the index can fall about 44% before a call, against about 29% with
  QQQ on margin alone (config margin rates).
- Net assets reaching the milestone once switches the calm profile on for
  good: only the below-average line changes, to min(0.75, 15% / vol).

## Fixes in the same change

- An option counts by its delta until 16:00 New York on its expiry date. It
  used to count as exercised (or gone) from the start of that day, and the
  day was the Tokyo date.
- A cut never suggests selling shares that cover an open short call; those
  are reported apart ("buy the call back first").

## Approaches

1. **Chosen:** the above; two of three reviewers preferred 30%/vol and a
   permanent milestone.
2. 40%/vol above, returning to the growth profile below 40k: about the same
   chance of reaching the milestone, more paths with a drawdown over 50%.
3. Volatility target without the average: more return only through more
   leverage, deeper losses in a slow decline such as 2000-02.

## Non-goals

No trading, no covered-call or swing suggestions, no change to when mails are
sent. The call sleeve keeps its current treatment.
