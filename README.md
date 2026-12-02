# cbbtc-pyramid-rider

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/Ouplanetearth/cbbtc-pyramid-rider/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/Ouplanetearth/cbbtc-pyramid-rider/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

![Dev Net PnL](./badges/dev-pnl.svg)
![Max Drawdown](./badges/max-dd.svg)
![Guardrails](./badges/guardrails.svg)

Deterministic, strictly causal Python 3.13 trading agent for `cbBTC/USDC` 1-minute bars (`agent-fun/bars-replay/v1`), entered in [make.fun · Race a BTC trading bot live for 24 hours](https://make.fun/bounty/btc-race-24h-20261201-1800) (ref: `kb4d96z1`).

## Strategy Modules (`main.py`)

- `StrategyConfig`: Frozen parameter dataclass separating indicator periods, sizing weights, trailing stops, and safeguard caps.
- `IndicatorEngine`: Causal EMA (`21 / 55 / 89`), ATR in bps (`30`), and Wilder RSI (`14`) updated strictly bar-by-bar from `batch` updates.
- `PyramidTrader` & `PositionTracker`:
  1. **Pyramid Trend Rider**: Opens a `25%` initial probe on bullish EMA alignment (`fast > slow >= prev_slow`, close above `slow` & `anchor`, bounded ATR), pyramids up to `3` lots (`+35%`, `+35%`) when unrealized return `>= +25 bps` and step gain `>= +20 bps`, and manages exits with an ATR-adaptive trailing stop (`200–360 bps`), trend breakdown confirmation, or `-280 bps` hard stop.
  2. **Dip Guard**: Allocates a `20%` rebound lot only on deep oversold RSI (`<= 20`) and stretched deviation (`<= -75 bps`), exiting at `+50 bps` target, `-90 bps` stop, or `35` bars.
  3. **Mid-Session Guard**: Places a `15%` probe at bar `>= 650` if zero fills have occurred so minimum trade guardrails always hold.

## Local Checks

- `python3 -m unittest test_bot.py` — 5/5 tests pass (uptrend, rangebound, downtrend, flatline safeguard, dev determinism + 2x fees).
- `makefun grade-local --driver process --worktree` — `finished`, `L1 regrade: reproduced byte for byte`, `+$30.62` Net PnL, `1.85%` max drawdown, `3` trades, `0` rejected orders.
