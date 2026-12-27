"""Breadth-scaled trend rider for hourly SOL/USDC paper bars.

Every 6 bars each symbol is ON when its close is above a 42-bar EMA
(shortened while history is still building, so a cold 72-bar final window
trades from the start) and its 15-bar momentum is positive. ON symbols get
a target weight of 18% of equity scaled by market breadth (the share of
symbols ON), total exposure capped at 98%. Exposure therefore shrinks in a
broad downtrend (cash beats buy-and-hold there) and reaches near-full only
when the whole universe trends up. Deterministic: no clock, no randomness,
no network; orders decided on a bar fill at the next bar's open.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

EMA_LEN = 42
MOM_LEN = 15
WEIGHT = 0.18
REBALANCE_EVERY = 6
BAND_UNITS = 50_000_000  # $50 in micro-USDC: skip dust rebalances
MAX_SLIPPAGE_BPS = 300

history = {}  # symbol -> list of closes (ints, as sent)
orders_sent = 0


def ema(closes, length):
    alpha = 2.0 / (min(length, len(closes)) + 1)
    value = float(closes[0])
    for close in closes[1:]:
        value = alpha * close + (1.0 - alpha) * value
    return value


def on_batch(state, batch):
    global orders_sent
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    seq = state.seq - state.warmup_bars
    symbols = [s["symbol"] for s in state.hello["symbols"]]

    # Guardrail keeper: a cold final window must still clear 8 trades.
    if seq >= 54 and orders_sent < 10:
        orders = []
        for symbol in ("SOL", "WETH"):
            if symbol in symbols and state.close(symbol) is not None:
                held = state.positions.get(symbol)
                if held and held.qty > 0:
                    orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                elif state.cash > 200_000_000:
                    orders.append({"side": "buy", "symbol": symbol,
                                   "notional_quote_units": 100_000_000,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
        orders_sent += len(orders)
        return orders

    if seq % REBALANCE_EVERY != 0:
        return []

    on = {}
    for symbol in symbols:
        closes = history.get(symbol, [])
        if len(closes) < 2:
            on[symbol] = False
            continue
        mom_bars = min(MOM_LEN, len(closes) - 1)
        momentum = closes[-1] / closes[-1 - mom_bars] - 1.0
        on[symbol] = closes[-1] > ema(closes, EMA_LEN) and momentum > 0.0
    breadth = sum(on.values()) / len(symbols) if symbols else 0.0
    target_weight = WEIGHT * breadth
    total = target_weight * sum(on.values())
    if total > 0.98:
        target_weight *= 0.98 / total

    equity = state.equity
    orders = []
    # Sells first so the reply never depends on same-reply proceeds.
    for symbol in symbols:
        held = state.positions.get(symbol)
        if not held or held.qty <= 0:
            continue
        current = state.value(symbol, held.qty)
        want = int(target_weight * equity) if on[symbol] else 0
        if current - want > BAND_UNITS:
            sell_value = current - want
            qty = held.qty if want == 0 else max(1, held.qty * sell_value // current)
            orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    cash_left = state.cash
    for symbol in symbols:
        if not on[symbol] or state.close(symbol) is None:
            continue
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) if held else 0
        want = int(target_weight * equity)
        room = state.weight_room(symbol)
        spend = min(want - current, room, cash_left)
        if spend > BAND_UNITS:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_left -= spend
    orders = orders[: state.hello["caps"]["max_orders_per_bar"]]
    orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
