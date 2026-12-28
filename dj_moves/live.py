"""One song's own moves, ready to be played by the live booth. Runs as a process of its own beside the bot (djmoves.py).

    env/bin/python -B dj_moves/live.py <song> <out.npz> [the last song's moves, a,b,c]

The DJ chooses (own.py) and each of its touches is rendered as a few seconds of sound to put in place of the song's own. It is the
same code that made the sound chosen in blind tests. A word said again makes the song longer: there the deck goes back the same whole bars
("lands", "back") and the touch lies over them, so that the beat count runs on (Deck._word_again).

Once in a while a big one (guest.py): another song's singer for 32 beats, or a break of 32 beats put in before a
chorus. The booth says in the last argument when it is too soon for one: "not:guest", "not:say", "not:break", "not:<a singer heard lately>". Instead of
a guest perhaps a single line that answers on the same word (say.py), and over an opening the song's own best line (ahead.py)."""
import glob
import json
import os
import random
import sys
import zlib
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("DJ_BOT", os.path.dirname(HERE))
os.environ.setdefault("DJ_CACHE", os.path.join(HERE, "cache"))       # a song's beats, loudness and notes: 200 kB each
os.makedirs(os.environ["DJ_CACHE"], exist_ok=True)
sys.path[:0] = [HERE, os.environ["DJ_BOT"]]
os.chdir(os.environ["DJ_BOT"])

import numpy as np

import dj
import beatgrid
import djbrain
import mixer
import realdj
import stems

GOOD_GUEST = 0.85               # guest.search's score; those chosen in blind tests had 0.87 to 1.02
GOOD_ANSWER = 1.1               # say.search's: the very same word, and his notes fit
GOOD_AHEAD = 0.85               # ahead.place's: the ones chosen had 0.97 and 1.02
GOOD_BED = 0.8                  # bed.search's, and the other song's notes as they are: the one that was shifted was turned down
BANDS, SHORT = 30, 8            # so many other bands are tried under a voice; beats of a wrong chorus (shorter won both times)
GOOD_TWIST = 0.9                # twist.search's; the same
CHOSEN = ("guest", "say", "bed", "twist", "break", "ahead", "soon")       # the DJ alone finds places for these
SINGERS = 60                    # so many are asked per song, picked by chance: every song that was played once is a singer from then on (ahead.place keeps its voice's notes)
LEAVES = 0.65                   # a big one further on than this would mostly meet the change to the next song
UNHEARD = ("hook_climb",)      # not on air: nobody picked it (the page can still let it in)
RULES = os.environ.get("DJ_RULES") or os.path.join(HERE, "rules.json")       # what people decided on the trial page (sync.py writes it)
SR, ROOM = dj.SR, 5             # beats beside a touch in which a swell begins or a hall rings out


def deck(name, yt, made={}):
    """The song as the booth loads it (DJSession.load), once."""
    if yt not in made:
        keys = ["yt:" + yt]
        local = stems.local_audio(keys)
        if not local:
            raise RuntimeError("no stems for " + yt)
        audio, parts = local
        d = dj.Deck(name)
        meta, _ = dj.analyze_buffer(audio, keys if mixer.cache.get(*keys) else [])      # nothing written to the bot's files
        meta = beatgrid.refine(realdj.aligned_grid(dict(meta), keys), parts[stems.NAMES.index("drums")])
        d.meta = djbrain.grid_fix(meta, keys)
        d.audio, d.stems, d.stems_status = audio, parts, "ready"
        d.extra = stems.extras(keys=keys, frames=parts.shape[1])
        d.info = {"title": yt, "keys": keys}
        d.reset_track_state()
        made.clear()
        made[yt] = d
    return made[yt]


sys.modules["booth"] = sys.modules[__name__]        # alike.py and moments.py ask for the trial page's booth: this is it here
import ahead
import alike
import bed
import guest
import heard  # noqa: F401
import moments as M
import own
import say
import twist


def fingerprint(audio):
    """Is it the very same recording? The booth asks before it plays a touch in it."""
    return zlib.crc32(audio[:: 4801].tobytes()) ^ len(audio)


def cut(song, move):
    """(first sample, sound in the file's own units) of one touch, only as long as it differs from the song."""
    a, b = move["mark"]
    window = [a - ROOM, b + ROOM]
    x, _ = M.play(song, own.joined([move["part"]], {"window": window}), raw=True)
    return trimmed(song, x, round(song.time(window[0]) * SR))


def trimmed(song, x, first):
    plain = song.part("all", first / SR, (first + len(x)) / SR)
    differs = np.flatnonzero(np.abs(x - plain).max(axis=1) > 3e-4)
    if not len(differs):
        return None
    i, j = max(0, differs[0] - SR // 100), min(len(x), differs[-1] + SR // 100)
    x, plain, n = x[i:j], plain[i:j], SR // 100
    away = np.ones(len(x), np.float32)
    away[:n], away[-n:] = np.linspace(0, 1, n), np.linspace(1, 0, n)
    return first + i, ((plain + (x - plain) * away[:, None]) * 32768).astype(np.float32)


def again(song, d, move):
    """The same for a word that is said again: (first sample, sound, landing, how far to go back), or None where the booth counts other beats."""
    put, a = move["part"]["inserts"][0], move["mark"][0]
    land, window = put["at"], [min(a, put["at"] - 3) - 2, put["at"] + ROOM + 3]
    x, _ = M.play(song, own.joined([move["part"]], {"window": window}), raw=True)
    start, lands = round(song.time(window[0]) * SR), round(song.time(land) * SR)
    first = lands - SR                                       # a second of the song itself, for the deck to get ready in
    back = round(put["beats"] * song.beat * SR)
    counted = back / SR / d.beat_seconds
    if abs(counted - round(counted)) > 0.1 or round(counted) % 4:
        return None
    end = lands + int(0.9 * ROOM * song.beat * SR)           # by here the hall is gone: which sample is it?
    plain = song.part("all", end / SR, end / SR + 0.05)
    off = min(range(-3, 4), key=lambda k: float(np.abs(x[end - start + back + k:][: len(plain)] - plain).sum()))
    back += off
    x = x[first - start: end - start + back].copy()
    n = SR // 50
    before, after = song.part("all", first / SR, (first + n) / SR), song.part("all", (end - n) / SR, end / SR)
    up = np.linspace(0, 1, n, dtype=np.float32)[:, None]
    x[:n], x[-n:] = before + (x[:n] - before) * up, after + (x[-n:] - after) * (1 - up)
    return first, (x * 32768).astype(np.float32), lands, back


def stretch(yt, m, a, b):
    """Only beats a to b of another song, so that two whole ones never lie in memory."""
    audio, parts = stems.local_audio(["yt:" + yt])
    i, j = max(0, int((m.times[max(0, int(a))] - 3) * SR)), int((m.times[min(m.n - 1, int(b))] + 5) * SR)
    kept = SimpleNamespace(audio=audio[i:j].copy(), stems=parts[:, i:j].copy(), extra=None, first_beat=0.0, beat_seconds=m.f["beat"])
    n = parts.shape[1]
    del audio, parts
    more = stems.extras(keys=["yt:" + yt], frames=n)
    kept.extra = more[:, i:j].copy() if more is not None else None
    return M.TrueSong(kept, m.times, i / SR)


def tamed(x, plain):
    """Two singers' and two bands' loudest moments together would hit the booth's limiter far harder than the song itself does: rounded off above the song's own peak."""
    top = max(0.5, float(np.abs(plain).max()))
    over = np.abs(x) > top
    x[over] = np.sign(x[over]) * top * (1 + 0.2 * np.tanh((np.abs(x[over]) / top - 1) / 0.2))
    return x


def big(yt, m, song, d, lively, no, free):
    """The one big thing of this song, if there is room for one: (idea, what the booth needs) or None. free(a, b): may it lie there?"""
    if any(k not in no for k in ("guest", "say", "bed", "twist")):
        singers = [os.path.basename(p)[6:-4] for p in glob.glob(os.path.join(alike.CACHE, "voice-*.npy"))]
        random.shuffle(singers)
        maps = {yt: m}
        for y in singers:
            if len(maps) > SINGERS:
                break
            try:
                if y != yt and y not in no and abs(alike.features(y)["beat"] / m.f["beat"] - 1) <= 0.09:
                    maps[y] = own.Map(y)
            except Exception:  # noqa: BLE001  (its parts were deleted: somebody else sings)
                continue
        special = "say" not in no and answered(yt, m, song, maps, free)
        if special:
            return special
        ways = [f for k, f in (("guest", sung), ("bed", carried), ("twist", mistaken)) if k not in no]
        random.shuffle(ways)
        for way in ways:
            special = way(yt, m, song, d, maps, free)
            if special:
                return special
    if "break" not in no and lively > 0.4:
        beat = d.beat_seconds if abs(d.beat_seconds / song.beat - 1) < 0.01 else None
        found = beat and guest.break_(yt, song=song, beat=beat, raw=True, late=(0.4, LEAVES))
        if found:
            x, plain, f = found
            L = f["land"]
            if free(L - 4, f["over"] + 1) and guest.no_hole(x, plain, beat, f["start"], f["lands"]):
                made = put_in(song, tamed(x, plain), f, beat)
                if made:
                    return {"move": "break", "mark": [L - 1, f["over"]], "fit": 1.0, "part": {}}, made
    return None


def sung(yt, m, song, d, maps, free):
    """Another song's singer for 32 beats before a chorus (guest.py)."""
    for c in guest.search(list(maps), [yt], maps, LEAVES):
        L = c["land"]
        if c["score"] < GOOD_GUEST or not free(L - guest.SPAN, L):
            continue
        s = c["from"]
        x, plain, facts = guest.sing(c, before=ROOM + 3, after=ROOM + 3, songs=(song, stretch(c["singer"], maps[c["singer"]], s - 6, s + guest.SPAN + 6)), raw=True)
        t0 = song.time(facts["first"])
        if not guest.no_hole(x, plain, song.beat, song.time(L - guest.SPAN) - t0, song.time(L) - t0, 9.5):
            continue
        made = trimmed(song, tamed(x, plain), round(t0 * SR))
        if made:
            return {"move": "guest", "mark": [L - guest.SPAN, L], "fit": 1.0, "part": {}, "who": c["singer"]}, made
    return None


def carried(yt, m, song, d, maps, free):
    """The voice stays and another song's band plays under it for 32 beats (bed.py)."""
    names = [yt] + [y for y in maps if y != yt][:BANDS]
    for c in bed.search(names, [yt], maps, LEAVES)[:4]:
        a, b, j = c["at"], c["at"] + bed.SPAN, c["from"]
        if c["score"] < GOOD_BED or c["shift"] or not free(a, b):
            continue
        other = stretch(c["other"], maps[c["other"]], j - 6, j + bed.SPAN + 6)
        if not (bed.steady(yt, a, song=song) and bed.steady(c["other"], j, song=other)):
            continue
        x, plain, facts = bed.make(bed.kind_of(song, other, c), c, before=ROOM + 3, after=ROOM + 3, songs=(song, other), raw=True)
        t0 = song.time(facts["first"])
        if not guest.no_hole(x, plain, song.beat, song.time(a) - t0, song.time(b) - t0, 9.5):
            continue
        made = trimmed(song, tamed(x, plain), round(t0 * SR))
        if made:
            return {"move": "bed", "mark": [a, b], "fit": 1.0, "part": {}, "who": c["other"]}, made
    return None


def mistaken(yt, m, song, d, maps, free):
    """Another song's chorus lands first, for 8 beats, and then the real one (twist.py). The deck goes back those 8 beats, as in the big break."""
    beat = d.beat_seconds if abs(d.beat_seconds / song.beat - 1) < 0.01 else None
    for c in twist.search(list(maps), [yt], maps, (0.35, LEAVES))[:4] if beat else ():
        L, J = c["land"], c["from"]
        if c["score"] < GOOD_TWIST or c["shift"] or not free(L - 5, L + 2):
            continue
        other = stretch(c["other"], maps[c["other"]], J - 6, J + SHORT + 6)
        together = bed.steady(yt, L - 8, 16, song) and bed.steady(c["other"], J, SHORT, other)          # else the other drummer plays alone
        x, plain, f = twist.make(c, before=ROOM + 8, after=ROOM + 8, long=SHORT, drums=together, songs=(song, other), beat=beat, raw=True)
        made = put_in(song, tamed(x, plain), f, beat)
        if made:
            return {"move": "twist", "mark": [L - 1, f["over"]], "fit": 1.0, "part": {}, "who": c["other"]}, made
    return None


def answered(yt, m, song, maps, free):
    """Wordplay (say.py): the singer leaves the band alone, and somebody else answers with a line on the same word."""
    tried = set()
    for c in say.search(list(maps), [yt], maps, LEAVES):
        if c["score"] < GOOD_ANSWER or len(tried) > 2:
            break
        if c["fit"] < 0.35:                                    # 0.29 left people unsure, 0.44 was good
            continue
        a, b = c["at"], c["at"] + c["beats"] + 1
        if (c["singer"], c["from"]) in tried or not free(a, b):
            continue
        tried.add((c["singer"], c["from"]))
        other = stretch(c["singer"], maps[c["singer"]], c["from"] - 8, c["from"] + c["beats"] + 8)
        if not say.clean(c, other):
            continue
        x, plain, facts = say.make(c, songs=(song, other), raw=True)
        made = trimmed(song, tamed(x, plain), round(song.time(facts["first"]) * SR))
        if made:
            return {"move": "say", "mark": [a, b], "fit": 1.0, "part": {}, "who": c["singer"]}, made
    return None


def thrown(yt, m, song, free):
    """The song's own best line, alone over its opening (ahead.py). Heard only when the song is played from there."""
    c = ahead.place(yt, m)
    if not c or c["score"] < GOOD_AHEAD or not ahead.lifts(c, song):
        return None
    a, b = c["at"] + c["a"] - c["from"], c["at"] + c["b"] - c["from"] + 3
    if not free(a, b):
        return None
    x, plain, facts = ahead.make(c, song=song, raw=True)
    made = trimmed(song, tamed(x, plain), round(song.time(facts["first"]) * SR))
    return made and ({"move": "ahead", "mark": [a, b], "fit": 1.0, "part": {}}, made)


def put_in(song, x, f, beat):
    """The break as the booth plays it: like again(), 32 beats long."""
    start, L = round(song.time(f["first"]) * SR), f["land"]
    lands = round(song.time(L) * SR)
    first = lands - max(SR, round((f["lead"] + 1) * beat * SR))
    back = round(f["lands"] * SR) - (lands - start)
    end = lands + round((song.time(f["over"] + 1.5) - song.time(L)) * SR)
    plain = song.part("all", end / SR, end / SR + 0.05)
    if end - start + back + len(plain) + 40 > len(x):
        return None
    off = min(range(-40, 41), key=lambda k: float(np.abs(x[end - start + back + k:][: len(plain)] - plain).sum()))
    if np.abs(x[end - start + back + off:][: len(plain)] - plain).max() > 0.02:       # it is not the song again there: something still rings
        return None
    back += off
    x, n = x[first - start: end - start + back].copy(), SR // 50
    before, after = song.part("all", first / SR, (first + n) / SR), song.part("all", (end - n) / SR, end / SR)
    up = np.linspace(0, 1, n, dtype=np.float32)[:, None]
    x[:n], x[-n:] = before + (x[:n] - before) * up, after + (x[-n:] - after) * (1 - up)
    return first, (x * 32768).astype(np.float32), lands, back


def rules(yt):
    """(moves not to use, [(move, seconds)] not to do in this song, [{"move", "at", "id"}] to do in it)"""
    try:
        with open(RULES, encoding="utf-8") as f:
            said = json.load(f)
    except (OSError, ValueError):
        said = {}
    effects, mine = said.get("effects") or {}, (said.get("songs") or {}).get(yt) or {}
    without = tuple(k for k in (*own.LIKING, *CHOSEN) if not effects.get(k, k not in UNHEARD))
    return without, [tuple(x) for x in mine.get("off") or ()], [a for a in mine.get("add") or () if effects.get(a["move"], True)]       # switched off on the trial page goes for these too


def hand_made(m, song, asked):
    """What people asked for by hand, as far as it can be done and does not lie over one another."""
    out = []
    for a in asked:
        try:
            i = own.placed(m, song, a["move"], a["at"])
        except ValueError:
            continue
        if all(max(i["mark"][0] - j["mark"][1], j["mark"][0] - i["mark"][1]) >= 1 for j in out):
            out.append(i)
    return out


def main():
    yt, out = sys.argv[1:3]
    lately = tuple(m for m in (sys.argv[3] if len(sys.argv) > 3 else "").split(",") if m)
    d = deck("A", yt)
    m = own.Map(yt)
    song = M.TrueSong(d, m.times)
    lively = own.mood(yt)
    kept, moves = {"print": np.int64(fingerprint(d.audio))}, []
    without, off, asked = rules(yt)
    hand = hand_made(m, song, asked)
    no = {k[4:] for k in lately if k.startswith("not:")} | set(without) | {k for k, _ in off if k in CHOSEN}
    free = lambda a, b: all(max(a - i["mark"][1], i["mark"][0] - b) >= 8 for i in hand)
    special = []
    for find in (lambda: big(yt, m, song, d, lively, no, free), lambda: "ahead" not in no and thrown(yt, m, song, free)):
        try:
            found = find()
        except Exception as e:  # noqa: BLE001  (the song's other touches are worth having all the same)
            print("no big one: %r" % e, file=sys.stderr)
            continue
        if found:
            special.append(found)
            hand.append(found[0])
    for i in own.choose(m, song, lively, say=lambda *_: None, without=without, heard_lately=lately, off=off, by_hand=hand):
        word = "inserts" in i["part"] or i["move"] in ("break", "twist")
        made = next((sound for idea, sound in special if idea is i), None) or (again(song, d, i) if word else cut(song, i))
        if made and made[0] >= 0 and made[0] + len(made[1]) < len(d.audio):
            kept["sound%d" % len(moves)] = made[1]
            moves.append({"move": i["move"], "from": int(made[0]), "at": round(float(song.time(i["mark"][0])), 2), "until": round(float(song.time(i["mark"][1])), 2)})
            if "who" in i:
                moves[-1]["who"] = i["who"]
            if word:
                moves[-1].update(lands=int(made[2]), back=int(made[3]))
    kept["moves"] = json.dumps({"moves": moves, "lively": round(float(lively), 2)})
    part = out + ".part.npz"
    np.savez(part, **kept)
    os.replace(part, out)
    try:                                                      # for the trial page: what it does in this song
        with open(os.path.join(os.environ["DJ_CACHE"], yt + ".touches.json"), "w", encoding="utf-8") as f:
            json.dump([{k: v[k] for k in ("move", "at", "until")} for v in moves], f)
    except OSError:
        pass
    print(json.dumps(moves))


if __name__ == "__main__":
    main()
