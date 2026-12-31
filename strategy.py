#!/usr/bin/env python3
"""One heartbeat of the northbeam-perps-desk agent for predicted.gg bounty
`predicted-perps-week-01`.

This file has no daemon loop in it on purpose. A launchd job
(`com.tuanta.makefun-predicted-gg-perps`) wakes a fresh Python process every
~30 minutes, that process runs `main()` exactly once and exits, and every bit
of memory it needs to behave correctly lives in a small JSON state file next
to this script, not in the process. That means a kill -9 mid-tick, a laptop
sleep, a crash -- none of it corrupts anything worse than losing one sample.

Instrument: three Hyperliquid perpetuals, bought and sold through
predicted.gg's paper book: "BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID",
"SOL-PERP.HYPERLIQUID". predicted.gg itself hands back no live quotes, so
every price point in this file comes from Kraken's public spot ticker
instead (close enough to the Hyperliquid mark for a signal this
short-horizon). The very first tick for a symbol has no history to lean on,
so rather than sit idle for dozens of ticks building one up, it goes
straight to Kraken's OHLC endpoint and backfills a working window in one
shot -- with roughly two days left on a seven-day race clock there is no
spare time for a slow warm-up.

The trading idea itself is snap-back, not momentum: track a short
exponentially weighted mean and spread of recent prices per symbol, turn the
newest price into a z-score against that baseline, and bet that extremes
revert. A long opens once price has sagged far enough under its own recent
average; a short opens on the mirror-image spike upward. Either side closes
once the z-score has drifted back near zero, or sooner if a volatility-sized
stop is touched. Keeping the entry threshold loose is deliberate: the
bounty's scoring floor requires at least ten real fills inside the race
window before PnL even matters, and a pickier signal that only fires a
handful of times risks scoring an outright zero.

Risk controls layered on top of the signal: fixed-fractional sizing (risk a
sliver of equity per entry, scaled by how far away the stop sits), a
same-UTC-day circuit breaker after a run of stop-outs, and a pause on new
entries once the equity curve has given back a meaningful slice of its peak.
`MPPM(gamma=10)` -- the scoring function behind this race -- punishes a
jagged equity curve far harder than it rewards a couple of lucky wins, so
all three of those guards stay on even though they cost some fills.

Every order this file sends is stamped `client_order_id =
"mf1.<commit8>.<n>"`, where `<commit8>` is read verbatim out of
`commit8.txt` (this script never writes that file -- updating it is tied to
`git push`, a separate step owned by the person shipping the code) and `<n>`
comes from a counter this script owns and never resets.
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parent
STATE_FILE = ROOT_DIR / "book.json"
LEDGER_FILE = ROOT_DIR / "journal.log"
REVISION_FILE = ROOT_DIR / "commit8.txt"
SECRET_FILE = Path.home() / ".config/makefun-bounty/predicted-gg-perps/api_key"

# predicted.gg perp symbol -> Kraken ticker/OHLC pair code used only for pricing.
SYMBOL_FEEDS = {
    "BTC-PERP.HYPERLIQUID": "XBTUSD",
    "ETH-PERP.HYPERLIQUID": "ETHUSD",
    "SOL-PERP.HYPERLIQUID": "SOLUSD",
}
LOT_STEP = {
    "BTC-PERP.HYPERLIQUID": 0.00001,
    "ETH-PERP.HYPERLIQUID": 0.0001,
    "SOL-PERP.HYPERLIQUID": 0.01,
}

SIGNAL_SPAN = 20               # samples; short span = reversion signal, not a trend filter
OPEN_Z = 0.6                   # kept loose: ~2 days left to clear 10 fills, no room to learn slow
FLATTEN_Z = 0.15
STOP_FLOOR_PCT = 0.03
STOP_VOL_MULTIPLE = 2.2
RISK_PER_TRADE = 0.0006        # equity fraction risked per entry, divided by the stop distance
NOTIONAL_CAP_PCT = 0.15        # hard ceiling, well under predicted.gg's own 25%-of-equity cap
DAILY_DRAWDOWN_LIMIT = 0.10
DAILY_STOPOUT_LIMIT = 6
MAX_HISTORY_SAMPLES = 400
MIN_ORDER_NOTIONAL = 5.0
FALLBACK_EQUITY = 100000.0
MAX_HTTP_ATTEMPTS = 4


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def note(message: str) -> None:
    """Write one ledger line, mirrored to stdout for launchd's own log capture."""
    stamped = f"{now_iso()} {message}"
    print(stamped)
    with LEDGER_FILE.open("a") as handle:
        handle.write(stamped + "\n")


class Backoff:
    """Shared exponential-backoff policy for both HTTP integrations below."""

    def __init__(self, attempts: int = MAX_HTTP_ATTEMPTS) -> None:
        self.attempts = attempts

    def wait(self, attempt_index: int, retry_after: Optional[str] = None) -> None:
        if retry_after:
            try:
                time.sleep(float(retry_after))
                return
            except ValueError:
                pass
        time.sleep(min(2.0 ** attempt_index, 30.0))


class HttpGateway:
    """Minimal wrapper around urllib that retries 429/5xx and gives up fast on
    everything else. Used for both the Kraken feed and the predicted.gg API so
    the retry behaviour cannot drift between the two."""

    def __init__(self, backoff: Optional[Backoff] = None) -> None:
        self.backoff = backoff or Backoff()

    def call(self, url: str, method: str = "GET", headers: Optional[dict] = None,
              payload: Optional[dict] = None, label: Optional[str] = None) -> dict:
        body = None if payload is None else json.dumps(payload).encode()
        failure: Optional[Exception] = None
        tag = label or url
        for attempt in range(self.backoff.attempts):
            request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    return json.loads(response.read().decode())
            except urllib.error.HTTPError as err:
                failure = err
                if err.code == 429 and attempt + 1 < self.backoff.attempts:
                    note(f"{tag}: rate-limited, backing off")
                    self.backoff.wait(attempt, err.headers.get("Retry-After"))
                    continue
                if err.code >= 500 and attempt + 1 < self.backoff.attempts:
                    note(f"{tag}: server error {err.code}, retrying")
                    self.backoff.wait(attempt)
                    continue
                detail = err.read().decode(errors="replace")
                raise RuntimeError(f"{tag} -> HTTP {err.code}: {detail}") from err
            except urllib.error.URLError as err:
                failure = err
                if attempt + 1 < self.backoff.attempts:
                    self.backoff.wait(attempt)
                    continue
                raise RuntimeError(f"{tag}: network failure: {err}") from err
        raise RuntimeError(f"{tag}: exhausted retries: {failure}")


class KrakenFeed:
    """Read-only spot pricing, standing in for predicted.gg's missing quotes."""

    def __init__(self, gateway: HttpGateway) -> None:
        self.gateway = gateway

    def last_price(self, pair: str) -> float:
        reply = self.gateway.call(f"https://api.kraken.com/0/public/Ticker?pair={pair}",
                                   label=f"kraken ticker {pair}")
        if reply.get("error"):
            raise RuntimeError(f"kraken ticker error for {pair}: {reply['error']}")
        (_sym, info), = reply["result"].items()
        return float(info["c"][0])

    def recent_closes(self, pair: str, limit: int) -> list[float]:
        reply = self.gateway.call(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=5",
                                   label=f"kraken ohlc {pair}")
        if reply.get("error"):
            return []
        series = next((rows for key, rows in reply.get("result", {}).items() if key != "last"), [])
        closes = [float(candle[4]) for candle in series]
        return closes[-limit:]


class PredictedClient:
    """Thin client for the two predicted.gg endpoints this bot needs."""

    def __init__(self, gateway: HttpGateway, secret_path: Path) -> None:
        self.gateway = gateway
        self.secret_path = secret_path

    def _headers(self) -> dict:
        token = self.secret_path.read_text().strip()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def account_equity(self) -> float:
        reply = self.gateway.call("https://predicted.gg/v1/account", headers=self._headers(),
                                   label="GET /v1/account")
        return float(reply["equity"])

    def submit_order(self, symbol: str, side: str, qty: float, client_order_id: str) -> dict:
        order = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": f"{qty:.8f}",
            "type": "market",
            "time_in_force": "gtc",
        }
        return self.gateway.call("https://predicted.gg/v1/orders", method="POST",
                                  headers=self._headers(), payload=order,
                                  label=f"POST /v1/orders {symbol}")


@dataclass
class ZScoreModel:
    """Exponentially weighted mean/stddev of a price series, reduced to a
    single-pass fold instead of a running object, since the full history is
    what actually gets persisted."""

    span: int

    def fit(self, samples: list[float]) -> Optional[tuple[float, float]]:
        if len(samples) < self.span:
            return None
        decay = 2.0 / (self.span + 1.0)
        running_mean = samples[0]
        running_var = 0.0
        for price in samples[1:]:
            gap = price - running_mean
            running_mean += decay * gap
            running_var = (1.0 - decay) * (running_var + decay * gap * gap)
        return running_mean, math.sqrt(max(running_var, 1e-12))

    def score(self, price: float, mean: float, stdev: float) -> float:
        if stdev <= 1e-9:
            return 0.0
        return (price - mean) / stdev


@dataclass
class DeskState:
    """Everything that must survive between one-shot invocations, held as a
    plain dict under the hood but exposed through small helper methods so
    main() doesn't poke at raw JSON keys."""

    raw: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "DeskState":
        raw = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        raw.setdefault("history", {sym: [] for sym in SYMBOL_FEEDS})
        raw.setdefault("open_positions", {sym: None for sym in SYMBOL_FEEDS})
        raw.setdefault("order_sequence", 0)
        raw.setdefault("peak_equity", 0.0)
        raw.setdefault("last_known_equity", FALLBACK_EQUITY)
        raw.setdefault("stopout_tracker", {"day": "", "hits": 0})
        for sym in SYMBOL_FEEDS:
            raw["history"].setdefault(sym, [])
            raw["open_positions"].setdefault(sym, None)
        return cls(raw)

    def persist(self) -> None:
        scratch = STATE_FILE.with_suffix(".write")
        scratch.write_text(json.dumps(self.raw, indent=2, sort_keys=True))
        scratch.replace(STATE_FILE)

    def history_for(self, symbol: str) -> list[float]:
        return self.raw["history"][symbol]

    def position_for(self, symbol: str) -> Optional[dict]:
        return self.raw["open_positions"][symbol]

    def set_position(self, symbol: str, position: Optional[dict]) -> None:
        self.raw["open_positions"][symbol] = position

    def next_order_id(self, commit8: str) -> str:
        n = self.raw["order_sequence"]
        self.raw["order_sequence"] = n + 1
        return f"mf1.{commit8}.{n}"

    def stopouts_today(self) -> int:
        tracker = self.raw["stopout_tracker"]
        if tracker.get("day") != today_key():
            if tracker.get("day"):
                note(f"stop-out counter rolled over from {tracker['day']} "
                     f"({tracker.get('hits', 0)} stop-outs) to {today_key()}")
            tracker["day"] = today_key()
            tracker["hits"] = 0
        return tracker["hits"]

    def record_stopout(self) -> None:
        self.stopouts_today()  # rolls the day marker if needed
        self.raw["stopout_tracker"]["hits"] += 1

    def roll_equity(self, equity: float) -> float:
        self.raw["last_known_equity"] = equity
        peak = max(self.raw.get("peak_equity", 0.0), equity)
        self.raw["peak_equity"] = peak
        return peak


def lot_round(symbol: str, raw_qty: float) -> float:
    step = LOT_STEP[symbol]
    whole_steps = max(1, math.floor(raw_qty / step))
    return round(whole_steps * step, 8)


def size_entry(equity: float, price: float, stop_gap: float) -> float:
    stop_pct = stop_gap / price
    if stop_pct <= 0:
        return 0.0
    target_notional = (equity * RISK_PER_TRADE) / stop_pct
    return min(target_notional, equity * NOTIONAL_CAP_PCT)


class Desk:
    """Owns one evaluate-and-act pass per symbol per tick."""

    def __init__(self, state: DeskState, broker: PredictedClient, feed: KrakenFeed,
                 model: ZScoreModel, commit8: str) -> None:
        self.state = state
        self.broker = broker
        self.feed = feed
        self.model = model
        self.commit8 = commit8

    def _enter(self, symbol: str, direction: str, price: float, stop_gap: float, equity: float) -> None:
        notional = size_entry(equity, price, stop_gap)
        if notional < MIN_ORDER_NOTIONAL:
            note(f"{symbol}: skip entry, notional ${notional:.2f} under floor")
            return
        qty = lot_round(symbol, notional / price)
        if qty <= 0:
            note(f"{symbol}: skip entry, lot-rounded qty is zero")
            return
        side = "buy" if direction == "long" else "sell"
        order_id = self.state.next_order_id(self.commit8)
        try:
            ack = self.broker.submit_order(symbol, side, qty, order_id)
        except Exception as err:
            note(f"{symbol}: {direction} entry rejected: {err}")
            return
        stop_price = price - stop_gap if direction == "long" else price + stop_gap
        self.state.set_position(symbol, {
            "direction": direction,
            "qty": qty,
            "entry_price": price,
            "stop_price": stop_price,
            "tag": order_id,
        })
        exchange_id = ack.get("order", {}).get("id", "?")
        note(f"{symbol}: entered {direction} qty={qty} notional=${notional:.0f} px={price:.4f} "
             f"stop={stop_price:.4f} tag={order_id} exchange_id={exchange_id}")

    def _exit(self, symbol: str, position: dict, reason: str) -> None:
        side = "sell" if position["direction"] == "long" else "buy"
        order_id = self.state.next_order_id(self.commit8)
        try:
            ack = self.broker.submit_order(symbol, side, position["qty"], order_id)
        except Exception as err:
            note(f"{symbol}: exit rejected ({reason}): {err}")
            return
        self.state.set_position(symbol, None)
        exchange_id = ack.get("order", {}).get("id", "?")
        note(f"{symbol}: exited {position['direction']} qty={position['qty']} reason={reason} "
             f"tag={order_id} exchange_id={exchange_id}")
        if reason == "stop_loss":
            self.state.record_stopout()

    def run_symbol(self, symbol: str, pair: str, equity: float, halted: bool) -> None:
        try:
            price = self.feed.last_price(pair)
        except Exception as err:
            note(f"{symbol}: feed unavailable this tick: {err}")
            return

        history = self.state.history_for(symbol)
        if not history:
            seed = self.feed.recent_closes(pair, MAX_HISTORY_SAMPLES)
            if seed:
                history.extend(seed)
                note(f"{symbol}: backfilled {len(seed)} closes from Kraken OHLC, skipping warm-up")
        history.append(price)
        del history[:-MAX_HISTORY_SAMPLES]

        fit = self.model.fit(history)
        position = self.state.position_for(symbol)
        if fit is None:
            note(f"{symbol}: px={price:.4f} warming up ({len(history)}/{self.model.span})")
            return

        mean, stdev = fit
        z = self.model.score(price, mean, stdev)
        stop_gap = max(price * STOP_FLOOR_PCT, STOP_VOL_MULTIPLE * stdev)
        locked = halted or self.state.stopouts_today() >= DAILY_STOPOUT_LIMIT

        note(f"{symbol}: px={price:.4f} mean={mean:.4f} sd={stdev:.5f} z={z:+.2f} "
             f"position={position} locked={locked} equity=${equity:.2f}")

        if position is not None:
            stopped = (price <= position["stop_price"] if position["direction"] == "long"
                       else price >= position["stop_price"])
            flat = abs(z) <= FLATTEN_Z
            if stopped:
                self._exit(symbol, position, "stop_loss")
            elif flat:
                self._exit(symbol, position, "z_reverted")
            return

        if locked:
            return
        if z <= -OPEN_Z:
            self._enter(symbol, "long", price, stop_gap, equity)
        elif z >= OPEN_Z:
            self._enter(symbol, "short", price, stop_gap, equity)


def resolve_equity(broker: PredictedClient, state: DeskState) -> float:
    try:
        equity = broker.account_equity()
        state.raw["last_known_equity"] = equity
        return equity
    except Exception as err:
        note(f"account lookup failed, falling back to last known equity: {err}")
        return state.raw["last_known_equity"]


def main() -> None:
    if not REVISION_FILE.exists():
        note("ERROR: commit8.txt is missing -- it must hold the 8-char short hash of the "
             "commit that was actually pushed and is producing this order flow.")
        return
    commit8 = REVISION_FILE.read_text().strip()

    state = DeskState.load()
    gateway = HttpGateway()
    broker = PredictedClient(gateway, SECRET_FILE)
    feed = KrakenFeed(gateway)
    model = ZScoreModel(SIGNAL_SPAN)

    equity = resolve_equity(broker, state)
    peak = state.roll_equity(equity)
    drawdown = 0.0 if peak <= 0 else (peak - equity) / peak
    halted = drawdown >= DAILY_DRAWDOWN_LIMIT
    if halted:
        note(f"drawdown guard engaged: equity=${equity:.2f} peak=${peak:.2f} drawdown={drawdown:.1%}")

    desk = Desk(state, broker, feed, model, commit8)
    for symbol, pair in SYMBOL_FEEDS.items():
        desk.run_symbol(symbol, pair, equity, halted)

    state.persist()


if __name__ == "__main__":
    main()
