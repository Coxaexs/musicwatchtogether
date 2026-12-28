"""The wrong chorus, as club DJs do it: everything climbs towards the song's own chorus, and another song's chorus lands instead; 16 beats later the real one does.

    <bot>/env/bin/python -B twist.py search <song> ...        writes ~/.cache/dj-remixes/twists.json
    <bot>/env/bin/python -B twist.py make <out> <host>:<other>

The other song sounds whole, with its own drums and voice, so nothing lies on top of anything. The song gets 16 beats longer."""
import json
import os
import sys

import numpy as np

import alike
import cross
import guest as G
import moments as M
import own

SR, LONG = M.SR, 16
FOUND = os.path.expanduser("~/.cache/dj-remixes/twists.json")
ALL = ("drums", "bass", "vocals", "guitar", "piano", "other")


def landings(m, late=(0.35, 0.92)):
    return [b for b, l in m.sections if l == "chorus" and m.label(b - 4) != "chorus" and late[0] * m.n < b < late[1] * m.n and m.drummed(b, b + 16) > 0.8 and m.drummed(b - 8, b) > 0.4]


def hooks(m):
    """Where the other song's chorus begins at its fullest: a voice at once, and nobody in the middle of a word."""
    out = []
    for b, l in m.sections:
        if l == "chorus" and b + LONG < m.n - 4 and m.drummed(b, b + LONG) > 0.95 and m.sung(b, b + LONG) > 0.6 and m.music[b: b + LONG].mean() > np.percentile(m.music, 70) - 1.5:
            starts = [q["a"] for q in m.lines if b - 0.6 <= q["a"] <= b + 2]
            inside = any(q["a"] < b - 0.6 and q["b"] > b + 0.4 for q in m.lines) or any(q["a"] < b + LONG - 1.0 and q["b"] > b + LONG + 0.6 for q in m.lines)
            if starts and not inside:
                out.append(b)
    return out


def search(names, hosts=None, maps=None, late=(0.35, 0.92)):
    maps, found = maps or {y: own.Map(y) for y in names}, []
    for h in hosts or names:
        a = maps[h]
        for g in names:
            b = maps[g]
            ratio = b.f["beat"] / a.f["beat"]
            if g == h or abs(ratio - 1) > 0.07 or G.same_song(a, b):
                continue
            best = None
            for L in landings(a, late):
                x = a.f["notes"][L - 16: L + 16].mean(axis=0)
                for J in hooks(b):
                    for shift in (0, 1, -1):
                        fit = alike.corr(x, np.roll(b.f["notes"][J: J + LONG].mean(axis=0), shift))
                        score = fit - 0.1 * abs(shift) - 2 * max(0, abs(ratio - 1) - 0.03) + 0.1 * (L > 0.5 * a.n)
                        if best is None or score > best["score"]:
                            best = {"host": h, "other": g, "land": L, "from": J, "shift": shift, "score": round(float(score), 3), "fit": round(fit, 2), "ratio": round(ratio, 3),
                                    "words": " / ".join(l["text"] for l in b.lines if J - 1 <= l["a"] < J + LONG - 1)[:120]}
            if best:
                found.append(best)
    return sorted(found, key=lambda c: -c["score"])


def make(c, before=16, after=20, long=LONG, drums=False, songs=None, beat=None, raw=False):
    """long: beats of the other chorus (8 is enough for most, and always for a slow one). drums: the host's own drums play along (more drive)."""
    LONG = long
    ma, mb = own.Map(c["host"]), own.Map(c["other"])
    L, J = c["land"], c["from"]
    w0, w1 = L - before, min(L + after, ma.n - 2)
    a, b = songs or (M.song_of(c["host"], [{"true": True, "window": [w0, w1]}]), M.song_of(c["other"], [{"true": True, "window": [max(0, J - 6), min(mb.n - 1, J + LONG + 6)]}]))
    beat = beat or a.beat
    plain, _ = M.play(a, {"window": [w0, w1], "lands": L}, raw=True)
    lead = next((L - l["a"] for l in ma.lines if L - 2.2 <= l["a"] < L - 0.1 and l["b"] > L), 0.0)       # a chorus sung ahead of its bar: those words wait for the real landing
    x, _ = M.play(a, {"window": [w0, L], "lands": L, "lanes": {"vocals": [[L - lead - 0.15, 0]]} if lead else {}, "swell": 0}, raw=True)
    start = len(x) / SR
    lands = start + LONG * beat
    canvas = M.Canvas(lands + a.time(w1) - a.time(L))
    canvas.put(M.edges(x, 0.0005, M.EDGE), 0.0)
    y, at = cross.onto(a, b, L, J, ALL, -1, LONG)              # a beat ahead, for a voice that begins before the bar
    if c["shift"]:
        y = M.shifted(y, c["shift"])
    ahead = a.time(L) - at
    if drums:
        mine = a.part("drums", at, at + len(y) / SR + 0.1)[: len(y)]
        y = y + mine * float(np.clip(0.7 * M.level(y) / (M.level(mine) + 1e-6), 0.3, 1.5))
    y = y * float(np.clip(M.level(a.part("all", a.time(L), a.time(L + 8))) / (M.level(y[int(ahead * SR): int((ahead + LONG * beat) * SR)]) + 1e-6), 0.4, 4.0)) * (1.0 if drums else 0.95)         # the real one has to be the bigger
    first = int((ahead - M.EARLY - M.EDGE) * SR)
    y = y[first:]
    t = np.arange(len(y)) / SR - (ahead - first / SR)
    y = y * np.clip((LONG * beat - M.EARLY - t) / M.EDGE, 0, 1)[:, None].astype(np.float32)
    # Its last four beats lose their low end while the host's snare calls the real chorus.
    cut = np.clip((t - (LONG - min(4, LONG // 4)) * beat) / 0.03, 0, 1)[:, None].astype(np.float32)
    y = M.edges(y, M.EDGE, 0.0005) * (1 - cut) + M.cut_low(y, 300) * cut
    canvas.put(y, start - (ahead - first / SR))
    full = M.level(a.part("all", a.time(L), a.time(L + 8)))
    for to in (start, lands):
        up = G.riser(4 * beat, beat)
        canvas.put(M.edges(up, 0.05, 0.01), to - 4 * beat, 0.2 * full)
        hit = M.snare(a, L)
        for k, q in enumerate([4, 3, 2, 1.5, 1, 0.75, 0.5, 0.25]):
            canvas.put(hit, to - q * beat - 0.004, 0.25 + 0.05 * k)
    early = M.EARLY + M.EDGE
    new = a.part("all", a.time(L) - early, a.time(w1))
    new[: int(M.EDGE * SR)] *= np.linspace(0, 1, int(M.EDGE * SR), dtype=np.float32)[:, None]
    canvas.put(new, lands - early)
    if lead:
        v = a.part("vocals", a.time(L - lead) - 0.03, a.time(L))
        canvas.put(M.edges(v, 0.02, 0.004), lands - (a.time(L) - a.time(L - lead)) - 0.03)
    z = canvas.x[: int((lands + a.time(w1) - a.time(L)) * SR)]
    if raw:
        return z, plain, {"first": w0, "start": start, "lands": lands, "land": L, "lead": max(lead, 4.2), "over": L + 1}       # its riser begins four beats before
    like = M.level(plain)
    return G.finished(z, like), G.finished(plain, like), {"marks": [[round(start, 1), round(LONG * beat, 1)]], "lands": round(lands, 2), "seconds": round(len(z) / SR, 1), "beat": beat, "lead": round(lead, 2), "line": c["words"], "choice": c}


if __name__ == "__main__":
    how, rest = sys.argv[1], sys.argv[2:]
    if how == "search":
        found = search(rest)
        json.dump(found, open(FOUND, "w"), ensure_ascii=False, indent=1)
        for c in found[:40]:
            print(c)
    else:
        os.makedirs(rest[0], exist_ok=True)
        for what in rest[1:]:
            h, g, *how = what.split(":")                        # <host>:<other>[:short][:drums]
            c = next(c for c in json.load(open(FOUND)) if c["host"] == h and c["other"] == g)
            x, plain, facts = make(c, long=8 if "short" in how else LONG, drums="drums" in how)
            name = os.path.join(rest[0], "%s__%s%s-twist-" % (h, g, "".join("_" + k for k in how)))
            M.save(x, name + "twist"), M.save(plain, name + "plain")
            json.dump(facts, open(name + "facts.json", "w"), ensure_ascii=False)
            print(name, facts, flush=True)
