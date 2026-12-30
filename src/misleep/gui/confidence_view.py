"""Display-only summaries for the LightGBM hypnogram."""
import numpy as np
from matplotlib.ticker import FuncFormatter, MultipleLocator


def bin_size(n):
    return next((k for k in (12, 24, 36, 60, 120, 180, 360, 720)
                     if n <= k*400), max(1, int(np.ceil(n/400))))


def plot_confidence(ax, values, offset, duration, threshold, theme):
    """Show individual scores up to two hours, then low-score density.

    Long recordings use equal elapsed-time bins. Each amber bar measures
    low-support time as a fraction of valid scores. Grey marks missing
    scores. Short recordings show a direct line and low-score dots.
    """
    ax.clear()
    # Leave space for both the unit label and the final time tick on a laptop.
    width = max(ax.figure.get_figwidth()*ax.figure.dpi, 300)
    ax.figure.subplots_adjust(left=max(.06, 64/width), right=1-max(.02, 20/width))
    scores = np.asarray(values, dtype=float)
    valid = np.isfinite(scores)
    low = valid & (scores < threshold)
    amber = "#D58523"
    grey = "#97A1AC"
    n = len(scores)
    ceiling = 1.
    minutes = duration <= 7200
    if minutes:
        xs = offset + 5*np.arange(n) + 2.5
        ax.plot(xs, scores, color=theme["accent"], lw=.8, zorder=2)
        ax.axhline(threshold, color=amber, lw=.65, alpha=.6, ls="--")
        ax.scatter(xs[low], scores[low], s=6, color=amber, zorder=3, linewidths=0)
        if (~valid).any():
            ax.scatter(xs[~valid], np.full((~valid).sum(), .45), marker="|",
                       s=12, color=grey)
        label = "Score"
        ax.xaxis.set_major_locator(MultipleLocator(next(k for k in (15,30,60,120,300,600,900) if duration <= k*8)))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v/60:g}m"))
    else:
        # 5 min for a day. Fewer than 400 bars for very long records.
        size = bin_size(n)
        starts = np.arange(0, n, size)
        width = np.minimum(size, n-starts)
        count = np.add.reduceat(valid.astype(int), starts)
        failures = np.add.reduceat(low.astype(int), starts)
        bins = offset + starts*5
        fraction = failures / np.maximum(1, count)
        missing = 1.-count/width
        ceiling = next(s for s in (.25, .5, .75, 1.) if fraction.max() <= s)
        ax.axhspan(0, 1, color=theme["accent"], alpha=.045)
        ax.bar(bins, fraction, width=width*5, align="edge", color=amber,
               linewidth=0, zorder=2)
        # A single low epoch can otherwise be subpixel on a day view.
        if low.any():
            ax.scatter((bins+width*2.5)[failures>0], fraction[failures>0],
                       color=amber, marker="_", linewidths=1.3, s=4, zorder=3)
        if missing.any():
            ax.scatter((bins+width*2.5)[missing>0], np.full((missing>0).sum(), ceiling),
                       color=grey, marker="_", linewidths=2, s=6, zorder=4)
        label = f"Low %\n{size*5/60:g} min"
        ax.xaxis.set_major_locator(MultipleLocator(3600*next((k for k in (.5,1,2,3,4,6,12,24) if duration <= k*28800), np.ceil(duration/28800))))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v/3600:g}h"))
    ax.set_ylim(0, ceiling*1.06)
    ax.set_xlim(0, duration)
    ax.set_yticks([0., ceiling])
    ax.set_yticklabels(["0", "1"] if minutes else ["0", f"{ceiling*100:.0f}"])
    ax.tick_params(axis="y", labelsize=7, length=0, pad=2)
    ax.set_ylabel(label, rotation=0, ha="right", va="center", fontsize=7, labelpad=4)
    ax.tick_params(axis="x", labelsize=8, length=2, pad=2)
    ax.grid(axis="x", alpha=.14)
    for side in ("top", "left", "right"):
        ax.spines[side].set_visible(False)
