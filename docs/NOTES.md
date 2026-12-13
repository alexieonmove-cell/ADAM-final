# ADAM V7 Notes

## Resolved Spec Clarifications
- **Swing Rejection T1 (1.5R) vs T2 (opposite value edge)**: Skipping narrow-VA swings when `T2` is not strictly beyond `T1` is intentional.
- **`BOTH_EDGES_HIT` while unfrozen**: Stay unfrozen (`is_frozen = False`) and return `Reject("BOTH_EDGES_HIT")`.
- **Acceptance Limit fills**: Buy Limit fills on `Ask <= entry` (`ask_low <= entry` in `price=BA` backtest); Sell Limit fills on `Bid >= entry` (`bid_high >= entry`).
- **MT5 two-leg comments**: Use `V7_sc1_<epoch>` / `V7_sc2_<epoch>` (scalp) and `V7_sw1_<epoch>` / `V7_sw2_<epoch>` (swing) (17 chars, under the 25-char MT5 limit), paired with local atomic state tracking to survive broker comment overwrites.
- **Phase 4 env note**: Recreate `.venv` on Python 3.13 or 3.14 before `pip install MetaTrader5` (PyPI `MetaTrader5` does not publish Python 3.15 wheels).
