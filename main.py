"""Deep-dip reversion bot for pump.fun 6h paper trading.

The harness sends a hello with caps and fees, then one batch per slot
carrying events, fills and marks; this bot answers each batch with orders.
It tracks every mint seen in batch events (peak price and real reserve,
a 300-slot price checkpoint/trough window, 600-slot buy/sell quote flow,
creator sells, first-crossing dip signal) and buys deep dips that have
started bouncing, in three stake tiers. Exits are asymmetric: a wide
take-profit, a tight stop, a trailing stop once in profit, a max hold,
and an immediate exit if the creator sells after entry.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000
SLIPPAGE_BPS = 3000

PRIMARY_STAKE = 300_000_000
PRIMARY_MIN_CAP = 120_000_000
TIER2_STAKE = 80_000_000
FILLER_STAKE = 20_000_000

MAX_POSITIONS = 5
MAX_ORDERS = 16

QUOTE_KEYS = (
    "quote_amount",
    "quote_lamports",
    "sol_amount",
    "amount_quote",
    "quote",
    "lamports",
)
ACTOR_KEYS = ("creator", "user", "trader", "wallet", "signer", "authority", "payer")


class Coin:
    __slots__ = (
        "first_slot",
        "created_slot",
        "creator",
        "trades",
        "peak_price",
        "peak_real",
        "prev_real",
        "hist",
        "flow",
        "buy_flow",
        "sell_flow",
        "last_creator_sell",
        "armed",
        "ever_crossed",
        "complete",
    )

    def __init__(self, slot):
        self.first_slot = slot
        self.created_slot = None
        self.creator = None
        self.trades = 0
        self.peak_price = 0.0
        self.peak_real = 0
        self.prev_real = None
        self.hist = deque()
        self.flow = deque()
        self.buy_flow = 0
        self.sell_flow = 0
        self.last_creator_sell = None
        self.armed = True
        self.ever_crossed = False
        self.complete = False


coins = {}
rt_coins = {}
last_exit_slot = {}
held_info = {}
order_slot = {}
prev_held = []
first_batch_slot = None


def _actor(event):
    for key in ACTOR_KEYS:
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            for inner in ("address", "pubkey", "wallet", "user"):
                found = value.get(inner)
                if isinstance(found, str) and found:
                    return found
    return None


def _quote_amount(event, real_delta):
    for key in QUOTE_KEYS:
        value = event.get(key)
        if isinstance(value, int) and value != 0:
            return abs(value)
        if isinstance(value, float) and value != 0:
            return abs(int(value))
    if real_delta:
        return abs(real_delta)
    return 0


def _is_buy(event, real_delta):
    value = event.get("is_buy")
    if isinstance(value, bool):
        return value
    value = event.get("isBuy")
    if isinstance(value, bool):
        return value
    side = event.get("side")
    if side == "buy":
        return True
    if side == "sell":
        return False
    if real_delta > 0:
        return True
    if real_delta < 0:
        return False
    return None


def _price(curve):
    if curve is None:
        return 0.0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return 0.0
    return vq / vt


def _prune(coin, slot):
    hist = coin.hist
    cutoff = slot - 300
    while len(hist) > 1 and hist[1][0] <= cutoff:
        hist.popleft()
    flow_cutoff = slot - 600
    flow = coin.flow
    while flow and flow[0][0] <= flow_cutoff:
        _, buy_q, sell_q = flow.popleft()
        coin.buy_flow -= buy_q
        coin.sell_flow -= sell_q
    if coin.buy_flow < 0:
        coin.buy_flow = 0
    if coin.sell_flow < 0:
        coin.sell_flow = 0


def _trough300(coin, slot, price):
    trough = price
    cutoff = slot - 300
    for sample_slot, sample_price in coin.hist:
        if sample_slot > cutoff and sample_price < trough:
            trough = sample_price
    return trough


def _buy_share(coin):
    total = coin.buy_flow + coin.sell_flow
    if total <= 0:
        return 0.0
    return coin.buy_flow / total


def _update_coin(state, event, slot):
    mint = event.get("mint")
    if not isinstance(mint, str) or not mint:
        return None
    coin = coins.get(mint)
    if coin is None:
        coin = Coin(slot)
        coins[mint] = coin
    kind = event.get("event")
    curve = state.curves.get(mint)
    if curve is not None and curve.created_slot is not None and coin.created_slot is None:
        coin.created_slot = curve.created_slot
    if kind == "CreateEvent":
        coin.created_slot = event.get("slot", slot)
        actor = _actor(event)
        if actor is not None:
            coin.creator = actor
        coin.prev_real = 0
        if curve is not None:
            price = _price(curve)
            if price > coin.peak_price:
                coin.peak_price = price
            if price > 0:
                coin.hist.append((slot, price))
        return mint
    if kind == "CompleteEvent" or (curve is not None and curve.complete and kind not in ("TradeEvent",)):
        coin.complete = True
        return mint
    if kind != "TradeEvent":
        if curve is not None and curve.complete:
            coin.complete = True
        return mint

    # TradeEvent: reserves in the event are the post-trade reserves.
    try:
        vt = int(event.get("virtual_token_reserves") or 0)
        vq = int(event.get("virtual_quote_reserves") or 0)
        real = int(event.get("real_quote_reserves") or 0)
    except (TypeError, ValueError):
        return mint
    coin.trades += 1
    if curve is not None and curve.trades > coin.trades:
        coin.trades = curve.trades
    price = (vq / vt) if vt > 0 and vq > 0 else 0.0
    if price > coin.peak_price:
        coin.peak_price = price
    if real > coin.peak_real:
        coin.peak_real = real
    real_delta = 0
    if coin.prev_real is not None:
        real_delta = real - coin.prev_real
    coin.prev_real = real

    is_buy = _is_buy(event, real_delta)
    quote = _quote_amount(event, real_delta)
    if is_buy is True and quote > 0:
        coin.flow.append((slot, quote, 0))
        coin.buy_flow += quote
    elif is_buy is False and quote > 0:
        coin.flow.append((slot, 0, quote))
        coin.sell_flow += quote

    actor = _actor(event)
    if coin.creator is None and kind == "CreateEvent" and actor is not None:
        coin.creator = actor
    if is_buy is False and actor is not None and coin.creator is not None and actor == coin.creator:
        coin.last_creator_sell = slot

    if price > 0:
        coin.hist.append((slot, price))
    _prune(coin, slot)
    return mint


def _primary_signal(coin, curve, slot, price):
    if coin.complete or curve is None or curve.complete:
        return False
    if price <= 0 or coin.peak_price <= 0 or coin.peak_real <= 0:
        return False
    real = curve.real_quote_reserves
    if real < 12 * SOL:
        return False
    created = coin.created_slot if coin.created_slot is not None else coin.first_slot
    if slot - created < 1200:
        return False
    if coin.trades < 50:
        return False
    if price > 0.43 * coin.peak_price:
        return False
    if real < 0.40 * coin.peak_real:
        return False
    if coin.last_creator_sell is not None and slot - coin.last_creator_sell < 1200:
        return False
    _prune(coin, slot)
    if not coin.hist:
        return False
    if price < 0.90 * coin.hist[0][1]:
        return False
    if price < 1.05 * _trough300(coin, slot, price):
        return False
    if _buy_share(coin) < 0.41:
        return False
    return True


def _tier2_signal(coin, curve, slot, price):
    if coin.complete or curve is None or curve.complete:
        return False
    if price <= 0 or coin.peak_price <= 0 or coin.peak_real <= 0:
        return False
    real = curve.real_quote_reserves
    if real < 12 * SOL:
        return False
    created = coin.created_slot if coin.created_slot is not None else coin.first_slot
    if slot - created < 1200:
        return False
    if coin.trades < 50:
        return False
    if price > 0.55 * coin.peak_price:
        return False
    if real < 0.40 * coin.peak_real:
        return False
    if coin.last_creator_sell is not None and slot - coin.last_creator_sell < 1200:
        return False
    _prune(coin, slot)
    if not coin.hist:
        return False
    if price < 0.90 * coin.hist[0][1]:
        return False
    if price < 1.05 * _trough300(coin, slot, price):
        return False
    if _buy_share(coin) < 0.41:
        return False
    return True


def _filler_signal(coin, curve, slot, price):
    # Looser filler tier: shallower dip and smaller reserve floor,
    # with the same bounce and buy-flow support as the primary dip.
    if coin.complete or curve is None or curve.complete:
        return False
    if price <= 0 or coin.peak_price <= 0:
        return False
    if curve.real_quote_reserves < 4 * SOL:
        return False
    if price > 0.65 * coin.peak_price:
        return False
    if coin.last_creator_sell is not None and slot - coin.last_creator_sell < 1200:
        return False
    _prune(coin, slot)
    if coin.hist and price < 0.90 * coin.hist[0][1]:
        return False
    if price < 1.05 * _trough300(coin, slot, price):
        return False
    if _buy_share(coin) < 0.41:
        return False
    return True


def on_batch(state, batch):
    global first_batch_slot, prev_held
    slot = batch.get("slot", state.slot)
    if not isinstance(slot, int):
        slot = state.slot
    if first_batch_slot is None:
        first_batch_slot = slot

    caps = state.hello.get("caps") or {}
    max_positions = min(MAX_POSITIONS, int(caps.get("max_open_positions") or MAX_POSITIONS))
    max_orders = min(MAX_ORDERS, int(caps.get("max_orders_per_batch") or MAX_ORDERS))
    tx_fee = state.tx_fee_lamports()
    free_cash = state.free_cash_lamports()

    # Fold this batch's events into per-mint tracking, in event order.
    event_mints = []
    seen = {}
    for event in batch.get("events") or []:
        if not isinstance(event, dict):
            continue
        mint = _update_coin(state, event, slot)
        if mint is not None and mint not in seen:
            seen[mint] = True
            event_mints.append(mint)

    positions = state.positions or {}

    # Round trips: a mint held last batch and gone now has completed one.
    for mint in prev_held:
        if mint not in positions:
            rt_coins[mint] = True
            last_exit_slot[mint] = slot
            held_info.pop(mint, None)
    prev_held = list(positions.keys())

    # Entry bookkeeping: ratio is marked against average cost per token
    # (cost_lamports / token_amount) from the account position itself.
    for mint, holding in positions.items():
        info = held_info.get(mint)
        if info is None:
            held_info[mint] = {
                "entry_slot": order_slot.get(mint, slot),
                "peak_ratio": 1.0,
            }

    pending_mints = {}
    for pending in (state.pending or {}).values():
        try:
            pending_mints[pending.order.get("mint")] = True
        except AttributeError:
            continue

    orders = []

    # Exits first, every batch, for every held position.
    for mint in sorted(positions.keys()):
        if len(orders) >= max_orders:
            break
        if mint in pending_mints:
            continue
        holding = positions[mint]
        tokens = holding.token_amount
        cost = holding.cost_lamports
        if tokens <= 0 or cost <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        coin = coins.get(mint)
        if coin is not None and coin.complete:
            continue
        price = _price(curve)
        if price <= 0:
            continue
        entry_price = cost / tokens
        if entry_price <= 0:
            continue
        ratio = price / entry_price
        info = held_info.get(mint) or {"entry_slot": slot, "peak_ratio": 1.0}
        if ratio > info["peak_ratio"]:
            info["peak_ratio"] = ratio
        held_info[mint] = info
        creator_sold = (
            coin is not None
            and coin.last_creator_sell is not None
            and coin.last_creator_sell > info["entry_slot"]
        )
        should_exit = (
            ratio >= 1.60
            or ratio <= 0.95
            or (info["peak_ratio"] >= 1.07 and ratio <= info["peak_ratio"] * 0.96)
            or slot - info["entry_slot"] >= 700
            or creator_sold
        )
        if not should_exit:
            continue
        if free_cash < tx_fee:
            continue
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": int(tokens),
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        pending_mints[mint] = True
        free_cash -= tx_fee

    # Pacing against the distinct round-trip coin target.
    elapsed = slot - first_batch_slot
    if elapsed < 0:
        elapsed = 0
    desired = 34.0 * min(1.0, elapsed / 48000.0)
    behind = desired - len(rt_coins)

    committed = state.committed_position_count()
    free_slots = max_positions - committed

    # Evaluate dip signals for mints touched by this batch only.
    primary = []
    tier2 = []
    filler = []
    for mint in event_mints:
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None:
            continue
        price = _price(curve)
        if price <= 0 or coin.peak_price <= 0:
            continue
        dip = 1.0 - price / coin.peak_price
        fresh = 0 if mint not in rt_coins else 1

        signal = _primary_signal(coin, curve, slot, price)
        if signal:
            if coin.armed:
                primary.append((fresh, -dip, mint))
            coin.armed = False
            coin.ever_crossed = True
        else:
            coin.armed = True

        if coin.ever_crossed and _tier2_signal(coin, curve, slot, price):
            tier2.append((fresh, -dip, mint))
        if _filler_signal(coin, curve, slot, price):
            filler.append((fresh, -dip, mint))

    primary.sort()
    tier2.sort()
    filler.sort()

    def try_buy(mint, stake, min_cap, cooldown):
        nonlocal free_cash, free_slots
        if len(orders) >= max_orders or free_slots <= 0:
            return False
        if mint in positions or mint in pending_mints:
            return False
        exited = last_exit_slot.get(mint)
        if exited is not None and slot - exited < cooldown:
            return False
        cap = state.max_buy_lamports(mint)
        if cap < min_cap:
            return False
        amount = min(stake, cap)
        if amount < min_cap and stake != PRIMARY_STAKE:
            return False
        if amount <= 0 or free_cash < amount + tx_fee:
            return False
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": int(amount),
                "max_slippage_bps": SLIPPAGE_BPS,
            }
        )
        pending_mints[mint] = True
        order_slot[mint] = slot
        free_cash -= amount + tx_fee
        free_slots -= 1
        return True

    # Circuit breaker: mark equity at current curve prices; once the
    # drawdown from the 10 SOL starting capital passes 0.45 SOL, halve
    # the primary and tier2 stakes until equity recovers.
    equity = float(state.cash)
    for mint, holding in positions.items():
        mark_price = _price(state.curves.get(mint))
        if mark_price > 0 and holding.token_amount > 0:
            equity += holding.token_amount * mark_price
    breaker = equity - 10 * SOL < -450_000_000
    primary_stake = PRIMARY_STAKE // 2 if breaker else PRIMARY_STAKE
    tier2_stake = TIER2_STAKE // 2 if breaker else TIER2_STAKE

    for _, _, mint in primary:
        try_buy(mint, primary_stake, PRIMARY_MIN_CAP, 8000)

    if free_slots >= 3 or behind > 6:
        for _, _, mint in tier2:
            # Re-check the gate as slots are consumed.
            if free_slots < 3 and behind <= 6:
                break
            try_buy(mint, tier2_stake, tier2_stake, 8000)

    # Fresh coins already held or pending will become distinct round
    # trips, so they count against the pacing shortfall; otherwise
    # filler overshoots the target and churns small stakes.
    inflight_fresh = 0
    for mint in positions:
        if mint not in rt_coins:
            inflight_fresh += 1
    for pending in (state.pending or {}).values():
        try:
            if pending.order.get("side") == "buy" and pending.order.get("mint") not in rt_coins:
                if pending.order.get("mint") not in positions:
                    inflight_fresh += 1
        except AttributeError:
            continue
    behind_effective = behind - inflight_fresh
    if behind_effective > 6:
        for _, _, mint in filler:
            # Filler exists to add distinct round-trip coins, so it
            # only buys coins that have not completed one yet. Keep
            # one position slot in reserve for a primary dip unless
            # pacing is far behind.
            if behind_effective <= 6:
                break
            if mint in rt_coins:
                continue
            if behind_effective <= 12 and free_slots < 2:
                break
            if try_buy(mint, FILLER_STAKE, FILLER_STAKE, 600):
                behind_effective -= 1

    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
