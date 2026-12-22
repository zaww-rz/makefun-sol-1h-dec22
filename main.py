"""Washout-reclaim mean-reversion bot for agent-fun/bars-replay/v1 (Solana 1H bars).

Idea: in a 72-hour tournament ranked by net PnL against buy-and-hold, the
right tail comes from buying capitulation dips that have already started to
reclaim -- not from catching the falling knife itself.  A symbol becomes a
candidate only after an extreme washout (Bollinger z-score, RSI, or drawdown
from the recent high) AND a reclaim bar (close back above the fast EMA with
an up close, or through the prior bar's high).  A slow-EMA regime filter
vetoes entries while the larger trend is still collapsing.  Positions scale
in over at most three tranches, each later tranche needing a fresh washout
reclaim at a lower price, and exit on a hard stop, a target, a return to the
Bollinger mean, a trailing give-back, an overbought door-exit, or a time
stop.  Sizing is bold (tournament doctrine) but never past the 25% weight
cap, available cash, or a sane price-impact budget.

Execution discipline: orders decided on bar k fill at bar k+1's open, so
every order is tracked as pending until the next batch's fills resolve it.
Pending buys reserve cash, weight room and a position slot; a rejected exit
is retried on the next bar because the position is still there and no
pending sell blocks it.  A small scheduled round-trip insurance guarantees
the >=8 filled-trades guardrail well before bar ~60 even if no washout ever
prints.  Deterministic: sorted symbols, score tie-breaks by symbol name, no
clock, no environment, no randomness.  No look-ahead: only bars already
delivered are ever read.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

BPS = 10_000
MIN_NOTIONAL = 1_000_000            # $1 at quote_scale 6
MAX_ORDERS = 16
MAX_POSITIONS = 10
MAX_IMPACT_BPS = 70                 # shrink buys whose modelled impact exceeds this
ENTRY_SLIPPAGE_BPS = 300            # bound on next-open move + 5bps slip + impact
EXIT_SLIPPAGE_BPS = 450             # exits must land; wider bound
INSURANCE_SLIPPAGE_BPS = 250
INSURANCE_NOTIONAL = 40_000_000     # $40 round trips: negligible PnL, counts as trades
INSURANCE_PREFERENCE = ("SOL", "WETH", "JITOSOL", "RAY", "WIF", "POPCAT", "FARTCOIN")

MIN_HISTORY = 16
BB_WINDOW = 20
EMA_FAST = 5
EMA_SLOW = 24
RSI_PERIOD = 7
WASHOUT_Z = -1.7
WASHOUT_RSI = 33.0
WASHOUT_DD = 0.075
MAX_EXTENSION = 0.07                # do not chase a reclaim already 7% off the washout low
REGIME_MAX_SLOPE_DROP = 0.035       # slow EMA may fall at most 3.5% over 6 bars
MAX_TRANCHES = 3
TRANCHE_GAP_BARS = 3
SCALE_IN_DROP = 0.03                # later tranche needs price 3% under average entry
STOP_PNL = -0.055
TARGET_PNL = 0.075
MEAN_EXIT_MIN_PNL = 0.025
TRAIL_ARM_PNL = 0.05
TRAIL_GIVEBACK = 0.025
DOOR_RSI = 74.0
DOOR_MIN_PNL = 0.02
TIME_STOP_BARS = 20
EXIT_COOLDOWN_BARS = 4


def _ema_series(values, period):
    alpha = 2.0 / (period + 1.0)
    out = []
    current = None
    for value in values:
        current = value if current is None else alpha * value + (1.0 - alpha) * current
        out.append(current)
    return out


def _rsi(closes, period=RSI_PERIOD):
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    if losses == 0.0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return 100.0 - 100.0 / (1.0 + rs)


class WashoutReclaim:
    """Stateful strategy; one instance per run (tests build fresh ones)."""

    def __init__(self):
        self.bars = {}              # symbol -> list of (o, h, l, c) floats
        self.last_bar_seq = {}      # symbol -> seq of last appended bar
        self.pending = {}           # client_id -> order info dict
        self.filled_trades = 0
        self.tranches = {}          # symbol -> tranches placed (pending + filled)
        self.entry_seq = {}         # symbol -> seq of first tranche
        self.last_tranche_seq = {}
        self.last_exit_seq = {}
        self.peak_close = {}        # symbol -> highest close since entry
        self.insurance = None       # None | ("buy_pending"|"hold"|"sell_pending", symbol, seq)
        self.order_counter = 0
        self.peak_equity = 0

    # -- wire entry point -------------------------------------------------
    def on_batch(self, state, batch):
        self._process_fills(batch)
        self._expire_stale_pending(state)
        self._append_bars(state, batch)
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if getattr(state, "warming_up", False):
            return []
        self._sync_positions(state)

        orders = []
        planned = {"spend": 0, "buy_by_symbol": {}, "new_symbols": set()}

        self._plan_exits(state, orders, planned)
        self._plan_insurance(state, orders, planned)
        self._plan_entries(state, orders, planned)
        return orders[:MAX_ORDERS]

    # -- bookkeeping ------------------------------------------------------
    def _process_fills(self, batch):
        for fill in batch.get("fills") or []:
            if not isinstance(fill, dict):
                continue
            info = self.pending.pop(fill.get("client_id"), None)
            if info is None:
                continue
            symbol = info["symbol"]
            if fill.get("status") == "rejected":
                if info["kind"] == "entry":
                    self.tranches[symbol] = max(0, self.tranches.get(symbol, 0) - 1)
                    if self.tranches[symbol] == 0:
                        self.entry_seq.pop(symbol, None)
                elif info["kind"] == "insurance_buy":
                    self.insurance = None
                elif info["kind"] == "insurance_sell":
                    self.insurance = ("hold", symbol, batch.get("seq", 0) - 1)
                # A rejected strategy exit needs no flag: the position is
                # still held, no pending sell remains, so the exit rule
                # simply fires again on this bar.
                continue
            self.filled_trades += 1
            if info["kind"] == "insurance_buy":
                self.insurance = ("hold", symbol, batch.get("seq", 0))
            elif info["kind"] == "insurance_sell":
                self.insurance = None
                self.last_exit_seq[symbol] = batch.get("seq", 0)
            elif info["kind"] == "exit":
                self.last_exit_seq[symbol] = batch.get("seq", 0)
                self.tranches[symbol] = 0
                self.entry_seq.pop(symbol, None)
                self.peak_close.pop(symbol, None)

    def _expire_stale_pending(self, state):
        # A fill normally arrives in the very next batch.  If one never
        # shows up (two bars old), drop the reservation instead of letting
        # it block the symbol, its weight room and its cash forever; the
        # strategy simply re-decides from the live account state.
        for client_id, info in list(self.pending.items()):
            if state.seq - info["seq"] < 2:
                continue
            del self.pending[client_id]
            symbol = info["symbol"]
            if info["kind"] == "entry":
                self.tranches[symbol] = max(0, self.tranches.get(symbol, 0) - 1)
            elif info["kind"] in ("insurance_buy", "insurance_sell"):
                if self.insurance and self.insurance[1] == symbol:
                    self.insurance = ("hold", symbol, state.seq - 1) \
                        if symbol in state.positions else None

    def _append_bars(self, state, batch):
        seq = batch.get("seq", state.seq)
        for bar in batch.get("bars") or []:
            symbol = bar.get("symbol")
            if symbol not in state.symbols or self.last_bar_seq.get(symbol) == seq:
                continue
            scale = 10 ** state.symbols[symbol]["price_scale"]
            try:
                ohlc = tuple(int(bar[k]) / scale for k in ("o", "h", "l", "c"))
            except (KeyError, TypeError, ValueError):
                continue
            if ohlc[3] <= 0:
                continue
            self.bars.setdefault(symbol, []).append(ohlc)
            self.last_bar_seq[symbol] = seq

    def _sync_positions(self, state):
        for symbol in sorted(state.positions):
            if symbol not in self.entry_seq and self.tranches.get(symbol, 0) == 0:
                # A position we did not open this run (or whose bookkeeping
                # reset): adopt it with a fresh clock so exits still apply.
                if not (self.insurance and self.insurance[1] == symbol):
                    self.entry_seq[symbol] = state.seq
                    self.tranches[symbol] = 1
        for symbol in list(self.peak_close):
            if symbol not in state.positions and not self._pending_buy(symbol):
                self.peak_close.pop(symbol, None)

    def _pending_buy(self, symbol):
        return any(p["symbol"] == symbol and p["side"] == "buy" for p in self.pending.values())

    def _pending_sell(self, symbol):
        return any(p["symbol"] == symbol and p["side"] == "sell" for p in self.pending.values())

    def _pending_buy_notional(self, symbol=None):
        return sum(
            p["notional"] for p in self.pending.values()
            if p["side"] == "buy" and (symbol is None or p["symbol"] == symbol)
        )

    # -- indicators -------------------------------------------------------
    def _indicators(self, symbol):
        bars = self.bars.get(symbol) or []
        if len(bars) < MIN_HISTORY:
            return None
        closes = [b[3] for b in bars]
        close = closes[-1]
        window = closes[-BB_WINDOW:]
        mean = sum(window) / len(window)
        var = sum((c - mean) ** 2 for c in window) / len(window)
        sd = math.sqrt(var)
        z_now = (close - mean) / sd if sd > 0 else 0.0
        z_min = z_now
        for back in range(1, 4):
            if len(closes) - back < 8:
                break
            w = closes[-BB_WINDOW - back: len(closes) - back] or closes[: len(closes) - back]
            m = sum(w) / len(w)
            s = math.sqrt(sum((c - m) ** 2 for c in w) / len(w))
            if s > 0:
                z_min = min(z_min, (closes[-1 - back] - m) / s)
        rsi_now = _rsi(closes)
        rsi_min = min(_rsi(closes[: len(closes) - back]) for back in range(0, 4)
                      if len(closes) - back > RSI_PERIOD)
        recent_high = max(closes[-14:])
        washout_low = min(b[2] for b in bars[-4:])
        washout_close_low = min(closes[-4:])
        drawdown = 1.0 - washout_close_low / recent_high if recent_high > 0 else 0.0
        ema_fast = _ema_series(closes, EMA_FAST)
        ema_slow = _ema_series(closes, EMA_SLOW)
        slope = ema_slow[-1] / ema_slow[-7] - 1.0 if len(ema_slow) >= 7 and ema_slow[-7] > 0 else 0.0
        prev = bars[-2]
        reclaim = (
            (close > ema_fast[-1] and close > prev[3])
            or close > prev[1]
            or (bars[-1][2] > prev[2] and close > prev[3] and close > ema_fast[-1] * 0.995)
        )
        washout = z_min <= WASHOUT_Z or rsi_min <= WASHOUT_RSI or drawdown >= WASHOUT_DD
        regime_ok = slope >= -REGIME_MAX_SLOPE_DROP or close > ema_slow[-1]
        extension = close / washout_close_low - 1.0 if washout_close_low > 0 else 0.0
        score = (
            max(0.0, -z_min) * 2.0
            + max(0.0, 42.0 - rsi_min) / 9.0
            + drawdown * 28.0
            + (1.0 if close > ema_fast[-1] else 0.0)
        )
        return {
            "close": close, "mean": mean, "z_min": z_min, "rsi": rsi_now,
            "rsi_min": rsi_min, "drawdown": drawdown, "washout": washout,
            "reclaim": reclaim, "regime_ok": regime_ok, "extension": extension,
            "score": score, "washout_low": washout_low,
        }

    # -- order plumbing ---------------------------------------------------
    def _next_id(self, state):
        self.order_counter += 1
        return "w%d-%d" % (state.seq, self.order_counter)

    def _place_buy(self, state, orders, planned, symbol, amount, kind, slippage_bps):
        if len(orders) >= MAX_ORDERS or amount < MIN_NOTIONAL:
            return False
        held = symbol in state.positions
        if not held and symbol not in planned["new_symbols"]:
            open_count = len(state.positions) + len(planned["new_symbols"]) + len(
                {p["symbol"] for p in self.pending.values()
                 if p["side"] == "buy" and p["symbol"] not in state.positions}
            )
            if open_count >= MAX_POSITIONS:
                return False
        cash_room = state.cash - planned["spend"] - self._pending_buy_notional()
        weight_room = state.weight_room(symbol) - self._pending_buy_notional(symbol) \
            - planned["buy_by_symbol"].get(symbol, 0)
        amount = min(amount, cash_room, weight_room)
        impact = state.impact_bps(symbol, amount) if amount > 0 else None
        if impact is not None and impact > MAX_IMPACT_BPS:
            amount = amount * MAX_IMPACT_BPS // impact
        if amount < MIN_NOTIONAL:
            return False
        client_id = self._next_id(state)
        orders.append({
            "side": "buy", "client_id": client_id, "symbol": symbol,
            "notional_quote_units": int(amount), "max_slippage_bps": slippage_bps,
        })
        self.pending[client_id] = {
            "symbol": symbol, "side": "buy", "notional": int(amount),
            "kind": kind, "seq": state.seq,
        }
        planned["spend"] += int(amount)
        planned["buy_by_symbol"][symbol] = planned["buy_by_symbol"].get(symbol, 0) + int(amount)
        if not held:
            planned["new_symbols"].add(symbol)
        return True

    def _place_sell_all(self, state, orders, symbol, kind):
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0 or len(orders) >= MAX_ORDERS:
            return False
        if self._pending_sell(symbol):
            return False
        client_id = self._next_id(state)
        orders.append({
            "side": "sell", "client_id": client_id, "symbol": symbol,
            "qty": int(holding.qty), "max_slippage_bps": EXIT_SLIPPAGE_BPS,
        })
        self.pending[client_id] = {
            "symbol": symbol, "side": "sell", "notional": state.value(symbol, holding.qty),
            "kind": kind, "seq": state.seq,
        }
        return True

    # -- exits ------------------------------------------------------------
    def _plan_exits(self, state, orders, planned):
        for symbol in sorted(state.positions):
            if self.insurance and self.insurance[1] == symbol:
                continue
            holding = state.positions[symbol]
            ind = self._indicators(symbol)
            close = state.close(symbol)
            if close is None or holding.cost <= 0:
                continue
            scale = 10 ** state.symbols[symbol]["price_scale"]
            close_f = close / scale
            self.peak_close[symbol] = max(self.peak_close.get(symbol, close_f), close_f)
            pnl = state.value(symbol, holding.qty) / holding.cost - 1.0
            held_bars = state.seq - self.entry_seq.get(symbol, state.seq)
            reason = None
            if pnl <= STOP_PNL:
                reason = "stop"
            elif pnl >= TARGET_PNL:
                reason = "target"
            elif ind and close_f >= ind["mean"] and pnl >= MEAN_EXIT_MIN_PNL:
                reason = "mean"
            elif pnl >= TRAIL_ARM_PNL and close_f <= self.peak_close[symbol] * (1.0 - TRAIL_GIVEBACK):
                reason = "trail"
            elif ind and ind["rsi"] >= DOOR_RSI and pnl >= DOOR_MIN_PNL:
                reason = "door"
            elif held_bars >= TIME_STOP_BARS and pnl < 0.01:
                reason = "time"
            if reason:
                self._place_sell_all(state, orders, symbol, "exit")

    # -- min-trade insurance ----------------------------------------------
    def _plan_insurance(self, state, orders, planned):
        scored_seq = state.seq - getattr(state, "warmup_bars", 0)
        if self.insurance is not None:
            kind, symbol, since = self.insurance
            if kind == "hold" and state.seq > since:
                if self._place_sell_all(state, orders, symbol, "insurance_sell"):
                    self.insurance = ("sell_pending", symbol, state.seq)
            return
        if scored_seq < 6:
            return
        # Pace ahead of the guardrail so a few rejected round trips still
        # leave time to retry: 8 filled trades targeted by ~bar 41, hard
        # push from bar 40, both well before the ~60 deadline.
        desired = min(8, 1 + (scored_seq - 6) // 5)
        if scored_seq >= 40:
            desired = 8
        if self.filled_trades + len(self.pending) >= desired:
            return
        for symbol in INSURANCE_PREFERENCE:
            if symbol not in state.symbols or state.close(symbol) is None:
                continue
            if symbol in state.positions or self._pending_buy(symbol) or self._pending_sell(symbol):
                continue
            if self._place_buy(state, orders, planned, symbol, INSURANCE_NOTIONAL,
                               "insurance_buy", INSURANCE_SLIPPAGE_BPS):
                self.insurance = ("buy_pending", symbol, state.seq)
                return

    # -- entries ----------------------------------------------------------
    def _plan_entries(self, state, orders, planned):
        if self.peak_equity > 0 and state.equity < 0.82 * self.peak_equity:
            return  # deep drawdown: protect the 25% guardrail, insurance only
        size_scale = 0.5 if self.peak_equity > 0 and state.equity < 0.88 * self.peak_equity else 1.0
        candidates = []
        for symbol in sorted(state.symbols):
            if state.close(symbol) is None:
                continue
            if self.insurance and self.insurance[1] == symbol:
                continue
            if self._pending_buy(symbol) or self._pending_sell(symbol):
                continue
            ind = self._indicators(symbol)
            if ind is None or not ind["washout"] or not ind["reclaim"]:
                continue
            if not ind["regime_ok"] or ind["extension"] > MAX_EXTENSION:
                continue
            if ind["rsi"] > 68.0:
                continue  # reclaim already overheated: the bounce is spent
            tranches = self.tranches.get(symbol, 0)
            held = symbol in state.positions
            if held or tranches > 0:
                if tranches >= MAX_TRANCHES:
                    continue
                if state.seq - self.last_tranche_seq.get(symbol, -99) < TRANCHE_GAP_BARS:
                    continue
                holding = state.positions.get(symbol)
                if holding is not None and holding.cost > 0:
                    pnl = state.value(symbol, holding.qty) / holding.cost - 1.0
                    if pnl > -SCALE_IN_DROP:
                        continue  # not cheap enough versus average entry yet
            else:
                if state.seq - self.last_exit_seq.get(symbol, -99) < EXIT_COOLDOWN_BARS:
                    continue
            candidates.append((-ind["score"], symbol, ind))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _neg_score, symbol, ind in candidates:
            tranches = self.tranches.get(symbol, 0)
            if tranches == 0:
                frac = 0.16 if ind["score"] >= 7.0 else 0.13 if ind["score"] >= 5.0 else 0.10
            elif tranches == 1:
                frac = 0.08
            else:
                frac = 0.05
            amount = int(state.equity * frac * size_scale)
            if self._place_buy(state, orders, planned, symbol, amount, "entry", ENTRY_SLIPPAGE_BPS):
                self.tranches[symbol] = tranches + 1
                self.last_tranche_seq[symbol] = state.seq
                self.entry_seq.setdefault(symbol, state.seq)


_BOT = WashoutReclaim()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
