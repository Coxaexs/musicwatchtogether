"""Does one hear that something was done? How far a version lies from the untouched song at each of its places.

    from heard import change; change(version, plain)  -> dB, larger = plainer to hear

Both sounds are cut into 24 bands and twentieths of a second. What counts is how much the loud bands change: an effect on a voice that
drowns in the band changes nothing one could notice. The sides are counted apart (speakers in a room lose most of them)."""
import numpy as np
from scipy import signal

SR = 48_000
EDGES = np.geomspace(60, 14000, 25)


def bands(x):
    """(frames, bands) in dB of a mono sound."""
    f, _, z = signal.stft(x, SR, nperseg=4096, noverlap=4096 - 2400, boundary=None)
    p = np.abs(z) ** 2
    return 10 * np.log10(np.stack([p[(f >= a) & (f < b)].sum(axis=0) for a, b in zip(EDGES, EDGES[1:])], axis=1) + 1e-10)


def change(x, y):
    """x: the version, y: the untouched song, both (n, 2) and lined up. (middle, sides) in dB."""
    n = min(len(x), len(y))
    x, y = x[:n], y[:n]
    out = []
    for a, b in ((x.mean(axis=1), y.mean(axis=1)), (x[:, 0] - x[:, 1], y[:, 0] - y[:, 1])):
        p, q, whole = bands(a), bands(b), bands(y.mean(axis=1))
        top = np.maximum(np.maximum(p, q), whole.max() - 45)                    # nothing below hearing
        p, q = np.maximum(p, whole.max() - 45), np.maximum(q, whole.max() - 45)
        weight = 10 ** ((top - top.max(axis=1, keepdims=True)) / 20)            # loud bands of the moment count most
        out.append(float((np.abs(p - q) * weight).sum() / weight.sum()))
    return out
