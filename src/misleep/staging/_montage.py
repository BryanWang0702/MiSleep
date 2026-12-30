"""Optional pairwise EEG quality check. Never selects a channel silently."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional

import numpy as np

from .features import EpochFeatures, SECONDS, FEATURES
from ._context import neighbors, normalize


@dataclass(frozen=True)
class LeadEvidence:
    """Within-record spectral contrast between two low-muscle subsets.

    No prediction or annotation is an input. A low score has several
    possible explanations, including recording site and state composition.
    """
    score: Optional[float]
    contrast: Optional[float]
    clean_fraction: float
    valid_fraction: float
    low_amplitude_s: int
    high_amplitude_s: int
    theta_delta: Optional[float]
    theta_peak: Optional[float]
    slow: Optional[float]
    reason: str

    @property
    def eligible(self):
        return self.score is not None

    @property
    def warning(self):
        return not self.eligible or self.score < .35

    def as_dict(self):
        return dict(asdict(self), eligible=self.eligible, warning=self.warning)


def lead_evidence(features):
    """Return a batch-only advisory for one EEG + EMG pair.

    Given low muscle tone, a putative desynchronized subset should exhibit
    more rhythmic theta and less slow-wave activity than a high-amplitude
    subset. Rank-based proxies can be misleading in short, atypical or
    single-state recordings. Neither subset is called REM or NREM.
    """
    if (not isinstance(features, EpochFeatures) or not len(features)
            or features.values.shape != (len(features), len(FEATURES))
            or features.quality.shape != (len(features),)
            or not np.isfinite(features.values).all()):
        raise ValueError("Provide finite, complete EEG and EMG epoch features.")
    valid = features.valid
    clean = features.quality == 0
    vc, cc = float(valid.mean()), float(clean.mean())
    def insufficient(reason, a=0, b=0):
        return LeadEvidence(None,None,cc,vc,a,b,None,None,None,reason)
    if len(clean)*SECONDS<1200:
        return insufficient("short_recording")
    if vc<.8:
        return insufficient("signal_loss")
    if clean.sum()*SECONDS<240:
        return insufficient("few_clean_epochs")
    z=normalize(features.values,valid)
    # Use a symmetric local mean, substituting the central value where
    # the immediately adjacent epoch cannot contribute.
    z=(z+neighbors(z,clean,-1,1)+neighbors(z,clean,1,1))/3.
    quiet=clean & (z[:,8]<=np.quantile(z[clean,8],.45))
    low,high=np.quantile(z[quiet,0],[.3,.7])
    if low>=high:
        return insufficient("no_amplitude_contrast")
    a=quiet & (z[:,0]<=low)
    b=quiet & (z[:,0]>=high)
    n_a,n_b=int(a.sum()*SECONDS),int(b.sum()*SECONDS)
    if min(n_a,n_b)<120:
        return insufficient("few_quiet_epochs",n_a,n_b)
    delta=np.median(z[a],axis=0)-np.median(z[b],axis=0)
    ratio,peak,slow=float(delta[11]),float(delta[12]),-float(delta[1])
    contrast=.6*ratio+.2*peak+.2*slow
    score=contrast-.5*(1.-cc)
    return LeadEvidence(score,contrast,cc,vc,n_a,n_b,ratio,peak,slow,
                        "weak_spectral_contrast" if score<.35 else "ok")
