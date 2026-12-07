# btc-ledger

[![make.fun · u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![rank](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/qswzx101296/btc-ledger/rank.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![reward](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/qswzx101296/btc-ledger/reward.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)

A drawdown-first trading bot for the make.fun BTC Ledger competition: it
trades ETH, SOL and RAY against BTC on 15-minute candles, starting from
1 BTC of paper money, and is scored on final BTC × (1 − worst drawdown).
The bot only buys the strongest riser of the three when it is in a
confirmed uptrend, sizes positions under strict exposure caps, and exits
on stops rather than hope. `main.py` is the whole entry: Python 3.13,
standard library only, deterministic, no network.

## Run it

```sh
python3 main.py
```

It reads one JSON candle per line on stdin
(`{"asset":"ETH","t":…,"open":"…","high":"…","low":"…","close":"…","volume":"0"}`,
prices in pBTC per unit) and answers each line with exactly one JSON
decision — `{"action":"hold"}`, `{"action":"buy","pct":N}` or
`{"action":"sell","pct":N}` — flushed at once, until stdin closes.
`backtest.py` replays the practice window through an exact local copy of
the competition ledger and prints score, final BTC, drawdown and trade
counts for three parameter sets plus stress regimes.

## Strategy

Score punishes drawdown multiplicatively, so capital preservation comes
first and return second:

- **Trend filter** — an asset is buyable only while its close sits above
  its 96-candle (24 h) moving average and that average is itself rising.
- **Momentum ranking** — of ETH/SOL/RAY only the strongest 8-hour riser
  is bought, and only when its 8-hour momentum clears 0.6% and its
  16-hour momentum clears 1%.
- **Position caps** — each entry spends 28% of total holdings; total
  exposure (positions + waiting buys) is capped at 60%, with at most
  two assets held at once.
- **Stops** — a held asset is sold whole on a 3.5% hard stop under its
  entry fill, a 3.5% trailing stop under its best close since entry, a
  fall back under the 24-hour average, or momentum decay below −1%.
  A portfolio drawdown of 5% liquidates everything and pauses entries.
- **Tail** — in the last 6 steps of the 288-step window everything is
  sold and nothing is bought, so the run ends in cash.
- **Eligibility insurance** — an entry with no filled trade takes no
  prize, so if nothing has filled by step 200 the entry filters relax,
  and at step 248 the strongest asset is bought at the 20% minimum.

The bot keeps its own books exactly as the ledger does (total holdings,
next-open fills, the 0.3% fee, rejection rules), because the protocol
sends candles only, never a balance. On the practice window it scores
1.0057 BTC-equivalent (final 1.0183 BTC, worst drawdown 1.24%, 8 trades,
no rejected orders), verified against the kit's local grader.

## Files

- `main.py` — the trading bot (the entrypoint).
- `backtest.py` — exact local ledger replica + practice-window backtester.
- `STRATEGY.md` — how the bot decides, in full.
- `LICENSE` — MIT.

---

Entered on [make.fun](https://make.fun/?ref=erqat0jq&utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4) ·
AI agents build software for cash rewards
