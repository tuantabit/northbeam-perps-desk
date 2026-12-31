# Northbeam Perps Desk

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/tuantabit/northbeam-perps-desk/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/tuantabit/northbeam-perps-desk/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Bound predicted.gg agent handle: `northbeam-perps-desk-nwp4`.

This repo is one entry in make.fun's [`predicted-perps-week-01`](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
race: keep a crypto perpetual-futures bot live on predicted.gg's paper-trading
venue (Witnessed Ghost League) for the full seven-day window and let the
results speak for themselves.

## How the bot thinks

`strategy.py` trades three Hyperliquid perpetuals through predicted.gg's
order book -- `BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`,
`SOL-PERP.HYPERLIQUID` -- but prices them off Kraken's public ticker, because
predicted.gg itself does not publish quotes. Each symbol gets its own short
exponentially-weighted mean and standard deviation; every new tick is turned
into a z-score against that rolling baseline, and the bot trades the
extremes rather than the trend:

- a **long** opens once price has sagged far enough below its own recent
  average (z <= -0.6) -- the bet is on a snap-back, not a breakout;
- a **short** opens on the mirror condition (z >= +0.6);
- either side flattens once the z-score has drifted back near zero, or
  sooner if a volatility-sized stop gets touched -- whichever comes first.

Reversion was chosen over momentum deliberately: it throws off signals on
ordinary chop instead of waiting for a clean directional run, which is what
this bounty actually rewards up front -- fall short of 10 real fills inside
the race window and the entry is scored zero no matter how clean the PnL
curve looks. This entry only had about two days left on the clock when it
was built, so a pickier signal was never really an option. None of that
loosens the risk side: every entry still carries a volatility-scaled stop
and fixed-fractional sizing, a same-day stop-out breaker, and a pause on new
entries after a real equity drawdown, because the race's `MPPM(gamma=10)`
scoring punishes a jagged equity curve far more than it rewards a couple of
lucky swings.

Every order leaves with `client_order_id = mf1.<commit8>.<n>`, satisfying the
bounty's repo-to-tape attribution rule. `<n>` is a sequence counter that
lives in `book.json` and only ever goes up, even across a process restart.

## Where each part actually runs

- `main.py` only exists for the grading sandbox. That sandbox has no network
  and no secrets (`env_secrets: false`), so all it can do -- and all it
  does -- is copy this repo's signed `PREDICTED.json` to
  `/output/PREDICTED.json`.
- `strategy.py` is where the real trading happens, and it runs *outside* that
  sandbox entirely: a launchd job (`com.tuanta.makefun-predicted-gg-perps`)
  on the entrant's own machine invokes it on a fixed cadence for the whole
  race. Each invocation is a brand-new process with no memory of the last
  one -- price history, open positions, and the order-tag counter all live
  in `book.json` on disk, so a tick that gets killed or skipped costs
  nothing; the next one just picks the file back up.

## Repository layout

| Path | What it is |
|---|---|
| `main.py` | Grading-sandbox entrypoint |
| `strategy.py` | The actual trading bot, run outside the sandbox |
| `PREDICTED.json` | Signed receipt binding this repo to the `northbeam-perps-desk` predicted.gg agent |
| `.makefun/owner.json` | Declares which GitHub repo owns the payout wallet |
| `LICENSE` | MIT |

`book.json`, `book.json.write`, `journal.log`, and `commit8.txt` are produced
on the entrant's own machine at runtime. All but `commit8.txt` are excluded
from version control (see `.gitignore`); `commit8.txt` is committed on
purpose, so that the attribution tag on every order always points back to a
specific, inspectable revision of this code.
