"""The change from one song to the next, worked out by the DJ itself (cross.py) and ready to be played by the live booth.
Runs as a process of its own beside the bot (djmoves.py).

    env/bin/python -B dj_moves/change.py <old song> <new song> <out.npz> <how much louder the booth plays the new one, dB> [the last changes, a,b,c]

It is the same code that made the sound chosen in blind tests. The sound lies over the old song from sample "from" on; at its sample "hand"
the new song's own deck starts at "new", and what is still in the sound after that (a word or a hall ringing out) lies on top."""
import json
import os
import sys

import numpy as np

import live
import moments as M
import own
import cross
import soon
import stems

SR = M.SR
GOOD = 1.2                      # below this the DJ has found nothing worth it, and changes the way it always did
ANNOUNCED = 0.7                # what it is worth that the next song can announce itself before this change (soon.py)
AGAIN = 0.3                     # what the same kind costs when it was just heard


def handed(x, facts, new_song, length):
    """The sound cut to what the booth needs: (sound, from, hand, new), or None when the old song is too short for it."""
    first, at, new, gain = (facts[k] for k in ("from", "at", "new", "gain"))
    early = round((M.EARLY + M.EDGE) * SR)
    hand, new = at + early, new + early
    if new < 0 or first < 0 or first + hand > length - SR // 5:
        return None
    x = x.copy()
    own_sound = new_song[new: new + len(x) - hand].astype(np.float32) / 32768 * gain
    x[hand: hand + len(own_sound)] -= own_sound
    x = x[: hand + len(own_sound)]
    rest = np.flatnonzero(np.abs(x[hand:]).max(axis=1) > 3e-4)
    end = min(hand + (int(rest[-1]) if len(rest) else 0) + SR // 50, len(x), length - first - SR // 10)
    x = x[: max(end, hand + 1)]
    n = min(SR // 20, len(x) - hand)
    x[len(x) - n:] *= np.linspace(1, 0, n, dtype=np.float32)[:, None]
    return x, first, hand, new


def begins(c):
    """The second of the old song at which the booth takes the change over: two seconds of the old song itself before anything happens, for the deck to get ready in."""
    return c["facts"]["from"] / SR + max(0, c["facts"]["starts"] - 2)


def announced(songs, c, kept):
    """Before the change begins, one known line of the next song in a gap of this one (soon.py): as a touch of the old song."""
    x, t0, at, until, line = soon.over(*songs, c["soon"], begins(c) - 0.05)
    plain = songs[0].part("all", t0, t0 + len(x) / SR)
    made = live.trimmed(songs[0], live.tamed(x, plain[: len(x)]), round(t0 * SR))
    if not made or made[0] + len(made[1]) > begins(c) * SR:
        return None
    kept["soon"] = made[1]
    return {"from": int(made[0]), "at": round(float(at), 2), "until": round(float(until), 2), "line": line}


def main():
    a, b, out, louder = sys.argv[1:5]
    lately = [k for k in (sys.argv[5] if len(sys.argv) > 5 else "").split(",") if k]
    announce = "not:soon" not in lately and "soon" not in live.rules(a)[0]
    lately = [k for k in lately if not k.startswith("not:")]
    decks = {}
    for yt in (a, b):
        decks[yt] = live.deck("A", yt)
        own.Map(yt)                                           # its beats, while it is the song at hand
    ma, mb = own.Map(a), own.Map(b)
    da, db = decks[a], decks[b]
    songs = M.TrueSong(da, ma.times), M.TrueSong(db, mb.times)
    lines = soon.known(ma, mb, db.stems[stems.NAMES.index("vocals")]) if announce else []
    room = soon.likely(ma, mb, lines)
    best = cross.finalists(a, b, count=9, say=lambda *_: None, songs=songs, gain=10 ** (float(louder) / 20), raw=True, more=lambda c: ANNOUNCED * room(c))
    for c in best:
        c["total"] -= AGAIN * (c["kind"] in lately[-1:]) + AGAIN / 2 * (c["kind"] in lately[-2:-1])
        c["soon"] = lines and soon.spot(ma, mb, lines, c, begins(c)) or None
        c["total"] -= ANNOUNCED * (room(c) and not c["soon"])
    best.sort(key=lambda c: -c["total"])
    kept, said = {"print_old": np.int64(live.fingerprint(da.audio)), "print_new": np.int64(live.fingerprint(db.audio))}, None
    for c in best:
        cut = c["total"] >= GOOD and handed(c["sound"], c["facts"], db.audio, len(da.audio))
        if cut:
            x, first, hand, new = cut
            starts = max(0, round((c["facts"]["starts"] - 2) * SR))          # begins(c), in this sound's own samples
            kept["sound"] = (x[starts:] * 32768).astype(np.float32)
            said = {"kind": c["kind"], "from": first + starts, "hand": hand - starts, "new": new, "score": round(float(c["total"]), 2),
                    "leaves": round(float(ma.times[c["L"]]), 1), "lands": round(float(mb.times[c["J"]]), 1)}
            if c["soon"]:
                try:
                    said["soon"] = announced(songs, c, kept)
                except Exception as e:  # noqa: BLE001  (the change is worth having without it)
                    print("not announced: %r" % e, file=sys.stderr)
            break
    kept["change"] = json.dumps(said)
    part = out + ".part.npz"
    np.savez(part, **kept)
    os.replace(part, out)
    print(json.dumps(said))


if __name__ == "__main__":
    main()
