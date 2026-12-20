#!/usr/bin/env python3
"""Tidepool Rotation — hourly Solana paper-trading bot (bars-replay/v1).

Protocol (agent-fun/bars-replay/v1): the harness sends one JSON object per
line on stdin — a "hello" (universe, scales, capital, caps, fees), then a
"batch" per hourly bar (bars, fills of the previous reply, account), then
"done".  For every batch we answer one line:
{"type": "reply", "seq": <seq>, "orders": [...]}.  Orders decided on bar k
fill at bar k+1's open (latency_bars=1).  Buys spend notional_quote_units
(fee included); sells name a qty at the symbol's qty_scale.  No shorts, no
leverage, max 25% of equity in one symbol, 10 bps fee + 5 bps slippage,
$10,000 paper capital, seven Solana assets, 72 hourly bars, at least
8 trades and max drawdown <= 25% to meet the guardrails, and the prize
needs net PnL above buy-and-hold.  Deterministic: no clock, no randomness,
no network, stdlib only.

Three candidate approaches drafted for this brief:
  A) Pure top-2 momentum rotation every 6 hours.  Rejected: two meme-coin
     positions at the 25% cap whipsaw hourly, pay 15 bps a side on every
     flip, and one -20% hour threatens the 25% drawdown guardrail.
  B) Mean-reversion dip buying (buy the worst 6h performer).  Rejected:
     in a 3-day window the worst Solana memecoin usually keeps falling,
     and in a rising tape it systematically holds the laggard, which
     cannot beat buy-and-hold.
  C) CHOSEN — Tidepool Rotation: regime-gated relative strength.  Score
     every asset by blended 3h/8h/20h momentum minus a volatility penalty;
     a breadth gate (share of assets above their 12h EMA plus the median
     8h momentum) scales total exposure from ~35% in a falling tape to
     ~95% in a rising one, so we keep buy-and-hold's beta when the tide
     is in and sit in cash when it is out.  Hold the top 3-4 positive
     scores with inverse-volatility weights under the 24% cap, rebalance
     only on material drift (fees are real), exit on a -6% stop or a
     -4.5% trail from the peak close, trim into +12% strength, and run
     small probe buys if the 8-trade guardrail is ever at risk.
"""

import json
import math
import sys

# --- strategy constants (tuned by reasoning about 72 hourly bars) -------
MAX_WEIGHT = 0.24          # stay a hair under the 2500 bps cap
MIN_SCORE = 0.0015         # a name must be genuinely rising to be held
REBALANCE_BAND = 0.06      # ignore target drift under 6% of equity
MIN_HOLD_BARS = 6          # no churn exits before this, stops excepted
REBALANCE_EVERY = 4        # rank/weight changes only every 4th bar
STOP_LOSS = -0.06          # exit a position down 6% from average cost
TRAIL_STOP = -0.045        # exit 4.5% below the best close since entry
TAKE_PROFIT = 0.12         # trim half after a 12% run
MAX_SLIPPAGE_BPS = 60      # pool impact guard on every order
PROBE_NOTIONAL_USD = 180   # guardrail probe size, well above $1 minimum


def ema(values, span):
    """Exponential moving average of a non-empty list, oldest first."""
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


def pct_change(values, lookback):
    """Return over `lookback` bars, or None if history is too short."""
    if len(values) <= lookback or values[-1 - lookback] <= 0:
        return None
    return values[-1] / values[-1 - lookback] - 1.0


def realised_vol(closes, span=12):
    """Std-dev of the last `span` hourly log returns (0 if too short)."""
    rets = []
    for i in range(max(1, len(closes) - span), len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 3:
        return 0.02
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def score_asset(closes):
    """Blended momentum minus volatility drag; None without enough bars.

    Early bars have little history, so each horizon that exists counts,
    weighted toward the slower ones as they become available: on bar 2
    only the 1h move exists, by bar 21 the full 3/8/20 blend does.
    """
    parts = []
    for lookback, weight in ((1, 0.5), (3, 1.0), (8, 1.4), (20, 1.6)):
        move = pct_change(closes, lookback)
        if move is not None:
            parts.append((move, weight))
    if not parts:
        return None
    momentum = sum(m * w for m, w in parts) / sum(w for _, w in parts)
    # A name that just travelled 10% in an hour is as likely to snap back;
    # charge a quarter of its hourly vol against the momentum score.
    return momentum - 0.15 * realised_vol(closes)


class Tidepool:
    """Stateful bot: price history, position bookkeeping, trade count."""

    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.closes = {s: [] for s in self.symbols}
        self.entry_seq = {}      # symbol -> seq its current holding began
        self.peak_close = {}     # symbol -> best close since entry
        self.trimmed = set()     # symbols already take-profit trimmed
        self.trades = 0          # filled orders of our own (guardrail: 8)
        self.order_counter = 0

    # -- unit helpers ------------------------------------------------------
    def price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale[symbol])

    def position_value(self, symbol, qty_raw):
        """Quote units a raw qty is worth at the latest close."""
        if not self.closes[symbol]:
            return 0.0
        qty = int(qty_raw) / (10 ** self.qty_scale[symbol])
        return qty * self.closes[symbol][-1] * (10 ** self.quote_scale)

    def next_id(self, tag):
        self.order_counter += 1
        return f"{tag}-{self.order_counter}"

    # -- market read -------------------------------------------------------
    def breadth_gate(self):
        """Exposure fraction 0.35..0.95 from market-wide trend breadth."""
        above, counted, medians = 0, 0, []
        for sym in self.symbols:
            closes = self.closes[sym]
            if len(closes) >= 6:
                counted += 1
                if closes[-1] > ema(closes, 12):
                    above += 1
                move = pct_change(closes, 8) or pct_change(closes, 3)
                if move is not None:
                    medians.append(move)
        if counted == 0:
            return 0.55
        breadth = above / counted
        medians.sort()
        median_move = medians[len(medians) // 2] if medians else 0.0
        # Breadth is the main dial; a strongly positive median 8h move
        # opens the gate fully, a negative one keeps cash in reserve.
        gate = 0.45 + 0.50 * breadth
        if median_move > 0.01:
            gate += 0.08
        elif median_move < -0.01:
            gate -= 0.10
        return min(0.97, max(0.32, gate))

    def target_weights(self):
        """Desired equity weights for the top positive-score assets."""
        scored = []
        for sym in self.symbols:
            s = score_asset(self.closes[sym])
            if s is not None and s > MIN_SCORE:
                scored.append((s, sym))
        scored.sort(reverse=True)
        if not scored:
            return {}
        # Three names normally; a fourth when the gate is wide open and
        # the fourth score is at least half the leader's (real breadth,
        # not one hot coin dragging the basket).
        gate = self.breadth_gate()
        keep = scored[:3]
        if gate > 0.75 and len(scored) > 3 and scored[3][0] > 0.5 * scored[0][0]:
            keep = scored[:4]
        raw = {}
        for s, sym in keep:
            vol = realised_vol(self.closes[sym])
            raw[sym] = (0.35 + s) / (0.01 + vol)   # score tilt, vol inverse
        total = sum(raw.values())
        weights = {sym: gate * w / total for sym, w in raw.items()}
        # Enforce the per-symbol cap, handing the excess to the others.
        for _ in range(4):
            excess = sum(max(0.0, w - MAX_WEIGHT) for w in weights.values())
            if excess <= 1e-9:
                break
            room = {s: MAX_WEIGHT - w for s, w in weights.items() if w < MAX_WEIGHT}
            room_total = sum(room.values())
            for sym in weights:
                if weights[sym] > MAX_WEIGHT:
                    weights[sym] = MAX_WEIGHT
                elif room_total > 0:
                    weights[sym] += excess * room[sym] / room_total
        return weights

    # -- one batch ---------------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(self.price(sym, bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not fill["client_id"].startswith("_"):
                self.trades += 1
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = max(int(account["equity_quote_units"]), 1)
        held = {p["symbol"]: p for p in account["positions"]}
        for sym in held:
            if sym not in self.entry_seq:
                self.entry_seq[sym] = seq
                self.peak_close[sym] = self.closes[sym][-1] if self.closes[sym] else 0.0
            elif self.closes[sym]:
                self.peak_close[sym] = max(self.peak_close.get(sym, 0.0), self.closes[sym][-1])
        for sym in list(self.entry_seq):
            if sym not in held:
                del self.entry_seq[sym]
                self.peak_close.pop(sym, None)
                self.trimmed.discard(sym)

        orders = []
        targets = self.target_weights()
        # 1) Risk exits first: stop, trail, take-profit trim, rank exit.
        exiting = set()
        for sym in sorted(held):
            pos = held[sym]
            value = self.position_value(sym, pos["qty"])
            cost = int(pos["cost_quote_units"])
            gain = (value / cost - 1.0) if cost > 0 else 0.0
            last = self.closes[sym][-1] if self.closes[sym] else 0.0
            peak = self.peak_close.get(sym, last)
            age = seq - self.entry_seq.get(sym, seq)
            full_exit = (
                gain <= STOP_LOSS
                or (peak > 0 and last / peak - 1.0 <= TRAIL_STOP and gain < 0.02)
                or (sym not in targets and age >= MIN_HOLD_BARS and seq % REBALANCE_EVERY == 1)
            )
            if full_exit:
                orders.append(self.sell(sym, int(pos["qty"]), "exit"))
                exiting.add(sym)
            elif gain >= TAKE_PROFIT and sym not in self.trimmed:
                half = int(pos["qty"]) // 2
                if half > 0:
                    orders.append(self.sell(sym, half, "trim"))
                    self.trimmed.add(sym)
        # 2) Buys toward target weights, only on material drift, and only
        #    with cash that survives the sells already queued (sells fill
        #    at the same next open, but we never spend money we do not
        #    already hold — insufficient_cash rejects are pure waste).
        spendable = cash
        if seq == 0 and not held:
            # No history exists yet, but buy-and-hold is already invested;
            # seed the three lowest-beta majors at 12% each so hour one
            # is not spent entirely in cash, then let scores take over.
            for sym in ("SOL", "JITOSOL", "WETH"):
                if sym in self.symbols:
                    notional = int(0.12 * equity)
                    orders.append(self.buy(sym, notional, "seed"))
                    spendable -= notional
            return {"type": "reply", "seq": seq, "orders": orders[:16]}
        if seq % REBALANCE_EVERY != 1 and seq > 2:
            targets = {}   # between rebalances only risk exits may fire
        for sym in sorted(targets, key=lambda s: -targets[s]):
            if sym in exiting:
                continue
            current = self.position_value(sym, held[sym]["qty"]) if sym in held else 0.0
            want = targets[sym] * equity - current
            if want < REBALANCE_BAND * equity and sym in held:
                continue
            if want < 0.02 * equity:
                continue
            notional = int(min(want, spendable * 0.995))
            if notional >= 10 ** self.quote_scale:   # $1 minimum notional
                orders.append(self.buy(sym, notional, "buy"))
                spendable -= notional
        # 3) Guardrail insurance: if fills so far plus queued orders could
        #    still leave us under 8 trades late in the window, probe the
        #    best-scoring name we do not hold with a small buy.  Probes at
        #    seq 30/45/58 leave time for the fills to land.
        if seq in (30, 45, 58) and self.trades + len(orders) < 9:
            probe = self.best_probe(held, exiting)
            notional = PROBE_NOTIONAL_USD * (10 ** self.quote_scale)
            if probe and spendable > notional:
                orders.append(self.buy(probe, notional, "probe"))
        return {"type": "reply", "seq": seq, "orders": orders[:16]}

    def best_probe(self, held, exiting):
        best, best_score = None, None
        for sym in self.symbols:
            if sym in held and sym not in exiting:
                continue
            s = score_asset(self.closes[sym])
            if s is not None and (best_score is None or s > best_score):
                best, best_score = sym, s
        return best

    def buy(self, symbol, notional, tag):
        return {
            "side": "buy",
            "client_id": self.next_id(tag),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell(self, symbol, qty, tag):
        return {
            "side": "sell",
            "client_id": self.next_id(tag),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Tidepool(msg)
        elif kind == "batch":
            if bot is None:   # batch before hello: answer empty, stay alive
                reply = {"type": "reply", "seq": msg.get("seq", 0), "orders": []}
            else:
                try:
                    reply = bot.on_batch(msg)
                except Exception:
                    # A crashed reply scores nothing; an empty one at
                    # least keeps every later bar in play.
                    reply = {"type": "reply", "seq": msg.get("seq", 0), "orders": []}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
