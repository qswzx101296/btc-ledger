# Strategy

The bot trades ETH, SOL and RAY against BTC on 15-minute candles for 288
steps, starting with 1 BTC. The score is final BTC × (1 − worst
drawdown), so every rule below serves drawdown control first: fewer,
better-confirmed entries, capped exposure, and exits that fire on price
action rather than on hope.

## Bookkeeping

The protocol sends candles only, never a balance, so the bot keeps the
ledger's books itself, in exact integers (pBTC, quantities in 10^-12
units):

- Total holdings E = BTC balance + every position at its latest close,
  value(q, p) = floor(q × p / 10^12).
- A buy of N% spends floor(E × N / 100); it fills at the open of the
  asset's next candle (t + 15 min) for
  floor(floor(spend × 9970 / 10000) × 10^12 / open) units, and the BTC
  leaves at the fill. A buy is sent only when its spend fits the BTC
  balance less buys still waiting, with a 3% safety margin for fills of
  other assets at the same step that the bot learns about one line later.
- A sell of 100% closes the whole position (the ledger sells
  floor(floor(E × N / 100) × 10^12 / latest close) units or the whole
  remaining position when that is as much or more). Proceeds are
  floor(value(qty, open) × 9970 / 10000) at the next open.
- An order whose asset's next line is not exactly one step later never
  filled; the books drop it. Malformed or empty input lines are answered
  `hold`, keeping the one-answer-per-line lockstep.

## Entries

On an asset's candle, when flat in that asset, with no waiting order for
it, outside its post-exit cooldown, and with more than 16 steps left
after the tail, the bot buys 28% of E when **all** of these hold:

1. Close above the 96-candle (24 h) moving average.
2. That average is rising versus 24 candles ago.
3. 32-candle (8 h) momentum ≥ 0.6% and 64-candle (16 h) momentum ≥ 1%.
4. It is the strongest 8-hour riser of the three assets (momentum
   ranking; other assets are read at their latest known closes).
5. Fewer than 2 assets are held or waiting to fill, and exposure after
   the buy (positions + waiting buys, over E) stays ≤ 60%.

## Exits

A held asset is sold whole (pct 100) on the first of:

- the tail: 6 or fewer steps remain;
- the portfolio drawdown guard: equity is 5% under its peak (this also
  pauses all entries for 24 steps);
- hard stop: close ≤ entry fill price × (1 − 3.5%);
- trailing stop: close ≤ best close since entry × (1 − 3.5%);
- trend break: close back under the 96-candle average;
- momentum decay: 32-candle momentum below −1%.

After an exit the asset cools down for 4 steps before it can be bought
again.

## Eligibility insurance

An entry with no filled trade ranks below every traded entry and takes
no prize. If no buy has filled by step 200, the slope and 16-hour
momentum filters (rules 2–3, second half) drop. If still nothing has
filled at step 248, the strongest asset by 8-hour momentum is bought at
the 20% minimum regardless of trend, and the normal exit rules (stops,
tail) manage it from there. In a synthetic steady downtrend this costs
about 0.27% of score versus holding — cheap insurance against a
prize-ineligible zero-trade run.

## Tuning

Parameters were chosen on the practice window (2026-12-01–12-04) by
segment robustness, not by full-window score alone: the equity curve
was sliced into three 96-step segments, and two synthetic stress
regimes (the window played backwards; the last third rotated to the
front) had to stay sound too. The shipped set is the middle of three
compared sets (conservative / balanced / aggressive) and the only one
that improved on every axis at once. Practice-window result: score
1.005664, final 1.018291 BTC, worst drawdown 1.24%, 8 filled trades, 0
rejected orders — reproduced exactly by the kit's `grade-local`.
`backtest.py` reruns the whole comparison.
