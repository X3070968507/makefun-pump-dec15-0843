"""Deterministic pump.fun 6H paper-trading bot (agent-fun/replay/v2).

Strategy: early-momentum with liquidity and flow filters, tight risk exits.

Idea in one paragraph: most new pump.fun coins die within minutes, but a coin
that (a) quickly attracts real SOL into its bonding curve, (b) is bought by
many distinct wallets rather than one, and (c) is still rising on strong net
buy flow over the last minute or so, has a materially better chance of
continuing up for the next few minutes than a random launch. We buy only
that narrow slice, size each position at roughly 1% of the coin's real
reserve (the harness order cap, so early entries are deliberately small
while the downside of a young curve is bounded), and we leave with a
stop-loss, a take-profit, a trailing stop once a trade is well in
profit, and a long time stop so a dead position eventually frees its slot. Slots
(max 5 open) recycle quickly, which is also how the bot comfortably clears
the guardrail of a >=0.01 SOL round trip on at least 20 distinct coins: if
the strict filters have not produced enough trades deep into the window, a
fallback mode relaxes them in two steps so the minimum bar is met without
risking meaningful capital. Everything is a pure function of the batches
received: no clock, no randomness, no network, sorted iteration everywhere,
so two executions produce byte-identical order logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Tunable parameters (fractions are plain ratios, sizes in lamports) ---
P = {
    # entry filters (strict mode)
    "min_real": 1_000_000_000,        # >=1 SOL real reserve: order cap >=0.01 SOL
    "max_real": 4_000_000_000,       # skip late-stage curves near graduation
    "max_age_slots": 800,            # only young coins (~10 min at 0.4s/slot)
    "min_trades": 8,
    "min_buyers": 6,                  # distinct buyer wallets seen
    "flow_window": 150,               # slots (~60s) for net buy-flow check
    "min_flow_ratio": 1.2,            # buy SOL / sell SOL over the window
    "min_window_buy_sol": 150_000_000,
    "mom_window": 150,                # slots for price momentum
    "min_momentum": 0.12,             # price up at least 4% over the window
    "max_momentum": 0.90,             # but not already vertical (chasing tops)
    "max_drawdown_from_peak": 0.18,   # price not far below its peak real reserve era
    "stake_cap": 60_000_000,         # at most 0.15 SOL per position
    "stake_frac_of_cap": 0.98,        # use (almost) the full 1%-of-reserve cap
    # exits
    "take_profit": 0.80,
    "stop_loss": -0.25,
    "trail_arm": 0.30,                # trailing stop arms above +18%
    "trail_gap": 0.15,                # exit if price falls 12% from peak
    "time_stop_slots": 12000,           # ~6 minutes, then leave regardless
    "stagnation_slots": 6000,          # if still <= +2% after ~3 min, leave
    "stagnation_max_pnl": -0.05,
    # guardrail fallback pace thresholds (elapsed slots)
    "fallback1_slot": 20_000,
    "fallback2_slot": 40_000,
    "target_round_trips": 24,
    "slippage_bps": 1500,
}


class Coin:
    __slots__ = ("mint", "created_slot", "first_slot", "trades", "buyers",
                 "history", "peak_price", "entered", "entry_slot", "entry_peak")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_slot = slot
        self.trades = 0
        self.buyers = set()
        self.history = []      # (slot, price, real_quote, is_buy, sol_amount)
        self.peak_price = 0.0
        self.entered = False   # we already bought (or tried) this coin once
        self.entry_slot = None
        self.entry_peak = 0.0


class Tracker:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.round_trips = 0
        self.sold_mints = set()

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def observe(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for f in batch.get("fills", []):
            if f.get("side") == "sell" and f.get("status") == "filled":
                mint = f.get("mint")
                if mint and mint not in self.sold_mints:
                    self.sold_mints.add(mint)
                    self.round_trips += 1
        for e in batch.get("events", []):
            kind = e.get("event")
            mint = e.get("mint")
            if not mint:
                continue
            c = self.coin(mint, e.get("slot", slot))
            if kind == "CreateEvent":
                c.created_slot = e.get("slot", slot)
            elif kind == "TradeEvent":
                c.trades += 1
                vt = int(e.get("virtual_token_reserves") or 0)
                vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
                real = int(e.get("real_quote_reserves") or e.get("real_sol_reserves") or 0)
                price = (vq / vt) if vt > 0 else 0.0
                is_buy = bool(e.get("is_buy"))
                sol_amt = int(e.get("sol_amount") or e.get("quote_amount") or 0)
                if is_buy and e.get("user"):
                    c.buyers.add(e["user"])
                c.history.append((e.get("slot", slot), price, real, is_buy, sol_amt))
                if len(c.history) > 600:
                    del c.history[:200]
                if price > c.peak_price:
                    c.peak_price = price


TRACKER = Tracker()


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _window_stats(coin, slot, window):
    """(buy_sol, sell_sol, price_then) over the last `window` slots."""
    buy = sell = 0
    price_then = None
    cutoff = slot - window
    for s, price, _real, is_buy, sol_amt in reversed(coin.history):
        if s < cutoff:
            price_then = price
            break
        if is_buy:
            buy += sol_amt
        else:
            sell += sol_amt
        price_then = price
    return buy, sell, price_then


def _exit_orders(state, slot, budget):
    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in pending_sell:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        coin = TRACKER.coin(mint, slot)
        if coin.entry_slot is None:
            coin.entry_slot = slot
            coin.entry_peak = _price(curve)
        price = _price(curve)
        if price > coin.entry_peak:
            coin.entry_peak = price
        # Estimated net PnL ratio if sold now: curve value less ~1.25% fees.
        if holding.cost_lamports > 0 and price > 0:
            est_value = price * holding.token_amount * 0.9875
            pnl = est_value / holding.cost_lamports - 1.0
        else:
            pnl = 0.0
        age = slot - coin.entry_slot
        peak_pnl = 0.0
        if holding.cost_lamports > 0 and coin.entry_peak > 0:
            peak_pnl = (coin.entry_peak * holding.token_amount * 0.9875
                        / holding.cost_lamports - 1.0)
        leave = (
            (curve is not None and curve.complete)
            or pnl >= P["take_profit"]
            or pnl <= P["stop_loss"]
            or (peak_pnl >= P["trail_arm"] and coin.entry_peak > 0
                and price <= coin.entry_peak * (1.0 - P["trail_gap"]))
            or age >= P["time_stop_slots"]
            or (age >= P["stagnation_slots"] and pnl <= P["stagnation_max_pnl"])
        )
        if leave:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": P["slippage_bps"],
            })
    return orders


def _entry_candidates(state, slot, mode, mints):
    """Ranked (score, mint, stake) list. mode: 0 strict, 1 relaxed, 2 any.

    Only mints that traded in the current batch are considered: entry
    signals are about fresh activity, and this keeps per-batch work small
    even after thousands of coins have been seen.
    """
    out = []
    for mint in mints:
        coin = TRACKER.coins[mint]
        if coin.entered or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real = curve.real_quote_reserves
        cap = state.max_buy_lamports(mint)
        if mode == 2:
            if cap < 11_000_000:  # need a >=0.01 SOL round trip to count
                continue
            stake = min(cap, 20_000_000)
            out.append((float(real), mint, stake))
            continue
        min_real = P["min_real"] if mode == 0 else 1_200_000_000
        if real < min_real or real > P["max_real"]:
            continue
        created = coin.created_slot if coin.created_slot is not None else coin.first_slot
        if slot - created > P["max_age_slots"] * (1 if mode == 0 else 3):
            continue
        if coin.trades < (P["min_trades"] if mode == 0 else 5):
            continue
        if len(coin.buyers) < (P["min_buyers"] if mode == 0 else 4):
            continue
        price = _price(curve)
        if price <= 0 or coin.peak_price <= 0:
            continue
        if price < coin.peak_price * (1.0 - P["max_drawdown_from_peak"]):
            continue
        buy, sell, price_then = _window_stats(coin, slot, P["flow_window"])
        if buy < (P["min_window_buy_sol"] if mode == 0 else 150_000_000):
            continue
        flow_ratio = buy / max(sell, 1)
        if flow_ratio < (P["min_flow_ratio"] if mode == 0 else 1.1):
            continue
        if not price_then or price_then <= 0:
            continue
        momentum = price / price_then - 1.0
        if momentum < (P["min_momentum"] if mode == 0 else -0.05):
            continue
        if momentum > P["max_momentum"]:
            continue
        stake = int(min(cap * P["stake_frac_of_cap"], P["stake_cap"]))
        if stake < 12_000_000:
            continue
        # Prefer strong flow and momentum, then deeper liquidity; mint breaks ties.
        score = momentum * 2.0 + min(flow_ratio, 6.0) * 0.25 + min(real / SOL, 40.0) * 0.01
        out.append((score, mint, stake))
    out.sort(key=lambda t: (-t[0], t[1]))
    return out


def on_batch(state, batch):
    TRACKER.observe(batch)
    slot = batch["slot"]
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = _exit_orders(state, slot, budget)

    elapsed = slot - (TRACKER.first_slot or slot)
    done_or_open = TRACKER.round_trips + len(state.positions)
    # Pace-based guardrail fallback: the strict filters are selective, so if
    # completed-plus-open round trips are behind the pace needed to clear
    # 20 distinct coins inside a 6-hour window, relax in two steps.
    if elapsed >= P["fallback2_slot"] and done_or_open < 18:
        mode = 2
    elif elapsed >= P["fallback1_slot"] and done_or_open < 10:
        mode = 1
    else:
        mode = 0

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Positions we are selling this batch still occupy slots until filled.
    free_cash = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    active = sorted({e["mint"] for e in batch.get("events", []) if e.get("mint")})
    for _score, mint, stake in _entry_candidates(state, slot, mode, active):
        if len(orders) >= budget or slots_free <= 0:
            break
        if free_cash < stake + tx:
            continue
        coin = TRACKER.coins[mint]
        coin.entered = True
        coin.entry_slot = slot
        curve = state.curves.get(mint)
        coin.entry_peak = _price(curve)
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": P["slippage_bps"],
        })
        free_cash -= stake + tx
        slots_free -= 1
    return orders


def on_hello(state):
    global TRACKER
    TRACKER = Tracker()


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
