"""Additional activation features for the optional paired-anchor mapping.

The standard 15-feature extractor and the frozen LightGBM input size do
not change. These log amplitudes describe candidate quiet and active moments
within one recording. They are not additional classifier input columns.
"""
from __future__ import annotations

import numpy as np
from scipy.fft import rfft

from misleep._clock import stored_duration

from .features import FS, SECONDS, WIDTH, _rate, _resample, _rows, _vector


COLUMNS = ("emg_high", "eeg_high", "eeg_slow")
_WINDOW = np.hanning(WIDTH)
_NORM = np.sqrt(2.0 / (WIDTH * np.square(_WINDOW).sum()))


def _power(rows):
    x = np.asarray(rows, dtype=np.float64)
    error = ~np.isfinite(x).all(axis=1)
    if error.any():
        x = x.copy()
        x[error] = 0.0
    x = x - x.mean(axis=1, keepdims=True)
    y = _resample(x, x.shape[1], x.shape[1]/SECONDS)
    a = rfft((y-y.mean(axis=1, keepdims=True))*_WINDOW, axis=1) * _NORM
    return a.real*a.real + a.imag*a.imag


def _band(power, low, high):
    """Log amplitude from [low, high) Hz, bins on the 5 s Fourier grid."""
    lo = int(np.ceil(low*SECONDS))
    hi = int(np.ceil(high*SECONDS))
    return 0.5*np.log10(np.maximum(power[:, lo:hi].sum(axis=1), 1.e-50))


def extract_activation(eeg, emg, fs, *, emg_fs=None, block_size=384, progress=None):
    """Return the three activation features per complete five seconds.

    Pair exclusively with the original features from the same channels
    and clock. Missing epochs are masked by the parent feature extractor.
    """
    fs = _rate(fs)
    emg_fs = fs if emg_fs is None else _rate(emg_fs)
    a, b = _vector(eeg), _vector(emg)
    seconds = stored_duration(len(a), fs), stored_duration(len(b), emg_fs)
    if abs(seconds[0]-seconds[1]) > 1:
        raise ValueError("Check EEG and EMG clocks before computing activation.")
    n = int(np.floor(min(seconds)/SECONDS + 1.e-9))
    if n < 1 or not isinstance(block_size, (int, np.integer)) or block_size < 1:
        raise ValueError("Provide a complete 5 s pair and positive integer block size.")
    result = np.empty((n, len(COLUMNS)), dtype=np.float32)
    for i in range(0, n, block_size):
        j = min(i+block_size, n)
        e = _power(_rows(a, fs, i, j))
        m = _power(_rows(b, emg_fs, i, j))
        result[i:j, 0] = _band(m, 30., 45.)
        result[i:j, 1] = _band(e, 30., 45.)
        result[i:j, 2] = _band(e, .5, 4.5)
        if progress is not None:
            progress(j/n)
    if not np.isfinite(result).all():
        raise ValueError("Activation features overflowed. Check input units and amplitude.")
    return result
