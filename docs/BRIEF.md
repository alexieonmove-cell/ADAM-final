# ADAM V7: Build Brief for Antigravity
Revision 5 (Final) · 13 December 2026 · Demo accounts only. Untested design.

## How to use this brief
Start a fresh Antigravity chat (Hydrogen, High Thinking) for each task. Paste this brief plus the single task instructions. Do one task at a time and stop. This brief is the single source of truth.

## Rules for the coding agent
1. Work only inside this project folder.
2. Do one task at a time, then stop. Paste the full output of `scripts/check.ps1`, make one Git commit per task, and tag each finished phase.
3. Each task lists the ONLY files it may create or edit. Before committing, run `git diff --name-only` (and `git status --short`), paste the output, and revert anything outside that list.
4. Make small, surgical edits. Never rewrite or refactor an existing passing file unless the task explicitly names it. If a change cannot stay small, stop and ask.
5. Write tests first. `scripts/check.ps1` must pass before every commit. Never delete, skip, weaken, or mock away a failing test.
6. When a test fails, fix the root cause, not the symptom. After two failed attempts, stop and report what you tried.
7. Add nothing outside this brief: no new indicators, filters, or features. If something looks missing, note it in `docs/NOTES.md` and stop.
8. `core/` is the isolated brain. It imports ONLY the Python standard library — zero MT5, network, file I/O, OS, or system clock access. Time and prior state are passed in as immutable values. Only `execution/`, `tools/`, and `dashboard/` may touch files, network, or MetaTrader5. `tests/test_import_isolation.py` enforces this on every check.
9. Modules communicate ONLY through frozen dataclasses in `core/types.py` and the functions under Contracts. Never change a signature without asking.
10. Closed bars only. Never act twice on the same `(pair, mode, bar_close_utc)`.
11. All tunable numbers live in `config.yaml` (no magic numbers in code). Keys, passwords, and `MT5_DEMO_LOGIN` live in `.env` and never appear in code, logs, or docs.
12. The backtester and live engine call the exact same `core/` code (`resample`, `brain`, `lifecycle`, `risk`).
13. Demo only. `execution/mt5_worker.py` must verify BOTH `account_info().trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO` AND `account_info().login == int(MT5_DEMO_LOGIN)` from `.env`, refusing to start otherwise.
14. Once Task 4 (`core/volume_profile.py`, `core/tpo_profile.py`, and their tests) passes and is committed, treat both files as frozen and do not edit them in later tasks.

## What ADAM V7 is
A rule-based forex engine built on Auction Market Theory and the Steidlmayer profile. It runs 24 hours a day across Asian, London, and New York on a rolling bar window — no session anchors, no session calendars, no news feed. Scalp and Swing run through the exact same brain with different timeframe and window configs. Every candidate gets a 0–100 confluence score and qualifies at 70 or above. No AI, no lagging indicators. ATR is used strictly as a scale unit, never as a signal.

## Data, canonical pricing, and execution
- Single candle source: OANDA v20 `price=BA` M1 candles only (saved as daily files for replay; polled/streamed as M1 live). Higher timeframes (M5, M15, M30, H4) are always aggregated from M1 inside `core/resample.py` on strict UTC boundaries (`00:00` aligned) so live and backtest match bit-for-bit and OANDA's NY H4 alignment never leaks in.
- Canonical price inside `core/`: All OHLC bars use Bid prices, with live `spread` (`ask_close - bid_close`) passed on `Snapshot`. Order prices in `OrderPlan` are exact execution prices:
  - Long: Entry at Ask (`bid + spread`); SL and TP evaluated on Bid.
  - Short: Entry at Bid; SL and TP evaluated on Ask (`bid + spread`).
- Execution & basis shift: Orders go to an MT5 demo account. At order time measure `basis = mt5_mid - oanda_mid`. If `abs(basis) > max_basis_pips`, abort and log `BASIS_TOO_WIDE`. Otherwise shift entry, stop, and targets by `basis`, check MT5's live spread against `max_spread_pips`, and log `basis` with every order.
- `data_source` in `config.yaml` defaults to `oanda`. Setting `mt5` pulls M1 bars from MT5 instead for A/B demo comparison.
- OANDA volume is a tick count, not traded size.

## The isolated brain (Pure State Machine)
`core/` imports only the Python standard library. To keep the brain 100% pure, deterministic, and crash-safe while tracking reference-value freezes, attempt counts, and POC history, `brain.evaluate` is a pure state transition:

`(decision, next_state) = brain.evaluate(snapshot, prev_state, config)`

`BrainState` is a frozen dataclass storing: `ref_profile`, `is_frozen`, `excursion_high`, `excursion_low`, `inside_close_count`, `outside_displace_count`, `attempts_vah`, `attempts_val`, `poc_history`, `prev_dev_profile`, and `last_bar_utc`.

Phase 1 builds and proves the entire `core/` package offline before any broker code exists.

## Pipeline & Contracts (`core/`)
`M1 Bid/Ask Feed` -> `core/resample.py` -> `Snapshot + BrainState` -> `core/brain.py` -> `(OrderPlan | Reject, next_BrainState)` -> `core/risk.py` -> `execution/mt5_worker.py`
Open positions and pending limits are checked every decision bar by `core/lifecycle.py`.

Contracts:
- `resample.aggregate_bars(m1_bars, tf_minutes, now_utc)` -> `tuple[Bar, ...]` (strict UTC boundaries, closed bars only, safe with missing M1 minutes).
- `volume_profile.build_profile(m1_bars, bin_size)` -> `Profile` (tick volume distributed evenly across bins touched by each M1 bar; POC = busiest bin; 70% Value Area expanding from POC).
- `tpo_profile.build_tpo(bracket_bars, bin_size)` -> `Profile` (1 count per closed 30-min bracket per bin touched; same 70% Value Area method).
- `auction.update_state(snapshot, prev_state, config)` -> `tuple[AuctionState, BrainState]`.
- `setups.find(auction_state, brain_state, config)` -> `tuple[Candidate, ...]`.
- `scoring.score(candidate, auction_state, config)` -> `ScoreResult`.
- `brain.evaluate(snapshot, prev_state, config)` -> `tuple[Decision, BrainState]`.
- `lifecycle.check_exits(open_trades, pending_orders, snapshot, brain_state, config)` -> `tuple[LifecycleAction, ...]`.
- `risk.approve(plan, account, open_positions, pending_orders, symbol_spec, config)` -> `SizedOrderPlan | Reject`.

## Gates & Crash Guards
All timestamps are UTC. Broker time conversion happens only inside `execution/mt5_worker.py`.
- Maturity gate: No trade until `window_bars` closed decision bars exist AND `poc_history` holds at least `poc_migration_bars` (12) prior POCs.
- Zero-range guard: If `ATR <= 0`, `bin_size <= 0`, or stop distance `R <= 0`, cleanly return `Reject("ZERO_RANGE")`. Never divide by zero.
- Both-edges guard: If a single decision bar pokes above `ref_vah` AND below `ref_val` simultaneously, cleanly return `Reject("BOTH_EDGES_HIT")`.
- Spike gate: Skip candidate if the trigger bar's range exceeds `spike_range_mult` (3.0) times the median decision-bar range of the window.
- Weekend flat (only clock rule): No new entries after Friday `19:30 UTC`. Close all open positions and cancel all pending limits at Friday `20:45 UTC`.
- Max hold: Scalp closes at market after `48` closed M5 bars (4h). Swing closes at market after `288` closed M15 bars (3 days).
- Risk day: Daily loss accounting resets at `00:00 UTC`.

## Trading rules
`R` is the exact distance between execution entry price and stop price. Every qualified idea is two equal-risk legs, T1 (50%) and T2 (50%), sharing one stop.

### Profiles & Reference Value Area
- Scale unit: Wilder `ATR(14)` on closed Bid decision bars.
- Bin size: `ATR / 8`, rounded to the symbol's tick size (minimum 1 tick).
- Rolling windows:
  - Scalp: `100` closed M5 bars (~8.3 hours). Acceptance TF: `M15`.
  - Swing: `500` closed M15 bars (~5.2 trading days / 1 FX week). Acceptance TF: `H4`.
- Volume profile: built from all closed M1 bars inside the window span.
- TPO profile: built from closed UTC-aligned `30-minute` brackets inside the window span (partial edge brackets dropped). Same 30-min bracket for both Scalp and Swing.
- POC migration: `(current_vol_poc - poc_12_bars_ago) / bin_size`, signed.
- Reference VA freeze:
  - While unfrozen, `ref_profile` follows the developing Volume Profile.
  - Freeze trigger: when unfrozen and a newly closed decision bar has `high > prev_dev_vah` or `low < prev_dev_val`, set `is_frozen = True`, lock `ref_profile = prev_dev_profile` (from bar `t-1`, BEFORE the poke), reset `attempts_vah = 0`, `attempts_val = 0`, `inside_close_count = 0`, `outside_displace_count = 0`, and set `excursion_high = bar.high`, `excursion_low = bar.low`.
  - While frozen, update `excursion_high = max(excursion_high, bar.high)` and `excursion_low = min(excursion_low, bar.low)`.
- Unfreeze triggers (either one unfreezes):
  1. Return to value: `6` consecutive decision closes inside `[ref_val, ref_vah]`.
  2. Trend displacement (prevents zombie freeze): `12` consecutive decision closes strictly above `ref_vah + 1.0 * ATR` (or strictly below `ref_val - 1.0 * ATR`).
- Attempt counting: `attempts_vah` (or `attempts_val`) increments to `1` ONLY when an `OrderPlan` (score >= 70) is emitted, so weak sub-70 wiggles do not burn the episode. One trade per edge per freeze episode.

### Setup 1: Rejection (Market Order)
Upper edge (`ref_vah`) shown; lower edge (`ref_val`) is the exact mirror.
- Trigger: Frozen state, `attempts_vah == 0`, `excursion_high > ref_vah`, and latest closed decision bar closes back below `ref_vah` (`close_bid < ref_vah`).
- Directional geometry guard: Require `close_bid > ref_poc > ref_val` (mirror: `close_bid < ref_poc < ref_vah`).
- Short execution: Sell Market at `entry = close_bid`.
  - `stop = excursion_high + spread + 0.5 * ATR`
  - `R = stop - entry`
  - `T1`: `ref_poc` (Scalp) or `entry - 1.5 * R` (Swing). Skip if `T1` distance `< 1.0 * R`.
  - `T2`: `ref_val`. Skip if `T2` is not strictly beyond `T1`.
- Long mirror: Buy Market at `entry = close_bid + spread`, `stop = excursion_low - 0.5 * ATR`, `R = entry - stop`, `T1 = ref_poc` (Scalp) or `entry + 1.5 * R` (Swing), `T2 = ref_vah`.

### Setup 2: Acceptance (Resting Limit Order on Retest)
Upper edge (`ref_vah`) shown; lower edge (`ref_val`) is the exact mirror.
- Trigger: Frozen state, `attempts_vah == 0`, and the latest two consecutive closed acceptance bars (`M15` for Scalp; `H4` for Swing) both have `close_bid > ref_vah`. Fires on the decision bar closing simultaneously with the 2nd acceptance bar.
- Long execution: Buy Limit at `entry = ref_vah + spread` (fills when Bid retests `ref_vah`).
  - `stop = ref_vah - 2.0 * ATR` (triggers on Bid)
  - `R = entry - stop`
  - `T1 = entry + 1.5 * R`
  - `T2 = entry + 3.0 * R`
- Short mirror: Sell Limit at `entry = ref_val`, `stop = ref_val + spread + 2.0 * ATR`, `R = stop - entry`, `T1 = entry - 1.5 * R`, `T2 = entry - 3.0 * R`.
- Limit expiry & invalidation (`core/lifecycle.py`): Cancel unfilled limit after `accept_limit_ttl_bars` decision bars (`12` M5 bars = 1h scalp; `16` M15 bars = 4h swing), OR immediately if price hits `T1` (`1.5R`) before retesting, OR if the reference VA unfreezes.

## Confluence Score (0–100, Threshold 70)
Each component returns a normalized factor in `{0.0, 0.5, 1.0}`.
`score = 100 * sum(factor_i * weight_i) / sum(active_weights)`.
Setting any weight to `0` turns it off and rescales the remaining weights automatically.

| Component | Weight | 1.0 (Full) | 0.5 (Half) | 0.0 (Zero) |
|---|---|---|---|---|
| Value behaviour | 30 | Rejection: excursion >= 0.4*ATR past edge. Acceptance: both closes >= 0.25*ATR past edge. | Rejection: 0.15 to 0.4*ATR. Acceptance: both closed past edge, < 0.25*ATR. | Rejection: < 0.15*ATR. |
| POC behaviour | 20 | Rejection: abs(poc_mig) <= 2 bins. Acceptance: poc_mig >= 3 bins toward break. | Rejection: <= 4 bins. Acceptance: 1 to 2 bins toward break. | Worse than half. |
| Profile agreement | 20 | Vol & TPO agree on POC AND active edge within 2 bins. | Only POC agrees within 2 bins. | Neither agrees. |
| Participation | 15 | Trigger bar tick vol >= 1.2x window mean. | 1.0x to 1.2x window mean. | < 1.0x window mean. |
| Cost & room | 15 | spread <= 0.08*R AND T1 >= 1.5R. | Exactly one holds. | Neither holds. |

## Risk rules (`core/risk.py`)
- Base risk per idea: `0.25%` scalp, `0.50%` swing (total across both legs, split 50/50).
- Score scaling: linear from `0.5x` base risk at score 70 to `1.0x` at score 90+.
- Lot sizing: compute per-leg lot from `R` and `symbol_spec.tick_value`, rounded DOWN to `volume_step`. If `lot_per_leg < symbol_spec.volume_min`, reject with `LOT_TOO_SMALL` — never round up.
- Exposure caps: total open + pending risk <= `1.5%`; max `2` active/pending ideas sharing any currency.
- Daily loss cap: halt new entries for the UTC day if `(realized_pnl_utc_today + min(0, floating_pnl)) <= -1.5%` of UTC-day starting equity.
- Spread cap: reject if live spread > `max_spread_pips` (`1.5` pips on EUR/USD).

## Engine & Dashboard requirements
- After entry, never move stops or targets. Manual user edits are allowed. Engine closes trades at market only on `core/lifecycle.py` signals (max-hold or Friday flat).
- Atomic writes for `BrainState` and status JSON (temp file + `os.replace` with brief Windows `PermissionError` retry loop). Append every decision with raw metrics, score components, and basis to `decisions.jsonl`.
- Idempotency: MT5 order comment carries `V7_<mode>_<bar_close_epoch>` (strictly under 25 chars). On startup, sleep wake, or disconnect recovery, rediscover symbols/broker offset, check MT5 open/pending/history for existing keys, and mark current bars seen so missed bars never fire late.
- Run `order_check` before every `order_send`.
- Two-leg partial failure policy: if T1 fills and T2 fails, log `PARTIAL_LEG_FILL`, keep T1 protected, update open risk, never blind-retry T2.
- Magic numbers: `7301` swing, `7302` scalp.
- Stdlib-only dashboard at `127.0.0.1:8630` with TWO clear toggles:
  1. Scanner (ON/OFF): runs brain and logs signals to `decisions.jsonl`.
  2. Auto-Trade (ON/OFF, defaults OFF on boot): enables/disables actual MT5 order placement.
  Also displays status, live decisions feed with scores, and open positions. Watchdog silently restarts crashed scanner. Silent Windows startup script launches MT5 (if closed) then dashboard.

## Starting `config.yaml`
```yaml
pairs: [EUR_USD]
data_source: oanda

guards:
  weekend_no_new_utc: "19:30"   # Friday
  weekend_flat_utc: "20:45"     # Friday
  max_basis_pips: 1.0

profile:
  atr_period: 14
  bin_atr_div: 8
  value_area_pct: 0.70
  tpo_bracket_min: 30
  unfreeze_closes: 6
  unfreeze_outside_closes: 12
  unfreeze_outside_atr: 1.0
  poc_migration_bars: 12

scalp:
  enabled: true
  allow_rejection: true
  allow_acceptance: true
  decision_tf_min: 5
  window_bars: 100
  accept_tf_min: 15
  accept_closes: 2
  reject_stop_extra_atr: 0.5
  reject_t1_mode: poc
  min_t1_r: 1.0
  accept_stop_atr: 2.0
  accept_t1_r: 1.5
  accept_t2_r: 3.0
  accept_limit_ttl_bars: 12
  max_hold_bars: 48
  spike_range_mult: 3.0

swing:
  enabled: true
  allow_rejection: true
  allow_acceptance: true
  decision_tf_min: 15
  window_bars: 500
  accept_tf_min: 240
  accept_closes: 2
  reject_stop_extra_atr: 0.5
  reject_t1_mode: r_mult
  reject_t1_r: 1.5
  min_t1_r: 1.0
  accept_stop_atr: 2.0
  accept_t1_r: 1.5
  accept_t2_r: 3.0
  accept_limit_ttl_bars: 16
  max_hold_bars: 288
  spike_range_mult: 3.0

score:
  threshold: 70
  weights:
    value: 30
    poc: 20
    agreement: 20
    participation: 15
    cost_room: 15

risk:
  scalp_pct: 0.25
  swing_pct: 0.50
  scale_at_70: 0.50
  scale_at_90: 1.00
  max_open_pct: 1.50
  max_per_currency: 2
  daily_loss_pct: 1.50
  max_spread_pips: 1.5
```

## Tasks (One per chat, strict file allowlist)

### Phase 1: Isolated Core (no broker, no internet)
1. Setup & Guardrails: Create folder skeleton, `AGENTS.md`, `docs/BRIEF.md`, `docs/ARCHITECTURE.md`, `docs/NOTES.md`, `config.yaml`, `.gitignore`, `tests/test_import_isolation.py`, and `scripts/check.ps1`. Tag `phase-1-setup`.
2. Frozen Types: Write `core/types.py` and `tests/test_types.py`.
3. Resampler: Write `core/resample.py` and `tests/test_resample.py` (UTC M1 -> M5/M15/M30/H4, drops unclosed bars, handles missing M1 minutes).
4. Volume & TPO Profiles (Fresh Build, Then Freeze): Write `core/volume_profile.py`, `core/tpo_profile.py`, `tests/test_volume_profile.py`, and `tests/test_tpo_profile.py` with hand-worked numerical examples. Commit & treat both profile modules as read-only thereafter.
5. Auction State: Write `core/auction.py` and `tests/scenarios/test_auction_scenarios.py` covering Wilder ATR(14), bin sizing, POC migration, bar `t-1` freeze, return-to-value unfreeze, trend-displacement unfreeze, zero-range guard, and both-edges guard.
6. Setups: Write `core/setups.py` and `tests/scenarios/test_setups_scenarios.py` covering Rejection (full excursion stop, past-POC directional guard, long/short Bid/Ask symmetry) and Acceptance (resting Limit order, TTL metadata, long/short symmetry).
7. Scoring: Write `core/scoring.py` and `tests/test_scoring.py` covering all `{0.0, 0.5, 1.0}` tiers and weight rescaling when any weight is `0`.
8. Lifecycle & Risk: Write `core/lifecycle.py`, `core/risk.py`, and `tests/scenarios/test_lifecycle_risk.py` covering max-hold, Friday flat, limit TTL/run-away cancel, score scaling, 50/50 sizing, `LOT_TOO_SMALL` reject, currency cap, floating+realized daily loss cap, and spread cap.
9. Brain & Golden Replay: Write `core/brain.py` and `tests/golden/test_golden_replay.py` (deterministic replay over a saved 10-day fixture so both 100-M5 scalp and 500-M15 swing mature). Tag `phase-1-core`.

### Phase 2: Historical Data
10. Write `execution/oanda_download.py` (M1 `price=BA` daily files, resumable, skips/logs corrupt files). Download at least 12–24 months of EUR/USD.
11. Write `tools/replay.py` (runs `core/` over saved M1 data and exports all candidates with raw metrics & score components to CSV). Tag `phase-2-data`.

### Phase 3: Test Bench (STOP HERE BEFORE LIVE)
12. Build `tools/backtest.py` using the exact `core/` pipeline with Bid/Ask fills, commission, resting limit simulation, time-stops, weekend-flat, and `core/risk.py`. Include random-level control, basis-noise stress test (0.3–0.8 pip jitter + 1-bar slippage), diagnostic slices (Scalp vs Swing, Rejection vs Acceptance, M15 vs M30 scalp acceptance, volume buckets, UTC hour), and walk-forward split with the latest full year untouched as final OOS. Log every variant in `docs/EXPERIMENTS.md`. STOP and review before Phase 4. Tag `phase-3-validated`.

### Phase 4: MT5 Demo & Dashboard
13. Write `execution/oanda_client.py` and `execution/mt5_worker.py` (dual demo lock, `max_basis_pips` guard, basis shift, `order_check`, idempotency keys, partial-leg policy, atomic JSON writes with Windows retry, reconnect recovery).
14. Write stdlib dashboard (`dashboard/server.py` on `127.0.0.1:8630` with separate Scanner and Auto-Trade toggles), watchdog, silent Windows startup script, and nightly live-vs-replay reconciliation script (0 mismatches allowed). Tag `phase-4-demo`.

## Not allowed
EMAs, RSI, MACD, or any lagging indicator; swing-structure, order-block, or FVG rules; ML in `core/`; ATR as a signal; session calendars, anchors, or news feeds; averaging down; moving stops/targets after entry; live accounts; anything outside this brief.
