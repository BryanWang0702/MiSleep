"""Registration of target epochs using state-dependent physiological evidence.

The reference templates are stored with the source model. The small local
linear discriminant only proposes groups. It never replaces the classifier.
"""
from __future__ import annotations

import numpy as np
from scipy.special import softmax
from scipy.ndimage import maximum_filter1d, uniform_filter1d

from .features import HARD
from ._context import neighbors


def groups(z, valid, pilot, *, shrink=.04, rounds=2):
    """Ridge-regularized pooled covariance. Keep a support check per class."""
    x = z[valid].astype(float)
    pr = pilot[valid].astype(float)
    out = np.full((len(z),3),1./3)
    if not len(x):
        return out
    for _ in range(rounds):
        lab = pr.argmax(axis=1)
        count = np.bincount(lab,minlength=3)
        active = count>=10
        if active.sum()<2:
            break
        rows = np.flatnonzero(active)
        mu = np.stack([x[lab==s].mean(axis=0) for s in rows])
        use = active[lab]
        centered = x[use]-mu[np.searchsorted(rows,lab[use])]
        cov = (centered.T@centered)/max(1,len(centered))
        w = np.linalg.solve(cov+np.eye(z.shape[1])*shrink,mu.T)
        scores = x@w - .5*np.diag(mu@w) + np.log(count[active])
        if active.all():
            pr = softmax(scores,axis=1)
        else:
            remaining = pr[:,~active].sum(axis=1,keepdims=True)
            pr[:,active] = (1.-remaining)*softmax(scores,axis=1)
    out[valid] = pr
    return out


def _preceding_sleep(p, valid):
    # Maximum recent NREM occupancy in trailing 30-s windows. Reset at gaps.
    x = np.where(valid,p[:,0],0.)
    past = uniform_filter1d(x,size=6,origin=2,mode="constant")
    recent = maximum_filter1d(past,size=25,origin=12,mode="constant")
    if not valid.all():
        # Remove contributions from before a gap using bounded local updates.
        idx = np.flatnonzero(valid & np.r_[False,~valid[:-1]])
        for start in idx:
            part = x[start:start+30]
            tmp = uniform_filter1d(part,size=6,origin=2,mode="constant")
            recent[start:start+len(part)] = maximum_filter1d(tmp,size=25,origin=12,mode="constant")
    return recent


def evidence(z, quality, q, posterior, *, cues=True, stable=True,
             cap=0, history=True, mode="strict", clean=True):
    valid = (quality&HARD)==0
    winner = np.where(valid,q.argmax(axis=1)+1,0)
    interior = (winner==np.r_[0,winner[:-1]])&(winner==np.r_[winner[1:],0])&valid
    x = np.clip(z,-2.5,2.5)
    sm = .5*x+.25*(neighbors(x,valid,-1,2)+neighbors(x,valid,1,2))
    tone = sm[:,8]
    n = .45*sm[:,1]-.35*sm[:,11]+.2*sm[:,0]-.6*tone
    r = .45*sm[:,11]+.25*sm[:,2]+.2*sm[:,12]+.1*sm[:,5]-.9*tone
    prev = _preceding_sleep(posterior,valid)
    support = np.column_stack(((n>0)&(tone<.25)&(n>r),
                               (tone<.1)&(r>n)&(r>.25)&((prev>.5) if history else True),
                               tone>.25))
    if mode=="loose":
        support = np.column_stack(((n>-.5)&(tone<.5),
                                   (r>-.1)&(tone<.5),tone>-.5))
    chosen = support[np.arange(len(z)),winner-1] & valid
    weight = q.max(axis=1)
    if stable:
        weight *= np.where(interior,1.,.35)
    if cues:
        weight *= np.where(chosen,1.,.05)
    if clean:
        weight *= np.where(quality==0,1.,.15)
    weight[~valid] = 0.
    core = valid & chosen & interior & (quality==0) & (q.max(axis=1)>=.75)
    if cap:
        run = np.cumsum(np.r_[True,winner[:-1]!=winner[1:]])-1
        mass = np.bincount(run,weights=weight)
        weight *= np.minimum(1.,cap/np.maximum(mass[run],1.e-12))
    return winner,weight,np.where(core,winner,0).astype(np.int8)


def centers(z, winner, weight):
    """Weighted centers. One missing state cannot veto evidence for the others."""
    mass = np.bincount(winner,weights=weight,minlength=4)[1:4]
    result = np.zeros((3,z.shape[1]))
    for k in np.flatnonzero(mass>0):
        idx = winner==k+1
        result[k] = np.average(z[idx],axis=0,weights=weight[idx])
    return result,mass


def transform(z, quality, q, pilot, reference, *, strength=.8, cap=0, clip=2.,
              clean=True, cues=True, stable=True, history=True, mode="strict",
              support=8., guard=True, scale=0., return_weights=False):
    """Reliability weighted location registration in standardized coordinates."""
    winner,weight,core = evidence(z,quality,q,pilot,cues=cues,stable=stable,history=history,
                                  cap=cap,mode=mode,clean=clean)
    valid = (quality&HARD)==0
    a,mass = centers(z,winner,weight)
    b = np.asarray(reference,dtype=float)
    ok = mass>=support
    # Inverted class geometry makes shifts unsafe. A missing class is neutral.
    if guard:
        if ok[0] and ok[2] and a[2,8] <= a[0,8]:
            ok[2] = False
        if ok[0] and ok[1] and a[1,11] <= a[0,11]:
            ok[1] = False
        if ok.sum()<2:
            ok[:] = False
    delta = np.clip(b-a,-clip,clip)
    delta[~ok] = 0.
    if scale:
        delta *= np.minimum(1.,mass/scale)[:,None]
    d = (q@delta)*strength
    out = (z+d).astype(np.float32)
    out[~valid] = 0.
    info = dict(method="physiology",strength=float(strength),applied=bool(ok.any()),
                counts=np.bincount(core,minlength=4)[1:].tolist(),
                mass=mass.round(3).tolist(),active=ok.tolist(),
                target=a.round(5).tolist(),source=b.round(5).tolist(),
                shift=(strength*delta).round(5).tolist(),cap=cap,
                rms=float(np.sqrt(np.mean(d[valid]**2))) if valid.any() else 0.)
    if not ok.all():
        info["reason"] = "insufficient or inconsistent state evidence"
    if return_weights:
        return out,core,info,weight,winner
    return out,core,info


def quality_report(z, quality, q, post, mapping):
    valid = (quality&3)==0
    clean = float((quality==0).mean())
    corr = None
    if valid.sum()>=60:
        a,b = z[valid,0].astype(float),z[valid,8].astype(float)
        a -= a.mean()
        b -= b.mean()
        den = np.sqrt((a@a)*(b@b))
        if den>1.e-8:
            corr = float(np.clip((a@b)/den,-1.,1.))
    agreement = float((q[valid].argmax(axis=1)==post[valid].argmax(axis=1)).mean()) if valid.any() else 0.
    rem_fraction = float((q[valid].argmax(axis=1)==1).mean()) if valid.any() else 0.
    tone = None
    if "target" in mapping:
        target = np.asarray(mapping["target"])
        tone = float(target[2,8]-target[0,8])
    risks = []
    if corr is not None and corr>0.:
        risks.append("positive_amplitude_correlation")
    if clean<.5:
        risks.append("frequent_quality_flags")
    if valid.mean()<.95:
        risks.append("signal_loss")
    if agreement < .8:
        risks.append("low_group_agreement")
    if rem_fraction>.2:
        risks.append("unusual_candidate_REM_fraction")
    if tone is not None and tone<.75:
        risks.append("weak_tone_separation")
    if valid.sum()<120:
        risks.append("short_recording")
    # Disabling a shift leaves a review warning in place. It does not certify
    # that the unmapped prediction is reliable.
    guard = ((corr is not None and corr>0. and
              (agreement<.8 or rem_fraction>.2 or clean<.2
               or (tone is not None and tone<.75))) or valid.sum()<120)
    return dict(flags=risks,check_recording=bool(risks),guard=bool(guard),
                clean_fraction=clean,valid_fraction=float(valid.mean()),
                log_amplitude_correlation=corr,group_agreement=agreement,
                candidate_rem_fraction=rem_fraction,tone_contrast=tone)
