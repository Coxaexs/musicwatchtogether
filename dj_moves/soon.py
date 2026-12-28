"""The next song announces itself: near the end of the song that plays, its singer leaves the band alone, and there the best-known line of the NEXT song is
heard, on this song's beat and in its key. Then the change comes as always (cross.py), and people know why. (The same trick as ahead.py, before the song.)

    <bot>/env/bin/python -B soon.py search <song> ...         every pair of these; writes ~/.cache/dj-remixes/soon.json
    <bot>/env/bin/python -B soon.py make <out> <old>:<new>    the change with the line and the very same change without it"""
import json
import os
import sys

import numpy as np

import alike
import cross
import guest as G
import moments as M
import own
import stems

SR = M.SR
WORTH, FIT = 3.5, 0.4             # lifted()'s and the notes' agreement: the ones chosen had 4.9 to 6.5 and 0.51 to 0.57
FOUND = os.path.expanduser("~/.cache/dj-remixes/soon.json")
BEGINS = {"word": 16, "chop": 8, "sink": 16, "again": 4, "beat": 24, "strip": 32, "long": 48}


def lifted(m, voice):
    """[(first beat, end, text, last word, worth)]: lines of its choruses that can be lifted out whole, the best known first. voice: the whole vocal part.
    (ahead.best_line takes only the line a chorus begins with, and that one often runs straight on into the next.)"""
    rate, at = SR // 50, lambda beat: float(np.interp(beat, np.arange(len(m.times)), m.times))
    e = np.sqrt((voice[: len(voice) // rate * rate, 0].astype(np.float32).reshape(-1, rate) ** 2).mean(axis=1))
    db = np.convolve(20 * np.log10(e / 32768 + 1e-5), np.ones(5) / 5, "same")              # a tenth of a second at a time
    said, out = {}, {}
    bare = lambda t: "".join(c for c in (t or "").lower() if c.isalnum() or c == " ").strip()
    for l in m.lines:
        said[bare(l.get("text"))] = said.get(bare(l.get("text")), 0) + 1
    for l in m.lines:
        w = [(m.beat_of(x[0]), m.beat_of(x[1]), x[2]) for x in l.get("words") or () if x[0] is not None and x[1] is not None]
        if len(w) < 2 or m.label(int(l["a"]) + 1) != "chorus" or "(" in l["text"]:
            continue
        a, b = w[0][0], w[-1][1]
        if not 2.5 <= b - a <= 8.2:
            continue
        part = lambda p, q: db[max(0, int(at(p) * 50)): max(1, int(at(q) * 50))]
        top = np.percentile(part(a, b), 90)
        before, after = part(a - 0.8, a + 0.2), part(b - 0.2, b + 1.0)
        if not len(before) or not len(after) or before.min() > top - 14 or after.min() > top - 14:
            continue
        # Exactly where the voice is away: the written words are often a little off.
        i = max(0, int(at(a - 0.8) * 50)) + int(before.argmin())
        k = int(at(b - 0.2) * 50) + int(np.flatnonzero(after <= top - 14)[0])
        inside = part(a + 0.2, b - 0.2)
        first = any(abs(s - a) < 3 for s, name in m.sections if name == "chorus")
        t = bare(l["text"])
        worth = min(said[t], 4) + 1.0 * first + 0.3 * min(len(t.split()), 5) - (1.5 if (inside < top - 30).mean() > 0.35 else 0)
        if t not in out or worth > out[t][4]:
            out[t] = (round(m.beat_of(i / 50 + 0.02), 2), round(m.beat_of(k / 50), 2), l["text"], [round(w[-1][0], 2), round(w[-1][1], 2)], round(worth, 2))
    return sorted(out.values(), key=lambda x: -x[4])


def spots(m, long, L, begins):
    """Beats (of the bar's first beat on) before the change where the line has room: the singer away, the band there, over before the change begins."""
    out = []
    for k in range((L - 96) // 4 * 4, L - begins - int(long), 4):
        s, e = k, k + long
        i, z = int(round(s)), int(np.ceil(e)) + 1
        written = any(q["a"] < e + 0.5 and q["b"] > s - 0.4 for q in m.lines)          # written lines often reach far into the silence after them: the voice itself counts
        if k < 8 or m.sung(i, z) > (0.05 if written else 0.2) or m.sung(i - 1, z + 1) > 0.35 or m.music[int(s): int(e) + 1].mean() < np.percentile(m.music, 80) - 10:
            continue
        out.append(k)
    return out


def search(names, olds=None, lines=None):
    """lines: {song: lifted()}, or they are looked for here (about 2 s a song)."""
    maps, out = {y: own.Map(y) for y in names}, []
    lines = lines or {y: lifted(m, stems.local_audio(["yt:" + y])[1][stems.NAMES.index("vocals")]) for y, m in maps.items()}
    for g, (a0, b0, text, word, worth) in [(g, l) for g in names for l in lines[g][:3]]:
        j, voice = int(np.floor(a0 + 0.25)) // 4 * 4, G.voice_notes(g)
        for h in olds or names:
            a, ratio = maps[h], maps[g].f["beat"] / maps[h].f["beat"]
            if h == g or abs(ratio - 1) > 0.1 or G.same_song(a, maps[g]):
                continue
            best = None
            for c in cross.ideas(a, maps[g])[:60]:
                if c["kind"] in ("long", "strip"):
                    continue
                for k in spots(a, b0 - j, c["L"], BEGINS[c["kind"]]):
                    i, n = int(a0) - j, max(3, int(b0 - a0) + 1)
                    x, y = a.f["notes"][k + i: k + i + n], voice[int(a0): int(a0) + n]
                    p = min(len(x), len(y))
                    for shift in (0, 1, -1, 2, -2):
                        fit = float(np.mean([alike.corr(u, v) for u, v in zip(x[:p], np.roll(y[:p], shift, axis=1))])) - 0.04 * abs(shift)
                        score = 0.4 * c["score"] + fit + 0.08 * worth - 0.004 * (c["L"] - k)
                        if best is None or score > best["score"]:
                            best = {"old": h, "new": g, "at": k, "from": j, "a": round(a0, 2), "b": round(b0, 2), "shift": shift, "score": round(float(score), 3), "fit": round(fit, 2), "ratio": round(ratio, 3), "line": text,
                                    "word": word, "change": c}
            if best:
                out.append(best)
    return sorted(out, key=lambda c: -c["score"])


def lay(canvas, t0, a, b, c):
    """The line itself, put on a sound that begins at the old song's second t0: (second it was cut from, beat of the new song -> seconds after that)."""
    at, j = c["at"], c["from"]
    here = M.level(a.part("all", a.time(at), a.time(at + 8)))
    v, place = cross.onto(a, b, at, j, ("vocals",), int(np.floor(c["a"] - j - 0.3)), int(np.ceil(c["b"] - j + 0.5)))
    pace = lambda q: a.time(at + q - j) - place
    t = np.arange(len(v)) / SR
    v = v * (np.clip((t - pace(c["a"])) / 0.03, 0, 1) * np.clip((pace(c["b"]) - t) / 0.05, 0, 1))[:, None].astype(np.float32)
    if c["shift"]:
        v = M.shifted(v, c["shift"])
    v = M.cut_low(v, 180)
    x = v[int(max(0, pace(c["a"])) * SR): int(pace(c["b"]) * SR)]
    v = v * float(np.clip(0.8 * here / (M.level(x) + 1e-6), 0.25, 3))
    canvas.put(v, place - t0), canvas.put(M.reverb(v), place - t0, 0.35)
    i, k = int(pace(c["word"][0]) * SR), int((pace(c["word"][1]) + 0.05) * SR)
    w = M.edges(v[max(0, i): k], 0.015, 0.05)
    canvas.put(M.echo(M.cut_low(w, 250), a.beat, back=0.55, times=4), place - t0 + max(0, i) / SR, 0.5)
    return place, pace


def nearest(a, g, lines, c, ends):
    """The best line and spot before the change c (cross.ideas) or None. ends: beats before the landing by which it is over."""
    best = None
    for a0, b0, text, word, worth in lines:
        j, voice = int(np.floor(a0 + 0.25)) // 4 * 4, G.voice_notes(g)
        for k in spots(a, b0 - j, c["L"], ends):
            i, n = int(a0) - j, max(3, int(b0 - a0) + 1)
            x, y = a.f["notes"][k + i: k + i + n], voice[int(a0): int(a0) + n]
            p = min(len(x), len(y))
            for shift in (0, 1, -1, 2, -2):
                fit = float(np.mean([alike.corr(u, v) for u, v in zip(x[:p], np.roll(y[:p], shift, axis=1))])) - 0.04 * abs(shift)
                score = fit + 0.08 * worth - 0.004 * (c["L"] - k)
                if best is None or score > best["score"]:
                    best = {"new": g, "at": k, "from": j, "a": round(a0, 2), "b": round(b0, 2), "shift": shift, "score": round(float(score), 3), "fit": round(fit, 2), "line": text, "word": word}
    return best


def spot(ma, mb, lines, c, before):
    """The line and its place before the change c, or None. before: the second by which all of it has to be over, because there the change begins."""
    found = nearest(ma, mb.yt, lines, c, int(np.ceil(c["L"] - ma.beat_of(before - 0.8))))
    return found if found and found["fit"] >= FIT else None


def likely(ma, mb, lines):
    """For cross.finalists: is there room before this change, roughly? Remembered per place."""
    seen = {}

    def ask(c):
        ends = BEGINS[c["kind"]] + int(np.ceil(2.8 / ma.f["beat"]))
        if (c["L"], ends) not in seen:
            found = lines and nearest(ma, mb.yt, lines, c, ends)
            seen[c["L"], ends] = bool(found and found["fit"] >= FIT)
        return seen[c["L"], ends]
    return ask


def known(ma, mb, voice):
    """The new song's lines good enough for it; none where the two paces are too far apart. voice: its whole vocal part."""
    if abs(mb.f["beat"] / ma.f["beat"] - 1) > 0.1 or G.same_song(ma, mb):
        return []
    return [l for l in lifted(mb, voice)[:8] if l[4] >= WORTH]


def over(a, b, found, before):
    """For the booth: (the old song with the line on it, second it begins at, second the line begins, second it ends, line)."""
    t0 = a.time(found["at"] - 1)
    plain = a.part("all", t0, before)
    canvas = M.Canvas(len(plain) / SR)
    place, pace = lay(canvas, t0, a, b, found)
    x = canvas.x[: len(plain)].copy()
    x *= np.clip((len(x) - np.arange(len(x))) / SR / 0.6, 0, 1)[:, None].astype(np.float32)       # its echo is gone before the change begins
    return plain + x, t0, place + pace(found["a"]), place + pace(found["b"]), found["line"]


def make(c):
    ma, mb, ch = own.Map(c["old"]), own.Map(c["new"]), dict(c["change"])
    L, J, at, j = ch["L"], ch["J"], c["at"], c["from"]
    w0 = max(0, at - 12)
    a = M.song_of(c["old"], [{"true": True, "window": [min(w0, cross.FIRST(ma)), ma.n - 1]}])
    b = M.song_of(c["new"], [{"true": True, "window": [0, min(mb.n - 1, max(J + 60, int(c["b"]) + 8))]}])
    plain, facts = cross.put_together(a, b, ma, mb, ch, before=(L - BEGINS[ch["kind"]] - w0) * a.beat, after=13.0, raw=True)
    if plain is None:
        return facts
    off, said, _ = cross.judged(plain, facts, ch["kind"])
    if off > 0.3:
        return "the change itself: %s" % said
    t0 = facts["from"] / SR
    canvas = M.Canvas(len(plain) / SR)
    canvas.put(plain, 0.0)
    place, pace = lay(canvas, t0, a, b, c)
    x, like = canvas.x[: len(plain)], M.level(plain)
    mark = [round(place - t0 + pace(c["a"]), 1), round(pace(c["b"]) - pace(c["a"]), 1)]
    ch.pop("sound", None)
    return G.finished(x, like), G.finished(plain, like), {"marks": [mark], "lands": round(facts["lands"], 2), "seconds": round(len(x) / SR, 1), "beat": a.beat, "kind": ch["kind"], "choice": c}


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
            h, g = what.split(":")
            got = make(next(c for c in json.load(open(FOUND)) if c["old"] == h and c["new"] == g))
            if isinstance(got, str):
                print(what, "left out:", got, flush=True)
                continue
            x, plain, facts = got
            name = os.path.join(rest[0], "%s__%s-soon-" % (h, g))
            M.save(x, name + "soon"), M.save(plain, name + "plain")
            json.dump(facts, open(name + "facts.json", "w"), ensure_ascii=False)
            print(name, {k: v for k, v in facts.items() if k != "choice"}, facts["choice"]["line"], flush=True)
