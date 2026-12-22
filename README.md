# Washout-Reclaim — Solana 1H Bar Paper Sprint (Dec 22)

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/zaww-rz/makefun-sol-1h-dec22/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/zaww-rz/makefun-sol-1h-dec22/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)

A deterministic paper-trading bot for make.fun's `bars-replay/v1` harness
(1-hour Solana bars, $10,000 paper capital, ranked by net PnL against a
buy-and-hold baseline). Paper money only; no real funds are traded.

## Strategy: washout-reclaim mean reversion

The bot buys capitulation dips only after they start to reclaim, never the
falling knife itself:

- **Washout** (within the last 4 bars): Bollinger(20) z-score ≤ −1.7, or
  RSI(7) ≤ 33, or a ≥ 7.5% drawdown from the 14-bar high.
- **Reclaim** (current bar): close back above the fast EMA(5) with an up
  close, through the prior bar's high, or a higher low with an up close —
  and not already extended more than 7% off the washout low, and RSI not
  already overheated (> 68).
- **Regime filter**: the slow EMA(24) may not be collapsing (slope worse
  than −3.5% over 6 bars) unless price has reclaimed above it.
- **Scale-in**: at most 3 tranches per symbol (roughly 10–16% / 8% / 5% of
  equity by setup score, hard-capped by the 25% weight limit). Later
  tranches need a fresh washout-reclaim at least 3% below average entry and
  at least 3 bars after the previous tranche.
- **Exits**: hard stop −5.5%, target +7.5%, return to the Bollinger mean
  with ≥ +2.5% locked, trailing give-back of 2.5% after a +5% peak,
  overbought door-exit (RSI ≥ 74 with profit), and a 20-bar time stop.
  A 4-bar cooldown follows every exit; sizing halves in a 12% drawdown
  and new entries stop at 18% to protect the 25% drawdown guardrail.

## Execution discipline

Orders decided on bar *k* fill at bar *k+1*'s open, so every order is
tracked as pending until the next batch's fills resolve it: pending buys
reserve cash, weight room and a position slot (no double-buys), a rejected
exit is retried next bar, and stale pendings expire instead of blocking a
symbol forever. Buys are shrunk when the modelled constant-product price
impact exceeds 70 bps; `max_slippage_bps` is 300 for entries and 450 for
exits. Sell proceeds never fund same-reply buys. A scheduled $40 round-trip
insurance on the most liquid available symbol guarantees the ≥ 8
filled-trades guardrail by about bar 41 even if no washout ever prints.
Warmup bars build history only. No clock, environment, randomness or
look-ahead: identical inputs produce byte-identical orders.

## Layout

- `main.py` — the strategy (Python 3.13 standard library only).
- `vendor/makefun_bars.py` — the official `bars-replay/v1` Python SDK shim,
  vendored unchanged from the competition kit.
- `test_main.py` — unit tests (dip+reclaim entry, no-reclaim veto, pending
  anti-double-buy, weight/tranche caps, rejected-exit retry, min-trade
  insurance, determinism, warmup).

## Run the tests

```sh
python3 -m unittest -v test_main
python3 -m py_compile main.py
```

## License

MIT — see [LICENSE](LICENSE).
