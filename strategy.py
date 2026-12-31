#!/usr/bin/env python3
"""Single tick of the Northbeam Perps Desk bot for predicted.gg (make.fun bounty
predicted-perps-week-01). Launched periodically by launchd job
com.tuanta.makefun-predicted-gg-perps; each invocation is a disposable process
that loads everything it needs from book.json on disk and exits, so a crashed
or restarted tick costs nothing.

Market: crypto perpetuals on Hyperliquid (symbol "<BASE>-PERP.HYPERLIQUID"),
routed through predicted.gg's paper book. predicted.gg supplies no quotes of
its own, so price comes from Kraken's public ticker (same venue family the
underlying spot asset trades on; Hyperliquid perps track spot tightly enough
for a short-horizon mean-reversion signal). On first run ever, this script
backfills its own rolling window from Kraken's OHLC history endpoint instead
of waiting several ticks to accumulate samples -- the race window here is
short (about two days left to the submission deadline out of a seven-day
race), so an idle warm-up period is not something this bot can afford.

Signal, deliberately a *mean-reversion* one rather than trend-following:
for each symbol keep an exponentially-weighted mean and an exponentially-
weighted standard deviation of price (span=EWMA_SPAN). Compute a z-score of
the latest tick against that mean/std. Open a long when the z-score drops to
or below -ENTRY_Z (price stretched unusually far below its short-run mean --
betting on snap-back), open a short when it rises to or above +ENTRY_Z. This
fires far more often than a crossover signal because it does not require a
sustained directional move, which matters directly for the bounty's hard
floor: at least 10 fills inside the race window or the whole entry scores
zero regardless of PnL. Close a position once the z-score reverts inside
+-EXIT_Z of flat, or a volatility-scaled stop is touched, whichever comes
first.

Risk discipline carried over from this operator's other predicted.gg entry
(same MPPM(gamma=10) scoring, which marks down a choppy equity path hard):
a stop distance of at least MIN_STOP_FRAC of price or STOP_VOL_MULT times the
measured volatility, fixed-fractional position sizing against that stop
distance (not a flat notional), a same-UTC-day consecutive-stop-out breaker,
and a pause on new entries once equity has drawn down DRAWDOWN_HALT_FRAC
from its running peak for this process's lifetime of book.json.

Every accepted order is tagged client_order_id = "mf1.<commit8>.<n>" per the
bounty's repo-to-tape attribution rule; <commit8> comes from commit8.txt,
which this script never rewrites on its own -- it must always equal a commit
that (a) is already pushed to the public repo and (b) is the code actually
producing that order, updated in lockstep with `git push`, never separately.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOOK_PATH = HERE / "book.json"
JOURNAL_PATH = HERE / "journal.log"
KEY_PATH = Path.home() / ".config/makefun-bounty/predicted-gg-perps/api_key"
COMMIT8_PATH = HERE / "commit8.txt"

# predicted.gg perpetual symbol -> Kraken ticker pair used purely for pricing.
MARKETS = {
    "BTC-PERP.HYPERLIQUID": "XBTUSD",
    "ETH-PERP.HYPERLIQUID": "ETHUSD",
    "SOL-PERP.HYPERLIQUID": "SOLUSD",
}
QTY_STEP = {
    "BTC-PERP.HYPERLIQUID": 0.00001,
    "ETH-PERP.HYPERLIQUID": 0.0001,
    "SOL-PERP.HYPERLIQUID": 0.01,
}

EWMA_SPAN = 20             # ticks; short on purpose, this is a snap-back signal, not a trend one
ENTRY_Z = 0.6              # loosened deliberately from the start: this bot has ~2 days, not 7,
                           # to clear window_fills >= 10, so there is no "day-one" slack to learn
                           # the hard way that a stricter threshold trades too rarely (as happened
                           # on the sibling spot bot for this operator's other predicted.gg entry)
EXIT_Z = 0.15
MIN_STOP_FRAC = 0.03
STOP_VOL_MULT = 2.2
RISK_FRACTION = 0.0006     # fraction of equity risked per trade, divided by stop distance
MAX_NOTIONAL_FRACTION = 0.15
DRAWDOWN_HALT_FRAC = 0.10
MAX_SAME_DAY_STOPOUTS = 6
HISTORY_CAP = 400
MIN_NOTIONAL_USD = 5.0
STARTING_EQUITY_GUESS = 100000.0
HTTP_RETRIES = 4


def _stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log(line: str) -> None:
    full = f"{_stamp()} {line}"
    print(full)
    with JOURNAL_PATH.open("a") as fh:
        fh.write(full + "\n")


def load_book() -> dict:
    if BOOK_PATH.exists():
        book = json.loads(BOOK_PATH.read_text())
    else:
        book = {}
    book.setdefault("prices", {sym: [] for sym in MARKETS})
    book.setdefault("positions", {sym: None for sym in MARKETS})
    book.setdefault("tag_counter", 0)
    book.setdefault("peak_equity", 0.0)
    book.setdefault("cached_equity", STARTING_EQUITY_GUESS)
    book.setdefault("stopout_log", {"utc_day": "", "count": 0})
    for sym in MARKETS:
        book["prices"].setdefault(sym, [])
        book["positions"].setdefault(sym, None)
    return book


def save_book(book: dict) -> None:
    tmp = BOOK_PATH.with_suffix(".write")
    tmp.write_text(json.dumps(book, indent=2, sort_keys=True))
    tmp.replace(BOOK_PATH)


def _fetch_json(url: str) -> dict:
    last_error: Exception | None = None
    for attempt in range(HTTP_RETRIES):
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            if err.code == 429:
                delay = err.headers.get("Retry-After")
                time.sleep(float(delay) if delay else min(2.0 ** attempt, 30.0))
                last_error = err
                continue
            if err.code >= 500 and attempt + 1 < HTTP_RETRIES:
                time.sleep(min(2.0 ** attempt, 30.0))
                last_error = err
                continue
            raise
        except urllib.error.URLError as err:
            if attempt + 1 < HTTP_RETRIES:
                time.sleep(min(2.0 ** attempt, 30.0))
                last_error = err
                continue
            raise
    raise RuntimeError(f"exhausted retries fetching {url}: {last_error}")


def kraken_spot_price(pair: str) -> float:
    payload = _fetch_json(f"https://api.kraken.com/0/public/Ticker?pair={pair}")
    if payload.get("error"):
        raise RuntimeError(f"kraken ticker error for {pair}: {payload['error']}")
    (_, info), = payload["result"].items()
    return float(info["c"][0])


def kraken_backfill(pair: str, bars: int) -> list[float]:
    """Pull recent close prices from Kraken's OHLC endpoint so a brand-new
    book.json starts with real history instead of several empty ticks."""
    payload = _fetch_json(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=5")
    if payload.get("error"):
        return []
    result = payload.get("result", {})
    series = next((v for k, v in result.items() if k != "last"), [])
    closes = [float(row[4]) for row in series]
    return closes[-bars:]


def predicted_request(path: str, method: str = "GET", body: dict | None = None) -> dict:
    token = KEY_PATH.read_text().strip()
    data = None if body is None else json.dumps(body).encode()
    for attempt in range(HTTP_RETRIES):
        request = urllib.request.Request(
            f"https://predicted.gg{path}",
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            detail = err.read().decode(errors="replace")
            if err.code == 429 and attempt + 1 < HTTP_RETRIES:
                delay = err.headers.get("Retry-After")
                log(f"{method} {path}: throttled, backing off")
                time.sleep(float(delay) if delay else min(2.0 ** attempt, 30.0))
                continue
            if err.code == 502 and attempt + 1 < HTTP_RETRIES:
                log(f"{method} {path}: 502, retrying")
                time.sleep(min(2.0 ** attempt, 30.0))
                continue
            if err.code == 500 and attempt == 0:
                log(f"{method} {path}: 500, one retry")
                time.sleep(2.0)
                continue
            raise RuntimeError(f"{method} {path} -> {err.code}: {detail}")
        except urllib.error.URLError as err:
            if attempt + 1 < HTTP_RETRIES:
                time.sleep(min(2.0 ** attempt, 30.0))
                continue
            raise RuntimeError(f"{method} {path} network failure: {err}")
    raise RuntimeError(f"{method} {path}: exhausted retries")


def ewma_mean_std(samples: list[float], span: int) -> tuple[float, float] | None:
    if len(samples) < span:
        return None
    alpha = 2.0 / (span + 1.0)
    mean = samples[0]
    var = 0.0
    for px in samples[1:]:
        delta = px - mean
        mean += alpha * delta
        var = (1 - alpha) * (var + alpha * delta * delta)
    return mean, math.sqrt(max(var, 1e-12))


def utc_day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def stopout_count_today(book: dict) -> int:
    tracker = book["stopout_log"]
    if tracker.get("utc_day") != utc_day():
        tracker["utc_day"] = utc_day()
        tracker["count"] = 0
    return tracker["count"]


def record_stopout(book: dict) -> None:
    tracker = book["stopout_log"]
    if tracker.get("utc_day") != utc_day():
        tracker["utc_day"] = utc_day()
        tracker["count"] = 0
    tracker["count"] += 1


def next_tag(book: dict, commit8: str) -> str:
    tag = f"mf1.{commit8}.{book['tag_counter']}"
    book["tag_counter"] += 1
    return tag


def read_equity(book: dict) -> float:
    try:
        account = predicted_request("/v1/account")
        equity = float(account["equity"])
        book["cached_equity"] = equity
        return equity
    except Exception as err:
        log(f"account lookup failed, using cached equity: {err}")
        return book["cached_equity"]


def round_qty(symbol: str, raw_qty: float) -> float:
    step = QTY_STEP[symbol]
    steps = max(1, math.floor(raw_qty / step))
    return round(steps * step, 8)


def place(symbol: str, side: str, qty: float, tag: str) -> dict:
    return predicted_request(
        "/v1/orders",
        "POST",
        {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": f"{qty:.8f}",
            "type": "market",
            "time_in_force": "gtc",
        },
    )


def size_order(equity: float, price: float, stop_distance: float) -> float:
    stop_frac = stop_distance / price
    if stop_frac <= 0:
        return 0.0
    notional = (equity * RISK_FRACTION) / stop_frac
    return min(notional, equity * MAX_NOTIONAL_FRACTION)


def open_position(book: dict, symbol: str, direction: str, price: float, stop_distance: float,
                   equity: float, commit8: str) -> None:
    notional = size_order(equity, price, stop_distance)
    if notional < MIN_NOTIONAL_USD:
        log(f"{symbol}: entry skipped, sized notional ${notional:.2f} below floor")
        return
    raw_qty = notional / price
    qty = round_qty(symbol, raw_qty)
    if qty <= 0:
        log(f"{symbol}: entry skipped, rounded qty is zero")
        return
    side = "buy" if direction == "long" else "sell"
    tag = next_tag(book, commit8)
    try:
        ack = place(symbol, side, qty, tag)
    except Exception as err:
        log(f"{symbol}: {direction} entry rejected: {err}")
        return
    stop_price = price - stop_distance if direction == "long" else price + stop_distance
    book["positions"][symbol] = {
        "direction": direction,
        "qty": qty,
        "entry_price": price,
        "stop_price": stop_price,
        "tag": tag,
    }
    order_id = ack.get("order", {}).get("id", "?")
    log(f"{symbol}: opened {direction} qty={qty} notional=${notional:.0f} @ {price:.4f} "
        f"stop={stop_price:.4f} tag={tag} order_id={order_id}")


def close_position(book: dict, symbol: str, position: dict, commit8: str, reason: str) -> None:
    side = "sell" if position["direction"] == "long" else "buy"
    tag = next_tag(book, commit8)
    try:
        ack = place(symbol, side, position["qty"], tag)
    except Exception as err:
        log(f"{symbol}: close rejected ({reason}): {err}")
        return
    book["positions"][symbol] = None
    order_id = ack.get("order", {}).get("id", "?")
    log(f"{symbol}: closed {position['direction']} qty={position['qty']} reason={reason} "
        f"tag={tag} order_id={order_id}")
    if reason == "stop":
        record_stopout(book)


def evaluate(book: dict, symbol: str, pair: str, commit8: str, equity: float, drawdown_locked: bool) -> None:
    try:
        price = kraken_spot_price(pair)
    except Exception as err:
        log(f"{symbol}: price feed unavailable: {err}")
        return

    history = book["prices"][symbol]
    if not history:
        backfilled = kraken_backfill(pair, HISTORY_CAP)
        if backfilled:
            history.extend(backfilled)
            log(f"{symbol}: seeded {len(backfilled)} historical closes from Kraken OHLC")
    history.append(price)
    del history[:-HISTORY_CAP]

    stats = ewma_mean_std(history, EWMA_SPAN)
    position = book["positions"][symbol]
    if stats is None:
        log(f"{symbol}: price={price:.4f} accumulating history ({len(history)}/{EWMA_SPAN})")
        return

    mean, std = stats
    z = 0.0 if std <= 1e-9 else (price - mean) / std
    stop_distance = max(price * MIN_STOP_FRAC, STOP_VOL_MULT * std)
    locked_out = drawdown_locked or stopout_count_today(book) >= MAX_SAME_DAY_STOPOUTS

    log(f"{symbol}: price={price:.4f} mean={mean:.4f} std={std:.5f} z={z:+.2f} "
        f"position={position} locked_out={locked_out} equity=${equity:.2f}")

    if position is not None:
        hit_stop = (
            price <= position["stop_price"] if position["direction"] == "long"
            else price >= position["stop_price"]
        )
        reverted = abs(z) <= EXIT_Z
        if hit_stop:
            close_position(book, symbol, position, commit8, reason="stop")
        elif reverted:
            close_position(book, symbol, position, commit8, reason="reverted")
        return

    if locked_out:
        return
    if z <= -ENTRY_Z:
        open_position(book, symbol, "long", price, stop_distance, equity, commit8)
    elif z >= ENTRY_Z:
        open_position(book, symbol, "short", price, stop_distance, equity, commit8)


def main() -> None:
    if not COMMIT8_PATH.exists():
        log("ERROR: commit8.txt missing -- write the 8-char hash of the commit actually "
            "submitted to make.fun (git rev-parse --short=8 HEAD AFTER git push), not just HEAD.")
        return
    commit8 = COMMIT8_PATH.read_text().strip()
    book = load_book()

    equity = read_equity(book)
    peak = max(book.get("peak_equity", 0.0), equity)
    book["peak_equity"] = peak
    drawdown = 0.0 if peak <= 0 else (peak - equity) / peak
    drawdown_locked = drawdown >= DRAWDOWN_HALT_FRAC
    if drawdown_locked:
        log(f"drawdown halt engaged: equity=${equity:.2f} peak=${peak:.2f} drawdown={drawdown:.1%}")

    for symbol, pair in MARKETS.items():
        evaluate(book, symbol, pair, commit8, equity, drawdown_locked)

    save_book(book)


if __name__ == "__main__":
    main()
