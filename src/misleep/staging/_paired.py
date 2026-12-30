"""Exploratory label-free pairing of motor activity and quiet cortical change.

All statistics come from the target features alone. The three auxiliary
measurements are never passed as extra columns to the state model.
"""
from __future__ import annotations

import numpy as np
from scipy.special import expit, logit

from ._context import neighbors, normalize
from ._registration import centers


def _local(x, valid):
    """Two nearest runs on either side, renormalizing at missing samples."""
    if x.ndim == 1:
        return _local(x[:,None], valid)[:,0]
    return (2*x + neighbors(x, valid, -1, 2) + neighbors(x, valid, 1, 2))/4


def _scale(x, valid):
    return normalize(x[:,None], valid)[:,0].astype(float)


def _relative(x, use):
    lower, middle, upper = np.quantile(x[use], [.15, .5, .85])
    return np.clip((x-middle)/max(.10, (upper-lower)/2.), -4., 4.)


def _mixture(x, valid):
    """Two normal components on log amplitude, lower and higher in that order."""
    a,b = np.quantile(x[valid], [.01,.99])
    s = np.clip(x[valid], a, b)
    sd0 = s.std()
    if sd0 < .005:
        return np.full(len(x), .5), np.zeros(5)
    mu = np.quantile(s, [.18,.82])
    sd = np.array([.45,.70])*sd0
    frac = .5

    def probability(values):
        u, v = ((values[None,:]-mu[:,None])/sd[:,None])**2
        return expit(.5*(u-v)+np.log((frac*sd[0])/((1.-frac)*sd[1])))

    for _ in range(36):
        prob = probability(s)
        w = np.stack((1.-prob, prob))
        den = w.sum(axis=1)+1.e-10
        mu = w@s/den
        sd = np.maximum(.12*sd0, np.sqrt((w*(s-mu[:,None])**2).sum(axis=1)/den))
        frac = np.clip(prob.mean(), .02, .98)
    if mu[1] <= mu[0]:
        return np.full(len(x), .5), np.zeros(5)
    out = probability(np.clip(x, mu[0], mu[1]))
    a,b = probability(mu)
    if a >= b:
        out = expit((x-mu.mean())/max(sd0*.25,.001))
    separation = (mu[1]-mu[0])/max(np.sqrt(np.mean(sd**2)),.001)
    return out, np.array([*mu, *sd, separation])


def _recent(x, valid):
    """Best six-epoch support ending 1 to 24 epochs ago, reset at gaps."""
    n = len(x)
    total = np.r_[0., np.cumsum(x*valid)]
    end = np.arange(n)
    start = np.maximum.accumulate(np.where(~valid, end, -1))+1
    window = np.zeros(n)
    if n >= 6:
        window[5:] = (total[6:]-total[:-6])/6
    window[end-start < 5] = 0.
    out = np.zeros(n)
    for k in range(1,min(n,25)):
        out[k:] = np.maximum(out[k:], np.where(end[k:]-k >= start[k:], window[:-k], 0.))
    return out


def _probabilities(z, activation, valid):
    """Return candidate probabilities and intermediate quality measurements."""
    x = _local(np.clip(z.astype(float), -2.5, 2.5), valid)
    fast = _scale(activation[:,0], valid)
    m = _local(fast, valid)
    base, mixture = _mixture(m, valid)
    separation = mixture[-1]
    cortical = _relative(_local(_scale(activation[:,1], valid), valid), valid)
    reliability = expit((separation-1.75)*4)
    motor = expit(reliability*logit(np.clip(base,.02,.98)) + (1.-reliability)*3.5*m)
    low, high = np.quantile(m[valid], [.3,.7])
    a, b = (m<low)&valid, (m>high)&valid
    if min(a.sum(),b.sum()) < 10:
        return None, None, {"reason":"insufficient tone variation"}
    dx = np.median(x[b],axis=0)-np.median(x[a],axis=0)
    rise, fall = np.clip([dx[7],-dx[0]],0.,1.)
    high_gain = np.clip(np.median(cortical[b])-np.median(cortical[a]),0.,1.)
    active = rise*x[:,7]-fall*x[:,0]+.35*high_gain*cortical
    p_wake = expit(logit(np.clip(motor,.02,.98))+.65*active+.75*m)
    quiet = valid&(motor<.35)
    if quiet.sum() < max(24, valid.sum()*.04):
        quiet = a
    slow = _local(_scale(activation[:,2],valid),valid)
    def rel(v):
        return _relative(v,quiet)
    amplitude = .6*rel(-x[:,0])+.4*rel(-slow)
    irregular = .5*rel(x[:,7])+.5*rel(x[:,6])
    rhythm = .55*rel(x[:,11])+.20*rel(x[:,12])+.15*rel(-x[:,1])+.1*rel(x[:,2])
    change = .40*amplitude+.30*irregular+.30*rhythm
    preceding = _recent((1.-motor)*expit((.6-change)*5), valid)
    prior = expit((preceding-.55)*8)
    rem_quiet = expit((change-.85)*6)*expit((amplitude-.55)*4)*(.2+.8*prior)
    q = np.column_stack(((1.-p_wake)*(1.-rem_quiet), (1.-p_wake)*rem_quiet, p_wake))
    q = np.clip(q,0.,1.)
    q /= q.sum(axis=1,keepdims=True)
    q[~valid] = 1./3
    info = dict(quiet_epochs=int(quiet.sum()), mixture=mixture.tolist(),
                separation=float(separation), eeg_change=float(dx[0]),
                emg_change=float(dx[8]), entropy_change=float(dx[7]),
                cortical_high_gain=float(high_gain),
                motor_fraction=float(np.mean(p_wake[valid]>.5)),
                quiet_rem_fraction=float(np.mean(rem_quiet[quiet]>.5)))
    return q,fast,info


def paired_transform(z, quality, activation, source, *, strength=.85):
    """Propose a state-conditional location correction. Caller controls fallback."""
    activation = np.asarray(activation)
    valid = (quality&3)==0
    if (activation.shape != (len(z),3) or activation.dtype.kind not in "fiu"
        or not np.isfinite(activation[valid]).all()):
        raise ValueError("Provide matching activation features for these EEG and EMG samples.")
    if valid.sum()<120:
        return None, {"reason":"short recording"}
    q,fast,info = _probabilities(z, activation, valid)
    if q is None:
        return None, info
    u = z.copy()
    u[:,8] = fast
    winner = q.argmax(axis=1)+1
    stable = (winner==np.r_[0,winner[:-1]]) & (winner==np.r_[winner[1:],0])
    stable &= np.r_[False,valid[:-1]] & np.r_[valid[1:],False]
    weight = q.max(axis=1)**2
    weight[~valid] = 0.
    weight *= np.where(stable,1.,.35)
    weight *= np.where(quality>0,.5,1.)
    target,mass = centers(u,winner,weight)
    active = mass>=8
    if active[0] and active[1] and target[1,11]<=target[0,11] and target[1,0]>.5:
        active[1] = False
    if not (active[0] and active[2]) or target[2,8] <= target[0,8]:
        return None, dict(info, reason="insufficient quiet or motor support")
    source = np.asarray(source,dtype=float)
    delta = np.clip(source-target,-3.,3.)
    delta[~active] = 0.
    out = (u+strength*(q@delta)).astype("f4")
    out[~valid] = 0.
    winner[~valid] = 0
    core = np.where(stable & (quality==0) & (q.max(axis=1)>=.75),winner,0).astype("i1")
    info.update(mass=mass.tolist(),active=active.tolist(),target=target.tolist(),source=source.tolist(),
                shift=(strength*delta).tolist(),strength=float(strength),
                counts=np.bincount(core,minlength=4)[1:4].tolist(),
                precondition_rms=float(np.sqrt(np.mean((u[valid]-z[valid])**2))),
                rms=float(np.sqrt(np.mean((out[valid]-z[valid])**2))))
    return (out,core,q,weight,winner),info


def blend_weight(qc, lead, proposal):
    """Fixed support rule. No annotations, file names or laboratory identifiers."""
    if proposal.get("separation",0.) < 1. or not .02 <= proposal.get("motor_fraction",0.) <= .98:
        return 0.
    if not (qc["check_recording"] or lead.warning):
        return .25
    return .5 if qc["group_agreement"] >= .85 and not lead.warning else .85
