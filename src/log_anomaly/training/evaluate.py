"""The alert threshold, and evaluation metrics.

The threshold is chosen without labels, from the validation scores: the score
quantile that flags the target share of blocks (`alert_rate`), then moved up to
the midpoint between that quantile and the next distinct validation score above
it. A block is flagged when its score is strictly above the threshold, so the
validation blocks flagged are exactly those the quantile flags; but no block
scores the threshold itself. (The quantile is usually a real block's score, and
Isolation Forest gives identical blocks identical scores: in stage 9, 2.3% of the
replayed held-out blocks sat exactly on it, so their verdict depended on the last
bit of the score, which differs between CPUs.) Blocks with identical scores are
never split, so the actual alert rate can land below the target when many blocks
share the quantile score. Labels are used only by `evaluate`.
"""

from __future__ import annotations

import math

import numpy as np
from sklearn.metrics import average_precision_score, roc_auc_score


def choose_threshold(scores: np.ndarray, alert_rate: float) -> dict:
    """The threshold for `alert_rate`, off any score, and how it was chosen.

    `quantile`: the score above which about `alert_rate` of `scores` lie;
    `next_score`: the smallest score above it; `threshold`: their midpoint;
    `tied_at_quantile`: how many scores equal the quantile (they'd sit exactly on
    the old threshold). The threshold stays at the quantile when there's nothing
    to move to: no score above it (the top scores are all tied, as with a very weak
    model; nothing is flagged, as before), or the next score is the adjacent float.
    """
    if not 0 < alert_rate < 1:
        raise ValueError(f"alert_rate must be between 0 and 1, got {alert_rate}")
    s = np.asarray(scores, dtype=float)
    if len(s) == 0:
        raise ValueError("no scores to choose a threshold from")
    quantile = float(np.quantile(s, 1 - alert_rate))
    above = s[s > quantile]
    next_score = float(above.min()) if len(above) else None
    threshold = quantile
    if next_score is not None:
        midpoint = quantile + (next_score - quantile) / 2
        if quantile < midpoint < next_score:
            threshold = midpoint
    return {
        "threshold": threshold,
        "quantile": quantile,
        "next_score": next_score,
        "tied_at_quantile": int(np.sum(s == quantile)),
    }


def threshold_for_alert_rate(scores: np.ndarray, alert_rate: float) -> float:
    """The threshold for `alert_rate` (see `choose_threshold`)."""
    return choose_threshold(scores, alert_rate)["threshold"]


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
