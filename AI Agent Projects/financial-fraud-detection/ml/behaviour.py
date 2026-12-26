"""Customer behaviour profile: what is normal for this customer, and what changed recently."""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from ml.features import LoginEvent, TxnEvent


def _amount_stats(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"count": len(values), "mean": round(statistics.fmean(values), 2),
            "median": round(statistics.median(values), 2), "max": round(max(values), 2)}


def build_profile(
    transactions: Sequence[TxnEvent],
    logins: Sequence[LoginEvent],
    *,
    as_of: datetime,
    beneficiaries_added: Sequence[datetime] = (),
    recent_days: int = 7,
    baseline_days: int = 30,
) -> dict[str, Any]:
    """Profile from events before ``as_of``. Compares the last ``recent_days`` with the
    ``baseline_days`` before them."""
    txns = sorted((t for t in transactions if t.occurred_at < as_of), key=lambda t: t.occurred_at)
    recent_start = as_of - timedelta(days=recent_days)
    baseline_start = recent_start - timedelta(days=baseline_days)
    recent = [t for t in txns if t.occurred_at >= recent_start]
    baseline = [t for t in txns if baseline_start <= t.occurred_at < recent_start]

    def daily(rows: list[TxnEvent], days: int) -> dict[str, float]:
        return {"transactions_per_day": round(len(rows) / days, 2),
                "amount_per_day": round(sum(t.amount for t in rows) / days, 2)}

    by_type: dict[str, list[float]] = {}
    for t in txns:
        by_type.setdefault(t.transaction_type, []).append(t.amount)
    hours = Counter(t.occurred_at.hour for t in txns)
    countries = Counter(t.country for t in txns)
    cities = Counter(t.city for t in txns)
    devices = Counter(t.device_id for t in txns if t.device_id)
    prior_logins = [e for e in logins if e.occurred_at < as_of]
    recent_logins = [e for e in prior_logins if e.occurred_at >= recent_start]

    recent_daily, baseline_daily = daily(recent, recent_days), daily(baseline, baseline_days)

    def change(key: str) -> float | None:
        base = baseline_daily[key]
        return round(recent_daily[key] / base, 2) if base > 0 else None

    return {
        "as_of": as_of.isoformat(),
        "transaction_count": len(txns),
        "first_seen": txns[0].occurred_at.isoformat() if txns else None,
        "amounts_by_type": {k: _amount_stats(v) for k, v in sorted(by_type.items())},
        "typical_hours": [h for h, _ in hours.most_common(5)],
        "night_share": round(sum(n for h, n in hours.items() if h < 6) / len(txns), 3) if txns else 0.0,
        "countries": dict(countries.most_common(5)),
        "cities": dict(cities.most_common(5)),
        "distinct_devices": len(devices),
        "distinct_beneficiaries_paid": len({t.beneficiary_id for t in txns if t.beneficiary_id}),
        "beneficiaries_added_recent": sum(1 for d in beneficiaries_added if recent_start <= d < as_of),
        "logins": {"total": len(prior_logins),
                   "failed_total": sum(1 for e in prior_logins if e.outcome == "FAILED"),
                   "failed_recent": sum(1 for e in recent_logins if e.outcome == "FAILED"),
                   "distinct_devices_recent": len({e.device_id for e in recent_logins if e.device_id})},
        "activity": {"recent": recent_daily, "baseline": baseline_daily,
                     "count_change_ratio": change("transactions_per_day"),
                     "amount_change_ratio": change("amount_per_day"),
                     "recent_days": recent_days, "baseline_days": baseline_days},
    }
