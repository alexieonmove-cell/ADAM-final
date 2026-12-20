"""Parallel In-Sample V7.1 exit-geometry benchmark runner (Stage 2A).

Strict research discipline:
- Runs strictly inside the In-Sample window (``end_date < 2025-12-13``); sealed OOS is forbidden.
- Uses simulator-only ``ExitOverrideConfig`` hooks in ``tools.backtest`` without editing ``core/``.
- Evaluates Scalp and Swing separately across all cached OANDA M1 pairs at ``$0`` and ``$7/lot``.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
import math
from pathlib import Path
import sys
import tempfile
import time

from core.types import Mode
from execution.oanda_download import DEFAULT_CONFIG_PATH, DEFAULT_DATA_DIR, validate_pair
from tools.backtest import (
    DEFAULT_INITIAL_EQUITY,
    DEFAULT_OOS_START,
    BacktestScenario,
    DecisionStream,
    ExitOverrideConfig,
    ScenarioOutcome,
    build_decision_stream,
    default_symbol_spec,
    resolve_worker_count,
    run_backtest_scenarios,
    save_decision_stream,
    validate_oos_guard,
)
from tools.replay import infer_date_range, load_config, load_date_range

DEFAULT_IS_END = DEFAULT_OOS_START - timedelta(days=1)
COMMISSIONS_PER_LOT: tuple[float, ...] = (0.0, 7.0)
BENCH_MODES: tuple[Mode, ...] = ("scalp", "swing")


@dataclass(frozen=True, slots=True)
class ExitVariant:
    """Named exit-geometry benchmark candidate."""

    name: str
    description: str
    override: ExitOverrideConfig


EXIT_VARIANTS: tuple[ExitVariant, ...] = (
    ExitVariant(
        name="V7_BASELINE",
        description="Current static targets, no BE",
        override=ExitOverrideConfig(),
    ),
    ExitVariant(
        name="STAGE1_BE_ON_T1",
        description="move_t2_be_on_t1_fill=True (+0.2p buffer)",
        override=ExitOverrideConfig(move_t2_be_on_t1_fill=True),
    ),
    ExitVariant(
        name="CAP_T1_1.2R_T2_2.5R_BE",
        description="max_t1_r=1.2, max_t2_r=2.5, BE on T1",
        override=ExitOverrideConfig(
            max_t1_r=1.2,
            max_t2_r=2.5,
            move_t2_be_on_t1_fill=True,
        ),
    ),
    ExitVariant(
        name="CAP_T1_1.5R_T2_3.0R_BE",
        description="max_t1_r=1.5, max_t2_r=3.0, BE on T1",
        override=ExitOverrideConfig(
            max_t1_r=1.5,
            max_t2_r=3.0,
            move_t2_be_on_t1_fill=True,
        ),
    ),
    ExitVariant(
        name="FRONT_RUN_85_BE",
        description="tp_front_run_pct=0.85, BE on T1",
        override=ExitOverrideConfig(
            tp_front_run_pct=0.85,
            move_t2_be_on_t1_fill=True,
        ),
    ),
    ExitVariant(
        name="SOFT_BE_0.9R_CAP_1.5_2.5",
        description="soft_be_trigger_r=0.9, max_t1_r=1.5, max_t2_r=2.5",
        override=ExitOverrideConfig(
            soft_be_trigger_r=0.9,
            max_t1_r=1.5,
            max_t2_r=2.5,
        ),
    ),
    ExitVariant(
        name="STEP_LOCK_2R_TO_1R_CAP",
        description="max 1.5R/3.0R, BE on T1, lock +1.0R at +2.0R",
        override=ExitOverrideConfig(
            max_t1_r=1.5,
            max_t2_r=3.0,
            move_t2_be_on_t1_fill=True,
            step_lock_trigger_r=2.0,
            step_lock_sl_r=1.0,
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class AggregatedVariantRow:
    """Aggregated benchmark metrics across one or more pairs for one table row."""

    variant: str
    mode: Mode
    commission_per_lot: float
    trades: int
    win_rate: float
    profit_factor: float
    return_pct: float
    max_drawdown_pct: float
    mean_r: float


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    """Complete Stage 2A benchmark output including runtime speedup and parity."""

    pairs: tuple[str, ...]
    start_date: date
    end_date: date
    workers_used: int
    stream_build_seconds: float
    parallel_seconds: float
    sequential_seconds: float | None
    speedup_vs_1_worker: float | None
    parity_verified: bool | None
    rows: tuple[AggregatedVariantRow, ...]


def discover_cached_pairs(data_dir: Path) -> tuple[str, ...]:
    """Return sorted instrument pairs that have cached ``M1/*.csv.gz`` data on disk."""
    root = Path(data_dir)
    if not root.exists():
        return ()
    found: list[str] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        m1_dir = child / "M1"
        if m1_dir.is_dir() and any(m1_dir.glob("*.csv.gz")):
            found.append(validate_pair(child.name))
    return tuple(found)


def _split_mode_stream(full_stream: DecisionStream, mode: Mode) -> DecisionStream:
    """Extract single-mode steps cleanly from a combined scalp+swing ``DecisionStream``."""
    return DecisionStream(
        config_hash=full_stream.config_hash,
        pair=full_stream.pair,
        modes=(mode,),
        start_date=full_stream.start_date,
        end_date=full_stream.end_date,
        tick_size=full_stream.tick_size,
        pip_size=full_stream.pip_size,
        m1_count=full_stream.m1_count,
        steps=tuple(step for step in full_stream.steps if step.mode == mode),
    )


def _aggregate_group_rows(
    outcomes: Sequence[ScenarioOutcome],
    *,
    mode: Mode,
    commission_per_lot: float,
    initial_equity: float,
) -> tuple[AggregatedVariantRow, ...]:
    """Combine outcomes across pairs for each variant, ranked by Net Return % descending."""
    by_variant: dict[str, list[ScenarioOutcome]] = {}
    prefix = f"{mode}|{commission_per_lot:.2f}|"
    for item in outcomes:
        if not item.name.startswith(prefix):
            continue
        _, _, _, variant_name = item.name.split("|", 3)
        by_variant.setdefault(variant_name, []).append(item)

    rows: list[AggregatedVariantRow] = []
    for variant in EXIT_VARIANTS:
        group = by_variant.get(variant.name, [])
        if not group:
            continue
        all_trades = [tr for out in group for tr in out.result.trades]
        n_trades = len(all_trades)
        if n_trades > 0:
            wins = sum(1 for tr in all_trades if tr.net_pnl > 0.0)
            gross_win = sum(tr.net_pnl for tr in all_trades if tr.net_pnl > 0.0)
            gross_loss = abs(sum(tr.net_pnl for tr in all_trades if tr.net_pnl < 0.0))
            pf = math.inf if gross_loss == 0.0 and gross_win > 0.0 else (
                gross_win / gross_loss if gross_loss > 0.0 else 0.0
            )
            win_rate = wins / n_trades
            mean_r = sum(tr.net_r for tr in all_trades) / n_trades
        else:
            pf = 0.0
            win_rate = 0.0
            mean_r = 0.0

        total_net = sum(out.result.final_equity - out.result.initial_equity for out in group)
        total_start = initial_equity * len(group)
        ret_pct = (total_net / total_start * 100.0) if total_start > 0.0 else 0.0
        worst_dd = max(out.result.metrics.max_drawdown_pct for out in group)
        rows.append(
            AggregatedVariantRow(
                variant=variant.name,
                mode=mode,
                commission_per_lot=commission_per_lot,
                trades=n_trades,
                win_rate=win_rate,
                profit_factor=pf,
                return_pct=ret_pct,
                max_drawdown_pct=worst_dd,
                mean_r=mean_r,
            )
        )

    rows.sort(
        key=lambda r: (
            r.return_pct,
            r.profit_factor if not math.isinf(r.profit_factor) else 1e9,
            r.mean_r,
        ),
        reverse=True,
    )
    return tuple(rows)


def run_benchmark(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    data_dir: Path = DEFAULT_DATA_DIR,
    pairs: Sequence[str] | None = None,
    start_date: date | None = None,
    end_date: date = DEFAULT_IS_END,
    initial_equity: float = DEFAULT_INITIAL_EQUITY,
    workers: int = 0,
    measure_speedup: bool = True,
) -> BenchmarkReport:
    """Run the full parallel In-Sample Stage 2A exit matrix benchmark."""
    validate_oos_guard(end_date, allow_oos=False)
    eff_workers = resolve_worker_count(workers)
    cfg_path = Path(config_path)
    root_dir = Path(data_dir)
    cfg = load_config(cfg_path)

    target_pairs = (
        discover_cached_pairs(root_dir)
        if not pairs
        else tuple(validate_pair(p) for p in pairs)
    )
    if not target_pairs:
        raise FileNotFoundError(f"No cached M1 data found under {root_dir}")

    min_start: date | None = None
    max_end: date | None = None
    pair_windows: dict[str, tuple[date, date]] = {}
    for pair in target_pairs:
        inf_s, inf_e = infer_date_range(root_dir, pair)
        p_start = inf_s if start_date is None else start_date
        p_end = min(end_date, inf_e)
        validate_oos_guard(p_end, allow_oos=False)
        if p_start > p_end:
            raise ValueError(
                f"Invalid In-Sample window for {pair}: {p_start.isoformat()} > {p_end.isoformat()}"
            )
        pair_windows[pair] = (p_start, p_end)
        min_start = p_start if min_start is None else min(min_start, p_start)
        max_end = p_end if max_end is None else max(max_end, p_end)

    assert min_start is not None and max_end is not None

    with tempfile.TemporaryDirectory(prefix="adam_v71_bench_") as tmp_dir_raw:
        cache_dir = Path(tmp_dir_raw)
        scenarios: list[BacktestScenario] = []

        t_stream_0 = time.perf_counter()
        for pair in target_pairs:
            p_start, p_end = pair_windows[pair]
            spec = default_symbol_spec(pair)
            m1_bars, _ = load_date_range(root_dir, pair, p_start, p_end)
            full_stream = build_decision_stream(
                m1_bars,
                pair,
                BENCH_MODES,
                cfg,
                start_date=p_start,
                end_date=p_end,
                tick_size=spec.tick_size,
                pip_size=spec.pip_size,
                workers=eff_workers,
            )
            mode_paths: dict[Mode, Path] = {}
            for mode in BENCH_MODES:
                mode_stream = _split_mode_stream(full_stream, mode)
                s_path = cache_dir / f"{pair}_{mode}.jsonl.gz"
                save_decision_stream(s_path, mode_stream)
                mode_paths[mode] = s_path

            for mode in BENCH_MODES:
                for comm in COMMISSIONS_PER_LOT:
                    for variant in EXIT_VARIANTS:
                        scenarios.append(
                            BacktestScenario(
                                name=f"{mode}|{comm:.2f}|{pair}|{variant.name}",
                                stream_path=mode_paths[mode],
                                data_dir=root_dir,
                                config_path=cfg_path,
                                pair=pair,
                                modes=(mode,),
                                start_date=p_start,
                                end_date=p_end,
                                allow_oos=False,
                                initial_equity=initial_equity,
                                commission_per_lot=comm,
                                exit_override=variant.override,
                            )
                        )
        stream_build_seconds = time.perf_counter() - t_stream_0

        t_par_0 = time.perf_counter()
        par_outcomes = run_backtest_scenarios(scenarios, workers=eff_workers)
        parallel_seconds = time.perf_counter() - t_par_0

        sequential_seconds: float | None = None
        speedup: float | None = None
        parity_verified: bool | None = None
        if eff_workers == 1:
            sequential_seconds = parallel_seconds
            speedup = 1.0
            parity_verified = True
        elif measure_speedup:
            t_seq_0 = time.perf_counter()
            seq_outcomes = run_backtest_scenarios(scenarios, workers=1)
            sequential_seconds = time.perf_counter() - t_seq_0
            speedup = sequential_seconds / parallel_seconds if parallel_seconds > 0.0 else 0.0
            parity_verified = par_outcomes == seq_outcomes

    all_rows: list[AggregatedVariantRow] = []
    for comm in COMMISSIONS_PER_LOT:
        for mode in BENCH_MODES:
            all_rows.extend(
                _aggregate_group_rows(
                    par_outcomes,
                    mode=mode,
                    commission_per_lot=comm,
                    initial_equity=initial_equity,
                )
            )

    return BenchmarkReport(
        pairs=target_pairs,
        start_date=min_start,
        end_date=max_end,
        workers_used=eff_workers,
        stream_build_seconds=stream_build_seconds,
        parallel_seconds=parallel_seconds,
        sequential_seconds=sequential_seconds,
        speedup_vs_1_worker=speedup,
        parity_verified=parity_verified,
        rows=tuple(all_rows),
    )


def format_markdown_report(report: BenchmarkReport) -> str:
    """Render ranked Markdown comparison tables for ``$0`` and ``$7/lot`` commission."""
    lines: list[str] = [
        "# ADAM V7.1 In-Sample Exit Geometry Benchmark (Stage 2A)",
        "",
        f"- **Pairs Cached:** `{', '.join(report.pairs)}`",
        f"- **In-Sample Window (UTC):** `{report.start_date.isoformat()}` .. `{report.end_date.isoformat()}` (OOS sealed `>= {DEFAULT_OOS_START.isoformat()}` untouched)",
        f"- **Workers Used:** `{report.workers_used}`",
        f"- **IS Decision Stream Build Time:** `{report.stream_build_seconds:.2f}s`",
        f"- **Parallel Simulation Time ({report.workers_used} workers):** `{report.parallel_seconds:.2f}s`",
    ]
    if report.sequential_seconds is not None and report.speedup_vs_1_worker is not None:
        lines.append(
            f"- **Sequential Baseline Time (1 worker):** `{report.sequential_seconds:.2f}s` "
            f"(**{report.speedup_vs_1_worker:.2f}x speedup**, parity verified: `{report.parity_verified}`)"
        )
    lines.append("")

    for comm in COMMISSIONS_PER_LOT:
        comm_label = "$0/lot" if comm == 0.0 else f"${comm:.0f}/lot"
        for mode in BENCH_MODES:
            lines.append(f"## {mode.capitalize()} — {comm_label} Commission (Ranked)")
            lines.append("")
            lines.append(
                "| Rank | Variant | Trades | Win Rate % | Profit Factor | Net Return % | Max DD % | Avg R |"
            )
            lines.append(
                "|---:|---|---:|---:|---:|---:|---:|---:|"
            )
            group = [
                r
                for r in report.rows
                if r.mode == mode and r.commission_per_lot == comm
            ]
            for rank, row in enumerate(group, start=1):
                pf_str = "inf" if math.isinf(row.profit_factor) else f"{row.profit_factor:.2f}"
                lines.append(
                    f"| {rank} | `{row.variant}` | {row.trades} | {row.win_rate * 100:.2f}% | "
                    f"{pf_str} | {row.return_pct:+.2f}% | {row.max_drawdown_pct:.2f}% | {row.mean_r:+.3f}R |"
                )
            lines.append("")

    return "\n".join(lines)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Stage 2A parallel In-Sample V7.1 exit matrix benchmark."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--pair", action="append", default=None)
    parser.add_argument("--start", type=_parse_date, default=None)
    parser.add_argument("--end", type=_parse_date, default=DEFAULT_IS_END)
    parser.add_argument("--initial-equity", type=float, default=DEFAULT_INITIAL_EQUITY)
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Worker processes (0 = auto CPU-1 capped at 61, 1 = sequential).",
    )
    parser.add_argument(
        "--no-speedup-check",
        action="store_true",
        help="Skip running 1-worker timing comparison.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m tools.bench_v71_exits``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.workers < 0:
        parser.error("--workers must be >= 0")

    try:
        report = run_benchmark(
            config_path=args.config,
            data_dir=args.data_dir,
            pairs=args.pair,
            start_date=args.start,
            end_date=args.end,
            initial_equity=args.initial_equity,
            workers=args.workers,
            measure_speedup=not args.no_speedup_check,
        )
        print(format_markdown_report(report))
        return 0
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
