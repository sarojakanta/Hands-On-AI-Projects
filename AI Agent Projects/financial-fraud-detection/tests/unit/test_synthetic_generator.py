from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from models.enums import FraudPattern, LoginOutcome, TransactionType
from services.synthetic_data import GeneratorConfig, SyntheticDataGenerator
from tests.conftest import SMALL_FRAUD, small_config


@pytest.fixture(scope="module")
def dataset():  # type: ignore[no-untyped-def]
    return SyntheticDataGenerator(small_config()).generate()


def test_same_seed_produces_identical_data() -> None:
    a = SyntheticDataGenerator(small_config(seed=11)).generate()
    b = SyntheticDataGenerator(small_config(seed=11)).generate()
    assert a.summary() == b.summary()
    assert a.transactions == b.transactions
    assert a.login_events == b.login_events


def test_different_seed_produces_different_data() -> None:
    a = SyntheticDataGenerator(small_config(seed=1)).generate()
    b = SyntheticDataGenerator(small_config(seed=2)).generate()
    assert a.transactions != b.transactions


def test_counts_follow_config(dataset) -> None:  # type: ignore[no-untyped-def]
    assert len(dataset.customers) == 60
    assert len(dataset.accounts) >= 60
    assert len(dataset.transactions) > 1000


def test_every_fraud_pattern_is_present(dataset) -> None:  # type: ignore[no-untyped-def]
    present = {t["fraud_pattern"] for t in dataset.transactions}
    assert set(FraudPattern) <= present


def test_labels_are_consistent(dataset) -> None:  # type: ignore[no-untyped-def]
    for t in dataset.transactions:
        assert t["is_fraud_label"] == (t["fraud_pattern"] != FraudPattern.NONE)
    fraud_share = sum(t["is_fraud_label"] for t in dataset.transactions) / len(dataset.transactions)
    assert 0 < fraud_share < 0.05  # fraud is rare, as in real data


def test_fraud_only_inside_fraud_window(dataset) -> None:  # type: ignore[no-untyped-def]
    cfg = dataset.config
    window_start = cfg.end_date - timedelta(days=cfg.fraud_window_days)
    for t in dataset.transactions:
        if t["is_fraud_label"]:
            assert window_start <= t["occurred_at"] < cfg.end_date + timedelta(days=1)


def test_referential_integrity(dataset) -> None:  # type: ignore[no-untyped-def]
    customers = {c["id"] for c in dataset.customers}
    accounts = {a["id"]: a for a in dataset.accounts}
    cards = {c["id"] for c in dataset.cards}
    merchants = {m["id"] for m in dataset.merchants}
    beneficiaries = {b["id"]: b for b in dataset.beneficiaries}

    assert all(a["customer_id"] in customers for a in accounts.values())
    for b in beneficiaries.values():
        assert b["customer_id"] in customers
        assert b["internal_account_id"] is None or b["internal_account_id"] in accounts
    for t in dataset.transactions:
        assert t["customer_id"] in customers
        assert accounts[t["account_id"]]["customer_id"] == t["customer_id"]
        assert t["card_id"] is None or t["card_id"] in cards
        assert t["merchant_id"] is None or t["merchant_id"] in merchants
        if t["beneficiary_id"]:
            assert beneficiaries[t["beneficiary_id"]]["customer_id"] == t["customer_id"]
    assert len({t["id"] for t in dataset.transactions}) == len(dataset.transactions)


def test_all_datetimes_are_timezone_aware(dataset) -> None:  # type: ignore[no-untyped-def]
    assert all(t["occurred_at"].tzinfo is not None for t in dataset.transactions)
    assert all(e["occurred_at"].tzinfo is not None for e in dataset.login_events)


def test_no_sensitive_real_world_data(dataset) -> None:  # type: ignore[no-untyped-def]
    assert all(c["email"].endswith("@example.com") for c in dataset.customers)
    assert all(c["phone"].startswith("+1-555-") for c in dataset.customers)
    for card in dataset.cards:
        assert "*" * 11 in card["masked_pan"]
        assert "cvv" not in card
    ips = {t["ip_address"] for t in dataset.transactions if t["ip_address"]}
    # Private (10/8) and RFC 5737 documentation ranges only.
    assert all(ip.startswith(("10.", "192.0.2.", "198.51.100.", "203.0.113.")) for ip in ips)


def test_account_takeover_has_failed_logins_from_new_device(dataset) -> None:  # type: ignore[no-untyped-def]
    ato = [t for t in dataset.transactions if t["fraud_pattern"] == FraudPattern.ACCOUNT_TAKEOVER]
    assert ato
    for t in ato:
        prior_failures = [
            e for e in dataset.login_events
            if e["customer_id"] == t["customer_id"]
            and e["outcome"] == LoginOutcome.FAILED
            and e["device_id"] == t["device_id"]
            and e["occurred_at"] < t["occurred_at"]
        ]
        assert len(prior_failures) >= 3


def test_new_beneficiary_fraud_uses_recently_added_payee(dataset) -> None:  # type: ignore[no-untyped-def]
    bens = {b["id"]: b for b in dataset.beneficiaries}
    rows = [t for t in dataset.transactions if t["fraud_pattern"] == FraudPattern.NEW_BENEFICIARY]
    assert rows
    for t in rows:
        assert t["occurred_at"] - bens[t["beneficiary_id"]]["added_on"] < timedelta(hours=1)


def test_rapid_repeated_burst_is_tight(dataset) -> None:  # type: ignore[no-untyped-def]
    bursts: dict[str, list] = defaultdict(list)
    for t in dataset.transactions:
        if t["fraud_pattern"] == FraudPattern.RAPID_REPEATED:
            bursts[t["customer_id"]].append(t["occurred_at"])
    assert len(bursts) == SMALL_FRAUD.rapid_repeated
    for times in bursts.values():
        assert len(times) >= 6
        assert max(times) - min(times) <= timedelta(minutes=30)


def test_money_mule_ring_shares_device_and_collector(dataset) -> None:  # type: ignore[no-untyped-def]
    mules = {c["id"] for c in dataset.customers if c["is_synthetic_mule"]}
    assert len(mules) == SMALL_FRAUD.mules_per_ring
    bens = {b["id"]: b for b in dataset.beneficiaries}
    outgoing = [
        t for t in dataset.transactions
        if t["customer_id"] in mules and t["fraud_pattern"] == FraudPattern.MONEY_MULE
        and t["transaction_type"] == TransactionType.TRANSFER
    ]
    assert outgoing
    assert len({t["device_id"] for t in outgoing}) == 1
    assert len({bens[t["beneficiary_id"]]["account_number"] for t in outgoing}) == 1
    # Victims pay into internal mule accounts.
    victim_payments = [
        t for t in dataset.transactions
        if t["customer_id"] not in mules and t["fraud_pattern"] == FraudPattern.MONEY_MULE
    ]
    assert victim_payments
    assert all(bens[t["beneficiary_id"]]["internal_account_id"] for t in victim_payments)


def test_csv_export(dataset, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    paths = dataset.to_csv(tmp_path)
    assert {p.name for p in paths} == {f"{name}.csv" for name in dataset.tables()}
    header = (tmp_path / "transactions.csv").read_text(encoding="utf-8").splitlines()[0]
    assert "is_fraud_label" in header and "_seq" not in header


def test_config_rejects_impossible_fraud_volume() -> None:
    with pytest.raises(ValidationError):
        GeneratorConfig(num_customers=20)  # default fraud scenarios need far more customers


def test_config_rejects_fraud_window_longer_than_history() -> None:
    with pytest.raises(ValidationError):
        GeneratorConfig(days=20, fraud_window_days=20)
