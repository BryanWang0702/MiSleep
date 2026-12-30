"""Signal-to-epoch kernels shared by batch inference and closed-loop replay.

No state labels or whole-record statistics enter these functions. Epochs are
independent, so filtering a completed epoch cannot read a later epoch.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from math import gcd

import numpy as np
from scipy import signal
from scipy.fft import rfft

from misleep._clock import stored_duration

FS = 128
SECONDS = 5
WIDTH = FS * SECONDS
FEATURES = (
    "eeg_log_std", "eeg_delta_rel", "eeg_theta_rel", "eeg_sigma_rel",
    "eeg_beta_rel", "eeg_theta_ac", "eeg_hj_mobility", "eeg_perm_entropy",
    "emg_log_std", "emg_high_rel", "emg_hj_mobility",
    "eeg_theta_delta", "eeg_theta_peak", "emg_burst", "eeg_emg_coactivity",
)
# Quality bit mask. Hard faults prevent a prediction. Soft faults prompt review.
MISSING = 1
FLAT = 2
CLIPPED = 4
IMPULSE = 8
HARD = MISSING | FLAT
_WINDOW = np.hanning(FS)
_FILTERS = tuple(signal.butter(5, [cut, 45.0], fs=FS, btype="bandpass",
                               output="sos") for cut in (0.5, 10.0))


@dataclass
class EpochFeatures:
    """Raw epoch features, quality bits, input duration and sampling rates."""

    values: np.ndarray
    quality: np.ndarray
    duration: float
    eeg_fs: float
    emg_fs: float

    @property
    def valid(self):
        return (self.quality & HARD) == 0

    def __len__(self):
        return len(self.values)


def _rate(value):
    value = float(value)
    if not np.isfinite(value) or value < 100:
        raise ValueError("EEG and EMG must each be sampled at 100 Hz or higher.")
    return value


def _vector(value):
    x = np.asarray(value)
    if x.ndim != 1 or x.dtype.kind not in "fiu":
        raise ValueError("Expected a one-dimensional real numeric channel.")
    return x


@lru_cache(maxsize=32)
def _poly(n):
    factor = gcd(WIDTH, n)
    up, down = WIDTH // factor, n // factor
    m = max(up, down)
    if m == 1:
        return up, down, None
    return up, down, signal.firwin(20 * m + 1, 1.0 / m, window=("kaiser", 5.0))


def _resample(x, n, fs):
    # Each row has exactly n raw samples. Use absolute sample coordinates for
    # fractional clocks. Never round the rate and accumulate clock error.
    up, down, win = _poly(n)
    if up == down:
        return x
    return signal.resample_poly(x, up, down, axis=1, window=win, padtype="reflect")


def _prepare(x, index):
    x = np.asarray(x, dtype=np.float64)
    missing = ~np.isfinite(x).all(axis=1)
    if missing.any():
        x = x.copy()
        x[missing] = 0.0
    # Detect a constant trace or >= 1 s drop-out before filtering. A few
    # repeated ADC codes do not by themselves imply loss of signal.
    n = x.shape[1]
    flat = np.ptp(x, axis=1) == 0
    repeats = (np.diff(x, axis=1) == 0)
    candidates = np.flatnonzero((repeats.sum(axis=1) >= n // 5 - 1) & ~flat)
    for i in candidates:
        edges = np.flatnonzero(np.r_[True, ~repeats[i], True])
        flat[i] = np.diff(edges).max() >= n / 5.0
    top, bottom = x.max(axis=1), x.min(axis=1)
    clipped = np.maximum((x == top[:, None]).mean(axis=1),
                         (x == bottom[:, None]).mean(axis=1)) >= 0.05
    quality = (missing.astype(np.uint8) * MISSING | flat.astype(np.uint8) * FLAT
               | (clipped & ~flat).astype(np.uint8) * CLIPPED)
    x = _resample(x - x.mean(axis=1, keepdims=True), n, n / SECONDS)
    y = signal.sosfiltfilt(_FILTERS[index], x, axis=1, padlen=FS)
    scale = y.std(axis=1)
    quality[scale <= 1e-25] |= FLAT
    y = (y - y.mean(axis=1, keepdims=True)) / np.maximum(scale[:, None], 1e-25)
    quality[np.max(np.abs(y), axis=1) > 10.0] |= IMPULSE
    return y, np.log10(np.maximum(scale, 1e-25)), quality


def _spectrum(x):
    # Nine 1-s Hann windows with 50% overlap per epoch.
    windows = np.lib.stride_tricks.sliding_window_view(x, FS, axis=1)[:, ::FS // 2]
    windows = (windows - windows.mean(axis=-1, keepdims=True)) * _WINDOW
    p = (np.abs(rfft(windows, axis=2)) ** 2).mean(axis=1)
    return p / np.maximum(p[:, 1:46].sum(axis=1, keepdims=True), 1e-30)


def _entropy(x):
    # Stable order-3 patterns. Three pair comparisons give six possible codes.
    a, b, c = x[:, :-2], x[:, 1:-1], x[:, 2:]
    code = (a > b).astype(np.int32) + 2 * (a > c) + 4 * (b > c)
    code += np.arange(len(x), dtype=np.int32)[:, None] * 8
    p = np.bincount(code.ravel(), minlength=len(x)*8).reshape(-1, 8) / a.shape[1]
    return -(p * np.log(np.maximum(p, 1e-30))).sum(axis=1) / np.log(6.0)


def _block(eeg, emg):
    x, amp, q1 = _prepare(eeg, 0)
    y, tone, q2 = _prepare(emg, 1)
    p, m = _spectrum(x), _spectrum(y)
    delta = p[:, 1:5].sum(axis=1)
    theta = p[:, 5:10].sum(axis=1)
    lag = int(round(FS / 6.0))
    ac = (x[:, lag:] * x[:, :-lag]).mean(axis=1)
    # Movement-related transients and relative muscle bursts within an epoch.
    xx = (x.reshape(len(x), 20, -1) ** 2).mean(axis=2)
    yy = (y.reshape(len(y), 20, -1) ** 2).mean(axis=2)
    together = ((xx - 1) * (yy - 1)).mean(axis=1)
    together /= np.maximum(xx.std(axis=1) * yy.std(axis=1), 1e-12)
    values = np.column_stack((
        amp, delta, theta, p[:, 10:16].sum(axis=1), p[:, 16:31].sum(axis=1),
        ac, np.diff(x, axis=1).std(axis=1)*FS, _entropy(x),
        tone, m[:, 20:46].sum(axis=1), np.diff(y, axis=1).std(axis=1)*FS,
        np.log((theta + 1e-8) / (delta + 1e-8)), p[:, 5:10].max(axis=1),
        np.log1p(yy.max(axis=1)), together,
    )).astype(np.float32)
    quality = q1 | q2
    values[(quality & HARD) != 0] = 0
    return values, quality


def _rows(x, fs, i, j):
    if (fs * SECONDS).is_integer():
        samples = int(fs * SECONDS)
        return x[i*samples:j*samples].reshape(-1, samples)
    # Fractional sample counts alternate. Bring each completed epoch to the
    # same length using its exact start/end sample boundaries. An individual
    # epoch can differ from nominal time by less than one input sample.
    n = round(fs * SECONDS)
    out = np.empty((j-i, n))
    for k in range(i, j):
        row = x[int(round(k*SECONDS*fs)):int(round((k+1)*SECONDS*fs))]
        out[k-i] = np.interp(np.arange(n)*len(row)/n, np.arange(len(row)), row)
    return out


def extract_features(eeg, emg, fs, *, emg_fs=None, block_size=512, progress=None):
    """Extract complete 5 s epochs from synchronous EEG and EMG starting at t=0.

    Each channel can have its own rate. Trailing partial epochs are reported
    by duration and never extrapolated. A discrepancy of more than 1 s is an
    error. Progress callbacks receive a fraction and can raise to cancel.
    """
    fs = _rate(fs)
    emg_fs = fs if emg_fs is None else _rate(emg_fs)
    a, b = _vector(eeg), _vector(emg)
    durations = stored_duration(len(a), fs), stored_duration(len(b), emg_fs)
    if abs(durations[0] - durations[1]) > 1.0:
        raise ValueError("EEG and EMG durations differ by more than 1 s. Check channel rates.")
    duration = min(durations)
    n = int(np.floor(duration / SECONDS + 1e-9))
    if n < 1:
        raise ValueError("At least one complete 5 s epoch is required.")
    if not isinstance(block_size, (int, np.integer)) or block_size < 1:
        raise ValueError("block_size must be a positive integer.")
    data = np.empty((n, len(FEATURES)), np.float32)
    quality = np.empty(n, np.uint8)
    for i in range(0, n, block_size):
        j = min(i + block_size, n)
        data[i:j], quality[i:j] = _block(_rows(a, fs, i, j), _rows(b, emg_fs, i, j))
        if progress is not None:
            progress(j / n)
    return EpochFeatures(data, quality, duration, fs, emg_fs)
