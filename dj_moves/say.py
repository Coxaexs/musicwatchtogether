"""Wordplay, as hip-hop DJs do it: a line ends on a word, the band plays on alone, and another song's singer answers with a line that begins or ends on the same word.

    <bot>/env/bin/python -B say.py search <song> ...        (guest.py ready first); writes ~/.cache/dj-remixes/say.json
    <bot>/env/bin/python -B say.py make <out> <host>:<other>

Only in a gap of the host's own singing: nobody is cut off, nobody sings over anybody."""
import json
import os
import sys

import numpy as np

import alike
import cross
import guest as G
import moments as M
import own

SR = M.SR
FOUND = os.path.expanduser("~/.cache/dj-remixes/say.json")
SMALL = own.EMPTY | set("yok var hiç bak gel git evet hayır yeah love like know baby wanna gonna oh ooh mmh dont cant yine şimdi olsun gibi olur oldu kendi artık bana sana beni seni onun benim senin until every more here never always still down when your they them back come make take right time".split())


def bare(w):
    return "".join(c for c in w.replace("İ", "i").replace("I", "ı" if any(x in w for x in "ığşçöü") else "i").lower() if c.isalpha())


def same(a, b):
    """The same word, or the same Turkish stem with another ending: "gözlerinde", "gözlerin"."""
    if a in SMALL or b in SMALL or min(len(a), len(b)) < 4:
        return 0.0
    k = len(os.path.commonprefix([a, b]))
    return 1.0 if a == b else 0.7 if k >= 5 and k >= 0.7 * max(len(a), len(b)) else 0.0


def lines_of(m):
    out = []
    for l in m.lines:
        w = [x for x in l.get("words") or () if x[1] is not None and "(" not in x[2] and ")" not in x[2]]
        if len(w) >= 2 and np.mean([x[4] if len(x) > 4 else 0.5 for x in w]) > 0.25:
            out.append((m.beat_of(w[0][0]), m.beat_of(w[-1][1]), [bare(x[2]) for x in w], " ".join(x[2] for x in w)))
    return out


def gaps(m):
    """(line, first silent beat, beats of silence): lines after which the singer leaves the band alone for a while."""
    out, lines = [], lines_of(m)
    for i, l in enumerate(lines):
        start = l[1]
        nxt = min((x["a"] for x in m.lines if x["a"] > start - 0.2), default=m.n)
        if nxt - start >= 5 and m.sung(int(start) + 2, int(nxt) - 1) < 0.35 and m.drummed(int(start), int(nxt)) > 0.6 and 0.12 * m.n < start < 0.9 * m.n:
            out.append((l, start, nxt - start))
    return out


def search(names, hosts=None, maps=None, until=0.9):
    """hosts: only answers to these; until: how far into a song."""
    maps, found = maps or {y: own.Map(y) for y in names}, []
    sung = {y: lines_of(m) for y, m in maps.items()}
    for h in hosts or names:
        a = maps[h]
        for line, start, room in gaps(a):
            if start > until * a.n:
                continue
            for g in names:
                b = maps[g]
                ratio = b.f["beat"] / a.f["beat"]
                if g == h or abs(ratio - 1) > 0.12 or G.same_song(a, b):
                    continue
                for la, lb, words, text in sung[g]:
                    long = lb - la
                    if not 2 <= long <= min(room - 0.5, 12):
                        continue
                    hit = max((same(x, y) * (1.0 if i == 0 else 0.8) for i, x in enumerate(line[2][::-1][:2]) for y in (words[0], words[-1], *(words[1:2]))), default=0)
                    if hit < 0.5:
                        continue
                    j0, notes = int(round(la)), G.voice_notes(g)
                    # He begins in the bar where he begins in his own song, after the host is done.
                    at = next((k for k in range(int(np.ceil(start + 0.3)), int(start + room - long) + 1) if (k - j0) % 4 == 0 or (k - j0) % 2 == 0), None)
                    if at is None:
                        continue
                    n = max(2, int(long) + 1)
                    x, y = a.f["notes"][at: at + n], notes[j0: j0 + n]
                    k = min(len(x), len(y))
                    fits = [(float(np.mean([alike.corr(p, q) for p, q in zip(x[:k], np.roll(y[:k], s, axis=1))])) - 0.03 * abs(s), s) for s in (0, 1, -1, 2, -2)]
                    fit, shift = max(fits)
                    found.append({"host": h, "singer": g, "at": at, "from": j0, "beats": n, "shift": shift, "ends": round(start, 2), "room": round(room, 1), "ratio": round(ratio, 3), "score": round(hit + fit - 0.02 * max(0, room - long - 6), 3),
                                  "fit": round(fit, 2), "says": line[3], "answer": text})
    return sorted(found, key=lambda c: -c["score"])


def clean(c, song=None):
    """Can his line be lifted out? His voice has to be away for a moment before it and after it (some run straight on)."""
    m = own.Map(c["singer"])
    line = min(lines_of(m), key=lambda l: abs(l[0] - c["from"]) + (l[3] != c["answer"]) * 50)
    a, b = line[0], line[1]
    song = song or M.song_of(c["singer"], [{"true": True, "window": [max(0, c["from"] - 6), min(m.n - 1, c["from"] + c["beats"] + 6)]}])
    db = lambda x: 20 * np.log10(M.level(song.part("vocals", song.time(x), song.time(x + 0.25))) + 1e-5)
    top = max(db(x) for x in np.arange(a, b, 0.25))
    return min(db(x) for x in np.arange(a - 0.75, a + 0.5, 0.25)) < top - 13 and min(db(x) for x in np.arange(b - 0.25, b + 1.25, 0.25)) < top - 13


def make(c, before=24, after=20, songs=None, raw=False):
    """(with the answer, untouched, facts). songs: both already open, for the booth."""
    ma, mb = own.Map(c["host"]), own.Map(c["singer"])
    at, j, n = c["at"], c["from"], c["beats"]
    w0, w1 = max(1, at - before), min(at + n + after, ma.n - 2)
    a, b = songs or (M.song_of(c["host"], [{"true": True, "window": [w0, w1]}]), M.song_of(c["singer"], [{"true": True, "window": [max(0, j - 6), min(mb.n - 1, j + n + 6)]}]))
    plain, _ = M.play(a, {"window": [w0, w1], "lands": at}, raw=True)
    v, place = cross.onto(a, b, at, j, ("vocals",), -1, n + 1)
    if c["shift"]:
        v = M.shifted(v, c["shift"])
    # Only his line: what he sings just before and after it stays at home.
    line = min(lines_of(mb), key=lambda l: abs(l[0] - j) + (l[3] != c["answer"]) * 50)
    t = np.arange(len(v)) / SR
    pace = lambda q: a.time(at + q - j) - place                # his beat q in this sound
    others = [l for l in lines_of(mb) if l is not line]
    first = max([pace(l[1]) for l in others if l[1] <= line[0] + 0.05] + [pace(line[0]) - 0.12])
    last = min([pace(l[0]) - 0.03 for l in others if l[0] >= line[1] - 0.05] + [pace(line[1]) + 0.9 * a.beat])
    v = v * (np.clip((t - first) / 0.03, 0, 1) * np.clip((last - t) / 0.12, 0, 1))[:, None].astype(np.float32)
    loud = lambda y: np.sqrt(np.mean(np.sort((y ** 2).mean(axis=1)[::64])[-len(y) // 64 // 3:]))
    v = v * float(np.clip(loud(a.part("vocals", a.time(c["ends"] - 8), a.time(c["ends"]))) / (loud(v[max(0, int(first * SR)): int(last * SR)]) + 1e-6), 0.4, 2.5))
    wet = M.reverb(v) * 0.25 + 0
    ring = M.echo(v, 0.75 * a.beat, back=0.45, times=3) * 0.3
    x = plain.copy()
    canvas = M.Canvas(len(x) / SR)
    canvas.put(x, 0.0)
    t0 = a.time(w0)
    for y in (v, wet, ring):
        canvas.put(y, place - t0)
    y, like = canvas.x[: len(x)], M.level(plain)
    if raw:
        return y, plain, {"first": w0}
    return G.finished(y, like), G.finished(plain, like), {"marks": [[round(a.time(c["ends"] - 2) - t0, 1), round(a.time(at + n) - a.time(c["ends"] - 2), 1)]], "seconds": round(len(x) / SR, 1), "beat": a.beat, "choice": c}


if __name__ == "__main__":
    how, rest = sys.argv[1], sys.argv[2:]
    if how == "search":
        found = search(rest)
        tried = {}
        for c in found:
            key = (c["singer"], c["from"], c["answer"])
            if key not in tried and len(tried) < 16:              # a song has to be opened for each
                tried[key] = clean(c)
        found = [c for c in found if tried.get((c["singer"], c["from"], c["answer"]))]
        json.dump(found, open(FOUND, "w"), ensure_ascii=False, indent=1)
        for c in found[:40]:
            print(c["score"], c["fit"], c["shift"], c["ratio"], c["host"], "%.0f" % c["ends"], c["says"], "|", c["singer"], c["answer"])
    else:
        os.makedirs(rest[0], exist_ok=True)
        for what in rest[1:]:
            h, g = what.split(":")
            c = next(c for c in json.load(open(FOUND)) if c["host"] == h and c["singer"] == g)
            x, plain, facts = make(c)
            name = os.path.join(rest[0], "%s__%s-say-" % (h, g))
            M.save(x, name + "say"), M.save(plain, name + "plain")
            json.dump(facts, open(name + "facts.json", "w"), ensure_ascii=False)
            print(name, facts, flush=True)
