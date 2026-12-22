"""Unit tests for the washout-reclaim bot (stdlib unittest only)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars  # noqa: E402
from main import WashoutReclaim  # noqa: E402

CASH = 10_000_000_000  # $10,000 at quote_scale 6


def make_state(warmup=0):
    hello = {
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "warmup_bars": warmup,
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CASH)},
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16, "max_weight_bps": 2500},
        "symbols": [
            {"symbol": "SOL", "qty_scale": 6, "price_scale": 6},
            {"symbol": "WETH", "qty_scale": 6, "price_scale": 6},
        ],
    }
    return makefun_bars.BarsState(hello)


def bar(symbol, price):
    p = str(int(round(price * 1_000_000)))
    return {"symbol": symbol, "o": p, "h": p, "l": p, "c": p,
            "o_depth": ["10000000000000"], "c_depth": ["10000000000000"]}


def feed(bot, state, seq, prices, fills=None, cash=CASH, positions=None):
    positions = positions or []
    equity = cash + sum(p["cost_quote_units"] for p in positions)
    batch = {
        "type": "batch", "seq": seq, "t": seq * 3600,
        "bars": [bar(sym, price) for sym, price in sorted(prices.items())],
        "fills": fills or [],
        "account": {"cash_quote_units": str(cash),
                    "equity_quote_units": str(equity),
                    "positions": positions},
    }
    state.apply_batch(batch)
    return bot.on_batch(state, batch)


def feed_series(bot, state, closes, symbol="SOL"):
    orders = []
    for seq, close in enumerate(closes):
        orders = feed(bot, state, seq, {symbol: close, "WETH": 100.0})
    return orders


RECLAIM = [100.0] * 20 + [96.0, 92.0, 92.5, 96.0]
NO_RECLAIM = [100.0] * 20 + [96.0, 92.0, 90.0, 88.0]


class WashoutReclaimTest(unittest.TestCase):
    def test_dip_with_reclaim_buys(self):
        bot, state = WashoutReclaim(), make_state(warmup=len(RECLAIM) - 1)
        orders = feed_series(bot, state, RECLAIM)
        buys = [o for o in orders if o["side"] == "buy" and o["symbol"] == "SOL"]
        self.assertEqual(len(buys), 1)
        self.assertGreaterEqual(buys[0]["notional_quote_units"], 1_000_000)
        self.assertLessEqual(buys[0]["notional_quote_units"], CASH // 4)

    def test_dip_without_reclaim_does_not_buy(self):
        bot, state = WashoutReclaim(), make_state(warmup=len(NO_RECLAIM) - 1)
        orders = feed_series(bot, state, NO_RECLAIM)
        self.assertEqual([o for o in orders if o["side"] == "buy"], [])

    def test_pending_order_blocks_double_buy(self):
        bot, state = WashoutReclaim(), make_state(warmup=len(RECLAIM) - 1)
        orders = feed_series(bot, state, RECLAIM)
        self.assertEqual(len([o for o in orders if o["side"] == "buy"]), 1)
        # Next bar still reclaims, but the first buy has not filled yet.
        orders = feed(bot, state, len(RECLAIM), {"SOL": 97.0, "WETH": 100.0})
        self.assertEqual([o for o in orders if o["side"] == "buy"], [])

    def test_weight_cap_and_tranche_max_block_buys(self):
        bot, state = WashoutReclaim(), make_state(warmup=len(RECLAIM) - 1)
        feed_series(bot, state, RECLAIM[:-1])
        # Position already at the 25% weight cap ($2,500 of $10,000).
        qty = 26_041_667
        pos = [{"symbol": "SOL", "qty": str(qty), "cost_quote_units": 2_500_000_000}]
        orders = feed(bot, state, len(RECLAIM) - 1, {"SOL": 96.0, "WETH": 100.0},
                      cash=CASH - 2_500_000_000, positions=pos)
        self.assertEqual([o for o in orders if o["side"] == "buy"], [])
        # Tranche cap: three tranches placed, no fourth even with room.
        bot2, state2 = WashoutReclaim(), make_state(warmup=len(RECLAIM) - 1)
        feed_series(bot2, state2, RECLAIM[:-1])
        bot2.tranches["SOL"] = 3
        bot2.entry_seq["SOL"] = 0
        bot2.last_tranche_seq["SOL"] = 0
        pos2 = [{"symbol": "SOL", "qty": "1000000", "cost_quote_units": 110_000_000}]
        orders2 = feed(bot2, state2, len(RECLAIM) - 1, {"SOL": 96.0, "WETH": 100.0},
                       cash=CASH - 110_000_000, positions=pos2)
        self.assertEqual([o for o in orders2 if o["side"] == "buy"], [])

    def test_rejected_exit_is_retried_next_bar(self):
        bot, state = WashoutReclaim(), make_state(warmup=20)
        feed_series(bot, state, [100.0] * 20)
        pos = [{"symbol": "SOL", "qty": "10000000", "cost_quote_units": 1_000_000_000}]
        orders = feed(bot, state, 20, {"SOL": 90.0, "WETH": 100.0},
                      cash=CASH - 1_000_000_000, positions=pos)
        sells = [o for o in orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)  # hard stop at -10%
        fills = [{"client_id": sells[0]["client_id"], "status": "rejected",
                  "symbol": "SOL", "reason": "max_slippage"}]
        orders = feed(bot, state, 21, {"SOL": 89.0, "WETH": 100.0}, fills=fills,
                      cash=CASH - 1_000_000_000, positions=pos)
        sells = [o for o in orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["qty"], 10_000_000)

    def test_min_trade_insurance_reaches_eight(self):
        bot, state = WashoutReclaim(), make_state(warmup=0)
        positions, cash, fills = [], CASH, []
        first_buy_seq = None
        for seq in range(61):
            orders = feed(bot, state, seq, {"SOL": 100.0, "WETH": 100.0},
                          fills=fills, cash=cash, positions=positions)
            fills = []
            for order in orders:
                fills.append({"client_id": order["client_id"], "status": "filled",
                              "symbol": order["symbol"]})
                if order["side"] == "buy":
                    if first_buy_seq is None:
                        first_buy_seq = seq
                        self.assertEqual(order["notional_quote_units"], 40_000_000)
                    cash -= order["notional_quote_units"]
                    positions = [{"symbol": order["symbol"], "qty": "400000",
                                  "cost_quote_units": order["notional_quote_units"]}]
                else:
                    cash += 40_000_000
                    positions = []
        self.assertEqual(first_buy_seq, 6)
        self.assertGreaterEqual(bot.filled_trades, 8)

    def test_determinism(self):
        results = []
        for _ in range(2):
            bot, state = WashoutReclaim(), make_state(warmup=len(RECLAIM) - 1)
            results.append(feed_series(bot, state, RECLAIM))
        self.assertEqual(results[0], results[1])

    def test_warmup_never_trades(self):
        bot, state = WashoutReclaim(), make_state(warmup=len(RECLAIM))
        for seq, close in enumerate(RECLAIM):
            orders = feed(bot, state, seq, {"SOL": close, "WETH": 100.0})
            self.assertEqual(orders, [])


if __name__ == "__main__":
    unittest.main()
