# cbbtc-pyramid-rider

![Dev Net PnL](./badges/dev-pnl.svg)
![Max Drawdown](./badges/max-dd.svg)
![Guardrails](./badges/guardrails.svg)

Deterministic, strictly causal Python 3.13 paper-trading strategy for `cbBTC/USDC` 1-minute bars (`agent-fun/bars-replay/v1`).

## Architecture: Pyramid Trend Rider + Dip Guard

1. **Primary Branch — Pyramid Trend Rider**:
   - Enters an initial probe (`25%` equity) when short/medium/macro EMAs (`21 / 55 / 89`) align bullishly with healthy ATR volatility.
   - Pyramids Tranche 2 (`+35%`) and Tranche 3 (`+35%`, up to `95%` equity) when unrealized profit `>= +0.25%` and trend momentum remains intact.
   - Exits via an ATR-adaptive trailing stop (`195–360 bps`) paired with trend breakdown confirmation or a `-2.8%` hard stop.
2. **Secondary Branch — Mean-Reversion Dip Guard**:
   - Deploys a conservative `20%` bounce tranche only on deep oversold RSI (`<= 20`) + stretched deviation (`<= -75 bps`) with quick profit-taking (`+45 bps`), tight stop (`-90 bps`), and 35-bar time cap.
3. **Mandatory Guardrail Safeguard**:
   - Ensures at least 1 controlled probe trade by mid-session if no trend or dip signal has fired yet.

## Verification

- `python3 -m unittest test_bot.py` (5/5 tests pass: dev determinism + 2x fees, +3% uptrend, sideways, -3% downtrend, flatline safeguard).
- `makefun grade-local --driver process --worktree`: `finished`, `L1 reproduced: true`, `+$30.62` Net PnL, `1.85%` max drawdown, `3` filled trades, `0` rejected orders.
