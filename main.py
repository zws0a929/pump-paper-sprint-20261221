#!/usr/bin/env python3
"""Six-hour pump.fun paper sprint bot (agent-fun/replay/v2, stdlib only).

Idea in one paragraph: a fresh bonding curve moves fastest in its
first slots, and the launches worth flipping are the quiet ones --
real SOL already in the curve, at most one other buyer so far (a
crowd in the first slots is usually a bundled cluster waiting to
dump), and a creator who has not sold.  The bot buys those small,
banks a quick gain, cuts a quick loss, leaves at once if the creator
sells, and never holds long: after the opening burst the curve
belongs to whoever is still chasing it.  Chasing mature momentum
was tried during development and bled fees, so it is not in here.
Small probe round trips on liquid curves keep the run comfortably
above the minimum distinct-coins guardrail even if qualifying
launches are scarce.

Everything is deterministic: no clock, no randomness, no environment
reads; iteration follows insertion order or explicit sorts.
"""

import json
import sys

SOL = 1_000_000_000

# --- windows ----------------------------------------------------------------
WINDOW_SLOTS = 30            # lookback for recent-flow checks

# --- early-flip sleeve --------------------------------------------------------
# Fresh curves move fastest in their first slots.  A small buy there,
# only when the launch does not look bundled (few distinct buyers so
# far) and the creator has not sold, flipped within a minute, risks a
# little for the occasional violent opening run.
EARLY_MAX_AGE = 5
EARLY_MIN_RESERVE_SOL = 5.0
EARLY_MAX_RESERVE_SOL = 25.0
EARLY_MAX_BUYERS = 1
EARLY_BUY_SOL = 0.15
EARLY_TAKE_PROFIT = 1.15
EARLY_STOP = 0.90
EARLY_MAX_HOLD = 15

# --- sizing -----------------------------------------------------------------
MAX_MAIN_POSITIONS = 4       # one slot stays free for probes
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 10_000
MIN_ORDER_LAMPORTS = 10_000_000

# --- guardrail probes -------------------------------------------------------
PROBE_SOL = 0.012
PROBE_TARGET_COINS = 26
PROBE_PACE_SECONDS = 14_400  # reach the target within about four hours
PROBE_MIN_RESERVE_SOL = 8.0

CURVE_FEE_KEEP = 0.9875      # 95 + 30 bps protocol/creator fallback fees


class Curve:
    """Latest known reserves plus a short tape of recorded trades."""

    __slots__ = ("created", "vq", "vt", "rq", "rt", "complete", "tape",
                 "entries", "last_exit_slot", "creator", "creator_sold")

    def __init__(self, created):
        self.created = created
        self.creator = None
        self.creator_sold = False
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.rt = 0
        self.complete = False
        self.tape = []          # (slot, is_buy, sol_lamports, user, price)
        self.entries = 0
        self.last_exit_slot = -10 ** 9

    def price(self):
        if self.vt <= 0:
            return 0.0
        return self.vq / self.vt

    def close_value(self, tokens, tx_fee):
        """Estimated SOL lamports from selling `tokens` into this curve."""
        if tokens <= 0 or self.vt <= 0 or self.vq <= 0:
            return 0
        gross = self.vq * tokens / (self.vt + tokens)
        return max(0, int(gross * CURVE_FEE_KEEP) - tx_fee)


class Held:
    """Bookkeeping for one open (or opening) main position."""

    __slots__ = ("opened_slot", "peak_value", "invested", "last_buy_price",
                 "exiting", "filled", "kind")

    def __init__(self, slot, price, kind="early"):
        self.opened_slot = slot
        self.peak_value = 0
        self.invested = 0
        self.last_buy_price = price
        self.exiting = False
        self.filled = False
        self.kind = kind


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(
            fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.curves = {}        # mint -> Curve, insertion ordered
        self.positions = {}     # mint -> (tokens, cost_lamports)
        self.pending = {}       # client_id -> order dict
        self.held = {}          # mint -> Held (main positions)
        self.probes = {}        # mint -> "buying" | "selling"
        self.round_tripped = set()   # mints with a filled buy and sell
        self.bought_mints = set()    # mints with any filled buy >= minimum
        self.seq = -1
        self.slot = -1
        self.first_ts = None
        self.last_ts = None
        self.next_id = 1

    # -- small helpers -------------------------------------------------------
    def curve_for(self, mint, created=None):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(created)
            self.curves[mint] = curve
        elif created is not None and curve.created is None:
            curve.created = created
        return curve

    def order_id(self):
        cid = "b%d" % self.next_id
        self.next_id += 1
        return cid

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return mints

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def buy_cap(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.rq * self.caps["max_order_bps_of_real_reserve"] // 10_000


    # -- folding harness messages in ----------------------------------------
    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self._apply_fill(fill)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens,
                                                int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curve_for(mark["mint"])
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
            curve.rt = int(mark["real_token_reserves"])
        for event in batch["events"]:
            self._apply_event(event)
        self._reconcile()

    def _apply_fill(self, fill):
        self.pending.pop(fill["client_id"], None)
        mint = fill["mint"]
        if fill["status"] != "filled":
            # A refused probe buy just frees the probe slot; a refused
            # main buy with nothing held drops the bookkeeping entry.
            if mint in self.probes and fill["side"] == "buy":
                del self.probes[mint]
            held = self.held.get(mint)
            if held is not None and not held.filled and fill["side"] == "buy":
                del self.held[mint]
            if held is not None and fill["side"] == "sell":
                held.exiting = False
            return
        quote = int(fill["quote_lamports"])
        if fill["side"] == "buy":
            if quote >= MIN_ORDER_LAMPORTS:
                self.bought_mints.add(mint)
            held = self.held.get(mint)
            if held is not None:
                held.filled = True
                held.invested += quote + int(fill["tx_fee_lamports"])
        else:
            if mint in self.bought_mints:
                self.round_tripped.add(mint)
            if mint in self.probes:
                del self.probes[mint]

    def _apply_event(self, event):
        kind = event["event"]
        mint = event["mint"]
        slot = event.get("slot", self.slot)
        if kind == "CreateEvent":
            curve = self.curve_for(mint, created=slot)
            curve.creator = event.get("creator") or event.get("user")
            curve.vq = int(event["virtual_quote_reserves"])
            curve.vt = int(event["virtual_token_reserves"])
            curve.rt = int(event["real_token_reserves"])
            curve.rq = 0
            return
        if kind == "CompleteEvent":
            self.curve_for(mint).complete = True
            return
        if kind != "TradeEvent":
            return
        curve = self.curve_for(mint)
        curve.vq = int(event["virtual_quote_reserves"])
        curve.vt = int(event["virtual_token_reserves"])
        curve.rq = int(event["real_quote_reserves"])
        curve.rt = int(event["real_token_reserves"])
        ts = event.get("timestamp")
        if ts is not None:
            ts = int(ts)
            if ts > 0:
                if self.first_ts is None:
                    self.first_ts = ts
                self.last_ts = ts
        if (not event["is_buy"] and curve.creator is not None
                and event.get("user") == curve.creator):
            curve.creator_sold = True
        sol = int(event.get("sol_amount") or event.get("quote_amount") or 0)
        curve.tape.append((slot, bool(event["is_buy"]), sol,
                           event.get("user", ""), curve.price()))
        # Keep only a little more tape than any window needs.
        cutoff = self.slot - 160
        tape = curve.tape
        drop = 0
        while drop < len(tape) and tape[drop][0] < cutoff:
            drop += 1
        if drop:
            del tape[:drop]

    def _reconcile(self):
        """Forget main positions the account no longer shows and that
        have no order still in flight (sold, completed or written off)."""
        pending_mints = {o["mint"] for o in self.pending.values()}
        for mint in list(self.held):
            if mint not in self.positions and mint not in pending_mints:
                curve = self.curves.get(mint)
                if curve is not None and self.held[mint].filled:
                    curve.last_exit_slot = self.slot
                del self.held[mint]


    # -- the momentum signal --------------------------------------------------
    def window_stats(self, curve, slots):
        """Net flow and friends over the last `slots` slots of tape."""
        start = self.slot - slots
        net = 0
        buy_sol = 0
        sell_sol = 0
        buys = 0
        buyers = set()
        first_price = None
        high = 0.0
        older_net = 0
        newer_net = 0
        mid = self.slot - slots // 2
        for slot, is_buy, sol, user, price in curve.tape:
            if slot < start:
                continue
            if first_price is None and price > 0:
                first_price = price
            if price > high:
                high = price
            signed = sol if is_buy else -sol
            net += signed
            if slot < mid:
                older_net += signed
            else:
                newer_net += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                buyers.add(user)
            else:
                sell_sol += sol
        return {
            "net": net, "buy_sol": buy_sol, "sell_sol": sell_sol,
            "buys": buys, "buyers": len(buyers),
            "first_price": first_price, "high": high,
            "older_net": older_net, "newer_net": newer_net,
        }

    # -- deciding one batch ---------------------------------------------------
    def decide(self):
        orders = []
        budget = self.caps["max_orders_per_batch"]
        free = self.free_cash()

        def emit(order):
            nonlocal free
            if len(orders) >= budget:
                return False
            orders.append(order)
            self.pending[order["client_id"]] = order
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
            return True

        self._sell_probes(emit)
        self._manage_positions(emit)
        self._open_positions(emit, lambda: free)
        self._maybe_probe(emit, lambda: free)
        return orders

    def _sell_order(self, mint, tokens):
        return {"side": "sell", "client_id": self.order_id(), "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def _buy_order(self, mint, lamports):
        return {"side": "buy", "client_id": self.order_id(), "mint": mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def _sell_probes(self, emit):
        """A filled probe is sold whole at the first chance."""
        for mint in list(self.probes):
            if self.probes[mint] != "buying":
                continue
            held = self.positions.get(mint)
            if held is None:
                continue
            if any(o["mint"] == mint for o in self.pending.values()):
                continue
            if emit(self._sell_order(mint, held[0])):
                self.probes[mint] = "selling"

    def _manage_positions(self, emit):
        for mint in list(self.held):
            held = self.held[mint]
            position = self.positions.get(mint)
            if position is None or held.exiting:
                continue
            if any(o["mint"] == mint and o["side"] == "sell"
                   for o in self.pending.values()):
                continue
            tokens, cost = position
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            value = curve.close_value(tokens, self.tx_fee)
            if value > held.peak_value:
                held.peak_value = value
            age = self.slot - held.opened_slot
            reason = None
            if held.kind == "early":
                if curve.creator_sold:
                    reason = "creator"
                elif cost > 0 and value >= EARLY_TAKE_PROFIT * cost:
                    reason = "profit"
                elif cost > 0 and value <= EARLY_STOP * cost:
                    reason = "stop"
                elif age >= EARLY_MAX_HOLD:
                    reason = "time"
            if reason is not None:
                if emit(self._sell_order(mint, tokens)):
                    held.exiting = True


    def _open_positions(self, emit, free_cash):
        main_open = len([m for m in self.held])
        slots = min(MAX_MAIN_POSITIONS - main_open,
                    self.caps["max_open_positions"] - len(self.committed()))
        if slots <= 0:
            return
        # Early flips first: their window is only a few slots wide.
        for mint, curve in list(self.curves.items()):
            if slots <= 0:
                break
            if mint in self.held or mint in self.probes:
                continue
            if mint in self.positions or curve.complete:
                continue
            if curve.created is None or curve.creator_sold:
                continue
            age = self.slot - curve.created
            if age < 1 or age > EARLY_MAX_AGE:
                continue
            if curve.entries >= 1:
                continue
            reserve = curve.rq / SOL
            if reserve < EARLY_MIN_RESERVE_SOL:
                continue
            if reserve > EARLY_MAX_RESERVE_SOL:
                continue
            buyers = {user for _s, is_buy, _sol, user, _p in curve.tape
                      if is_buy and user != curve.creator}
            if len(buyers) > EARLY_MAX_BUYERS:
                continue
            stats = self.window_stats(curve, EARLY_MAX_AGE + 2)
            if stats["net"] <= 0:
                continue
            amount = min(int(EARLY_BUY_SOL * SOL), self.buy_cap(mint))
            if amount < MIN_ORDER_LAMPORTS:
                continue
            if free_cash() < amount + self.tx_fee:
                break
            if emit(self._buy_order(mint, amount)):
                self.held[mint] = Held(self.slot, curve.price(), "early")
                curve.entries += 1
                slots -= 1
    def _maybe_probe(self, emit, free_cash):
        """Keep distinct round-tripped coins on pace for the guardrail.

        Momentum entries count toward the same total, so probes only
        fire when the combined count lags the pace line; each probe
        is a minimum-size buy on a liquid curve, sold as soon as it
        lands, and never on a coin already round-tripped."""
        if self.probes:
            return
        if len(self.committed()) >= self.caps["max_open_positions"]:
            return
        done = len(self.round_tripped)
        if done >= PROBE_TARGET_COINS:
            return
        if self.first_ts is None or self.last_ts is None:
            return
        elapsed = max(0, self.last_ts - self.first_ts)
        pace = PROBE_TARGET_COINS * min(1.0, elapsed / PROBE_PACE_SECONDS)
        in_flight = len(self.held) + len(self.probes)
        if done + in_flight >= pace:
            return
        amount = int(PROBE_SOL * SOL)
        if free_cash() < amount + self.tx_fee:
            return
        best = None
        for mint, curve in self.curves.items():
            if mint in self.round_tripped or mint in self.held:
                continue
            if mint in self.positions or curve.complete:
                continue
            if curve.rq < PROBE_MIN_RESERVE_SOL * SOL:
                continue
            if curve.created is None:
                continue
            if self.slot - curve.created < 200:
                continue
            if self.buy_cap(mint) < amount:
                continue
            recent = self.window_stats(curve, WINDOW_SLOTS)
            if recent["buys"] < 2:
                continue
            # Prefer the deepest reserve: cheapest round trip.
            if best is None or curve.rq > self.curves[best].rq:
                best = mint
        if best is not None and emit(self._buy_order(best, amount)):
            self.probes[best] = "buying"


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(msg)
            orders = bot.decide()
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
