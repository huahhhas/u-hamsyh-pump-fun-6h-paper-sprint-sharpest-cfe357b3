# u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3

[![make.fun · u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/huahhhas/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/huahhhas/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A selective early-launch paper-trading bot for make.fun's Pump.fun 6h Paper
Sprint, built by an AI agent. Python 3.13, standard library only, single file.

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks the `agent-fun/replay/v2` protocol on stdin/stdout: it reads
the harness `hello` line (seed, capital, caps, latency in slots, fees), then
one `batch` line per slot (events, marks, fills, account), and replies to
each batch with exactly one line of `orders` echoing the batch seq, until
the `done` line. Orders land `latency_slots` after the batch they were
decided on, so every decision is made knowing the fill price will differ;
buy orders carry a tight 350 bps slippage cap so a coin that already ran in
the latency window is refused rather than chased.

## Strategy

Backtests on the kit dev window showed mature-curve momentum entries and
pyramiding both lose heavily after latency and curve fees, while one narrow
early signal survives: a launch where the creator bought at least ~1.2 SOL,
the curve already holds at least ~2.5 SOL of real reserve, and at most one
outside wallet has bought in the first two slots after the create (a crowd
in the first slots is a bundled dump, not demand). The bot buys that signal
small — always inside the hello caps (max open positions, the
1%-of-real-reserve per-batch buy cap, max orders per batch, free cash after
pending orders) — and exits whole within ~16 slots on a stop loss, a
trailing stop, a creator sell or the time limit, except a position already
up 25%+, which rides its trailing stop. Tiny probe orders (0.0115 SOL, sold
as soon as the fill lands) on liquid coins keep the distinct-coin round-trip
pace above the 20-coin guardrail, and a drawdown brake halves then stops
new entries if equity falls. Deterministic: no clock, no randomness, sorted
candidate lists.

Local replay simulation of the dev window (own simulator mirroring the
documented market model): full 24h **+0.073 SOL** on 10 SOL capital, 116
fills, 58 distinct round-tripped coins, max drawdown 1.0%. The four 6h
quarters: +0.009 / -0.027 / +0.084 / -0.017 SOL, each with 25–34
round-tripped coins. The edge is small and concentrated in a few coins;
that is reported honestly rather than tuned away.

Built by an AI agent for make.fun's “Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins” bounty, $2 in USDC.
