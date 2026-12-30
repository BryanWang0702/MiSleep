# -*- coding: UTF-8 -*-
"""Benchmark auto-staging pipeline (feature extraction + HMM prediction).

The packaged ``benchmark_models.pkl`` holds six LightGBM models, one per
channel combo:

    eegf, eegp, eegf_emg, eegp_emg, eegf_emg_acc, eegp_emg_acc

``eegf``/``eegp`` refer to the EEG electrode site (frontal / parietal),
``_emg`` adds the EMG channel and ``_acc`` adds ACC. There is no
ACC-without-EMG model, so ACC requires EMG.

Each model stores the per-recording z-score normalisation done at predict
time, the learned HMM transition matrix and class priors, and the model's
expected feature names.

Prediction returns, per 5 s epoch, the state (1 = NREM, 2 = REM,
3 = Wake) together with the probability of the predicted state - the
*confidence* used by the GUI to mark low-confidence regions in the
hypnogram.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import gzip
import hashlib
import json
from pathlib import Path

import numpy as np

from misleep._compat import resource_dir
from misleep.analysis.autostage.features import (
    extract_fast,
    filter_channels,
)
from misleep.analysis.autostage.hmm import (
    forward_backward,
    probs_to_emission,
    viterbi,
)
from misleep.analysis.autostage.model import predict_lgbm
from misleep.analysis.autostage.postprocess import smooth_constraints

EPOCH_S = 5
W = 10.0
STRIDE = 1.0

#: model dict keys -> channel combo names
COMBO_BASE = {"F": "eegf", "P": "eegp"}


@contextmanager
def _numpy_pickle_compat(joblib_module):
    """Make NumPy-2-created model pickles readable with NumPy 1.x.

    NumPy 2 renamed its private ``numpy.core`` package to ``numpy._core``.
    The bundled benchmark was serialized under NumPy 2 and therefore stores
    the latter module path.  NumPy 1.x cannot import it, even though the
    referenced scalar implementation is otherwise compatible.  Remap that
    one private module path inside Joblib's unpickler, without changing the
    process-wide NumPy module namespace.
    """
    try:
        numpy_major = int(np.__version__.split(".", 1)[0])
    except (TypeError, ValueError):  # pragma: no cover - non-standard build
        numpy_major = 2

    if numpy_major >= 2:
        yield
        return

    unpickler = joblib_module.numpy_pickle.NumpyUnpickler
    original_find_class = unpickler.find_class

    def find_class_compat(self, module, name):
        if module == "numpy._core":
            module = "numpy.core"
        elif module.startswith("numpy._core."):
            module = "numpy.core." + module[len("numpy._core."):]
        return original_find_class(self, module, name)

    try:
        unpickler.find_class = find_class_compat
        yield
    finally:
        unpickler.find_class = original_find_class


def models_path() -> Path:
    """Historical path for compatibility with callers accessing the old pickle."""
    return resource_dir("misleep.analysis.models") / "benchmark_models.pkl"


class _ChannelModel:
    """Minimal probability interface for unmodified channel-model tree text."""
    def __init__(self, text, classes, n_features, iterations):
        self.text = text
        self.classes_ = np.asarray(classes)
        self.n_features_in_ = n_features
        self.best_iteration_ = iterations
        self._native = None

    @property
    def booster_(self):
        if self._native is None:
            from .model import _import_lightgbm
            native = _import_lightgbm().Booster(model_str=self.text)
            if native.num_feature() != self.n_features_in_ or native.current_iteration() != self.best_iteration_:
                raise ValueError("Channel model and schema disagree.")
            self._native = native
        return self._native

    def predict_proba(self, X, num_iteration=None):
        return self.booster_.predict(X, num_iteration=num_iteration, num_threads=2)


def _native_models(path):
    raw = gzip.decompress(path.read_bytes())
    if hashlib.sha256(raw).hexdigest() != "c7bdab82505c53cbcc40c5e8be0c451fd8facccbedcf03ace9b25667474cdbe0":
        raise ValueError("Invalid packaged channel models. Reinstall MiSleep.")
    models = json.loads(raw)["models"]
    for item in models.values():
        for field in ("global_mean", "global_std", "priors", "hmm_A", "hmm_pi"):
            item[field] = np.asarray(item[field])
        classes = np.asarray(item.pop("classes"))
        it = item.pop("iterations")
        model = _ChannelModel(item.pop("booster"), classes, len(item["feature_names"]), it)
        item["model_dict"] = {"classes_": classes, "best_iteration": it, "model": model}
    return models


@lru_cache(maxsize=4)
def load_models(path=None):
    """Load the original six models as LightGBM text.

    Explicit non-bundled paths retain the legacy Joblib reader. Use these
    only for trusted files. Normal inference never deserializes a pickle.
    """
    bundled = models_path()
    native = bundled.with_name("channel_models.json.gz")
    if path is None or Path(path).resolve() in (bundled.resolve(), native.resolve()):
        return _native_models(native)
    import joblib
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"Model file not found: {path}. Make sure the package data is "
            f"installed (pip install misleep).")
    with _numpy_pickle_compat(joblib):
        return joblib.load(path)


def model_combo(site="F", use_emg=False, use_acc=False):
    """Return the benchmark model key for the given channel configuration."""
    if str(site).upper() not in COMBO_BASE or (use_acc and not use_emg):
        raise ValueError("Legacy staging needs an F or P site. ACC requires EMG.")
    base = COMBO_BASE[str(site).upper()]
    combo = base
    if use_emg:
        combo += "_emg"
    if use_acc:
        combo += "_acc"
    return combo


def extract_recording(sig_map, sf, site="F", W=W, stride=STRIDE):
    """Extract per-epoch (5 s) features from the selected channels.

    Parameters
    ----------
    sig_map : dict
        ``{'eeg': array, 'emg': array | None, 'acc': array | None}``.
    sf : float
        Sampling frequency (same for every channel).
    site : {'F', 'P'}
        EEG electrode site - decides the ``eegf`` / ``eegp`` (and
        ``cohf`` / ``cohp``) feature prefixes.

    Returns
    -------
    dict with ``X`` (epochs, n_feat), ``feature_names``, ``seconds``.
    """
    if sig_map.get("eeg") is None:
        raise ValueError("An EEG channel is required for auto staging.")
    fs = float(sf)
    if not np.isfinite(fs) or fs <= 106 or not fs.is_integer():
        raise ValueError("The legacy 47–53 Hz notch needs an integer rate above 106 Hz. "
                         "For parietal EEG and EMG use misleep.stage at rates of 100 Hz or higher.")
    for key in ("eeg", "emg", "acc"):
        if sig_map.get(key) is not None:
            x = np.asarray(sig_map[key])
            if (x.ndim != 1 or x.dtype.kind not in "fiu" or len(x) != len(sig_map["eeg"])
                    or not np.isfinite(x).all()):
                raise ValueError("Legacy channels must be finite, synchronous one-dimensional signals of equal length.")
    model_combo(site, sig_map.get("emg") is not None, sig_map.get("acc") is not None)
    if len(sig_map["eeg"]) / fs < W + EPOCH_S:
        raise ValueError("Signal too short for the requested legacy windows.")
    renamed = {}
    if sig_map.get("eeg") is not None:
        renamed["EEG_F" if str(site).upper() == "F" else "EEG_P"] = \
            np.asarray(sig_map["eeg"], dtype=np.float32)
    if sig_map.get("emg") is not None:
        renamed["EMG"] = np.asarray(sig_map["emg"], dtype=np.float32)
    if sig_map.get("acc") is not None:
        renamed["ACC"] = np.asarray(sig_map["acc"], dtype=np.float32)

    filtered = filter_channels(renamed, sf)
    r = extract_fast(filtered, sf, W=W, stride=stride, return_seconds=True)
    X_ps = r["X"]  # per-second features
    secs = r["seconds"]

    # per-second -> per-epoch (5 s mean)
    n_epochs = X_ps.shape[0] // EPOCH_S
    X = X_ps[: n_epochs * EPOCH_S].reshape(n_epochs, EPOCH_S, X_ps.shape[1]).mean(axis=1)

    return {"X": X, "feature_names": r["feature_names"],
            "seconds": secs[: n_epochs * EPOCH_S].reshape(n_epochs, EPOCH_S).mean(axis=1)}


def predict_model(model, sig_map, sf, site="F", temperature=0.3):
    """Predict a recording with a single benchmark model.

    The predictions are aligned to the **full recording** (1 value per
    second): the first ``W`` seconds (window warm-up) take the first
    epoch's label/confidence and the trailing remainder takes the last
    epoch's values, so every second of the recording gets a label.

    Returns a dict with:
        label      : per-epoch (5 s) states (1/2/3)
        prob       : per-epoch probability (confidence) of the predicted state
        probs      : (T, 3) raw class probabilities (pre-HMM)
        label_sec  : per-second states, full recording length
        conf_sec   : per-second confidence, full recording length
    """
    if not np.isfinite(temperature) or temperature <= 0:
        raise ValueError("Temperature must be positive and finite.")
    r = extract_recording(sig_map, sf, site=site)
    if r["X"].shape[0] == 0:
        raise ValueError("Signal too short for auto staging.")

    names = r["feature_names"]
    idx = [names.index(n) for n in model["feature_names"]]
    X = r["X"][:, idx].astype(np.float64)

    # per-recording z-score (unsupervised, robust to lab/rig gain)
    mu = X.mean(axis=0)
    std = X.std(axis=0)
    std[std < 1e-8] = 1.0
    Xn = (X - mu) / std

    probs = predict_lgbm(model["model_dict"], Xn)
    probs = np.clip(probs, 1e-9, 1.0)

    # HMM decode
    logp = np.log(probs) / temperature
    p_norm = np.exp(logp - logp.max(1, keepdims=True))
    emission = probs_to_emission(p_norm, model["priors"])
    emission_log = np.log(np.maximum(emission, 1e-9))
    logA = np.log(np.maximum(model["hmm_A"], 1e-9))
    label_epoch = viterbi(emission_log, model["hmm_pi"], logA)
    label_epoch = np.asarray(smooth_constraints(list(label_epoch)), dtype=int)

    # per-epoch confidence of the *final* (post-HMM) decision: the
    # forward-backward posterior of the state chosen by the Viterbi path.
    # This is the HMM-informed confidence, not the raw classifier output.
    classes = model["model_dict"].get("classes_", [1, 2, 3])
    col = {c: i for i, c in enumerate(classes)}
    posterior = forward_backward(emission_log, model["hmm_pi"], logA)
    prob_epoch = np.array([posterior[t, col[label_epoch[t]]]
                           for t in range(len(label_epoch))])

    # per-second labels covering the whole recording: the first W seconds
    # (window warm-up) and the trailing remainder take the nearest epoch,
    # so every second of the recording gets a label.
    n_total = int(len(sig_map["eeg"]) / sf)
    pred_second = np.repeat(label_epoch, EPOCH_S)
    w_head = int(W)
    if len(pred_second) < n_total:
        head = min(w_head, n_total)
        tail = max(0, n_total - head - len(pred_second))
        pred_second = np.concatenate([
            np.full(head, int(label_epoch[0])), pred_second,
            np.full(tail, int(label_epoch[-1]))])[:n_total]

    conf_index = np.clip((np.arange(n_total)-w_head)//EPOCH_S, 0, len(prob_epoch)-1)
    out = {"label": label_epoch, "prob": prob_epoch, "probs": probs,
           "label_sec": pred_second, "conf_sec": prob_epoch[conf_index]}
    return out
