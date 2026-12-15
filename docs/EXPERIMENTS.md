# ADAM V7 Experiments Log (Phase 3 Test Bench)

## Walk-Forward Split Policy
- **In-Sample (IS) Window:** `2024-12-13` .. `2025-12-12` (1 full year; `370,491` M1 Bid/Ask bars, `0` corrupt files; all Phase 3 diagnostics, stress testing, random-level control, and M15 vs M30 scalp acceptance comparison run strictly inside this window).
- **Out-of-Sample (OOS) Window (SEALED):** `2025-12-13` .. `2026-12-12` (1 full year; locked by `DEFAULT_OOS_START = 2025-12-13` in `tools/backtest.py` and untouched prior to Pre-OOS lock commit).
- **Execution Assumptions:** `$10,000.00` starting demo equity, `$7.00` default round-trip commission per standard lot (`$3.50` entry + `$3.50` exit per leg), Bid/Ask limit fill rules per `docs/NOTES.md`, conservative SL-first tie-break within any M1 bar, `core/lifecycle.py` exits, and `core/risk.py` sizing/caps.

## In-Sample Variant Comparison Table (`2024-12-13 .. 2025-12-12`)

| Variant | Window | Trades | Fill% | Win% | Mean R | PF | Return% | MaxDD% | Notes |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `Run A: V7-Baseline (IS)` | `2024-12-13..2025-12-12` | 217 | 49.5% | 36.9% | -0.137 | 1.01 | +0.16% | 6.23% | Exact `config.yaml` baseline (`scalp` M5/M15 + `swing` M15/H4); `net=$+16.01`, `totalR=-29.81` |
| `Run B: V7-Stress-Basis-Slip (IS)` | `2024-12-13..2025-12-12` | 218 | 49.9% | 35.8% | -0.166 | 0.93 | -1.90% | 7.64% | `--stress` (`seed=42`, 0.3–0.8p basis jitter + 1-bar M1 slippage); `net=$-189.83`, `totalR=-36.29` |
| `Run C: Random-Level-Control (IS)` | `2024-12-13..2025-12-12` | 217 | 100.0% | 37.0% ± 1.6% | -0.185 ± 0.009 | 0.74 ± 0.03 | -7.70% ± 0.97% | 9.70% ± 1.68% | 5 seeded controls (`1000..1004`) matching Run A count, mode mix, R, and T1/T2 multiples |
| `Standalone Scalp-Only (M15, IS)` | `2024-12-13..2025-12-12` | 146 | 43.1% | 32.2% | -0.289 | 0.65 | -5.16% | 5.89% | `--mode scalp` (`accept_tf_min=15`); `net=$-516.06`, `totalR=-42.17` |
| `Run D: V7-Scalp-Accept-M30 (IS)` | `2024-12-13..2025-12-12` | 112 | 45.9% | 27.7% | -0.449 | 0.44 | -6.92% | 7.54% | `--mode scalp --scalp-accept-tf 30`; `net=$-692.32`, `totalR=-50.31` (worse than M15) |
| `Final Locked OOS` | `2025-12-13..2026-12-12` | 59 | 75.6% | 35.6% | -0.252 | 0.54 | -6.24% | 7.57% | **FAIL** — `$0/lot`: `-$624.19`; `$7/lot`: `-0.307R`, `PF 0.49`, `-7.26%`, `-$726.41` |

---

## In-Sample Diagnostic Findings (`Run A: V7-Baseline`)

### Funnel, Risk Rejects, Cancellations, & Exits
- **Funnel:** `ideas=1203` (`946` scalp, `257` swing) | `risk_rej=765` | `placed=438` | `filled=217 (49.5%)` | `cancelled=221`
- **Avg Win / Loss R:** `+1.362R / -1.013R`
- **Risk Rejects (`765`):** `SPREAD_TOO_WIDE`: `762`, `CURRENCY_CAP`: `3`
- **Limit Cancellations (`221`):** `LIMIT_T1_RUNAWAY`: `154`, `LIMIT_VA_UNFROZEN`: `49`, `LIMIT_TTL_EXPIRED`: `18`
- **Exit Reasons (`217`):** `SL`: `126`, `TP_T1+TP_T2`: `30`, `TP_T1+MAX_HOLD`: `21`, `MAX_HOLD`: `16`, `TP_T1+SL`: `14`, `WEEKEND_FLAT`: `9`, `TP_T1+WEEKEND_FLAT`: `1`

### 1D Diagnostic Slices (Run A)
- **Mode:** `scalp` (`145` trades, `32.4%` win, `-0.283R`, `PF 0.67`, `-$496.84`) vs `swing` (`72` trades, `45.8%` win, `+0.156R`, `PF 1.40`, `+$512.85`).
- **Setup:** `rejection` (`121` trades, `38.0%` win, `-0.106R`, `PF 1.05`, `+$102.94`) vs `acceptance` (`96` trades, `35.4%` win, `-0.177R`, `PF 0.91`, `-$86.93`).
- **Volume Bucket (`raw_rel_volume`):** `<1.0` (`18` trades, `-0.175R`, `-$66.39`), `1.0-1.2` (`19` trades, `-0.346R`, `-$140.53`), `>=1.2` (`180` trades, `-0.112R`, `PF 1.10`, `+$222.93`).
- **Session:** `Asia (00-07)` (`52` trades, `28.8%`, `-0.408R`, `PF 0.46`, `-$337.68`), `London (07-13)` (`76` trades, `42.1%`, `+0.050R`, `PF 1.47`, `+$429.56`), `NY (13-21)` (`89` trades, `37.1%`, `-0.139R`, `PF 0.94`, `-$75.87`), `Late (21-24)` (`0` trades).
- **Score Bucket:** `70-79` (`143` trades, `31.5%`, `-0.299R`, `PF 0.65`, `-$590.18`), `80-89` (`45` trades, `40.0%`, `-0.015R`, `PF 1.11`, `+$78.69`), `90-100` (`29` trades, `58.6%`, `+0.472R`, `PF 2.33`, `+$527.51`).

### 2D Cross-Tabs on Run A Executed Trades
- **`mode × setup`:**
  - `scalp/rejection`: `52` trades | `30.8%` win | `-0.373R` mean (`-19.41R`) | `PF 0.57` | `-$260.86`
  - `scalp/acceptance`: `93` trades | `33.3%` win | `-0.233R` mean (`-21.67R`) | `PF 0.74` | `-$235.98`
  - `swing/rejection`: `69` trades | `43.5%` win | `+0.096R` mean (`+6.63R`) | `PF 1.29` | `+$363.80`
  - `swing/acceptance`: `3` trades | `100.0%` win | `+1.545R` mean (`+4.63R`) | `PF inf` | `+$149.04`
- **`mode × score_bucket`:**
  - `scalp/70-79`: `111` trades | `29.7%` win | `-0.386R` (`-42.87R`) | `PF 0.49` | `-$571.79`
  - `scalp/80-89`: `20` trades | `35.0%` win | `-0.177R` (`-3.55R`) | `PF 0.75` | `-$61.44`
  - `scalp/90-100`: `14` trades | `50.0%` win | `+0.382R` (`+5.35R`) | `PF 1.92` | `+$136.39`
  - `swing/70-79`: `32` trades | `37.5%` win | `+0.002R` (`+0.05R`) | `PF 0.97` | `-$18.40`
  - `swing/80-89`: `25` trades | `44.0%` win | `+0.115R` (`+2.87R`) | `PF 1.31` | `+$140.13`
  - `swing/90-100`: `15` trades | `66.7%` win | `+0.556R` (`+8.34R`) | `PF 2.57` | `+$391.12`
- **`setup × score_bucket`:**
  - `rejection/70-79`: `63` trades | `30.2%` win | `-0.321R` (`-20.24R`) | `PF 0.64` | `-$333.26`
  - `rejection/80-89`: `35` trades | `37.1%` win | `-0.085R` (`-2.97R`) | `PF 0.98` | `-$9.19`
  - `rejection/90-100`: `23` trades | `60.9%` win | `+0.453R` (`+10.43R`) | `PF 2.26` | `+$445.40`
  - `acceptance/70-79`: `80` trades | `32.5%` win | `-0.282R` (`-22.59R`) | `PF 0.67` | `-$256.92`
  - `acceptance/80-89`: `10` trades | `50.0%` win | `+0.229R` (`+2.29R`) | `PF 1.84` | `+$87.88`
  - `acceptance/90-100`: `6` trades | `50.0%` win | `+0.544R` (`+3.26R`) | `PF 2.86` | `+$82.11`

### Individual Score Factor Predictive Power (Run A Executed Trades)
| Factor | Value `0.0` | Value `0.5` | Value `1.0` |
|---|---|---|---|
| `value` | `1` trd, `100.0%`, `+0.223R`, `+$4.69` | `12` trd, `33.3%`, `-0.453R`, `PF 0.33`, `-$115.65` | `204` trd, `36.8%`, `-0.121R`, `PF 1.05`, `+$126.96` |
| `poc` | `48` trd, `33.3%`, `-0.221R`, `PF 0.80`, `-$92.41` | `11` trd, `18.2%`, `-0.702R`, `PF 0.13`, `-$168.86` | `158` trd, `39.2%`, `-0.073R`, `PF 1.13`, `+$277.28` |
| `agreement` | `73` trd, `27.4%`, `-0.320R`, `PF 0.74`, `-$266.35` | `38` trd, `50.0%`, `+0.138R`, `PF 1.36`, `+$173.34` | `106` trd, `38.7%`, `-0.110R`, `PF 1.09`, `+$109.02` |
| `participation` | `18` trd, `38.9%`, `-0.175R`, `PF 0.75`, `-$66.39` | `19` trd, `31.6%`, `-0.346R`, `PF 0.48`, `-$140.53` | `180` trd, `37.2%`, `-0.112R`, `PF 1.10`, `+$222.93` |
| `cost_room` | `12` trd, `41.7%`, `-0.234R`, `PF 0.69`, `-$34.04` | `151` trd, `33.8%`, `-0.173R`, `PF 0.93`, `-$127.24` | `54` trd, `44.4%`, `-0.017R`, `PF 1.22`, `+$177.29` |

### OANDA `price=BA` Spread vs `$7/lot` Commission Double-Count Audit
- **Spread distribution across all `1,203` `OrderPlan` bars (pips):**
  - `scalp` (`946`): `min=1.40`, `p25=1.50`, `med=1.60`, `p75=1.70`, `p90=1.70`, `max=8.70`
  - `swing` (`257`): `min=1.40`, `p25=1.50`, `med=1.60`, `p75=1.70`, `p90=1.70`, `max=4.60`
- **Gross vs Commission vs Net (Run A):**
  - `scalp` (`145` trades, median `R = 9.80` pips): `Gross = -$321.28`, `Commission = $175.56`, `Net = -$496.84`
  - `swing` (`72` trades, median `R = 20.69` pips): `Gross = +$603.85`, `Commission = $91.00`, `Net = +$512.85`
- **Diagnosis:** OANDA `price=BA` quotes already bake execution markup into the `1.60` pip median Bid/Ask spread (and `max_spread_pips=1.5` already blocks `762` wide-spread bars). Charging an additional `$7/lot` ECN commission double-counts spread cost, whereas Scalp's smaller `9.80` pip median stop leaves negative gross edge (`-$321.28`) while Swing (`20.69` pip median stop) is strongly positive (`+$603.85` gross / `+$512.85` net).

### Cached-Stream In-Sample Counterfactuals (`2024-12-13 .. 2025-12-12`)
| Configuration | Trades | Win% | Mean R | Total R | PF | Return% | MaxDD% | Stress (`seed=42`) Ret% / PF / Mean R | Random Ctrl Mean R / Ret% (5 seeds) |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| `(1) Baseline ($0 comm)` | 217 | 37.3% | -0.073 | -15.87 | 1.10 | +2.71% | 4.44% | +1.10% / 1.04 / -0.102 | -0.121 ± 0.009 / -5.17% ± 1.03% |
| `(2a) Swing-Only (t=70, $7 comm)` | 73 | 45.2% | +0.140 | +10.24 | 1.36 | +4.77% | 3.50% | +4.31% / 1.32 / +0.123 | -0.221 ± 0.176 / -5.71% ± 4.15% |
| `(2b) Swing-Only (t=70, $0 comm)` | 73 | 45.2% | +0.177 | +12.90 | 1.45 | +5.78% | 3.35% | +5.42% / 1.41 / +0.159 | -0.184 ± 0.176 / -4.83% ± 4.17% |
| `(3a) Both Modes (t=80, $7 comm)` | 75 | 46.7% | +0.160 | +11.99 | 1.59 | +5.60% | 2.83% | +5.06% / 1.53 / +0.131 | -0.146 ± 0.175 / -3.16% ± 4.53% |
| `(3b) Both Modes (t=80, $0 comm)` | 75 | 46.7% | +0.206 | +15.42 | 1.71 | +6.42% | 2.68% | +5.93% / 1.65 / +0.177 | -0.101 ± 0.175 / -2.33% ± 4.59% |
| `(4a) Swing-Only (t=80, $7 comm)` | 41 | 51.2% | +0.249 | +10.19 | 1.79 | +4.76% | 2.19% | +4.80% / 1.80 / +0.250 | -0.128 ± 0.098 / -1.27% ± 0.89% |
| `(4b) Swing-Only (t=80, $0 comm)` | 41 | 51.2% | +0.277 | +11.36 | 1.89 | +5.19% | 2.10% | +5.22% / 1.90 / +0.278 | -0.099 ± 0.098 / -0.84% ± 0.89% |
| `(5) Baseline max_sp=2.0 ($0 comm)` | 521 | 36.9% | -0.098 | -51.09 | 0.91 | -5.37% | 10.55% | -7.74% / 0.88 / -0.118 | -0.126 ± 0.059 / -10.63% ± 8.04% |

*(Note: `threshold=80` counterfactuals filter inside `risk.approve` on the saved `threshold=70` stream without recomputing `brain.evaluate`, so prior `70-79` trades in the stream reflect consumed frozen-episode `attempts`; widening `max_spread_pips` to `2.0` degrades performance to `PF 0.91`, `-5.37%`.)*

---

## Locked Pre-OOS Candidate & Pass/Fail Gate

*Committed BEFORE unsealing OOS (`2025-12-13 .. 2026-12-12`).*

- **Candidate:** `EUR_USD`, **Swing-Only (`--mode swing`)**, `score.threshold = 70`, default `config.yaml` Swing parameters unchanged (`500` M15 bars / `H4` acceptance, `max_spread_pips = 1.5`).
- **Cost Basis:** Report **BOTH** `$0/lot` (realistic OANDA `price=BA` spread-only pricing) and `$7/lot` (harsh ECN double-cost stress floor).
- **Pass Gate (ALL must hold on OOS `2025-12-13 .. 2026-12-12`):**
  1. Positive `Mean R` and `Net Return` at `$0/lot` with `PF >= 1.15`.
  2. Beats the 5-seed Random-Level Control on the same OOS window.
  3. Survives `0.3–0.8 pip` basis jitter + `1-bar` market slippage stress (`PF > 1.05` at `$0/lot`).
  4. `MaxDD <= 10%`.

---

### Final Locked OOS Results (`2025-12-13 .. 2026-12-12`)

**Verdict: FAIL — Phase 4 paused; EUR_USD 2025-12-13..2026-12-12 is now spent/unsealed.**

#### Sealed OOS Variant Comparison (`EUR_USD`, `--mode swing`, `--allow-oos`)

| Variant | Ideas | Risk Rejects | Placed | Filled (Fill%) | Trades | Win% | Mean R | Total R | PF | Net PnL | Return% | MaxDD% |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `$0` Baseline | 226 | 148 | 78 | 59 (75.6%) | 59 | 35.6% | -0.252 | -14.87 | 0.54 | -$624.19 | -6.24% | 7.57% |
| `$7` Baseline | 226 | 148 | 78 | 59 (75.6%) | 59 | 35.6% | -0.307 | -18.13 | 0.49 | -$726.41 | -7.26% | 8.10% |
| `$0` Stress (`seed=42`, 0.3–0.8p, 1-bar) | 226 | 148 | 78 | 59 (75.6%) | 59 | 35.6% | -0.197 | -11.65 | 0.59 | -$549.09 | -5.49% | 6.74% |
| `$7` Stress (`seed=42`, 0.3–0.8p, 1-bar) | 226 | 148 | 78 | 59 (75.6%) | 59 | 35.6% | -0.253 | -14.91 | 0.53 | -$656.23 | -6.56% | 7.31% |
| `$0` Random Control (`5 seeds x 59`) | 59 | 0 | 59 | 59 (100.0%) | 59 | 36.9% ± 4.4% | -0.158 ± 0.123 | -9.30 *(mean)* | 0.78 ± 0.20 | -$281.97 *(mean)* | -2.82% ± 2.70% | 5.14% ± 1.45% |
| `$7` Random Control (`5 seeds x 59`) | 59 | 0 | 59 | 59 (100.0%) | 59 | 36.9% ± 4.4% | -0.213 ± 0.123 | -12.56 *(mean)* | 0.70 ± 0.18 | -$395.33 *(mean)* | -3.95% ± 2.68% | 5.92% ± 1.78% |

#### Sealed OOS Diagnostic Slices (`$0/lot` & `$7/lot` Baseline)

- **Avg Win / Loss R:** `$0/lot`: `+1.063R / -0.979R` | `$7/lot`: `+1.008R / -1.034R`
- **Risk Rejects (`148`, identical):** `SPREAD_TOO_WIDE`: `148`
- **Limit Cancellations (`19`, identical):** `LIMIT_T1_RUNAWAY`: `17`, `LIMIT_TTL_EXPIRED`: `1`, `LIMIT_VA_UNFROZEN`: `1`
- **Exit Reasons (`59` Baseline identical; Stress shifts 1 `SL` -> `TP_T1+TP_T2`):** `SL`: `37`, `TP_T1+SL`: `8`, `TP_T1+TP_T2`: `8`, `TP_T1+WEEKEND_FLAT`: `3`, `WEEKEND_FLAT`: `2`, `TP_T1+MAX_HOLD`: `1`

**Rejection vs Acceptance:**

| Cost Basis | Setup | Trades | Win% | Mean R | Total R | PF | Net PnL |
|---|---|---:|---:|---:|---:|---:|---:|
| `$0/lot` | `rejection` | 57 | 36.8% | -0.226 | -12.87 | 0.56 | -$576.87 |
| `$0/lot` | `acceptance` | 2 | 0.0% | -1.000 | -2.00 | 0.00 | -$47.32 |
| `$7/lot` | `rejection` | 57 | 36.8% | -0.281 | -16.01 | 0.50 | -$676.29 |
| `$7/lot` | `acceptance` | 2 | 0.0% | -1.059 | -2.12 | 0.00 | -$50.12 |

**Score Buckets (`70-79`, `80-89`, `90-100`):**

| Cost Basis | Score Bucket | Trades | Win% | Mean R | Total R | PF | Net PnL |
|---|---|---:|---:|---:|---:|---:|---:|
| `$0/lot` | `70-79` | 27 | 44.4% | -0.136 | -3.68 | 0.74 | -$100.90 |
| `$0/lot` | `80-89` | 17 | 41.2% | -0.036 | -0.61 | 0.89 | -$39.91 |
| `$0/lot` | `90-100` | 15 | 13.3% | -0.705 | -10.58 | 0.19 | -$483.38 |
| `$7/lot` | `70-79` | 27 | 44.4% | -0.199 | -5.36 | 0.66 | -$141.41 |
| `$7/lot` | `80-89` | 17 | 41.2% | -0.090 | -1.53 | 0.80 | -$75.47 |
| `$7/lot` | `90-100` | 15 | 13.3% | -0.750 | -11.24 | 0.17 | -$509.53 |

#### Gate Evaluation

- Gate 1 (`$0/lot` positive Mean R / Net Return and `PF >= 1.15`): **FAIL** (`Mean R = -0.252`, `Net = -$624.19`, `PF = 0.54`).
- Gate 2 (Beats 5-seed Random-Level Control): **FAIL** (Control `$0/lot`: `-0.158R ± 0.123R`, `PF = 0.78 ± 0.20`, `-2.82% ± 2.70%`).
- Gate 3 (Survives basis + 1-bar slippage stress with `PF > 1.05` at `$0/lot`): **FAIL** (`PF = 0.59`, `Mean R = -0.197`).
- Gate 4 (`MaxDD <= 10%`): **PASS** (`7.57%` at `$0/lot`, `8.10%` at `$7/lot`).
