# ADAM V7 Architecture

## 1. End-to-End Pipeline
`M1 Bid/Ask Feed` → `core/resample.py` → `Snapshot + BrainState` → `core/brain.py` → `(OrderPlan | Reject, next_BrainState)` → `core/risk.py` → `execution/mt5_worker.py`

Open positions and resting limits are checked on every closed decision bar via `core/lifecycle.py`. Both the offline backtester (`tools/backtest.py`) and live worker (`execution/mt5_worker.py`) execute the exact same `core/` code (`resample`, `brain`, `lifecycle`, `risk`).

```text
OANDA / MT5 M1 (Bid/Ask)
        │
        ▼
  core/resample.py   (strict 00:00 UTC aligned closed bars only)
        │
        ▼
Snapshot + BrainState
        │
        ├──► core/brain.py (auction → setups → scoring) ──► (OrderPlan | Reject, next_BrainState)
        │                                                            │
        │                                                            ▼
        │                                                       core/risk.py ──► SizedOrderPlan | Reject
        │                                                                                  │
        └──► core/lifecycle.py (max-hold, Friday flat, limit TTL / T1 invalidation) ───────┴──► execution/mt5_worker.py
```

### Package Boundaries
- **`core/`**: Pure Python standard library only (`tests/test_import_isolation.py` enforces zero OS, file I/O, network, system clock, YAML, or `MetaTrader5` imports). Modules communicate only via frozen dataclasses in `core/types.py`.
- **`execution/`**, **`tools/`**, **`dashboard/`**: Allowed to perform file I/O, config/env loading, network requests, and MT5 demo execution.

## 2. Pure State Transition Contract
`core/brain.py` is deterministic and side-effect free:

```python
(decision, next_state) = brain.evaluate(snapshot, prev_state, config)
```

`BrainState` is a frozen dataclass carrying `ref_profile`, `is_frozen`, `excursion_high`, `excursion_low`, `inside_close_count`, `outside_displace_count`, `attempts_vah`, `attempts_val`, `poc_history`, `prev_dev_profile`, and `last_bar_utc`. Because state transitions are pure, replay and live execution match bit-for-bit and recover cleanly from crashes using atomically persisted `BrainState`.

## 3. Bid-Canonical Pricing & Execution Prices
- Inside `core/`, all OHLC bars (`M1`, `M5`, `M15`, `M30`, `H4`) use **Bid** prices, with current `spread` (`ask_close - bid_close`) passed on `Snapshot`.
- `OrderPlan` emits exact execution prices:
  - **Long**: Entry at **Ask** (`bid + spread`); SL and TP evaluated on **Bid**.
  - **Short**: Entry at **Bid**; SL and TP evaluated on **Ask** (`bid + spread`).
- In `execution/mt5_worker.py`, live MT5 orders compute `basis = mt5_mid - oanda_mid`, abort with `BASIS_TOO_WIDE` if `abs(basis) > max_basis_pips`, otherwise shift entry/SL/TP by `basis` and validate MT5 spread against `max_spread_pips`.

## 4. MT5 Order Comment Idempotency (< 25 chars)
MT5 enforces a short order comment limit (`< 25` chars required by ADAM V7):
- Base scheme in brief: `V7_<mode>_<bar_close_epoch>` (19 chars for 10-digit UTC epoch).
- Two-leg scheme (per `docs/NOTES.md`): `V7_sc1_<epoch>` / `V7_sc2_<epoch>` for Scalp and `V7_sw1_<epoch>` / `V7_sw2_<epoch>` for Swing (**17 chars** for 10-digit epochs, `< 25` chars), paired with magic numbers (`7301` Swing, `7302` Scalp) and atomic local state persistence to survive broker-side comment overwrites.
