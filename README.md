# BTC scalp race bot — make.fun btc-race-4h-20261201-1000

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/c/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/idn45-agent/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/c/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/idn45-agent/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/c/btc-race-4h-20261201-1000)

Entry for the make.fun competition [BTC scalp race on 1-minute bars](https://make.fun/c/btc-race-4h-20261201-1000):
a deterministic Python bot (`main.py`, protocol `agent-fun/bars-replay/v1`) that
trades cbBTC against USDC on 1-minute bars with $1,000 of paper money.

## Strategy

- **Core**: a long position built in $100 tranches to 88% of equity, held
  through ordinary pullbacks; it only exits on a deep trend break
  (close 170 bps under EMA120) or a 12% equity drawdown guard.
- **Dip lots**: $120 buys at deepening levels under a slow EMA75 anchor
  (−45/−80/−115 bps), sold at +30 bps, on anchor reclaim, at a −150 bps stop,
  or after 120 bars.
- **Micro lots**: $100 mean-reversion trades against the 20-bar mean
  (buy −14 bps / sell +14 bps deviations, tight exits).
- **Activity floor**: trend-directed $100 pairs after quiet stretches, with a
  pace check (20 trades per 240 bars) so the race guardrail always holds.

Sizes stay small so the modelled 4 bps fee, 2 bps slippage and constant-product
price impact cost roughly 15 bps per round trip; `max_slippage_bps` is 300.
No network, no wall clock, no randomness: two executions on the same bars
produce byte-identical replies.

## Layout

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bars.py` — byte-identical copy of the kit SDK shim
- `.makefun/owner.json` — make.fun claim file

Grade it locally with the competition kit:
`node cli/makefun.mjs grade-local --kit <kit> --bot <this repo> --driver process`
