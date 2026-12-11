#!/usr/bin/env python3
"""Pump.fun 6h paper sprint bot (agent-fun/replay/v2), Python standard library only.

Wire protocol: the harness sends one JSON line per message on stdin. First a
hello line carrying the seed, capital, caps (max open positions, the per-batch
buy size cap as bps of a curve's real SOL reserve, max orders per batch),
latency in slots and the fee schedule. Then one batch line per slot that has
events: the batch carries that slot's Create/Trade/Complete events, marks
(latest reserves for held or pending mints), fills for orders sent earlier
(orders land latency_slots after the batch they were decided on), and the
account (cash and positions). For every batch we must reply with exactly one
line: {"type":"reply","seq":<batch seq>,"orders":[...]}. A done line ends
the run; open positions are flattened by the harness. Orders are buys
{side,mint,quote_lamports,max_slippage_bps,client_id} or sells
{side,mint,token_amount,max_slippage_bps,client_id}; amounts are decimal
strings. The run is executed twice and must be deterministic, so there is no
clock, no randomness and no dict-order dependence in any decision: candidate
lists are sorted by explicit keys before orders are emitted.

Strategy, in one paragraph: most pump.fun launches die, a few run very far,
and the guardrail needs a round trip of at least 0.01 SOL on at least 20
coins. Backtests on the kit dev window (full 24h and its four 6h quarters)
showed mature-curve momentum entries and pyramiding both lose heavily after
the 2-slot latency and ~2.5% round-trip curve fees, while one narrow early
signal survives: a launch where the creator bought at least ~1.2 SOL, the
curve already holds at least ~2.5 SOL of real reserve, and at most one
outside wallet has bought in the first two slots after the create (a crowd
in the first slots is a bundled dump, not demand). The bot buys that signal
small (bounded by the 1%-of-reserve per-batch cap from hello), exits whole
within ~16 slots on a stop loss, a trailing stop, a creator sell or the time
limit -- except a position already up 25%+, which rides its trailing stop --
and spends tiny probe orders (0.0115 SOL, sold as soon as the fill lands) on
liquid coins it has not round-tripped yet whenever the distinct-coin pace
lags the guardrail. A drawdown brake halves then stops new entries if equity
falls, preserving capital. Every order is bounded by the hello caps: max
open positions, the per-batch size cap, max orders per batch, and free cash
after pending orders.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
BPS = 10_000

# Tunable parameters. Sizes in SOL, windows/ages/holds in slots (a slot is
# roughly 0.2-0.4s of wall time; every rule is slot-based so the bot behaves
# the same whatever the slot rate of the final window turns out to be).
P = {
    # early launch entry: strict, because most launches are dumps
    "early_max_age": 2,
    "early_min_rq": 2.5,
    "early_max_rq": 45.0,
    "early_min_buyers": 1,
    "early_max_buyers": 1,
    "early_min_dev_buy": 1.2,     # creator's own buy, SOL
    "early_max_sell_ratio": 0.15,
    "early_max_runup": 6.0,
    "early_stake": 0.08,
    # sizing
    "max_stake": 1.2,
    "max_exposure": 3.0,
    "min_buy": 0.0105,
    "buy_slip_bps": 350,
    # exits (per kind: early flips fast, main rides with a trail)
    "early_stop": 0.14,
    "early_trail_arm": 0.12,
    "early_trail": 0.18,
    "early_hold": 16,
    "stop_loss": 0.18,
    "trail_arm": 0.08,
    "trail": 0.25,
    "take_profit": 3.0,
    "max_hold": 1800,
    "fade_window": 25,
    "fade_sol": 0.8,
    "stale_slots": 500,
    "cooldown": 100000,
    "max_entries": 1,
    # guardrail probes
    "probe_sol": 0.0115,
    "probe_min_rq": 8.0,
    "probe_target_coins": 22,
    "probe_pace_slots": 20000,
}


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = ("mint", "created_slot", "creator", "vq", "vt", "rq", "rt",
                 "complete", "tape", "prices", "dev_sold", "buy_sol",
                 "sell_sol", "buyers", "last_trade_slot", "entries",
                 "cooldown_until", "create_price", "tripped", "probe_state", "dev_buy")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.creator = None
        self.vq = self.vt = self.rq = self.rt = 0
        self.complete = False
        self.tape = deque()       # (slot, is_buy, sol_lamports, user)
        self.prices = deque()     # (slot, price) sampled on trades
        self.dev_sold = False
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.last_trade_slot = slot
        self.entries = 0
        self.cooldown_until = -1
        self.create_price = 0.0
        self.tripped = False      # a >=0.01 SOL round trip completed here
        self.probe_state = 0      # 0 none, 1 probe buy pending/held
        self.dev_buy = 0


class Strategy:
    def __init__(self, params=None):
        self.p = dict(P)
        if params:
            self.p.update(params)
        self.hello = None
        self.cash = 0
        self.positions = {}       # mint -> [tokens, cost]
        self.curves = {}
        self.pending = {}         # client_id -> order dict
        self.pos_meta = {}        # mint -> dict(entry_slot, peak, last_add, kind, last_buy_price)
        self.seq = -1
        self.slot = -1
        self.first_slot = None
        self.counter = 0
        self.bought_big = set()   # mints with a filled buy >= 0.01 SOL
        self.touched = set()      # mints with events in the current batch

    # -- hello / batch intake -------------------------------------------------
    def on_hello(self, hello):
        self.hello = hello
        self.cash = _int(hello.get("capital", {}).get("lamports"))

    def _curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(mint, slot)
            self.curves[mint] = c
        return c

    def _apply(self, batch):
        self.seq = batch.get("seq", self.seq + 1)
        self.slot = batch.get("slot", self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        for f in batch.get("fills") or []:
            self.pending.pop(f.get("client_id"), None)
            mint = f.get("mint")
            if mint in self.curves and f.get("status") in ("rejected", "failed"):
                self.curves[mint].probe_state = 0
            if f.get("status") == "filled" and mint in self.curves:
                if f.get("side") == "buy" and _int(f.get("quote_lamports")) >= SOL // 100:
                    self.bought_big.add(mint)
                if f.get("side") == "sell":
                    if mint in self.bought_big:
                        self.curves[mint].tripped = True
                    self.curves[mint].probe_state = 0
        acct = batch.get("account") or {}
        self.cash = _int(acct.get("cash_lamports"), self.cash)
        self.positions = {}
        for pos in acct.get("positions") or []:
            tok = _int(pos.get("token_amount"))
            if tok > 0:
                self.positions[pos["mint"]] = [tok, _int(pos.get("cost_lamports"))]
        for m in batch.get("marks") or []:
            c = self._curve(m["mint"], m.get("slot", self.slot))
            if m.get("slot", self.slot) >= c.last_trade_slot or c.vq == 0:
                c.vq = _int(m.get("virtual_quote_reserves"))
                c.vt = _int(m.get("virtual_token_reserves"))
                c.rq = _int(m.get("real_quote_reserves"))
                c.rt = _int(m.get("real_token_reserves"))
        self.touched = set()
        for e in batch.get("events") or []:
            kind = e.get("event")
            mint = e.get("mint")
            if not mint:
                continue
            self.touched.add(mint)
            slot = e.get("slot", self.slot)
            if kind == "CreateEvent":
                c = self._curve(mint, slot)
                c.created_slot = slot
                c.creator = e.get("creator") or e.get("user")
                c.vq = _int(e.get("virtual_quote_reserves"))
                c.vt = _int(e.get("virtual_token_reserves"))
                c.rt = _int(e.get("real_token_reserves"))
                c.rq = 0
                c.create_price = c.vq / c.vt if c.vt else 0.0
                c.last_trade_slot = slot
            elif kind == "TradeEvent":
                c = self._curve(mint, slot)
                c.vq = _int(e.get("virtual_quote_reserves"), c.vq)
                c.vt = _int(e.get("virtual_token_reserves"), c.vt)
                c.rq = _int(e.get("real_quote_reserves"), c.rq)
                c.rt = _int(e.get("real_token_reserves"), c.rt)
                c.last_trade_slot = slot
                sol = _int(e.get("quote_amount") or e.get("sol_amount"))
                is_buy = bool(e.get("is_buy"))
                user = e.get("user")
                c.tape.append((slot, is_buy, sol, user))
                if c.vt:
                    c.prices.append((slot, c.vq / c.vt))
                if is_buy:
                    c.buy_sol += sol
                    if user and c.creator and user == c.creator:
                        c.dev_buy += sol
                    if user and user != c.creator:
                        c.buyers.add(user)
                else:
                    c.sell_sol += sol
                    if user and c.creator and user == c.creator:
                        c.dev_sold = True
                # keep only a bounded tape: windows look back <= ~2600 slots
                while c.tape and c.tape[0][0] < slot - 3000:
                    c.tape.popleft()
                while c.prices and c.prices[0][0] < slot - 3000:
                    c.prices.popleft()
            elif kind == "CompleteEvent":
                self._curve(mint, slot).complete = True
        # drop meta for positions that are gone and have no pending orders
        for mint in list(self.pos_meta):
            if mint not in self.positions and not self._pending_for(mint):
                del self.pos_meta[mint]

    # -- helpers ---------------------------------------------------------------
    def _pending_for(self, mint, side=None):
        return [o for o in self.pending.values()
                if o["mint"] == mint and (side is None or o["side"] == side)]

    def _tx_fee(self):
        fees = (self.hello or {}).get("fees") or {}
        return _int(fees.get("base_fee_lamports"), 5000) + _int(fees.get("priority_fee_lamports"), 100000)

    def _free_cash(self):
        free = self.cash
        for o in self.pending.values():
            free -= self._tx_fee()
            if o["side"] == "buy":
                free -= _int(o["quote_lamports"])
        return free

    def _cap_lamports(self, c):
        caps = (self.hello or {}).get("caps") or {}
        bps = caps.get("max_order_bps_of_real_reserve", 100)
        return c.rq * int(bps) // BPS

    def _value(self, c, tokens):
        """Estimated liquidation proceeds (lamports) after curve fees."""
        if tokens <= 0 or c.vt <= 0 or c.vq <= 0:
            return 0
        q = tokens * c.vq // (c.vt + tokens)
        if q > c.rq:
            q = c.rq
        return q * 9875 // BPS  # ~95+30 bps protocol+creator fees

    def _window(self, c, slots):
        """Net flow, buys, buyers, price-up and near-high over the tape window."""
        lo = self.slot - slots
        net = buys = 0
        buyers = set()
        for slot, is_buy, sol, user in c.tape:
            if slot < lo:
                continue
            if is_buy:
                net += sol
                buys += 1
                if user:
                    buyers.add(user)
            else:
                net -= sol
        price = c.vq / c.vt if c.vt else 0.0
        start_price = None
        high = 0.0
        for slot, pr in c.prices:
            if slot < lo:
                start_price = pr
                continue
            if start_price is None:
                start_price = pr
            if pr > high:
                high = pr
        up = (price / start_price - 1.0) if start_price else 0.0
        near = (price / high) if high else 0.0
        return net, buys, len(buyers), up, near

    def _order(self, side, mint, amount, slip):
        self.counter += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": "o%d" % self.counter, "mint": mint,
                key: str(int(amount)), "max_slippage_bps": int(slip)}

    # -- main decision ----------------------------------------------------------
    def on_batch(self, batch):
        try:
            self._apply(batch)
            return self._decide()
        except Exception:
            # Never die on a malformed batch: an empty orders reply keeps the
            # run alive and deterministic.
            return []

    def _decide(self):
        p = self.p
        orders = []
        caps = (self.hello or {}).get("caps") or {}
        max_pos = int(caps.get("max_open_positions", 5))
        max_orders = int(caps.get("max_orders_per_batch", 16))
        slot = self.slot

        # 1) exits first: they free position slots and cash for entries.
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            c = self.curves.get(mint)
            if c is None or c.complete or self._pending_for(mint, "sell"):
                continue
            meta = self.pos_meta.setdefault(
                mint, {"entry_slot": slot, "peak": 0, "last_add": -99,
                       "kind": "main", "last_buy_price": 0.0})
            value = self._value(c, tokens)
            if value > meta["peak"]:
                meta["peak"] = value
            if meta["kind"] == "early":
                stop, arm, trail, hold = (p["early_stop"], p["early_trail_arm"],
                                          p["early_trail"], p["early_hold"])
            else:
                stop, arm, trail, hold = (p["stop_loss"], p["trail_arm"],
                                          p["trail"], p["max_hold"])
            reason = None
            if meta["kind"] == "probe":
                reason = "probe done"
            elif cost > 0 and value <= cost * (1.0 - stop):
                reason = "stop"
            elif cost > 0 and value >= cost * (1.0 + p["take_profit"]):
                reason = "take profit"
            elif (cost > 0 and meta["peak"] >= cost * (1.0 + arm)
                    and value <= meta["peak"] * (1.0 - trail)):
                reason = "trail"
            elif c.dev_sold and meta["kind"] == "early":
                reason = "creator sold"
            elif slot - meta["entry_slot"] >= hold and not (
                    cost > 0 and value >= cost * 1.25
                    and slot - meta["entry_slot"] < hold * 20):
                # a position already up 25%+ rides on its trailing stop
                reason = "time"
            elif slot - c.last_trade_slot >= p["stale_slots"]:
                reason = "stale"
            else:
                net, _, _, _, _ = self._window(c, int(p["fade_window"]))
                if net <= -int(p["fade_sol"] * SOL) and value < cost:
                    reason = "fade"
            if reason:
                orders.append(self._order("sell", mint, tokens, BPS))
                c.cooldown_until = slot + int(p["cooldown"])
                if meta["kind"] == "probe":
                    c.probe_state = 0

        selling = {o["mint"] for o in orders}
        committed = {m for m in self.positions if m not in selling}
        for o in self.pending.values():
            if o["side"] == "buy":
                committed.add(o["mint"])
        exposure = sum(cost for m, (_, cost) in self.positions.items()
                       if m not in selling)
        exposure += sum(_int(o["quote_lamports"]) for o in self.pending.values()
                        if o["side"] == "buy")

        def try_buy(c, want_sol, kind):
            """Append a buy order if caps/cash allow; return True if sent."""
            if len(orders) >= max_orders:
                return False
            amount = min(int(want_sol * SOL), self._cap_lamports(c))
            amount = min(amount, self._free_cash() - self._tx_fee()
                         - sum(_int(o["quote_lamports"]) for o in orders
                               if o["side"] == "buy"))
            if amount < int(p["min_buy"] * SOL):
                return False
            if exposure + amount > int(p["max_exposure"] * SOL) and kind != "probe":
                return False
            orders.append(self._order("buy", c.mint, amount, p["buy_slip_bps"]))
            return True

        # drawdown brake: preserve capital (and the >0 prize bar) after losses
        equity = self.cash + sum(
            self._value(self.curves[m], t) for m, (t, _) in self.positions.items()
            if m in self.curves)
        capital = _int((self.hello or {}).get("capital", {}).get("lamports"), 10 * SOL)
        brake = 1.0 if equity > capital * 0.94 else (0.5 if equity > capital * 0.88 else 0.0)

        # 2) new entries, best signal first (deterministic sort).
        candidates = []
        for mint in sorted(self.touched):
            c = self.curves[mint]
            if (c.complete or mint in committed or mint in selling
                    or self._pending_for(mint) or c.vt == 0):
                continue
            if slot < c.cooldown_until or c.entries >= p["max_entries"]:
                continue
            age = slot - c.created_slot
            rq_sol = c.rq / SOL
            price = c.vq / c.vt if c.vt else 0.0
            # early launch signal
            if age <= p["early_max_age"] and not c.dev_sold:
                buyers = len(c.buyers)
                sell_ratio = c.sell_sol / c.buy_sol if c.buy_sol else 1.0
                runup = price / c.create_price if c.create_price else 99.0
                if (p["early_min_rq"] <= rq_sol <= p["early_max_rq"]
                        and p["early_min_buyers"] <= buyers <= p["early_max_buyers"]
                        and c.dev_buy >= int(p["early_min_dev_buy"] * SOL)
                        and sell_ratio <= p["early_max_sell_ratio"]
                        and runup <= p["early_max_runup"]):
                    score = rq_sol + buyers
                    candidates.append((-score, mint, "early", p["early_stake"] * brake))
                    continue
        candidates.sort()
        for _, mint, kind, stake in candidates:
            if len(committed) >= max_pos:
                break
            c = self.curves[mint]
            if try_buy(c, stake, kind):
                committed.add(mint)
                exposure += _int(orders[-1]["quote_lamports"])
                c.entries += 1
                self.pos_meta[mint] = {"entry_slot": slot, "peak": 0,
                                       "last_add": slot, "kind": kind,
                                       "last_buy_price": c.vq / c.vt if c.vt else 0.0}

        # 3) guardrail probes: keep the distinct-coin round-trip pace up.
        tripped = sum(1 for c in self.curves.values() if c.tripped)
        elapsed = slot - (self.first_slot or slot)
        pace_want = p["probe_target_coins"] * min(1.0, elapsed / max(1, p["probe_pace_slots"]))
        in_flight = sum(1 for c in self.curves.values() if c.probe_state)
        if tripped + in_flight < pace_want and in_flight == 0 and len(committed) < max_pos:
            probes = []
            for mint, c in self.curves.items():
                if (c.complete or c.tripped or c.probe_state or mint in committed
                        or mint in selling or self._pending_for(mint)):
                    continue
                if c.rq >= int(p["probe_min_rq"] * SOL) and not c.dev_sold:
                    probes.append((-c.rq, mint))
            probes.sort()
            for _, mint in probes[:1]:
                c = self.curves[mint]
                if try_buy(c, p["probe_sol"], "probe"):
                    committed.add(mint)
                    c.probe_state = 1
                    self.pos_meta[mint] = {"entry_slot": slot, "peak": 0,
                                           "last_add": slot, "kind": "probe",
                                           "last_buy_price": 0.0}

        orders = orders[:max_orders]
        for o in orders:
            self.pending[o["client_id"]] = o
        return orders


def main():
    strat = Strategy()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            strat.on_hello(msg)
        elif kind == "batch":
            orders = strat.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
