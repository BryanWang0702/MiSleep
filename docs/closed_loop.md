# LightGBM sleep staging in MiSleep 0.3.7

Install from the v0.3.7 checkout with `python -m pip install ".[analysis]"`.
MiSleep handles normalization and feature mapping internally. Both paths
use frozen LightGBM classifiers. No target labels or manual calibration
examples are needed. Use simultaneous parietal EEG and EMG.

## Live decision logging

Use one scorer per animal and acquisition stream. Feed simultaneous
parietal EEG and EMG vectors sampled at the same known rate (at least
100 Hz). Arrays must be one-dimensional. Use the original sampling rate.
Keep the channel gains, order and sample clock consistent.

```python
from misleep.staging import ClosedLoopScorer, StreamOptions

# Create once, before starting acquisition. fs is the actual sample rate.
fs = 256
scorer = ClosedLoopScorer(fs, options=StreamOptions(target=2, preroll_s=7200))

def on_chunk(eeg, emg, first_sample, elapsed_seconds):
    # elapsed_seconds is a callable returning seconds since sample zero.
    for d in scorer.push_live(eeg, emg, start_sample=first_sample,
                              clock=elapsed_seconds):
        print(d.end_s, d.state, d.support, d.quality, d.proposal, d.reason)
```

Pass the acquisition device's absolute sample index, preserving gaps.
Use a monotonic clock synchronized to sample zero, including after reset.
At 256 Hz, 256 samples per call is a practical starting point. Provide each
completed chunk immediately. A 5 s window ending at t=5 is evaluated only
once its samples have arrived. Buffered results older than the lag budget
cannot propose. The live call checks elapsed time again after computation.
For offline playback `push` assumes the chunk arrives at its sample end
unless supplied `arrival_s`. Use `replay_features(extract_features(eeg, emg, fs))`
for a chronological replay with timely arrival at each window.

- State codes are 1 NREM, 2 REM, 3 Wake and 4 unscored. Support is ordered
  NREM, REM, Wake. Interpret it as a model score. Ignore the uniform
  placeholder on unscored epochs. Quality bits 1 and 2 mean missing or flat
  signals. Bits 4 and 8 flag clipping or impulses.
- The default first 120 usable windows take at least 10 minutes. History
  statistics use completed windows only, spanning up to six hours. Optional
  `preroll_s` mutes candidate logging from the start or reset, including warmup.
  Its default is zero. The example's two hours are for silent observation.
  They do not guarantee accuracy.
- Default REM proposals require two consecutive clean windows at support
  ≥0.90, acceptable signal history, a 60 s cooldown and at most 0.5 s lag.
  The same predicted bout cannot propose twice. The default REM guard
  requires complete history-based mapping, recent NREM, low muscle tone,
  sufficient theta evidence and agreement with the current classifier.
  Mapping only uses earlier completed epochs. It can be partial after
  20 minutes and complete from 30 minutes if there is enough evidence.
  A one-hour run may yield scores without a single eligible proposal.
  If switching from 0.3.5, review logs before using this revised policy.
  The REM-specific veto applies only when the target is REM.
- After a discontinuity stop feeding the scorer, discard the interrupted
  chunk, realign to a five-second boundary and call
  `scorer.reset(start_sample=absolute_index)` before restarting.
- This API emits candidate records only. No hardware commands are sent.
  The application must handle device timing, freshness, disconnection,
  artifact checks and interlocks independently. Validate logs against
  manual scoring on the intended setup before relying on them.

## Offline annotation

```python
from misleep.staging import stage

def annotate(eeg, emg, fs):
    labels_per_second, support_per_epoch = stage(eeg, emg, fs)
    return labels_per_second, support_per_epoch
```

Press **Ctrl+L** to open the LightGBM dialog with Parietal, EEG and EMG selected and ACC off.
The GUI and `misleep.auto_stage_gbm` with `EEG_channel="P"`, EMG and
no ACC use this function. Offline scoring blends EEG and muscle evidence,
then adjusts the EEG features using a source reference and the observed
response to four physiological cues. Insufficient evidence weakens or
skips a correction. The classifier stays fixed. For separate offline rates pass `emg_fs`.
At least 60 s of usable signal is required. The model sees neighboring
epochs on both sides and uses a learned LightGBM boundary score. Bad epochs
and trailing incomplete windows are left unscored. The confidence trace begins
at the center of the first epoch. Other channel combinations retain the
previous `misleep.auto_stage_gbm` behavior, including its ten-second offset.
Only the causal model may be used for live data. Both frozen models were
trained on adult female Ctrl/EE mice. Validate changes in species, electrode
site, scoring convention and acquisition hardware independently.


## Reading the confidence plot

Recordings up to two hours show 5 s support with amber marks below the
display threshold. Longer recordings show the percentage of valid scores
below the threshold in each time bin. A day has 288 five-minute bins.
Grey marks identify bins containing unavailable scores. The left scale
shows the upper bound in percent. Hover to see the raw score and counts.
Click a low-score bar to jump to its lowest scored epoch. Click the
hypnogram to move to an exact time. Changing this display threshold
does not change classification, raw scores, or online proposals.
