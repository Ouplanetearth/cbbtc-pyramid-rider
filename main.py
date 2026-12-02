"""Causal Pyramid Trend Rider + Mean-Reversion Dip Guard for cbBTC/USDC (v4)."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402


class PyramidTrader:
    """Deterministic causal trader combining Pyramid Trend Rider and Dip Guard."""

    def __init__(self) -> None:
        self.symbol = ""
        self.price_div = 100_000.0
        self.quote_unit = 1_000_000
        self.bar_idx = 0
        self.ema_fast = 0.0
        self.ema_slow = 0.0
        self.ema_slow_prev = 0.0
        self.ema_anchor = 0.0
        self.ema_anchor_prev = 0.0
        self.atr_bps = 10.0
        self.avg_gain = 0.0
        self.avg_loss = 0.0
        self.rsi = 50.0
        self.prev_close = 0.0

        # Position tracking (purely causal)
        self.mode = ""  # "trend", "dip", "probe"
        self.tranches = 0
        self.peak_close = 0.0
        self.last_buy_price = 0.0
        self.entry_bar = -1
        self.cooldown_until = -1
        self.filled_trades = 0
        self.last_order_bar = -20

    def on_hello(self, state: makefun_bars.BarsState) -> None:
        sym = next(iter(state.symbols))
        self.symbol = sym
        self.price_div = float(10 ** state.symbols[sym]["price_scale"])
        self.quote_unit = 10 ** state.hello["capital"]["quote_scale"]

    def _update_indicators(self, bar: dict) -> tuple[float, float, float, float]:
        o = int(bar["o"]) / self.price_div
        h = int(bar["h"]) / self.price_div
        l = int(bar["l"]) / self.price_div
        c = int(bar["c"]) / self.price_div
        typ = (h + l + c) / 3.0

        if self.bar_idx == 0:
            self.ema_fast = c
            self.ema_slow = c
            self.ema_slow_prev = c
            self.ema_anchor = typ
            self.ema_anchor_prev = typ
            self.atr_bps = max(5.0, (h - l) / c * 10_000.0) if c > 0 else 10.0
            self.prev_close = c
        else:
            self.ema_slow_prev = self.ema_slow
            self.ema_anchor_prev = self.ema_anchor
            af = 2.0 / (21.0 + 1.0)
            aslow = 2.0 / (55.0 + 1.0)
            aanc = 2.0 / (89.0 + 1.0)
            self.ema_fast = af * c + (1.0 - af) * self.ema_fast
            self.ema_slow = aslow * c + (1.0 - aslow) * self.ema_slow
            self.ema_anchor = aanc * typ + (1.0 - aanc) * self.ema_anchor

            tr = max(h - l, abs(h - self.prev_close), abs(l - self.prev_close))
            tr_bps = (tr / self.prev_close * 10_000.0) if self.prev_close > 0 else 10.0
            aatr = 2.0 / (30.0 + 1.0)
            self.atr_bps = aatr * tr_bps + (1.0 - aatr) * self.atr_bps

            diff = c - self.prev_close
            gain = diff if diff > 0.0 else 0.0
            loss = -diff if diff < 0.0 else 0.0
            if self.bar_idx <= 14:
                self.avg_gain += gain / 14.0
                self.avg_loss += loss / 14.0
            else:
                self.avg_gain = (self.avg_gain * 13.0 + gain) / 14.0
                self.avg_loss = (self.avg_loss * 13.0 + loss) / 14.0
            if self.bar_idx >= 14:
                if self.avg_loss <= 1e-12:
                    self.rsi = 100.0
                else:
                    rs = self.avg_gain / self.avg_loss
                    self.rsi = 100.0 - (100.0 / (1.0 + rs))

        self.bar_idx += 1
        return o, h, l, c

    def _safe_slippage(self, state: makefun_bars.BarsState, spend_or_val: int) -> int:
        imp = state.impact_bps(self.symbol, spend_or_val) or 0
        return max(60, min(400, imp + 55))

    def _buy_order(self, state: makefun_bars.BarsState, target_pct: float, price: float) -> list[dict]:
        room = state.weight_room(self.symbol)
        avail_cash = (state.cash * 995) // 1000
        target = int(state.equity * target_pct)
        spend = min(target, avail_cash, room)
        min_buy = 2 * self.quote_unit
        if spend < min_buy:
            return []
        self.last_order_bar = self.bar_idx
        self.last_buy_price = price
        return [
            {
                "side": "buy",
                "symbol": self.symbol,
                "notional_quote_units": spend,
                "max_slippage_bps": self._safe_slippage(state, spend),
            }
        ]

    def _sell_all(self, state: makefun_bars.BarsState, qty: int) -> list[dict]:
        if qty <= 0:
            return []
        val = state.value(self.symbol, qty)
        self.last_order_bar = self.bar_idx
        return [
            {
                "side": "sell",
                "symbol": self.symbol,
                "qty": qty,
                "max_slippage_bps": self._safe_slippage(state, val),
            }
        ]

    def on_batch(self, state: makefun_bars.BarsState, batch: dict) -> list[dict]:
        for fill in batch.get("fills", []):
            cid = str(fill.get("client_id") or "")
            if not cid.startswith("_") and fill.get("status") == "filled":
                self.filled_trades += 1
                if fill.get("side") == "buy":
                    self.tranches += 1
                elif fill.get("side") == "sell":
                    self.tranches = 0
                    self.mode = ""
                    self.peak_close = 0.0
                    self.last_buy_price = 0.0
                    self.cooldown_until = self.bar_idx + 6

        bar = state.latest.get(self.symbol)
        if bar is None:
            return []

        o, _h, _l, c = self._update_indicators(bar)
        prev_c = self.prev_close
        self.prev_close = c

        if state.warming_up or self.bar_idx < 30:
            return []

        pos = state.positions.get(self.symbol)
        held_qty = pos.qty if pos else 0
        held_cost = pos.cost if pos else 0

        if held_qty > 0:
            self.peak_close = max(self.peak_close, c)
            cur_val = state.value(self.symbol, held_qty)
            pnl_bps = ((cur_val - held_cost) / held_cost * 10_000.0) if held_cost > 0 else 0.0
            draw_from_peak_bps = ((self.peak_close - c) / self.peak_close * 10_000.0) if self.peak_close > 0 else 0.0
            hold_bars = self.bar_idx - self.entry_bar

            if self.mode == "trend":
                trail_bps = max(195.0, min(360.0, self.atr_bps * 24.0))
                trend_broken = (
                    c < self.ema_anchor * 0.9950
                    and self.ema_fast < self.ema_slow * 0.9965
                    and hold_bars >= 45
                )
                hit_trail = draw_from_peak_bps >= trail_bps and c < self.ema_fast
                if pnl_bps <= -280.0 or hit_trail or trend_broken:
                    return self._sell_all(state, held_qty)

                gain_since_last_bps = (
                    ((c - self.last_buy_price) / self.last_buy_price * 10_000.0)
                    if self.last_buy_price > 0
                    else 0.0
                )
                if (
                    self.tranches < 3
                    and pnl_bps >= 25.0
                    and gain_since_last_bps >= 20.0
                    and self.ema_fast > self.ema_slow
                    and c > self.ema_fast
                    and (self.bar_idx - self.last_order_bar) >= 4
                ):
                    return self._buy_order(state, 0.35, c)
                return []

            if self.mode == "dip":
                if pnl_bps >= 45.0 or pnl_bps <= -90.0 or hold_bars >= 35:
                    return self._sell_all(state, held_qty)
                return []

            if self.mode == "probe":
                if pnl_bps >= 35.0 or pnl_bps <= -90.0 or hold_bars >= 30:
                    return self._sell_all(state, held_qty)
                return []

        if self.bar_idx < self.cooldown_until:
            return []

        # Primary Branch: Pyramid Trend Rider (Lô 1 probe = 30% equity)
        uptrend = (
            self.ema_fast > self.ema_slow
            and self.ema_slow >= self.ema_slow_prev
            and c > self.ema_slow
            and c > self.ema_anchor
            and self.atr_bps <= 35.0
        )
        if uptrend:
            orders = self._buy_order(state, 0.25, c)
            if orders:
                self.mode = "trend"
                self.tranches = 0
                self.peak_close = c
                self.entry_bar = self.bar_idx
            return orders

        # Secondary Branch: Mean-Reversion Dip (small 20% lot on sharp oversold bounce)
        dev_fast_bps = ((c - self.ema_fast) / self.ema_fast * 10_000.0) if self.ema_fast > 0 else 0.0
        if self.rsi <= 20.0 and dev_fast_bps <= -75.0 and (c > o or c > prev_c):
            orders = self._buy_order(state, 0.20, c)
            if orders:
                self.mode = "dip"
                self.tranches = 0
                self.peak_close = c
                self.entry_bar = self.bar_idx
            return orders

        # Mandatory Guardrail Safeguard (guarantee >= 1 filled trade before mid-session)
        if self.filled_trades == 0 and self.bar_idx >= 650:
            orders = self._buy_order(state, 0.15, c)
            if orders:
                self.mode = "probe"
                self.tranches = 0
                self.peak_close = c
                self.entry_bar = self.bar_idx
            return orders

        return []


def main() -> None:
    trader = PyramidTrader()
    makefun_bars.run(trader.on_batch, on_hello=trader.on_hello)


if __name__ == "__main__":
    main()
