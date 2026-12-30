"""Standardization, temporal features and sequence scores."""
import numpy as np
from .features import FEATURES

def normalize(values, valid):
    """Clip the outer 1% of usable values for estimating mean and scale."""
    x = np.asarray(values, dtype=np.float64)
    v = x[valid]
    lo, hi = np.percentile(v, [1., 99.], axis=0)
    v = np.clip(v, lo, hi)
    z = np.clip((x-v.mean(axis=0)) / np.maximum(v.std(axis=0), 1e-6), -5, 5)
    z[~valid] = 0
    return z.astype(np.float32)


def neighbors(x, valid, sign, width=3):
    """Mean of up to width consecutive neighbors without crossing a gap."""
    out = np.zeros_like(x)
    count = np.zeros(len(x), np.int32)
    good = valid.copy()
    for j in range(1, min(len(x), width+1)):
        dest, src = (slice(j,None),slice(None,-j)) if sign < 0 else (
            slice(None,-j),slice(j,None))
        good[dest] &= valid[src]
        keep = good[dest]
        count[dest] += keep
        out[dest] += x[src] * keep[:,None]
    out /= np.maximum(1,count[:,None])
    out[count==0] = x[count==0]
    return out


def context(z, valid, mode):
    if mode == "epoch":
        return z
    if mode not in {"context","past"}:
        raise ValueError("mode must be epoch, context or past")
    left = neighbors(z, valid, -1)
    if mode == "past":
        return np.column_stack((z,left,np.abs(z-left)))
    right = neighbors(z, valid, 1)
    return np.column_stack((z, (left + right) / 2, np.abs(left-right)))


def feature_names(mode):
    if mode == "epoch":
        return list(FEATURES)
    tags = ("past_", "change_") if mode == "past" else ("flank_", "contrast_")
    return list(FEATURES) + [t + f for t in tags for f in FEATURES]


def edge_features(x, valid):
    """Contrasts at the boundary immediately before epoch t."""
    past = neighbors(x,valid,-1,3)
    prev = np.vstack([x[:1],x[:-1]])
    later = neighbors(x,valid,1,2)
    left_right = np.abs(past-(x+2*later)/3)
    return np.column_stack((np.abs(x-prev),left_right))


def _prefix(a):
    """All normalized matrix prefix products in O(T) work and O(log T) calls."""
    n = len(a)
    if n < 2:
        return a
    pairs = a[:n-1:2] @ a[1::2]
    pairs /= np.maximum(pairs.sum(axis=(1,2), keepdims=True),1e-250)
    partial = _prefix(pairs)
    out = np.empty_like(a)
    out[0] = a[0]
    out[1::2] = partial
    even = out[2::2]
    even[:] = partial[:len(even)] @ a[2::2]
    even /= np.maximum(even.sum(axis=(1,2),keepdims=True),1e-250)
    return out


def posterior(p, valid, trans, *, boundary=None, power=.65, boost=2., causal=False):
    """Tempered chain marginals. Each gap resets the prior on both sides.

    Inputs are classifier scores, not emissions from a generative model. This
    is a discriminative chain with row-normalized transition potentials.
    """
    if not np.isfinite(power) or not 0 < power <= 5:
        raise ValueError("power must be in (0, 5].")
    n = len(p)
    a = np.broadcast_to(np.asarray(trans,float),(n,3,3)).copy()
    if boundary is not None:
        diagonal = np.arange(3)
        a[:,diagonal,diagonal] *= np.exp(-boost*boundary)[:,None]
        a /= a.sum(axis=2,keepdims=True)
    starts = ~valid | np.r_[True,~valid[:-1]]
    a[starts] = 1/3
    a *= np.maximum(p[:,None,:],1e-8)**power
    f = _prefix(a).sum(axis=1)
    if not causal and n>1:
        b = _prefix(a[:0:-1].transpose(0,2,1)).sum(axis=1)[::-1]
        f[:-1] *= b
    f /= np.maximum(f.sum(axis=1,keepdims=True),1e-250)
    f[~valid] = 1/3
    return f
