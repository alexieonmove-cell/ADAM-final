"""Historical OANDA M1 replay exporter calling the exact ``core/`` pipeline."""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import IO, Any, Literal

import yaml

from core import brain
from core.resample import aggregate_bars
from core.types import BrainState, Decision, Mode, OrderPlan, Reject, Snapshot
from execution.oanda_download import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    M1BidAskBar,
    load_date_range,
    validate_pair,
)

ReplayMode = Literal["scalp", "swing", "both"]

DEFAULT_REPLAY_DIR = Path("data/replay")
DEFAULT_PROGRESS_EVERY = 5000

_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_SEC = 0.05
_DAILY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.csv\.gz$")

LOGGER = logging.getLogger(__name__)

CSV_COLUMNS: tuple[str, ...] = (
    "pair",
    "mode",
    "bar_close_utc",
    "decision_kind",
    "reject_reason",
    "setup",
    "side",
    "edge",
    "order_type",
    "entry",
    "stop",
    "t1",
    "t2",
    "r_distance",
    "excursion_atr",
    "limit_ttl_bars",
    "score_total",
    "factor_value",
    "factor_poc",
    "factor_agreement",
    "factor_participation",
    "factor_cost_room",
    "pts_value",
    "pts_poc",
    "pts_agreement",
    "pts_participation",
    "pts_cost_room",
    "raw_excursion_atr",
    "raw_poc_migration",
    "raw_directional_poc_mig",
    "raw_poc_diff_bins",
    "raw_edge_diff_bins",
    "raw_rel_volume",
    "raw_spread_r_ratio",
    "raw_t1_r",
    "spread",
    "utc_hour",
    "utc_weekday",
)


@dataclass(frozen=True, slots=True)
class ReplaySummary:
    """Audit summary returned by ``replay_mode`` and ``run_replay``."""

    pair: str
    mode: str
    start_date: date
    end_date: date
    m1_bars_loaded: int
    corrupt_files_skipped: int
    decision_bars_evaluated: int
    order_plans: int
    candidate_rejects: int
    reason_counts: tuple[tuple[str, int], ...]
    csv_rows_written: int


def _require_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be an integer > 0, got {value!r}")
    return value


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be an integer >= 0, got {value!r}")
    return value


def _require_positive_finite(value: Any, field_name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0.0
    ):
        raise ValueError(f"{field_name} must be a finite number > 0, got {value!r}")
    return float(value)


def default_tick_and_pip(pair: str) -> tuple[float, float]:
    """Return default ``(tick_size, pip_size)`` for an OANDA instrument pair."""
    clean_pair = validate_pair(pair)
    _, quote = clean_pair.split("_", 1)
    if quote == "JPY":
        return (0.001, 0.01)
    return (0.00001, 0.0001)


def _resolve_tick_and_pip(
    pair: str,
    tick_size: float | None,
    pip_size: float | None,
) -> tuple[float, float]:
    default_tick, default_pip = default_tick_and_pip(pair)
    eff_tick = (
        default_tick
        if tick_size is None
        else _require_positive_finite(tick_size, "tick_size")
    )
    eff_pip = (
        default_pip
        if pip_size is None
        else _require_positive_finite(pip_size, "pip_size")
    )
    return eff_tick, eff_pip


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate the YAML configuration mapping."""
    path = Path(config_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected mapping in config file: {path}")
    return dict(raw)


def _default_pair_from_config(config: Mapping[str, Any], config_path: Path) -> str:
    raw_pairs = config.get("pairs")
    if not isinstance(raw_pairs, list) or not raw_pairs:
        raise ValueError(f"Config 'pairs' must be a non-empty list in {config_path}")
    return validate_pair(str(raw_pairs[0]))


def infer_date_range(data_dir: Path, pair: str) -> tuple[date, date]:
    """Infer inclusive ``(start_date, end_date)`` from ``<data_dir>/<PAIR>/M1/*.csv.gz``."""
    clean_pair = validate_pair(pair)
    m1_dir = Path(data_dir) / clean_pair / "M1"
    if not m1_dir.is_dir():
        raise FileNotFoundError(f"M1 data directory not found: {m1_dir}")

    dates: list[date] = []
    for entry in m1_dir.iterdir():
        if not entry.is_file():
            continue
        match = _DAILY_FILE_RE.fullmatch(entry.name)
        if match is None:
            continue
        try:
            dates.append(date.fromisoformat(match.group(1)))
        except ValueError:
            continue

    if not dates:
        raise FileNotFoundError(
            f"No valid YYYY-MM-DD.csv.gz files found in {m1_dir}"
        )
    return (min(dates), max(dates))


def default_out_path(
    pair: str,
    mode: str,
    start_date: date,
    end_date: date,
    *,
    replay_dir: Path = DEFAULT_REPLAY_DIR,
) -> Path:
    """Return default candidate CSV output path for a replay run."""
    clean_pair = validate_pair(pair)
    return Path(replay_dir) / (
        f"{clean_pair}_{mode}_{start_date.isoformat()}_{end_date.isoformat()}.csv"
    )


def default_summary_path(csv_path: Path) -> Path:
    """Return sibling audit summary JSON path ``<csv_path>.summary.json``."""
    return csv_path.with_name(f"{csv_path.name}.summary.json")


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _candidate_to_row(decision: Decision, spread: float) -> dict[str, Any]:
    """Serialize an ``OrderPlan`` or candidate-bearing ``Reject`` into CSV row dict."""
    if isinstance(decision, OrderPlan):
        decision_kind = "ORDER_PLAN"
        reject_reason = ""
        item = decision
        score = decision.score
        bar_close = decision.bar_close_utc
        raw_metrics = dict(score.raw_metrics)
        excursion_atr = raw_metrics["excursion_atr"]
    elif isinstance(decision, Reject) and decision.candidate is not None:
        if decision.score is None:
            raise ValueError(
                f"Candidate Reject ({decision.reason}) at {decision.bar_close_utc!r} "
                "is missing ScoreResult"
            )
        decision_kind = "REJECT"
        reject_reason = decision.reason
        item = decision.candidate
        score = decision.score
        bar_close = item.bar_close_utc
        raw_metrics = dict(score.raw_metrics)
        excursion_atr = item.excursion_atr
    else:
        raise TypeError(f"Decision carries no candidate telemetry: {decision!r}")

    factors = dict(score.factors)
    pts = dict(score.weighted_points)
    bar_utc = bar_close.astimezone(UTC)

    return {
        "pair": item.pair,
        "mode": item.mode,
        "bar_close_utc": _format_utc_iso(bar_utc),
        "decision_kind": decision_kind,
        "reject_reason": reject_reason,
        "setup": item.setup,
        "side": item.side,
        "edge": item.edge,
        "order_type": item.order_type,
        "entry": item.entry,
        "stop": item.stop,
        "t1": item.t1,
        "t2": item.t2,
        "r_distance": item.r_distance,
        "excursion_atr": excursion_atr,
        "limit_ttl_bars": "" if item.limit_ttl_bars is None else item.limit_ttl_bars,
        "score_total": score.total,
        "factor_value": factors["value"],
        "factor_poc": factors["poc"],
        "factor_agreement": factors["agreement"],
        "factor_participation": factors["participation"],
        "factor_cost_room": factors["cost_room"],
        "pts_value": pts["value"],
        "pts_poc": pts["poc"],
        "pts_agreement": pts["agreement"],
        "pts_participation": pts["participation"],
        "pts_cost_room": pts["cost_room"],
        "raw_excursion_atr": raw_metrics["excursion_atr"],
        "raw_poc_migration": raw_metrics["poc_migration"],
        "raw_directional_poc_mig": raw_metrics["directional_poc_mig"],
        "raw_poc_diff_bins": raw_metrics["poc_diff_bins"],
        "raw_edge_diff_bins": raw_metrics["edge_diff_bins"],
        "raw_rel_volume": raw_metrics["rel_volume"],
        "raw_spread_r_ratio": raw_metrics["spread_r_ratio"],
        "raw_t1_r": raw_metrics["t1_r"],
        "spread": spread,
        "utc_hour": bar_utc.hour,
        "utc_weekday": bar_utc.weekday(),
    }


def _ensure_ascending_m1(m1_bars: Sequence[M1BidAskBar]) -> tuple[M1BidAskBar, ...]:
    """Return ``m1_bars`` ordered by ascending ``open_time_utc``."""
    is_sorted = all(
        m1_bars[i].open_time_utc <= m1_bars[i + 1].open_time_utc
        for i in range(len(m1_bars) - 1)
    )
    if is_sorted:
        return tuple(m1_bars)
    return tuple(sorted(m1_bars, key=lambda bar: bar.open_time_utc))


def replay_mode(
    m1_bars: Sequence[M1BidAskBar],
    pair: str,
    mode: Mode,
    config: Mapping[str, Any],
    *,
    tick_size: float | None = None,
    pip_size: float | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    corrupt_files_skipped: int = 0,
    progress_every: int = 0,
    progress_fn: Callable[[str], None] | None = None,
    on_step: Callable[[Snapshot, Decision, BrainState], None] | None = None,
) -> tuple[tuple[dict[str, Any], ...], ReplaySummary]:
    """Replay one mode over loaded M1 Bid/Ask bars using O(log N) boundary slicing."""
    clean_pair = validate_pair(pair)
    if mode not in ("scalp", "swing"):
        raise ValueError(f"Unsupported replay mode {mode!r}; expected 'scalp' or 'swing'")
    _require_non_negative_int(corrupt_files_skipped, "corrupt_files_skipped")
    _require_non_negative_int(progress_every, "progress_every")

    eff_tick, eff_pip = _resolve_tick_and_pip(clean_pair, tick_size, pip_size)

    mode_cfg = config[mode]
    if not isinstance(mode_cfg, Mapping):
        raise ValueError(f"config[{mode!r}] must be a mapping")
    decision_tf_min = _require_positive_int(
        mode_cfg["decision_tf_min"], f"{mode}.decision_tf_min"
    )
    window_bars = _require_positive_int(mode_cfg["window_bars"], f"{mode}.window_bars")
    accept_tf_min = _require_positive_int(
        mode_cfg["accept_tf_min"], f"{mode}.accept_tf_min"
    )
    accept_closes = _require_positive_int(
        mode_cfg["accept_closes"], f"{mode}.accept_closes"
    )

    ordered_m1 = _ensure_ascending_m1(m1_bars)
    if ordered_m1:
        inferred_start = ordered_m1[0].open_time_utc.astimezone(UTC).date()
        inferred_end = ordered_m1[-1].open_time_utc.astimezone(UTC).date()
    else:
        inferred_start = date(1970, 1, 1)
        inferred_end = date(1970, 1, 1)

    eff_start = inferred_start if start_date is None else start_date
    eff_end = inferred_end if end_date is None else end_date

    if not ordered_m1:
        empty_summary = ReplaySummary(
            pair=clean_pair,
            mode=mode,
            start_date=eff_start,
            end_date=eff_end,
            m1_bars_loaded=0,
            corrupt_files_skipped=corrupt_files_skipped,
            decision_bars_evaluated=0,
            order_plans=0,
            candidate_rejects=0,
            reason_counts=(),
            csv_rows_written=0,
        )
        return (), empty_summary

    bid_bars = tuple(bar.to_bid_bar() for bar in ordered_m1)
    m1_open_times = [bar.open_time_utc for bar in ordered_m1]
    m1_close_times = [bar.close_time_utc for bar in ordered_m1]
    end_now_utc = m1_close_times[-1]

    decision_bars = aggregate_bars(bid_bars, decision_tf_min, end_now_utc)
    accept_bars = aggregate_bars(bid_bars, accept_tf_min, end_now_utc)
    accept_close_times = [bar.close_time_utc for bar in accept_bars]

    brain_state = BrainState.initial()
    reason_counts: Counter[str] = Counter()
    rows: list[dict[str, Any]] = []
    decision_bars_evaluated = 0
    order_plans = 0
    candidate_rejects = 0
    total_decision_bars = len(decision_bars)

    for i, decision_bar in enumerate(decision_bars):
        bar_close = decision_bar.close_time_utc
        win_start_idx = max(0, i - window_bars + 1)
        win_open = decision_bars[win_start_idx].open_time_utc

        accept_end_idx = bisect_right(accept_close_times, bar_close)
        if accept_end_idx > 0:
            accept_start_idx = max(0, accept_end_idx - accept_closes)
            accept_start = accept_bars[accept_start_idx].open_time_utc
            slice_start_utc = min(win_open, accept_start)
        else:
            slice_start_utc = win_open

        lo = bisect_left(m1_open_times, slice_start_utc)
        hi = bisect_right(m1_close_times, bar_close)
        m1_slice = bid_bars[lo:hi]
        spread = max(0.0, ordered_m1[hi - 1].spread)

        snapshot = Snapshot(
            pair=clean_pair,
            mode=mode,
            now_utc=bar_close,
            m1_bars=m1_slice,
            spread=spread,
            tick_size=eff_tick,
            pip_size=eff_pip,
        )
        decision, brain_state = brain.evaluate(snapshot, brain_state, config)
        decision_bars_evaluated += 1

        if isinstance(decision, OrderPlan):
            order_plans += 1
            reason_counts["ORDER_PLAN"] += 1
            rows.append(_candidate_to_row(decision, spread))
        else:
            reason_counts[decision.reason] += 1
            if decision.candidate is not None:
                candidate_rejects += 1
                rows.append(_candidate_to_row(decision, spread))

        if on_step is not None:
            on_step(snapshot, decision, brain_state)

        if (
            progress_every > 0
            and progress_fn is not None
            and (i + 1) % progress_every == 0
        ):
            progress_fn(
                f"[{clean_pair} {mode}] {i + 1}/{total_decision_bars} decision bars | "
                f"plans={order_plans} | candidate_rejects={candidate_rejects}"
            )

    summary = ReplaySummary(
        pair=clean_pair,
        mode=mode,
        start_date=eff_start,
        end_date=eff_end,
        m1_bars_loaded=len(ordered_m1),
        corrupt_files_skipped=corrupt_files_skipped,
        decision_bars_evaluated=decision_bars_evaluated,
        order_plans=order_plans,
        candidate_rejects=candidate_rejects,
        reason_counts=tuple(sorted(reason_counts.items())),
        csv_rows_written=len(rows),
    )
    return tuple(rows), summary


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying Windows PermissionError."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS - 1:
                raise
            sleep_fn(_REPLACE_BACKOFF_SEC * (attempt + 1))


def _atomic_write_text(
    path: Path,
    write_body: Callable[[IO[str]], None],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically write UTF-8 text via ``<path>.tmp`` + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="") as handle:
            write_body(handle)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path, sleep_fn=sleep_fn)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_csv_atomic(
    path: Path,
    rows: Sequence[Mapping[str, Any]],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically write candidate CSV rows via ``<path>.tmp`` + ``os.replace``."""

    def _write(handle: IO[str]) -> None:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for row in rows:
            writer.writerow([row[col] for col in CSV_COLUMNS])

    _atomic_write_text(path, _write, sleep_fn=sleep_fn)


def _write_json_atomic(
    path: Path,
    payload: Mapping[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically write summary JSON via ``<path>.tmp`` + ``os.replace``."""

    def _write(handle: IO[str]) -> None:
        handle.write(json.dumps(payload, indent=2))
        handle.write("\n")

    _atomic_write_text(path, _write, sleep_fn=sleep_fn)


def _breakdown_by_setup_side(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        key = f"{row['setup']}/{row['side']}"
        bucket = counts.setdefault(
            key, {"order_plans": 0, "candidate_rejects": 0, "total": 0}
        )
        if row["decision_kind"] == "ORDER_PLAN":
            bucket["order_plans"] += 1
        else:
            bucket["candidate_rejects"] += 1
        bucket["total"] += 1
    return dict(sorted(counts.items()))


def _summary_to_json_dict(
    summary: ReplaySummary,
    *,
    tick_size: float,
    pip_size: float,
    csv_path: Path,
    corrupt_files: Sequence[Path],
    rows: Sequence[Mapping[str, Any]],
    mode_summaries: Mapping[str, ReplaySummary],
) -> dict[str, Any]:
    return {
        "pair": summary.pair,
        "mode": summary.mode,
        "start_date": summary.start_date.isoformat(),
        "end_date": summary.end_date.isoformat(),
        "tick_size": tick_size,
        "pip_size": pip_size,
        "m1_bars_loaded": summary.m1_bars_loaded,
        "corrupt_files_skipped": summary.corrupt_files_skipped,
        "corrupt_files": [str(p) for p in corrupt_files],
        "decision_bars_evaluated": summary.decision_bars_evaluated,
        "order_plans": summary.order_plans,
        "candidate_rejects": summary.candidate_rejects,
        "reason_counts": dict(summary.reason_counts),
        "csv_rows_written": summary.csv_rows_written,
        "csv_path": str(csv_path),
        "breakdown_by_setup_side": _breakdown_by_setup_side(rows),
        "modes": {
            mode_name: {
                "decision_bars_evaluated": sub.decision_bars_evaluated,
                "order_plans": sub.order_plans,
                "candidate_rejects": sub.candidate_rejects,
                "reason_counts": dict(sub.reason_counts),
                "csv_rows_written": sub.csv_rows_written,
            }
            for mode_name, sub in mode_summaries.items()
        },
    }


def _run_replay_with_details(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    pair: str | None = None,
    mode: ReplayMode = "both",
    start_date: date | None = None,
    end_date: date | None = None,
    out_path: Path | None = None,
    summary_out: Path | None = None,
    tick_size: float | None = None,
    pip_size: float | None = None,
    progress_every: int = DEFAULT_PROGRESS_EVERY,
    progress_fn: Callable[[str], None] | None = None,
    logger: logging.Logger | None = None,
) -> tuple[ReplaySummary, dict[str, Any], Path, Path]:
    if mode not in ("scalp", "swing", "both"):
        raise ValueError(
            f"Unsupported mode {mode!r}; expected 'scalp', 'swing', or 'both'"
        )
    _require_non_negative_int(progress_every, "progress_every")

    cfg_path = Path(config_path)
    config = load_config(cfg_path)
    resolved_pair = (
        _default_pair_from_config(config, cfg_path)
        if pair is None
        else validate_pair(pair)
    )

    eff_tick, eff_pip = _resolve_tick_and_pip(resolved_pair, tick_size, pip_size)

    root_data_dir = Path(data_dir)
    if start_date is None or end_date is None:
        inferred_start, inferred_end = infer_date_range(root_data_dir, resolved_pair)
        eff_start = inferred_start if start_date is None else start_date
        eff_end = inferred_end if end_date is None else end_date
    else:
        eff_start = start_date
        eff_end = end_date

    if eff_start > eff_end:
        raise ValueError(
            f"start_date ({eff_start.isoformat()}) must be <= end_date ({eff_end.isoformat()})"
        )

    active_logger = LOGGER if logger is None else logger
    m1_bars, corrupt_files = load_date_range(
        root_data_dir,
        resolved_pair,
        eff_start,
        eff_end,
        logger=active_logger,
    )

    target_modes: tuple[Mode, ...] = (
        ("scalp", "swing") if mode == "both" else (mode,)
    )
    all_rows: list[dict[str, Any]] = []
    combined_reasons: Counter[str] = Counter()
    mode_summaries: dict[str, ReplaySummary] = {}
    total_bars_eval = 0
    total_plans = 0
    total_cand_rejects = 0

    for sub_mode in target_modes:
        rows, sub_summary = replay_mode(
            m1_bars,
            resolved_pair,
            sub_mode,
            config,
            tick_size=eff_tick,
            pip_size=eff_pip,
            start_date=eff_start,
            end_date=eff_end,
            corrupt_files_skipped=len(corrupt_files),
            progress_every=progress_every,
            progress_fn=progress_fn,
        )
        mode_summaries[sub_mode] = sub_summary
        all_rows.extend(rows)
        total_bars_eval += sub_summary.decision_bars_evaluated
        total_plans += sub_summary.order_plans
        total_cand_rejects += sub_summary.candidate_rejects
        for reason, count in sub_summary.reason_counts:
            combined_reasons[reason] += count

    if len(target_modes) > 1:
        all_rows.sort(key=lambda r: (r["bar_close_utc"], r["mode"]))

    resolved_out = (
        default_out_path(resolved_pair, mode, eff_start, eff_end)
        if out_path is None
        else Path(out_path)
    )
    resolved_summary_out = (
        default_summary_path(resolved_out)
        if summary_out is None
        else Path(summary_out)
    )

    _write_csv_atomic(resolved_out, all_rows)

    summary = ReplaySummary(
        pair=resolved_pair,
        mode=mode,
        start_date=eff_start,
        end_date=eff_end,
        m1_bars_loaded=len(m1_bars),
        corrupt_files_skipped=len(corrupt_files),
        decision_bars_evaluated=total_bars_eval,
        order_plans=total_plans,
        candidate_rejects=total_cand_rejects,
        reason_counts=tuple(sorted(combined_reasons.items())),
        csv_rows_written=len(all_rows),
    )

    audit_payload = _summary_to_json_dict(
        summary,
        tick_size=eff_tick,
        pip_size=eff_pip,
        csv_path=resolved_out,
        corrupt_files=corrupt_files,
        rows=all_rows,
        mode_summaries=mode_summaries,
    )
    _write_json_atomic(resolved_summary_out, audit_payload)

    return summary, audit_payload, resolved_out, resolved_summary_out


def run_replay(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    pair: str | None = None,
    mode: ReplayMode = "both",
    start_date: date | None = None,
    end_date: date | None = None,
    out_path: Path | None = None,
    summary_out: Path | None = None,
    tick_size: float | None = None,
    pip_size: float | None = None,
    progress_every: int = DEFAULT_PROGRESS_EVERY,
    progress_fn: Callable[[str], None] | None = None,
    logger: logging.Logger | None = None,
) -> ReplaySummary:
    """Run historical replay over daily OANDA M1 files and export candidates + audit JSON."""
    summary, _, _, _ = _run_replay_with_details(
        config_path=config_path,
        data_dir=data_dir,
        pair=pair,
        mode=mode,
        start_date=start_date,
        end_date=end_date,
        out_path=out_path,
        summary_out=summary_out,
        tick_size=tick_size,
        pip_size=pip_size,
        progress_every=progress_every,
        progress_fn=progress_fn,
        logger=logger,
    )
    return summary


def _format_summary_table(
    summary: ReplaySummary,
    audit_payload: Mapping[str, Any],
    csv_path: Path,
    summary_path: Path,
) -> str:
    lines = [
        "=== ADAM V7 Historical Replay Summary ===",
        f"Pair / Mode        : {summary.pair} / {summary.mode}",
        f"Date Range (UTC)   : {summary.start_date.isoformat()} .. {summary.end_date.isoformat()}",
        f"Tick / Pip Size    : {audit_payload['tick_size']} / {audit_payload['pip_size']}",
        f"M1 Bars Loaded     : {summary.m1_bars_loaded}",
        f"Corrupt Files Skip : {summary.corrupt_files_skipped}",
        f"Decision Bars Eval : {summary.decision_bars_evaluated}",
        f"OrderPlans         : {summary.order_plans}",
        f"Candidate Rejects  : {summary.candidate_rejects}",
        f"CSV Rows Written   : {summary.csv_rows_written}",
        f"CSV Output         : {csv_path}",
        f"Summary JSON       : {summary_path}",
    ]

    setup_side = audit_payload.get("breakdown_by_setup_side", {})
    if setup_side:
        lines.append("Breakdown by Setup / Side:")
        for key, counts in setup_side.items():
            lines.append(
                f"  {key:<18} total={counts['total']:<6} "
                f"plans={counts['order_plans']:<6} "
                f"rejects={counts['candidate_rejects']}"
            )

    modes_info = audit_payload.get("modes", {})
    if len(modes_info) > 1:
        lines.append("Breakdown by Mode:")
        for mode_name, sub in modes_info.items():
            lines.append(
                f"  {mode_name:<18} eval={sub['decision_bars_evaluated']:<6} "
                f"plans={sub['order_plans']:<6} "
                f"rejects={sub['candidate_rejects']}"
            )

    if summary.reason_counts:
        lines.append("Breakdown by Reason:")
        for reason, count in summary.reason_counts:
            lines.append(f"  {reason:<24} {count}")

    return "\n".join(lines)


def _parse_cli_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid YYYY-MM-DD date {raw!r}"
        ) from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay saved OANDA M1 Bid/Ask files through core/ and export candidates to CSV."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to config.yaml (default: config.yaml).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Root directory containing <PAIR>/M1 daily .csv.gz files (default: data/oanda).",
    )
    parser.add_argument(
        "--pair",
        type=str,
        default=None,
        help="Instrument pair (default: first pair from config.yaml).",
    )
    parser.add_argument(
        "--mode",
        choices=("scalp", "swing", "both"),
        default="both",
        help="Replay mode: scalp, swing, or both (default: both).",
    )
    parser.add_argument(
        "--start",
        type=_parse_cli_date,
        default=None,
        help="Inclusive UTC start date YYYY-MM-DD (default: earliest file in data-dir/<pair>/M1).",
    )
    parser.add_argument(
        "--end",
        type=_parse_cli_date,
        default=None,
        help="Inclusive UTC end date YYYY-MM-DD (default: latest file in data-dir/<pair>/M1).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output CSV path (default: data/replay/<pair>_<mode>_<start>_<end>.csv).",
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help="Output audit summary JSON path (default: <out>.summary.json).",
    )
    parser.add_argument(
        "--tick-size",
        type=float,
        default=None,
        help="Optional tick size override (default derived from pair quote currency).",
    )
    parser.add_argument(
        "--pip-size",
        type=float,
        default=None,
        help="Optional pip size override (default derived from pair quote currency).",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=DEFAULT_PROGRESS_EVERY,
        help="Print stdout progress every N decision bars; 0 to silence (default: 5000).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.replay``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.progress_every < 0:
        parser.error("--progress-every must be >= 0")

    cli_logger = logging.getLogger("tools.replay.cli")
    cli_logger.setLevel(logging.INFO)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    cli_logger.addHandler(stderr_handler)

    try:
        summary, audit_payload, csv_path, summary_path = _run_replay_with_details(
            config_path=args.config,
            data_dir=args.data_dir,
            pair=args.pair,
            mode=args.mode,
            start_date=args.start,
            end_date=args.end,
            out_path=args.out,
            summary_out=args.summary_out,
            tick_size=args.tick_size,
            pip_size=args.pip_size,
            progress_every=args.progress_every,
            progress_fn=print if args.progress_every > 0 else None,
            logger=cli_logger,
        )
        print(_format_summary_table(summary, audit_payload, csv_path, summary_path))
        return 0
    except (FileNotFoundError, OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        cli_logger.error("Replay aborted: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        cli_logger.removeHandler(stderr_handler)
        stderr_handler.close()


__all__ = [
    "CSV_COLUMNS",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_DATA_DIR",
    "DEFAULT_PROGRESS_EVERY",
    "DEFAULT_REPLAY_DIR",
    "ReplayMode",
    "ReplaySummary",
    "default_out_path",
    "default_summary_path",
    "default_tick_and_pip",
    "infer_date_range",
    "load_config",
    "main",
    "replay_mode",
    "run_replay",
]

if __name__ == "__main__":
    raise SystemExit(main())
