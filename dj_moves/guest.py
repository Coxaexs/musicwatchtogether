"""Two things learnt from published remixes, done to any songs by themselves.

    <bot>/env/bin/python -B guest.py ready <song> ...                 what each song's voice sings, beat by beat (runs once a song)
    <bot>/env/bin/python -B guest.py search <song> <song> ...         which singer fits over which song, best first
    <bot>/env/bin/python -B guest.py sing <out> <host>:<singer>       another song's voice sings a verse over this song; the chorus goes back to its own singer
    <bot>/env/bin/python -B guest.py break <out> <song>               the chorus's line comes round shorter and shorter with no bass under it, then everything lands

What the remixes had in common: the borrowed voice gets the verse and the song keeps its own chorus, and before the
big landing the line goes on alone while the bass is gone altogether for the last 8 beats and the top climbs."""
import json
import os
import sys

import numpy as np

import alike
import cross
import moments as M
import own

SR, BAND = M.SR, ("guitar", "piano", "other")
SPAN = 32                                                   # how long the guest sings


def voice_notes(yt):
    path = os.path.join(alike.CACHE, "voice-%s.npy" % yt)
    if not os.path.exists(path):
        f = alike.features(yt)
        import booth
        d = booth.deck("A", yt)
        np.save(path, alike.chroma(d.stems[2].astype(np.float32).mean(axis=1) / 32768, f["times"], f["beat"]))
    return np.load(path)


def fits(host, at, notes, src, shift):
    """Do the guest's notes lie in the host's music, two beats at a time? Loud beats count more."""
    a, b = host.f["notes"][at: at + SPAN], np.roll(notes[src: src + SPAN], shift, axis=1)
    k = min(len(a), len(b)) // 2 * 2
    a, b = (z[:k].reshape(-1, 2, 12).mean(axis=1) for z in (a, b))
    w = np.linalg.norm(b, axis=1)
    c = np.array([alike.corr(p, q) for p, q in zip(a, b)])
    return float((w * c).sum() / (w.sum() + 1e-9)), float(np.average(c < -0.1, weights=w + 1e-9))


def beds(m):
    """Bars of a host over which somebody else can sing: 32 beats before one of its own choruses, the band playing, drums there."""
    out = []
    for b, label in m.sections:
        if label != "chorus" or b < SPAN + 32 or b > m.n - 32 or m.drummed(b, b + 16) < 0.8:
            continue
        full = m.music[b - SPAN: b].mean() - np.percentile(m.music, 80)
        if m.drummed(b - SPAN, b) > 0.7 and full > -9:
            out.append((b, 0.03 * full + (0.15 if b > 0.4 * m.n else 0)))
    return out


def phrases(m):
    """32 beats of a singer that begin and end between two lines, chorus or a full verse."""
    out = []
    for s in range(16, m.n - SPAN - 8, 4):
        sung = m.sung(s, s + SPAN)
        if sung < 0.55 or m.sung(s + SPAN - 8, s + SPAN - 1) < 0.2:
            continue
        cut = sum(1 for l in m.lines if l["a"] < s - 1.2 and l["b"] > s + 0.6 or l["a"] < s + SPAN - 0.8 and l["b"] > s + SPAN + 0.8)
        if cut or not m.lines:
            continue
        out.append((s, 0.3 * sung + (0.25 if m.label(s + 4) == "chorus" else 0) + (0.1 if any(b == s for b, _ in m.sections) else 0)))
    return out


def same_song(a, b):
    """Two recordings of one song (its video and its dance video) sing the same lines: nobody is a guest in his own song."""
    x, y = ({l["text"].lower().strip(" .,!?") for l in m.lines if len(l.get("text") or "") > 8} for m in (a, b))
    return len(x & y) >= 0.25 * max(1, min(len(x), len(y)))


def search(names, hosts=None, maps=None, until=1.0):
    """until: a guest has to be gone by this part of the host (the live DJ leaves a song at two thirds)."""
    maps, found = maps or {y: own.Map(y) for y in names}, []
    for h in hosts or names:
        a = maps[h]
        for g in names:
            b = maps[g]
            ratio = b.f["beat"] / a.f["beat"]                 # how much faster the guest has to sing
            if g == h or abs(ratio - 1) > 0.09 or same_song(a, b):
                continue
            notes, best = voice_notes(g), None
            for land, w in beds(a):
                if land > until * a.n:
                    continue
                for s, v in phrases(b):
                    for shift in (0, 1, -1, 2, -2):
                        fit, clash = fits(a, land - SPAN, notes, s, shift)
                        score = fit - 0.8 * clash + 0.5 * (w + v) - 0.04 * abs(shift) - 2.0 * max(0, abs(ratio - 1) - 0.03)
                        if best is None or score > best["score"]:
                            best = {"host": h, "singer": g, "land": land, "from": s, "shift": shift, "score": round(score, 3), "fit": round(fit, 2), "clash": round(clash, 2), "ratio": round(ratio, 3),
                                    "words": " / ".join(l["text"] for l in b.lines if s - 1.2 <= l["a"] < s + SPAN)[:120]}
            if best:
                found.append(best)
    return sorted(found, key=lambda x: -x["score"])


def no_hole(y, plain, beat, a, b, deepest=11.0):
    """Two beats at a time between seconds a and b: never far below what the song usually is, and not faint on the whole."""
    n = int(2 * beat * SR)
    db = lambda x: np.array([20 * np.log10(M.level(x[i: i + n]) + 1e-5) for i in range(0, len(x) - n + 1, n)])
    got = db(y[int(a * SR): int(b * SR)]) - np.median(db(plain))
    return bool(len(got)) and got.min() > -deepest and got.mean() > -7.5


def finished(x, like):
    x = M.edges(x, 0.6, 1.6) * M.LOUD / like
    over = np.abs(x) > 0.8
    x[over] = np.sign(x[over]) * (0.8 + 0.2 * np.tanh((np.abs(x[over]) - 0.8) / 0.2))
    return x


def sing(c, before=16, after=28, late=0.0, higher=0, songs=None, raw=False):
    """(guest sings, untouched, facts). songs: both as the live booth has them. raw: as loud as the host's own file, facts["first"] = its first beat there."""
    ma, mb = own.Map(c["host"]), own.Map(c["singer"])
    L, s = c["land"], c["from"]
    w0, w1 = L - SPAN - before, min(L + after, ma.n - 2)
    a, b = songs or (M.song_of(c["host"], [{"true": True, "window": [w0, w1]}]), M.song_of(c["singer"], [{"true": True, "window": [max(0, s - 4), min(mb.n - 1, s + SPAN + 4)]}]))
    plain, _ = M.play(a, {"window": [w0, w1], "lands": L}, raw=True)
    # Its own singer finishes the sentence first and comes back with the chorus; a word that leads into it is kept.
    quiet = cross.silent_after(a, L - SPAN) if ma.sung(L - SPAN - 3, L - SPAN + 1) > 0 else L - SPAN
    quiet = min(quiet or L - SPAN, L - SPAN + 1.5)
    back = L
    for q in np.arange(L - 0.25, L - 4, -0.25):
        lead = M.level(a.part("vocals", a.time(q - 0.25), a.time(q)))
        if lead < 0.12 * M.level(a.part("vocals", a.time(L), a.time(L + 4))):
            back = q
            break
    x, lands = M.play(a, {"window": [w0, w1], "lands": L, "lanes": {"vocals": [[quiet, 0], [back, 1]]}, "swell": 2, "swell_level": 0.35}, raw=True)
    v, at = cross.onto(a, b, L, s + SPAN, ("vocals",), -SPAN - 1, 1)         # one beat of room for a word that starts early or ends late
    if c["shift"] + higher:
        v = M.shifted(v, c["shift"] + higher)
    own_voice = M.level(a.part("vocals", a.time(L), a.time(min(L + 24, ma.n - 2))))
    loud = lambda y: np.sqrt(np.mean(np.sort((y ** 2).mean(axis=1)[::64])[-len(y) // 64 // 2:]))
    v = v * float(np.clip(loud(a.part("vocals", a.time(L), a.time(min(L + 24, ma.n - 2)))) / (loud(v) + 1e-6), 0.4, 2.5))
    n = len(v)
    beat = a.beat
    v = M.edges(v, 0.02, 0.12)
    wet = M.reverb(v) * 0.18
    t0 = a.time(w0)
    canvas = M.Canvas(len(x) / SR)
    canvas.put(x, 0.0), canvas.put(v, at - t0 + late * beat), canvas.put(wet, at - t0 + late * beat)      # late, higher: faults put in to test a listener with
    y = canvas.x[: len(x)]
    like = M.level(plain)
    marks = [[round(a.time(L - SPAN) - t0, 1), round(a.time(L) - a.time(L - SPAN), 1)]]
    if raw:
        return y, plain, {"first": w0, "lands": lands}
    return finished(y, like), finished(plain, like), {"marks": marks, "lands": round(lands, 2), "seconds": round(len(y) / SR, 1), "beat": beat, "own_voice": round(float(own_voice), 3)}


def riser(seconds, beat):
    """Air that climbs: noise through a filter that opens."""
    n = int(seconds * SR)
    noise = np.random.default_rng(5).normal(0, 1, (n, 2)).astype(np.float32)
    out, size = np.zeros((n, 2), np.float32), 4096
    from scipy import signal
    for k, i in enumerate(range(0, n, size)):
        f = i / n
        lo = 500 * (14 ** f)
        sos = signal.butter(2, [lo, min(20000, lo * 2.2)], "bandpass", fs=SR, output="sos")
        j0, j1 = max(0, i - size), min(n, i + size)
        piece = signal.sosfilt(sos, noise[j0:j1], axis=0)
        w = np.hanning(2 * size)[size - (i - j0): size - (i - j0) + len(piece)][:, None]
        out[j0:j1] += piece.astype(np.float32) * w.astype(np.float32)
    return out / (M.level(out[-SR:]) + 1e-6) * (np.linspace(0, 1, n, dtype=np.float32)[:, None] ** 2)


def line_of(m, L):
    """The line the chorus begins with: (first beat, last beat, its text), at most 8 beats."""
    for l in m.lines:
        if L - 2 <= l["a"] < L + 4:
            words = [w for w in l["words"] if w[1] is not None]
            until = l["b"]
            if until - l["a"] > 8.2:                          # only its first words
                keep = [w for w in words if m.beat_of(w[1]) - l["a"] <= 8.0]
                if len(keep) < 2:
                    continue
                until, text = m.beat_of(keep[-1][1]), " ".join(w[2] for w in keep)
            else:
                text = l["text"]
            said = [w for w in words if m.beat_of(w[1]) <= until + 0.1]
            while len(said) > 2 and said[-1][2].lower().strip(" ,.!?'()") in own.EMPTY | {"mm", "yeah", "huh"}:       # not "... somebody who": the last word has to mean something
                said.pop()
            if len(said) < len(words):
                until, text, words = m.beat_of(said[-1][1]), " ".join(w[2] for w in said), said
            if until - l["a"] >= 2:
                return l["a"], until, text, [(m.beat_of(w[0]), m.beat_of(w[1]), w[2]) for w in words if m.beat_of(w[1]) <= until + 0.1]
    return None


def break_(yt, before=20, after=28, land=None, repeat=True, song=None, beat=None, raw=False, late=(0.45, 1.0)):
    """(the big break, untouched, facts): 32 beats put in before the last full chorus."""
    m = own.Map(yt)
    lands = [b for b, l in m.sections if l == "chorus" and late[0] * m.n < b < min(m.n - 32, late[1] * m.n) and m.drummed(b, b + 16) > 0.8 and line_of(m, b)]
    if land is None:
        if not lands:
            return None
        land = max(lands, key=lambda b: m.music[b: b + 16].mean() + 0.02 * b / m.n)
    L = land
    first, last, text, words = line_of(m, L)
    w0, w1 = L - before, min(L + after, m.n - 2)
    song = song or M.song_of(yt, [{"true": True, "window": [w0, w1]}])
    beat = beat or song.beat
    plain, _ = M.play(song, {"window": [w0, w1], "lands": L}, raw=True)
    lead = L - first if first < L else 0.0                     # beats by which the line begins early
    end = cross.silent_after(song, L) if m.sung(L - 4, L + 1) > 0 and lead == 0 else None
    x, _ = M.play(song, {"window": [w0, L], "lands": L, "lanes": {"vocals": [[L - lead - 0.15, 0]]} if lead else {}}, raw=True)
    room = 32
    canvas = M.Canvas(len(x) / SR + room * beat + song.time(w1) - song.time(L))
    canvas.put(M.edges(x, 0.0005, M.EDGE), 0.0)
    start = len(x) / SR                                         # the first beat of what is put in
    if end and end > L:                                         # a word is never cut: it dies away over the first beats
        canvas.put(M.edges(song.part("vocals", song.time(L) - M.EARLY - M.EDGE, song.time(min(end, L + 2)) + 0.05), M.EDGE, 0.08), start - M.EARLY - M.EDGE)
    voice = lambda a, b, tail=0.05: M.edges(song.part("vocals", song.time(a) - 0.015, song.time(b) + tail), 0.008, min(0.05, tail + 0.01))
    # The music of the chorus's first 8 beats, held back: no drums, no bass, opening as it goes.
    whole = M.level(song.part("all", song.time(L), song.time(L + 8)))
    chords = sum(song.part(p, song.time(L), song.time(L + 8)) for p in BAND)
    for k in range(3):
        piece = M.edges(chords, 0.01, 0.02)
        piece = M.under(piece, *((500, 1400), (1400, 4000), (4000, 12000))[k])
        # Quieter than the chorus to come, yet never a hole: about 8, 6 and 6 dB below it.
        canvas.put(piece * float(np.clip((0.45, 0.55, 0.52)[k] * whole / (M.level(piece) + 1e-6), 0.5, 6)), start + k * 8 * beat)
    wet = M.Canvas(canvas.x.shape[0] / SR + 2)
    def say(a, b, at, gain=1.0, tail=0.05):
        v = voice(a, b, tail)
        t = start + at * beat - 0.015
        canvas.put(v, t, gain), wet.put(v, t, gain)
    offset = first - L                                          # where in the bar the line begins
    say(first, last, 0 + max(0, offset) if offset >= 0 else 8 + offset, tail=0.1)
    if offset >= 0:
        say(first, last, 8 + offset, tail=0.1)
        third = 16 + offset
    else:
        third = 16 + offset
    # Its beginning twice, then its last word quicker and quicker.
    half = next((w[1] for w in reversed(words) if w[1] - first <= 4.05), min(last, first + 3.8))
    say(first, half, third), say(first, half, third + 4)
    word = words[-1] if words[-1][1] - words[-1][0] >= 0.35 else words[max(0, len(words) - 2)]
    size = word[1] - word[0]
    before_it = next((w for w in reversed(words) if w[1] <= word[0] + 0.05), None)
    pair = (before_it[0], word[1]) if len(word[2].strip(",.!?'")) <= 3 and before_it and word[1] - before_it[0] <= 2.6 else word[:2]      # "benim ol", not "ol"
    for at, step in [(24, 2), (26, 2), (28, 1), (29, 1), (30, .5), (30.5, .5)]:
        w = pair if step == 2 else word
        say(w[0], w[0] + min(w[1] - w[0], step * 0.95), at, 0.95, 0.01)
    hit = M.snare(song, L)
    for k, at in enumerate([16, 18, 20, 22, 24, 25, 26, 27, 28, 28.5, 29, 29.5, 30, 30.25, 30.5, 30.75]):
        canvas.put(hit, start + at * beat - 0.004, 0.18 + 0.5 * k / 16)
    drums = M.cut_low(song.part("drums", song.time(L), song.time(L + 8)), 2500)
    canvas.put(M.edges(drums, 0.4, 0.01) * 0.7, start + 8 * beat), canvas.put(M.edges(drums, 0.004, 0.01), start + 16 * beat)
    full = M.level(song.part("all", song.time(L), song.time(L + 8)))
    up = riser(15.0 * beat, beat)
    canvas.put(M.edges(up, 0.05, 0.01), start + 16 * beat, 0.22 * full)
    r = M.reverb(wet.x[: int((start + 31 * beat) * SR)]) * 0.28
    lands = start + room * beat
    away = M.ramp([(lands - 0.02, 1.0), (lands + 0.3 * beat, 0.0)], np.arange(len(r)) / SR)
    canvas.put(r * away[:, None], 0.0)
    early = M.EARLY + M.EDGE
    new = song.part("all", song.time(L) - early, song.time(w1))
    # The song goes on as it is, its line sung once more on the landing. Without it (repeat=False: the band lands alone, the last word rings on, the voice comes
    # back with the next line) lost when both were heard side by side.
    after_it = [w[0] for l in m.lines for w in l["words"] if w[0] is not None and m.beat_of(w[0]) > last - 0.05]
    again = m.beat_of(min(after_it)) if after_it else last + 1
    if not repeat:
        sung = song.part("vocals", song.time(L) - early, song.time(w1))
        at = np.arange(len(sung)) / SR + song.time(L) - early
        back = song.time(max(last, min(again - 0.12, last + 4)))
        mute = np.clip((back + 0.02 - at) / 0.04, 0, 1)[:, None].astype(np.float32)
        new = (new - sung * mute) * (1 + 0.2 * mute)                # the band alone, a little fuller, so that the landing keeps its weight
        ring = M.echo(M.edges(voice(word[0], word[1], 0.02), 0.01, 0.06), 0.75 * beat, back=0.5, times=4)
        ring = ring[: int((last - L if last > L + 1 else 4) * beat * SR)]
        canvas.put(M.edges(ring, 0.005, 0.3), lands, 0.45)
    new[: int(M.EDGE * SR)] *= np.linspace(0, 1, int(M.EDGE * SR), dtype=np.float32)[:, None]
    canvas.put(new, lands - early)
    if lead and repeat:                                        # the word that leads into the chorus
        canvas.put(voice(first, L, 0.0), lands - lead * beat - 0.015)
    hitback = M.reverb(M.edges(song.part("all", song.time(L) - 0.004, song.time(L) + 0.35), 0.002, 0.1))[: int(2 * beat * SR)][::-1]
    hitback = hitback * np.linspace(0, 1, len(hitback), dtype=np.float32)[:, None] ** 1.5
    canvas.put(M.edges(hitback, 0.05, 0.004), lands - len(hitback) / SR - 0.004, 0.4 * full / (M.level(hitback[-SR // 4:]) + 1e-6))
    y = canvas.x[: int((lands + song.time(w1) - song.time(L)) * SR)]
    like = M.level(plain)
    if raw:
        return y, plain, {"first": w0, "start": start, "lands": lands, "land": L, "lead": lead, "over": max(L + 4, last, again), "line": text, "word": word[2]}
    return finished(y, like), finished(plain, like), {"marks": [[round(start, 1), round(room * beat, 1)]], "lands": round(lands, 2), "seconds": round(len(y) / SR, 1), "beat": beat, "line": text, "word": word[2], "land": L, "voice_end": end, "again": round(again, 2), "last": round(last, 2)}


def main():
    how, rest = sys.argv[1], sys.argv[2:]
    if how == "ready":
        for y in rest:
            voice_notes(y)
            m = own.Map(y)
            print(y, "%.1f bpm" % (60 / m.f["beat"]), "mood %.2f" % own.mood(y), len(beds(m)), "beds", len(phrases(m)), "phrases", flush=True)
    elif how == "search":
        found = search(rest)
        json.dump(found, open(os.path.expanduser("~/.cache/dj-remixes/pairs.json"), "w"), ensure_ascii=False, indent=1)
        for c in found[:40]:
            print(c)
    else:
        out = rest[0]
        os.makedirs(out, exist_ok=True)
        for what in rest[1:]:
            if how == "sing":
                h, g = what.split(":")
                c = next(c for c in json.load(open(os.path.expanduser("~/.cache/dj-remixes/pairs.json"))) if c["host"] == h and c["singer"] == g)
                x, plain, facts = sing(c)
                facts["choice"] = c
                name = os.path.join(out, "%s__%s-" % (h, g))
            else:
                x, plain, facts = break_(what)
                name = os.path.join(out, "%s-break-" % what)
            M.save(x, name + how), M.save(plain, name + "plain")
            json.dump(facts, open(name + "facts.json", "w"), ensure_ascii=False)
            print(name, facts, flush=True)


if __name__ == "__main__":
    main()
