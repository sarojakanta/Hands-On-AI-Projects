from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np
import pytest

from ml.features import FEATURE_NAMES, BeneficiaryInfo, FeatureEngine, LoginEvent, MerchantInfo, TxnEvent, to_vector
from ml.model import FraudModel, ModelIntegrityError, train_model
from services.synthetic_data import SyntheticDataGenerator
from tests.conftest import small_config


@pytest.fixture(scope="module")
def training_data():  # type: ignore[no-untyped-def]
    ds = SyntheticDataGenerator(small_config(seed=3)).generate()
    engine = FeatureEngine(
        {c["id"]: c["home_country"] for c in ds.customers},
        {b["id"]: BeneficiaryInfo(b["id"], b["added_on"], b["country"], b["internal_account_id"])
         for b in ds.beneficiaries},
        {m["id"]: MerchantInfo(m["id"], m["is_high_risk"]) for m in ds.merchants},
    )
    txns = [TxnEvent(id=t["id"], customer_id=t["customer_id"], occurred_at=t["occurred_at"], amount=float(t["amount"]),
                     transaction_type=t["transaction_type"].value, channel=t["channel"].value, country=t["country"],
                     city=t["city"], latitude=t["latitude"], longitude=t["longitude"], device_id=t["device_id"],
                     ip_address=t["ip_address"], merchant_id=t["merchant_id"], beneficiary_id=t["beneficiary_id"])
            for t in ds.transactions]
    logins = [LoginEvent(e["customer_id"], e["occurred_at"], e["outcome"].value, e["device_id"]) for e in ds.login_events]
    labels = {t["id"]: int(t["is_fraud_label"]) for t in ds.transactions}
    rows = list(engine.replay(txns, logins))
    X = np.array([to_vector(f) for _, f in rows], dtype=np.float32)
    y = np.array([labels[t.id] for t, _ in rows])
    groups = np.array([t.customer_id for t, _ in rows])
    return X, y, groups


@pytest.fixture(scope="module")
def trained(training_data):  # type: ignore[no-untyped-def]
    X, y, groups = training_data
    return train_model(X, y, groups, version="unit-1", seed=7)


def test_training_reports_grouped_holdout_metrics(trained, training_data) -> None:  # type: ignore[no-untyped-def]
    m = trained.model.metrics
    assert m["evaluation"] == "customer-grouped holdout"
    assert {"roc_auc", "pr_auc", "precision", "recall", "tp", "fp", "fn", "tn"} <= set(m["holdout"])
    assert m["training_rows"] == len(training_data[1]) and m["training_positives"] == int(training_data[1].sum())
    assert len(m["top_features"]) == 10 and set(m["top_features"]) <= set(FEATURE_NAMES)


def test_holdout_customers_are_disjoint_from_training(trained, training_data) -> None:  # type: ignore[no-untyped-def]
    _, _, groups = training_data
    test_customers = set(groups[trained.test_index])
    train_customers = set(groups) - test_customers
    assert test_customers and train_customers and not (test_customers & train_customers)


def test_model_separates_fraud_on_training_data(trained, training_data) -> None:  # type: ignore[no-untyped-def]
    X, y, _ = training_data
    prob, anomaly = trained.model.predict(X)
    assert prob.shape == anomaly.shape == (len(y),)
    assert 0 <= prob.min() and prob.max() <= 1 and 0 <= anomaly.min() and anomaly.max() <= 1
    assert prob[y == 1].mean() > 0.5 > prob[y == 0].mean()


def test_contributions_explain_log_odds(trained, training_data) -> None:  # type: ignore[no-untyped-def]
    X, _, _ = training_data
    contrib = trained.model.contributions(X[:20])
    assert contrib.shape == (20, len(FEATURE_NAMES) + 1)
    prob, _ = trained.model.predict(X[:20])
    log_odds = contrib.sum(axis=1)
    np.testing.assert_allclose(1 / (1 + np.exp(-log_odds)), prob, rtol=1e-3, atol=1e-4)


def test_wrong_feature_count_rejected(trained) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        trained.model.predict(np.zeros((1, 3)))


def test_training_needs_both_classes(training_data) -> None:  # type: ignore[no-untyped-def]
    X, y, groups = training_data
    with pytest.raises(ValueError):
        train_model(X, np.zeros_like(y), groups, version="x")


def test_save_load_round_trip(trained, training_data, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    X, _, _ = training_data
    hashes = trained.model.save(tmp_path / "unit-1")
    loaded = FraudModel.load(tmp_path / "unit-1", hashes, root=tmp_path)
    for a, b in zip(trained.model.predict(X), loaded.predict(X), strict=True):
        np.testing.assert_allclose(a, b, rtol=1e-6)


def test_tampered_artifact_is_refused(trained, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    hashes = trained.model.save(tmp_path / "m")
    with (tmp_path / "m" / "iforest.joblib").open("ab") as fh:
        fh.write(b"malicious-bytes")
    with pytest.raises(ModelIntegrityError, match="Hash mismatch"):
        FraudModel.load(tmp_path / "m", hashes, root=tmp_path)


def test_missing_artifact_is_refused(trained, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    hashes = trained.model.save(tmp_path / "m")
    (tmp_path / "m" / "xgb.json").unlink()
    with pytest.raises(ModelIntegrityError, match="Missing"):
        FraudModel.load(tmp_path / "m", hashes, root=tmp_path)


def test_model_outside_models_root_is_refused(trained, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    hashes = trained.model.save(tmp_path / "outside")
    root = tmp_path / "models"
    root.mkdir()
    with pytest.raises(ModelIntegrityError, match="outside"):
        FraudModel.load(root / ".." / "outside", hashes, root=root)


def test_feature_set_change_requires_retraining(trained, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    directory = tmp_path / "m"
    trained.model.save(directory)
    meta = json.loads((directory / "meta.json").read_text())
    meta["feature_names"] = meta["feature_names"][:-1]
    (directory / "meta.json").write_text(json.dumps(meta))
    from ml.model import sha256_file

    hashes = {name: sha256_file(directory / name) for name in ("xgb.json", "iforest.joblib", "meta.json")}
    with pytest.raises(ModelIntegrityError, match="different feature set"):
        FraudModel.load(directory, hashes, root=tmp_path)
    shutil.rmtree(directory)
