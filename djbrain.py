"""Optional song knowledge for the DJ: how songs SOUND, from the offline Colab analysis.

dj_brain/ (next to this file, made by export_brain.py) holds one sound fingerprint per song (CLAP embedding), plus
language, energy and mix points. This module only answers questions about it. It is read-only, loads lazily, never
raises, and answers None whenever it has no opinion:

  * DJ_BRAIN=0 in the environment, or no dj_brain/ folder, or a damaged file  -> every call returns None
  * a song that was never analysed (not on YouTube, added after the Colab run)   -> None for that song

So the DJ behaves exactly as it did before the brain existed whenever Colab data is missing. Nothing here needs
Colab, Drive, the network or a GPU at run time.
"""

import json
import logging
import os
import threading
import time

import numpy as np

logger = logging.getLogger("MusicBot.DJBrain")

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN_DIR = os.environ.get("DJ_BRAIN_DIR") or os.path.join(HERE, "dj_brain")

# Cosine similarity of two random songs in the library: median 0.51, top 10% above 0.74, bottom 25% below 0.38.
SIM_MEDIAN = 0.51
SIM_SPREAD = 0.15
SIM_HIGH = 0.74
SIM_LOW = 0.38

_lock = threading.Lock()
_state = {"tried": False, "songs": None, "index": None, "emb": None}
_plans = {"tried": False, "songs": {}, "mtime": None, "checked": 0.0}
PLANS_RECHECK = 60.0          # seconds between looks at plans.json for a newer version


def _load():
    with _lock:
        if _state["tried"]:
            return _state["emb"] is not None
        _state["tried"] = True
        if os.environ.get("DJ_BRAIN", "1") == "0":
            return False
        try:
            with open(os.path.join(BRAIN_DIR, "songs.json"), encoding="utf-8") as f:
                songs = json.load(f)
            with open(os.path.join(BRAIN_DIR, "ids.json"), encoding="utf-8") as f:
                ids = json.load(f)
            emb = np.load(os.path.join(BRAIN_DIR, "emb.npy")).astype(np.float32)
            if emb.ndim != 2 or len(ids) != len(emb):
                raise ValueError("embedding rows do not match ids")
            _state.update(songs=songs, index={v: i for i, v in enumerate(ids)}, emb=emb)
            logger.info("DJ brain loaded: %d songs", len(ids))
            return True
        except FileNotFoundError:
            logger.info("DJ brain not installed (%s); the DJ runs without it", BRAIN_DIR)
        except Exception:
            logger.warning("DJ brain could not be read; the DJ runs without it", exc_info=True)
        return False


def reload():
    """Forget what was loaded; the next call reads the folder again (after export_brain.py)."""
    with _lock:
        _state.update(tried=False, songs=None, index=None, emb=None)
        _plans.update(tried=False, songs={}, mtime=None, checked=0.0)
        _structure.update(songs={}, mtime=None, checked=0.0)
        _sound.update(index=None, emb=None, mtime=None, checked=0.0)
        _reviews.update(data={}, mtime=None, checked=0.0)


def _load_plans():
    """plans.json: Gemini's DJ notes per song (made by build_dj_plans.py). Optional, like everything here."""
    with _lock:
        path = os.path.join(BRAIN_DIR, "plans.json")
        now = time.monotonic()
        if _plans["tried"]:
            if now - _plans["checked"] < PLANS_RECHECK:
                return bool(_plans["songs"])
            _plans["checked"] = now                     # a newer plans.json (more songs analysed) is picked up live
            try:
                if os.path.getmtime(path) == _plans["mtime"]:
                    return bool(_plans["songs"])
            except OSError:
                return bool(_plans["songs"])
        _plans["tried"], _plans["checked"] = True, now
        if os.environ.get("DJ_BRAIN", "1") == "0":
            return False
        try:
            _plans["mtime"] = os.path.getmtime(path)
            with open(path, encoding="utf-8") as f:
                _plans["songs"] = json.load(f).get("songs") or {}
            logger.info("DJ plans loaded: %d songs", len(_plans["songs"]))
        except FileNotFoundError:
            logger.info("No DJ plans installed; moves and exits stay with the built-in logic")
        except Exception:
            logger.warning("DJ plans could not be read; the DJ runs without them", exc_info=True)
        return bool(_plans["songs"])


def plan(keys):
    """The notes for a song the DJ may trust: {entries, exits, moves, loops, hooks, avoid, ...} or None.

    None for a song with no notes, notes that did not check out against the measured beat grid (trust "low"),
    or audio Gemini flagged as broken.
    """
    try:
        if not _load_plans():
            return None
        found = _plans["songs"].get(song_id(keys))
        if not found or found.get("broken") or found.get("trust") == "low":
            return None
        return found
    except Exception:
        return None


def flags(keys):
    """What Gemini found wrong with the audio of a song: a list of short issues (empty when nothing, or not analysed).

    Unlike plan() this also answers for songs whose notes are not trusted: a damaged file is exactly where the beat
    check fails.
    """
    try:
        if not _load_plans():
            return []
        found = _plans["songs"].get(song_id(keys)) or {}
        if found.get("broken") or found.get("issues"):
            return [str(i) for i in (found.get("issues") or ["Gemini thinks this audio is damaged"])][:4]
    except Exception:
        pass
    return []


def exits(keys):
    """Ways to leave the song: [{character, at (seconds), styles, why}], earliest first, never an avoided spot."""
    found = plan(keys)
    if not found:
        return []
    avoid = found.get("avoid") or []
    return [e for e in found.get("exits") or []
            if not any(a["start"] <= e["at"] <= a["end"] for a in avoid)]


def entries(keys):
    """Ways to start the song when it comes in: [{character, at (seconds), styles, why}], never an avoided spot."""
    found = plan(keys)
    if not found:
        return []
    avoid = found.get("avoid") or []
    return [e for e in found.get("entries") or []
            if not any(a["start"] <= e["at"] <= a["end"] for a in avoid)]


def hooks(keys):
    """Memorable moments worth stuttering: [{at (seconds), length (seconds), what}]."""
    found = plan(keys)
    return list(found.get("hooks") or []) if found else []


def moves(keys, start, end):
    """Moves a DJ would make between these seconds: [{at, type, why}] (types: roll, echo, sweep, riser, ...)."""
    found = plan(keys)
    if not found:
        return []
    return [m for m in found.get("moves") or [] if start <= m["at"] < end]


def enabled():
    return _load()


def song_id(keys):
    """The YouTube id of a track from its keys (mixer.track_key gives 'yt:<id>'), or None."""
    for key in keys or ():
        if isinstance(key, str) and key.startswith("yt:"):
            return key[3:]
    return None


def lookup(keys):
    """What the brain knows about this song (bpm, camelot, energy, lang, mix_in, mix_out, drop_in), or None."""
    try:
        if not _load():
            return None
        return _state["songs"].get(song_id(keys))
    except Exception:
        return None


_sound = {"index": None, "emb": None, "mtime": None, "checked": 0.0}
#: The fingerprints Oracle makes (huddle-ops brain_sync.py, "clap-mas-win6": six fixed windows per song, the same
#: every time) are on another scale than the Colab ones (one random 10 s slice each): two songs are compared with
#: them only when both have one, put on the Colab scale with their own median and spread (measured by brain_sync
#: over every pair, in sound.json; these defaults until there are enough songs).
SOUND_MEDIAN = 0.40
SOUND_SPREAD = 0.15


def _load_sound():
    """dj_brain/sound.json + sound.npy, read again within a minute of brain_sync replacing them."""
    with _lock:
        now = time.monotonic()
        if now - _sound["checked"] < PLANS_RECHECK and _sound["mtime"] is not None:
            return _sound["emb"] is not None
        _sound["checked"] = now
        if os.environ.get("DJ_BRAIN", "1") == "0":
            return False
        meta, npy = os.path.join(BRAIN_DIR, "sound.json"), os.path.join(BRAIN_DIR, "sound.npy")
        try:
            mtime = (os.path.getmtime(meta), os.path.getmtime(npy))
        except OSError:
            _sound.update(index=None, emb=None, mtime=None)
            return False
        if mtime != _sound["mtime"]:
            try:
                with open(meta, encoding="utf-8") as f:
                    data = json.load(f)
                ids = data.get("ids") or []
                scale = data.get("scale") or {}
                emb = np.load(npy).astype(np.float32)
                if emb.ndim != 2 or len(ids) != len(emb):
                    raise ValueError("sound fingerprints do not match their ids")
                _sound.update(index={v: i for i, v in enumerate(ids)}, emb=emb,
                              median=float(scale.get("median") or SOUND_MEDIAN),
                              spread=float(scale.get("spread") or SOUND_SPREAD))
                logger.info("Sound fingerprints loaded: %d songs", len(ids))
            except Exception:
                logger.warning("sound.json could not be read", exc_info=True)
                _sound.update(index=None, emb=None)
            _sound["mtime"] = mtime
        return _sound["emb"] is not None


def _sound_similarity(keys_a, keys_b):
    """Cosine of Oracle's fingerprints, put on the Colab scale (random pair ~0.5), or None unless both have one."""
    if not _load_sound():
        return None
    index = _sound["index"]
    a, b = index.get(song_id(keys_a)), index.get(song_id(keys_b))
    if a is None or b is None:
        return None
    raw = float(_sound["emb"][a] @ _sound["emb"][b])
    return SIM_MEDIAN + (raw - _sound.get("median", SOUND_MEDIAN)) / (_sound.get("spread") or SOUND_SPREAD) * SIM_SPREAD


def similarity(keys_a, keys_b):
    """How alike two songs sound, cosine -1..1 (random pair ~0.5, very alike > 0.74), or None if either is unknown.
    Oracle's fingerprints when both songs have one, else the Colab run's."""
    try:
        sound = _sound_similarity(keys_a, keys_b)
        if sound is not None:
            return sound
        if not _load():
            return None
        index = _state["index"]
        a, b = index.get(song_id(keys_a)), index.get(song_id(keys_b))
        if a is None or b is None:
            return None
        emb = _state["emb"]
        return float(emb[a] @ emb[b])
    except Exception:
        return None


def vibe_bonus(sim, weight=0.35):
    """Score change for a candidate next song (lower score = better): negative when it sounds like what is playing."""
    if sim is None:
        return 0.0
    return -max(-2.0, min(2.0, (sim - SIM_MEDIAN) / SIM_SPREAD)) * weight


# --------------------------------------------------------------------------
# For the club's lights: a song's sections by name, and its mood
# --------------------------------------------------------------------------

_structure = {"songs": {}, "mtime": None, "checked": 0.0}
#: The structure model's labels (all-in-one), as the club's section names.
_STRUCTURE_LABELS = {"intro": "intro", "verse": "verse", "chorus": "chorus", "bridge": "bridge", "break": "break",
                     "inst": "instrumental", "solo": "solo", "outro": "outro"}


def _load_structure():
    """structure.json: each song's sections and downbeats from the Colab structure run (export_structure.py)."""
    with _lock:
        path = os.path.join(BRAIN_DIR, "structure.json")
        now = time.monotonic()
        if now - _structure["checked"] < PLANS_RECHECK and _structure["mtime"] is not None:
            return bool(_structure["songs"])
        _structure["checked"] = now
        if os.environ.get("DJ_BRAIN", "1") == "0":
            return False
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            _structure.update(songs={}, mtime=None)
            return False
        if mtime != _structure["mtime"]:
            try:
                with open(path, encoding="utf-8") as f:
                    _structure["songs"] = json.load(f).get("songs") or {}
                logger.info("Song structure loaded: %d songs", len(_structure["songs"]))
            except Exception:
                logger.warning("structure.json could not be read", exc_info=True)
                _structure["songs"] = {}
            _structure["mtime"] = mtime
        return bool(_structure["songs"])


def structure(keys):
    """A song's structure from the structure model: {"segments": [[start, end, label]], "downbeats": [seconds]}, or None."""
    try:
        if not _load_structure():
            return None
        return _structure["songs"].get(song_id(keys))
    except Exception:
        return None


def sections(keys):
    """A song's sections by name, each start in seconds: [{label, at, energy 0..10 or None}], or [].

    From the structure model when it analysed the song (exact boundaries), else Gemini's notes (snapped to our grid).
    """
    found = structure(keys)
    if found and len(found.get("segments") or []) >= 3:
        out = []
        for start, _end, label in found["segments"]:
            name = _STRUCTURE_LABELS.get(str(label))
            if name and isinstance(start, (int, float)):
                out.append({"label": name, "at": float(start), "energy": None})
        if len(out) >= 3:
            return out
    found = plan(keys)
    return list(found.get("sections") or []) if found else []


def downbeats(keys):
    """Where a song's bars start (seconds), from the structure model, or []."""
    found = structure(keys)
    return [float(x) for x in (found or {}).get("downbeats") or [] if isinstance(x, (int, float))]


#: Mood words (Gemini's) and the light palette each leans to: fierce (hot reds), blue (cold blues),
#: bright (gold, pink, cyan), warm (amber, rose), dreamy (violet, teal).
MOOD_WORDS = {
    "fierce": ("aggressive", "intense", "rebellious", "angry", "dark", "defiant", "raw", "gritty", "menacing", "heavy",
               "angsty", "furious", "edgy", "powerful", "dramatic", "fierce", "chaotic", "tense"),
    "blue": ("melancholic", "melancholy", "sad", "reflective", "introspective", "yearning", "lonely", "somber", "mournful",
             "bittersweet", "nostalgic", "longing", "haunting", "wistful", "heartbroken", "emotional", "brooding"),
    "bright": ("energetic", "upbeat", "uplifting", "euphoric", "joyful", "playful", "danceable", "fun", "happy", "anthemic",
               "confident", "groovy", "celebratory", "triumphant", "cheerful", "catchy", "carefree", "empowering", "driving",
               "driven", "determined", "bouncy", "summery"),
    "warm": ("romantic", "sentimental", "warm", "intimate", "tender", "soulful", "passionate", "hopeful", "loving", "gentle",
             "sweet", "heartfelt", "sensual", "cozy"),
    "dreamy": ("dreamy", "atmospheric", "ethereal", "hypnotic", "psychedelic", "relaxed", "chill", "calm", "mellow", "spacey",
               "mysterious", "serene", "peaceful", "lush", "floaty", "ambient"),
}
_SAD = {"melancholic", "melancholy", "dark", "sad", "yearning", "angsty", "bittersweet", "brooding", "heartbroken"}
_HARD = {"energetic", "driving", "intense", "aggressive", "powerful", "anthemic", "driven"}


def mood_name(words):
    """The palette a song's mood words lean to (the first word counts most), or None. Hard and sad together (an
    angry chorus about heartbreak) is fierce."""
    words = [str(w).strip().lower() for w in words or () if w]
    if set(words) & _SAD and set(words) & _HARD:
        return "fierce"
    score = {}
    for weight, word in zip((1.0, 0.7, 0.5), words):
        for name, group in MOOD_WORDS.items():
            if word in group:
                score[name] = score.get(name, 0.0) + weight
    if not score:
        return None
    best = max(score.values())
    winners = [name for name, value in score.items() if value == best]
    return winners[0] if len(winners) == 1 else None


def mood(keys):
    """A song's mood for the lights: {"words": up to three of Gemini's, "name": mood_name(...)}, or None."""
    found = plan(keys)
    if not found or not found.get("moods"):
        return None
    words = [str(w).strip().lower() for w in found["moods"][:3] if w]
    return {"words": words, "name": mood_name(words)}


# --------------------------------------------------------------------------
# The mix reviewer (huddle-ops brain_sync.py -> dj_brain/reviews.json): how each move has sounded in the booth, and
# beat grids corrected to where the songs' kicks really are
# --------------------------------------------------------------------------

_reviews = {"data": {}, "mtime": None, "checked": 0.0}
#: A move needs this many reviews before its average counts, and then moves the plan score by
#: (average - REVIEW_PAR) / 100 * REVIEW_WEIGHT: a move that averages 60 loses 0.5 against one that averages 80+.
REVIEW_MIN = 4
REVIEW_PAR = 80.0
REVIEW_WEIGHT = 2.5


def _load_reviews():
    with _lock:
        now = time.monotonic()
        if now - _reviews["checked"] < PLANS_RECHECK and _reviews["mtime"] is not None:
            return _reviews["data"]
        _reviews["checked"] = now
        path = os.path.join(BRAIN_DIR, "reviews.json")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            _reviews.update(data={}, mtime=None)
            return {}
        if mtime != _reviews["mtime"]:
            try:
                with open(path, encoding="utf-8") as f:
                    _reviews["data"] = json.load(f) or {}
            except Exception:
                logger.warning("reviews.json could not be read", exc_info=True)
                _reviews["data"] = {}
            _reviews["mtime"] = mtime
        return _reviews["data"]


def review_bonus(move):
    """Plan score change for a Real DJ move from its reviews (0 until it has REVIEW_MIN of them)."""
    try:
        if os.environ.get("DJ_BRAIN", "1") == "0":
            return 0.0
        seen = (_load_reviews().get("moves") or {}).get(move)
        if not seen or seen.get("n", 0) < REVIEW_MIN:
            return 0.0
        return max(-1.0, min(0.5, (float(seen["mean"]) - REVIEW_PAR) / 100 * REVIEW_WEIGHT))
    except Exception:
        return 0.0


def grid_fix(meta, keys):
    """`meta` with its first beat moved to where the reviewer heard the song's kicks, when it measured this song on
    this tempo: the grid that made synced decks flam. Moves less than a quarter beat, never the bar."""
    try:
        if os.environ.get("DJ_BRAIN", "1") == "0":
            return meta
        fix = (_load_reviews().get("grids") or {}).get(song_id(keys))
        bpm = float(meta.get("bpm") or 0) * float(meta.get("bpm_scale") or 1.0)
        if not fix or not bpm or abs(float(fix.get("bpm") or 0) - bpm) > 0.005 * bpm:
            return meta
        target, now = float(fix["first_beat"]), float(meta.get("first_beat") or 0.0)
        beat = 60.0 / bpm
        moved = target - now
        moved -= round(moved / beat) * beat          # the same beat, not another one
        if abs(moved) > beat / 4 or abs(moved) < 0.004:
            return meta
        return dict(meta, first_beat=round(now + moved, 4),
                    grid_fix=dict(meta.get("grid_fix") or {}, reviewer_ms=round(moved * 1000, 1)))
    except Exception:
        return meta
