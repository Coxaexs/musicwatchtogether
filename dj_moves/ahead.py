"""A line thrown ahead: over the opening, or a long stretch without singing, the song's own best line is heard alone, long before it comes (as
mashup DJs do in published sets).

    <bot>/env/bin/python -B ahead.py search <song> ...        writes ~/.cache/dj-remixes/ahead.json
    <bot>/env/bin/python -B ahead.py make <out> <song>"""
import json
import os
import sys

import numpy as np

import alike
import guest as G
import moments as M
import own

SR = M.SR
FOUND = os.path.expanduser("~/.cache/dj-remixes/ahead.json")


def best_line(m):
    """The line people know: one the chorus begins with, sung more than once, 3 to 8 beats long."""
    said = {}
    for l in m.lines:
        t = (l.get("text") or "").lower().strip(" .,!?")
        said[t] = said.get(t, 0) + 1
    out = []
    for b, l in m.sections:
        if l != "chorus":
            continue
        found = G.line_of(m, b)
        if found and 2.5 <= found[1] - found[0] <= 8.2 and len(found[3]) >= 2:
            full = next((q for q in m.lines if abs(q["a"] - found[0]) < 0.1), {})
            times = said.get((full.get("text") or "").lower().strip(" .,!?"), 1)
            out.append((min(times, 4) + 0.5 * m.sung(int(found[0]), int(found[1]) + 1), found))
    return max(out, key=lambda x: x[0])[1] if out else None


def place(yt, m=None):
    """Where the line goes: over drums or band, nobody singing for 3 beats before and 2 after it, before the song has sung that line itself."""
    m = m or own.Map(yt)
    line = best_line(m)
    if not line:
        return None
    a, b, text, words = line
    first = min(q["a"] for q in m.lines if q["b"] > q["a"] + 1)            # when anybody first sings
    known = min((q["a"] for q in m.lines if (q.get("text") or "")[:12].lower() == text[:12].lower()), default=a)
    voice, long, best = G.voice_notes(yt), b - a, None
    j = int(np.floor(a + 0.25))
    for k in range(j % 4, min(int(known) - 8, int(0.6 * m.n)), 4):             # on the same beat of the bar as in the song
        s, e = k + a - j, k + a - j + long
        if s < 7 or any(q["a"] < e + 1.5 and q["b"] > s - 2 for q in m.lines) or m.sung(int(s) - 1, int(e) + 2) > 0.2 or m.music[int(s): int(e) + 1].mean() < np.percentile(m.music, 90) - 18:
            continue
        n = max(3, int(long) + 1)
        x, y = m.f["notes"][k: k + n], voice[j: j + n]
        fit = float(np.mean([alike.corr(p, q) for p, q in zip(x, y)]))
        score = fit + 0.25 * (e < first) + 0.1 * (k % 8 == j % 8)
        if best is None or score > best["score"]:
            best = {"host": yt, "at": k, "from": j, "a": round(a, 2), "b": round(b, 2), "score": round(score, 3), "fit": round(fit, 2), "line": text, "opening": bool(e < first), "word": [round(words[-1][0], 2), round(words[-1][1], 2)]}
    return best


def lifts(c, song):
    """Is the voice away for a moment before the line and after it, so that it can be lifted out whole?"""
    db = lambda x: 20 * np.log10(M.level(song.part("vocals", song.time(x), song.time(x + 0.25))) + 1e-5)
    a, b = c["a"], c["b"]
    top = max(db(x) for x in np.arange(a, b, 0.25))
    return min(db(x) for x in np.arange(a - 0.75, a + 0.5, 0.25)) < top - 13 and min(db(x) for x in np.arange(b - 0.25, b + 1.25, 0.25)) < top - 13


def make(c, before=16, after=24, song=None, raw=False):
    m = own.Map(c["host"])
    at, j = c["at"], c["from"]
    w0, w1 = max(0, at - before), at + c["b"] - j + after
    song = song or M.song_of(c["host"], [{"true": True, "window": [w0, w1]}, {"true": True, "window": [j - 4, c["b"] + 6]}])
    plain, _ = M.play(song, {"window": [w0, w1], "lands": at}, raw=True)
    t0, beat = song.time(w0), song.beat
    canvas = M.Canvas(len(plain) / SR)
    canvas.put(plain, 0.0)
    v = M.edges(song.part("vocals", song.time(c["a"]) - 0.05, song.time(c["b"]) + 0.12), 0.03, 0.08)
    v = M.cut_low(v, 180)
    here = M.level(song.part("all", song.time(at), song.time(at + 8)))
    voice = M.level(v)
    v = v * float(np.clip(0.85 * here / (voice + 1e-6), 0.25, 3))
    start = song.time(at) + (song.time(c["a"]) - song.time(j)) - 0.05 - t0
    canvas.put(v, start), canvas.put(M.reverb(v), start, 0.35)
    # Its last word goes on by itself, fainter each time.
    a, b = c["word"]
    w = M.edges(song.part("vocals", song.time(a) - 0.02, song.time(b) + 0.05), 0.015, 0.05)
    w = M.cut_low(w, 250) * float(np.clip(0.85 * here / (voice + 1e-6), 0.25, 3))
    canvas.put(M.echo(w, beat, back=0.6, times=5), start + 0.05 + song.time(a) - song.time(c["a"]) - 0.02, 0.6)
    x, like = canvas.x[: len(plain)], M.level(plain)
    if raw:
        return x, plain, {"first": w0}
    return G.finished(x, like), G.finished(plain, like), {"marks": [[round(start, 1), round(song.time(c["b"]) - song.time(c["a"]) + 3 * beat, 1)]], "seconds": round(len(x) / SR, 1), "beat": beat, "choice": c}


if __name__ == "__main__":
    how, rest = sys.argv[1], sys.argv[2:]
    if how == "search":
        found = sorted(filter(None, map(place, rest)), key=lambda c: -c["score"])
        json.dump(found, open(FOUND, "w"), ensure_ascii=False, indent=1)
        for c in found:
            print(c)
    else:
        os.makedirs(rest[0], exist_ok=True)
        for y in rest[1:]:
            x, plain, facts = make(next(c for c in json.load(open(FOUND)) if c["host"] == y))
            name = os.path.join(rest[0], y + "-ahead-")
            M.save(x, name + "ahead"), M.save(plain, name + "plain")
            json.dump(facts, open(name + "facts.json", "w"), ensure_ascii=False)
            print(name, facts, flush=True)
