"""History-only physiological calibration for a frozen past-context model.

A single fit describes one coordinate system. Never mix a shift fitted in
yesterday's coordinates with a freshly estimated standard deviation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
from scipy.special import expit, softmax

from ._paired import paired_transform
from ._registration import quality_report
from ._context import posterior
from .features import HARD
from ._registration import groups, transform


def _activation(x):
    """Band-amplitude proxies computed from the existing 15 columns."""
    bands = x[:, [9, 4, 1]].astype(float)
    return x[:, [8, 0, 0]].astype(float) + .5*np.log10(np.maximum(bands, 1.e-8))


def _stats(x):
    x = x.astype(float)
    lo, hi = np.percentile(x, [1, 99], axis=0)
    clipped = np.clip(x, lo, hi)
    return clipped.mean(axis=0), np.maximum(clipped.std(axis=0), 1.e-6)


def _scaled(x, valid, stats):
    z = np.clip((x-stats[0])/stats[1], -5., 5.).astype(np.float32)
    z[~valid] = 0.
    return z


def _blocks(n, limit=1440, width=72):
    """Uniformly spaced complete six-minute runs with explicit separator gaps.

    Keep the most recent run. Synthetic rows are always invalid and only
    separate contexts in this temporary fit, never the live sample clock.
    """
    if n <= limit:
        return slice(None), np.array([], int)
    count = limit//width
    starts = np.rint(np.linspace(0, n-width, count)).astype(int)
    idx = np.minimum(starts[:, None] + np.arange(width+1), n-1).ravel()[:-1]
    return idx, np.arange(width, len(idx), width+1)


@dataclass(frozen=True)
class _Shift:
    delta: np.ndarray
    lda: Optional[Tuple[np.ndarray, np.ndarray]]
    tone_midpoint: float
    full: bool

    def apply(self, z):
        if self.lda is None:
            wake = expit((z[:, 8]-self.tone_midpoint)*4.)
            weight = np.column_stack((1.-wake, np.zeros_like(wake), wake))
        else:
            w, b = self.lda
            weight = softmax(z@w+b, axis=1)
        return weight @ self.delta


def _shift(z, valid, q, info, full_length, discriminant):
    if not info.get('active'):
        return None
    nrem, rem, wake = info['active']
    if not (nrem and wake):
        return None
    target = np.asarray(info['target'])
    gap = target[2, 8]-target[0, 8]
    if gap <= 0:
        return None
    delta = np.asarray(info['shift']).copy()
    if (full_length and rem and target[1, 11] > target[0, 11]):
        lda = discriminant(z[valid].astype(float), q[valid])
        if lda is not None:
            return _Shift(delta, lda, 0., True)
    if gap < .75:
        return None
    # A missing REM anchor cannot be imputed from NREM. This is only the
    # shared quiet/motor offset. No REM-specific direction is estimated.
    delta[1] = 0.
    return _Shift(.75*delta, None, float((target[0, 8]+target[2, 8])/2.), False)


@dataclass(frozen=True)
class _Calibration:
    stats: tuple
    tone_stats: tuple
    primary: Optional[_Shift]
    paired: Optional[_Shift]
    weight: float
    blocked: bool
    flags: Tuple[str, ...]
    diagnostics: tuple

    @property
    def phase(self):
        if self.blocked:
            return "blocked"
        if ((self.primary is not None and self.primary.full and self.weight < 1.) or
                (self.paired is not None and self.paired.full and self.weight >= .25)):
            return "full"
        if self.primary is not None or (self.paired is not None and self.weight > 0.):
            return "partial"
        return "unmapped"

    def normalize(self, x, valid):
        return _scaled(x, valid, self.stats)

    def fast_tone(self, x, valid):
        return _scaled(_activation(x)[:, 0], valid, self.tone_stats)

    def apply(self, x, valid):
        z = self.normalize(x, valid)
        if self.blocked:
            return z
        out = z if self.primary is None else z + self.primary.apply(z)
        if self.paired is not None and self.weight > 0.:
            u = z.copy()
            u[:, 8] = self.fast_tone(x, valid)
            other = u + self.paired.apply(u)
            out = (1.-self.weight)*out + self.weight*other
        out = out.astype(np.float32)
        out[~valid] = 0.
        return out


def _coupling(primary, paired, diag):
    """Require motor separation and an independent cortical change."""
    if paired is None or not paired.full:
        return 0.
    sep, motor, amplitude, _, excess, _, _ = diag
    if sep <= 1. or not .02 <= motor <= .98:
        return 0.
    # Suppress the branch when the motor estimate assigns substantially
    # more epochs to activity than the causal EEG/EMG pilot does.
    coherent = np.clip((amplitude-.2)/.7, 0., 1.)
    concordant = np.clip((.16-excess)/.20, 0., 1.)
    limit = .65 if primary is not None and primary.full else .90
    return float(concordant * coherent * limit)


def _fit(model, history, quality, discriminant, *, limit=1440):
    """Only previously acquired epochs may enter this function."""
    ok = (quality & HARD) == 0
    stats = _stats(history[ok])
    activation = _activation(history)
    tone_stats = _stats(activation[ok, 0])
    idx, gaps = _blocks(len(history), limit)
    q = quality[idx].copy()
    q[gaps] = HARD
    valid = (q & HARD) == 0
    z = _scaled(history[idx], valid, stats)
    pilot = model.predict(z, valid, threads=1)
    post = posterior(pilot, valid, model.metadata["transitions"], causal=True)
    grp = groups(z, valid, pilot)
    anchors = model.metadata["templates"]["anchors"]
    _, _, info = transform(z, q, grp, post, anchors)
    # Separators are not signal loss and do not enter the quality denominator.
    real = np.ones(len(q), bool)
    real[gaps] = False
    check = quality_report(z[real], q[real], grp[real], post[real], info)
    warnings = list(check["flags"])
    recent = quality[-min(120, len(quality)):]
    lost = min(ok.mean(), ((recent & HARD) == 0).mean()) < .95
    flagged = min((quality == 0).mean(), (recent == 0).mean()) < .5
    if lost and "signal_loss" not in warnings:
        warnings.append("signal_loss")
    if flagged and "frequent_quality_flags" not in warnings:
        warnings.append("frequent_quality_flags")
    blocked = bool(check["guard"] or check["valid_fraction"] < .95 or
                   check["clean_fraction"] < .5 or lost or flagged)
    primary = paired = None
    diag = (0.,)*7
    if not blocked and ok.sum() >= 240 and valid.sum() >= 120:
        full_length = ok.sum() >= 360
        primary = _shift(z, valid, grp, info, full_length, discriminant)
        pack, detail = paired_transform(z, q, activation[idx], anchors)
        if pack is not None:
            u = z.copy()
            u[:, 8] = _scaled(activation[idx, 0], valid, tone_stats)
            pp = pack[2]
            paired = _shift(u, valid, pp, detail, full_length, discriminant)
            target = np.asarray(detail["target"])
            motor = pp[valid].argmax(axis=1) == 2
            initial = post[valid].argmax(axis=1) == 2
            diag = (float(detail["separation"]), float(detail["motor_fraction"]),
                    float(target[0, 0]-target[2, 0]), float((initial == motor).mean()),
                    float(motor.mean()-initial.mean()), float(check["group_agreement"]),
                    float(target[1, 11]-target[0, 11]))
    weight = _coupling(primary, paired, diag)
    if (primary is None or not primary.full) and 0. < weight < .25:
        warnings.append("weak_three_state_evidence")
    if paired is not None and paired.full and weight == 0.:
        warnings.append("motor_evidence_rejected")
    return _Calibration(stats, tone_stats, primary, paired, weight, blocked, tuple(warnings), diag)
