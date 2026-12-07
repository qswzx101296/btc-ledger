# BTC Ledger trading bot (agent-fun/btc-ledger/v1), Python 3.13, standard library only.
#
# Protocol: one JSON candle line in on stdin, exactly one JSON decision line out on stdout,
# flushed at once:
#   in : {"asset":"ETH","t":<close ms>,"open":"…","high":"…","low":"…","close":"…","volume":"0"}
#        prices are pBTC (10^-12 BTC) per whole unit, as decimal integer strings.
#   out: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, N a whole
#        number 20..100, the percent of total holdings E. A malformed or empty line is answered
#        hold, so the bot stays in lockstep whatever arrives. Read until end of input, then exit.
#
# The bot keeps its own books exactly as the ledger does, because the protocol sends candles
# only, never a balance:
#   - E = BTC balance + every position valued at its latest close (value(q,p)=floor(q*p/10^12)).
#   - A buy of N spends floor(E*N/100) and fills at the open of the asset's next candle
#     (t + 15 minutes): qty = floor(floor(spend*9970/10000)*10^12/open); the BTC leaves at the
#     fill. A buy is only sent when its spend fits the BTC balance less buys still waiting.
#   - A sell of N sells floor(floor(E*N/100)*10^12/latest close) units, or the whole position
#     when that is as much or more; proceeds floor(value(qty,open)*9970/10000) at the next open.
#     Exits here always use pct 100, which always closes the whole position.
#   - An order whose asset's next line is not exactly one step later never filled (no candle at
#     the next step); the books drop it. Fills of other assets at the same step are learned when
#     their lines arrive, so the books can lag the ledger by one step's fills on other assets;
#     buys keep a safety margin against that lag.
#
# Strategy (score = final BTC x (1 - worst drawdown), so drawdown control comes first):
#   - Trend filter: only buy an asset whose close is above its slow moving average.
#   - Momentum ranking: of ETH/SOL/RAY only the strongest recent riser is bought, and only
#     when its momentum clears a floor; a held asset whose momentum decays is sold.
#   - Position caps: a per-asset buy size, a cap on total exposure and on open positions.
#   - Stops: a hard stop under the entry fill price and a trailing stop under the best close
#     since entry; a portfolio drawdown guard liquidates and pauses after a deep dip.
#   - Tail: in the last steps of the 288-step window everything is sold and nothing is bought,
#     so the final balance is cash, not a forced sale at the last close.
# Deterministic: no randomness, no clock, no network; the same candles give the same answers.

import json
import sys

STEP_MS = 15 * 60_000
TOTAL_STEPS = 288
PBTC = 10 ** 12
HOLD = {"action": "hold"}

# Tuned on the practice window with segment robustness checks (see NOTES.md / STRATEGY.md).
PARAMS = {
    "slow": 96,          # trend moving-average length, in 15-minute candles (24 h)
    "mom_lb": 32,        # momentum lookback, in candles (8 h)
    "mom_min": 0.006,    # minimum momentum to buy
    "buy_pct": 28,       # percent of E spent on one entry
    "max_exposure": 0.60,  # cap on positions + waiting buys, as a share of E
    "max_pos": 2,        # cap on simultaneously held assets
    "hard_stop": 0.035,  # sell when close falls this far under the entry fill price
    "trail": 0.035,      # sell when close falls this far under the best close since entry
    "exit_mom": -0.010,  # sell when momentum decays below this
    "exit_trend": True,  # also sell when the close falls back under the slow average
    "slope_lb": 24,      # the slow average must be rising over this many candles
    "mom2_min": 0.01,    # momentum over 2*mom_lb must also clear this floor
    "warm_min": 0,       # if >0, averages may use fewer candles once this much history exists
    "relax_step": 200,   # from this step, slope/mom2 filters drop if nothing has filled yet
    "must_step": 248,    # from this step, buy 20% of the strongest asset if still untraded
    "tail": 6,           # last steps: sell everything, buy nothing
    "min_hold": 10,      # no new entry unless this many steps remain after the tail
    "cooldown": 4,       # steps after an exit before the same asset may be bought again
    "dd_limit": 0.05,    # portfolio drawdown that triggers liquidation + pause
    "pause": 24,         # steps entries stay paused after the drawdown guard fires
}


def value(qty, price):
    return qty * price // PBTC


def after_fee(x):
    return x * 9970 // 10000


class Bot:
    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.btc = PBTC
        self.qty = {}        # asset -> quantity in 10^-12 units
        self.latest = {}     # asset -> latest close (pBTC)
        self.closes = {}     # asset -> [close, ...] oldest first
        self.pending = []    # {"asset","side","amount","t"} amount: buy spend / sell qty
        self.entry = {}      # asset -> entry fill price (pBTC)
        self.peak = {}       # asset -> best close since entry (pBTC)
        self.lines = {}      # asset -> lines seen (its step index)
        self.cool_until = {}  # asset -> step index before which no re-entry
        self.eq_peak = PBTC
        self.pause_until = 0  # global step estimate before which no entries
        self.filled_buys = 0  # buys confirmed filled in the books (prize eligibility)

    # -- books -------------------------------------------------------------
    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += value(q, self.latest[a])
        return e

    def waiting_buy_spend(self):
        return sum(p["amount"] for p in self.pending if p["side"] == "buy")

    def settle(self, asset, t, open_):
        """Apply this asset's waiting orders now that its next candle is known: fill at its
        open when it is exactly one step later, drop it when the next step had no candle."""
        keep = []
        for p in self.pending:
            if p["asset"] != asset:
                keep.append(p)
                continue
            if t == p["t"] + STEP_MS:
                if p["side"] == "buy":
                    q = after_fee(p["amount"]) * PBTC // open_
                    if q > 0:
                        self.btc -= p["amount"]
                        self.filled_buys += 1
                        self.qty[asset] = self.qty.get(asset, 0) + q
                        self.entry[asset] = open_
                        self.peak[asset] = open_
                else:
                    self.btc += after_fee(value(p["amount"], open_))
                    self.qty[asset] = self.qty.get(asset, 0) - p["amount"]
                    if self.qty[asset] <= 0:
                        self.qty[asset] = 0
                        self.entry.pop(asset, None)
                        self.peak.pop(asset, None)
            # t > p["t"] + STEP_MS: no candle at the next step, the order never filled.
        self.pending = keep

    # -- indicators ----------------------------------------------------------
    def sma(self, asset, n):
        cs = self.closes.get(asset, [])
        if len(cs) < n:
            if self.p["warm_min"] > 0 and len(cs) >= self.p["warm_min"]:
                n = len(cs)
            else:
                return None
        return sum(cs[-n:]) / n

    def momentum(self, asset, lb=None):
        cs = self.closes.get(asset, [])
        lb = self.p["mom_lb"] if lb is None else lb
        if len(cs) <= lb:
            return None
        return cs[-1] / cs[-1 - lb] - 1.0

    def sma_slope_ok(self, asset):
        """The slow average itself is rising: now vs slope_lb candles ago."""
        lb = self.p["slope_lb"]
        if lb <= 0:
            return True
        cs = self.closes.get(asset, [])
        n = self.p["slow"]
        if len(cs) < n + lb:
            if self.p["warm_min"] > 0 and len(cs) >= self.p["warm_min"] + lb:
                n = len(cs) - lb
            else:
                return False
        now = sum(cs[-n:]) / n
        then = sum(cs[-n - lb:-lb]) / n
        return now > then

    def held(self, asset):
        return self.qty.get(asset, 0) > 0

    def has_pending(self, asset, side=None):
        return any(p["asset"] == asset and (side is None or p["side"] == side) for p in self.pending)

    def exposure(self, e):
        pos = sum(value(q, self.latest[a]) for a, q in self.qty.items() if q > 0)
        return (pos + self.waiting_buy_spend()) / e if e > 0 else 1.0

    def open_positions(self):
        n = sum(1 for q in self.qty.values() if q > 0)
        n += sum(1 for p in self.pending if p["side"] == "buy" and not self.held(p["asset"]))
        return n

    # -- decisions -----------------------------------------------------------
    def sell_all(self, asset, t, step):
        """Close the whole position (pct 100 always sells it all)."""
        e = self.equity()
        want = e  # floor(E*100/100)
        left = self.qty.get(asset, 0) - sum(
            p["amount"] for p in self.pending if p["side"] == "sell" and p["asset"] == asset)
        if left <= 0:
            return HOLD
        q = want * PBTC // self.latest[asset]
        if q == 0:
            return HOLD
        self.pending.append({"asset": asset, "side": "sell",
                             "amount": left if q >= left else q, "t": t})
        self.cool_until[asset] = step + self.p["cooldown"]
        return {"action": "sell", "pct": 100}

    def decide(self, c):
        """One candle dict -> one decision dict. Mirrors the ledger's bookkeeping first."""
        asset, t = c["asset"], c["t"]
        open_, close = c["open"], c["close"]
        self.settle(asset, t, open_)
        self.latest[asset] = close
        self.closes.setdefault(asset, []).append(close)
        step = self.lines.get(asset, 0) + 1
        self.lines[asset] = step
        remaining = TOTAL_STEPS - step
        p = self.p

        e = self.equity()
        if e > self.eq_peak:
            self.eq_peak = e
        drawdown = 1.0 - e / self.eq_peak if self.eq_peak > 0 else 0.0
        if drawdown >= p["dd_limit"] and self.pause_until <= step:
            self.pause_until = step + p["pause"]

        if self.held(asset):
            if close > self.peak.get(asset, close):
                self.peak[asset] = close
            entry = self.entry.get(asset)
            mom = self.momentum(asset)
            slow_now = self.sma(asset, p["slow"]) if p["exit_trend"] else None
            exit_now = (
                remaining <= p["tail"]
                or step < self.pause_until
                or (entry is not None and close <= entry * (1.0 - p["hard_stop"]))
                or close <= self.peak[asset] * (1.0 - p["trail"])
                or (mom is not None and mom < p["exit_mom"])
                or (slow_now is not None and close < slow_now)
            )
            if exit_now and not self.has_pending(asset, "sell"):
                return self.sell_all(asset, t, step)
            return HOLD

        # Flat in this asset: consider an entry.
        if self.has_pending(asset):
            return HOLD
        if remaining <= p["tail"] + p["min_hold"]:
            return HOLD
        # Eligibility insurance: an entry with no filled trade ranks below every traded
        # entry and takes no prize, so late in an untraded window the filters relax, and
        # at must_step the strongest asset is bought at the 20% minimum whatever it shows.
        untraded = self.filled_buys == 0 and not self.has_pending(asset, "buy")
        if untraded and step >= p["must_step"] and not self.has_pending(asset):
            mom = self.momentum(asset)
            strongest = all(
                (self.momentum(o) or -1.0) <= (mom or -1.0)
                for o in self.closes if o != asset)
            if strongest and not self.held(asset):
                spend = e * 20 // 100
                if 0 < spend <= self.btc - self.waiting_buy_spend():
                    self.pending.append({"asset": asset, "side": "buy", "amount": spend, "t": t})
                    return {"action": "buy", "pct": 20}
            return HOLD
        if step < self.pause_until or step < self.cool_until.get(asset, 0):
            return HOLD
        slow = self.sma(asset, p["slow"])
        mom = self.momentum(asset)
        if slow is None or mom is None:
            return HOLD
        if close <= slow or mom < p["mom_min"]:
            return HOLD
        relaxed = untraded and step >= p["relax_step"]
        if not relaxed and not self.sma_slope_ok(asset):
            return HOLD
        if not relaxed and p["mom2_min"] is not None:
            mom2 = self.momentum(asset, 2 * p["mom_lb"])
            if mom2 is None or mom2 < p["mom2_min"]:
                return HOLD
        # Momentum ranking: buy only the strongest riser of the three.
        for other in self.closes:
            if other == asset:
                continue
            om = self.momentum(other)
            if om is not None and om > mom:
                return HOLD
        if self.open_positions() >= p["max_pos"]:
            return HOLD
        pct = p["buy_pct"]
        if self.exposure(e) + pct / 100.0 > p["max_exposure"]:
            return HOLD
        spend = e * pct // 100
        available = self.btc - self.waiting_buy_spend()
        # Safety margin for the one-step bookkeeping lag on other assets' fills.
        if spend > available * 97 // 100:
            pct = (available * 97 // 100) * 100 // e if e > 0 else 0
            if pct < 20:
                return HOLD
            spend = e * pct // 100
        if spend <= 0 or after_fee(spend) * PBTC // close == 0:
            return HOLD
        self.pending.append({"asset": asset, "side": "buy", "amount": spend, "t": t})
        return {"action": "buy", "pct": pct}


def parse_candle(line):
    """A protocol line -> candle dict with integer prices, or None when it cannot be read."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    if not isinstance(asset, str) or type(t) is not int:
        return None
    prices = {}
    for k in ("open", "high", "low", "close"):
        v = c.get(k)
        if not (isinstance(v, str) and v.isascii() and v.isdigit() and 0 < len(v) <= 20):
            return None
        prices[k] = int(v)
    if prices["open"] <= 0 or prices["close"] <= 0:
        return None
    return {"asset": asset, "t": t, **prices}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        c = parse_candle(line)
        d = bot.decide(c) if c is not None else HOLD
        out.write(json.dumps(d, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
