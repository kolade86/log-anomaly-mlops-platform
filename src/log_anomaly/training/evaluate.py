"""The alert threshold, and evaluation metrics.

The threshold is chosen without labels: it is the score quantile on the
validation blocks that flags the target share of them (`alert_rate`). A block
is flagged when its score is strictly above the threshold, so blocks with
identical scores are never split, and the actual alert rate can land below the
target when many blocks share a score. Labels are used only by `evaluate`.
"""

from __future__ import annotations

import math

import numpy as np
from sklearn.metrics import average_precision_score, roc_auc_score


def threshold_for_alert_rate(scores: np.ndarray, alert_rate: float) -> float:
    """The score above which about `alert_rate` of `scores` lie."""
    if not 0 < alert_rate < 1:
        raise ValueError(f"alert_rate must be between 0 and 1, got {alert_rate}")
    if len(scores) == 0:
        raise ValueError("no scores to choose a threshold from")
    return float(np.quantile(np.asarray(scores, dtype=float), 1 - alert_rate))


def _ratio(num: int, den: int) -> float:
    return num / den if den else 0.0


def evaluate(labels: np.ndarray, scores: np.ndarray, threshold: float) -> dict:
    """Classification metrics for `score > threshold`, plus the ranking metrics.

    `labels`: 1 = anomaly, 0 = normal. ROC-AUC and average precision are NaN
    when only one class is present.
    """
    y = np.asarray(labels, dtype=int)
    s = np.asarray(scores, dtype=float)
    pred = s > threshold
    tp = int(np.sum(pred & (y == 1)))
    fp = int(np.sum(pred & (y == 0)))
    fn = int(np.sum(~pred & (y == 1)))
    tn = int(np.sum(~pred & (y == 0)))
    precision, recall = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
    two_classes = len(np.unique(y)) == 2
    return {
        "precision": precision,
        "recall": recall,
        "f1": _ratio(2 * precision * recall, precision + recall),
        "fpr": _ratio(fp, fp + tn),
        "alert_rate": _ratio(tp + fp, len(y)),
        "roc_auc": float(roc_auc_score(y, s)) if two_classes else math.nan,
        "average_precision": float(average_precision_score(y, s)) if two_classes else math.nan,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "blocks": len(y),
        "anomalies": int(y.sum()),
    }
