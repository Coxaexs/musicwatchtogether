"""The voice stays, what is under it changes.

    <bot>/env/bin/python -B bed.py search <song> ...                  whose music fits under whose voice, best first (guest.py ready first)
    <bot>/env/bin/python -B bed.py make <out> <kind>:<host>:<other>   kind bed = drums, bass and melody of the other song; melody = its bass and melody over
                                                                     the host's own drums; theme = the host's own opening melody under a later verse;
                                                                     both = bass and melody of the other song and BOTH drummers

The host's voice is never touched. The other music comes in on a downbeat and the host's own lands again 32 beats later."""
import json
import os
import sys

import numpy as np
from scipy import signal

import alike
import cross
import guest as G
import moments as M
import own

SR, SPAN = M.SR, 32
BAND = ("guitar", "piano", "other")
FOUND = os.path.expanduser("~/.cache/dj-remixes/beds.json")


def places(m):
    """[(first beat, worth)] of 32 sung beats after which the song's own music may land again."""
    out, starts = [], {b: l for b, l in m.sections}
    for s in range(32, m.n - SPAN - 32, 8):
        e = s + SPAN
        if not (s in starts or e in starts) or m.sung(s, e) < 0.6 or m.drummed(e, e + 12) < 0.7 or m.music[e: e + 12].mean() < np.percentile(m.music, 60) - 4:
            continue
        out.append((s, 0.25 * m.sung(s, e) + 0.12 * (s in starts) + 0.2 * (starts.get(e) == "chorus") + 0.12 * (starts.get(s) == "chorus") + 0.1 * (s > 0.3 * m.n)))
    return out


def grounds(m):
    """[(first beat, worth)] of 32 beats of music strong enough to carry somebody else's voice, begun where a phrase begins."""
    out, starts = [], [b for b, _ in m.sections]
    top = np.percentile(m.music, 85)
    for s in sorted({b + k for b, e in zip(starts, starts[1:] + [m.n]) for k in range(0, max(1, e - b - SPAN + 1), 16)}):
        if s < 0 or s + SPAN > m.n - 2 or m.drummed(s, s + SPAN) < 0.95:
            continue
        x = m.music[s: s + SPAN]
        # A drummer who drops out or a band that swells in the middle would sound like a fault under another singer.
        if x.mean() < top - 6 or x.std() > 3.5 or m.loud[s: s + SPAN, 1].mean() < np.percentile(m.loud[:, 1], 90) - 10:
            continue
        out.append((s, 0.05 * (x.mean() - top) + (0.1 if m.label(s) in ("chorus", "inst", "intro") else 0)))
    return out


def under(a_notes, b_notes, s, j, shift):
    """(how well the voice lies in the music, share of the time it rubs), two beats at a time, loud beats counting more. The music is what is moved."""
    a, b = a_notes[s: s + SPAN], np.roll(b_notes[j: j + SPAN], shift, axis=1)
    k = min(len(a), len(b)) // 2 * 2
    a, b = (z[:k].reshape(-1, 2, 12).mean(axis=1) for z in (a, b))
    w = np.linalg.norm(a, axis=1) + 1e-9
    c = np.array([alike.corr(p, q) for p, q in zip(a, b)])
    return float((w * c).sum() / w.sum()), float(np.average(c < -0.1, weights=w))


def search(names, hosts=None, maps=None, until=1.0):
    """until: how far into the host it may last."""
    maps, found = maps or {y: own.Map(y) for y in names}, []
    ground = {y: grounds(m) for y, m in maps.items()}
    for h in hosts or names:
        a = maps[h]
        voice, spots = G.voice_notes(h), [p for p in places(a) if p[0] + SPAN <= until * a.n]
        for g in names:
            b = maps[g]
            ratio = b.f["beat"] / a.f["beat"]
            if g == h or abs(ratio - 1) > 0.09 or not a.lines or G.same_song(a, b):
                continue
            best = None
            for s, w in spots:
                at_home, _ = under(voice, a.f["notes"], s, s, 0)
                for j, v in ground[g]:
                    for shift in (0, 1, -1, 2, -2, 3, -3):
                        fit, clash = under(voice, b.f["notes"], s, j, shift)
                        score = min(fit, at_home + 0.05) - 0.8 * clash + 0.5 * (w + v) - 0.03 * abs(shift) - 2.0 * max(0, abs(ratio - 1) - 0.04)
                        if best is None or score > best["score"]:
                            best = {"host": h, "other": g, "at": s, "from": j, "shift": shift, "score": round(float(score), 3), "fit": round(fit, 2), "home": round(at_home, 2), "clash": round(clash, 2),
                                    "ratio": round(ratio, 3), "into": a.label(s + SPAN + 1), "words": " / ".join(l["text"] for l in a.lines if s - 1.2 <= l["a"] < s + SPAN)[:110]}
            if best:
                found.append(best)
    return sorted(found, key=lambda x: -x["score"])


def theme(yt):
    """The opening melody, before anybody sings, under a later verse: the same shape of answer as search, or None."""
    m, voice = own.Map(yt), G.voice_notes(yt)
    first = next((k for k in range(0, m.n - 8, 4) if m.sung(k, k + 8) > 0.4), 0)
    band = 10 * np.log10((10 ** (m.loud[:, 3:6] / 10)).sum(axis=1))
    best = None
    for j in range(0, min(first, 96) - 7, 4):
        if band[j: j + 8].mean() < np.percentile(band, 70) - 7:
            continue
        turn = np.tile(m.f["notes"][j: j + 8], (4, 1))
        for s, w in places(m):
            if s < first + 48:
                continue
            fit, clash = under(voice, turn, s, 0, 0)
            score = fit - 0.8 * clash + 0.5 * w
            if best is None or score > best["score"]:
                best = {"host": yt, "other": yt, "at": s, "from": j, "shift": 0, "turn": 8, "score": round(float(score), 3), "fit": round(fit, 2), "home": round(under(voice, m.f["notes"], s, s, 0)[0], 2), "clash": round(clash, 2), "ratio": 1.0,
                        "into": m.label(s + SPAN + 1), "words": " / ".join(l["text"] for l in m.lines if s - 1.2 <= l["a"] < s + SPAN)[:110]}
    return best


def steady(yt, a, n=SPAN, song=None):
    """Do the drums of a stretch fall on its beats, clearly and within a hundredth of a second? A band that breathes (one film song:
    20 ms off, hardly a peak) can't carry a voice sung to another drummer."""
    s = song or M.song_of(yt, [{"true": True, "window": [a, a + n]}])
    t0 = s.time(a) - 0.2
    x = signal.sosfiltfilt(signal.butter(2, (1500, 9000), "bandpass", fs=SR, output="sos"), s.part("drums", t0, s.time(a + n) + 0.2).mean(axis=1))
    e = 20 * np.log10(np.sqrt((x[: len(x) // 96 * 96].reshape(-1, 96) ** 2).mean(axis=1)) + 1e-4)
    rise = np.maximum(0, e[4:] - e[:-4]) * (e[4:] > e.max() - 22)
    at, d = np.array([s.time(a + k) for k in range(n)]) - t0, np.arange(-0.1, 0.101, 0.002)
    got = np.convolve([rise[np.clip(np.round((at + q) * 500).astype(int) - 2, 0, len(rise) - 1)].sum() for q in d], np.hanning(7), "same")
    return abs(d[got.argmax()]) <= 0.010 and got.max() > 5 * got.mean()


def kicks(song, s, n=SPAN):
    """Kick drum strokes a beat in n beats from s on."""
    x = signal.sosfiltfilt(signal.butter(4, (40, 120), "bandpass", fs=SR, output="sos"), song.part("drums", song.time(s), song.time(s + n)).mean(axis=1))
    half = song.beat * SR / 2
    e = np.array([np.abs(x[int(i * half): int((i + 1) * half)]).max(initial=0) for i in range(2 * n)])
    return float(2 * (e > 0.35 * np.percentile(e, 95) + 1e-4).mean())


def kind_of(a, b, c):
    """Whose drums? Both where the host's kick is a rare one and the other's fills it up (0.5 a beat against 1.6); the other's alone where
    both are busy (1.3 against 0.9: together they are too much)."""
    return "both" if kicks(a, c["at"]) < 0.6 * kicks(b, c["from"]) else "bed"


def make(kind, c, before=16, after=24, songs=None, raw=False):
    """(changed, untouched, facts). songs: both already open, for the booth."""
    ma, mb = own.Map(c["host"]), own.Map(c["other"])
    s, j = c["at"], c["from"]
    e = s + SPAN
    w0, w1 = s - before, min(e + after, ma.n - 2)
    turn = c.get("turn", SPAN)
    a = songs[0] if songs else M.song_of(c["host"], [{"true": True, "window": [w0, w1]}])
    b = songs[1] if songs else M.song_of(c["other"], [{"true": True, "window": [max(0, j - 4), min(mb.n - 1, j + turn + 4)]}])
    script = {"window": [w0, w1], "lands": e}
    plain, _ = M.play(a, dict(script), raw=True)
    # Out exactly on the beat, just before its first drum; a hair of overlap keeps it from clicking.
    gone = ("bass", *BAND) + (("drums",) if kind == "bed" else ())
    lane = [[s - 0.03, 1], [s, 0], [e - 0.04, 0], [e - 0.01, 1]]
    x, lands = M.play(a, dict(script, lanes={p: lane for p in gone}, swell=2, swell_level=0.3), raw=True)
    t0, beat = a.time(w0), a.beat
    canvas = M.Canvas(len(x) / SR)
    canvas.put(x, 0.0)
    new = M.Canvas((SPAN + 2) * beat)
    origin = a.time(s)
    drums = M.Canvas((SPAN + 2) * beat)
    for k in range(0, SPAN, turn):                           # a turn of its own opening melody, or 32 beats of the other song in one go
        for parts, to in ((("bass", *BAND) if kind != "theme" else BAND, new), (("drums",), drums)):
            if parts == ("drums",) and kind not in ("bed", "both"):
                continue
            y, at = cross.onto(a, b, s + k, j, parts, 0, turn)
            if c["shift"] and parts != ("drums",):
                y = M.shifted(y, c["shift"])
            if parts == ("drums",) and kind == "both":
                y = 0.5 * M.cut_low(y, 220)                    # the host keeps the kick: two of them would rub; 0.8 was a little too much
            to.put(M.edges(y, 0.006, 0.012), at - origin + 0.0)
    n = int(SPAN * beat * SR)
    if kind == "theme":                                        # its own bass goes on: the opening rarely has one
        new.x[:n] += a.part("bass", origin, origin + n / SR + 1)[:n]
    # As loud as the host's own music in the same place, or as where it lands if it was thin there.
    names = [p for p in gone]
    here = lambda t: M.level(sum(a.part(p, a.time(t), a.time(t + SPAN if t == s else min(t + 16, ma.n - 2))) for p in names))
    want = max(here(s), 0.8 * here(e))
    both = new.x[:n] + drums.x[:n]
    gain = float(np.clip(want / (M.level(both) + 1e-6), 0.3, 3.0)) * (1.12 if kind == "both" else 1)
    # Its bass leaves for the last four beats, so that the landing means something.
    t = np.arange(len(new.x)) / SR
    last = (SPAN - 4) * beat
    thin = M.cut_low(new.x + drums.x, 260)
    w = np.clip((t - last) / 0.03, 0, 1)[:, None].astype(np.float32)
    y = (new.x + drums.x) * (1 - w) + thin * w * 0.9
    end = SPAN * beat
    y *= np.clip((end - 0.01 * beat - t) / 0.012, 0, 1)[:, None].astype(np.float32)
    canvas.put(y, origin - t0, gain)
    full = M.level(a.part("all", a.time(e), a.time(e + 8)))
    up = G.riser(4 * beat, beat)
    canvas.put(M.edges(up, 0.05, 0.01), origin - t0 - 4 * beat, 0.14 * full), canvas.put(M.edges(up, 0.05, 0.01), origin - t0 + (SPAN - 4) * beat, 0.2 * full)
    hit = M.snare(a, e)
    for k, q in enumerate([28, 29, 30, 30.5, 31, 31.25, 31.5, 31.75]):
        canvas.put(hit, origin - t0 + q * beat - 0.004, 0.25 + 0.06 * k)
    z = canvas.x[: len(x)]
    if raw:
        return z, plain, {"first": w0}
    like = M.level(plain)
    return G.finished(z, like), G.finished(plain, like), {"marks": [[round(origin - t0, 1), round(a.time(e) - origin, 1)]], "lands": round(lands, 2), "seconds": round(len(z) / SR, 1), "beat": beat, "gain": round(gain, 2), "choice": c}


def main():
    how, rest = sys.argv[1], sys.argv[2:]
    if how == "search":
        found = search(rest)
        json.dump(found, open(FOUND, "w"), ensure_ascii=False, indent=1)
        for c in found[:45]:
            print(c)
    elif how == "themes":
        for c in sorted(filter(None, map(theme, rest)), key=lambda c: -c["score"]):
            print(c)
    else:
        os.makedirs(rest[0], exist_ok=True)
        for what in rest[1:]:
            kind, h, g = what.split(":")
            c = theme(h) if kind == "theme" else next(c for c in json.load(open(FOUND)) if c["host"] == h and c["other"] == g)
            if kind != "theme" and not (steady(h, c["at"]) and steady(g, c["from"])):
                print(h, g, "left out: a drummer who wanders")
                continue
            x, plain, facts = make(kind, c)
            name = os.path.join(rest[0], "%s__%s-%s-" % (h, g, kind))
            M.save(x, name + kind), M.save(plain, name + "plain")
            json.dump(facts, open(name + "facts.json", "w"), ensure_ascii=False)
            print(name, facts, flush=True)


if __name__ == "__main__":
    main()
