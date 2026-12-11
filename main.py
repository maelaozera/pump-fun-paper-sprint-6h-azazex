"""Pump.fun paper-sprint bot: early-momentum sniper with disciplined exits.

The bot watches every new bonding curve from its CreateEvent and buys only
young coins whose opening tape shows genuine outside interest: several
non-creator buys from distinct wallets, net SOL flowing in, and the price
already up a little from its create price but not yet run away. Each coin
gets one small ticket (0.05 SOL). A position is sold in full on a take-profit
(+60%), a stop-loss (-25%), a trailing stop once it is up 20%, a creator
sell, a long hold, or a stale tape; half is taken off at +40% first.

Everything is a pure function of the batches the harness feeds in: no clock,
no randomness, no I/O, and iteration only over insertion-ordered dicts fed
by the batch stream, so two runs produce byte-identical action logs.

Money is kept in integer lamports throughout; ratios are compared with
integer cross-multiplication, never with floats.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- Entry: how much, and what a young coin must show -----------------------
STAKE_LAMPORTS = 50_000_000          # 0.05 SOL per coin (one ticket, no adds)
MIN_BUY_LAMPORTS = 12_000_000        # smallest buy worth sending (guardrail needs >= 0.01 SOL)
MAX_ENTRY_AGE_SLOTS = 90             # buy only coins this young (slots since CreateEvent)
MIN_BUYS = 5                         # non-creator buy trades seen before entry
MIN_BUYERS = 4                       # distinct non-creator buyers before entry
MIN_NET_LAMPORTS = 100_000_000        # net non-creator inflow (buys minus sells) since create
MIN_RUNUP_BPS = 500                  # price must be up >= 5% from its create price
MAX_RUNUP_BPS = 4000                 # skip coins already up > 40% (do not chase the top)
MIN_REAL_LAMPORTS = 3_000_000_000    # real SOL >= 3 so the 1% cap fits a >= 0.012 SOL buy
MAX_REAL_LAMPORTS = 40_000_000_000   # skip curves already holding > 40 real SOL
MAX_BUYER_SHARE_BPS = 8000           # largest single buyer at most 80% of buy SOL
BUY_SLIPPAGE_BPS = 1500              # buys refuse a > 15% price jump over the 2-slot latency
SELL_SLIPPAGE_BPS = 10_000           # sells always go out wide open

# --- Exits ------------------------------------------------------------------
TAKE_PROFIT_BPS = 4000               # sell everything once the position is up 40%
PARTIAL_TP_BPS = 2500                # sell half once it is up 25%
PARTIAL_TP_PART_BPS = 5000           # share of the tokens the partial sale takes (50%)
STOP_LOSS_BPS = 1500                 # sell everything once it is down 15%
TRAIL_ARM_BPS = 1500                 # trailing stop arms once the position is up 15%
TRAIL_BPS = 2000                     # ... then exits on a 20% fall from its best value
MAX_HOLD_SLOTS = 900                 # never hold longer than this many slots
STALE_SLOTS = 300                    # exit when no trade has hit the coin for this long
NEAR_HIGH_BPS = 8500                 # entry needs the price within 15% of its high since create
CURVE_FEE_BPS = 125                  # protocol 95 bps + creator 30 bps, charged on the way out


class Tape:
    """Opening tape of one curve: aggregates only, no per-trade list."""

    __slots__ = (
        "created_slot",
        "creator",
        "create_vq",
        "create_vt",
        "high_vq",
        "high_vt",
        "buys",
        "buy_sol",
        "sell_sol",
        "buyers",
        "top_buyer_sol",
        "dev_sold",
        "last_trade_slot",
    )

    def __init__(self, created_slot, creator, create_vq, create_vt):
        self.created_slot = created_slot
        self.creator = creator
        self.create_vq = create_vq
        self.create_vt = create_vt
        self.high_vq = create_vq
        self.high_vt = create_vt
        self.buys = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = {}             # wallet -> lamports bought (non-creator only)
        self.top_buyer_sol = 0
        self.dev_sold = False
        self.last_trade_slot = created_slot


class Held:
    """A position we are managing, with its exit bookkeeping."""

    __slots__ = ("opened_slot", "peak_value", "partial_done")

    def __init__(self, opened_slot):
        self.opened_slot = opened_slot
        self.peak_value = 0
        self.partial_done = False


# Tapes by mint, in first-seen order. Only membership is ever tested on
# `decided` and `done`; they are never iterated.
tapes = {}
held = {}
decided = {}   # mint -> True while our first buy for it is still in flight
done = {}      # mints already traded once (one ticket per coin, ever)


def _sell_value_lamports(state, mint, tokens):
    """Lamports a sale of `tokens` would bring back, curve fees and tx fee off.

    The quote-out is capped at the curve's real SOL: a sale can never
    take out more SOL than the curve actually holds. Returns 0 when the
    curve is unknown or the sale would not cover its fee.
    """
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0:
        return 0
    quote = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    if quote > curve.real_quote_reserves:
        quote = curve.real_quote_reserves
    quote -= quote * CURVE_FEE_BPS // BPS
    quote -= state.tx_fee_lamports()
    return quote if quote > 0 else 0


def _max_sellable_tokens(curve, tokens):
    """Most tokens whose sale still fits inside the curve's real SOL.

    quote-out(t) = t*vq/(vt+t) must stay under the real reserve, so
    t <= rq*vt/(vq-rq); a 1% margin keeps the fill safely under the cap.
    Returns 0 when nothing can be sold.
    """
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    rq = curve.real_quote_reserves
    if rq <= 0 or vt <= 0:
        return 0
    if vq <= rq:
        return tokens
    limit = rq * vt // (vq - rq)
    limit = limit * 99 // 100
    return tokens if limit > tokens else limit


def _runup_bps(tape, curve):
    """Price now over the create price, in basis points minus 10_000.

    Integer cross-multiplication: (vq/vt) / (create_vq/create_vt) - 1.
    """
    if tape.create_vq <= 0 or tape.create_vt <= 0:
        return -BPS
    if curve.virtual_quote_reserves <= 0 or curve.virtual_token_reserves <= 0:
        return -BPS
    num = curve.virtual_quote_reserves * tape.create_vt
    den = curve.virtual_token_reserves * tape.create_vq
    return (num * BPS // den) - BPS


def _entry_ok(state, mint, tape, now):
    """True when a young coin's opening tape earns its one ticket."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if tape.created_slot is None:
        return False
    age = now - tape.created_slot
    if age < 0 or age > MAX_ENTRY_AGE_SLOTS:
        return False
    if tape.dev_sold:
        return False
    if tape.buys < MIN_BUYS:
        return False
    if len(tape.buyers) < MIN_BUYERS:
        return False
    if tape.buy_sol - tape.sell_sol < MIN_NET_LAMPORTS:
        return False
    if tape.buy_sol > 0 and tape.top_buyer_sol * BPS > tape.buy_sol * MAX_BUYER_SHARE_BPS:
        return False
    runup = _runup_bps(tape, curve)
    if runup < MIN_RUNUP_BPS or runup > MAX_RUNUP_BPS:
        return False
    if tape.high_vt > 0 and curve.virtual_token_reserves > 0:
        # The price must still sit near its high since creation: a coin
        # that already gave its run back is fading, not accelerating.
        if (
            curve.virtual_quote_reserves * tape.high_vt * BPS
            < tape.high_vq * curve.virtual_token_reserves * NEAR_HIGH_BPS
        ):
            return False
    real = curve.real_quote_reserves
    if real < MIN_REAL_LAMPORTS or real > MAX_REAL_LAMPORTS:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    # Our own fills: a rejected first buy frees the coin for another try
    # while it is still young; a filled one moves it into `held` below.
    for fill in batch["fills"]:
        if fill["status"] == "rejected" and fill["side"] == "buy":
            decided.pop(fill["mint"], None)

    # First pass over the batch's events: keep every tape current.
    traded = []   # mints that traded this batch, in first-seen order
    seen_traded = {}
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            existing = tapes.get(mint)
            if existing is not None and existing.created_slot is None:
                existing.created_slot = event["slot"]
                existing.creator = event.get("creator") or event.get("user")
                existing.create_vq = int(event["virtual_quote_reserves"])
                existing.create_vt = int(event["virtual_token_reserves"])
            else:
                tapes[mint] = Tape(
                    event["slot"],
                    event.get("creator") or event.get("user"),
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape(None, event.get("creator"), 0, 0)
                tapes[mint] = tape
            sol = int(event["sol_amount"])
            user = event["user"]
            event_vq = int(event["virtual_quote_reserves"])
            event_vt = int(event["virtual_token_reserves"])
            if tape.high_vt <= 0 or event_vq * tape.high_vt > tape.high_vq * event_vt:
                tape.high_vq = event_vq
                tape.high_vt = event_vt
            if event["is_buy"]:
                if user != tape.creator:
                    tape.buys += 1
                    tape.buy_sol += sol
                    prev = tape.buyers.get(user, 0)
                    tape.buyers[user] = prev + sol
                    if prev + sol > tape.top_buyer_sol:
                        tape.top_buyer_sol = prev + sol
            else:
                if user == tape.creator:
                    tape.dev_sold = True
                elif user != tape.creator:
                    tape.sell_sol += sol
            tape.last_trade_slot = event["slot"]
            if mint not in seen_traded:
                seen_traded[mint] = True
                traded.append(mint)
        else:  # CompleteEvent: nothing to record; the curve is marked complete.
            if mint not in seen_traded:
                seen_traded[mint] = True
                traded.append(mint)

    # Pending orders by mint, so exits never double-send and entries never
    # chase a coin whose buy is already in flight.
    pending_sell = {}
    for pending in state.pending.values():
        if pending.order["side"] == "sell":
            pending_sell[pending.order["mint"]] = True

    # Exits first: every held position is re-priced and sold on the first
    # rule that fires. A position with a sale already in flight is left
    # alone until its fill lands, so its peak is not re-armed mid-sale.
    for mint in list(held):
        if mint in pending_sell:
            continue
        position = state.positions.get(mint)
        if position is None:
            if mint not in decided and mint not in pending_sell:
                held.pop(mint, None)
                done[mint] = True
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        record = held[mint]
        tokens = position.token_amount
        cost = position.cost_lamports
        value = _sell_value_lamports(state, mint, tokens)
        if value > record.peak_value:
            record.peak_value = value
        tape = tapes.get(mint)
        sell_all = False
        sell_half = False
        if value * BPS <= cost * (BPS - STOP_LOSS_BPS):
            sell_all = True
        elif value * BPS >= cost * (BPS + TAKE_PROFIT_BPS):
            sell_all = True
        elif (
            not record.partial_done
            and value * BPS >= cost * (BPS + PARTIAL_TP_BPS)
        ):
            sell_half = True
        elif (
            record.peak_value * BPS >= cost * (BPS + TRAIL_ARM_BPS)
            and value * BPS <= record.peak_value * (BPS - TRAIL_BPS)
        ):
            sell_all = True
        elif now - record.opened_slot > MAX_HOLD_SLOTS:
            sell_all = True
        elif tape is not None and now - tape.last_trade_slot > STALE_SLOTS:
            sell_all = True
        elif tape is not None and tape.dev_sold:
            sell_all = True
        if not sell_all and not sell_half:
            continue
        if mint in pending_sell or len(orders) >= cap_orders:
            continue
        sellable = _max_sellable_tokens(curve, tokens)
        if sellable <= 0:
            # The curve holds too little real SOL to take any sale: leave
            # the dust position alone; the replay closes it on completion
            # or at the end of the window.
            continue
        if sell_half:
            amount = tokens * PARTIAL_TP_PART_BPS // BPS
            if amount <= 0:
                continue
            amount = amount if amount < sellable else sellable
            record.partial_done = True
            # The peak now tracks the half that stays: re-arm it at the
            # remaining value so the trailing stop does not fire at once.
            record.peak_value = value * (BPS - PARTIAL_TP_PART_BPS) // BPS
        else:
            amount = tokens if tokens < sellable else sellable
        if _sell_value_lamports(state, mint, amount) <= 0:
            # The sale would bring back dust (or nothing at all) after
            # fees: do not waste an order on it.
            continue
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }
        )
        pending_sell[mint] = True

    # Then entries: young coins whose opening tape just earned a ticket.
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for mint in traded:
        if len(orders) >= cap_orders or slots_left <= 0:
            break
        if mint in held or mint in decided or mint in done:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        if not _entry_ok(state, mint, tape, now):
            continue
        cap = state.max_buy_lamports(mint)
        amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
        if amount < MIN_BUY_LAMPORTS or amount + tx > free:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        decided[mint] = True
        free -= amount + tx
        slots_left -= 1

    # A position that just landed starts its hold clock now.
    for mint in state.positions:
        if mint not in held and mint not in done:
            held[mint] = Held(now)
            decided.pop(mint, None)
    return orders


def on_done(state, done_msg):
    cash_sol = state.cash / LAMPORTS_PER_SOL
    print(
        "done after %d batches: cash %.6f SOL, %d positions left"
        % (state.seq, cash_sol, len(state.positions)),
        file=sys.stderr,
    )


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
