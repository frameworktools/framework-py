"""Allowlisted estimator and metric summaries, without estimator serialization."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from framework._artifacts import _document, _feature_names, _metrics, table
from framework.errors import FrameworkError


def _display(x: Any) -> dict[str, Any]:
    name = type(x).__name__
    if name == "ConfusionMatrixDisplay":
        matrix = np.asarray(x.confusion_matrix)
        if matrix.ndim != 2 or not 0 < matrix.shape[0] == matrix.shape[1]:
            raise FrameworkError("Expected a square confusion matrix.")
        labels = x.display_labels if x.display_labels is not None else range(len(matrix))
        labels = list(labels)
        if len(set(labels)) != len(matrix) or len(labels) != len(matrix):
            raise FrameworkError("Give each confusion matrix class a unique label.")
        frame = pd.DataFrame(matrix, columns=[f"Predicted {v}" for v in labels])
        frame.insert(0, "Actual", labels)
        title = "Confusion matrix"
        return _document(x, "table") | {"tables": [table(frame, title)]}

    if name == "RocCurveDisplay":
        title, fields, score = "ROC curve", ("fpr", "tpr"), "roc_auc"
    else:
        title, fields, score = "Precision and recall", ("precision", "recall"), "average_precision"
    values = {key: np.asarray(getattr(x, key)) for key in fields}
    if any(v.ndim != 1 for v in values.values()) or len({v.size for v in values.values()}) != 1:
        raise FrameworkError("Share one curve with aligned coordinates or a metrics table.")
    label = getattr(x, "name", None)
    if label is None:
        label = getattr(x, "estimator_name", None)
    return _document(x, "table") | {
        "tables": [table(pd.DataFrame(values), title)],
        "metrics": _metrics(
            [
                (score, getattr(x, score, None)),
                ("name", label),
                ("pos_label", getattr(x, "pos_label", None)),
                ("prevalence_pos_label", getattr(x, "prevalence_pos_label", None)),
            ]
        ),
    }


def specialized(x: Any) -> dict[str, Any] | None:
    from framework._artifacts import _structured

    name = type(x).__name__
    if name in ("ConfusionMatrixDisplay", "RocCurveDisplay", "PrecisionRecallDisplay"):
        return _display(x)
    if name in ("GridSearchCV", "RandomizedSearchCV", "Pipeline"):
        pipeline = name == "Pipeline"
        final = x.steps[-1][1] if pipeline else getattr(x, "best_estimator_", None)
        if type(final).__module__.split(".")[0] not in ("sklearn", "xgboost", "lightgbm"):
            raise FrameworkError("Use a fitted pipeline or refit a supported final estimator.")
        result = _structured(final)
        if result is None or result["kind"] != "model":
            raise FrameworkError("Share a supported fitted estimator or aggregate metrics.")
        # Keep the final estimator's transformed feature names. Never export step names,
        # search parameters, split scores, cache locations or the transformers.
        result["metrics"] += _metrics([("wrapper", name)])
        if not pipeline:
            scoring = x.scoring
            if scoring is None:
                scoring = "estimator default"
            elif not isinstance(scoring, str):
                scoring = "custom"
            result["metrics"] += _metrics(
                [
                    ("cv_splits", x.n_splits_),
                    ("scoring", scoring),
                    ("best_mean_cv_score", getattr(x, "best_score_", None)),
                ]
            )
        return result
    if name in ("PCA", "IncrementalPCA", "TruncatedSVD"):
        weights = np.asarray(x.components_, dtype=float)
        n, p = weights.shape
        components = np.arange(1, n + 1)
        variance = pd.DataFrame(
            {
                "component": components,
                "variance": x.explained_variance_,
                "variance_ratio": x.explained_variance_ratio_,
            }
        )
        frame = pd.DataFrame(
            {
                "component": np.repeat(components, p),
                "feature": _feature_names(x, p) * n,
                "weight": weights.ravel(),
            }
        )
        return _document(x, "model") | {
            "model": {"type": "other"},
            "metrics": _metrics([("method", name)]),
            "tables": [table(variance, "Explained variance"), table(frame, "Component directions")],
        }
    if name in ("KMeans", "MiniBatchKMeans", "SVC", "NuSVC", "SVR", "NuSVR", "OneClassSVM"):
        if not hasattr(x, "n_features_in_"):
            raise FrameworkError("Use a fitted estimator or share aggregate metrics.")
        pairs: list[tuple[str, Any]] = [("method", name), ("n_features", x.n_features_in_)]
        if name.endswith("KMeans"):
            pairs += [
                ("n_clusters", x.n_clusters),
                ("inertia", x.inertia_),
                ("iterations", x.n_iter_),
            ]
        else:
            pairs += [
                ("support_vector_count", int(np.sum(x.n_support_))),
                ("kernel", x.kernel if isinstance(x.kernel, str) else "custom"),
            ]
        return _document(x, "model") | {"model": {"type": "other"}, "metrics": _metrics(pairs)}
    return None
