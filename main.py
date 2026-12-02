"""Causal Pyramid Trend Rider + Dip Guard for cbBTC/USDC 1m bars."""

from dataclasses import dataclass
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import makefun_bars  # noqa: E402


@dataclass(frozen=True)
class StrategyConfig:
    """Parameters governing trend-pyramiding, dip guard, and risk caps."""

    fast_span: int = 21
    slow_span: int = 55
    anchor_span: int = 89
    atr_span: int = 30
    rsi_span: int = 14
    warmup_min_bars: int = 30

    trend_probe_weight: float = 0.25
    trend_scale_weight: float = 0.35
    trend_max_lots: int = 3
    trend_atr_cap_bps: float = 35.0
    trend_stop_bps: float = -280.0
    trail_floor_bps: float = 200.0
    trail_ceiling_bps: float = 360.0
    trail_atr_factor: float = 25.0
    break_anchor_mult: float = 0.9950
    break_ema_mult: float = 0.9965
    break_min_hold: int = 45

    scale_min_pnl_bps: float = 25.0
    scale_min_step_bps: float = 20.0
    scale_min_gap_bars: int = 4

    dip_weight: float = 0.20
    dip_rsi_cap: float = 20.0
    dip_stretch_bps: float = -75.0
    dip_take_profit_bps: float = 50.0
    dip_stop_loss_bps: float = -90.0
    dip_time_cap_bars: int = 35

    guard_trigger_bar: int = 650
    guard_weight: float = 0.15
    guard_take_profit_bps: float = 35.0
    guard_stop_loss_bps: float = -90.0
    guard_time_cap_bars: int = 30

    reentry_cooldown_bars: int = 6
    slippage_margin_bps: int = 60
    slippage_min_bps: int = 65
    slippage_max_bps: int = 400


@dataclass
class PositionTracker:
    """Mutable causal state for active position lifecycle and cooldowns."""

    active_mode: str = ""
    lot_count: int = 0
    high_water_close: float = 0.0
    latest_buy_px: float = 0.0
    opened_at_bar: int = -1
    unlock_bar: int = -1
    total_fills: int = 0
    latest_order_bar: int = -20

    def reset_flat(self, current_bar: int, cooldown: int) -> None:
        self.active_mode = ""
        self.lot_count = 0
        self.high_water_close = 0.0
        self.latest_buy_px = 0.0
        self.unlock_bar = current_bar + cooldown


class IndicatorEngine:
    """Strictly causal running EMA, ATR (bps), and Wilder RSI calculator."""

    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.count = 0
        self.fast_ema = 0.0
        self.slow_ema = 0.0
        self.prev_slow_ema = 0.0
        self.anchor_ema = 0.0
        self.prev_anchor_ema = 0.0
        self.vol_bps = 10.0
        self.gain_ema = 0.0
        self.loss_ema = 0.0
        self.rsi_val = 50.0
        self.last_close = 0.0

        self._k_fast = 2.0 / (cfg.fast_span + 1.0)
        self._k_slow = 2.0 / (cfg.slow_span + 1.0)
        self._k_anchor = 2.0 / (cfg.anchor_span + 1.0)
        self._k_atr = 2.0 / (cfg.atr_span + 1.0)

    def push_bar(self, bar: dict, scale_div: float) -> tuple[float, float, float]:
        """Update indicators from a new closed bar and return (open, close, prior_close)."""
        open_px = int(bar["o"]) / scale_div
        high_px = int(bar["h"]) / scale_div
        low_px = int(bar["l"]) / scale_div
        close_px = int(bar["c"]) / scale_div
        hlc3 = (high_px + low_px + close_px) / 3.0

        if self.count == 0:
            self.fast_ema = close_px
            self.slow_ema = close_px
            self.prev_slow_ema = close_px
            self.anchor_ema = hlc3
            self.prev_anchor_ema = hlc3
            self.vol_bps = max(5.0, (high_px - low_px) / close_px * 10_000.0) if close_px > 0.0 else 10.0
            prior_close = close_px
            self.last_close = close_px
            self.count += 1
            return open_px, close_px, prior_close

        prior_close = self.last_close
        self.prev_slow_ema = self.slow_ema
        self.prev_anchor_ema = self.anchor_ema

        self.fast_ema += self._k_fast * (close_px - self.fast_ema)
        self.slow_ema += self._k_slow * (close_px - self.slow_ema)
        self.anchor_ema += self._k_anchor * (hlc3 - self.anchor_ema)

        true_range = max(high_px - low_px, abs(high_px - prior_close), abs(low_px - prior_close))
        tr_in_bps = (true_range / prior_close * 10_000.0) if prior_close > 0.0 else 10.0
        self.vol_bps += self._k_atr * (tr_in_bps - self.vol_bps)

        self._step_rsi(close_px - prior_close)
        self.last_close = close_px
        self.count += 1
        return open_px, close_px, prior_close

    def _step_rsi(self, change: float) -> None:
        span = float(self.cfg.rsi_span)
        up = max(change, 0.0)
        down = max(-change, 0.0)
        if self.count <= self.cfg.rsi_span:
            self.gain_ema += up / span
            self.loss_ema += down / span
        elif self.count > self.cfg.rsi_span:
            self.gain_ema = (self.gain_ema * (span - 1.0) + up) / span
            self.loss_ema = (self.loss_ema * (span - 1.0) + down) / span

        if self.count >= self.cfg.rsi_span:
            self.rsi_val = 100.0 if self.loss_ema <= 1e-12 else 100.0 - (100.0 / (1.0 + self.gain_ema / self.loss_ema))


class PyramidTrader:
    """Deterministic cbBTC/USDC strategy combining trend pyramiding and dip guard."""

    def __init__(self, cfg: StrategyConfig | None = None) -> None:
        self.cfg = cfg or StrategyConfig()
        self.ind = IndicatorEngine(self.cfg)
        self.pos = PositionTracker()
        self.ticker = ""
        self.px_divisor = 100_000.0
        self.quote_base = 1_000_000

    def on_hello(self, state: makefun_bars.BarsState) -> None:
        """Initialize symbol metadata and scaling from hello packet."""
        first_sym = next(iter(state.symbols))
        self.ticker = first_sym
        self.px_divisor = float(10 ** state.symbols[first_sym]["price_scale"])
        self.quote_base = 10 ** state.hello["capital"]["quote_scale"]

    def _slippage_cap(self, state: makefun_bars.BarsState, quote_amt: int) -> int:
        est_imp = state.impact_bps(self.ticker, quote_amt) or 0
        padded = est_imp + self.cfg.slippage_margin_bps
        return max(self.cfg.slippage_min_bps, min(self.cfg.slippage_max_bps, padded))

    def _submit_buy(self, state: makefun_bars.BarsState, weight: float, px: float) -> list[dict]:
        headroom = state.weight_room(self.ticker)
        usable_cash = (state.cash * 995) // 1000
        notional = min(int(state.equity * weight), usable_cash, headroom)
        if notional < 2 * self.quote_base:
            return []
        self.pos.latest_order_bar = self.ind.count
        self.pos.latest_buy_px = px
        slip = self._slippage_cap(state, notional)
        return [{"side": "buy", "symbol": self.ticker, "notional_quote_units": notional, "max_slippage_bps": slip}]

    def _submit_exit(self, state: makefun_bars.BarsState, units: int) -> list[dict]:
        if units <= 0:
            return []
        mark_val = state.value(self.ticker, units)
        self.pos.latest_order_bar = self.ind.count
        slip = self._slippage_cap(state, mark_val)
        return [{"side": "sell", "symbol": self.ticker, "qty": units, "max_slippage_bps": slip}]

    def _sync_fills(self, fills: list[dict]) -> None:
        for item in fills:
            client_id = str(item.get("client_id") or "")
            if client_id.startswith("_") or item.get("status") != "filled":
                continue
            self.pos.total_fills += 1
            if item.get("side") == "buy":
                self.pos.lot_count += 1
            elif item.get("side") == "sell":
                self.pos.reset_flat(self.ind.count, self.cfg.reentry_cooldown_bars)

    def _open_branch(self, state: makefun_bars.BarsState, branch: str, weight: float, px: float) -> list[dict]:
        placed = self._submit_buy(state, weight, px)
        if placed:
            self.pos.active_mode = branch
            self.pos.lot_count = 0
            self.pos.high_water_close = px
            self.pos.opened_at_bar = self.ind.count
        return placed

    def _manage_active(
        self, state: makefun_bars.BarsState, units: int, cost_basis: int, close_px: float
    ) -> list[dict]:
        self.pos.high_water_close = max(self.pos.high_water_close, close_px)
        current_val = state.value(self.ticker, units)
        ret_bps = ((current_val - cost_basis) / cost_basis * 10_000.0) if cost_basis > 0 else 0.0
        hwc = self.pos.high_water_close
        retrace_bps = ((hwc - close_px) / hwc * 10_000.0) if hwc > 0.0 else 0.0
        bars_held = self.ind.count - self.pos.opened_at_bar

        if self.pos.active_mode == "trend":
            trail_stop_bps = max(
                self.cfg.trail_floor_bps,
                min(self.cfg.trail_ceiling_bps, self.ind.vol_bps * self.cfg.trail_atr_factor),
            )
            broken = (
                close_px < self.ind.anchor_ema * self.cfg.break_anchor_mult
                and self.ind.fast_ema < self.ind.slow_ema * self.cfg.break_ema_mult
                and bars_held >= self.cfg.break_min_hold
            )
            trailed_out = retrace_bps >= trail_stop_bps and close_px < self.ind.fast_ema
            if ret_bps <= self.cfg.trend_stop_bps or trailed_out or broken:
                return self._submit_exit(state, units)

            last_px = self.pos.latest_buy_px
            step_gain_bps = ((close_px - last_px) / last_px * 10_000.0) if last_px > 0.0 else 0.0
            add_signal = (
                self.pos.lot_count < self.cfg.trend_max_lots
                and ret_bps >= self.cfg.scale_min_pnl_bps
                and step_gain_bps >= self.cfg.scale_min_step_bps
                and self.ind.fast_ema > self.ind.slow_ema
                and close_px > self.ind.fast_ema
                and (self.ind.count - self.pos.latest_order_bar) >= self.cfg.scale_min_gap_bars
            )
            if add_signal:
                return self._submit_buy(state, self.cfg.trend_scale_weight, close_px)
            return list()

        if self.pos.active_mode == "dip":
            exit_dip = (
                ret_bps >= self.cfg.dip_take_profit_bps
                or ret_bps <= self.cfg.dip_stop_loss_bps
                or bars_held >= self.cfg.dip_time_cap_bars
            )
            return self._submit_exit(state, units) if exit_dip else list()

        if self.pos.active_mode == "probe":
            exit_probe = (
                ret_bps >= self.cfg.guard_take_profit_bps
                or ret_bps <= self.cfg.guard_stop_loss_bps
                or bars_held >= self.cfg.guard_time_cap_bars
            )
            return self._submit_exit(state, units) if exit_probe else list()

        return list()

    def _scan_entries(
        self, state: makefun_bars.BarsState, open_px: float, close_px: float, prior_close: float
    ) -> list[dict]:
        if self.ind.count < self.pos.unlock_bar:
            return list()

        bull_aligned = (
            self.ind.fast_ema > self.ind.slow_ema
            and self.ind.slow_ema >= self.ind.prev_slow_ema
            and close_px > self.ind.slow_ema
            and close_px > self.ind.anchor_ema
            and self.ind.vol_bps <= self.cfg.trend_atr_cap_bps
        )
        if bull_aligned:
            return self._open_branch(state, "trend", self.cfg.trend_probe_weight, close_px)

        fast_gap_bps = ((close_px - self.ind.fast_ema) / self.ind.fast_ema * 10_000.0) if self.ind.fast_ema > 0.0 else 0.0
        dip_rebound = (
            self.ind.rsi_val <= self.cfg.dip_rsi_cap
            and fast_gap_bps <= self.cfg.dip_stretch_bps
            and (close_px > open_px or close_px > prior_close)
        )
        if dip_rebound:
            return self._open_branch(state, "dip", self.cfg.dip_weight, close_px)

        if self.pos.total_fills == 0 and self.ind.count >= self.cfg.guard_trigger_bar:
            return self._open_branch(state, "probe", self.cfg.guard_weight, close_px)

        return list()

    def on_batch(self, state: makefun_bars.BarsState, batch: dict) -> list[dict]:
        """Process batch fills and latest bar to emit causal orders."""
        self._sync_fills(batch.get("fills", []))
        latest_bar = state.latest.get(self.ticker)
        if latest_bar is None:
            return list()

        open_px, close_px, prior_close = self.ind.push_bar(latest_bar, self.px_divisor)
        if state.warming_up or self.ind.count < self.cfg.warmup_min_bars:
            return list()

        holding = state.positions.get(self.ticker)
        units = holding.qty if holding else 0
        cost_basis = holding.cost if holding else 0
        if units > 0:
            return self._manage_active(state, units, cost_basis, close_px)

        return self._scan_entries(state, open_px, close_px, prior_close)


def run_bot() -> None:
    bot = PyramidTrader()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    run_bot()
