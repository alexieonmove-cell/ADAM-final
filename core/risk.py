"""Pure risk gating, score scaling, and 50/50 lot sizing for the isolated ``core`` brain."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

from core.types import (
    AccountState,
    OpenTrade,
    OrderPlan,
    PendingOrder,
    Reject,
    SizedOrderPlan,
    SymbolSpec,
)

EPS = 1e-12


@dataclass(frozen=True, slots=True)
class _RiskConfig:
    """Validated risk and threshold parameters extracted from configuration."""

    threshold: float
    scalp_pct: float
    swing_pct: float
    scale_at_70: float
    scale_at_90: float
    max_open_pct: float
    max_per_currency: int
    daily_loss_pct: float
    max_spread_pips: float


def _require_finite(value: Any, field: str) -> float:
    """Validate that ``value`` is a finite non-boolean real number."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{field} must be a finite number, got {value!r}")
    return float(value)


def _require_non_negative_finite(value: Any, field: str) -> float:
    """Validate that ``value`` is a finite real number >= 0.0."""
    num = _require_finite(value, field)
    if num < 0.0:
        raise ValueError(f"{field} must be >= 0.0, got {value!r}")
    return 0.0 if num == 0.0 else num


def _require_positive_finite(value: Any, field: str) -> float:
    """Validate that ``value`` is a finite real number > 0.0."""
    num = _require_finite(value, field)
    if num <= 0.0:
        raise ValueError(f"{field} must be > 0.0, got {value!r}")
    return num


def _require_non_negative_int(value: Any, field: str) -> int:
    """Validate that ``value`` is a non-boolean integer >= 0."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be an integer >= 0, got {value!r}")
    return value


def _split_currencies(pair: str) -> tuple[str, str]:
    """Split ``'EUR_USD'`` or 6-letter ``'EURUSD'`` into ``(base, quote)``."""
    if not isinstance(pair, str):
        raise ValueError(f"pair must be a string, got {pair!r}")

    if "_" in pair:
        parts = pair.split("_")
        if len(parts) != 2:
            raise ValueError(f"invalid currency pair format: {pair!r}")
        base, quote = parts
    elif len(pair) == 6:
        base, quote = pair[:3], pair[3:]
    else:
        raise ValueError(f"invalid currency pair format: {pair!r}")

    if (
        len(base) != 3
        or len(quote) != 3
        or not (base.isascii() and base.isalpha())
        or not (quote.isascii() and quote.isalpha())
    ):
        raise ValueError(f"invalid currency pair format: {pair!r}")
    return base.upper(), quote.upper()


def _parse_risk_config(config: Mapping[str, Any]) -> _RiskConfig:
    """Extract and validate ``score.threshold`` and ``risk.*`` configuration values."""
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")

    score_cfg = config.get("score")
    if not isinstance(score_cfg, Mapping) or "threshold" not in score_cfg:
        raise ValueError("config['score']['threshold'] is required")
    threshold = _require_non_negative_finite(score_cfg["threshold"], "score.threshold")
    if threshold > 100.0:
        raise ValueError(f"score.threshold must be <= 100.0, got {threshold!r}")

    risk_cfg = config.get("risk")
    if not isinstance(risk_cfg, Mapping):
        raise ValueError("config['risk'] must be a mapping")

    required_keys = (
        "scalp_pct",
        "swing_pct",
        "scale_at_70",
        "scale_at_90",
        "max_open_pct",
        "max_per_currency",
        "daily_loss_pct",
        "max_spread_pips",
    )
    for key in required_keys:
        if key not in risk_cfg:
            raise ValueError(f"missing required config['risk'][{key!r}]")

    return _RiskConfig(
        threshold=threshold,
        scalp_pct=_require_positive_finite(risk_cfg["scalp_pct"], "risk.scalp_pct"),
        swing_pct=_require_positive_finite(risk_cfg["swing_pct"], "risk.swing_pct"),
        scale_at_70=_require_non_negative_finite(
            risk_cfg["scale_at_70"],
            "risk.scale_at_70",
        ),
        scale_at_90=_require_non_negative_finite(
            risk_cfg["scale_at_90"],
            "risk.scale_at_90",
        ),
        max_open_pct=_require_positive_finite(
            risk_cfg["max_open_pct"],
            "risk.max_open_pct",
        ),
        max_per_currency=_require_non_negative_int(
            risk_cfg["max_per_currency"],
            "risk.max_per_currency",
        ),
        daily_loss_pct=_require_non_negative_finite(
            risk_cfg["daily_loss_pct"],
            "risk.daily_loss_pct",
        ),
        max_spread_pips=_require_non_negative_finite(
            risk_cfg["max_spread_pips"],
            "risk.max_spread_pips",
        ),
    )


def _resolve_spread(plan: OrderPlan, live_spread: float | None) -> float:
    """Return validated live spread or derive it from ``plan.score.raw_metrics``."""
    if live_spread is not None:
        return _require_non_negative_finite(live_spread, "live_spread")

    raw_metrics = dict(plan.score.raw_metrics)
    if "spread_r_ratio" not in raw_metrics:
        raise ValueError("missing 'spread_r_ratio' in plan.score.raw_metrics")
    spread_r_ratio = _require_non_negative_finite(
        raw_metrics["spread_r_ratio"],
        "plan.score.raw_metrics['spread_r_ratio']",
    )
    spread = spread_r_ratio * plan.r_distance
    if not math.isfinite(spread):
        raise ValueError(f"derived spread must be finite, got {spread!r}")
    return spread


def _reject(plan: OrderPlan, reason: str) -> Reject:
    """Build a structured ``Reject`` preserving pair, mode, timestamp, and score."""
    return Reject(
        pair=plan.pair,
        mode=plan.mode,
        bar_close_utc=plan.bar_close_utc,
        reason=reason,
        score=plan.score,
    )


def _floor_to_step(value: float, step: float) -> float:
    """Floor ``value`` down to an exact multiple of ``step`` (with EPS float guard)."""
    steps = math.floor((value / step) + EPS)
    return round(steps * step, 10)


def _compute_score_scale(score_total: float, cfg: _RiskConfig) -> float:
    """Compute linear risk scale from ``scale_at_70`` at threshold to ``scale_at_90`` at 90+."""
    if cfg.threshold >= 90.0:
        return cfg.scale_at_90
    clamped_score = min(90.0, max(cfg.threshold, score_total))
    return cfg.scale_at_70 + ((clamped_score - cfg.threshold) / (90.0 - cfg.threshold)) * (
        cfg.scale_at_90 - cfg.scale_at_70
    )


def approve(
    plan: OrderPlan,
    account: AccountState,
    open_positions: Sequence[OpenTrade],
    pending_orders: Sequence[PendingOrder],
    symbol_spec: SymbolSpec,
    config: Mapping[str, Any],
    *,
    live_spread: float | None = None,
) -> SizedOrderPlan | Reject:
    """Apply ordered risk gates and return a 50/50 ``SizedOrderPlan`` or ``Reject``."""
    if plan.pair != symbol_spec.pair:
        raise ValueError(
            f"plan.pair ({plan.pair!r}) does not match symbol_spec.pair ({symbol_spec.pair!r})"
        )
    if plan.mode not in ("scalp", "swing"):
        raise ValueError(f"unsupported plan.mode: {plan.mode!r}")

    for field_name, value in (
        ("plan.r_distance", plan.r_distance),
        ("account.utc_day_start_equity", account.utc_day_start_equity),
        ("symbol_spec.tick_size", symbol_spec.tick_size),
        ("symbol_spec.tick_value", symbol_spec.tick_value),
        ("symbol_spec.pip_size", symbol_spec.pip_size),
        ("symbol_spec.volume_min", symbol_spec.volume_min),
        ("symbol_spec.volume_step", symbol_spec.volume_step),
        ("symbol_spec.volume_max", symbol_spec.volume_max),
    ):
        _require_positive_finite(value, field_name)
    _require_non_negative_finite(plan.score.total, "plan.score.total")
    _require_non_negative_finite(account.equity, "account.equity")
    _require_finite(account.realized_pnl_utc_today, "account.realized_pnl_utc_today")
    _require_finite(account.floating_pnl, "account.floating_pnl")

    plan_base, plan_quote = _split_currencies(plan.pair)
    cfg = _parse_risk_config(config)
    spread = _resolve_spread(plan, live_spread)

    seen_ids: set[str] = set()
    currency_counts: dict[str, int] = {}
    current_risk_pct = 0.0

    for item in (*open_positions, *pending_orders):
        if item.idea_id in seen_ids:
            raise ValueError(
                f"duplicate idea_id across open_positions and pending_orders: {item.idea_id!r}"
            )
        seen_ids.add(item.idea_id)
        item_risk = _require_non_negative_finite(item.risk_pct, f"item[{item.idea_id!r}].risk_pct")
        current_risk_pct += item_risk
        for currency in set(_split_currencies(item.pair)):
            currency_counts[currency] = currency_counts.get(currency, 0) + 1

    # 1. Score threshold gate
    if plan.score.total + EPS < cfg.threshold:
        return _reject(plan, "SCORE_BELOW_THRESHOLD")

    # 2. Spread cap
    if spread > cfg.max_spread_pips * symbol_spec.pip_size + EPS:
        return _reject(plan, "SPREAD_TOO_WIDE")

    # 3. Daily loss cap (UTC day; positive floating PnL never offsets realized losses)
    effective_daily_pnl = account.realized_pnl_utc_today + min(0.0, account.floating_pnl)
    daily_loss_limit = -account.utc_day_start_equity * (cfg.daily_loss_pct / 100.0)
    if effective_daily_pnl <= daily_loss_limit + EPS:
        return _reject(plan, "DAILY_LOSS_CAP")

    # 4. Currency overlap cap
    if (
        currency_counts.get(plan_base, 0) >= cfg.max_per_currency
        or currency_counts.get(plan_quote, 0) >= cfg.max_per_currency
    ):
        return _reject(plan, "CURRENCY_CAP")

    # 5. Score-scaled risk budget & total exposure cap
    base_pct = cfg.scalp_pct if plan.mode == "scalp" else cfg.swing_pct
    target_risk_pct = base_pct * _compute_score_scale(plan.score.total, cfg)
    if current_risk_pct + target_risk_pct > cfg.max_open_pct + EPS:
        return _reject(plan, "MAX_OPEN_RISK_CAP")

    # 6. 50/50 lot sizing (floor to volume_step, never round up)
    if account.equity <= 0.0:
        return _reject(plan, "LOT_TOO_SMALL")

    target_risk_money = account.equity * (target_risk_pct / 100.0)
    risk_per_leg = target_risk_money / 2.0
    loss_per_lot = (plan.r_distance / symbol_spec.tick_size) * symbol_spec.tick_value
    if not math.isfinite(loss_per_lot) or loss_per_lot <= 0.0:
        raise ValueError(f"loss_per_lot must be finite and > 0, got {loss_per_lot!r}")

    raw_lot = risk_per_leg / loss_per_lot
    lot_per_leg = _floor_to_step(raw_lot, symbol_spec.volume_step)

    if lot_per_leg > symbol_spec.volume_max:
        lot_per_leg = _floor_to_step(symbol_spec.volume_max, symbol_spec.volume_step)

    if lot_per_leg + EPS < symbol_spec.volume_min:
        return _reject(plan, "LOT_TOO_SMALL")

    actual_risk_money = round((lot_per_leg * 2.0) * loss_per_lot, 10)
    actual_risk_pct = round((actual_risk_money / account.equity) * 100.0, 10)

    return SizedOrderPlan(
        plan=plan,
        total_risk_pct=actual_risk_pct,
        risk_money=actual_risk_money,
        lot_t1=lot_per_leg,
        lot_t2=lot_per_leg,
    )


__all__ = ["EPS", "approve"]
