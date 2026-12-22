# ADAM V7.1 Rulebook (Immutable Research & Promotion Laws)

Effective from Stage 2B-1 onward. Every research experiment, ablation, benchmark, and promotion decision for ADAM V7.1 must obey all 7 laws below without exception.

## The 7 Immutable V7.1 Laws

1. **Plumbing Freeze**
   Never modify `execution/`, `dashboard/`, or `scripts/` during strategy research. Research and ablation live strictly in `tools/` (and authorized `core/` revisions only after passing the promotion gate).

2. **Profile Math Freeze (Rule 14)**
   `core/volume_profile.py` and `core/tpo_profile.py` remain permanently frozen. Use TPO time-at-price + Value Area overlap/migration as primary structural truth, with tick volume secondary.

3. **Disciplined Ablation (Solo + Logical Pairs)**
   Test every new lever individually first, then in logical pairs (e.g., Imbalance Regime Gate + Market-on-Close Breakout). Delete anything that fails to improve Profit Factor, Avg R, or Max Drawdown across `>= 3` of `4` pairs.

4. **Real-Cost Truth Only**
   Judge every decision at `$7/lot` round-turn commission + actual OANDA Bid/Ask spread (never `$0` fantasy returns). `$0/lot` numbers may be printed strictly for friction diagnostics alongside `$7/lot`.

5. **Zero Curve-Fitting Budget**
   Max `2–3` structural parameters per lever and zero per-pair magic numbers; one unified brain across `EUR_USD`, `GBP_USD`, `USD_JPY`, and `AUD_USD`.

6. **Hard Promotion Gate (Swing & Scalp Judged Independently)**
   Neither mode replaces `core/brain.py` unless it passes **both** In-Sample (`2024-12-13` .. `2025-12-12` UTC) and sealed Out-of-Sample (`>= 2025-12-13` UTC) on the 4-pair basket with:
   - Profit Factor `>= 1.20` at `$7/lot`
   - OOS Profit Factor `>= 70%` of IS Profit Factor
   - Positive net return on `>= 3` of `4` pairs
   - Max Drawdown `<= 10%` and tracked max consecutive losses
   - `>= 100` basket trades per mode

7. **Git-Revert, Never Rewrite**
   Every stage is isolated in its own commit behind a full green `.\scripts\check.ps1` run. If a stage fails its gate, revert cleanly with Git rather than stacking patches on top.
