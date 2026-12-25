"""Deterministic paper-trading bot for the Pump.fun replay sprint.

Strategy (no clock, no randomness, no network):
- Watch newly created coins. Buy once per mint, 0.02 SOL, only after the coin
  shows real activity: at least 15 trades, a size cap of at least the stake
  (so real quote reserves are at least ~2 SOL), price no more than 30% below
  its first-seen price, and age at most 3000 slots.
- At most the harness cap of open positions; never rebuy a mint, which also
  spreads trades across distinct mints.
- Sell the whole position on take-profit (+35% vs average cost), stop-loss
  (-20%), a 15% fall from the peak after being up 15%, or a 3000-slot time
  stop. The harness flattens anything left at the end.
Small fixed stakes keep any single coin from dominating the result.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

STAKE_LAMPORTS = 20_000_000  # 0.02 SOL, above the 0.01 SOL round-trip floor
MIN_TRADES = 16
MAX_AGE_SLOTS = 3_000
MAX_HOLD_SLOTS = 3_000
TAKE_PROFIT = 1.34
STOP_LOSS = 0.80
TRAIL_ARM = 1.15
TRAIL_DROP = 0.85
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 1_000
# Entry price floor vs first seen, as a percent: skip coins already down >30%.
PRICE_FLOOR_PERCENT = 70

first_price = {}   # mint -> (virtual_quote, virtual_token, slot) first seen
bought = set()     # mints ever bought (never rebuy)
entry_slot = {}    # mint -> slot its position was first seen held
peak_ratio = {}    # mint -> best price/cost ratio seen while held


def _pending_sell(state, mint):
    return any(p.order["side"] == "sell" and p.order["mint"] == mint
               for p in state.pending.values())


def on_batch(state, batch):
    caps = state.hello["caps"]
    slot = state.slot
    orders = []

    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent" and mint not in first_price:
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0:
                first_price[mint] = (curve.virtual_quote_reserves,
                                     curve.virtual_token_reserves, slot)

    # Exits first, so a freed slot can be reused in a later batch.
    for mint, holding in list(state.positions.items()):
        if holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        entry_slot.setdefault(mint, slot)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
            continue
        ratio = (curve.virtual_quote_reserves * holding.token_amount) / (
            curve.virtual_token_reserves * holding.cost_lamports)
        peak_ratio[mint] = max(peak_ratio.get(mint, ratio), ratio)
        held = slot - entry_slot[mint]
        if (ratio >= TAKE_PROFIT or ratio <= STOP_LOSS or held >= MAX_HOLD_SLOTS
                or (peak_ratio[mint] >= TRAIL_ARM
                    and ratio <= peak_ratio[mint] * TRAIL_DROP)):
            if not _pending_sell(state, mint) and len(orders) < caps["max_orders_per_batch"]:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})

    slots = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for e in batch["events"]:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        mint = e["mint"]
        if mint in bought or mint in state.positions or mint not in first_price:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.trades < MIN_TRADES:
            continue
        fq, ft, born = first_price[mint]
        if slot - born > MAX_AGE_SLOTS or curve.virtual_token_reserves <= 0:
            continue
        # Price vs first seen, cross-multiplied to stay in integers:
        # (vq/vt) >= (PRICE_FLOOR_PERCENT/100) * (fq/ft)
        if (curve.virtual_quote_reserves * ft * 100
                < fq * curve.virtual_token_reserves * PRICE_FLOOR_PERCENT):
            continue
        if state.max_buy_lamports(mint) < STAKE_LAMPORTS:
            continue
        if free < STAKE_LAMPORTS + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": STAKE_LAMPORTS,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        bought.add(mint)
        free -= STAKE_LAMPORTS + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
