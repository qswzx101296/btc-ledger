# Local backtester for the BTC Ledger bot: an exact integer replica of the kit's ledger
# (sim/btc-ledger/ledger.ts) over the practice window in the kit dataset.
#
# The dataset holds USD (USDC x 10^12) candles for BTC/ETH/SOL/RAY. BTC-quoted candles are
# derived exactly as ledger.ts btcQuotedCandle does:
#   o = floor(o_a * 10^12 / o_btc),  c = floor(c_a * 10^12 / c_btc)
#   h = max(o, c, floor(h_a * 10^12 / l_btc)),  l = min(o, c, floor(l_a * 10^12 / h_btc))
# The engine mirrors LedgerEngine: pending orders fill at the next step's opens (in decision
# order, before that step's lines), E is marked at latest closes as of each line, buys spend
# floor(E*pct/100) and are rejected when that beats the BTC balance less waiting buys, sells
# take floor(floor(E*pct/100)*10^12/latest close) or the whole remaining position, the fee is
# 0.3% (x9970/10000), the last step's orders never fill, positions are force-sold at their
# latest close at the end, and score = floor(F * e_w / peak_w) over the equity curve
# (e_0 = 1 BTC, then holdings at each step's closes, then F).
#
# Usage:
#   python3 backtest.py              # sweep parameter sets, full window + 3 segments
#   python3 backtest.py --subprocess # also verify main.py over stdin/stdout matches

import gzip
import importlib.util
import json
import subprocess
import sys

KIT = "/home/hatch/workspace/makefun-submit/btc-kit"
UNIVERSE = ["ETH", "SOL", "RAY"]
PBTC = 10 ** 12
START = PBTC
STEP_MS = 15 * 60_000


def value(q, p):
    return q * p // PBTC


def after_fee(x):
    return x * 9970 // 10000


def load_usd(asset):
    out = {}
    with gzip.open(f"{KIT}/dataset/candles/{asset}.ndjson.gz", "rt") as f:
        for line in f:
            c = json.loads(line)
            out[c["t"]] = c
    return out


def btc_quoted(a, b):
    o = int(a["o"]) * PBTC // int(b["o"])
    c = int(a["c"]) * PBTC // int(b["c"])
    h = max(o, c, int(a["h"]) * PBTC // int(b["l"]))
    l = min(o, c, int(a["l"]) * PBTC // int(b["h"]))
    return {"t": a["t"], "open": o, "high": h, "low": l, "close": c}


def load_steps():
    btc = load_usd("BTC")
    series = {a: load_usd(a) for a in UNIVERSE}
    ts = sorted(btc)
    steps = []
    for t in ts:
        step = []
        for a in UNIVERSE:
            if t in series[a]:
                cd = btc_quoted(series[a][t], btc[t])
                cd["asset"] = a
                step.append(cd)
        steps.append(step)
    return steps


def parse_decision(line):
    try:
        x = json.loads(line)
    except ValueError:
        return None
    if not isinstance(x, dict):
        return None
    keys = sorted(x)
    if x.get("action") == "hold":
        return {"action": "hold"} if keys == ["action"] else None
    if x.get("action") not in ("buy", "sell") or keys != ["action", "pct"]:
        return None
    pct = x["pct"]
    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or int(pct) != pct or not 20 <= pct <= 100:
        return None
    return {"action": x["action"], "pct": int(pct)}


class Engine:
    """LedgerEngine replica: decide(step, candle) -> answer line (str)."""

    def __init__(self, steps):
        self.steps = steps
        self.btc = START
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {}
        self.curve = [START]
        self.trades = 0
        self.pending = []  # {"asset","side","amount","step"}
        self.rejected = {}

    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += value(q, self.latest[a])
        return e

    def reject(self, reason):
        self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def run(self, decide):
        last = len(self.steps) - 1
        for k, step in enumerate(self.steps):
            self.fill(step)
            for cd in step:
                self.latest[cd["asset"]] = cd["close"]
                self.decide_one(k, cd, decide(k, cd), k == last)
            self.curve.append(self.equity())
        for _ in self.pending:
            self.reject("after_end")
        self.pending = []
        for a in UNIVERSE:
            q = self.qty[a]
            if q == 0:
                continue
            self.btc += after_fee(value(q, self.latest[a]))
            self.qty[a] = 0
        self.curve.append(self.btc)
        return self.score()

    def decide_one(self, k, cd, line, is_last):
        d = parse_decision(line)
        if d is None:
            return self.reject("malformed")
        if d["action"] == "hold":
            return
        if is_last:
            return self.reject("after_end")
        want = self.equity() * d["pct"] // 100
        if d["action"] == "buy":
            waiting = sum(p["amount"] for p in self.pending if p["side"] == "buy")
            if want > self.btc - waiting:
                return self.reject("insufficient_btc")
            self.pending.append({"asset": cd["asset"], "side": "buy", "amount": want, "step": k})
            return
        selling = sum(p["amount"] for p in self.pending
                      if p["side"] == "sell" and p["asset"] == cd["asset"])
        left = self.qty[cd["asset"]] - selling
        if left <= 0:
            return self.reject("no_position")
        q = want * PBTC // cd["close"]
        if q == 0:
            return self.reject("zero_qty")
        self.pending.append({"asset": cd["asset"], "side": "sell",
                             "amount": left if q >= left else q, "step": k})

    def fill(self, step):
        opens = {cd["asset"]: cd["open"] for cd in step}
        for p in self.pending:
            open_ = opens.get(p["asset"])
            if open_ is None:
                self.reject("no_candle")
                continue
            if p["side"] == "buy":
                q = after_fee(p["amount"]) * PBTC // open_
                if q == 0:
                    self.reject("zero_qty")
                    continue
                self.btc -= p["amount"]
                self.qty[p["asset"]] += q
            else:
                self.btc += after_fee(value(p["amount"], open_))
                self.qty[p["asset"]] -= p["amount"]
            self.trades += 1
        self.pending = []

    def score(self):
        peak = self.curve[0]
        num, den = 1, 1
        for e in self.curve:
            if e > peak:
                peak = e
            if e * den < num * peak:
                num, den = e, peak
        final = self.curve[-1]
        return {
            "final": final,
            "score": final * num // den,
            "drawdown_ppm": (den - num) * 1_000_000 // den,
            "trades": self.trades,
            "rejected": dict(self.rejected),
        }


def load_bot_module():
    spec = importlib.util.spec_from_file_location(
        "botmain", "/home/hatch/workspace/makefun-entries/btc-ledger/main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_bot(steps, params=None):
    mod = load_bot_module()
    bot = mod.Bot(params)

    def decide(k, cd):
        d = bot.decide({"asset": cd["asset"], "t": cd["t"], "open": cd["open"],
                        "high": cd["high"], "low": cd["low"], "close": cd["close"]})
        return json.dumps(d, separators=(",", ":"))

    eng = Engine(steps)
    return eng.run(decide), eng.curve


def segment_metrics(curve, bounds=((0, 96), (96, 192), (192, 288))):
    """Per-segment return and intra-segment drawdown, sliced from the full-run equity
    curve (a standalone segment run would starve the bot's warm-up and mislead)."""
    out = []
    for a, b in bounds:
        seg = curve[a:b + 1]
        peak, dd = seg[0], 0.0
        for e in seg:
            peak = max(peak, e)
            dd = max(dd, 1 - e / peak)
        out.append((seg[-1] / seg[0] - 1, dd))
    return out


def reversed_steps(steps):
    """The window played backwards (a downtrend-then-chop mirror) as a stress regime."""
    n = len(steps)
    return [[{"asset": cd["asset"], "t": steps[k][0]["t"], "open": cd["close"],
              "high": cd["high"], "low": cd["low"], "close": cd["open"]}
             for cd in steps[n - 1 - k]] for k in range(n)]


def rotated_steps(steps):
    """Last third first (rally-then-chop) as a second stress regime."""
    order = steps[192:] + steps[:192]
    return [[dict(cd, t=steps[k][0]["t"]) for cd in s] for k, s in enumerate(order)]


def run_subprocess(steps, main_py="/home/hatch/workspace/makefun-entries/btc-ledger/main.py"):
    """Feed main.py the protocol lines over a pipe, exactly as the replay does."""
    lines = []
    for step in steps:
        for cd in step:
            lines.append(json.dumps({
                "asset": cd["asset"], "t": cd["t"], "open": str(cd["open"]),
                "high": str(cd["high"]), "low": str(cd["low"]), "close": str(cd["close"]),
                "volume": "0"}, separators=(",", ":")))
    proc = subprocess.run([sys.executable, main_py], input="\n".join(lines) + "\n",
                          capture_output=True, text=True, timeout=120)
    answers = proc.stdout.splitlines()
    assert proc.returncode == 0, f"exit {proc.returncode}: {proc.stderr[:500]}"
    assert len(answers) == len(lines), f"{len(answers)} answers for {len(lines)} lines"
    it = iter(answers)
    return Engine(steps).run(lambda k, cd: next(it)), answers


def fmt(r):
    return (f"score={r['score'] / PBTC:.6f} F={r['final'] / PBTC:.6f} "
            f"DD={r['drawdown_ppm'] / 10000:.2f}% trades={r['trades']} rej={r['rejected']}")


PARAM_SETS = {
    "conservative": {"buy_pct": 25, "max_exposure": 0.50, "max_pos": 1, "mom_min": 0.008,
                     "hard_stop": 0.030, "trail": 0.030, "dd_limit": 0.04},
    "balanced (final)": {},  # main.py defaults
    "aggressive": {"buy_pct": 40, "max_exposure": 0.80, "max_pos": 3, "mom_min": 0.003,
                   "hard_stop": 0.045, "trail": 0.050, "exit_mom": -0.015, "dd_limit": 0.07,
                   "slope_lb": 12, "mom2_min": 0.0},
}


def main():
    steps = load_steps()
    print(f"practice window: {len(steps)} steps, {sum(len(s) for s in steps)} candles")

    # Reference points: hold-only (no trades, ranks last) and the kit momentum baseline.
    print("\n== references ==")
    print("hold-only       ", fmt(Engine(steps).run(lambda k, cd: '{"action":"hold"}')))
    r, _ = run_subprocess(steps, f"{KIT}/baselines/momentum-python/main.py")
    print("kit momentum    ", fmt(r))

    print("\n== parameter sweep: full window, curve-sliced segments, stress regimes ==")
    for name, params in PARAM_SETS.items():
        print(f"\n{name}: {params or 'defaults'}")
        r, curve = run_bot(steps, params)
        print("  full    ", fmt(r))
        print("  segments", " | ".join(
            f"ret {ret * 100:+.2f}% dd {dd * 100:.2f}%" for ret, dd in segment_metrics(curve)))
        print("  reversed", fmt(run_bot(reversed_steps(steps), params)[0]))
        print("  rotated ", fmt(run_bot(rotated_steps(steps), params)[0]))

    if "--subprocess" in sys.argv:
        print("\n== subprocess check (main.py over stdin/stdout, default params) ==")
        r, answers = run_subprocess(steps)
        print("subprocess      ", fmt(r))
        r2, answers2 = run_subprocess(steps)
        print("deterministic:", answers == answers2, "| same score:", r == r2)


if __name__ == "__main__":
    main()
