"""Real DJ's touches inside a song, prepared per song while it waits on its deck (dj_moves/, off with DJ_MOVES=0).

The DJ picks places and effects itself (dj_moves/own.py: what suits the song's mood, what has room, what can be heard) and renders each
as a few seconds of sound. That work runs as a process of its own, one at a time and at the lowest priority, so the audio
thread never waits for it. The deck then plays those seconds in place of the song's own (Deck._moved); wherever something else is going on
(a mix, a loop, stems turned down, an effect) the song simply plays on as it is."""
import asyncio
import json
import logging
import os
import sys
import tempfile
import zlib

import numpy as np


logger = logging.getLogger("musicbot.djmoves")
HERE = os.path.dirname(os.path.abspath(__file__))
TIMEOUT = 240
SPARE_MB = 2600                 # a song with all its parts takes about 1.5 GB for a few seconds
NAMES = {"half": "half-time drums", "chop": "chopped build", "chop_sung": "chopped music", "strip": "long strip", "sink": "under water",
         "sung_strip": "voice alone", "breath": "a breath", "phone": "phone voice", "backs": "backwards", "sides": "left, right, middle",
         "rise": "rise from the water", "hook": "the last word again", "hook_roll": "the last word, faster and faster",
         "hook_climb": "the last word, higher each time", "hook_sides": "the last word, left and right", "guest": "another singer over it", "break": "the big break",
         "say": "another singer answers", "ahead": "its best line, ahead of time", "soon": "the next song announces itself",
         "bed": "another band under the voice", "twist": "the wrong chorus first"}
OTHERS, REST = ("guest", "say", "bed", "twist"), 2       # another song is heard in this one: two songs without after each: a set is more than mashups
BIG = (*OTHERS, "break")
CHANGES = {"word": "the last words, the new song under them", "chop": "chopped into the next song", "again": "the last word again, into the next song",
           "sink": "under water, into the next song", "beat": "the new drums first", "strip": "down together", "long": "the new song from far below"}
CHANGE_SPARE_MB = 3000          # both songs with all their parts
_one = None


def enabled():
    return os.getenv("DJ_MOVES", "1") != "0" and os.path.exists(os.path.join(HERE, "dj_moves", "live.py")) and (os.cpu_count() or 1) >= 4


def changes_enabled():
    """The DJ's own changes from song to song (dj_moves/change.py). On since 2026-12-28; DJ_CHANGES=0 brings the old way back."""
    return os.getenv("DJ_CHANGES", "1") == "1" and enabled() and os.path.exists(os.path.join(HERE, "dj_moves", "change.py"))


def too_soon(lately):
    """What the next song may not get, from the last songs' (big touch, who was heard): "not:guest", "not:break" ... and the songs heard lately."""
    kinds = [kind for kind, _ in lately]
    heard = [k for k in kinds if k in OTHERS]
    rests = any(k in OTHERS for k in kinds[-REST:])
    return (tuple("not:" + k for k in OTHERS if rests or k in heard[-1:]) + (("not:break",) if kinds[-1:] == ["break"] else ())      # and never the same trick twice running
            + tuple("not:" + who for _, who in lately if who))


def fingerprint(audio):
    return zlib.crc32(audio[:: 4801].tobytes()) ^ len(audio)


def song_id(keys):
    return next((k[3:] for k in keys or () if str(k).startswith("yt:")), None)


def spare_mb():
    try:
        with open("/proc/meminfo") as f:
            return next(int(line.split()[1]) // 1024 for line in f if line.startswith("MemAvailable"))
    except (OSError, StopIteration):
        return SPARE_MB


def read(path, audio):
    """The touches in a prepared file as the deck wants them, or None when they were made from another recording."""
    with np.load(path) as f:
        if int(f["print"]) != fingerprint(audio):
            return None
        moves = json.loads(str(f["moves"]))["moves"]
        for i, m in enumerate(moves):
            m["sound"] = f["sound%d" % i]
            m["name"] = NAMES.get(m["move"], m["move"])
            m["on"] = None
    return moves


def read_change(path, old, new):
    """The prepared change as the engine wants it (DJEngine._run_made), or None: nothing good was found, or other recordings are on the decks."""
    with np.load(path) as f:
        change = json.loads(str(f["change"]))
        if not change or int(f["print_old"]) != fingerprint(old) or int(f["print_new"]) != fingerprint(new):
            return None
        soon = change.pop("soon", None)
        if soon:                                    # a line of the new song, heard in the old one before the change: a touch like any other
            soon = {**soon, "move": "soon", "name": NAMES["soon"], "sound": f["soon"], "on": None}
        return {**change, "sound": f["sound"], "name": CHANGES.get(change["kind"], change["kind"]), "soon": soon}


async def prepare(audio, keys, lately=()):
    """The song's touches (a list, perhaps empty), or None when they could not be made. Never raises."""
    yt = song_id(keys)
    if not yt or not enabled():
        return None
    moves = await _made("live.py", (yt,), (",".join(lately),), lambda out: read(out, audio), SPARE_MB)
    if moves is not None:
        logger.info("Moves for %s: %s", yt, ", ".join("%s at %d s" % (m["move"], m["at"]) for m in moves) or "none fit")
    return moves


async def prepare_change(old, old_keys, new, new_keys, louder, lately=()):
    """The DJ's own change from one song to the next, or None. louder: how much more gain the booth gives the new song, dB. Never raises."""
    a, b = song_id(old_keys), song_id(new_keys)
    if not a or not b or a == b or not changes_enabled():
        return None
    change = await _made("change.py", (a, b), ("%.2f" % louder, ",".join(lately)), lambda out: read_change(out, old, new), CHANGE_SPARE_MB)
    if change is not None:
        logger.info("Change %s to %s: %s, leaves at %s s, lands at %s s, score %s%s", a, b, change["kind"], change["leaves"], change["lands"], change["score"],
                    ", announced at %.0f s" % change["soon"]["at"] if change["soon"] else "")
    return change


async def _made(script, songs, more, load, spare):
    """What a script of dj_moves/ makes of these songs, read by load(path); None when it could not. One at a time."""
    global _one
    yt = " to ".join(songs)
    if _one is None:
        _one = asyncio.Lock()
    async with _one:
        if spare_mb() < spare:
            logger.info("Moves: too little memory free for %s", yt)
            return None
        fd, out = tempfile.mkstemp(prefix="dj-moves-", suffix=".npz")
        os.close(fd)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                "nice", "-n", "15", sys.executable, "-B", os.path.join(HERE, "dj_moves", script), *songs, out, *more,
                cwd=HERE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
            _, said = await asyncio.wait_for(process.communicate(), TIMEOUT)
            if process.returncode:
                logger.info("Moves: none for %s (%s)", yt, said.decode(errors="replace").strip().splitlines()[-1:] or process.returncode)
                return None
            made = await asyncio.get_running_loop().run_in_executor(None, load, out)
            if made is None:
                logger.info("Moves: nothing for %s (none good enough, or another recording)", yt)
            return made
        except asyncio.TimeoutError:
            logger.warning("Moves: %s took longer than %d s", yt, TIMEOUT)
            return None
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Moves: failed on %s", yt)
            return None
        finally:
            if process is not None and process.returncode is None:
                process.kill()
            for p in (out, out + ".part.npz"):
                try:
                    os.remove(p)
                except OSError:
                    pass
