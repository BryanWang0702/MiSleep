"""Causal, completed-epoch state estimates. No device or trigger I/O.

One scorer owns one synchronous EEG/EMG pair. It cannot be shared across
animals. The separate causal booster sees current and past features only.
Normalization statistics refresh from *previously completed* epochs.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from collections import deque
from pathlib import Path
from typing import Tuple

import numpy as np
from .features import (FEATURES, HARD, SECONDS, EpochFeatures, _block, _rate, _vector)
from ._context import context
from ._model import load_model

NAMES = ("", "NREM", "REM", "Wake", "Unscored")


@dataclass(frozen=True)
class Decision:
    """A proposal for logging. The score is uncalibrated causal support.

    end_s is the earliest decision time, relative to the stream origin. A
    proposal is never made for an earlier epoch sitting in a delayed buffer.
    In replay mode the same logic assumes delivery on time at every epoch.
    """
    end_s: float
    label: int
    support: Tuple[float, float, float]
    quality: int
    proposal: bool
    reason: str
    flags: Tuple[str, ...]

    @property
    def start_s(self):
        return self.end_s-SECONDS

    @property
    def state(self):
        return NAMES[self.label]

    @property
    def score(self):
        return max(self.support) if self.label != 4 else 0.


@dataclass(frozen=True)
class StreamOptions:
    """Epoch counts refer to 5 s. Cooldown and permitted delay are seconds.

    The default REM guard requires full history evidence, recent NREM,
    low muscle tone and elevated theta. It can suppress genuine episodes.
    preroll_s is a silent observation interval after each
    reset. It never counts toward the consecutive proposal requirement.
    """
    target: int = 2
    threshold: float = .9
    stable: int = 2
    cooldown_s: float = 60.
    warmup: int = 120
    refresh: int = 180
    history: int = 4320
    max_lag_s: float = .5
    rem_guard: bool = True
    preroll_s: float = 0.

    def __post_init__(self):
        if (self.target not in (1,2,3) or not isinstance(self.target,(int,np.integer))
                or isinstance(self.target,bool)):
            raise ValueError("target must be 1 NREM, 2 REM or 3 Wake")
        for name in ("stable","warmup","refresh","history"):
            v = getattr(self,name)
            if not isinstance(v,(int,np.integer)) or isinstance(v,bool) or v<1:
                raise ValueError(f"{name} must be a positive epoch count.")
        if self.warmup<12 or self.history<self.warmup or self.refresh>self.history:
            raise ValueError("Set warmup>=12 and history>=max(warmup,refresh).")
        if (not np.isfinite([self.cooldown_s,self.threshold,self.max_lag_s]).all() or
                self.cooldown_s<0 or self.max_lag_s<0 or not 0<self.threshold<=1):
            raise ValueError("Invalid threshold, cooldown or lag.")
        if not isinstance(self.rem_guard,bool):
            raise ValueError("rem_guard is a Boolean option for REM proposals only.")
        if (isinstance(self.preroll_s, (bool, np.bool_)) or
                not isinstance(self.preroll_s, (float, int, np.floating, np.integer)) or
                not np.isfinite(self.preroll_s) or self.preroll_s < 0):
            raise ValueError("preroll_s must be a finite nonnegative number of seconds.")


class _REMGuard:
    """Read causal observations and probabilities in temporal order."""

    def __init__(self):
        self.nrem=deque(maxlen=6)
        self.last_sleep=-np.inf
        self.last_cues=None

    def reset(self):
        self.nrem.clear()
        self.last_cues=None
        self.last_sleep=-np.inf

    def step(self,index,prob,quality,blocked,cues):
        if blocked or quality&HARD or cues is None:
            self.reset()
            return "no_history"
        if quality:
            self.nrem.clear()
            self.last_cues=None
            return "flagged_signal"
        recent=index-self.last_sleep<=24
        old=self.last_cues
        self.last_cues=cues
        self.nrem.append(float(prob[0]))
        if len(self.nrem)==6 and sum(self.nrem)>=6*.65:
            self.last_sleep=index
        if not recent:
            return "no_recent_nrem"
        if old is None:
            return "insufficient_cues"
        return self._check(old, cues)

    def _check(self, old, cues):
        tone, ratio, peak, delta, theta, fast = (cues[:6]+old[:6])/2.
        if tone >= .2 or fast >= 0. or cues[5] >= .35:
            return "high_muscle_tone"
        if ratio <= .3 or delta >= .25 or (peak <= 0. and theta <= .25):
            return "weak_theta"
        if cues[6] < .85 or cues[7] > .05:
            return "weak_current_evidence"
        return ""


def _discriminant(z, q):
    """Predict grouping evidence for *subsequent* epochs, with fixed coefficients."""
    y = q.argmax(axis=1)
    n = np.bincount(y,minlength=3)
    if n.min()<10:
        return None
    mu = np.stack([z[y==k].mean(axis=0) for k in range(3)])
    e = z - mu[y]
    cov = (e.T@e)/len(z)+.04*np.eye(z.shape[1])
    w = np.linalg.solve(cov,mu.T)
    b = -.5*np.diag(mu@w)+np.log(n)
    return w,b


class _Engine:
    """Vectorized across intervals where normalization statistics stay fixed."""

    def __init__(self,options):
        self.model = load_model("causal")
        self.cfg = options
        self.start()

    def start(self,epoch=0):
        self.origin = epoch
        self.count = 0
        self.past = np.empty((0,len(FEATURES)),np.float32)
        self.quality = np.empty(0,np.uint8)
        self.ready = self.blocked = False
        self.params = None
        self.next_update = self.cfg.warmup
        self.prob = None
        self.flags = ()
        self.last = -np.inf
        self.streak = 0
        self.fired = False
        self.gate = _REMGuard() if self.cfg.rem_guard and self.cfg.target == 2 else None

    def _normalize(self,x,valid):
        z = np.clip((x-self.center)/self.scale,-5.,5.)
        z[~valid] = 0.
        return z.astype(np.float32)

    def _update(self):
        # Everything in past precedes the next epoch. Dead channels and
        # long periods of signal loss cannot provide a normalization baseline.
        h = self.past
        quality = self.quality
        valid = (quality&HARD)==0
        self.ready = valid.sum()>=self.cfg.warmup
        self.blocked = False
        if not self.ready:
            self.flags = ("insufficient_history",)
            self.prob = None
            return
        from ._stream_map import _fit
        self.params = _fit(self.model, h, quality, _discriminant)
        self.center, self.scale = self.params.stats
        self.flags, self.blocked = self.params.flags, self.params.blocked

    def _infer(self,x,quality):
        if not self.ready:
            return None
        # Re-express the last three samples using the same normalization as
        # the new window. This remains prefix invariant on a refresh boundary.
        n = len(x)
        a = np.concatenate((self.past[-3:],x))
        valid = (np.r_[self.quality[-3:],quality]&HARD)==0
        z = self.params.apply(a,valid)
        u = context(z,valid,"past")[-n:]
        return self.model.state.predict(u,num_threads=1)

    def _one(self,raw,quality,epoch,late,cues=None):
        when = (self.origin+epoch+1)*SECONDS
        if raw is None or quality&HARD:
            self.prob = None
            if self.gate is not None:
                self.gate.reset()
            self.streak = 0
            self.fired = False
            return Decision(float(when),4,(1/3,1/3,1/3),int(quality),False,
                            "invalid_signal" if quality&HARD else "warmup",self.flags)
        prior = 1/3 if self.prob is None else self.prob@self.model.metadata["transitions"]
        scores = prior * np.maximum(raw,1e-8)
        self.prob = scores / scores.sum()
        label = int(self.prob.argmax()+1)
        veto = self.gate.step(epoch,self.prob,quality,self.blocked,cues) if self.gate else ""
        proposal = False
        if label!=self.cfg.target:
            self.fired = False
        if quality or self.blocked:
            reason = "flagged_signal" if quality else "check_history"
            self.streak = 0
        elif epoch*SECONDS < self.cfg.preroll_s:
            reason = "preroll"
            self.streak = 0
        elif self.gate is not None and self.params.phase != "full":
            reason = "insufficient_history"
            self.streak = 0
        elif label!=self.cfg.target or self.prob[label-1]<self.cfg.threshold:
            reason = "other_state" if label!=self.cfg.target else "low_support"
            self.streak = 0
        else:
            self.streak += 1
            if late:
                reason = "late"
            elif self.fired:
                reason = "same_bout"
            elif self.streak<self.cfg.stable:
                reason = "waiting"
            elif veto:
                reason = veto
            elif when-self.last<self.cfg.cooldown_s:
                reason = "cooldown"
            else:
                reason = "proposed"
                self.last = when
                self.fired = proposal = True
        return Decision(float(when),label,tuple(map(float,self.prob)),int(quality),
                        proposal,reason,self.flags)

    def ingest(self,values,quality,arrival=None):
        out = []
        i = 0
        while i<len(values):
            if self.count==self.next_update:
                self._update()
                self.next_update += min(self.cfg.refresh, 60, 360-self.count) if self.count < 360 else self.cfg.refresh
            n = min(len(values)-i,self.next_update-self.count)
            x = values[i:i+n]
            q = quality[i:i+n]
            raw = self._infer(x,q)
            cues = None
            if self.gate is not None and self.ready:
                valid = (q&HARD)==0
                z = self._normalize(x,valid)
                fast = self.params.fast_tone(x,valid)
                cues = np.column_stack((z[:,[8,11,12,1,2]], fast, raw[:,1:3]))
            for j in range(n):
                index = self.count+j
                late = (arrival is not None and
                        arrival>(self.origin+index+1)*SECONDS+self.cfg.max_lag_s+1e-9)
                out.append(self._one(None if raw is None else raw[j],q[j],index,late,
                                     None if cues is None else cues[j]))
            self.past = np.concatenate((self.past,x))[-self.cfg.history:].copy()
            self.quality = np.concatenate((self.quality,q))[-self.cfg.history:].copy()
            i += n
            self.count += n
        return out


def replay_features(features, *, options=None):
    """Chronological dry run, assuming timely delivery. No future statistics."""
    if (not isinstance(features,EpochFeatures) or features.values.shape!=(len(features),len(FEATURES))
            or features.quality.shape!=(len(features),) or not np.isfinite(features.values).all()):
        raise ValueError("Expected valid EpochFeatures.")
    engine = _Engine(options or StreamOptions())
    return engine.ingest(features.values,features.quality)


class ClosedLoopScorer:
    """Causal state proposals from synchronous, equal-rate EEG/EMG chunks.

    Supply the absolute start sample for gap/reordering detection. Missing
    chunks require reset(), discarding state and repeating the warmup. The
    caller must verify actual wall-clock freshness and all device interlocks.
    This object never actuates hardware. Use a single consumer per stream.
    """

    def __init__(self,fs,*,options=None):
        self.fs = _rate(fs)
        self.options = options or StreamOptions()
        if not isinstance(self.options,StreamOptions):
            raise TypeError("Use a StreamOptions object.")
        self._engine = _Engine(self.options)
        self.model_sha256 = self._engine.model.fingerprint
        self.reset()

    def reset(self,*,start_sample=0):
        """Clear the whole stream. Restart at an exact 5 s boundary."""
        if not isinstance(start_sample,(int,np.integer)) or start_sample<0:
            raise ValueError("Use a non-negative integer start_sample.")
        epoch = round(start_sample/(SECONDS*self.fs))
        if start_sample!=round(epoch*SECONDS*self.fs):
            raise ValueError("Reset at the next 5 s epoch boundary.")
        self._engine.start(epoch)
        self._next = int(start_sample)
        self._eeg = self._emg = np.empty(0)
        self._broken = False
        self._arrival = -np.inf

    @property
    def next_sample(self):
        return self._next

    @property
    def pending_samples(self):
        return len(self._eeg)

    def push_live(self,eeg,emg,*,start_sample,clock):
        """Require explicit sample numbers and an elapsed-time clock for live use.

        Supply a callable returning monotonic seconds since the acquisition of
        sample zero. The clock is checked before and after processing. Any
        proposal that has aged out before return is suppressed. Its cooldown
        remains active to avoid a second proposal based on stale evidence.
        The receiving application must check the clock again before any use.
        """
        if not callable(clock) or start_sample is None:
            raise ValueError("Provide start_sample and a monotonic acquisition clock.")
        try:
            before = float(clock())
            out = self.push(eeg,emg,start_sample=start_sample,arrival_s=before)
            after = float(clock())
            if not np.isfinite(after) or after<before:
                raise ValueError("Live clock went backwards or stopped reporting elapsed seconds.")
            self._arrival = after
            return [replace(d, proposal=False, reason="processing_delay")
                    if d.proposal and after>d.end_s+self.options.max_lag_s+1.e-9 else d for d in out]
        except Exception:
            self._broken = True
            raise

    def push(self,eeg,emg,*,start_sample=None,arrival_s=None):
        """Return one Decision per complete epoch. No padding or interpolation of gaps.

        arrival_s is the observed elapsed time since sample zero. Its default
        is the acquisition end of this chunk. A late decision cannot propose.
        """
        if self._broken:
            raise RuntimeError("Discontinuous or failed stream. Call reset before continuing.")
        if start_sample is not None:
            if not isinstance(start_sample,(int,np.integer)) or start_sample!=self._next:
                self._broken = True
                raise ValueError("Discontinuous sample clock. Reset before resuming.")
        a,b = _vector(eeg),_vector(emg)
        if len(a)!=len(b):
            raise ValueError("Expected synchronized EEG/EMG with equal sample counts.")
        end = (self._next+len(a))/self.fs
        arrival_s = end if arrival_s is None else float(arrival_s)
        if not np.isfinite(arrival_s) or arrival_s+1/self.fs<end:
            raise ValueError("Arrival cannot precede acquisition of the chunk.")
        if arrival_s<self._arrival:
            self._broken = True
            raise ValueError("Non-monotone arrival clock. Reset before resuming.")
        self._arrival = arrival_s
        if not len(a):
            return []
        first = self._engine.origin+self._engine.count
        start = self._next-len(self._eeg)
        a = np.concatenate((self._eeg,a))
        b = np.concatenate((self._emg,b))
        self._next += len(eeg)
        final = int(np.floor(end/SECONDS+1e-9))
        take = int(round(final*SECONDS*self.fs))-start
        self._eeg = a[take:].copy()
        self._emg = b[take:].copy()
        if first>=final:
            return []
        try:
            def rows(signal,i,j):
                n = round(SECONDS*self.fs)
                if (SECONDS*self.fs).is_integer():
                    return signal[(i-first)*n:(j-first)*n].reshape(-1,n)
                out = np.empty((j-i,n))
                for k in range(i,j):
                    u = round(k*SECONDS*self.fs)-start
                    v = round((k+1)*SECONDS*self.fs)-start
                    out[k-i] = np.interp(np.arange(n)*(v-u)/n,np.arange(v-u),signal[u:v])
                return out
            decisions = []
            for i in range(first,final,256):
                j = min(i+256,final)
                values,q = _block(rows(a,i,j),rows(b,i,j))
                decisions.extend(self._engine.ingest(values,q,arrival_s))
            return decisions
        except Exception:
            self._broken = True
            raise
