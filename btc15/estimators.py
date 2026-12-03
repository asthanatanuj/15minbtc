"""Small fixed model search and inspectable, pickle-free inference."""

from __future__ import annotations

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

# Declared before scoring the final test. No adaptive search against test labels.
CANDIDATES = (
    {"name": "multiscale_logistic_strong", "kind": "linear", "C": .01},
    {"name": "multiscale_logistic", "kind": "linear", "C": .1},
    {"name": "multiscale_logistic_light", "kind": "linear", "C": 1.0},
    {"name": "boosted_depth2", "kind": "hist", "depth": 2, "leaf": 150, "l2": 20., "iterations": 200},
    {"name": "boosted_depth3", "kind": "hist", "depth": 3, "leaf": 100, "l2": 20., "iterations": 250},
    {"name": "boosted_depth4", "kind": "hist", "depth": 4, "leaf": 100, "l2": 40., "iterations": 200},
    {"name": "boosted_recent90d", "kind": "hist", "depth": 3, "leaf": 100, "l2": 20., "iterations": 250, "recent_days": 90},
    {"name": "linear_boosted_blend", "kind": "blend"},
    {"name": "multiscale_logistic_recent90d", "kind": "linear", "C": .1, "recent_days": 90},
    {"name": "boosted_monotone", "kind": "hist", "depth": 3, "leaf": 150, "l2": 30.,
     "iterations": 250, "monotone": True},
)


def sigmoid(scores):
    return 1 / (1 + np.exp(-np.clip(np.asarray(scores, dtype=float), -700, 700)))


def raw_scores(component, X):
    X = np.asarray(X, dtype=float)
    if X.ndim == 1:
        X = X.reshape(1, -1)
    if component["kind"] == "linear":
        ix = component["indices"]
        return ((X[:, ix] - component["mean"]) / component["scale"]) @ component["coef"] + component["intercept"]
    if component["kind"] == "blend":
        # Blend raw log odds; calibration is fitted afterwards on later data.
        return sum(raw_scores(c, X) for c in component["components"]) / len(component["components"])
    if component["kind"] != "hist":
        raise ValueError("Unsupported estimator kind")
    if len(X) == 1:
        total = component["baseline"]
        row = X[0]
        for tree in component["trees"]:
            node = tree[0]
            while node[0] != -1:
                node = tree[node[2] if row[node[0]] <= node[1] else node[3]]
            total += node[4]
        return np.array([total])
    scores = np.full(len(X), component["baseline"], dtype=float)
    for tree in component["trees"]:
        active = np.zeros(len(X), dtype=np.int64)
        nodes = np.asarray(tree, dtype=float)
        while True:
            leaf = nodes[active, 0] == -1
            if leaf.all():
                break
            rows = np.flatnonzero(~leaf)
            n = active[rows]
            left = X[rows, nodes[n, 0].astype(int)] <= nodes[n, 1]
            active[rows] = np.where(left, nodes[n, 2], nodes[n, 3]).astype(int)
        scores += nodes[active, 4]
    return scores


def fit_component(spec, X, y, sample_weight=None):
    if spec["kind"] == "blend":
        return {"kind": "blend", "components": [fit_component(CANDIDATES[1], X, y, sample_weight),
                                                  fit_component(CANDIDATES[4], X, y, sample_weight)]}
    with threadpool_limits(limits=2):
        selected = spec.get("feature_indices", list(range(X.shape[1])))
        if spec["kind"] == "linear":
            indices = selected[:min(spec.get("features", len(selected)), len(selected))]
            scaler = StandardScaler().fit(X[:, indices], sample_weight=sample_weight)
            estimator = LogisticRegression(C=spec["C"], max_iter=3000, random_state=17)
            estimator.fit(scaler.transform(X[:, indices]), y, sample_weight=sample_weight)
            component = {"kind": "linear", "indices": indices, "mean": scaler.mean_.tolist(),
                         "scale": scaler.scale_.tolist(), "coef": estimator.coef_[0].tolist(),
                         "intercept": float(estimator.intercept_[0])}
            expected = estimator.decision_function(scaler.transform(X[:, indices]))
        else:
            constraints = None
            if spec.get("monotone"):
                from .features import FEATURE_NAMES
                constraints = [int(FEATURE_NAMES[i].startswith("distance_") or FEATURE_NAMES[i] == "last_minute_mean_distance_bps")
                               for i in selected]
            # Explicitly disable sklearn's random early-stopping validation split.
            estimator = HistGradientBoostingClassifier(max_iter=spec["iterations"], learning_rate=.04,
                max_depth=spec["depth"], max_leaf_nodes=2 ** spec["depth"], min_samples_leaf=spec["leaf"],
                l2_regularization=spec["l2"], early_stopping=False, random_state=17,
                categorical_features=None, monotonic_cst=constraints)
            estimator.fit(X[:, selected], y, sample_weight=sample_weight)
            trees = []
            for iteration in estimator._predictors:
                if len(iteration) != 1:
                    raise ValueError("Expected a binary classifier")
                nodes = iteration[0].nodes
                if nodes["is_categorical"].any():
                    raise ValueError("Categorical trees cannot be exported")
                trees.append([[(-1 if node["is_leaf"] else selected[int(node["feature_idx"])]),
                               float(node["num_threshold"]), int(node["left"]), int(node["right"]),
                               float(node["value"])] for node in nodes])
            component = {"kind": "hist", "baseline": float(estimator._baseline_prediction[0, 0]), "trees": trees}
            expected = estimator.decision_function(X[:, selected])
        # Check every fitted training example before trusting a JSON export.
        if not np.allclose(raw_scores(component, X), expected, rtol=1e-10, atol=1e-10):
            raise ValueError("Exported inference does not reproduce the fitted estimator")
    return component


def fit_calibrated(spec, dataset, training, calibration):
    if spec.get("recent_days"):
        training = training[dataset.cutoffs[training] >= dataset.cutoffs[training[-1]] - spec["recent_days"] * 86400]
    weights = None
    if spec.get("half_life_days"):
        age = (dataset.ends[training].max() - dataset.ends[training]) / 86400
        weights = .15 + .85 * np.exp(-np.log(2) * age / spec["half_life_days"])
        weights /= weights.mean()
    if spec.get("loss_pattern_focus"):
        from .loss_patterns import emphasis_weights
        emphasis = emphasis_weights(spec["loss_pattern_focus"], dataset.X[training])
        weights = emphasis if weights is None else weights * emphasis
        weights /= weights.mean()
    component = fit_component(spec, dataset.X[training], dataset.y[training], weights)
    scores = raw_scores(component, dataset.X[calibration])
    if dataset.remaining_seconds == 0:
        # Opening and late-window scores have different reliability. Each
        # horizon gets its own later calibration; no test outcomes are fitted.
        horizons = dataset.ends[calibration] - dataset.cutoffs[calibration]
        calibrations = {}
        for seconds in sorted(set(horizons.tolist())):
            mask = horizons == seconds
            values, outcomes = scores[mask], dataset.y[calibration][mask]
            calibrator = LogisticRegression(C=1., max_iter=2000, random_state=17)
            calibrator.fit(values.reshape(-1, 1), outcomes)
            slope, intercept = float(calibrator.coef_[0, 0]), float(calibrator.intercept_[0])
            method = "sigmoid"
            if slope <= 0:
                # No validated direction at this horizon: report the smoothed
                # calibration frequency rather than invent high confidence.
                p = (float(outcomes.sum()) + 1) / (len(outcomes) + 2)
                slope, intercept, method = 0., float(np.log(p / (1 - p))), "base_rate_only"
            calibrations[str(seconds)] = {"coefficient": slope, "intercept": intercept,
                                          "count": int(mask.sum()), "method": method}
        result = {"estimator": component, "horizon_calibrations": calibrations}
        if spec.get("regime_calibration"):
            from .features import FEATURE_NAMES
            ix = FEATURE_NAMES.index("regime_code")
            result["regime_feature_index"] = ix
            for seconds in sorted(set(horizons.tolist())):
                per_regime = {}
                for regime in range(4):
                    mask = (horizons == seconds) & (dataset.X[calibration, ix] == regime)
                    if mask.sum() < 150 or len(np.unique(dataset.y[calibration][mask])) < 2:
                        continue
                    reg = LogisticRegression(C=.1, max_iter=2000, random_state=17).fit(scores[mask, None], dataset.y[calibration][mask])
                    if reg.coef_[0, 0] > 0:
                        per_regime[str(regime)] = {"coefficient": float(reg.coef_[0, 0]),
                            "intercept": float(reg.intercept_[0]), "count": int(mask.sum()), "method": "regime_sigmoid"}
                calibrations[str(seconds)]["regimes"] = per_regime
        return result
    calibrator = LogisticRegression(C=1., max_iter=2000, random_state=17)
    calibrator.fit(scores.reshape(-1, 1), dataset.y[calibration])
    if calibrator.coef_[0, 0] <= 0:
        raise ValueError("Calibration did not preserve the learned direction")
    return {"estimator": component, "calibration_coefficient": float(calibrator.coef_[0, 0]),
            "calibration_intercept": float(calibrator.intercept_[0])}


def probabilities(fitted, X):
    if "horizon_calibrations" in fitted:
        X = np.atleast_2d(np.asarray(X, dtype=float))
        scores = raw_scores(fitted["estimator"], X)
        horizons = np.rint(X[:, -1] * 60).astype(int)
        result = np.empty(len(X))
        for seconds in np.unique(horizons):
            cal = fitted["horizon_calibrations"].get(str(seconds))
            if cal is None:
                raise ValueError("No trained calibration for the requested minute")
            mask = horizons == seconds
            result[mask] = sigmoid(scores[mask] * cal["coefficient"] + cal["intercept"])
            if "regime_feature_index" in fitted:
                for regime, sub in cal.get("regimes", {}).items():
                    group = mask & (X[:, fitted["regime_feature_index"]] == int(regime))
                    result[group] = sigmoid(scores[group] * sub["coefficient"] + sub["intercept"])
        return result
    return sigmoid(raw_scores(fitted["estimator"], X) * fitted["calibration_coefficient"]
                   + fitted["calibration_intercept"])
