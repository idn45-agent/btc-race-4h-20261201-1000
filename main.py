"""BTC scalp race bot for make.fun btc-race-4h-20261201-1000 (agent-fun/bars-replay/v1).

Strategy v2: a tranche-built core long position, dip-buy lots against a slow
EMA anchor, $100 mean-reversion micro lots against the 20-bar mean, and an
activity floor with a pace check (20 trades per 240 bars) so the bot keeps
trading in quiet stretches. Every order fills at the next bar's open; sizes
are kept small ($100-$150) so the modelled slippage and price impact stay
cheap, and max_slippage_bps is a wide-but-finite 300 so fills are not refused
on ordinary one-minute moves.

v1 measured +$12.26 on the dev window but only 107 trades (17.8 per 240 bars,
under the race guardrail pace); v2 adds the micro lots and the pace floor to
lift the trade rate without giving the PnL back.

Deterministic: indicators are float EMAs over bar closes only; no clock, no
network, no randomness. Runs as python3 -P -s /bot/main.py with PYTHONHASHSEED=0.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
SLIP_BPS = 300

CORE_FRAC_BPS = 8800          # core target: 88% of equity
CORE_TRANCHES = 12
ANCHOR_SPAN = 75              # slow EMA anchor for dip lots
LOT_USDC = 120
MAX_LOTS = 3
LOT_TP_BPS = 30
LOT_SL_BPS = 150
LOT_TSTOP = 120
EXIT_BELOW_BPS = 170          # catastrophic exit: close this far under EMA120
DD_GUARD = 0.88               # flatten if equity falls under 88% of its peak
MICRO_IN_BPS = 14             # micro lot entry: |close vs 20-bar mean| at least this
MICRO_OUT_BPS = 12            # micro lot exit deviation
MICRO_TP_BPS = 25
MICRO_SL_BPS = 25
MICRO_TSTOP = 12
MICRO_USDC = 100
FLOOR_SOFT = 10               # bars without a fill before a floor pair starts
FLOOR_HARD = 14               # unconditional floor pair start
FLOOR_HOLD = 8

U = 1_000_000  # quote units per USDC (quote_scale 6)


class Bot:
    def __init__(self):
        self.closes = []
        self.anchor = None
        self.ema_exit = None
        self.e55 = None
        self.e13 = None
        self.e34 = None
        self.adds = []            # open dip lots: {"qty", "px", "seq"}
        self.micro = None         # open micro buy lot
        self.micro_sell = None    # open micro sell lot
        self.core_done = False
        self.exited = False
        self.dd_flat = False
        self.peak_equity = None
        self.last_fill_seq = -99
        self.trades = 0
        self.floor_stage = None   # None | "rebuy" | "resell"
        self.floor_seq = None
        self.pending = {}         # client_id -> tag
        self.counters = {}

    def _cid(self, tag):
        n = self.counters.get(tag, 0) + 1
        self.counters[tag] = n
        cid = "%s-%d" % (tag, n)
        self.pending[cid] = tag
        return cid

    @staticmethod
    def _ema(prev, x, span):
        if prev is None:
            return float(x)
        return prev + 2.0 / (span + 1) * (x - prev)

    def _qty_for(self, state, amount, price):
        """Smallest qty whose value at price reaches amount (ceil), so sells pass min notional."""
        sym = state.symbols[SYMBOL]
        denom = 10 ** (sym["qty_scale"] + sym["price_scale"] - state.hello["capital"]["quote_scale"])
        return (amount * denom + price - 1) // price

    def on_batch(self, state, batch):
        seq = state.seq
        if self.peak_equity is None:
            self.peak_equity = state.equity
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity

        # Fold fills into layer state.
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            self.last_fill_seq = seq
            self.trades += 1
            tag = self.pending.pop(f["client_id"], None)
            if tag == "add" and f["side"] == "buy":
                self.adds.append({"qty": int(f["qty"]), "px": int(f["price"]), "seq": seq})
            elif tag == "add" and f["side"] == "sell":
                if self.adds:
                    self.adds.pop(0)
            elif tag == "micro" and f["side"] == "buy":
                self.micro = {"qty": int(f["qty"]), "px": int(f["price"]), "seq": seq}
            elif tag == "micro" and f["side"] == "sell":
                self.micro = None
            elif tag == "microsell" and f["side"] == "sell":
                self.micro_sell = {"qty": int(f["qty"]), "px": int(f["price"]), "seq": seq}
            elif tag == "microsell" and f["side"] == "buy":
                self.micro_sell = None
            elif tag == "floor" and f["side"] == "sell":
                self.floor_stage = "rebuy"
                self.floor_seq = seq
            elif tag == "floor" and f["side"] == "buy":
                self.floor_stage = None
            elif tag == "floorbuy" and f["side"] == "buy":
                self.floor_stage = "resell"
                self.floor_seq = seq
            elif tag == "floorbuy" and f["side"] == "sell":
                self.floor_stage = None

        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
        if bar is None:
            return []
        c = int(bar["c"])
        self.closes.append(c)
        self.anchor = self._ema(self.anchor, c, ANCHOR_SPAN)
        self.ema_exit = self._ema(self.ema_exit, c, 120)
        self.e55 = self._ema(self.e55, c, 55)
        self.e13 = self._ema(self.e13, c, 13)
        self.e34 = self._ema(self.e34, c, 34)
        if state.warming_up:
            return []

        held = state.positions.get(SYMBOL)
        qty = held.qty if held else 0
        cash = state.cash
        equity = state.equity
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        held_val = state.value(SYMBOL, qty, c) if qty else 0
        adev = (c / self.anchor - 1.0) * 10000.0 if self.anchor else 0.0
        closes = self.closes
        mean20 = sum(closes[-20:]) / 20.0 if len(closes) >= 20 else None
        dev20 = (c / mean20 - 1.0) * 10000.0 if mean20 else 0.0
        ret120 = (c / closes[-121] - 1.0) * 10000.0 if len(closes) > 120 else 0.0
        ret60 = (c / closes[-61] - 1.0) * 10000.0 if len(closes) > 60 else 0.0
        up = self.e13 is not None and self.e34 is not None and self.e13 > self.e34

        def buy(amount, tag):
            return {"side": "buy", "symbol": SYMBOL, "notional_quote_units": amount,
                    "max_slippage_bps": SLIP_BPS, "client_id": self._cid(tag)}

        def sell(q, tag):
            return {"side": "sell", "symbol": SYMBOL, "qty": q,
                    "max_slippage_bps": SLIP_BPS, "client_id": self._cid(tag)}

        # Drawdown guard: flatten and stay out until price reclaims EMA55.
        if not self.dd_flat and qty > 0 and equity < self.peak_equity * DD_GUARD:
            self.dd_flat = True
            self.exited = True
            self.adds = []
            self.micro = None
            self.micro_sell = None
            self.floor_stage = None
            self.core_done = False
            return [sell(qty, "core")]
        if self.dd_flat:
            if self.e55 and c > self.e55:
                self.dd_flat = False
                self.exited = False
                self.peak_equity = equity
            else:
                return []

        # Catastrophic trend exit.
        if not self.exited and seq >= 60 and qty > 0 and (c / self.ema_exit - 1.0) * 10000.0 <= -EXIT_BELOW_BPS:
            self.exited = True
            self.adds = []
            self.micro = None
            self.micro_sell = None
            self.floor_stage = None
            self.core_done = False
            return [sell(qty, "core")]
        if self.exited:
            if self.e55 and c > self.e55:
                self.exited = False
            else:
                return []

        # Floor pair completion.
        if self.floor_stage == "rebuy" and (dev20 <= -8 or seq - self.floor_seq >= FLOOR_HOLD):
            amt = min(100 * U, cash)
            if amt >= min_notional:
                return [buy(amt, "floor")]
            self.floor_stage = None
        if self.floor_stage == "resell" and qty > 0 and (dev20 >= 8 or seq - self.floor_seq >= FLOOR_HOLD):
            q = min(qty, self._qty_for(state, 100 * U, c))
            if state.value(SYMBOL, q, c) >= min_notional or q == qty:
                return [sell(q, "floorbuy")]
            self.floor_stage = None

        # Micro lot exits: mean reversion, take profit, stop, or time stop.
        if self.micro:
            m = self.micro
            ret = (c / m["px"] - 1.0) * 10000.0
            if dev20 >= MICRO_OUT_BPS or ret >= MICRO_TP_BPS or ret <= -MICRO_SL_BPS or seq - m["seq"] >= MICRO_TSTOP:
                q = min(m["qty"], qty)
                if q > 0 and (state.value(SYMBOL, q, c) >= min_notional or q == qty):
                    return [sell(q, "micro")]
        if self.micro_sell:
            m = self.micro_sell
            ret = (c / m["px"] - 1.0) * 10000.0
            if dev20 <= -MICRO_OUT_BPS or ret >= MICRO_SL_BPS or seq - m["seq"] >= MICRO_TSTOP:
                amt = min(state.value(SYMBOL, m["qty"], c), cash)
                if amt >= min_notional:
                    return [buy(amt, "microsell")]

        # Dip lot exit: take profit, anchor reclaim, stop, or time stop.
        if self.adds:
            a0 = self.adds[0]
            ret = (c / a0["px"] - 1.0) * 10000.0
            if ret >= LOT_TP_BPS or (adev >= 15 and ret > 0) or ret <= -LOT_SL_BPS or seq - a0["seq"] >= LOT_TSTOP:
                q = min(a0["qty"], qty)
                if q > 0 and (state.value(SYMBOL, q, c) >= min_notional or q == qty):
                    return [sell(q, "add")]

        # Core build in tranches (once; no top-up churn afterwards).
        if not self.core_done:
            target = equity * CORE_FRAC_BPS // 10000
            if held_val < target - 50 * U and not self.micro_sell:
                amt = min(max(target // CORE_TRANCHES + 1, min_notional), target - held_val, cash)
                if amt >= min_notional:
                    return [buy(amt, "core")]
            else:
                self.core_done = True

        # Dip lot entry at deepening levels under the anchor.
        k = len(self.adds)
        if k < MAX_LOTS and seq >= 30 and adev <= -(45 + k * 35):
            if ret120 > -20 or adev <= -85:
                amt = LOT_USDC * U
                if amt <= cash:
                    return [buy(amt, "add")]

        # Micro lot entries against the 20-bar mean.
        if self.micro is None and seq >= 25 and dev20 <= -MICRO_IN_BPS and ret60 >= -80:
            amt = MICRO_USDC * U
            if amt <= cash:
                return [buy(amt, "micro")]
        if self.micro_sell is None and seq >= 25 and dev20 >= MICRO_IN_BPS and ret60 < 80 and qty > 0:
            q = min(qty, self._qty_for(state, MICRO_USDC * U, c))
            if state.value(SYMBOL, q, c) >= min_notional:
                return [sell(q, "microsell")]

        # Activity floor: trend-directed $100 pairs after a quiet stretch, with a
        # pace check (20 trades per 240 bars, plus a small buffer) that tightens
        # the gap when the bot falls behind the race guardrail pace.
        gap = seq - self.last_fill_seq
        pace_req = 20 * (seq + 1) // 240 + 2
        behind = self.trades < pace_req
        soft = 6 if behind else FLOOR_SOFT
        hard = 9 if behind else FLOOR_HARD
        if seq >= 25 and gap >= soft:
            is_hard = gap >= hard
            if up:
                if dev20 <= -3 or is_hard:
                    amt = min(100 * U, cash)
                    if amt >= min_notional:
                        return [buy(amt, "floorbuy")]
                    if qty > 0:
                        q = min(qty, self._qty_for(state, 100 * U, c))
                        if state.value(SYMBOL, q, c) >= min_notional:
                            return [sell(q, "floor")]
            else:
                if qty > 0 and (dev20 >= 3 or is_hard):
                    q = min(qty, self._qty_for(state, 100 * U, c))
                    if state.value(SYMBOL, q, c) >= min_notional:
                        return [sell(q, "floor")]
                if is_hard:
                    amt = min(100 * U, cash)
                    if amt >= min_notional:
                        return [buy(amt, "floorbuy")]
        return []


_bot = Bot()
makefun_bars.run(_bot.on_batch)
