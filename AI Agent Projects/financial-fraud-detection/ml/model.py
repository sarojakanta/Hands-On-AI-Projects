"""Supervised (XGBoost) and unsupervised (IsolationForest) fraud models.

Artefacts:
- ``xgb.json``: XGBoost's own JSON format (no pickle).
- ``iforest.joblib``: scikit-learn IsolationForest. joblib uses pickle, which can execute code
  when loaded, so this file is only loaded after its SHA-256 matches the value recorded in the
  database at training time, and only from inside the configured models directory.
- ``meta.json``: feature names and anomaly calibration.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import xgboost as xgb
from sklearn.ensemble import IsolationForest
from sklearn.metrics import average_precision_score, confusion_matrix, precision_recall_fscore_support, roc_auc_score
from sklearn.model_selection import GroupShuffleSplit

from ml.features import FEATURE_NAMES

ALGORITHM = "xgboost.XGBClassifier + sklearn.IsolationForest"
ARTIFACTS = ("xgb.json", "iforest.joblib", "meta.json")


class ModelIntegrityError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _classifier(seed: int, pos_weight: float) -> xgb.XGBClassifier:
    return xgb.XGBClassifier(
        n_estimators=300, max_depth=4, learning_rate=0.08, subsample=0.8, colsample_bytree=0.8,
        min_child_weight=2, reg_lambda=1.0, scale_pos_weight=pos_weight, eval_metric="aucpr",
        tree_method="hist", random_state=seed, n_jobs=2,
    )


@dataclass
class FraudModel:
    version: str
    classifier: xgb.XGBClassifier
    iforest: IsolationForest
    anomaly_low: float
    anomaly_high: float
    feature_names: tuple[str, ...] = FEATURE_NAMES
    metrics: dict[str, Any] = field(default_factory=dict)

    # ---------------------------------------------------------------- predict
    def _check(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float32)
        if X.ndim != 2 or X.shape[1] != len(self.feature_names):
            raise ValueError(f"expected {len(self.feature_names)} features, got shape {X.shape}")
        return X

    def predict(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Return (fraud probability 0..1, anomaly score 0..1) per row."""
        X = self._check(X)
        prob = self.classifier.predict_proba(X)[:, 1]
        raw = -self.iforest.score_samples(X)
        span = max(self.anomaly_high - self.anomaly_low, 1e-9)
        anomaly = np.clip((raw - self.anomaly_low) / span, 0.0, 1.0)
        return prob, anomaly

    def contributions(self, X: np.ndarray) -> np.ndarray:
        """Per-feature SHAP contributions to the log-odds (XGBoost TreeSHAP); last column is the bias."""
        X = self._check(X)
        dm = xgb.DMatrix(X, feature_names=list(self.feature_names))
        return self.classifier.get_booster().predict(dm, pred_contribs=True)

    # ------------------------------------------------------------ persistence
    def save(self, directory: Path) -> dict[str, str]:
        directory.mkdir(parents=True, exist_ok=True)
        self.classifier.save_model(directory / "xgb.json")
        joblib.dump(self.iforest, directory / "iforest.joblib")
        meta = {"version": self.version, "feature_names": list(self.feature_names),
                "anomaly_low": self.anomaly_low, "anomaly_high": self.anomaly_high}
        (directory / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return {name: sha256_file(directory / name) for name in ARTIFACTS}

    @classmethod
    def load(cls, directory: Path, expected_hashes: dict[str, str], *, root: Path) -> FraudModel:
        directory = directory.resolve()
        root = root.resolve()
        if not directory.is_relative_to(root):
            raise ModelIntegrityError("Model directory is outside the models root")
        for name in ARTIFACTS:
            path = directory / name
            if not path.is_file():
                raise ModelIntegrityError(f"Missing model artefact: {name}")
            if sha256_file(path) != expected_hashes.get(name):
                raise ModelIntegrityError(f"Hash mismatch for {name}; refusing to load")
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        if tuple(meta["feature_names"]) != FEATURE_NAMES:
            raise ModelIntegrityError("Model was trained on a different feature set; retrain it")
        classifier = xgb.XGBClassifier()
        classifier.load_model(directory / "xgb.json")
        iforest = joblib.load(directory / "iforest.joblib")  # hash verified above
        return cls(meta["version"], classifier, iforest, meta["anomaly_low"], meta["anomaly_high"])


def _metrics(y: np.ndarray, prob: np.ndarray, threshold: float = 0.5) -> dict[str, Any]:
    pred = (prob >= threshold).astype(int)
    precision, recall, f1, _ = precision_recall_fscore_support(y, pred, average="binary", zero_division=0)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    both = len(set(y.tolist())) == 2
    return {
        "rows": int(len(y)), "positives": int(y.sum()),
        "roc_auc": float(roc_auc_score(y, prob)) if both else None,
        "pr_auc": float(average_precision_score(y, prob)) if both else None,
        "precision": float(precision), "recall": float(recall), "f1": float(f1),
        "tp": int(tp), "fp": int(fp), "fn": int(fn), "tn": int(tn), "threshold": threshold,
    }


def _fit(X: np.ndarray, y: np.ndarray, seed: int) -> tuple[xgb.XGBClassifier, IsolationForest, float, float]:
    pos = max(int(y.sum()), 1)
    classifier = _classifier(seed, (len(y) - pos) / pos)
    classifier.fit(X, y)
    iforest = IsolationForest(n_estimators=200, random_state=seed, n_jobs=2).fit(X)  # labels not used
    raw = -iforest.score_samples(X)
    return classifier, iforest, float(np.percentile(raw, 50)), float(np.percentile(raw, 99.5))


@dataclass
class TrainingResult:
    model: FraudModel  # fitted on all rows; this is what gets deployed
    holdout_model: FraudModel  # fitted on the training split only; used for honest evaluation
    test_index: np.ndarray


def train_model(
    X: np.ndarray, y: np.ndarray, groups: np.ndarray, *, version: str, seed: int = 42, holdout: float = 0.3
) -> TrainingResult:
    """Evaluate on a customer-grouped holdout, then fit the final model on all rows.

    Grouping by customer keeps one customer's transactions out of both train and test, which
    otherwise leaks customer-specific patterns and inflates the metrics.
    """
    X = np.asarray(X, dtype=np.float32)
    y = np.asarray(y, dtype=int)
    if y.sum() < 2 or y.sum() == len(y):
        raise ValueError("Training needs both fraud and non-fraud examples")

    split = GroupShuffleSplit(n_splits=1, test_size=holdout, random_state=seed)
    train_idx, test_idx = next(split.split(X, y, groups))
    clf, iso, low, high = _fit(X[train_idx], y[train_idx], seed)
    holdout_model = FraudModel(version, clf, iso, low, high)
    prob, anomaly = holdout_model.predict(X[test_idx])
    metrics = {
        "evaluation": "customer-grouped holdout",
        "holdout_share": holdout,
        "holdout": _metrics(y[test_idx], prob),
        "anomaly_holdout_roc_auc": (float(roc_auc_score(y[test_idx], anomaly))
                                    if len(set(y[test_idx].tolist())) == 2 else None),
        "training_rows": int(len(y)),
        "training_positives": int(y.sum()),
        "seed": seed,
    }
    clf, iso, low, high = _fit(X, y, seed)
    importance = dict(zip(FEATURE_NAMES, clf.feature_importances_.tolist(), strict=True))
    metrics["top_features"] = sorted(importance, key=importance.get, reverse=True)[:10]  # type: ignore[arg-type]
    return TrainingResult(FraudModel(version, clf, iso, low, high, metrics=metrics), holdout_model, test_idx)


def detection_metrics(y: np.ndarray, flagged: np.ndarray) -> dict[str, Any]:
    """Precision/recall of a yes/no decision (e.g. 'score >= alert threshold')."""
    return _metrics(np.asarray(y, dtype=int), np.asarray(flagged, dtype=float), threshold=0.5)
