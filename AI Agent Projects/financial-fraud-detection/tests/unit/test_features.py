from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from ml.features import (
    FEATURE_NAMES,
    BeneficiaryInfo,
    FeatureEngine,
    LoginEvent,
    MerchantInfo,
    TxnEvent,
    haversine_km,
    to_vector,
)

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
NYC = (40.71, -74.01)
LAGOS = (6.52, 3.38)


def txn(n: int, minutes: float, *, customer: str = "C1", amount: float = 50.0, ttype: str = "CARD_PURCHASE",
        channel: str = "POS", country: str = "US", city: str = "New York", geo=NYC, **kw) -> TxnEvent:  # type: ignore[no-untyped-def]
    return TxnEvent(id=f"T{n:04d}", customer_id=customer, occurred_at=T0 + timedelta(minutes=minutes),
                    amount=amount, transaction_type=ttype, channel=channel, country=country, city=city,
                    latitude=geo[0] if geo else None, longitude=geo[1] if geo else None, **kw)


def engine(**kw) -> FeatureEngine:  # type: ignore[no-untyped-def]
    bens = {"B_OLD": BeneficiaryInfo("B_OLD", T0 - timedelta(days=200), "US"),
            "B_NEW": BeneficiaryInfo("B_NEW", T0 + timedelta(days=9, hours=23), "NG"),
            "B_INT": BeneficiaryInfo("B_INT", T0 - timedelta(days=5), "US", internal_account_id="ACC-2")}
    merchants = {"M1": MerchantInfo("M1", False), "M_RISK": MerchantInfo("M_RISK", True)}
    return FeatureEngine({"C1": "US", "C2": "US", "C3": "US"}, bens, merchants)


def history(days: int = 10, per_day: int = 2) -> list[TxnEvent]:
    out, n = [], 0
    for d in range(days):
        for k in range(per_day):
            n += 1
            out.append(txn(n, d * 1440 + k * 180, amount=40 + 10 * k, merchant_id="M1", device_id="DEV1"))
    return out


def features_for(events: list[TxnEvent], target: TxnEvent, logins=(), eng=None) -> dict[str, float]:  # type: ignore[no-untyped-def]
    eng = eng or engine()
    return dict(next(f for t, f in eng.replay([*events, target], logins, emit={target.id})))


def test_feature_vector_matches_names() -> None:
    f = features_for([], txn(1, 0))
    assert list(f) == list(FEATURE_NAMES)
    assert len(to_vector(f)) == len(FEATURE_NAMES)


def test_no_ground_truth_reaches_the_engine() -> None:
    fields = {f.name for f in dataclasses.fields(TxnEvent)} | {f.name for f in dataclasses.fields(LoginEvent)}
    assert not any("fraud" in name or "label" in name or "mule" in name for name in fields | set(FEATURE_NAMES))


def test_cold_start_uses_neutral_values() -> None:
    f = features_for([], txn(1, 0, amount=9_999))
    assert f["history_count"] == 0 and f["amount_zscore"] == 0 and f["amount_ratio_median"] == 1
    assert f["seconds_since_last_txn"] == 30 * 24 * 3600


def test_amount_statistics_compare_with_history() -> None:
    f = features_for(history(), txn(999, 10 * 1440, amount=2_000, merchant_id="M1"))
    assert f["history_count"] == 20
    assert f["amount_ratio_median"] == pytest.approx(2_000 / 45)
    assert f["amount_zscore"] > 3


def test_future_events_never_change_past_features() -> None:
    target = txn(500, 5 * 1440 + 30, amount=300)
    later = [txn(900 + i, 6 * 1440 + i, amount=10_000, device_id="X", country="NG") for i in range(5)]
    before = features_for(history(5), target)
    with_future = features_for(history(5) + later, target)
    assert before == with_future


def test_velocity_and_same_merchant_windows() -> None:
    base = [txn(i, i * 5, merchant_id="M1") for i in range(6)]  # 6 txns in 25 minutes
    f = features_for(base, txn(99, 30, merchant_id="M1"))
    assert f["txn_count_1h"] == 6 and f["same_merchant_count_1h"] == 6
    f_late = features_for(base, txn(99, 30 + 61, merchant_id="M1"))
    assert f_late["txn_count_1h"] < 6 and f_late["txn_count_24h"] == 6


def test_ties_are_ordered_by_id() -> None:
    a, b = txn(1, 0), txn(2, 0)
    f = dict(engine().replay([b, a]))
    by_id = {t.id: feats for t, feats in engine().replay([b, a])}
    assert by_id["T0001"]["history_count"] == 0 and by_id["T0002"]["history_count"] == 1
    assert len(f) == 2


def test_impossible_travel_and_new_country() -> None:
    home = txn(500, 6 * 1440)  # after the 6 days of history
    abroad = txn(9999, 6 * 1440 + 60, country="NG", city="Lagos", geo=LAGOS)
    f = features_for([*history(6), home], abroad)
    distance = haversine_km(*NYC, *LAGOS)
    assert f["distance_from_last_km"] == pytest.approx(distance)
    assert f["geo_speed_kmh"] == pytest.approx(distance, rel=1e-6)
    assert f["is_foreign"] == 1 and f["new_country"] == 1 and f["new_city"] == 1


def test_online_transactions_do_not_create_travel_speed() -> None:
    f = features_for([txn(1, 0)], txn(2, 5, channel="ONLINE", ttype="ONLINE_PURCHASE", geo=LAGOS, country="US"))
    assert f["geo_speed_kmh"] == 0


def test_beneficiary_features() -> None:
    target_new = txn(50, 10 * 1440, ttype="TRANSFER", channel="MOBILE", beneficiary_id="B_NEW", amount=900)
    f = features_for(history(), target_new)
    assert f["has_beneficiary"] == 1 and f["beneficiary_age_hours"] == pytest.approx(1.0)
    assert f["beneficiary_first_payment"] == 1 and f["beneficiary_foreign"] == 1
    paid_before = [txn(60, 1440, ttype="TRANSFER", channel="MOBILE", beneficiary_id="B_INT")]
    f2 = features_for(paid_before, txn(61, 2 * 1440, ttype="TRANSFER", channel="MOBILE", beneficiary_id="B_INT"))
    assert f2["beneficiary_first_payment"] == 0 and f2["beneficiary_internal"] == 1


def test_pass_through_ratio() -> None:
    inflow = txn(1, 0, ttype="DEPOSIT", channel="ONLINE", amount=4_000, geo=None)
    out = txn(2, 90, ttype="TRANSFER", channel="ONLINE", amount=3_600, beneficiary_id="B_OLD", geo=None)
    f = features_for([inflow], out)
    assert f["pass_through_ratio"] == pytest.approx(0.9)
    later = dataclasses.replace(out, occurred_at=inflow.occurred_at + timedelta(hours=7))
    assert features_for([inflow], later)["pass_through_ratio"] == 0


def test_shared_device_counts_other_customers_before_the_transaction() -> None:
    others = [txn(1, 0, customer="C2", channel="ONLINE", ttype="ONLINE_PURCHASE", device_id="SHARED", geo=None),
              txn(2, 5, customer="C3", channel="ONLINE", ttype="ONLINE_PURCHASE", device_id="SHARED", geo=None)]
    target = txn(3, 10, channel="ONLINE", ttype="ONLINE_PURCHASE", device_id="SHARED", geo=None)
    f = features_for(others, target)
    assert f["device_shared_customers"] == 2 and f["new_device"] == 1


def test_failed_logins_window_includes_same_instant_and_excludes_older() -> None:
    target = txn(1, 120, channel="ONLINE", ttype="TRANSFER", beneficiary_id="B_OLD", geo=None)
    logins = [LoginEvent("C1", target.occurred_at - timedelta(minutes=m), "FAILED") for m in (0, 10, 59)]
    logins += [LoginEvent("C1", target.occurred_at - timedelta(minutes=61), "FAILED"),
               LoginEvent("C1", target.occurred_at - timedelta(minutes=5), "SUCCESS"),
               LoginEvent("C2", target.occurred_at, "FAILED")]
    assert features_for([], target, logins)["failed_logins_1h"] == 3


def test_new_device_only_for_digital_channels() -> None:
    f = features_for(history(), txn(99, 10 * 1440, device_id="BRAND-NEW"))  # POS
    assert f["new_device"] == 0
    f2 = features_for(history(), txn(99, 10 * 1440, channel="ONLINE", ttype="ONLINE_PURCHASE",
                                     device_id="BRAND-NEW", merchant_id="M_RISK"))
    assert f2["new_device"] == 1 and f2["merchant_high_risk"] == 1 and f2["merchant_first_use"] == 1
