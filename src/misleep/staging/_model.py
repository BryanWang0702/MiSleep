"""Packaged LightGBM inference."""
from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .features import FEATURES, SECONDS
from ._context import context, normalize, feature_names, edge_features, posterior
from .features import HARD, extract_features
from functools import lru_cache

_DIGEST = {'causal': '5d9628fbdbf003bbc164b4e2685431bc112c81e62d73e6feddd723a644404079', 'reference': '40a95010b98407dd6970f7d9b3bef700e55d9c209fb5c8dda36d44ececa212da'}

def _lightgbm():
    try:
        import lightgbm
    except ImportError as e:
        raise ImportError("Install sleep staging with pip install 'misleep[analysis]'") from e
    return lightgbm


@dataclass
class StagingModel:
    """State and optional boundary classifiers for the two time contexts."""

    state: object
    boundary: object
    metadata: dict
    fingerprint: str = ""

    def predict(self, z, valid, threads=1):
        x = context(z,valid,self.metadata["mode"])
        return self.state.predict(x,num_threads=threads)

    def edges(self, z, valid, threads=1):
        if self.boundary is None:
            raise ValueError("No boundary detector in this model.")
        return self.boundary.predict(edge_features(z,valid),num_threads=threads)


@lru_cache(maxsize=2)
def load_model(name):
    lgb = _lightgbm()
    expected = _DIGEST[name]
    data = gzip.decompress(Path(__file__).with_name(name + ".json.gz").read_bytes())
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Invalid packaged LightGBM weights.")
    fingerprint = hashlib.sha256(data).hexdigest()
    obj = json.loads(data)
    info = obj["metadata"]
    if obj["schema"]!=1 or info["features"]!=list(FEATURES) or info["seconds"]!=SECONDS:
        raise ValueError("Incompatible MiSleep feature set or time grid.")
    state = lgb.Booster(model_str=obj["state"])
    if state.num_model_per_iteration()!=3 or state.feature_name()!=feature_names(info["mode"]):
        raise ValueError("Model columns or state space do not match this package.")
    edges = lgb.Booster(model_str=obj["boundary"]) if obj["boundary"] else None
    return StagingModel(state,edges,info,fingerprint)



def stage(eeg, emg, fs, *, emg_fs=None):
    """Score parietal EEG and EMG. Return second labels and 5 s support.

    Uses both flanks. Invalid epochs and trailing seconds are unscored (4).
    """
    ft = extract_features(eeg, emg, fs, emg_fs=emg_fs)
    valid = (ft.quality & HARD) == 0
    if valid.sum() < 12:
        raise ValueError("At least 60 s of usable EEG and EMG are required.")
    model = load_model("reference")
    z = normalize(ft.values, valid)
    from ._activation import extract_activation
    from ._response import aligned_features
    activation = extract_activation(eeg, emg, fs, emg_fs=emg_fs)
    edge = model.edges(z, valid, threads=2)
    aligned = aligned_features(ft, activation, model, z, edge)
    p = model.predict(aligned, valid, threads=2)
    post = posterior(p, valid, model.metadata["transitions"], boundary=edge)
    labels = np.full(int(ft.duration), 4, dtype=int)
    code = post.argmax(axis=1) + 1
    code[~valid] = 4
    labels[:len(code)*SECONDS] = np.repeat(code, SECONDS)
    return labels.tolist(), np.where(valid, post.max(axis=1), np.nan)
