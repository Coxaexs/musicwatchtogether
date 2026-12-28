"""The DJ works out a change from one song to the next by itself: where the old one is left, where the new one lands, and how.

    <bot>/env/bin/python -B cross.py <out folder> <old>:<new> [...]      its best changes of different kinds, sound and reasons

Everything is counted in the beats the songs really have (alike.py). The old song plays as it is up to the change, the new one from its landing on exactly
as recorded and at its own pace; only what sounds of it before that is stretched to the old one's beat. The kinds are the ones that won blind:

    word    the band leaves, the last words are sung to their end, the new song's drums and then its music come in softly under them
    chop    the old music is cut smaller and smaller, and it is the new song that lands           (nobody singing)
    again   the old song's last word comes again, quicker and quicker or side to side, into the new song
    sink    the old music goes under water, the new song comes up bright
    beat    the new drums take over first, then its music, its bass on the landing                 (paces at most 6 % apart)
    strip   the new drums carry the old voice, everything steps back, both land together           (the same)
    long    the new song's music comes in far ahead under the old one, drums and bass change hands half way   (the same, and the notes agree)"""
import json
import os
import subprocess
import sys

import numpy as np

import alike
import moments as M
import own

SR, BAND = M.SR, ("guitar", "piano", "other")
#: (lively, dramatic): what suits the old song's mood.
LIKING = {"word": (0.55, 1.0), "chop": (1.0, 0.2), "again": (1.0, 0.1), "sink": (0.6, 0.8), "beat": (1.05, 0.95), "strip": (0.85, 0.85), "long": (0.75, 0.95)}
LEAST = 0.66            # no song is left before two thirds of it
NAMES = {"word": "son söz bitene kadar söyleniyor, yeni şarkı altından giriyor", "chop": "müzik sıklaşarak doğranıyor, yeni şarkıya düşüyor", "again": "son kelime tekrar ediyor, yeni şarkıya düşüyor",
         "sink": "eski şarkı suya batıyor, yeni şarkı parlak giriyor", "beat": "önce yeni şarkının davulu, sonra müziği geliyor", "strip": "yeni davul eski sesi taşıyor, ikisi birlikte iniyor",
         "long": "yeni müzik uzun uzun alttan geliyor"}


FIRST = lambda m: max(0, int(LEAST * m.n) - 84)         # the first beat of the old song that is ever needed


def level_of(m):
    """How loud a song's loud parts are, in dB: songs are matched by those, not by their average."""
    return float(np.percentile(m.loud[:, 6], 80))


def leaving(m):
    """[(beat, worth, why)]: where the old song may be left."""
    out, chorus = [], [(b, e) for (b, l), (e, _) in zip(m.sections, m.sections[1:] + [(m.n, "")]) if l == "chorus"]
    ends = [b for b in range(int(LEAST * m.n) // 4 * 4 + 4, m.n - 3, 4)]
    for L in ends:
        where, why = L / m.n, []
        cut = [l for l in m.lines if l["a"] < L - 0.5 and l["b"] > L + 1.6]
        if cut:                                                 # a sentence in two
            continue
        if any(b - 1 <= L < b + 9 for b, _ in chorus):          # as a chorus begins
            continue
        worth = 0.0
        if L in m.landings or any(b == L for b, _ in m.sections):
            worth += 0.35
            why.append("section ends")
        if any(e == L for _, e in chorus):
            worth += 0.25
            why.append("after a chorus")
        elif any(b < L < e for b, e in chorus):
            worth -= 0.25
        if m.sung(L - 8, L) > 0.3 and m.sung(L + 1, L + 5) < 0.3:
            worth += 0.3
            why.append("the voice has finished")
        worth += 0.5 * (1 - min(1, abs(where - 0.87) / 0.2))               # leaving too early is the commonest complaint
        worth -= 0.06 * max(0, level_of(m) - 5 - m.loud[L - 16: L, 6].mean())          # it had faded away already
        out.append((L, worth, why))
    return sorted(out, key=lambda x: -x[1])


def arriving(m):
    """[(beat, worth, why, pickup)]: where the new song may land. pickup: beats before it on which its voice begins."""
    out = []
    for J in m.landings + ([0] if m.loud[0:8, 6].mean() > level_of(m) - 6 else []):
        where, why = J / m.n, []
        if where > 0.5 or m.drummed(J, J + 16) < 0.5:
            continue
        worth = 0.3 - 0.7 * max(0, where - 0.12)
        rise = m.step(J) if J >= 4 else 6
        worth += 0.3 * np.clip(rise / 6, -0.5, 1)
        worth -= 0.1 * max(0, level_of(m) - 2 - m.loud[J: J + 16, 6].mean())
        first = next((l["a"] for l in m.lines if l["a"] > J - 3), None)
        pickup = 0.0
        if first is not None and first - J < 5:
            worth += 0.25
            why.append("its voice begins there")
            pickup = max(0.0, J - first)
        if m.label(J) == "chorus":
            worth += 0.1
            why.append("its chorus")
        if any(l["a"] < J - 3 and l["b"] > J + 0.5 for l in m.lines):          # in the middle of its own sentence
            continue
        out.append((J, worth, why, pickup))
    return sorted(out, key=lambda x: -x[1])


def notes_fit(a, b, i, j, span):
    return alike.alike(a.f, i, b.f, j, span)[1] if i >= 0 and j >= 0 and i + span <= a.n and j + span <= b.n else -1.0


def ideas(a, b):
    """Changes worth playing: {"kind", "L", "J", "score", "why"}."""
    lively, fresh = own.mood(a.yt), own.mood(b.yt)
    ratio = b.f["beat"] / a.f["beat"]                             # above 1: the new song is slower
    close = abs(ratio - 1) <= 0.06
    out = []
    for L, w1, y1 in leaving(a)[:24]:
        for J, w2, y2, pickup in arriving(b)[:8]:
            beat, notes = alike.alike(a.f, L - 16, b.f, J) if J + 16 <= b.n else (0, 0)
            base = w1 + w2 + 0.35 * max(-0.3, beat if close else 0) + 0.45 * max(-0.3, notes)
            singing, singing_late = a.sung(L - 8, L - 1), a.sung(L - 4, L + 1)
            band = a.loud[L - 8: L, 6].mean() > level_of(a) - 7
            for kind, (up, down) in LIKING.items():
                score = base + 0.9 * (lively * up + (1 - lively) * down)
                if kind == "word" and singing_late < 0.5 or kind == "chop" and (singing > 0.3 or not band or a.drummed(L - 8, L) < 0.6) or kind == "again" and (lively < 0.5 or singing_late < 0.3):
                    continue
                if kind == "sink" and (not band or lively > 0.6 and fresh < 0.5):
                    continue
                if kind in ("beat", "strip", "long"):
                    size = {"beat": 24, "strip": 32, "long": 48}[kind]
                    if not close or J < size or b.drummed(J - (24 if kind != "strip" else 32), J - 8) < 0.6 or L - size < 0.6 * a.n:
                        continue
                    if kind == "strip" and a.sung(L - 32, L) < 0.4:
                        continue
                    if kind == "strip" and abs(ratio - 1) > 0.04 or kind == "long" and abs(ratio - 1) > 0.03:
                        continue
                    span = {"beat": 16, "strip": 8, "long": 40}[kind]
                    fit = notes_fit(a, b, L - span, J - span, span)
                    if min(fit, notes + 0.05) < (0.35 if kind == "long" else 0.1):
                        continue
                    score += 0.5 * fit + (0.25 if kind == "long" else 0.1)
                out.append({"kind": kind, "L": L, "J": J, "score": round(float(score), 3), "pickup": round(pickup, 2), "ratio": ratio, "alike": [round(beat, 2), round(notes, 2)], "why": y1 + y2})
    return sorted(out, key=lambda x: -x["score"])


def stretched(x, tempo, length):
    """x `tempo` times as fast at the same height, `length` samples long. The filter's own delay is taken out."""
    if abs(tempo - 1) < 0.0008:
        y = x
    else:
        pad = SR // 2
        out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "pipe:0", "-af", "rubberband=tempo=%.6f:pitchq=quality:transients=crisp" % tempo, "-f", "f32le", "pipe:1"],
                             input=np.pad(x, ((pad, pad), (0, 0))).astype("<f4").tobytes(), capture_output=True, check=True, timeout=120).stdout
        y = np.frombuffer(out, "<f4").reshape(-1, 2)[round(pad / tempo):]
    return np.pad(y[:length], ((0, max(0, length - len(y))), (0, 0))).astype(np.float32)


def onto(a, b, L, J, part, i, j):
    """The new song's `part` from i to j beats before its landing, on the old song's beats: (sound, the old song's second it starts at)."""
    steps, k = [i], i
    while k < j:                                                # in one piece as long as the two drummers agree to a hundredth of a second
        size = j - k
        while size > 4:
            t = np.arange(size + 1)
            p, q = np.array([a.time(L + k + u) for u in t]), np.array([b.time(J + k + u) for u in t])
            if np.abs((p - p[0]) / (p[-1] - p[0]) - (q - q[0]) / (q[-1] - q[0])).max() * (p[-1] - p[0]) < 0.010:
                break
            size = max(4, size // 2 // 4 * 4)
        k += min(size, j - k)
        steps.append(k)
    start = a.time(L + i)
    canvas = M.Canvas(a.time(L + j) - start)
    for p, q in zip(steps, steps[1:]):
        t0, t1, s0, s1 = b.time(J + p), b.time(J + q), a.time(L + p), a.time(L + q)
        x = sum(b.part(n, t0 - 0.02, t1 + 0.02) for n in part)
        tempo = (t1 - t0) / (s1 - s0)
        y = stretched(x, tempo, round((s1 - s0 + 0.04 / tempo) * SR))
        canvas.put(M.edges(y, 0.012, 0.012), s0 - 0.02 / tempo - start)
    return canvas.x, start


def silent_after(song, beat, longest=2.6):
    """The beat on which a voice that sounds at `beat` has died away, looked for in the voice itself: written word ends are often early."""
    step = 0.125
    q = np.arange(beat - 6, beat + longest, step)
    e = np.array([20 * np.log10(M.level(song.part("vocals", song.time(p), song.time(p + step))) + 1e-5) for p in q])
    top = np.percentile(e[q < beat], 92)
    quiet = e < top - 17
    for i in np.flatnonzero(q >= beat - 3):
        if quiet[i: i + 3].all() and (e[max(0, i - 24): i] > top - 12).any():
            return float(q[i])
    return None


def put_together(a, b, ma, mb, c, before=10.0, after=15.0, gain=None, raw=False):
    """The sound of a change, None where it cannot be done: (x, facts). raw: its ends are left as they are, for the booth, which gives the `gain` too."""
    L, J, kind, beat = c["L"], c["J"], c["kind"], a.beat
    begins = {"word": 16, "chop": 8, "sink": 16, "again": 4, "beat": 24, "strip": 32, "long": 48}[kind]       # beats before the landing on which something happens
    lead, tail = min(L - FIRST(ma), begins + int(np.ceil(before / beat))), min(int(np.ceil(after / b.beat)), mb.n - 2 - J)
    if gain is None:
        gain = 10 ** (np.clip(level_of(ma) - level_of(mb), -8, 8) / 20)
    end = silent_after(a, L) if ma.sung(L - 4, L + 2) > 0 else L
    if kind == "again":
        end = L
    if end is None:
        return None, "the voice does not stop"
    end = max(end, L)
    script = {"window": [L - lead, L + 6], "lands": L, "lanes": {}, "sends": {}, "swell": 0}
    lanes, layers, added = script["lanes"], [], 0
    out = lambda parts, at, over=0: lanes.update({p: [[at, 0, over] if over else [at, 0]] for p in parts})
    everything = own.MUSIC
    if kind == "word":
        out(("bass",), L - 16), out(BAND, L - 16, 8), out(("drums",), L - 8)
        # The bar of the new song whose notes go best with what is sung last.
        later = max(0, 8 - J + 3) // 4 * 4                      # a song that lands on its very beginning lends a bar from after it
        layers += [(("drums",), -8, -4, 0.7, 300, 1, later), (("drums",), -4, 0, 0.9, 160, 0, later)]
        fit, bar = max((sung_fit(a, mb, L, J + k), J + k) for k in range(-24, 25, 4) if J + k >= 0 and J + k + 4 <= mb.n)
        c["under"] = [bar, round(fit, 2)]
        if fit > 0.2:
            layers.append((("guitar", "piano", "other"), -4, 0, 0.9, 0, 2, bar + 4 - J))
    elif kind == "chop":
        out(everything, L)
        script["gates"] = own.chopped(L)
    elif kind == "sink":
        out(everything, L)
        script["under"] = [[L - 16, L, 9000, 220, "music"]]
    elif kind == "again":
        said = own.word(ma, a, L)
        best = said and max((k for k in ("hook_roll", "hook_sides")), key=lambda k: own.suits(k, said[1], L))
        put_in = said and own.said_again(best, *said[:3], L)
        if not put_in:
            return None, "no whole word there"
        put_in.update(drums_from=L if ma.drummed(L, L + 8) > 0.8 else L - 8, snare_from=L - 32)
        script["inserts"], added, end = [put_in], put_in["beats"], L
        c["word"] = said[3]
        out((*everything, "vocals"), L)
    elif kind == "beat":
        out(("drums",), L - 24), out((*BAND, "bass"), L)
        layers += [(("drums",), -24, 0, 1.0, 0, 0), (BAND, -16, 0, 1.0, 0, 12)]
    elif kind == "strip":
        out(("drums",), L - 32), out((*BAND, "bass"), L)
        layers += [(("drums",), -32, -8, 1.0, 0, 0), (BAND, -8, 0, 0.6, 0, 6)]
    elif kind == "long":
        out(("drums", "bass"), L - 24), out(BAND, L - 24, 16)
        layers += [(BAND, -48, 0, 0.8, 0, 16), (("drums", "bass"), -24, 0, 1.0, 0, 0)]
    if kind != "again":
        lanes["vocals"] = [[end, 0]]
        if ma.sung(L - 4, L + 1) > 0:                             # the last word rings on
            script["sends"]["echo"] = [[max(L - 6, end - 1.5), 0.45], [end, 0]]
    if kind in ("chop", "sink", "again"):
        script["tails"] = [[L, 2, 0.35]] if kind != "again" else []
    x, lands = M.play(a, script, raw=True)
    if kind == "again":                                         # nothing of the old song after the last beat put in
        lands = a.time(L) - a.time(script["window"][0]) + added * beat
    t0 = a.time(script["window"][0])
    total = lands + (b.time(J + tail) - b.time(J))
    canvas = M.Canvas(total)
    canvas.put(x, 0.0)
    for parts, i, j, g, low, over, *other in layers:
        y, at = onto(a, b, L, J + (other[0] if other else 0), parts, i, j)
        if low:
            y = M.cut_low(y, low)
        n = round((a.time(L + j) - at) * SR)
        y = M.edges(y[:n], 0.006 + over * beat, 0.010)
        canvas.put(y, at - t0 - M.EARLY, g * gain)
    early = M.EARLY + M.EDGE
    new = b.part("all", b.time(J) - early, b.time(J + tail))
    new[: int(M.EDGE * SR)] *= np.linspace(0, 1, int(M.EDGE * SR), dtype=np.float32)[:, None]
    canvas.put(new, lands - early, gain)
    if 0.2 < c["pickup"] <= 3 and end <= L and kind not in ("again",) and ma.sung(int(L - c["pickup"] - 1), L) < 0.4:           # its first word begins before the beat
        v = b.part("vocals", b.time(J - c["pickup"]) - 0.05, b.time(J))
        canvas.put(M.edges(v, 0.03, 0.01), lands - M.EARLY - len(v) / SR, gain)
        c["came_early"] = True
    # A breath in before the landing: the new song's first hit backwards through the hall.
    if kind in ("chop", "sink", "word", "again"):
        hit = b.part("all", b.time(J) - 0.004, b.time(J) + 0.35)
        wet = M.reverb(M.edges(hit, 0.002, 0.1))[: int(2 * beat * SR)][::-1]
        wet = wet * np.linspace(0, 1, len(wet), dtype=np.float32)[:, None] ** 1.5
        canvas.put(M.edges(wet, 0.05, 0.004), lands - len(wet) / SR - 0.004, 0.45 * gain * M.level(b.part("all", b.time(J), b.time(J + 8))) / (M.level(wet[-SR // 4:]) + 1e-6))
    x = canvas.x[: int(total * SR)]
    where = {"from": round(t0 * SR), "at": round((lands - early) * SR), "new": round((b.time(J) - early) * SR), "gain": float(gain)}        # sample `at` of x is sample `new` of the new song
    return x if raw else M.edges(x, 0.6, 1.6), {**where, "lands": lands, "starts": lands - (added + begins) * beat, "beat": beat, "new_beat": b.beat, "voice_end": round(end - L, 2)}


def sung_fit(a, mb, L, bar):
    """Do the notes of the new song's bar go with what the old voice sings before L?"""
    if not hasattr(a, "last_notes") or a.last_notes[0] != L:
        v = a.part("vocals", a.time(L - 4), a.time(L)).mean(axis=1)
        a.last_notes = (L, alike.chroma(v, np.array([0.0]), a.time(L) - a.time(L - 4))[0])
    return alike.corr(a.last_notes[1], mb.f["notes"][bar: bar + 4].mean(axis=0))


def judged(x, facts, kind=""):
    """What is wrong with the sound of it: (points off, what)."""
    step = facts["beat"] / 2
    lv = lambda t0, t1: 20 * np.log10(M.level(x[max(0, int(t0 * SR)): int(t1 * SR)]) + 1e-5)
    lands, off, said = facts["lands"], 0.0, []
    before = lv(1.0, max(2.0, facts["starts"]))
    line = np.array([lv(t, t + step) for t in np.arange(facts["starts"], lands + 4 * step, step)])
    deep = before - line
    run = best = 0
    for d in deep:
        run = run + 1 if d > 14 else 0
        best = max(best, run)
    if best > 1:
        off += 0.25 * best
        said.append("nearly silent for %.1f beats" % (best / 2))
    run = best = 0                                              # the beat falls away and nothing happens
    for d in deep:
        run = run + 1 if d > 9.5 else 0
        best = max(best, run)
    if best > 2:
        off += 0.12 * (best - 2)
        said.append("%.1f beats much quieter" % (best / 2))
    # A sound that sinks for sixteen beats is heard as a mistake. Counted in dB times beats. The last words and
    # the water are quiet on purpose.
    sag = float(np.maximum(0, deep[: int((lands - facts["starts"]) / step)] - 2).sum()) / 2
    if sag > 12 and kind not in ("word", "sink", "again"):
        off += 0.02 * (sag - 12)
        said.append("sinks (%.0f)" % sag)
    after = lv(lands, lands + 8 * facts["new_beat"])
    if after < before - 3:
        off += 0.2 * (before - after - 3)
        said.append("lands %.1f dB weaker" % (before - after))
    return round(off, 2), said, {"before": round(float(before), 1), "after": round(float(after), 1), "deepest": round(float(deep.max()), 1), "sag": round(sag)}


def finalists(a, b, count=4, say=print, songs=None, gain=None, raw=False, more=None):
    """Played and judged: the best of each kind, best first. more: change -> what else speaks for it."""
    ma, mb = own.Map(a), own.Map(b)
    found = ideas(ma, mb)
    if more:
        found = sorted((dict(c, score=round(c["score"] + more(c), 3)) for c in found), key=lambda c: -c["score"])
    say("%s (%.1f bpm, mood %.2f) -> %s (%.1f, %.2f): %d ideas" % (a, 60 / ma.f["beat"], own.mood(a), b, 60 / mb.f["beat"], own.mood(b), len(found)))
    if not found:
        return []
    before = set(os.listdir(M.CACHE))
    sa, sb = songs or (None, None)
    sa = sa or M.song_of(a, [{"true": True, "window": [FIRST(ma), ma.n - 1]}])
    sb = sb or M.song_of(b, [{"true": True, "window": [0, min(mb.n - 1, int(0.5 * mb.n) + 60)]}])
    for name in set(os.listdir(M.CACHE)) - before:              # a hundred megabytes a song, and nobody needs them twice
        if name.startswith("true-"):
            os.remove(os.path.join(M.CACHE, name))
    good, tries = [], {}
    for c in found:
        of = [d for d in good if d["kind"] == c["kind"]]
        if len(of) >= 2 or tries.get(c["kind"], 0) >= 8 or any(d["L"] == c["L"] for d in of) or (c["kind"], c["L"]) in tries:
            continue
        x, facts = put_together(sa, sb, ma, mb, c, gain=gain, raw=raw)
        if x is None:
            tries[c["kind"]] = tries.get(c["kind"], 0) + 1
            tries[c["kind"], c["L"]] = facts                    # another landing would not help
            continue
        off, said, heard = judged(x, facts, c["kind"])
        c.update(facts=facts, total=round(c["score"] - off, 3), heard=heard, sound=x)
        say("   %-6s leave %4d (%2.0f%%) land %4d (%2.0f%%)  score %.2f - %.2f  alike %s  %s %s %s %s" % (c["kind"], c["L"], 100 * c["L"] / ma.n, c["J"], 100 * c["J"] / mb.n, c["score"], off, c["alike"], heard, said, c.get("word", ""), c["why"]))
        good.append(c)
    say("   left out:", {" ".join(map(str, k)): v for k, v in tries.items() if isinstance(k, tuple)})
    good.sort(key=lambda c: -c["total"])
    out = []
    for c in good:
        if all(c["kind"] != d["kind"] for d in out):
            out.append(c)
    return out[:count]


def main():
    out = os.path.abspath(sys.argv[1])
    os.makedirs(out, exist_ok=True)
    for pair in sys.argv[2:]:
        a, b = pair.split(":")
        for c in finalists(a, b, say=lambda *t: print(*t, flush=True)):
            x = c.pop("sound")
            x = x * M.LOUD / M.level(x)
            over = np.abs(x) > 0.8
            x[over] = np.sign(x[over]) * (0.8 + 0.2 * np.tanh((np.abs(x[over]) - 0.8) / 0.2))
            name = os.path.join(out, "%s__%s-%s" % (a, b, c["kind"]))
            M.save(x, name)
            with open(name + ".json", "w") as f:
                json.dump(dict(c, old=a, new=b, seconds=round(len(x) / SR, 1)), f)
            print("  =>", c["kind"], c["total"], "%.1f s, lands at %.1f" % (len(x) / SR, c["facts"]["lands"]), flush=True)


if __name__ == "__main__":
    main()
