"""Conventions for stored sample counts on the whole-second annotation grid."""
from __future__ import annotations

from math import floor


def stored_duration(samples: int, rate: float) -> float:
    """Recover a nominal integer-second end written as int(seconds * rate).

    At a fractional rate that operation can discard part of one sample.
    Only snap if the exact forward conversion gives this same sample count.
    Never use this offline convention to advance a live clock.
    """
    duration = samples / rate
    if rate >= 1 and not float(rate).is_integer():
        later = floor(duration) + 1
        if samples == int(later * rate):
            return float(later)
    return duration
