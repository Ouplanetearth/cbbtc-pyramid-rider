"""Self-tests for PyramidTrader across dev data and synthetic market regimes."""

import gzip
import json
import math
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor"))

import main as bot_main  # noqa: E402
import makefun_bars  # noqa: E402


def _make_hello(seed: str = "42", warmup: int = 0) -> dict:
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": seed,
        "symbols": [
            {
                "symbol": "CBBTC",
                "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
                "price_scale": 5,
                "qty_scale": 8,
            }
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": "1000000000"},
        "bar_interval": "1m",
        "warmup_bars": warmup,
        "fees": {"fee_bps": 4, "slippage_bps": 2},
        "caps": {"max_orders_per_bar": 16, "max_open_positions": 1, "max_weight_bps": 10000},
    }


def _simulate_bars(bars: list[dict], fee_bps: int = 4, slip_bps: int = 2) -> dict:
    """Replay bars using exact next-open fill semantics, fee, slippage, and impact."""
    hello = _make_hello()
    state = makefun_bars.BarsState(hello)
    trader = bot_main.PyramidTrader()
    trader.on_hello(state)

    cash = 1_000_000_000
    qty = 0
    cost = 0
    pending_orders: list[dict] = []
    fills_for_batch: list[dict] = []
    filled_trades = 0
    rejected = 0
    equity_peak = cash
    max_dd = 0.0
    action_log: list[str] = []

    for seq, bar in enumerate(bars):
        o = int(bar["o"])
        c = int(bar["c"])
        o_depth = int(bar["o_depth"][0])
        fills_for_batch = []

        for ord_ in pending_orders:
            side = ord_["side"]
            cid = ord_["client_id"]
            if side == "buy":
                spend = int(ord_["notional_quote_units"])
                if spend > cash or spend < 1_000_000:
                    rejected += 1
                    fills_for_batch.append({"client_id": cid, "status": "rejected", "reason": "insufficient_cash"})
                    continue
                net_spend = spend * (10_000 - fee_bps) // 10_000
                # Price impact + slippage
                imp_factor = 1.0 + (net_spend / o_depth)
                fill_price = o * (1.0 + slip_bps / 10_000.0) * imp_factor
                latest_c = state.close("CBBTC") or o
                if (fill_price - latest_c) / latest_c * 10_000.0 > ord_["max_slippage_bps"]:
                    rejected += 1
                    fills_for_batch.append({"client_id": cid, "status": "rejected", "reason": "max_slippage"})
                    continue
                bought_qty = int(net_spend * (10 ** 8) * (10 ** 5) // (fill_price * (10 ** 6)))
                cash -= spend
                qty += bought_qty
                cost += spend
                filled_trades += 1
                fills_for_batch.append({"client_id": cid, "side": "buy", "status": "filled", "qty": str(bought_qty)})
            else:
                sqty = min(int(ord_["qty"]), qty)
                if sqty <= 0:
                    rejected += 1
                    fills_for_batch.append({"client_id": cid, "status": "rejected", "reason": "insufficient_position"})
                    continue
                gross = sqty * o * (10 ** 6) / ((10 ** 8) * (10 ** 5))
                imp_factor = 1.0 + (gross / o_depth)
                proceeds_before_fee = gross / ((1.0 + slip_bps / 10_000.0) * imp_factor)
                proceeds = int(proceeds_before_fee * (10_000 - fee_bps) / 10_000.0)
                sold_cost = cost * sqty // qty
                cash += proceeds
                qty -= sqty
                cost -= sold_cost
                filled_trades += 1
                fills_for_batch.append({"client_id": cid, "side": "sell", "status": "filled", "qty": str(sqty)})

        mark_val = qty * c * (10 ** 6) // ((10 ** 8) * (10 ** 5))
        equity = cash + mark_val
        equity_peak = max(equity_peak, equity)
        dd = (equity_peak - equity) / equity_peak if equity_peak > 0 else 0.0
        max_dd = max(max_dd, dd)

        positions = [{"symbol": "CBBTC", "qty": str(qty), "cost_quote_units": str(cost)}] if qty > 0 else []
        batch = {
            "type": "batch",
            "seq": seq,
            "t": bar["t"],
            "bars": [{"symbol": "CBBTC", **bar}],
            "fills": fills_for_batch,
            "account": {
                "cash_quote_units": str(cash),
                "equity_quote_units": str(equity),
                "positions": positions,
            },
        }
        state.apply_batch(batch)
        raw_orders = trader.on_batch(state, batch)
        pending_orders = state.to_orders(raw_orders)
        state.record_orders(pending_orders)
        action_log.append(makefun_bars.encode_reply(seq, pending_orders))

    # Flatten at last close
    final_c = int(bars[-1]["c"])
    final_d = int(bars[-1]["c_depth"][0])
    if qty > 0:
        gross = qty * final_c * (10 ** 6) / ((10 ** 8) * (10 ** 5))
        imp_factor = 1.0 + (gross / final_d)
        proceeds = int((gross / ((1.0 + slip_bps / 10_000.0) * imp_factor)) * (10_000 - fee_bps) / 10_000.0)
        cash += proceeds
        qty = 0

    return {
        "net_pnl_usd": (cash - 1_000_000_000) / 1e6,
        "max_dd_pct": max_dd * 100.0,
        "trades": filled_trades,
        "rejected": rejected,
        "action_log": action_log,
    }


def _gen_synthetic(n: int, drift_total_pct: float, amp_pct: float) -> list[dict]:
    bars = []
    p = 60_000.0
    step_drift = drift_total_pct / 100.0 / n
    prev_c = p
    for i in range(n):
        wave = (amp_pct / 100.0) * math.sin(i / 28.0) * 0.06
        ret = step_drift + wave
        o = prev_c
        c = max(1000.0, o * (1.0 + ret))
        h = max(o, c) * 1.0005
        l = min(o, c) * 0.9995
        bars.append(
            {
                "t": 1796061600000 + (i + 1) * 60_000,
                "o": str(int(o * 100_000)),
                "h": str(int(h * 100_000)),
                "l": str(int(l * 100_000)),
                "c": str(int(c * 100_000)),
                "v": None,
                "o_depth": ["800000000000"],
                "c_depth": ["800000000000"],
            }
        )
        prev_c = c
    return bars


class TestPyramidBot(unittest.TestCase):
    def test_synthetic_uptrend_3pct(self) -> None:
        res = _simulate_bars(_gen_synthetic(1440, 3.0, 0.35))
        self.assertGreaterEqual(res["trades"], 2)
        self.assertEqual(res["rejected"], 0)
        self.assertGreater(res["net_pnl_usd"], 10.0)
        self.assertLessEqual(res["max_dd_pct"], 8.0)

    def test_synthetic_sideways(self) -> None:
        res = _simulate_bars(_gen_synthetic(1440, 0.0, 0.8))
        self.assertGreaterEqual(res["trades"], 1)
        self.assertEqual(res["rejected"], 0)
        self.assertLessEqual(res["max_dd_pct"], 8.0)

    def test_synthetic_downtrend_minus_3pct(self) -> None:
        res = _simulate_bars(_gen_synthetic(1440, -3.0, 0.45))
        self.assertGreaterEqual(res["trades"], 1)
        self.assertEqual(res["rejected"], 0)
        self.assertLessEqual(res["max_dd_pct"], 8.0)

    def test_synthetic_flatline_guardrail(self) -> None:
        res = _simulate_bars(_gen_synthetic(1440, 0.0, 0.0))
        self.assertGreaterEqual(res["trades"], 1)
        self.assertEqual(res["rejected"], 0)

    def test_dev_determinism_and_2x_fees(self) -> None:
        kit_bar = Path.home() / "makefun-work/btc-24h-dec02-kit/btc-race-24h-20261201-1800-kit/dataset/bars/CBBTC.ndjson.gz"
        if not kit_bar.exists():
            self.skipTest("Dev kit not present")
        with gzip.open(kit_bar, "rt") as fh:
            bars = [json.loads(line) for line in fh]
        r1 = _simulate_bars(bars, fee_bps=4, slip_bps=2)
        r2 = _simulate_bars(bars, fee_bps=4, slip_bps=2)
        r2x = _simulate_bars(bars, fee_bps=8, slip_bps=4)
        self.assertEqual(r1["action_log"], r2["action_log"])
        self.assertGreaterEqual(r1["trades"], 1)
        self.assertEqual(r1["rejected"], 0)
        self.assertGreater(r1["net_pnl_usd"], 25.0)
        self.assertGreater(r2x["net_pnl_usd"], 25.0)
        self.assertLessEqual(r1["max_dd_pct"], 8.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
