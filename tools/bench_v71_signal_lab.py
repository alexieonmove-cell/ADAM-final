"""Stage 2B-2b Signal-Edge Lab: Acceptance unlock, HTF trend filter & H1->M15 Scalp escalation.

Strict research discipline (``docs/V71_RULEBOOK.md``):
- Runs strictly inside the In-Sample window (``end_date < 2025-12-13`` UTC); sealed OOS is forbidden.
- Zero edits to ``core/``, ``execution/``, ``dashboard/``, ``config.yaml``, or ``scripts/``.
- Uses frozen ``core.tpo_profile.build_tpo``, ``core.auction.compute_wilder_atr``, and
  ``core.resample.aggregate_bars`` read-only (Rule 14).
- Judges ALL rankings strictly at ``$7/lot`` round-turn commission (``$0/lot`` shown as reference).
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
import copy
from dataclasses import dataclass
from datetime import UTC, date, datetime
import math
from pathlib import Path
import statistics
import sys
import time
from typing import Any, Literal

from core import lifecycle
from core.auction import compute_wilder_atr
from core.resample import aggregate_bars
from core.tpo_profile import build_tpo
from core.types import Bar, Decision, Mode, OrderPlan, Reject, ScoreResult, Side, SetupKind
from execution.oanda_download import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    M1BidAskBar,
    load_date_range,
    validate_pair,
)
from tools.backtest import (
    DEFAULT_BACKTEST_DIR,
    DEFAULT_INITIAL_EQUITY,
    DEFAULT_OOS_START,
    EPS,
    BacktestResult,
    DecisionStep,
    DecisionStream,
    ExitOverrideConfig,
    TradeRecord,
    _ensure_ascending_m1,
    build_decision_stream,
    compute_config_hash,
    load_decision_stream,
    resolve_worker_count,
    save_decision_stream,
    simulate_stream,
    validate_oos_guard,
)
from tools.bench_v71_ablation import (
    precompute_decision_tf_atr,
    precompute_tpo_brackets,
)
from tools.bench_v71_baseline import (
    DEFAULT_IS_END,
    DEFAULT_IS_START,
    DEFAULT_PAIRS,
    GATE_MAX_DD_PCT,
    GATE_MIN_BASKET_TRADES,
    GATE_MIN_PF,
    GATE_MIN_POS_PAIRS,
    compute_max_consecutive_losses,
    compute_realized_drawdown_pct,
    resolve_pair_symbol_spec,
    stream_cache_path,
)
from tools.replay import load_config

TrendLabel = Literal["UP", "DOWN", "NEUTRAL"]
RejTrendMode = Literal["none", "with_or_neutral", "strict"]
SessionMode = Literal["none", "00_16", "07_1630"]

HTF_EMA_PERIOD = 50
POC_TPO_BRACKET_MIN = 30
SWING_POC_WINDOW_BRACKETS = 48  # 24h in M30 brackets
SCALP_POC_WINDOW_BRACKETS = 12  # 6h in M30 brackets
MOC_T1_R = 1.5
MOC_T2_R = 3.0
DEFAULT_MAX_SPREAD_RATIO = 0.12
P2_BREAKOUT_BODY_MIN = 0.50
P2_BREAKOUT_SHOCK_ATR_MULT = 2.5
P2_ATR_PERIOD = 14
P2_STOP_ATR_BUFFER = 0.5


@dataclass(frozen=True, slots=True)
class HtfTrendCache:
    """Strictly causal cache of HTF bars, EMA(50), and rolling M30 TPO profiles."""

    htf_bars: tuple[Bar, ...]
    htf_closes: list[datetime]
    htf_ema: list[float | None]
    m30_bars: tuple[Bar, ...]
    m30_closes: list[datetime]
    poc_window_brackets: int
    bin_atr_div: int
    tick_size: float
    value_area_pct: float
    profile_cache: dict[int, tuple[float, float, float, float] | None]


@dataclass(frozen=True, slots=True)
class Part1Spec:
    """Configuration for one Part 1 cached-Swing hypothesis."""

    name: str
    session_gate: bool = False
    true_accept_moc: bool = False
    accept_spread_cap_pips: float | None = None
    accept_max_spread_ratio: float | None = None
    rejection_trend_mode: RejTrendMode = "none"
    accept_trend_aligned: bool = False


@dataclass(frozen=True, slots=True)
class SignalVariantRow:
    """Unified ranked result row for Part 1 & Part 2 variants."""

    part: str
    name: str
    mode: Mode
    trades: int
    win_rate: float
    pf_7: float
    pf_0: float
    net_pnl_7: float
    return_pct_7: float
    max_dd_pct_7: float
    max_consec_7: int
    avg_r_7: float
    pos_pairs_7: int
    pair_pf_7: tuple[tuple[str, float], ...]
    rej_trades: int
    rej_pf_7: float
    acc_trades: int
    acc_pf_7: float


@dataclass(frozen=True, slots=True)
class AutopsyRow:
    """Part 1 A3 acceptance funnel diagnostics for one pair."""

    pair: str
    total_acc_ideas: int
    spread_gt_1p5: int
    spread_gt_2p5: int
    moc_sl_crossed: int
    moc_prog_gt50: int
    moc_prog_le50: int
    moc_prog_min: float
    moc_prog_med: float
    moc_prog_max: float
    base_acc_filled: int
    base_t1_runaway: int


@dataclass(frozen=True, slots=True)
class BucketRow:
    """Diagnostic slice row for baseline Swing Rejections."""

    group: str
    label: str
    trades: int
    win_rate: float
    pf: float
    net_pnl: float
    mean_r: float


@dataclass(frozen=True, slots=True)
class SignalLabReport:
    """Complete Stage 2B-2b output."""

    pairs: tuple[str, ...]
    start_date: date
    end_date: date
    initial_equity: float
    workers_used: int
    total_elapsed_seconds: float
    autopsy_rows: tuple[AutopsyRow, ...]
    rejection_buckets: tuple[BucketRow, ...]
    part1_rows: tuple[SignalVariantRow, ...]
    part2_rows: tuple[SignalVariantRow, ...]


def compute_ema_series(values: Sequence[float], period: int) -> list[float | None]:
    """Compute causal EMA seeded with SMA(``period``)."""
    if period <= 0:
        raise ValueError(f"period must be > 0, got {period!r}")
    n = len(values)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    k = 2.0 / (period + 1.0)
    prev = seed
    for i in range(period, n):
        prev = k * values[i] + (1.0 - k) * prev
        out[i] = prev
    return out


def precompute_htf_trend_cache(
    m1_bars: Sequence[M1BidAskBar],
    *,
    htf_minutes: int,
    poc_window_brackets: int,
    bin_atr_div: int,
    tick_size: float,
    value_area_pct: float = 0.70,
    ema_period: int = HTF_EMA_PERIOD,
) -> HtfTrendCache:
    """Precompute completed HTF bars, causal EMA(50), and M30 TPO brackets."""
    ordered = _ensure_ascending_m1(m1_bars)
    if not ordered:
        return HtfTrendCache(
            (), [], [], (), [], poc_window_brackets, bin_atr_div, tick_size, value_area_pct, {}
        )
    bid_bars = tuple(b.to_bid_bar() for b in ordered)
    end_utc = ordered[-1].close_time_utc
    htf_bars = aggregate_bars(bid_bars, htf_minutes, end_utc)
    htf_closes = [b.close_time_utc for b in htf_bars]
    htf_ema = compute_ema_series([b.close for b in htf_bars], ema_period)
    m30_bars, m30_closes = precompute_tpo_brackets(ordered, bracket_min=POC_TPO_BRACKET_MIN)
    return HtfTrendCache(
        htf_bars=htf_bars,
        htf_closes=htf_closes,
        htf_ema=htf_ema,
        m30_bars=m30_bars,
        m30_closes=m30_closes,
        poc_window_brackets=poc_window_brackets,
        bin_atr_div=bin_atr_div,
        tick_size=tick_size,
        value_area_pct=value_area_pct,
        profile_cache={},
    )


def _poc_pair_and_va_at_m30_idx(
    cache: HtfTrendCache,
    m30_idx: int,
) -> tuple[float, float, float, float] | None:
    """Return ``(curr_vah, curr_poc, curr_val, prev_poc)`` strictly from brackets ``<= m30_idx``."""
    cached = cache.profile_cache.get(m30_idx)
    if m30_idx in cache.profile_cache:
        return cached
    w = cache.poc_window_brackets
    needed = 2 * w
    if m30_idx + 1 < needed:
        cache.profile_cache[m30_idx] = None
        return None
    curr = cache.m30_bars[m30_idx - w + 1 : m30_idx + 1]
    prev = cache.m30_bars[m30_idx - needed + 1 : m30_idx - w + 1]
    combined = prev + curr
    atr = compute_wilder_atr(combined, 14)
    if atr > 0.0:
        bin_size = max(cache.tick_size, round(atr / cache.bin_atr_div, 10))
    else:
        med = statistics.median(b.high - b.low for b in combined)
        if med <= 0.0:
            cache.profile_cache[m30_idx] = None
            return None
        bin_size = max(cache.tick_size, round(med / cache.bin_atr_div, 10))

    prev_prof = build_tpo(prev, bin_size, cache.value_area_pct)
    curr_prof = build_tpo(curr, bin_size, cache.value_area_pct)
    val = (curr_prof.vah, curr_prof.poc, curr_prof.val, prev_prof.poc)
    cache.profile_cache[m30_idx] = val
    return val


def trend_at_bar_close(cache: HtfTrendCache, bar_close_utc: datetime) -> TrendLabel:
    """Return causal ``UP`` / ``DOWN`` / ``NEUTRAL`` using completed HTF EMA(50) & TPO POC."""
    htf_idx = bisect_right(cache.htf_closes, bar_close_utc) - 1
    if htf_idx < 0:
        return "NEUTRAL"
    ema_val = cache.htf_ema[htf_idx]
    if ema_val is None:
        return "NEUTRAL"

    m30_idx = bisect_right(cache.m30_closes, bar_close_utc) - 1
    if m30_idx < 0:
        return "NEUTRAL"
    pocs = _poc_pair_and_va_at_m30_idx(cache, m30_idx)
    if pocs is None:
        return "NEUTRAL"

    _, poc_curr, _, poc_prev = pocs
    close_htf = cache.htf_bars[htf_idx].close
    if close_htf > ema_val and poc_curr >= poc_prev:
        return "UP"
    if close_htf < ema_val and poc_curr <= poc_prev:
        return "DOWN"
    return "NEUTRAL"


def session_allows_mode(session_mode: SessionMode, bar_close_utc: datetime) -> bool:
    """Check UTC session window filter cleanly."""
    if session_mode == "none":
        return True
    utc_dt = bar_close_utc.astimezone(UTC)
    if session_mode == "00_16":
        return utc_dt.hour < 16
    minutes = utc_dt.hour * 60 + utc_dt.minute
    return 7 * 60 <= minutes <= 16 * 60 + 30


def transform_true_accept_moc(
    plan: OrderPlan,
    *,
    bid_c: float,
    ask_c: float,
    t1_r: float = MOC_T1_R,
    t2_r: float = MOC_T2_R,
) -> OrderPlan | None:
    """Convert Acceptance to Market-on-Close WITHOUT the 50%-to-T1 filter.

    Skips only if live Bid/Ask close already crossed SL; re-anchors T1/T2 from MOC entry.
    """
    if plan.side == "long":
        moc_entry = float(ask_c)
        if moc_entry <= plan.stop:
            return None
        sl_dist = moc_entry - plan.stop
        new_t1 = moc_entry + t1_r * sl_dist
        new_t2 = moc_entry + t2_r * sl_dist
    else:
        moc_entry = float(bid_c)
        if moc_entry >= plan.stop:
            return None
        sl_dist = plan.stop - moc_entry
        new_t1 = moc_entry - t1_r * sl_dist
        new_t2 = moc_entry - t2_r * sl_dist

    if sl_dist <= EPS:
        return None
    return OrderPlan(
        pair=plan.pair,
        mode=plan.mode,
        setup=plan.setup,
        side=plan.side,
        edge=plan.edge,
        order_type="market",
        bar_close_utc=plan.bar_close_utc,
        entry=moc_entry,
        stop=plan.stop,
        t1=new_t1,
        t2=new_t2,
        r_distance=sl_dist,
        score=plan.score,
        limit_ttl_bars=None,
    )


def apply_part1_transform(
    stream: DecisionStream,
    m1_bars: Sequence[M1BidAskBar],
    base_cfg: Mapping[str, Any],
    spec: Part1Spec,
    *,
    trend_cache: HtfTrendCache | None = None,
    m1_closes: list[datetime] | None = None,
    trend_override: Mapping[datetime, TrendLabel] | None = None,
) -> tuple[DecisionStream, dict[str, Any]]:
    """Transform a cached Swing stream per Part 1 specification."""
    eff_cfg = copy.deepcopy(dict(base_cfg))
    base_spread_cap = float(base_cfg["risk"]["max_spread_pips"])
    if spec.accept_spread_cap_pips is not None and spec.accept_spread_cap_pips > base_spread_cap:
        eff_cfg["risk"]["max_spread_pips"] = float(spec.accept_spread_cap_pips)

    ordered_m1 = _ensure_ascending_m1(m1_bars)
    closes = [b.close_time_utc for b in ordered_m1] if m1_closes is None else m1_closes

    def _get_trend(ts: datetime) -> TrendLabel:
        if trend_override is not None:
            return trend_override.get(ts, "NEUTRAL")
        assert trend_cache is not None
        return trend_at_bar_close(trend_cache, ts)

    new_steps: list[DecisionStep] = []
    for step in stream.steps:
        if not isinstance(step.decision, OrderPlan):
            new_steps.append(step)
            continue

        plan = step.decision
        rej_reason: str | None = None

        if spec.session_gate and not session_allows_mode("00_16", step.bar_close_utc):
            rej_reason = "SESSION_GATE"

        if rej_reason is None and plan.setup == "rejection":
            if spec.accept_spread_cap_pips is not None and (
                step.spread / stream.pip_size > base_spread_cap + EPS
            ):
                rej_reason = "SPREAD_TOO_WIDE_REJ"
            elif spec.rejection_trend_mode != "none":
                tr = _get_trend(step.bar_close_utc)
                if spec.rejection_trend_mode == "with_or_neutral":
                    if (plan.side == "long" and tr == "DOWN") or (
                        plan.side == "short" and tr == "UP"
                    ):
                        rej_reason = "COUNTER_TREND_REJ"
                else:
                    if (plan.side == "long" and tr != "UP") or (
                        plan.side == "short" and tr != "DOWN"
                    ):
                        rej_reason = "NOT_STRICT_TREND_REJ"
        elif rej_reason is None and plan.setup == "acceptance":
            if spec.accept_trend_aligned:
                tr = _get_trend(step.bar_close_utc)
                if (plan.side == "long" and tr != "UP") or (
                    plan.side == "short" and tr != "DOWN"
                ):
                    rej_reason = "ACC_TREND_MISMATCH"
            if rej_reason is None and spec.true_accept_moc:
                pos = bisect_right(closes, step.bar_close_utc) - 1
                if pos < 0:
                    rej_reason = "NO_M1_FILL"
                else:
                    b = ordered_m1[pos]
                    moc = transform_true_accept_moc(plan, bid_c=b.bid_c, ask_c=b.ask_c)
                    if moc is None:
                        rej_reason = "MOC_SL_CROSSED"
                    else:
                        plan = moc
            if rej_reason is None and spec.accept_spread_cap_pips is not None:
                spread_pips = step.spread / stream.pip_size
                sl_pips = abs(plan.entry - plan.stop) / stream.pip_size
                if spread_pips > spec.accept_spread_cap_pips + EPS:
                    rej_reason = "SPREAD_TOO_WIDE_ACC"
                elif (
                    spec.accept_max_spread_ratio is not None
                    and sl_pips > EPS
                    and (spread_pips / sl_pips) > spec.accept_max_spread_ratio + EPS
                ):
                    rej_reason = "COST_RATIO_ACC"

        if rej_reason is not None:
            decision: Decision = Reject(
                pair=stream.pair,
                mode=step.mode,
                bar_close_utc=step.bar_close_utc,
                reason=rej_reason,
            )
            new_steps.append(
                DecisionStep(step.mode, step.bar_close_utc, step.spread, step.is_frozen, decision)
            )
        else:
            new_steps.append(
                DecisionStep(step.mode, step.bar_close_utc, step.spread, step.is_frozen, plan)
            )

    transformed = DecisionStream(
        config_hash=stream.config_hash,
        pair=stream.pair,
        modes=stream.modes,
        start_date=stream.start_date,
        end_date=stream.end_date,
        tick_size=stream.tick_size,
        pip_size=stream.pip_size,
        m1_count=stream.m1_count,
        steps=tuple(new_steps),
    )
    return (transformed, eff_cfg)


def build_p1_config(
    base_cfg: Mapping[str, Any],
    *,
    window_bars: int,
    max_spread_pips: float,
) -> dict[str, Any]:
    """Return deep-copied V7 config stepping Scalp up to H1 VA -> M15 trigger."""
    cfg = copy.deepcopy(dict(base_cfg))
    cfg["scalp"]["decision_tf_min"] = 15
    cfg["scalp"]["window_bars"] = int(window_bars)
    cfg["scalp"]["accept_tf_min"] = 60
    cfg["scalp"]["accept_limit_ttl_bars"] = 8
    cfg["scalp"]["max_hold_bars"] = 32
    cfg["risk"]["max_spread_pips"] = float(max_spread_pips)
    return cfg


def build_p2_decision_stream(
    m1_bars: Sequence[M1BidAskBar],
    pair: str,
    mode: Mode,
    base_cfg: Mapping[str, Any],
    *,
    start_date: date,
    end_date: date,
    htf_minutes: int,
    poc_window_brackets: int,
    min_sl_pips: float,
    session_mode: SessionMode,
    max_spread_pips: float = 2.0,
    max_spread_ratio: float = DEFAULT_MAX_SPREAD_RATIO,
    t1_r: float = MOC_T1_R,
    t2_r: float = MOC_T2_R,
) -> DecisionStream:
    """Build strictly causal AMT + HTF-trend directional pullback/breakout stream on M15."""
    clean_pair = validate_pair(pair)
    ordered_m1 = _ensure_ascending_m1(m1_bars)
    sym_spec = resolve_pair_symbol_spec(clean_pair, ordered_m1)
    eff_cfg = copy.deepcopy(dict(base_cfg))
    eff_cfg[mode]["decision_tf_min"] = 15
    eff_cfg[mode]["max_hold_bars"] = 288 if mode == "swing" else 48
    eff_cfg["risk"]["max_spread_pips"] = float(max_spread_pips)
    cfg_hash = compute_config_hash(eff_cfg)

    if not ordered_m1:
        return DecisionStream(
            cfg_hash, clean_pair, (mode,), start_date, end_date, sym_spec.tick_size, sym_spec.pip_size, 0, ()
        )

    bid_bars = tuple(b.to_bid_bar() for b in ordered_m1)
    end_utc = ordered_m1[-1].close_time_utc
    m15_bars = aggregate_bars(bid_bars, 15, end_utc)
    m1_closes = [b.close_time_utc for b in ordered_m1]
    _, _, m15_atrs = precompute_decision_tf_atr(ordered_m1, tf_minutes=15, atr_period=P2_ATR_PERIOD)

    trend_cache = precompute_htf_trend_cache(
        ordered_m1,
        htf_minutes=htf_minutes,
        poc_window_brackets=poc_window_brackets,
        bin_atr_div=int(base_cfg["profile"]["bin_atr_div"]),
        tick_size=sym_spec.tick_size,
        value_area_pct=float(base_cfg["profile"]["value_area_pct"]),
    )

    neutral_score = ScoreResult(
        total=90.0,
        factors=(("value", 1.0),),
        weighted_points=(("value", 90.0),),
        raw_metrics=(("rel_volume", 1.0),),
    )

    steps: list[DecisionStep] = []
    for idx in range(len(m15_bars)):
        bar = m15_bars[idx]
        bar_close = bar.close_time_utc
        bar_day = bar_close.date()
        if bar_day < start_date or bar_day > end_date:
            continue

        m1_pos = bisect_right(m1_closes, bar_close) - 1
        if m1_pos < 0:
            continue
        m1_last = ordered_m1[m1_pos]
        spread = max(0.0, m1_last.spread)
        spread_pips = spread / sym_spec.pip_size

        decision: Decision | None = None
        rej_reason = "NO_SETUP"

        if idx < 1 or m15_atrs[idx - 1] <= 0.0:
            rej_reason = "NOT_MATURE"
        elif lifecycle.is_weekend_no_new_utc(bar_close, eff_cfg):
            rej_reason = "WEEKEND_NO_NEW"
        elif not session_allows_mode(session_mode, bar_close):
            rej_reason = "SESSION_GATE"
        elif spread_pips > max_spread_pips + EPS:
            rej_reason = "SPREAD_TOO_WIDE"
        else:
            trend = trend_at_bar_close(trend_cache, bar_close)
            m30_idx = bisect_right(trend_cache.m30_closes, bar_close) - 1
            va = _poc_pair_and_va_at_m30_idx(trend_cache, m30_idx) if m30_idx >= 0 else None
            if trend == "NEUTRAL" or va is None:
                rej_reason = "TREND_NEUTRAL"
            else:
                vah, poc, val, _ = va
                prev_bar = m15_bars[idx - 1]
                atr14 = m15_atrs[idx - 1]  # strictly prior ATR
                bar_range = bar.high - bar.low
                body = abs(bar.close - bar.open)
                side: Side = "long" if trend == "UP" else "short"
                setup_kind: SetupKind | None = None
                stop_price = 0.0
                edge_name: Literal["vah", "val"] = "val" if side == "long" else "vah"

                # Setup A: Trend Pullback to Value (VAL, POC, or VAH retest)
                if trend == "UP":
                    touched = [
                        lvl for lvl in (val, poc, vah)
                        if bar.low <= lvl and bar.close > lvl and bar.close > bar.open
                    ]
                    if touched:
                        setup_kind = "rejection"
                        stop_price = min(bar.low, prev_bar.low) - P2_STOP_ATR_BUFFER * atr14
                        edge_name = "val"
                    elif (
                        prev_bar.close <= vah
                        and bar.close > vah
                        and bar_range > 0.0
                        and body > P2_BREAKOUT_BODY_MIN * bar_range
                        and bar_range <= P2_BREAKOUT_SHOCK_ATR_MULT * atr14
                    ):
                        setup_kind = "acceptance"
                        stop_price = vah - P2_STOP_ATR_BUFFER * atr14
                        edge_name = "vah"
                else:
                    touched = [
                        lvl for lvl in (vah, poc, val)
                        if bar.high >= lvl and bar.close < lvl and bar.close < bar.open
                    ]
                    if touched:
                        setup_kind = "rejection"
                        stop_price = max(bar.high, prev_bar.high) + P2_STOP_ATR_BUFFER * atr14
                        edge_name = "vah"
                    elif (
                        prev_bar.close >= val
                        and bar.close < val
                        and bar_range > 0.0
                        and body > P2_BREAKOUT_BODY_MIN * bar_range
                        and bar_range <= P2_BREAKOUT_SHOCK_ATR_MULT * atr14
                    ):
                        setup_kind = "acceptance"
                        stop_price = val + P2_STOP_ATR_BUFFER * atr14
                        edge_name = "val"

                if setup_kind is not None:
                    entry = float(m1_last.ask_c if side == "long" else m1_last.bid_c)
                    sl_dist = (entry - stop_price) if side == "long" else (stop_price - entry)
                    sl_pips = sl_dist / sym_spec.pip_size
                    if sl_dist <= EPS or sl_pips < min_sl_pips - EPS:
                        rej_reason = "MIN_SL"
                    elif (spread_pips / sl_pips) > max_spread_ratio + EPS:
                        rej_reason = "COST_RATIO"
                    else:
                        sign = 1.0 if side == "long" else -1.0
                        decision = OrderPlan(
                            pair=clean_pair,
                            mode=mode,
                            setup=setup_kind,
                            side=side,
                            edge=edge_name,
                            order_type="market",
                            bar_close_utc=bar_close,
                            entry=entry,
                            stop=stop_price,
                            t1=entry + sign * t1_r * sl_dist,
                            t2=entry + sign * t2_r * sl_dist,
                            r_distance=sl_dist,
                            score=neutral_score,
                            limit_ttl_bars=None,
                        )

        if decision is None:
            decision = Reject(pair=clean_pair, mode=mode, bar_close_utc=bar_close, reason=rej_reason)
        steps.append(DecisionStep(mode, bar_close, spread, True, decision))

    return DecisionStream(
        config_hash=cfg_hash,
        pair=clean_pair,
        modes=(mode,),
        start_date=start_date,
        end_date=end_date,
        tick_size=sym_spec.tick_size,
        pip_size=sym_spec.pip_size,
        m1_count=len(ordered_m1),
        steps=tuple(steps),
    )


def _pf(trades: Sequence[TradeRecord]) -> float:
    gw = sum(t.net_pnl for t in trades if t.net_pnl > 0.0)
    gl = abs(sum(t.net_pnl for t in trades if t.net_pnl <= 0.0))
    if gl > 0.0:
        return gw / gl
    return math.inf if gw > 0.0 else 0.0


def _build_variant_row(
    part: str,
    name: str,
    mode: Mode,
    pairs: Sequence[str],
    res7: Mapping[str, BacktestResult],
    res0: Mapping[str, BacktestResult],
    initial_equity: float,
) -> SignalVariantRow:
    trades7 = [t for p in pairs for t in res7[p].trades]
    trades0 = [t for p in pairs for t in res0[p].trades]
    n7 = len(trades7)
    wins7 = sum(1 for t in trades7 if t.net_pnl > 0.0)
    net7 = sum(res7[p].final_equity - res7[p].initial_equity for p in pairs)
    start_eq = initial_equity * len(pairs)
    pos_pairs = sum(1 for p in pairs if (res7[p].final_equity - res7[p].initial_equity) > 0.0)
    pair_pf = tuple((p, res7[p].metrics.profit_factor) for p in pairs)
    rej = [t for t in trades7 if t.setup == "rejection"]
    acc = [t for t in trades7 if t.setup == "acceptance"]
    return SignalVariantRow(
        part=part,
        name=name,
        mode=mode,
        trades=n7,
        win_rate=(wins7 / n7) if n7 > 0 else 0.0,
        pf_7=_pf(trades7),
        pf_0=_pf(trades0),
        net_pnl_7=net7,
        return_pct_7=(net7 / start_eq * 100.0) if start_eq > 0.0 else 0.0,
        max_dd_pct_7=compute_realized_drawdown_pct(trades7, start_eq),
        max_consec_7=compute_max_consecutive_losses(trades7),
        avg_r_7=(sum(t.net_r for t in trades7) / n7) if n7 > 0 else 0.0,
        pos_pairs_7=pos_pairs,
        pair_pf_7=pair_pf,
        rej_trades=len(rej),
        rej_pf_7=_pf(rej),
        acc_trades=len(acc),
        acc_pf_7=_pf(acc),
    )


def _build_or_load_p1_stream_task(
    task: tuple[str, int, Path, Path, Path, date, date],
) -> Path:
    """Top-level picklable worker building/caching one P1 H1->M15 V7 stream."""
    pair, window_bars, data_dir, config_path, cache_dir, start_date, end_date = task
    validate_oos_guard(end_date, allow_oos=False)
    base_cfg = load_config(config_path)
    p1_cfg = build_p1_config(base_cfg, window_bars=window_bars, max_spread_pips=2.0)
    m1_bars, _ = load_date_range(data_dir, pair, start_date, end_date)
    ordered = _ensure_ascending_m1(m1_bars)
    spec = resolve_pair_symbol_spec(pair, ordered)
    out_path = Path(cache_dir) / f"v71_is_{pair}_p1_h1m15_w{window_bars}.jsonl.gz"

    if out_path.exists():
        try:
            load_decision_stream(
                out_path,
                expected_config=p1_cfg,
                expected_pair=pair,
                expected_modes=("scalp",),
                expected_start_date=start_date,
                expected_end_date=end_date,
                expected_tick_size=spec.tick_size,
                expected_pip_size=spec.pip_size,
                expected_m1_count=len(ordered),
            )
            return out_path
        except ValueError:
            pass

    stream = build_decision_stream(
        ordered,
        pair,
        ("scalp",),
        p1_cfg,
        start_date=start_date,
        end_date=end_date,
        tick_size=spec.tick_size,
        pip_size=spec.pip_size,
        workers=1,
    )
    save_decision_stream(out_path, stream)
    return out_path


def _p2_pair_worker(
    task: tuple[str, Path, Path, date, date, float],
) -> tuple[str, dict[str, tuple[BacktestResult, BacktestResult]]]:
    """Top-level picklable worker evaluating all P2 variants for one pair."""
    pair, data_dir, config_path, start_date, end_date, initial_equity = task
    validate_oos_guard(end_date, allow_oos=False)
    base_cfg = load_config(config_path)
    m1_bars, _ = load_date_range(data_dir, pair, start_date, end_date)
    ordered = _ensure_ascending_m1(m1_bars)
    spec = resolve_pair_symbol_spec(pair, ordered)

    specs: list[tuple[str, Mode, int, int, float, SessionMode]] = [
        ("P2_H4_M15_00_16", "swing", 240, SWING_POC_WINDOW_BRACKETS, 15.0, "00_16"),
        ("P2_H4_M15_07_1630", "swing", 240, SWING_POC_WINDOW_BRACKETS, 15.0, "07_1630"),
        ("P2_H1_M15_00_16", "scalp", 60, SCALP_POC_WINDOW_BRACKETS, 12.0, "00_16"),
        ("P2_H1_M15_07_1630", "scalp", 60, SCALP_POC_WINDOW_BRACKETS, 12.0, "07_1630"),
    ]
    out: dict[str, tuple[BacktestResult, BacktestResult]] = {}
    for name, mode, htf_min, poc_wb, min_sl, sess_mode in specs:
        stream = build_p2_decision_stream(
            ordered,
            pair,
            mode,
            base_cfg,
            start_date=start_date,
            end_date=end_date,
            htf_minutes=htf_min,
            poc_window_brackets=poc_wb,
            min_sl_pips=min_sl,
            session_mode=sess_mode,
            max_spread_pips=2.0,
            max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
        )
        eff_cfg = copy.deepcopy(dict(base_cfg))
        eff_cfg[mode]["decision_tf_min"] = 15
        eff_cfg[mode]["max_hold_bars"] = 288 if mode == "swing" else 48
        eff_cfg["risk"]["max_spread_pips"] = 2.0
        r7 = simulate_stream(
            stream, ordered, eff_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=7.0, exit_override=ExitOverrideConfig()
        )
        r0 = simulate_stream(
            stream, ordered, eff_cfg, symbol_spec=spec, initial_equity=initial_equity, commission_per_lot=0.0, exit_override=ExitOverrideConfig()
        )
        out[name] = (r7, r0)
    return (pair, out)


def _compute_rejection_buckets(
    pairs: Sequence[str],
    base_results: Mapping[str, BacktestResult],
    trend_caches: Mapping[str, HtfTrendCache],
    pip_sizes: Mapping[str, float],
) -> tuple[BucketRow, ...]:
    rej_items: list[tuple[TradeRecord, TrendLabel, float]] = []
    for p in pairs:
        for t in base_results[p].trades:
            if t.setup == "rejection":
                tr = trend_at_bar_close(trend_caches[p], t.signal_bar_utc)
                sl_pips = abs(t.entry - t.stop) / pip_sizes[p]
                rej_items.append((t, tr, sl_pips))

    rows: list[BucketRow] = []

    def _add(group: str, label: str, items: list[TradeRecord]) -> None:
        n = len(items)
        wins = sum(1 for x in items if x.net_pnl > 0.0)
        rows.append(
            BucketRow(
                group=group,
                label=label,
                trades=n,
                win_rate=(wins / n) if n > 0 else 0.0,
                pf=_pf(items),
                net_pnl=sum(x.net_pnl for x in items),
                mean_r=(sum(x.net_r for x in items) / n) if n > 0 else 0.0,
            )
        )

    _add("Trend", "WITH_TREND", [t for t, tr, _ in rej_items if (t.side == "long" and tr == "UP") or (t.side == "short" and tr == "DOWN")])
    _add("Trend", "COUNTER_TREND", [t for t, tr, _ in rej_items if (t.side == "long" and tr == "DOWN") or (t.side == "short" and tr == "UP")])
    _add("Trend", "NEUTRAL", [t for t, tr, _ in rej_items if tr == "NEUTRAL"])

    _add("Score", "70-74.9", [t for t, _, _ in rej_items if 70.0 <= t.score_total < 75.0])
    _add("Score", "75-79.9", [t for t, _, _ in rej_items if 75.0 <= t.score_total < 80.0])
    _add("Score", "80-84.9", [t for t, _, _ in rej_items if 80.0 <= t.score_total < 85.0])
    _add("Score", "85+", [t for t, _, _ in rej_items if t.score_total >= 85.0])

    _add("SL Pips", "<12p", [t for t, _, sl in rej_items if sl < 12.0])
    _add("SL Pips", "12-20p", [t for t, _, sl in rej_items if 12.0 <= sl < 20.0])
    _add("SL Pips", "20-35p", [t for t, _, sl in rej_items if 20.0 <= sl < 35.0])
    _add("SL Pips", "35p+", [t for t, _, sl in rej_items if sl >= 35.0])
    return tuple(rows)


def _apply_p1_filter(
    stream: DecisionStream,
    *,
    session_mode: SessionMode,
    max_spread_pips: float,
    max_spread_ratio: float | None,
) -> DecisionStream:
    steps: list[DecisionStep] = []
    for st in stream.steps:
        if not isinstance(st.decision, OrderPlan):
            steps.append(st)
            continue
        plan = st.decision
        sp_pips = st.spread / stream.pip_size
        sl_pips = abs(plan.entry - plan.stop) / stream.pip_size
        reason: str | None = None
        if not session_allows_mode(session_mode, st.bar_close_utc):
            reason = "SESSION_GATE"
        elif sp_pips > max_spread_pips + EPS:
            reason = "SPREAD_TOO_WIDE"
        elif max_spread_ratio is not None and sl_pips > EPS and (sp_pips / sl_pips) > max_spread_ratio + EPS:
            reason = "COST_RATIO"
        if reason is not None:
            steps.append(
                DecisionStep(st.mode, st.bar_close_utc, st.spread, st.is_frozen, Reject(stream.pair, st.mode, st.bar_close_utc, reason))
            )
        else:
            steps.append(st)
    return DecisionStream(
        stream.config_hash, stream.pair, stream.modes, stream.start_date, stream.end_date,
        stream.tick_size, stream.pip_size, stream.m1_count, tuple(steps)
    )


def run_signal_lab(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    cache_dir: Path = DEFAULT_BACKTEST_DIR,
    pairs: Sequence[str] = DEFAULT_PAIRS,
    start_date: date = DEFAULT_IS_START,
    end_date: date = DEFAULT_IS_END,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    workers: int = 0,
) -> SignalLabReport:
    """Execute Part 1 (cached Swing autopsy + filters) and Part 2 (P1 & P2 prototypes)."""
    validate_oos_guard(end_date, allow_oos=False)
    eff_workers = resolve_worker_count(workers)
    t0 = time.perf_counter()
    clean_pairs = tuple(validate_pair(p) for p in pairs)
    base_cfg = load_config(config_path)

    # Preload 4 pairs once for Part 1 & P1 evaluation
    m1_by_pair: dict[str, tuple[M1BidAskBar, ...]] = {}
    closes_by_pair: dict[str, list[datetime]] = {}
    spec_by_pair: dict[str, Any] = {}
    swing_streams: dict[str, DecisionStream] = {}
    trend_caches: dict[str, HtfTrendCache] = {}
    pip_sizes: dict[str, float] = {}

    for pair in clean_pairs:
        bars, _ = load_date_range(data_dir, pair, start_date, end_date)
        ordered = _ensure_ascending_m1(bars)
        sym_spec = resolve_pair_symbol_spec(pair, ordered)
        m1_by_pair[pair] = ordered
        closes_by_pair[pair] = [b.close_time_utc for b in ordered]
        spec_by_pair[pair] = sym_spec
        pip_sizes[pair] = sym_spec.pip_size
        sp = stream_cache_path(cache_dir, pair, "swing", start_date=start_date, end_date=end_date)
        swing_streams[pair] = load_decision_stream(
            sp,
            expected_config=base_cfg,
            expected_pair=pair,
            expected_modes=("swing",),
            expected_start_date=start_date,
            expected_end_date=end_date,
            expected_tick_size=sym_spec.tick_size,
            expected_pip_size=sym_spec.pip_size,
            expected_m1_count=len(ordered),
        )
        trend_caches[pair] = precompute_htf_trend_cache(
            ordered,
            htf_minutes=240,
            poc_window_brackets=SWING_POC_WINDOW_BRACKETS,
            bin_atr_div=int(base_cfg["profile"]["bin_atr_div"]),
            tick_size=sym_spec.tick_size,
            value_area_pct=float(base_cfg["profile"]["value_area_pct"]),
        )

    # Part 1 Baseline + Autopsy
    base7: dict[str, BacktestResult] = {}
    base0: dict[str, BacktestResult] = {}
    autopsy_rows: list[AutopsyRow] = []
    for pair in clean_pairs:
        r7 = simulate_stream(
            swing_streams[pair], m1_by_pair[pair], base_cfg,
            symbol_spec=spec_by_pair[pair], initial_equity=initial_equity, commission_per_lot=7.0,
        )
        r0 = simulate_stream(
            swing_streams[pair], m1_by_pair[pair], base_cfg,
            symbol_spec=spec_by_pair[pair], initial_equity=initial_equity, commission_per_lot=0.0,
        )
        base7[pair] = r7
        base0[pair] = r0
        acc_steps = [
            s for s in swing_streams[pair].steps
            if isinstance(s.decision, OrderPlan) and s.decision.setup == "acceptance"
        ]
        sp_15 = sp_25 = sl_x = gt50 = le50 = 0
        progs: list[float] = []
        for s in acc_steps:
            p = s.decision
            assert isinstance(p, OrderPlan)
            spp = s.spread / pip_sizes[pair]
            if spp > 1.5 + EPS:
                sp_15 += 1
            if spp > 2.5 + EPS:
                sp_25 += 1
            pos = bisect_right(closes_by_pair[pair], s.bar_close_utc) - 1
            b = m1_by_pair[pair][pos]
            moc_e = b.ask_c if p.side == "long" else b.bid_c
            if (p.side == "long" and moc_e <= p.stop) or (p.side == "short" and moc_e >= p.stop):
                sl_x += 1
            else:
                d_t1 = (p.t1 - p.entry) if p.side == "long" else (p.entry - p.t1)
                prog = ((moc_e - p.entry) if p.side == "long" else (p.entry - moc_e)) / d_t1 if d_t1 > EPS else 999.0
                progs.append(prog)
                if prog > 0.50 + EPS:
                    gt50 += 1
                else:
                    le50 += 1
        autopsy_rows.append(
            AutopsyRow(
                pair=pair,
                total_acc_ideas=len(acc_steps),
                spread_gt_1p5=sp_15,
                spread_gt_2p5=sp_25,
                moc_sl_crossed=sl_x,
                moc_prog_gt50=gt50,
                moc_prog_le50=le50,
                moc_prog_min=min(progs) if progs else 0.0,
                moc_prog_med=statistics.median(progs) if progs else 0.0,
                moc_prog_max=max(progs) if progs else 0.0,
                base_acc_filled=sum(1 for t in r7.trades if t.setup == "acceptance"),
                base_t1_runaway=dict(r7.cancel_reason_counts).get("LIMIT_T1_RUNAWAY", 0),
            )
        )

    rejection_buckets = _compute_rejection_buckets(clean_pairs, base7, trend_caches, pip_sizes)

    part1_specs = [
        Part1Spec("A0_SWING_BASE"),
        Part1Spec("A5_SWING_BASE", session_gate=True),
        Part1Spec("S1_TRUE_ACCEPT_MOC", session_gate=True, true_accept_moc=True),
        Part1Spec(
            "S1b_ACCEPT_MOC_2P5",
            session_gate=True,
            true_accept_moc=True,
            accept_spread_cap_pips=2.5,
            accept_max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
        ),
        Part1Spec("S2a_WITH_TREND_REJECTION", session_gate=True, rejection_trend_mode="with_or_neutral"),
        Part1Spec("S2b_STRICT_TREND_PULLBACK", session_gate=True, rejection_trend_mode="strict"),
        Part1Spec(
            "S2c_TREND_BOTH_PLUS_MOC",
            session_gate=True,
            true_accept_moc=True,
            rejection_trend_mode="with_or_neutral",
            accept_trend_aligned=True,
        ),
        Part1Spec(
            "S2d_TREND_BOTH_MOC_2P5",
            session_gate=True,
            true_accept_moc=True,
            accept_spread_cap_pips=2.5,
            accept_max_spread_ratio=DEFAULT_MAX_SPREAD_RATIO,
            rejection_trend_mode="with_or_neutral",
            accept_trend_aligned=True,
        ),
    ]
    part1_rows: list[SignalVariantRow] = []
    for sp in part1_specs:
        if sp.name == "A0_SWING_BASE":
            part1_rows.append(_build_variant_row("Part 1", sp.name, "swing", clean_pairs, base7, base0, initial_equity))
            continue
        r7_map: dict[str, BacktestResult] = {}
        r0_map: dict[str, BacktestResult] = {}
        for pair in clean_pairs:
            t_stream, eff_cfg = apply_part1_transform(
                swing_streams[pair], m1_by_pair[pair], base_cfg, sp,
                trend_cache=trend_caches[pair], m1_closes=closes_by_pair[pair],
            )
            r7_map[pair] = simulate_stream(
                t_stream, m1_by_pair[pair], eff_cfg,
                symbol_spec=spec_by_pair[pair], initial_equity=initial_equity, commission_per_lot=7.0,
            )
            r0_map[pair] = simulate_stream(
                t_stream, m1_by_pair[pair], eff_cfg,
                symbol_spec=spec_by_pair[pair], initial_equity=initial_equity, commission_per_lot=0.0,
            )
        part1_rows.append(_build_variant_row("Part 1", sp.name, "swing", clean_pairs, r7_map, r0_map, initial_equity))

    # Part 2A — P1_SCALP_H1_M15_V7 (build/cache 4 pairs x 2 windows in parallel)
    p1_tasks = [
        (p, wb, Path(data_dir), Path(config_path), Path(cache_dir), start_date, end_date)
        for p in clean_pairs
        for wb in (48, 96)
    ]
    if eff_workers > 1:
        with ProcessPoolExecutor(max_workers=min(eff_workers, len(p1_tasks))) as pool:
            list(pool.map(_build_or_load_p1_stream_task, p1_tasks))
    else:
        for t in p1_tasks:
            _build_or_load_p1_stream_task(t)

    part2_rows: list[SignalVariantRow] = []
    for wb, tag in ((48, "12H"), (96, "24H")):
        p1_cfg_2p0 = build_p1_config(base_cfg, window_bars=wb, max_spread_pips=2.0)
        p1_cfg_1p5 = build_p1_config(base_cfg, window_bars=wb, max_spread_pips=1.5)
        p1_streams = {
            pair: load_decision_stream(
                Path(cache_dir) / f"v71_is_{pair}_p1_h1m15_w{wb}.jsonl.gz",
                expected_config=p1_cfg_2p0,
                expected_pair=pair,
                expected_modes=("scalp",),
                expected_start_date=start_date,
                expected_end_date=end_date,
                expected_tick_size=spec_by_pair[pair].tick_size,
                expected_pip_size=spec_by_pair[pair].pip_size,
                expected_m1_count=len(m1_by_pair[pair]),
            )
            for pair in clean_pairs
        }
        p1_variants: list[tuple[str, dict[str, Any], SessionMode, float, float | None]] = [
            (f"P1_H1_M15_{tag}_1P5_00_16", p1_cfg_1p5, "00_16", 1.5, None),
            (f"P1_H1_M15_{tag}_2P0_00_16", p1_cfg_2p0, "00_16", 2.0, DEFAULT_MAX_SPREAD_RATIO),
            (f"P1_H1_M15_{tag}_2P0_07_1630", p1_cfg_2p0, "07_1630", 2.0, DEFAULT_MAX_SPREAD_RATIO),
        ]
        for vname, vcfg, smode, max_sp, max_rat in p1_variants:
            r7_map = {}
            r0_map = {}
            for pair in clean_pairs:
                fs = _apply_p1_filter(p1_streams[pair], session_mode=smode, max_spread_pips=max_sp, max_spread_ratio=max_rat)
                r7_map[pair] = simulate_stream(
                    fs, m1_by_pair[pair], vcfg,
                    symbol_spec=spec_by_pair[pair], initial_equity=initial_equity, commission_per_lot=7.0,
                )
                r0_map[pair] = simulate_stream(
                    fs, m1_by_pair[pair], vcfg,
                    symbol_spec=spec_by_pair[pair], initial_equity=initial_equity, commission_per_lot=0.0,
                )
            part2_rows.append(_build_variant_row("P1", vname, "scalp", clean_pairs, r7_map, r0_map, initial_equity))

    # Part 2B — P2 Directional AMT Pullback & Breakout (4 pairs in parallel)
    p2_tasks = [
        (p, Path(data_dir), Path(config_path), start_date, end_date, initial_equity)
        for p in clean_pairs
    ]
    if eff_workers > 1:
        with ProcessPoolExecutor(max_workers=min(eff_workers, len(p2_tasks))) as pool:
            p2_out_list = list(pool.map(_p2_pair_worker, p2_tasks))
    else:
        p2_out_list = [_p2_pair_worker(t) for t in p2_tasks]
    p2_by_pair = {p: d for p, d in p2_out_list}

    for vname, mode in (
        ("P2_H4_M15_00_16", "swing"),
        ("P2_H4_M15_07_1630", "swing"),
        ("P2_H1_M15_00_16", "scalp"),
        ("P2_H1_M15_07_1630", "scalp"),
    ):
        r7_map = {p: p2_by_pair[p][vname][0] for p in clean_pairs}
        r0_map = {p: p2_by_pair[p][vname][1] for p in clean_pairs}
        part2_rows.append(_build_variant_row("P2", vname, mode, clean_pairs, r7_map, r0_map, initial_equity))  # type: ignore[arg-type]

    part1_rows.sort(key=lambda r: (1e9 if math.isinf(r.pf_7) else r.pf_7, r.return_pct_7), reverse=True)
    part2_rows.sort(key=lambda r: (1e9 if math.isinf(r.pf_7) else r.pf_7, r.return_pct_7), reverse=True)

    return SignalLabReport(
        pairs=clean_pairs,
        start_date=start_date,
        end_date=end_date,
        initial_equity=initial_equity,
        workers_used=eff_workers,
        total_elapsed_seconds=time.perf_counter() - t0,
        autopsy_rows=tuple(autopsy_rows),
        rejection_buckets=rejection_buckets,
        part1_rows=tuple(part1_rows),
        part2_rows=tuple(part2_rows),
    )


def _fmt_pf(val: float) -> str:
    return "inf" if math.isinf(val) else f"{val:.2f}"


def _passes_law6_is(row: SignalVariantRow) -> bool:
    return (
        row.pf_7 >= GATE_MIN_PF
        and row.pos_pairs_7 >= GATE_MIN_POS_PAIRS
        and row.max_dd_pct_7 <= GATE_MAX_DD_PCT
        and row.trades >= GATE_MIN_BASKET_TRADES
    )


def _format_variant_table(rows: Sequence[SignalVariantRow]) -> list[str]:
    lines = [
        "| Variant | Mode | Trades | WR % | PF ($7) | PF ($0) | Net Ret % | Max DD % | Max Consec | Avg R | Pos Pairs (X/4) | EUR PF | GBP PF | USDJPY PF | AUD PF | Law 6 IS |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        pm = dict(r.pair_pf_7)
        gate = "**PASS**" if _passes_law6_is(r) else "FAIL"
        lines.append(
            f"| `{r.name}` | `{r.mode}` | {r.trades} | {r.win_rate * 100:.2f}% | "
            f"{_fmt_pf(r.pf_7)} | {_fmt_pf(r.pf_0)} | {r.return_pct_7:+.2f}% | "
            f"{r.max_dd_pct_7:.2f}% | {r.max_consec_7} | {r.avg_r_7:+.3f}R | "
            f"{r.pos_pairs_7}/4 | {_fmt_pf(pm['EUR_USD'])} | {_fmt_pf(pm['GBP_USD'])} | "
            f"{_fmt_pf(pm['USD_JPY'])} | {_fmt_pf(pm['AUD_USD'])} | {gate} |"
        )
    return lines


def format_markdown_report(report: SignalLabReport) -> str:
    """Render full Stage 2B-2b Markdown report."""
    lines: list[str] = [
        "# ADAM V7.1 — Stage 2B-2b Signal-Edge Lab & H1→M15 Scalp Escalation",
        "",
        f"- **In-Sample Window (UTC):** `{report.start_date.isoformat()}` .. `{report.end_date.isoformat()}` "
        f"(OOS sealed `>= {DEFAULT_OOS_START.isoformat()}` untouched)",
        f"- **Pairs:** `{', '.join(report.pairs)}` | **Starting Equity:** `${report.initial_equity:,.2f}`/pair (`${report.initial_equity * len(report.pairs):,.2f}` basket)",
        f"- **Workers Used:** `{report.workers_used}` | **Total Wall Time:** `{report.total_elapsed_seconds:.2f}s`",
        f"- **Law 6 IS Gate:** PF >= `{GATE_MIN_PF:.2f}` @ `$7/lot`, Positive pairs >= `{GATE_MIN_POS_PAIRS}/4`, Basket DD <= `{GATE_MAX_DD_PCT:.1f}%`, Trades >= `{GATE_MIN_BASKET_TRADES}`",
        "",
        "## Part 1A — Acceptance Funnel Autopsy (Cached Swing Streams)",
        "",
        "| Pair | Acc Ideas | Spread > 1.5p | Spread > 2.5p | MOC SL Crossed | MOC >50% T1 | MOC <=50% T1 | Prog min/med/max | Base Filled | Base T1 Runaway |",
        "|---|---:|---:|---:|---:|---:|---:|---|---:|---:|",
    ]
    for a in report.autopsy_rows:
        lines.append(
            f"| `{a.pair}` | {a.total_acc_ideas} | {a.spread_gt_1p5} | {a.spread_gt_2p5} | "
            f"{a.moc_sl_crossed} | {a.moc_prog_gt50} | {a.moc_prog_le50} | "
            f"{a.moc_prog_min:.2f} / {a.moc_prog_med:.2f} / {a.moc_prog_max:.2f} | "
            f"{a.base_acc_filled} | {a.base_t1_runaway} |"
        )
    lines.append("")

    lines.append("## Part 1B — Baseline Swing Rejection Diagnostic Buckets (`$7/lot`)")
    lines.append("")
    lines.append("| Dimension | Bucket | Trades | WR % | PF | Net PnL ($) | Avg R |")
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    for b in report.rejection_buckets:
        lines.append(
            f"| `{b.group}` | `{b.label}` | {b.trades} | {b.win_rate * 100:.2f}% | "
            f"{_fmt_pf(b.pf)} | ${b.net_pnl:+,.2f} | {b.mean_r:+.3f}R |"
        )
    lines.append("")

    lines.append("## Part 1C — Cached Swing Hypothesis Matrix (Ranked at `$7/lot`)")
    lines.append("")
    lines.extend(_format_variant_table(report.part1_rows))
    lines.append("")
    lines.append("### Part 1 Setup Split (`$7/lot`)")
    lines.append("")
    lines.append("| Variant | Rej Trades | Rej PF | Acc Trades | Acc PF |")
    lines.append("|---|---:|---:|---:|---:|")
    for r in report.part1_rows:
        lines.append(
            f"| `{r.name}` | {r.rej_trades} | {_fmt_pf(r.rej_pf_7)} | {r.acc_trades} | {_fmt_pf(r.acc_pf_7)} |"
        )
    lines.append("")

    lines.append("## Part 2 — H1→M15 Scalp Escalation (`P1`) & Directional AMT Pullback/Breakout (`P2`)")
    lines.append("")
    lines.extend(_format_variant_table(report.part2_rows))
    lines.append("")
    lines.append("### Part 2 Setup Split (`$7/lot`: `rejection` = Pullback, `acceptance` = Breakout)")
    lines.append("")
    lines.append("| Variant | Mode | Rej/Pullback Trades | Rej PF | Acc/Breakout Trades | Acc PF |")
    lines.append("|---|---|---:|---:|---:|---:|")
    for r in report.part2_rows:
        lines.append(
            f"| `{r.name}` | `{r.mode}` | {r.rej_trades} | {_fmt_pf(r.rej_pf_7)} | {r.acc_trades} | {_fmt_pf(r.acc_pf_7)} |"
        )
    lines.append("")

    winners = [r.name for r in (*report.part1_rows, *report.part2_rows) if _passes_law6_is(r)]
    if winners:
        lines.append(f"> **Law 6 IS Gate PASSERS:** `{', '.join(winners)}`")
    else:
        lines.append("> **Law 6 IS Gate PASSERS:** *(None cleared PF >= 1.20, >= 3/4 pairs, DD <= 10%, trades >= 100 on IS.)*")
    lines.append("")
    return "\n".join(lines)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Stage 2B-2b IS signal-edge lab (OOS sealed).")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_BACKTEST_DIR)
    parser.add_argument("--start", type=_parse_date, default=DEFAULT_IS_START)
    parser.add_argument("--end", type=_parse_date, default=DEFAULT_IS_END)
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    parser.add_argument("--workers", type=int, default=0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.bench_v71_signal_lab``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.workers < 0:
        parser.error("--workers must be >= 0")
    try:
        report = run_signal_lab(
            config_path=args.config,
            data_dir=args.data_dir,
            cache_dir=args.cache_dir,
            start_date=args.start,
            end_date=args.end,
            initial_equity=args.initial_equity,
            workers=args.workers,
        )
        print(format_markdown_report(report))
        return 0
    except (FileNotFoundError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
