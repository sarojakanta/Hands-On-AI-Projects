"""Point-in-time feature engineering.

One incremental engine serves both batch scoring (all history replayed in order) and single
transaction scoring (the customer's prior history replayed). Because both paths run the same
code over the same events, offline and online features cannot drift apart.

Rules for correctness:
- Features for a transaction use only events strictly before it: transactions ordered by
  (occurred_at, id), and login events with occurred_at <= the transaction time.
- Ground-truth labels never enter the engine: the event types below have no label fields.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime

TRANSACTION_TYPES = ("TRANSFER", "WITHDRAWAL", "DEPOSIT", "CARD_PURCHASE", "ONLINE_PURCHASE", "BILL_PAYMENT")
CHANNELS = ("BRANCH", "ATM", "POS", "ONLINE", "MOBILE")
DIGITAL_CHANNELS = frozenset({"ONLINE", "MOBILE"})
PHYSICAL_CHANNELS = frozenset({"POS", "ATM", "BRANCH"})
INFLOW_TYPES = frozenset({"DEPOSIT"})

MIN_HISTORY = 5  # fewer prior transactions than this: amount statistics fall back to neutral values
MAX_GAP_SECONDS = 30 * 24 * 3600.0
MAX_BENEFICIARY_AGE_HOURS = 24 * 365.0
INFLOW_WINDOW_SECONDS = 6 * 3600
VELOCITY_1H = 3600
VELOCITY_24H = 24 * 3600
LOGIN_WINDOW_SECONDS = 3600

FEATURE_NAMES: tuple[str, ...] = (
    "amount_log",
    "amount_zscore",
    "amount_ratio_median",
    "amount_ratio_type_median",
    "amount_ratio_max",
    "history_count",
    "txn_count_1h",
    "txn_count_24h",
    "same_merchant_count_1h",
    "seconds_since_last_txn",
    "hour_of_day",
    "is_night",
    "night_share_history",
    "is_foreign",
    "new_country",
    "country_share_history",
    "new_city",
    "distance_from_last_km",
    "geo_speed_kmh",
    "has_beneficiary",
    "beneficiary_age_hours",
    "beneficiary_first_payment",
    "beneficiary_foreign",
    "beneficiary_internal",
    "has_merchant",
    "merchant_high_risk",
    "merchant_first_use",
    "is_digital",
    "new_device",
    "new_ip",
    "device_shared_customers",
    "failed_logins_1h",
    "inflow_6h_log",
    "pass_through_ratio",
    *(f"type_{t}" for t in TRANSACTION_TYPES),
    *(f"channel_{c}" for c in CHANNELS),
)


@dataclass(frozen=True)
class TxnEvent:
    id: str
    customer_id: str
    occurred_at: datetime
    amount: float
    transaction_type: str
    channel: str
    country: str
    city: str
    latitude: float | None = None
    longitude: float | None = None
    device_id: str | None = None
    ip_address: str | None = None
    merchant_id: str | None = None
    beneficiary_id: str | None = None


@dataclass(frozen=True)
class LoginEvent:
    customer_id: str
    occurred_at: datetime
    outcome: str
    device_id: str | None = None


@dataclass(frozen=True)
class BeneficiaryInfo:
    id: str
    added_on: datetime
    country: str
    internal_account_id: str | None = None


@dataclass(frozen=True)
class MerchantInfo:
    id: str
    is_high_risk: bool


@dataclass
class _CustomerState:
    debit_log_amounts: list[float] = field(default_factory=list)
    amounts_by_direction: dict[bool, list[float]] = field(default_factory=lambda: {True: [], False: []})
    amounts_by_type: dict[str, list[float]] = field(default_factory=dict)
    recent: deque[tuple[float, str | None]] = field(default_factory=deque)  # (epoch, merchant_id), last 24h
    inflows: deque[tuple[float, float]] = field(default_factory=deque)  # (epoch, amount), last 6h
    failed_logins: deque[float] = field(default_factory=deque)
    last_time: float | None = None
    last_geo: tuple[float, float, float] | None = None  # (epoch, lat, lon) of last card-present txn
    countries: Counter[str] = field(default_factory=Counter)
    cities: set[str] = field(default_factory=set)
    devices: set[str] = field(default_factory=set)
    ips: set[str] = field(default_factory=set)
    merchants: set[str] = field(default_factory=set)
    paid_beneficiaries: set[str] = field(default_factory=set)
    night_count: int = 0
    count: int = 0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _ratio(value: float, history: list[float], minimum: int) -> float:
    if len(history) < minimum:
        return 1.0
    median = statistics.median(history)
    return value / median if median > 0 else 1.0


class FeatureEngine:
    """Feed events in chronological order; ask for features before observing each transaction."""

    def __init__(
        self,
        home_countries: dict[str, str],
        beneficiaries: dict[str, BeneficiaryInfo],
        merchants: dict[str, MerchantInfo],
    ) -> None:
        self.home_countries = home_countries
        self.beneficiaries = beneficiaries
        self.merchants = merchants
        self._customers: dict[str, _CustomerState] = {}
        self._device_customers: dict[str, set[str]] = {}

    def _state(self, customer_id: str) -> _CustomerState:
        state = self._customers.get(customer_id)
        if state is None:
            state = self._customers[customer_id] = _CustomerState()
        return state

    # ---------------------------------------------------------------- observe
    def observe_login(self, event: LoginEvent) -> None:
        if event.outcome == "FAILED":
            self._state(event.customer_id).failed_logins.append(event.occurred_at.timestamp())

    def observe_txn(self, txn: TxnEvent) -> None:
        s = self._state(txn.customer_id)
        t = txn.occurred_at.timestamp()
        is_inflow = txn.transaction_type in INFLOW_TYPES
        s.amounts_by_direction[is_inflow].append(txn.amount)
        s.amounts_by_type.setdefault(txn.transaction_type, []).append(txn.amount)
        if not is_inflow:
            s.debit_log_amounts.append(math.log1p(txn.amount))
            s.recent.append((t, txn.merchant_id))
        else:
            s.inflows.append((t, txn.amount))
        if txn.channel in PHYSICAL_CHANNELS and txn.latitude is not None and txn.longitude is not None:
            s.last_geo = (t, txn.latitude, txn.longitude)
        s.last_time = t
        s.countries[txn.country] += 1
        s.cities.add(txn.city)
        if txn.device_id:
            s.devices.add(txn.device_id)
            self._device_customers.setdefault(txn.device_id, set()).add(txn.customer_id)
        if txn.ip_address:
            s.ips.add(txn.ip_address)
        if txn.merchant_id:
            s.merchants.add(txn.merchant_id)
        if txn.beneficiary_id:
            s.paid_beneficiaries.add(txn.beneficiary_id)
        if txn.occurred_at.hour < 6:
            s.night_count += 1
        s.count += 1

    # --------------------------------------------------------------- features
    def features(self, txn: TxnEvent) -> dict[str, float]:
        s = self._state(txn.customer_id)
        t = txn.occurred_at.timestamp()
        while s.recent and s.recent[0][0] <= t - VELOCITY_24H:
            s.recent.popleft()
        while s.inflows and s.inflows[0][0] <= t - INFLOW_WINDOW_SECONDS:
            s.inflows.popleft()
        while s.failed_logins and s.failed_logins[0] < t - LOGIN_WINDOW_SECONDS:
            s.failed_logins.popleft()

        is_inflow = txn.transaction_type in INFLOW_TYPES
        amount = txn.amount
        log_amount = math.log1p(amount)
        direction_hist = s.amounts_by_direction[is_inflow]

        zscore = 0.0
        if not is_inflow and len(s.debit_log_amounts) >= MIN_HISTORY:
            sd = statistics.pstdev(s.debit_log_amounts)
            if sd > 1e-9:
                zscore = (log_amount - statistics.fmean(s.debit_log_amounts)) / sd

        home = self.home_countries.get(txn.customer_id, txn.country)
        is_foreign = txn.country != home

        distance = speed = 0.0
        if (txn.channel in PHYSICAL_CHANNELS and s.last_geo is not None
                and txn.latitude is not None and txn.longitude is not None):
            prev_t, prev_lat, prev_lon = s.last_geo
            distance = haversine_km(prev_lat, prev_lon, txn.latitude, txn.longitude)
            hours = max((t - prev_t) / 3600.0, 1 / 60)
            speed = distance / hours

        ben = self.beneficiaries.get(txn.beneficiary_id) if txn.beneficiary_id else None
        merchant = self.merchants.get(txn.merchant_id) if txn.merchant_id else None
        is_digital = txn.channel in DIGITAL_CHANNELS
        inflow_6h = sum(a for _, a in s.inflows)
        shared = 0
        if txn.device_id:
            shared = len(self._device_customers.get(txn.device_id, set()) - {txn.customer_id})

        f: dict[str, float] = {
            "amount_log": log_amount,
            "amount_zscore": zscore,
            "amount_ratio_median": _ratio(amount, direction_hist, MIN_HISTORY),
            "amount_ratio_type_median": _ratio(amount, s.amounts_by_type.get(txn.transaction_type, []), 3),
            "amount_ratio_max": (amount / max(direction_hist)) if len(direction_hist) >= MIN_HISTORY else 1.0,
            "history_count": float(s.count),
            "txn_count_1h": float(sum(1 for ts, _ in s.recent if ts > t - VELOCITY_1H)) if not is_inflow else 0.0,
            "txn_count_24h": float(len(s.recent)) if not is_inflow else 0.0,
            "same_merchant_count_1h": float(sum(1 for ts, m in s.recent if m and m == txn.merchant_id
                                                and ts > t - VELOCITY_1H)),
            "seconds_since_last_txn": min(t - s.last_time, MAX_GAP_SECONDS) if s.last_time else MAX_GAP_SECONDS,
            "hour_of_day": float(txn.occurred_at.hour),
            "is_night": float(txn.occurred_at.hour < 6),
            "night_share_history": s.night_count / s.count if s.count else 0.0,
            "is_foreign": float(is_foreign),
            "new_country": float(is_foreign and s.countries[txn.country] == 0),
            "country_share_history": s.countries[txn.country] / s.count if s.count else 0.0,
            "new_city": float(s.count > 0 and txn.city not in s.cities),
            "distance_from_last_km": distance,
            "geo_speed_kmh": speed,
            "has_beneficiary": float(ben is not None),
            "beneficiary_age_hours": (min(max((t - ben.added_on.timestamp()) / 3600.0, 0.0), MAX_BENEFICIARY_AGE_HOURS)
                                      if ben else MAX_BENEFICIARY_AGE_HOURS),
            "beneficiary_first_payment": float(ben is not None and ben.id not in s.paid_beneficiaries),
            "beneficiary_foreign": float(ben is not None and ben.country != home),
            "beneficiary_internal": float(ben is not None and ben.internal_account_id is not None),
            "has_merchant": float(merchant is not None),
            "merchant_high_risk": float(bool(merchant and merchant.is_high_risk)),
            "merchant_first_use": float(merchant is not None and merchant.id not in s.merchants),
            "is_digital": float(is_digital),
            "new_device": float(is_digital and bool(txn.device_id) and txn.device_id not in s.devices),
            "new_ip": float(is_digital and bool(txn.ip_address) and txn.ip_address not in s.ips),
            "device_shared_customers": float(shared),
            "failed_logins_1h": float(len(s.failed_logins)),
            "inflow_6h_log": math.log1p(inflow_6h),
            "pass_through_ratio": min(amount / inflow_6h, 10.0) if (not is_inflow and inflow_6h > 0) else 0.0,
        }
        for ttype in TRANSACTION_TYPES:
            f[f"type_{ttype}"] = float(txn.transaction_type == ttype)
        for channel in CHANNELS:
            f[f"channel_{channel}"] = float(txn.channel == channel)
        return f

    # ------------------------------------------------------------------ replay
    def replay(
        self,
        transactions: Iterable[TxnEvent],
        logins: Iterable[LoginEvent] = (),
        *,
        emit: set[str] | None = None,
    ) -> Iterator[tuple[TxnEvent, dict[str, float]]]:
        """Process events chronologically; yield (txn, features) for txns in ``emit`` (None = all)."""
        events: list[tuple[datetime, int, str, TxnEvent | LoginEvent]] = [
            (e.occurred_at, 0, "", e) for e in logins
        ]
        events += [(t.occurred_at, 1, t.id, t) for t in transactions]
        events.sort(key=lambda e: (e[0], e[1], e[2]))
        for _, kind, _, event in events:
            if kind == 0:
                self.observe_login(event)  # type: ignore[arg-type]
                continue
            txn: TxnEvent = event  # type: ignore[assignment]
            if emit is None or txn.id in emit:
                yield txn, self.features(txn)
            self.observe_txn(txn)


def to_vector(features: dict[str, float]) -> list[float]:
    return [float(features[name]) for name in FEATURE_NAMES]
