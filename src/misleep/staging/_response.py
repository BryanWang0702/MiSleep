"""Fixed source responses and signal-only alignment for complete recordings."""
from pathlib import Path
import gzip
import json
import hashlib
from functools import lru_cache

import numpy as np

from ._context import normalize, neighbors, posterior
from ._registration import groups, transform, quality_report
from ._paired import paired_transform, blend_weight
from ._montage import lead_evidence

_PROBE = "fb80050198041e9dd44876b0d4879d2406d6022c2e2452d493e6434e68158789"
_NAMES = ("fast_muscle", "eeg_slow", "log_theta_delta", "emg_burst")


@lru_cache(maxsize=1)
def _read_probe():
    from ._model import _lightgbm
    with gzip.open(Path(__file__).with_name("rem_probe.json.gz"), "rt", encoding="ascii") as f:
        obj = json.load(f)
    if (obj["format"] != "misleep-review-1" or obj["sha256"] != _PROBE
            or hashlib.sha256(obj["trees"].encode("ascii")).hexdigest() != _PROBE):
        raise ValueError("Damaged REM review model. Reinstall the package.")
    return _lightgbm().Booster(model_str=obj["trees"])


def _ranks(x, valid):
    from scipy.stats import rankdata
    y = np.zeros_like(x, dtype=float)
    if valid.any():
        y[valid] = (rankdata(x[valid], method="average", axis=0)-.5)/valid.sum()-.5
    return y


def _context(z, smoothed, valid):
    """Standardized local and flank differences. Never extend through signal loss."""
    i = np.arange(len(z))
    lo = np.minimum(i, np.maximum.accumulate(np.where(valid, 0, i+1)))
    hi = np.maximum(i+1, np.minimum.accumulate(np.where(valid, len(i), i)[::-1])[::-1])
    prefix = np.vstack((np.zeros(z.shape[1]), z.cumsum(axis=0)))
    squares = np.vstack((np.zeros(z.shape[1]), (z*z).cumsum(axis=0)))
    for radius in (6, 30, 120):
        start = np.maximum(lo, i-radius)
        stop = np.minimum(hi, i+radius+1)
        count = (stop-start)[:, None]
        avg = (prefix[stop]-prefix[start])/count
        sd = np.sqrt(np.maximum(0., (squares[stop]-squares[start])/count-avg**2))
        left = (prefix[i]-prefix[start])/np.maximum(i-start, 1)[:, None]
        right = (prefix[stop]-prefix[i+1])/np.maximum(stop-i-1, 1)[:, None]
        left[i == start] = z[i == start]
        right[i+1 == stop] = z[i+1 == stop]
        for key, diff in (("now", z-avg), ("pre", smoothed-left), ("post", smoothed-right)):
            yield key+str(radius), np.clip(diff/np.maximum(sd, .12), -5, 5)


def _matrix(ft, activation):
    if np.shape(activation) != (len(ft), 3) or not np.isfinite(activation[ft.valid]).all():
        raise ValueError("Expected matching activation measurements.")
    raw = np.column_stack((activation[:, 0], activation[:, 2], ft.values[:, [11, 13]])).astype(float)
    v = ft.valid
    raw[~v] = 0.
    z = normalize(raw, v).astype(float)
    sm = (2*z+neighbors(z, v, -1, 2)+neighbors(z, v, 1, 2))/4
    sr = _ranks(sm, v)
    quiet = v & (sr[:, 0] <= -.12)
    local = np.zeros_like(z)
    if quiet.sum() >= 20:
        center = np.median(sm[quiet], axis=0)
        low, high = np.quantile(sm[quiet], [.15, .85], axis=0)
        local = np.clip((sm-center)/np.maximum((high-low)/2, .1), -5, 5)
    values = {"rank": _ranks(raw, v), "smoothrank": sr, "quiet": local}
    values.update(_context(z, sm, v))
    features = np.column_stack(list(values.values())).astype("f4")
    features[~v] = 0.
    return features, [t+"_"+name for t in values for name in _NAMES]


def _probe(ft, activation):
    x, names = _matrix(ft, activation)
    model = _read_probe()
    if model.feature_name() != names:
        raise ValueError("Unexpected REM probe features.")
    return model.predict(x, num_threads=1)


def weighted_response(x,prob,quality):
    """Return 3 x 15 coefficients and signal-only observability diagnostics.

    Tilt weights towards sustained clean physiological patterns. Solve all
    three probability-regression coefficients jointly. Each corresponds to
    a hypothetical pure pattern of quiet slow, quiet rhythmic, active.
    """
    if len(x)!=len(prob) or len(quality)!=len(x):
        raise ValueError("Input clocks disagree.")
    v=(quality&3)==0
    p=np.asarray(prob,float)
    if p.shape!=(len(x),3) or not np.isfinite(p).all():
        raise ValueError("Invalid proposal array.")
    y=p.argmax(axis=1)
    interior=np.r_[False, (y[1:]==y[:-1])&v[:-1]] & np.r_[(y[1:]==y[:-1])&v[1:], False]
    weight=v*np.where(quality==0,1.,.15)*np.where(interior,1.,.35)*p.max(axis=1)**2
    w=p*weight[:,None]
    gram=w.T@p
    mass=gram.diagonal()
    neff=(w.sum(axis=0)**2)/np.maximum(1.e-9,(w*w).sum(axis=0))
    available=(mass>=8.)&(neff>=12.)
    # Proportional regularization without dependence on recording length.
    ridge=.015*np.maximum(mass,1.)
    clip=np.clip(x.astype(float),-3.,3.)
    response=np.linalg.solve(gram+np.diag(ridge),w.T@clip)
    # A rare or absent pattern cannot move the other two using its extrapolation.
    reliability=np.clip((mass-8.)/40.,0.,1.)*np.clip((neff-12.)/48.,0.,1.)
    return dict(response=response,
                available=available,reliability=reliability,weight=weight)

_CENTER = [[1.1107880881226142, 1.208441578086356, -0.9752958614868701, -0.6161835203208282, -0.9985156086923349, -0.49093275787849183, -1.146811808557319, -0.8327430895234894, -0.918374760202396, 0.6422900437726736, 0.5359710387042663, -1.1374948759689412, -0.7196058146277744, -0.841995722546152, -0.0013351619659686302], [-0.03279552671929867, -1.140894812462618, 1.541563677405716, -0.036824209287429376, 0.3028499952180408, 0.683176154299646, 0.0871910564090126, -0.7694702914139525, -1.0187167907870247, 0.5456116060175294, 0.31909552966554733, 1.3780355625392695, 1.175334325646638, -0.9513959701048063, 0.001077613772740262], [-0.8253935164632163, -0.519187136505467, 0.23877380708747084, -0.03629773185708373, 0.46385395745071606, 0.16055504784435465, 0.6978541754134585, 0.8438626749180203, 1.0399914185476065, -0.5283095731026002, -0.45791929570514167, 0.39673483588887176, 0.02170364919103265, 0.4771834020636834, -0.06943109961434306]]
_SPREAD = [[0.027184614008434596, 0.07504035052367294, 0.08206557759199117, 0.052603850416335605, 0.03407310050847861, 0.048709949584048236, 0.03415387001277881, 0.029814414440925446, 0.20548605149622978, 0.13066081497383708, 0.10336169840324963, 0.07571719181827109, 0.08033568881033243, 0.024801570559396368, 0.03458884541808517], [0.10876827801922906, 0.09891378380519306, 0.10293498136451734, 0.09399960209740185, 0.1062105817746899, 0.07958078622040814, 0.05902779643725156, 0.13487480935351662, 0.29224269716739576, 0.1498739094151022, 0.0916489911021451, 0.13605389493914752, 0.11676518007392088, 0.08132848756850959, 0.058495663223505925], [0.03230651230647962, 0.06878194609310384, 0.09556258952251512, 0.0362410468915254, 0.030824757845962943, 0.07001008223994654, 0.03256530658694123, 0.016507322010327903, 0.23461699294797592, 0.19686233627958255, 0.1591417760726603, 0.07399187557616027, 0.07355891948452102, 0.04820721846744169, 0.04332351287009758]]

def aligned_features(ft, activation, model, z, edge):
    """Use the paired estimate first and refine EEG only with sufficient evidence."""
    valid = ft.valid
    if valid.sum() < 120:
        return z
    target = model.metadata['templates']['anchors']
    pilot = model.predict(z, valid, threads=2)
    post = posterior(pilot, valid, model.metadata['transitions'], boundary=edge)
    q = groups(z, valid, pilot)
    x, _, report = transform(z, ft.quality, q, post, target, strength=.8)
    qc = quality_report(z, ft.quality, q, post, report)
    if qc["guard"]:
        x = z
    proposal, details = paired_transform(z, ft.quality, activation, target)
    if proposal is not None:
        w = blend_weight(qc, lead_evidence(ft), details)
        x = ((1.-w)*x + w*proposal[0]).astype("f4")
    if (ft.quality == 0).sum() < 120:
        return x
    prob = _probe(ft, activation)
    fit = weighted_response(x, prob, ft.quality)
    if not fit["available"][[0, 2]].all():
        return x
    delta = np.asarray(_CENTER) - fit["response"]
    delta = np.sign(delta) * np.maximum(0., np.abs(delta) - _SPREAD)
    shift = np.clip(delta, -1.75, 1.75) * fit["reliability"][:, None]
    use = np.zeros(15)
    use[[0,1,2,3,4,5,6,7,11,12]] = .8
    out = (x + prob @ (shift * use)).astype("f4")
    out[~valid] = 0.
    return out
