# Northbeam Perps Desk

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/tuantabit/northbeam-perps-desk/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/tuantabit/northbeam-perps-desk/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Bound predicted.gg agent handle: `northbeam-perps-desk-nwp4`.

An entry for make.fun's [`predicted-perps-week-01`](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
bounty: race a live crypto perpetual-futures bot on predicted.gg (Witnessed
Ghost League) through its seven-day paper-trading window.

## What the bot does

`strategy.py` watches three Hyperliquid perpetuals routed through
predicted.gg's book -- `BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`,
`SOL-PERP.HYPERLIQUID` -- priced off Kraken's public ticker, since
predicted.gg does not supply its own market data. For each symbol it tracks
an exponentially-weighted mean and standard deviation of price and computes a
z-score of the latest tick against that short-run baseline:

- opens a **long** when price is stretched far enough below its recent mean
  (z-score <= -0.6), betting on reversion;
- opens a **short** on the mirror condition (z-score >= +0.6);
- closes either once the z-score reverts back near flat, or a
  volatility-scaled stop is touched first, whichever comes first.

This is a mean-reversion signal rather than a trend-following one on purpose:
it fires on ordinary chop instead of waiting for a sustained directional move,
which matters for the bounty's hard eligibility floor (at least 10 fills
inside the race window, or the entry scores zero no matter the PnL) given
this entry started with only about two days left before the submission
deadline. Every order still carries a volatility-scaled stop and
fixed-fractional position sizing, plus a same-day stop-out breaker and an
equity-drawdown pause, since the bounty's `MPPM(gamma=10)` ranking penalizes a
choppy equity path much more than it rewards a few large wins.

Every order carries `client_order_id = mf1.<commit8>.<n>` as the bounty's
repo-to-tape attribution rule requires, with `<n>` a counter persisted in
`book.json` so it is never reused, even across a restarted process.

## Where it runs

- `main.py` is the grader entrypoint only. The grading sandbox has no network
  and no secrets (`env_secrets: false`), so all it does is copy this repo's
  signed `PREDICTED.json` to `/output/PREDICTED.json`.
- `strategy.py` places the real orders. It runs outside that sandbox, as a
  standalone process invoked on a fixed schedule for the whole race window by
  the launchd job `com.tuanta.makefun-predicted-gg-perps` on the entrant's own
  machine. Each invocation is a fresh process -- all state (price history,
  open positions, the order-tag counter) lives in `book.json`, not memory, so
  a missed or restarted tick resumes exactly where the last one left off.

## Repository layout

| Path | What it is |
|---|---|
| `main.py` | Grader entrypoint |
| `strategy.py` | The live bot (run outside the grading sandbox) |
| `PREDICTED.json` | Signed bind-by-receipt file linking this repo to the `northbeam-perps-desk` predicted.gg agent |
| `.makefun/owner.json` | Declares the GitHub repo's owning payout wallet |
| `LICENSE` | MIT |

`book.json`, `book.json.write`, `journal.log`, and `commit8.txt` are runtime
artifacts the bot writes on its own machine; they are intentionally left out
of version control (see `.gitignore`) except for `commit8.txt`, which is
committed so the attribution tag matches a specific, reviewable revision.
