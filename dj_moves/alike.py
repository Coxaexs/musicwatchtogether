"""Where two songs are alike.

    <bot>/env/bin/python -B alike.py song <yt> ...          keeps what a song does beat by beat in ~/.cache/dj-moments (runs once a song)
    <bot>/env/bin/python -B alike.py map <yt>               one line per 8 beats: section, how loud each part is, the words
    <bot>/env/bin/python -B alike.py pair <old> <new>       the best meetings of the old song's last third with the new one's first 60 %

Two stretches of 16 beats are alike when their hits fall on the same quarters of a beat (rhythm) and the same notes sound on the
same beats (notes). The voice is left out of both; the booth keeps the key when it changes a tempo, so notes stay where they are."""
import os
import sys

import numpy as np
from scipy import signal

CACHE = os.environ.get("DJ_CACHE") or os.path.expanduser("~/.cache/dj-moments")
SR, HOP, SPAN = 48_000, 480, 16
PARTS = ("drums", "bass", "vocals", "guitar", "piano", "other")


def rises(x, low, high):
    """How much louder a band gets, 100 times a second."""
    sos = signal.butter(2, [low, high], "bandpass", fs=SR, output="sos") if low else signal.butter(2, high, "lowpass", fs=SR, output="sos")
    y = signal.sosfilt(sos, x)
    e = np.sqrt((y[: len(y) // HOP * HOP].reshape(-1, HOP) ** 2).mean(axis=1))
    return np.maximum(0, np.diff(np.log10(e + 10 ** -2.6), prepend=np.log10(e[0] + 10 ** -2.6)))


def chroma(x, times, beat):
    """Twelve notes for each beat."""
    y = signal.resample_poly(x, 1, 4)
    rate, size = SR // 4, 4096
    f, t, z = signal.stft(y, rate, nperseg=size, noverlap=size - 1024, boundary=None)
    keep = (f > 65) & (f < 2000)
    note = np.round(12 * np.log2(f[keep] / 440) + 69).astype(int) % 12
    power = np.zeros((12, len(t)), np.float32)
    np.add.at(power, note, np.sqrt(np.abs(z[keep])))
    found = np.zeros((len(times), 12), np.float32)
    for k, at in enumerate(times):
        i, j = np.searchsorted(t, (at, at + beat))
        if j > i:
            found[k] = power[:, i:j].mean(axis=1)
    return found - found.mean(axis=1, keepdims=True)


def beat_times(yt, deck):
    """Every beat of a song in seconds, from the bar starts the structure model heard, so that a drummer who drifts is followed and a
    tempo the bot has wrong (100 for 151) does no harm; then moved onto the drums. The deck's own grid where there are no bars."""
    import djbrain
    bars = np.array(djbrain.downbeats(["yt:" + yt]))
    n, end = deck.beat_seconds, len(deck.audio) / SR
    if len(bars) < 24:
        first = deck.first_beat - np.floor(deck.first_beat / (4 * n)) * 4 * n
        return np.arange(first, end - n, n)
    bar = float(np.median(np.diff(bars)))
    per = min((2, 4, 8), key=lambda k: abs(np.log(bar / k / n)))
    if abs(np.log(bar / per / n)) > 0.04:                       # another tempo altogether: four to the bar as the model heard it
        per = 4
    count = np.concatenate([[0], np.cumsum(np.maximum(1, np.round(np.diff(bars) / bar)))])       # a bar it left out counts too
    smooth = np.array([np.polyval(np.polyfit(count[k], bars[k], 1), c) for i, c in enumerate(count) for k in [slice(max(0, i - 6), i + 7)]])
    ends = lambda k: np.polyfit(count[k], smooth[k], 1)
    lo, hi = ends(slice(0, 12)), ends(slice(-12, None))
    first = -int(np.floor((lo[1]) / lo[0]))
    at = np.arange(first * per, int(count[-1] * per + (end - smooth[-1]) / (hi[0] / per))) / per
    times = np.where(at < 0, np.polyval(lo, at), np.where(at > count[-1], np.polyval(hi, at), np.interp(at, count, smooth)))
    # The model hears a bar to a hundredth or two; the drums say the rest, 64 beats at a time.
    m = deck.stems[0].astype(np.float32).mean(axis=1) / 32768
    e = 20 * np.log10(np.sqrt((m[: len(m) // 96 * 96].reshape(-1, 96) ** 2).mean(axis=1)) + 1e-3)
    rise = np.maximum(0, e[3:] - e[:-3]) * (e[3:] > e.max() - 30)
    shift = np.zeros(len(times))
    for i in range(0, len(times), 32):
        k = np.round((times[max(0, i - 16): i + 48, None] + np.arange(-0.06, 0.0601, 0.002)) * 500).astype(int) - 2
        got = np.convolve(rise[np.clip(k, 0, len(rise) - 1)].sum(axis=0), np.hanning(7), "same")
        shift[i: i + 32] = (got.argmax() - 30) * 0.002 if got.max() > 1.5 * got.mean() else 0.0
    return times + np.convolve(np.pad(shift, 16, "edge"), np.ones(33) / 33, "valid")


def features(yt):
    path = os.path.join(CACHE, "song-%s.npz" % yt)
    if not os.path.exists(path):
        sys.path.insert(0, os.path.expanduser("~/huddle-ops/lab"))
        import booth
        d = booth.deck("A", yt)
        n = len(d.audio)
        times = beat_times(yt, d)
        times = times[times < n / SR - 1.0]
        beat = float(np.median(np.diff(times)))
        mono = lambda x: x.astype(np.float32).mean(axis=1) / 32768
        drums, bass, voice, whole = mono(d.stems[0]), mono(d.stems[1]), mono(d.stems[2]), mono(d.audio)
        extra = [mono(e) for e in d.extra] if d.extra is not None else [np.zeros(n, np.float32)] * 2
        parts = [drums, bass, voice, *extra, whole - drums - bass - voice - sum(extra)]
        edges = np.clip((np.append(times, times[-1] + beat) * SR).astype(int), 0, n)
        loud = np.column_stack([np.sqrt(np.add.reduceat(p ** 2, edges[:-1])[: len(times)] / np.diff(edges)) for p in parts + [whole]])
        music = whole - drums - voice
        slots = (times[:, None] + np.arange(4) * beat / 4) * SR / HOP
        hits = []
        for x, low, high in ((drums, 0, 140), (drums, 180, 2500), (drums, 5000, 12000), (music, 60, 3000)):
            r = rises(x, low, high)
            i = np.clip(np.round(slots[:, :, None] + np.arange(-3, 5)).astype(int), 0, len(r) - 1)
            hits.append(r[i].max(axis=2))
        np.savez(path + ".part.npz", times=times, beat=beat, deck_bpm=60 / d.beat_seconds, seconds=n / SR, loud=20 * np.log10(loud + 1e-4), hits=np.stack(hits, axis=1).astype(np.float32),
                 notes=chroma(music, times, beat), trim=d.trim)
        os.replace(path + ".part.npz", path)
    with np.load(path) as f:
        return {k: f[k] if f[k].ndim else float(f[k]) for k in f.files}


def corr(a, b):
    a, b = a.ravel() - a.mean(), b.ravel() - b.mean()
    return float(a @ b / (np.sqrt((a @ a) * (b @ b)) + 1e-9))


def rhythm(f, i, span=SPAN):
    """The bar a stretch keeps playing: 16 quarters of a beat, four bands, each band by itself."""
    h = f["hits"][i: i + span]
    bar = h[: len(h) // 4 * 4].reshape(-1, 4, 4, 4).mean(axis=0).transpose(1, 0, 2).reshape(4, 16)
    return bar


def alike(a, i, b, j, span=SPAN):
    """(rhythm, notes) of span beats of song a from beat i against song b from beat j, about -1 to 1 each."""
    x, y = rhythm(a, i, span), rhythm(b, j, span)
    weight = np.sqrt(x.max(axis=1) * y.max(axis=1))
    beat = float(sum(w * corr(p, q) for w, p, q in zip(weight, x, y)) / (weight.sum() + 1e-9))
    m, n = a["notes"][i: i + span], b["notes"][j: j + span]
    k = min(len(m), len(n)) // 2 * 2
    pair = lambda z: z[:k].reshape(-1, 2, 12).mean(axis=1)
    return beat, float(np.mean([corr(p, q) for p, q in zip(pair(m), pair(n))]))


def words_of(yt):
    import stems
    import words
    return (words.load(stems.lookup(["yt:" + yt])) or {}).get("lines") or []


def sections_of(yt):
    import djbrain
    find = getattr(djbrain, "sections", None)
    try:
        return find(["yt:" + yt]) or []
    except Exception:
        return []


def main():
    sys.path.insert(0, os.path.expanduser("~/huddle-ops/lab"))
    what, songs = sys.argv[1], sys.argv[2:]
    if what == "song":
        for yt in songs:
            f = features(yt)
            print(yt, "%.2f bpm (the deck %.2f), %.0f s, first bar %.3f" % (60 / f["beat"], f["deck_bpm"], f["seconds"], f["times"][0]), flush=True)
    elif what == "map":
        import booth  # noqa: F401  (the bot's modules)
        f, lines, marks = features(songs[0]), words_of(songs[0]), sections_of(songs[0])
        at = lambda s: float(np.interp(s, f["times"], np.arange(len(f["times"]))))
        for i in range(0, len(f["loud"]) - 7, 8):
            said = " / ".join("%s (%.1f-%.1f)" % (l["text"], at(l["at"]), at(l["end"])) for l in lines if i <= at(l["at"]) < i + 8)
            name = " ".join(str(m.get("label")) for m in marks if i - 1 <= at(float(m["at"])) < i + 7)
            print("%4d %3d%% %6.1f %-8s" % (i, 100 * f["times"][i] / f["seconds"], f["times"][i], name),
                  " ".join("%4.0f" % v for v in np.median(f["loud"][i: i + 8], axis=0)), said[:150])
    else:
        a, b = features(songs[0]), features(songs[1])
        na, nb = len(a["loud"]), len(b["loud"])
        found = []
        for i in range(int(0.6 * na) // 4 * 4, na - SPAN, 4):
            for j in range(0, int(0.6 * nb), 4):
                if min(a["loud"][i: i + SPAN, 6].mean(), b["loud"][j: j + SPAN, 6].mean()) > -26:
                    r, n = alike(a, i, b, j)
                    found.append((r + n, r, n, i, j))
        ratio = a["beat"] / b["beat"]
        print("tempo %.1f -> %.1f (x%.3f)" % (60 / a["beat"], 60 / b["beat"], ratio), "middle meeting: rhythm %.2f notes %.2f" % tuple(np.median([x[1:3] for x in found], axis=0)))
        seen = []
        for total, r, n, i, j in sorted(found, reverse=True):
            if all(abs(i - p) > 8 or abs(j - q) > 8 for p, q in seen):
                seen.append((i, j))
                print("old beat %4d (%5.1f s, %2.0f%%)  new beat %4d (%5.1f s, %2.0f%%)  rhythm %.2f notes %.2f" % (
                    i, a["times"][i], 100 * i / na, j, b["times"][j], 100 * j / nb, r, n))
            if len(seen) >= 14:
                break


if __name__ == "__main__":
    main()
