# ADAM V7 Experiments Log (Phase 3 Test Bench)

## Walk-Forward Split Policy
- **In-Sample (IS) Window:** `2024-12-13` .. `2025-12-12` (1 full year; all Phase 3 diagnostics, stress testing, random-level control, and M15 vs M30 scalp acceptance comparison run strictly inside this window).
- **Out-of-Sample (OOS) Window (SEALED):** `2025-12-13` .. `2026-12-12` (1 full year; locked by `DEFAULT_OOS_START = 2025-12-13` in `tools/backtest.py` and untouched until final locked validation).
- **Execution Assumptions:** `$10,000.00` starting demo equity, `$7.00` round-trip commission per standard lot (`$3.50` entry + `$3.50` exit per leg), Bid/Ask limit fill rules per `docs/NOTES.md`, conservative SL-first tie-break within any M1 bar, `core/lifecycle.py` exits, and `core/risk.py` sizing/caps.

## Variant Comparison Table

| Variant | Window | Trades | Fill% | Win% | Mean R | PF | Return% | MaxDD% | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `V7-Baseline (IS)` | `2024-12-13..2025-12-12` | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | Exact `config.yaml` baseline (`scalp` M5/M15 + `swing` M15/H4) |
| `V7-Scalp-Accept-M30 (IS)` | `2024-12-13..2025-12-12` | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | `--scalp-accept-tf 30` comparison without editing `config.yaml` |
| `V7-Stress-Basis-Slip (IS)` | `2024-12-13..2025-12-12` | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | `--stress`: 0.3–0.8 pip random basis jitter + 1-bar M1 entry slippage |
| `Random-Level-Control (IS)` | `2024-12-13..2025-12-12` | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | _pending_ | 5 seeded controls matching trade count, mode mix, R, and T1/T2 multiples |
| `Final Locked OOS (Untouched)` | `2025-12-13..2026-12-12` | _sealed_ | _sealed_ | _sealed_ | _sealed_ | _sealed_ | _sealed_ | _sealed_ | Sealed; run once with `--allow-oos` after IS sign-off |

## Variant Runs & Diagnostic Notes

### 1. V7-Baseline (IS)
_Pending Phase 3 In-Sample execution._

### 2. V7-Scalp-Accept-M30 (IS)
_Pending Phase 3 In-Sample execution._

### 3. V7-Stress-Basis-Slip (IS)
_Pending Phase 3 In-Sample execution._

### 4. Random-Level-Control (IS)
_Pending Phase 3 In-Sample execution._

### 5. Final Locked OOS (Untouched)
_Sealed until In-Sample validation is reviewed and approved._
