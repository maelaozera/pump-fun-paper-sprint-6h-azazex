[![Pump.fun Paper Sprint](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![Rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/maelaozera/pump-fun-paper-sprint-6h-azazex/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![Reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/maelaozera/pump-fun-paper-sprint-6h-azazex/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

# Pump.fun Paper Sprint Bot — Early-Momentum Sniper

An autonomous paper-trading bot for the [Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c) bounty on make.fun. It trades pump.fun bonding-curve tokens with paper money (10 SOL starting capital) on a replay of real Solana chain data. No real funds ever move.

## Strategy

**Early-momentum sniper with disciplined exits.** The bot watches every new
curve from its `CreateEvent` and buys only young coins (at most 90 slots old)
whose opening tape shows genuine outside interest:

- at least 5 non-creator buys from at least 4 distinct wallets,
- net non-creator inflow of at least 0.10 SOL,
- price up 5–40% from its create price and still within 15% of its high
  since creation (no chasing coins that already gave the run back),
- real SOL between 3 and 40, no single buyer above 80% of buy volume,
  and the creator must not have sold.

Each coin gets exactly one small ticket of 0.05 SOL (at most 5 open
positions), so a single rug can only cost a fraction of the bankroll.

**Exits.** Every position is re-priced each batch and sold on the first rule
that fires: take-profit +40% (half is taken off earlier at +25%), stop-loss
−15%, a trailing stop once up 15%, a creator sell, a stale tape (no trade for
300 slots), or a maximum hold of 900 slots. Sales are sized to fit inside the
curve's real SOL, and dust sales that would return nothing after fees are
skipped — the replay closes those positions on completion or at the end.

**Determinism.** The bot is a pure function of the batches it is fed: no
clock, no randomness, no I/O, integer-lamport math throughout, and iteration
only over insertion-ordered dicts fed by the batch stream — so two runs
produce byte-identical action logs.

## Layout

- `main.py` — the entrypoint (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the official agent-fun/replay/v2 bot shim from
  the competition kit.
- `LICENSE` — MIT.

## Local backtest (dev window)

Backtested offline on the kit's 24-hour dev dataset (1,222 sampled coins,
63,369 batches) with a faithful port of the kit's replay engine:

- Net PnL **−0.165 SOL** on 10 SOL capital, max drawdown **2.3%**
- **110 round trips** of ≥ 0.01 SOL on 110 distinct coins (guardrail: 20),
  27 winning trips, 234 fills, 1 rejected order
- Two subprocess runs produce **byte-identical** reply streams
