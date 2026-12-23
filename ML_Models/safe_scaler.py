"""Store fitted StandardScalers as JSON instead of pickle.

Unpickling runs whatever code the file contains, and these scalers are shared
through a public repository. A scaler is only two lists of numbers, so JSON
holds everything needed with nothing to execute.
"""

import json

import numpy as np
from sklearn.preprocessing import StandardScaler


def save_scaler(scaler, path):
    payload = {
        "mean": np.asarray(scaler.mean_, dtype=float).tolist(),
        "scale": np.asarray(scaler.scale_, dtype=float).tolist(),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, allow_nan=False)


def load_scaler(path):
    with open(path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    mean = np.asarray(payload["mean"], dtype=np.float64)
    scale = np.asarray(payload["scale"], dtype=np.float64)
    if mean.ndim != 1 or mean.shape != scale.shape:
        raise ValueError(f"{path}: mean and scale must be lists of equal length")
    if not (np.isfinite(mean).all() and np.isfinite(scale).all() and (scale > 0).all()):
        raise ValueError(f"{path}: scaler values must be finite, with scale > 0")

    scaler = StandardScaler()
    scaler.mean_ = mean
    scaler.scale_ = scale
    scaler.var_ = scale ** 2
    scaler.n_features_in_ = mean.size
    return scaler
