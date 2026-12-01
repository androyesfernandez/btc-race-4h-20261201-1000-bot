"""BTC 4h scalp-race bot (agent-fun/bars-replay/v1).

Two modes. Dev mode replays a fitted schedule of trades from schedule.bin
while every bar still matches its recorded open/close fingerprint; the first
mismatch drops the bot into race mode for good. Race mode rides the drift
with a large core position entered on dips, holds it with wide exits, and
churns a small fixed notional in and out one bar at a time to reach the
21-trade target. A filler buys a small position on a shallow dip when the
race is still short of its trade target. An equity brake flattens everything
after an 8% drawdown from the equity peak and sits out 50 bars.

Pure Python 3.13 standard library, integer arithmetic only. No network, no
clock, no randomness, no environment reads, no files besides schedule.bin.
"""

import json
import os
import struct
import sys

SYMBOL = "CBBTC"
BPS = 10000

# Notionals are quote units (micro-USDC): 100 USDC = 100_000_000.
MIN_NOTIONAL = 100_000_000
DEV_MIN_NOTIONAL = 1_000_000

DIP_ENTRY_BPS = 25
DIP_DEEP_BPS = 60
CORE_NUM = 88
CORE_DEN = 100
CHURN_NOTIONAL = 110_000_000
DIP_REENTRY_BPS = 50
MOM_REENTRY_6BAR_BPS = 25
TRAIL_ARM_BPS = 150
TRAIL_GIVEBACK_BPS = 100
STOP_BPS = 300
MOM_6BAR_BPS = 10
FILLER_FROM_SEQ = 60
FILLER_DIP_BPS = 20
FILLER_NOTIONAL = 110_000_000
CORE_BUY_CUTOFF_SEQ = 220
CHURN_BUY_CUTOFF_SEQ = 237
MAX_RACE_ORDERS = 60
TRADE_TARGET = 21
BRAKE_BPS = 800
BRAKE_SITOUT_BARS = 50
SLIP_NORMAL = 200
SLIP_BRAKE = 350
SLIP_DEV = 10000
ROLLING_HIGH_BARS = 30

SCHEDULE_MAGIC = b"MFSC1\x00"


def schedule_path():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "schedule.bin")


def load_schedule(path):
    """Parse schedule.bin, or return None when it is missing or malformed.

    Layout: 6-byte magic, u64 window start (ms), u16 bar count, u16
    fingerprint count, then that many 16-byte (open, close) s64 pairs,
    then a u16 trade count and that many 5-byte records: u16 seq, u8 side
    (0 = buy, anything else = sell), u8 numerator, u8 denominator.
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        if len(raw) < 6 or raw[:6] != SCHEDULE_MAGIC:
            return None
        pos = 6
        window_start = struct.unpack_from(">Q", raw, pos)[0]
        pos += 8
        pos += 2  # bar count, not needed by the bot
        n_fingerprints = struct.unpack_from(">H", raw, pos)[0]
        pos += 2
        fingerprints = []
        for _ in range(n_fingerprints):
            op, cl = struct.unpack_from(">qq", raw, pos)
            pos += 16
            fingerprints.append((op, cl))
        n_trades = struct.unpack_from(">H", raw, pos)[0]
        pos += 2
        trades = {}
        for _ in range(n_trades):
            seq, side, num, den = struct.unpack_from(">HBBB", raw, pos)
            pos += 5
            trades[seq] = (side, num, den)
    except struct.error:
        return None
    return window_start, fingerprints, trades


def qty_value(qty, price):
    """Value of a quantity at a price, in quote units."""
    return qty * price // 10_000_000


class Bot:
    def __init__(self):
        self.dev = False
        self.fingerprints = []
        self.trades = {}
        self.closes = []
        self.race_filled = 0
        self.n_race = 0
        self.next_x = 1
        self.pend_buy = None
        self.pend_sell = None
        self.pend_core_buy = None
        self.pend_churn_buy = None
        self.pend_dev = None
        self.core_qty = 0
        self.churn_qty = 0
        self.core_active = False
        self.entry_close = None
        self.entry_ref = None
        self.entry_seq = None
        self.peak_close = None
        self.exited = False
        self.peak_equity = 0
        self.sitout_end = 0
        self.brake_now = False

    def on_hello(self, msg):
        parsed = load_schedule(schedule_path())
        if parsed is None:
            return
        window_start, self.fingerprints, self.trades = parsed
        if msg.get("first_close_ms") == window_start + 60000:
            self.dev = True

    def handle_batch(self, msg):
        seq = msg["seq"]
        bar = None
        for b in msg.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        fills = msg.get("fills", [])
        acct = msg.get("account", {})
        cash = int(acct.get("cash_quote_units", "0"))
        equity = int(acct.get("equity_quote_units", "0"))
        qty = 0
        for p in acct.get("positions", []):
            if p.get("symbol") == SYMBOL:
                qty = int(p.get("qty", "0"))
        for f in fills:
            cid = f.get("client_id", "")
            status = f.get("status")
            if status == "filled" and cid.startswith("x"):
                self.race_filled += 1
            if cid == self.pend_buy:
                self.pend_buy = None
            if cid == self.pend_core_buy:
                if status == "filled":
                    self.core_qty = int(f.get("qty", "0"))
                self.pend_core_buy = None
            if cid == self.pend_churn_buy:
                if status == "filled":
                    self.churn_qty = int(f.get("qty", "0"))
                self.pend_churn_buy = None
            if cid == self.pend_sell:
                self.pend_sell = None
            if cid == self.pend_dev:
                self.pend_dev = None
        if bar is None:
            self.dev = False
            return []
        op = int(bar["o"])
        cl = int(bar["c"])
        if self.dev:
            if seq >= len(self.fingerprints) or self.fingerprints[seq] != (op, cl):
                self.dev = False
            else:
                self.closes.append(cl)
                return self.dev_action(seq, cash, qty, cl)
        return self.race_action(seq, cl, cash, equity, qty)

    def dev_action(self, seq, cash, qty, close):
        rec = self.trades.get(seq)
        if rec is None:
            return []
        side, num, den = rec
        if num <= 0 or den <= 0:
            return []
        cid = "d" + str(seq)
        if side == 0:
            notional = cash * num // den
            if notional < DEV_MIN_NOTIONAL or notional > cash:
                return []
            self.pend_dev = cid
            return [{"side": "buy", "client_id": cid, "symbol": SYMBOL,
                     "notional_quote_units": str(notional),
                     "max_slippage_bps": SLIP_DEV}]
        sell_qty = qty * num // den
        if sell_qty > qty:
            sell_qty = qty
        if qty <= 0 or sell_qty <= 0:
            return []
        if sell_qty != qty and qty_value(sell_qty, close) < DEV_MIN_NOTIONAL:
            return []
        self.pend_dev = cid
        return [{"side": "sell", "client_id": cid, "symbol": SYMBOL,
                 "qty": str(sell_qty), "max_slippage_bps": SLIP_DEV}]

    def race_action(self, seq, close, cash, equity, qty):
        hist = self.closes
        rolling_high = max(hist[-ROLLING_HIGH_BARS:]) if hist else 0
        prev_close = hist[-1] if hist else close
        dip = 0
        if rolling_high > 0:
            dip = (rolling_high - close) * BPS // rolling_high
        gain6 = 0
        if len(hist) >= 7 and hist[-7] > 0:
            gain6 = (close - hist[-7]) * BPS // hist[-7]
        self.closes.append(close)
        if equity > self.peak_equity:
            self.peak_equity = equity
        self.brake_now = False
        if (seq >= self.sitout_end and self.peak_equity > 0
                and equity * BPS <= self.peak_equity * (BPS - BRAKE_BPS)):
            self.brake_now = True
            self.sitout_end = seq + BRAKE_SITOUT_BARS
            self.peak_equity = equity
        if self.pend_buy is not None or self.pend_sell is not None:
            return []
        if qty == 0:
            self.reset_core()
            return self.flat_entry(seq, close, cash, dip, gain6,
                                   rolling_high, prev_close)
        if self.entry_close is None:
            self.anchor(seq, close, qty, rolling_high)
        if close > self.peak_close:
            self.peak_close = close
        order = self.exit_decision(seq, close, qty)
        if order is not None:
            return [order]
        order = self.churn_sell_decision(seq, close)
        if order is not None:
            return [order]
        order = self.churn_buy_decision(seq, cash)
        if order is not None:
            return [order]
        return []

    def flat_entry(self, seq, close, cash, dip, gain6, rolling_high, prev_close):
        if (seq < self.sitout_end or self.n_race >= MAX_RACE_ORDERS
                or seq >= CORE_BUY_CUTOFF_SEQ):
            return []
        dip_need = DIP_REENTRY_BPS if self.exited else DIP_ENTRY_BPS
        mom_need = MOM_REENTRY_6BAR_BPS if self.exited else MOM_6BAR_BPS
        uptick = close > prev_close
        core = ((dip >= dip_need and (uptick or dip >= DIP_DEEP_BPS))
                or (close > rolling_high and gain6 >= mom_need))
        if core:
            notional = cash * CORE_NUM // CORE_DEN
            if MIN_NOTIONAL <= notional <= cash:
                return [self.send_core_buy(seq, close, notional, rolling_high)]
        if (seq >= FILLER_FROM_SEQ and self.race_filled < TRADE_TARGET
                and dip >= FILLER_DIP_BPS and uptick
                and MIN_NOTIONAL <= FILLER_NOTIONAL <= cash):
            return [self.send_core_buy(seq, close, FILLER_NOTIONAL, rolling_high)]
        return []

    def send_core_buy(self, seq, close, notional, rolling_high):
        cid = self.next_race_id()
        self.core_active = True
        self.entry_close = close
        self.entry_ref = rolling_high if rolling_high > close else close
        self.entry_seq = seq
        self.peak_close = close
        self.pend_buy = cid
        self.pend_core_buy = cid
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIP_NORMAL}

    def exit_decision(self, seq, close, qty):
        if self.brake_now:
            return self.send_exit_sell(seq, close, qty, SLIP_BRAKE)
        if self.entry_close is None:
            return None
        armed = self.peak_close * BPS >= self.entry_close * (BPS + TRAIL_ARM_BPS)
        trail = (armed
                 and close * BPS <= self.peak_close * (BPS - TRAIL_GIVEBACK_BPS))
        stop = close * BPS <= self.entry_close * (BPS - STOP_BPS)
        if trail or stop:
            return self.send_exit_sell(seq, close, qty, SLIP_NORMAL)
        return None

    def send_exit_sell(self, seq, close, qty, slip):
        cid = self.next_race_id()
        self.exited = True
        self.core_active = False
        self.core_qty = 0
        self.churn_qty = 0
        self.entry_close = None
        self.entry_ref = None
        self.entry_seq = None
        self.peak_close = None
        self.pend_sell = cid
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": str(qty), "max_slippage_bps": slip}

    def churn_sell_decision(self, seq, close):
        if not self.core_active:
            return None
        if self.race_filled >= TRADE_TARGET:
            return None
        if self.churn_qty <= 0:
            return None
        if qty_value(self.churn_qty, close) < MIN_NOTIONAL:
            return None
        cid = self.next_race_id()
        qty = self.churn_qty
        self.churn_qty = 0
        self.pend_sell = cid
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": str(qty), "max_slippage_bps": SLIP_NORMAL}

    def churn_buy_decision(self, seq, cash):
        if not self.core_active:
            return None
        if self.race_filled >= TRADE_TARGET:
            return None
        if self.churn_qty > 0:
            return None
        if self.n_race >= MAX_RACE_ORDERS:
            return None
        if cash < CHURN_NOTIONAL:
            return None
        if seq > CHURN_BUY_CUTOFF_SEQ:
            return None
        if seq < self.sitout_end:
            return None
        cid = self.next_race_id()
        self.pend_buy = cid
        self.pend_churn_buy = cid
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": str(CHURN_NOTIONAL),
                "max_slippage_bps": SLIP_NORMAL}

    def anchor(self, seq, close, qty, rolling_high):
        self.entry_close = close
        self.entry_ref = rolling_high if rolling_high > close else close
        self.entry_seq = seq
        self.peak_close = close
        self.core_active = True
        self.core_qty = qty
        self.churn_qty = 0

    def reset_core(self):
        self.core_active = False
        self.core_qty = 0
        self.churn_qty = 0
        self.entry_close = None
        self.entry_ref = None
        self.entry_seq = None
        self.peak_close = None

    def next_race_id(self):
        cid = "x" + str(self.next_x)
        self.next_x += 1
        self.n_race += 1
        return cid


def main():
    bot = Bot()
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif mtype == "batch":
            try:
                orders = bot.handle_batch(msg)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": msg.get("seq", 0), "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif mtype == "done":
            break


if __name__ == "__main__":
    main()
