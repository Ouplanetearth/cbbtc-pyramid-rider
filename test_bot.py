"""Replay self-tests for PyramidTrader across synthetic regimes and dev bars."""

import gzip
import json
import math
from pathlib import Path
import sys
import unittest

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "vendor"))

import main as bot_module  # noqa: E402
import makefun_bars  # noqa: E402


def build_hello_packet(seed: str = "42", warmup_bars: int = 0) -> dict:
    """Create a synthetic hello message matching bars-replay/v1 schema."""
    sym_entry = dict(symbol="CBBTC", mint="cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij", price_scale=5, qty_scale=8)
    cap_entry = dict(quote="USDC", quote_scale=6, quote_units="1000000000")
    fee_entry = dict(fee_bps=4, slippage_bps=2)
    cap_limits = dict(max_orders_per_bar=16, max_open_positions=1, max_weight_bps=10000)
    return dict(
        type="hello",
        protocol="agent-fun/bars-replay/v1",
        seed=seed,
        symbols=[sym_entry],
        capital=cap_entry,
        bar_interval="1m",
        warmup_bars=warmup_bars,
        fees=fee_entry,
        caps=cap_limits,
    )


def run_replay(bar_rows: list[dict], fee_bps: int = 4, slip_bps: int = 2) -> dict:
    """Execute PyramidTrader over bars with next-open fills, fees, slippage, and impact."""
    hello_msg = build_hello_packet()
    replay_state = makefun_bars.BarsState(hello_msg)
    strategy = bot_module.PyramidTrader()
    strategy.on_hello(replay_state)

    cash_units = 1_000_000_000
    pos_qty = 0
    pos_cost = 0
    queued_orders: list[dict] = []
    fills_count = 0
    rejects_count = 0
    peak_equity = cash_units
    worst_dd = 0.0
    wire_replies: list[str] = []

    for seq_num, row in enumerate(bar_rows):
        open_int = int(row["o"])
        close_int = int(row["c"])
        open_depth = int(row["o_depth"][0])
        batch_fills: list[dict] = []

        for req in queued_orders:
            req_id = req["client_id"]
            if req["side"] == "buy":
                notional = int(req["notional_quote_units"])
                if notional > cash_units or notional < 1_000_000:
                    rejects_count += 1
                    batch_fills.append(dict(client_id=req_id, status="rejected", reason="insufficient_cash"))
                else:
                    net_notional = notional * (10_000 - fee_bps) // 10_000
                    exec_px = open_int * (1.0 + slip_bps / 10_000.0) * (1.0 + net_notional / open_depth)
                    ref_close = replay_state.close("CBBTC") or open_int
                    if (exec_px - ref_close) / ref_close * 10_000.0 > req["max_slippage_bps"]:
                        rejects_count += 1
                        batch_fills.append(dict(client_id=req_id, status="rejected", reason="max_slippage"))
                    else:
                        fill_qty = int(net_notional * (10 ** 13) // (exec_px * (10 ** 6)))
                        cash_units -= notional
                        pos_qty += fill_qty
                        pos_cost += notional
                        fills_count += 1
                        batch_fills.append(dict(client_id=req_id, side="buy", status="filled", qty=str(fill_qty)))
            else:
                sell_qty = min(int(req["qty"]), pos_qty)
                if sell_qty <= 0:
                    rejects_count += 1
                    batch_fills.append(dict(client_id=req_id, status="rejected", reason="insufficient_position"))
                else:
                    gross_quote = sell_qty * open_int * (10 ** 6) / (10 ** 13)
                    exec_factor = (1.0 + slip_bps / 10_000.0) * (1.0 + gross_quote / open_depth)
                    net_proceeds = int((gross_quote / exec_factor) * (10_000 - fee_bps) / 10_000.0)
                    relieved_cost = pos_cost * sell_qty // pos_qty
                    cash_units += net_proceeds
                    pos_qty -= sell_qty
                    pos_cost -= relieved_cost
                    fills_count += 1
                    batch_fills.append(dict(client_id=req_id, side="sell", status="filled", qty=str(sell_qty)))

        marked_val = pos_qty * close_int * (10 ** 6) // (10 ** 13)
        total_equity = cash_units + marked_val
        peak_equity = max(peak_equity, total_equity)
        cur_dd = (peak_equity - total_equity) / peak_equity if peak_equity > 0 else 0.0
        worst_dd = max(worst_dd, cur_dd)

        held_list = [dict(symbol="CBBTC", qty=str(pos_qty), cost_quote_units=str(pos_cost))] if pos_qty > 0 else []
        acct_state = dict(cash_quote_units=str(cash_units), equity_quote_units=str(total_equity), positions=held_list)
        batch_msg = dict(type="batch", seq=seq_num, t=row["t"], bars=[dict(symbol="CBBTC", **row)], fills=batch_fills, account=acct_state)
        replay_state.apply_batch(batch_msg)
        raw_cmds = strategy.on_batch(replay_state, batch_msg)
        queued_orders = replay_state.to_orders(raw_cmds)
        replay_state.record_orders(queued_orders)
        wire_replies.append(makefun_bars.encode_reply(seq_num, queued_orders))

    if pos_qty > 0:
        end_close = int(bar_rows[-1]["c"])
        end_depth = int(bar_rows[-1]["c_depth"][0])
        end_gross = pos_qty * end_close * (10 ** 6) / (10 ** 13)
        end_factor = (1.0 + slip_bps / 10_000.0) * (1.0 + end_gross / end_depth)
        cash_units += int((end_gross / end_factor) * (10_000 - fee_bps) / 10_000.0)

    return dict(
        net_pnl_usd=(cash_units - 1_000_000_000) / 1e6,
        max_dd_pct=worst_dd * 100.0,
        trades=fills_count,
        rejected=rejects_count,
        action_log=wire_replies,
    )


def make_synthetic_bars(num_bars: int, total_drift_pct: float, wave_pct: float) -> list[dict]:
    """Generate deterministic 1m OHLC bars for regime testing."""
    rows = []
    anchor_px = 60_000.0
    drift_step = total_drift_pct / 100.0 / num_bars
    prior_close = anchor_px
    depth_vec = ["800000000000"]
    for idx in range(num_bars):
        osc = (wave_pct / 100.0) * math.sin(idx / 28.0) * 0.06
        open_px = prior_close
        close_px = max(1000.0, open_px * (1.0 + drift_step + osc))
        high_px = max(open_px, close_px) * 1.0005
        low_px = min(open_px, close_px) * 0.9995
        rows.append(
            dict(
                t=1796061600000 + (idx + 1) * 60_000,
                o=str(int(open_px * 100_000)),
                h=str(int(high_px * 100_000)),
                l=str(int(low_px * 100_000)),
                c=str(int(close_px * 100_000)),
                v=None,
                o_depth=depth_vec,
                c_depth=depth_vec,
            )
        )
        prior_close = close_px
    return rows


class PyramidTraderTestSuite(unittest.TestCase):
    """Verification suite covering synthetic regimes and dev dataset replay."""

    def test_uptrend_regime(self) -> None:
        outcome = run_replay(make_synthetic_bars(1440, 3.0, 0.35))
        self.assertGreaterEqual(outcome["trades"], 2)
        self.assertEqual(outcome["rejected"], 0)
        self.assertGreater(outcome["net_pnl_usd"], 10.0)
        self.assertLessEqual(outcome["max_dd_pct"], 8.0)

    def test_rangebound_regime(self) -> None:
        outcome = run_replay(make_synthetic_bars(1440, 0.0, 0.8))
        self.assertGreaterEqual(outcome["trades"], 1)
        self.assertEqual(outcome["rejected"], 0)
        self.assertLessEqual(outcome["max_dd_pct"], 8.0)

    def test_downtrend_regime(self) -> None:
        outcome = run_replay(make_synthetic_bars(1440, -3.0, 0.45))
        self.assertGreaterEqual(outcome["trades"], 1)
        self.assertEqual(outcome["rejected"], 0)
        self.assertLessEqual(outcome["max_dd_pct"], 8.0)

    def test_flatline_safeguard_triggers(self) -> None:
        outcome = run_replay(make_synthetic_bars(1440, 0.0, 0.0))
        self.assertGreaterEqual(outcome["trades"], 1)
        self.assertEqual(outcome["rejected"], 0)

    def test_dev_dataset_determinism_and_double_fees(self) -> None:
        dev_bars_path = (
            Path.home()
            / "makefun-work/btc-24h-dec02-kit/btc-race-24h-20261201-1800-kit/dataset/bars/CBBTC.ndjson.gz"
        )
        if not dev_bars_path.exists():
            self.skipTest("Dev kit bars file not found")
        with gzip.open(dev_bars_path, "rt") as gz:
            dev_bars = [json.loads(raw) for raw in gz]
        run_a = run_replay(dev_bars, fee_bps=4, slip_bps=2)
        run_b = run_replay(dev_bars, fee_bps=4, slip_bps=2)
        run_2x = run_replay(dev_bars, fee_bps=8, slip_bps=4)
        self.assertEqual(run_a["action_log"], run_b["action_log"])
        self.assertGreaterEqual(run_a["trades"], 1)
        self.assertEqual(run_a["rejected"], 0)
        self.assertGreater(run_a["net_pnl_usd"], 25.26)
        self.assertGreater(run_2x["net_pnl_usd"], 25.0)
        self.assertLessEqual(run_a["max_dd_pct"], 8.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
