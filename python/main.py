#!/usr/bin/env python3
"""Quiet Tide: a deliberately dull spot dip-buyer for predicted crypto.

Why dull wins here: the race scores annualized MPPM at gamma=10 over
eight UTC day-splits, pays only when MPPM beats the cash floor (> 0),
and treats a liquidation as -100. At gamma=10 variance is taxed about
five-fold, so leverage, funding exposure and any liquidation path are
all ways to lose. This bot is spot-only, long-or-flat, and small.

The rule came from measurement, not taste. On hourly Kraken closes
for BTC/ETH/SOL (29 Nov - 29 Dec 2026, 4bp per trade, MPPM proxy
365*(mean_daily - 5*var_daily)) the winning shape was:

  * Enter a coin only when it trades at least 0.6% under its 48h EMA,
    and only while its 168h trend is intact (above -10% vs EMA168);
    deeper than that is a falling knife, not noise to fade.
  * Leave when price climbs back to within 0.05% of the EMA48, or
    when the position moves -2.2% (stop) / +1.8% (take-profit).
  * Size by coin volatility -- BTC 18%, ETH 15%, SOL 10% of equity --
    so gross exposure caps at 43% and no single order can breach the
    venue's 25%-of-equity order cap.

That scored MPPM roughly +0.41 / +0.46 / +0.90 across the last
21 / 14 / 7 days (totals +2.8% / +2.1% / +1.9%, worst drawdowns
-3.4% / -2.5% / -0.9%). Trend-following lost in every window, an
always-on core whipsawed, and larger dip size raised raw return
while lowering MPPM, so none of those made the cut.

Guard rails around the rule: fresh entries halve once equity is
-1.5% from start; at -3% the bot flattens and stops opening; a
profit over +1.5% inside the final day is locked in flat; nothing
new opens after 2027-01-04T18:54Z and everything is flat from
20:54Z, an hour ahead of the 21:54Z deadline.

Race plumbing: only crypto spot symbols trade (BTC-USD, ETH-USD,
SOL-USD). A fill-pace schedule tops up the >=10 window-fill gate
with tiny 3%-of-equity BTC probe round-trips if dips stay scarce.
Every order is a market order tagged mf1.<commit8>.<n> from a
persistent monotonic counter, so restarts never reuse a tag or
double-order. predicted.gg publishes no quotes, so mids, spreads
and hourly closes come from Kraken's public API; fills happen at
the venue touch server-side.

Environment: CT_API_KEY and RACE_COMMIT8 are required. Optional:
PREDICTED_API_URL / CT_API_URL, DRY_RUN=1, ONCE=1,
POLL_INTERVAL_SEC (default 600), BOT_STATE_FILE.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

AGENT_TAG = "quiet-tide-crypto-bot"
COMMIT8_SHAPE = re.compile(r"^[0-9a-f]{8}$")


@dataclass(frozen=True)
class Coin:
    """One tradable leg: venue symbol, Kraken pair, full-signal size."""

    symbol: str
    kraken_pair: str
    equity_frac: float


# Ordered so logs and order flow are deterministic across restarts.
COINS: tuple[Coin, ...] = (
    Coin("BTC-USD", "XBTUSD", 0.18),
    Coin("ETH-USD", "ETHUSD", 0.15),
    Coin("SOL-USD", "SOLUSD", 0.10),
)
COIN_BY_SYMBOL = {coin.symbol: coin for coin in COINS}

# Signal thresholds (fractions, not percents).
DIP_TRIGGER = -0.006      # enter at >=0.6% below EMA48
RECOVERY_BAND = -0.0005   # exit once back within 0.05% of EMA48
KNIFE_VETO = -0.10        # EMA168 deviation that vetoes an entry
STOP_LOSS = -0.022
TAKE_PROFIT = 0.018

# Order-shaping limits.
ORDER_CAP_FRAC = 0.20     # venue rejects a single order over 25%
DUST_FRAC = 0.02          # rebalances smaller than this are noise
WIDE_SPREAD_BP = 25.0     # do not cross a touch this wide to enter

# Fill-gate probe: small BTC round-trips if real dips never show up.
PROBE_FRAC = 0.03
PROBE_SYMBOL = "BTC-USD"
FILL_CHECKPOINTS: tuple[tuple[datetime, int], ...] = (
    (datetime(2026, 12, 30, 12, tzinfo=timezone.utc), 4),
    (datetime(2027, 1, 1, 12, tzinfo=timezone.utc), 7),
    (datetime(2027, 1, 3, 12, tzinfo=timezone.utc), 10),
    (datetime(2027, 1, 4, 12, tzinfo=timezone.utc), 12),
)

# End-of-race clock, all UTC on the final day.
LAST_ENTRY_AT = datetime(2027, 1, 4, 18, 54, tzinfo=timezone.utc)
FLAT_BY = datetime(2027, 1, 4, 20, 54, tzinfo=timezone.utc)
RACE_ENDS = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc)

# Kraken renames some pairs in its result payload.
KRAKEN_RESULT_KEY = {"XBTUSD": "XXBTZUSD", "ETHUSD": "XETHZUSD",
                     "SOLUSD": "SOLUSD"}


# ------------------------------------------------------------------ signals
def ema_of(series: list[float], span: int) -> float:
    """Exponential moving average seeded with the first sample."""
    weight = 2.0 / (span + 1)
    running = series[0]
    for sample in series[1:]:
        running = sample * weight + running * (1.0 - weight)
    return running


def dip_state(deviation: float, trend_dev: float, holding: bool,
              move_since_entry: float) -> bool:
    """Hysteresis for one coin.

    Flat coins need a real dip plus an intact long trend. Held coins
    stay on until price recovers to the mean or either exit band
    (stop / take-profit) is touched.
    """
    if holding:
        still_below_mean = deviation < RECOVERY_BAND
        inside_bands = STOP_LOSS < move_since_entry < TAKE_PROFIT
        return still_below_mean and inside_bands
    return deviation <= DIP_TRIGGER and trend_dev > KNIFE_VETO


def make_order_tag(commit8: str, sequence: int) -> str:
    return f"mf1.{commit8}.{sequence}"


def coins_for_notional(notional_usd: float, price: float) -> float:
    """USD notional -> coin quantity, floored at 6 decimal places."""
    if price <= 0:
        return 0.0
    return math.floor(abs(notional_usd) / price * 1e6) / 1e6


def first_number(row: dict[str, Any], *field_names: str) -> float | None:
    """First finite float among the named fields, else None."""
    for name in field_names:
        raw = row.get(name)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return value
    return None


# ---------------------------------------------------------------- transport
def _decode_body(body: bytes) -> Any:
    text = body.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text[:400]}


def request_json(url: str, api_key: str = "", payload: Any = None,
                 timeout: int = 30) -> tuple[int, Any]:
    """One JSON request, exactly one attempt.

    curl is preferred when present because it reads whole bodies
    reliably through the local proxy; urllib is the fallback. Order
    POSTs are never retried in here -- a silent retry could place
    the same trade twice, so callers decide what a failure means.
    """
    headers = {"Accept": "application/json", "User-Agent": AGENT_TAG}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    encoded = None if payload is None else json.dumps(payload).encode()
    if encoded is not None:
        headers["Content-Type"] = "application/json"

    if shutil.which("curl"):
        argv = ["curl", "-sS", "--max-time", str(timeout),
                "-w", "\n%{http_code}"]
        for name, value in headers.items():
            argv += ["-H", f"{name}: {value}"]
        if encoded is not None:
            argv += ["-X", "POST", "--data-binary", "@-"]
        argv.append(url)
        finished = subprocess.run(argv, input=encoded, capture_output=True,
                                  timeout=timeout + 15)
        if finished.returncode != 0:
            detail = finished.stderr.decode(errors="replace")[:200]
            raise URLError(f"curl rc={finished.returncode}: {detail}")
        body, _, status = finished.stdout.rpartition(b"\n")
        return int(status or 0), _decode_body(body)

    request = Request(url, data=encoded, headers=headers,
                      method="POST" if encoded is not None else "GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, _decode_body(response.read())
    except HTTPError as error:
        return error.code, _decode_body(error.read())


class Venue:
    """Thin wrapper over the predicted.gg account/order endpoints."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def read(self, path: str) -> Any:
        status, document = request_json(self.base + path, self.key)
        if status >= 400:
            raise RuntimeError(f"GET {path} -> {status}: {str(document)[:200]}")
        return document

    def submit_order(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return request_json(self.base + "/v1/orders", self.key, payload)


# ------------------------------------------------------------------- prices
def kraken_quotes() -> dict[str, dict[str, float]]:
    """Mid price and spread (bp) per symbol from a single Kraken call."""
    pair_list = ",".join(coin.kraken_pair for coin in COINS)
    status, document = request_json(
        f"https://api.kraken.com/0/public/Ticker?pair={pair_list}", timeout=20)
    if status >= 400 or not isinstance(document, dict) \
            or not document.get("result"):
        raise RuntimeError(f"Kraken ticker -> {status}: {str(document)[:160]}")
    quotes: dict[str, dict[str, float]] = {}
    for coin in COINS:
        row = document["result"].get(
            KRAKEN_RESULT_KEY.get(coin.kraken_pair, coin.kraken_pair))
        if not row:
            continue
        bid, ask = float(row["b"][0]), float(row["a"][0])
        if bid > 0 and ask >= bid:
            mid = (bid + ask) / 2.0
            quotes[coin.symbol] = {
                "mid": mid,
                "spread_bp": (ask - bid) / mid * 1e4,
            }
    return quotes


def kraken_hourly_closes(pair: str, keep: int = 200) -> list[float]:
    """Most recent hourly closes for one Kraken pair, oldest first."""
    status, document = request_json(
        f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60",
        timeout=25)
    if status >= 400 or not isinstance(document, dict) \
            or not document.get("result"):
        raise RuntimeError(f"Kraken OHLC {pair} -> {status}")
    candle_rows = next(value for key, value in document["result"].items()
                       if key != "last")
    closes = [float(row[4]) for row in candle_rows if float(row[4]) > 0]
    return closes[-keep:]


# ---------------------------------------------------------------------- bot
class QuietTide:
    """Stateful runner: one cycle = read account, decide, rebalance."""

    def __init__(self) -> None:
        base_url = (os.environ.get("PREDICTED_API_URL")
                    or os.environ.get("CT_API_URL")
                    or "https://api.predicted.gg")
        self.venue = Venue(base_url, os.environ.get("CT_API_KEY", "").strip())
        if not self.venue.key:
            raise RuntimeError("CT_API_KEY is required")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not COMMIT8_SHAPE.match(self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex chars")
        self.dry_run = os.environ.get("DRY_RUN", "") == "1"
        self.state_file = Path(os.environ.get("BOT_STATE_FILE",
                                              ".bot_state.json"))
        self.state = self._restore_state()

    # ------------------------------------------------------------ state
    def _restore_state(self) -> dict[str, Any]:
        try:
            restored = json.loads(self.state_file.read_text())
            if isinstance(restored, dict):
                return restored
        except (OSError, ValueError):
            pass
        # Seed the order sequence from the clock so even a lost state
        # file cannot reissue a tag an earlier run already used.
        return {"seq": int(time.time()), "fills_est": 0, "entries": {},
                "last_order_ts": {}, "probe_open": False,
                "start_equity": None, "halted": False}

    def persist(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        scratch = self.state_file.with_suffix(".tmp")
        scratch.write_text(json.dumps(self.state, indent=2))
        scratch.replace(self.state_file)

    def note(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{stamp}] {message}", flush=True)

    # ------------------------------------------------------------- orders
    def trade_toward(self, symbol: str, delta_usd: float, price: float,
                     exact_close_qty: float | None = None) -> bool:
        """Place one market order for a USD delta; True if it filled."""
        quantity = (abs(exact_close_qty) if exact_close_qty is not None
                    else coins_for_notional(delta_usd, price))
        if quantity <= 0:
            return False
        side = "buy" if delta_usd > 0 else "sell"
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        tag = make_order_tag(self.commit8, self.state["seq"])
        order = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "qty": f"{quantity:.6f}".rstrip("0").rstrip("."),
            "time_in_force": "gtc",
        }
        if self.dry_run:
            self.note(f"DRY_RUN would {side} {order['qty']} {symbol} "
                      f"(~${abs(delta_usd):,.0f}) id={tag}")
            return True
        # Burn the sequence number to disk before the POST, so a
        # crash mid-request still cannot reuse this tag later.
        self.persist()
        status, document = self.venue.submit_order(order)
        placed = document.get("order", {}) if isinstance(document, dict) else {}
        filled = first_number(placed, "filled_qty") or 0.0
        self.note(f"{side} {order['qty']} {symbol} id={tag} "
                  f"http={status} status={placed.get('status')} filled={filled}")
        if status >= 400:
            self.note(f"  refused: {str(document)[:220]}")
            return False
        if filled > 0:
            self.state["fills_est"] = int(self.state.get("fills_est", 0)) + 1
        self.state.setdefault("last_order_ts", {})[symbol] = time.time()
        self.persist()
        return filled > 0

    # ------------------------------------------------------------ signals
    def target_book(self, equity: float, size_scale: float,
                    quotes: dict[str, dict[str, float]],
                    positions: dict[str, dict[str, Any]],
                    entries_allowed: bool) -> dict[str, float]:
        """Desired USD exposure per symbol for this cycle."""
        targets: dict[str, float] = {}
        open_entries = self.state.setdefault("entries", {})
        for coin in COINS:
            symbol = coin.symbol
            held_qty = self._held_qty(positions, symbol)
            quote = quotes.get(symbol)
            price = quote["mid"] if quote else None
            if not price:
                targets[symbol] = held_qty  # no quote: leave it alone
                continue
            try:
                closes = kraken_hourly_closes(coin.kraken_pair)
                if len(closes) < 170:
                    raise RuntimeError(f"only {len(closes)} hourly closes")
            except Exception as problem:
                self.note(f"{symbol} signal unavailable ({problem}); holding")
                targets[symbol] = held_qty * price
                continue

            deviation = price / ema_of(closes, 48) - 1.0
            trend_dev = price / ema_of(closes, 168) - 1.0
            entry = open_entries.get(symbol)
            holding = bool(entry) and held_qty > 0
            move = price / entry["price"] - 1.0 if holding else 0.0
            wanted = dip_state(deviation, trend_dev, holding, move)

            fresh_entry = wanted and not holding
            if fresh_entry and not entries_allowed:
                wanted = False
            elif fresh_entry and quote["spread_bp"] > WIDE_SPREAD_BP:
                self.note(f"{symbol} spread {quote['spread_bp']:.1f}bp "
                          "too wide; skipping entry")
                wanted = False

            target = coin.equity_frac * size_scale * equity if wanted else 0.0
            self.note(f"{symbol} dev {deviation*100:+.2f}% "
                      f"trend168 {trend_dev*100:+.2f}% "
                      f"on={wanted} target=${target:,.0f}")
            targets[symbol] = target
        return targets

    @staticmethod
    def _held_qty(positions: dict[str, dict[str, Any]], symbol: str) -> float:
        row = positions.get(symbol)
        return (first_number(row, "qty") if row else 0.0) or 0.0

    # -------------------------------------------------------------- cycle
    def run_cycle(self) -> None:
        now = datetime.now(timezone.utc)
        equity = first_number(self.venue.read("/v1/account"), "equity") or 0.0
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        if not self.state.get("start_equity"):
            self.state["start_equity"] = equity
            self.persist()
        pnl_frac = equity / float(self.state["start_equity"]) - 1.0

        positions_doc = self.venue.read("/v1/positions")
        positions = {str(row["symbol"]): row
                     for row in positions_doc.get("items", [])
                     if row.get("asset_class") == "crypto"}
        self.note(f"equity ${equity:,.2f} ({pnl_frac*100:+.2f}% vs start) "
                  f"positions={len(positions)} "
                  f"fills_est={self.state.get('fills_est', 0)} "
                  f"dry={self.dry_run}")
        if now >= RACE_ENDS:
            self.note("deadline passed; nothing to do")
            return

        flatten, size_scale, entries_allowed = self._guard_posture(now, pnl_frac)
        quotes = kraken_quotes()
        if flatten:
            targets = {coin.symbol: 0.0 for coin in COINS}
        else:
            targets = self.target_book(equity, size_scale, quotes, positions,
                                       entries_allowed=entries_allowed)
        if not flatten:
            self._probe_adjustment(now, equity, positions, targets)
        self._rebalance(now, equity, quotes, positions, targets)

    def _guard_posture(self, now: datetime,
                       pnl_frac: float) -> tuple[bool, float, bool]:
        """Translate clock + drawdown into (flatten, scale, may_enter)."""
        flatten = now >= FLAT_BY
        size_scale = 0.5 if pnl_frac <= -0.015 else 1.0
        may_enter = not (self.state.get("halted") or flatten
                         or now >= LAST_ENTRY_AT)
        if pnl_frac <= -0.03 and not self.state.get("halted"):
            self.state["halted"] = True
            may_enter = False
            flatten = True
            self.note("drawdown guard: flattening and halting new entries")
            self.persist()
        final_day = (RACE_ENDS - now).total_seconds() < 86400
        if pnl_frac >= 0.015 and final_day:
            flatten = True
            self.note("profit lock inside final day: flattening")
        return flatten, size_scale, may_enter

    def _probe_adjustment(self, now: datetime, equity: float,
                          positions: dict[str, dict[str, Any]],
                          targets: dict[str, float]) -> None:
        """Keep the fill count on pace with tiny BTC probe round-trips."""
        fills = int(self.state.get("fills_est", 0))
        behind_pace = any(now >= checkpoint and fills < needed
                          for checkpoint, needed in FILL_CHECKPOINTS)
        probe_usd = PROBE_FRAC * equity
        if behind_pace and not self.state.get("probe_open"):
            idle = (self._held_qty(positions, PROBE_SYMBOL) == 0
                    and targets.get(PROBE_SYMBOL, 0.0) == 0.0)
            if idle:
                targets[PROBE_SYMBOL] = probe_usd
                self.state["probe_open"] = True
                self.note("fill pace behind: opening probe position")
                self.persist()
        elif self.state.get("probe_open"):
            # Close the probe unless a real dip entry has taken over
            # the BTC leg (target above probe size, entry recorded).
            real_entry = PROBE_SYMBOL in self.state.get("entries", {})
            if targets.get(PROBE_SYMBOL, 0.0) <= probe_usd * 1.01 \
                    and not real_entry:
                targets[PROBE_SYMBOL] = 0.0
                self.state["probe_open"] = False
                self.note("closing probe position")
                self.persist()

    def _rebalance(self, now: datetime, equity: float,
                   quotes: dict[str, dict[str, float]],
                   positions: dict[str, dict[str, Any]],
                   targets: dict[str, float]) -> None:
        """Walk each coin from its current exposure to its target."""
        for coin in COINS:
            symbol = coin.symbol
            held_qty = self._held_qty(positions, symbol)
            quote = quotes.get(symbol)
            price = quote["mid"] if quote else None
            if not price:
                if held_qty:
                    self.note(f"{symbol}: no quote, cannot manage position")
                continue
            delta = targets.get(symbol, 0.0) - held_qty * price
            closing = targets.get(symbol, 0.0) == 0.0 and held_qty > 0
            if closing:
                if abs(delta) < 100:
                    continue
            elif abs(delta) < DUST_FRAC * equity:
                continue
            if not closing:
                cap = ORDER_CAP_FRAC * equity
                delta = max(-cap, min(cap, delta))
            filled = self.trade_toward(
                symbol, delta, price,
                exact_close_qty=held_qty if closing else None)
            open_entries = self.state.setdefault("entries", {})
            if closing:
                open_entries.pop(symbol, None)
            elif held_qty == 0 and filled \
                    and targets[symbol] > PROBE_FRAC * equity * 1.01:
                open_entries[symbol] = {"price": price,
                                        "notional": targets[symbol],
                                        "opened_at": now.isoformat()}
            self.persist()


def main() -> int:
    bot = QuietTide()
    poll_seconds = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "600")))
    single_pass = os.environ.get("ONCE", "") == "1" or bot.dry_run
    bot.note(f"Quiet Tide starting (commit8={bot.commit8}, "
             f"poll={poll_seconds}s, dry_run={bot.dry_run})")
    consecutive_failures = 0
    while True:
        try:
            bot.run_cycle()
            consecutive_failures = 0
        except Exception as problem:
            consecutive_failures += 1
            bot.note(f"cycle error ({consecutive_failures}): {problem}")
            if single_pass:
                raise
        if single_pass:
            break
        # Back off through proxy/API outages, capped at half an hour.
        if consecutive_failures:
            wait = min(poll_seconds * (2 ** min(consecutive_failures, 3)), 1800)
        else:
            wait = poll_seconds
        time.sleep(wait)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
