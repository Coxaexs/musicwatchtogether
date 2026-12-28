"""Real DJ: a mode of the booth that performs a set instead of playing a queue.

Auto DJ plays the room's queue in order, each song start to finish, and only
the moment between two songs is clever. Real DJ works the way a club DJ does:

  * It reads each song's structure from its waveform and stems: 8-bar phrases
    with their energy, drums and vocals, which phrases are the big ones
    (chorus / drop), where the intro and breakdowns are.
  * It plays the good part of each song: in a phrase or two before the first
    big section, out after the second one (roughly one to three minutes).
  * It picks the next song from the whole crate (the room's queue), not the
    next in line: tempo the decks can beat-match, a key that fits, and the
    energy the set needs now (warm up, peak, a breather, peak again).
  * It has a repertoire and doesn't repeat itself: long EQ blends, stem
    swaps, mashups (one song's vocal over the other's instrumental), drum
    bridges for clashing keys, loop-roll drops, echo throws, and a tempo ride
    that walks the tempo toward the next song before mixing.
  * It plays the decks while a song runs: an echo throw on the last word of
    a vocal phrase, a short loop roll or filter sweep into a big section, a
    chorus hook stuttered two or three times with the drums cut.
  * With stems on both songs it plans by opportunity rather than by chance:
    it reads where each vocal sings and where the hooks are (half-beat vocal
    map), tries every move at every phrase, and plays the one the songs suit
    best. That includes routines that go back and forth: the new beat under
    the old song, one song's vocal over the other's music, the old song
    coming back, its hook looping into the new song's chorus.

Everything is done by moving the booth's own controls, so the DJ booth page
shows it happening, and a person can grab any control at any time (that
cancels the current transition, like in Auto DJ).
"""

import asyncio
import base64
import os
import logging
import math
import random
import time

import numpy as np

import club
import djbrain
import djmoves
import loops as loop_crate
import mixer
import mixes
import stations
import stems
import words

SR = 48_000                   # dj.SR (dj imports this module, so not from there)

logger = logging.getLogger("MusicBot.RealDJ")

PHRASE = 32                    # beats: 8 bars of 4/4
MIN_PLAY = 60.0                # seconds of each song, at least ...
MAX_PLAY = 170.0               # ... and at most, unless that is before LEAVE_FROM
LEAVE_FROM = 0.66              # no mix out of a song begins before this much of it, so its peak is heard (a skip still may)
TEMPO_MATCH = 0.06             # beat-matchable without a tempo ride
TEMPO_RIDE = 0.15              # beyond this, no blend: a drop or echo out
GUITAR_RIDE_MIN = 0.3          # guitar share of the old song's mix for a guitar ride (as dj.py)
RIDE_MAX = 6.0                 # percent the outgoing song may be pushed
SET_MINUTES = 75.0             # one energy arc (warm-up, peak, breather, peak)
CROWD_DROP_WAIT_S = 20.0       # how long a cheer for a drop waits for its moment

# How much the DJ plays the decks. chill: long blends, few touches. club: a
# touch most phrases, loop rolls and drops with a riser / 808. hype: tricks
# all the time, drops over blends, the odd air horn.
VIBES = {
    "chill": {"flourish": 0.15, "drop_weight": 0.0, "cut": 0.0, "samples": False, "horn": False},
    "club": {"flourish": 0.5, "drop_weight": 1.5, "cut": 0.5, "samples": True, "horn": False},
    "hype": {"flourish": 0.8, "drop_weight": 3.5, "cut": 1.5, "samples": True, "horn": True},
}


# --------------------------------------------------------------------------
# Song structure
# --------------------------------------------------------------------------

def _wave_bands(deck):
    wave = deck.wave or {}
    try:
        return {name: np.frombuffer(base64.b64decode(wave[name]), dtype=np.uint8).astype(np.float32)
                for name in ("low", "mid", "high")}, float(wave.get("rate") or 20)
    except (KeyError, ValueError, TypeError):
        return None, 20.0


def structure(deck):
    """Phrases of a loaded deck and where to play it from and to.

    Cached on the deck; recomputed when its stems arrive (vocals and drums
    then come from the stems instead of the waveform's bands).
    """
    key = (deck.wave_id, deck.stems_status, deck.bpm, _ai(deck), getattr(deck, "_ai_entry", None))
    cached = getattr(deck, "_structure", None)
    if cached and cached[0] == key:
        return cached[1]
    result = _with_brain(deck, _structure(deck))
    deck._structure = (key, result)
    return result


def _ai(deck):
    """Whether this deck's booth has the experimental AI switch on (the booth sets deck.ai)."""
    return bool(getattr(deck, "ai", False))


ENTRY_WEIGHTS = {"safe": 2.0, "energetic": 2.5, "creative": 1.0}
EXIT_WEIGHTS = {"safe": 2.0, "energetic": 2.5, "creative": 1.0}


def leave_floor(deck, count):
    """The first phrase a mix out of this song may begin on: LEAVE_FROM of the song, with a phrase left to mix over."""
    beat = deck.beat_at(deck.duration * LEAVE_FROM)
    return max(0, min(count - 1, int(math.ceil(beat / PHRASE - 1e-6))))


def _with_brain(deck, s):
    """Leave the song at one of Gemini's exit options instead of the built-in spot, when one is trustworthy.

    One option is picked per load and kept (structure() is recomputed when the stems arrive, and the song must not
    change its mind halfway). An option is only used if the song then plays between roughly MIN_PLAY and
    MAX_PLAY; anything else keeps the built-in exit. Never raises.
    """
    if not s or not _ai(deck):
        return s
    try:
        entered = getattr(deck, "_ai_entry", None)         # plan_transition chose where this song comes in
        if entered and entered[0] == deck.wave_id and entered[1] is not None:
            s = dict(s, entry=entered[1], entry_beat=entered[1] * PHRASE)
            floor = s["entry"] + max(2, int(math.ceil(MIN_PLAY / (PHRASE * deck.beat_seconds))))
            if s["exit"] < floor:                              # the built-in exit was for the built-in entry
                s = dict(s, exit=min(len(s["phrases"]), floor), exit_beat=min(len(s["phrases"]), floor) * PHRASE)
        options = djbrain.exits((getattr(deck, "info", None) or {}).get("keys"))
        if not options:
            return s
        phrases, count = s["phrases"], len(s["phrases"])
        start_t = phrases[s["entry"]]["start"]
        usable = []
        for option in options:
            phrase = int(round(deck.beat_at(option["at"]) / PHRASE))
            length = deck.time_of_beat(phrase * PHRASE) - start_t
            if max(s["entry"] + 2, leave_floor(deck, count) + 1) <= phrase <= count and MIN_PLAY * 0.75 <= length <= MAX_PLAY * 1.6:
                usable.append((option, phrase))
        if not usable:
            return s
        chosen = getattr(deck, "_brain_exit", None)
        if not chosen or chosen[0] != deck.wave_id:
            total = sum(EXIT_WEIGHTS.get(o["character"], 1.0) for o, _ in usable)
            pick = random.random() * total
            option, phrase = usable[-1]
            for candidate in usable:
                pick -= EXIT_WEIGHTS.get(candidate[0]["character"], 1.0)
                if pick <= 0:
                    option, phrase = candidate
                    break
            chosen = deck._brain_exit = (deck.wave_id, option["at"])
        for option, phrase in usable:
            if option["at"] == chosen[1]:
                return dict(s, exit=phrase, exit_beat=phrase * PHRASE,
                            brain_exit={"character": option["character"], "styles": option["styles"], "why": option["why"]})
    except Exception:
        logger.debug("Gemini exit options skipped", exc_info=True)
    return s


# --------------------------------------------------------------------------
# The song's own bars and sections (the Colab structure run, djbrain.structure)
# --------------------------------------------------------------------------

#: Where a song's sections start, weighted for lining phrases up with them: a chorus counts double.
_SECTION_WEIGHT = {"chorus": 2.0}


def fit_bars(downbeats):
    """A steady grid through a song's downbeats: (seconds a bar, the first downbeat's time), fitted so stray
    downbeats (a missed or doubled one) don't pull it; None when the song doesn't keep a steady enough tempo
    (fewer than 70% of its downbeats within 70 ms of the grid)."""
    d = np.asarray(sorted(downbeats), np.float64)
    if len(d) < 16:
        return None
    gaps = np.diff(d)
    bar = float(np.median(gaps))
    if bar <= 0.5 or bar > 6.0:
        return None
    index = np.concatenate([[0.0], np.cumsum(np.maximum(1.0, np.round(gaps / bar)))])
    keep = np.ones(len(d), bool)
    for _ in range(3):
        slope, start = np.polyfit(index[keep], d[keep], 1)
        miss = np.abs(d - (start + slope * index))
        keep = miss < max(0.07, 3 * float(np.median(miss)))
    on = float(np.mean(miss < 0.07))
    return (float(slope), float(start)) if on >= 0.7 else None


def aligned_grid(meta, keys):
    """A song's analysis with its beat grid moved onto the song's real bars and phrases, from the structure run.

    * The tempo and the first beat are fitted to the song's downbeats (fit_bars): the analysis's tempo is often a
      few tenths of a percent off, which over a song drifts the grid a beat or two from the music. The analysis's
      beat level stays (a song it counts in half time stays in half time).
    * Beat 0 is then the first beat of a bar, and the grid is moved on by whole bars so that every 32 beats a phrase
      starts where most of the song's sections do (choruses counting double).

    Real DJ counts its phrases, mixes, rolls and drops from beat 0, so they then land on the song's own bar lines.
    Without a steady fit only the bar is put right (bar_phase); without a structure, or with DJ_BRAIN=0, `meta`
    comes back unchanged. The move is noted as "grid_fix". Never raises."""
    try:
        scale = float(meta.get("bpm_scale") or 1.0)
        bpm = float(meta.get("bpm") or 0) * scale
        if not bpm or (meta.get("bpm_confidence") or 0) < 0.15:
            return meta
        downbeats = djbrain.downbeats(keys)
        if len(downbeats) < 8:
            return meta
        fitted = fit_bars(downbeats)
        fix = {}
        if fitted is not None:
            bar, bar0 = fitted
            # The analysis's beats per bar: 4 at its tempo, or 2 / 8 when it counts the song in double / half time.
            per_bar = min((2, 4, 8), key=lambda n: abs(math.log((60.0 * n / bar) / bpm)))
            new_bpm = 60.0 * per_bar / bar
            if abs(math.log(new_bpm / bpm)) > 0.03:
                fitted = None             # a different tempo altogether: leave it to the analysis
        if fitted is not None:
            beat = bar / per_bar
            first = bar0
            fix.update(tempo=round(new_bpm / bpm - 1, 5))
            meta = dict(meta, bpm=round(new_bpm / scale, 4))
            beats_per_bar = per_bar
        else:
            beat = 60.0 / bpm
            first = float(meta.get("first_beat") or 0.0)
            phase = club.bar_phase(downbeats, bpm, first)
            on_grid = sum(1 for d in downbeats if abs((d - first) / beat - round((d - first) / beat)) < 0.25)
            if on_grid < 0.5 * len(downbeats):
                return meta               # a drifting tempo: the grid stays as it was
            first += phase * beat
            fix.update(phase=phase)
            beats_per_bar = 4
        starts = [(s, label) for s, _e, label in (djbrain.structure(keys) or {}).get("segments") or []
                  if label not in ("start", "end") and isinstance(s, (int, float))]
        bars = [(round((s - first) / (beats_per_bar * beat)), _SECTION_WEIGHT.get(label, 1.0)) for s, label in starts]

        per_phrase = max(1, 32 // beats_per_bar)          # bars in Real DJ's 32-beat phrase

        def score(shift):
            return sum(w for n, w in bars if (n - shift) % per_phrase == 0)
        shift = max(range(per_phrase), key=lambda k: score(k) - 0.01 * k)
        if score(shift) < score(0) + 2:
            shift = 0                     # not clearly better than where it is
        first += shift * beats_per_bar * beat
        # The first phrase as early in the song as it can be: whole phrases back while they still start in it.
        phrase = 32 * beat
        while first - phrase >= -beat:
            first -= phrase
        fix.update(bars=shift)
        return dict(meta, first_beat=round(first, 4), grid_fix=fix)
    except Exception:
        logger.debug("Grid alignment skipped", exc_info=True)
        return meta


def _phrase_labels(deck, phrases, phrase_s):
    """Each phrase's section name (the one covering most of it, if it covers 40%), from the structure run, else
    Gemini's sections when the AI switch is on; None for a song with neither."""
    keys = (getattr(deck, "info", None) or {}).get("keys")
    found = djbrain.structure(keys)
    spans = []
    if found:
        spans = [(float(s), float(e), str(label)) for s, e, label in found.get("segments") or []
                 if label not in ("start", "end")]
    elif _ai(deck):
        named = djbrain.sections(keys)
        for i, item in enumerate(named):
            end = named[i + 1]["at"] if i + 1 < len(named) else deck.duration
            spans.append((float(item["at"]), float(end), str(item["label"])))
    if len(spans) < 3:
        return None
    labels = []
    for p in phrases:
        t0, t1 = p["start"], p["start"] + phrase_s
        cover = {}
        for s, e, label in spans:
            overlap = min(t1, e) - max(t0, s)
            if overlap > 0:
                cover[label] = cover.get(label, 0.0) + overlap
        best = max(cover, key=cover.get) if cover else None
        labels.append(best if best and cover[best] >= 0.4 * phrase_s else None)
    return labels


def _structure(deck):
    if not deck.loaded or not deck.bpm:
        return None
    bands, rate = _wave_bands(deck)
    beat = deck.beat_seconds
    phrase_s = PHRASE * beat
    count = int((deck.music_end() - deck.first_beat) // phrase_s)
    if count < 2 or bands is None:
        return None
    phrases = []
    for k in range(count):
        t0 = deck.time_of_beat(k * PHRASE)
        t1 = t0 + phrase_s
        i0, i1 = max(0, int(t0 * rate)), max(1, int(t1 * rate))
        low = float(bands["low"][i0:i1].mean()) if i1 > i0 else 0.0
        mid = float(bands["mid"][i0:i1].mean()) if i1 > i0 else 0.0
        high = float(bands["high"][i0:i1].mean()) if i1 > i0 else 0.0
        vocals = deck.stem_presence("vocals", t0, t1) if deck.has_stems else None
        drums = deck.stem_presence("drums", t0, t1) if deck.has_stems else None
        guitar = deck.stem_presence("guitar", t0, t1) if deck.has_stems else None    # None without guitar
        phrases.append({"beat": k * PHRASE, "start": t0, "energy": low + mid + high,
                        "low": low, "vocals": vocals, "drums": drums, "guitar": guitar})
    peak = max(p["energy"] for p in phrases) or 1.0
    low_peak = max(p["low"] for p in phrases) or 1.0
    for p in phrases:
        p["energy"] /= peak
        p["low"] /= low_peak
        # A beat to mix over: drums from the stems, else the low band.
        p["beat_strength"] = p["drums"] if p["drums"] is not None else p["low"]
    energies = sorted(p["energy"] for p in phrases)
    # The loudest ~30% of phrases, and anything within 12% of the peak.
    cut = max(0.72, min(0.88, energies[int(len(energies) * 0.7)] - 1e-6))
    for p in phrases:
        p["big"] = p["energy"] >= cut
    # A song whose sections are known: its big phrases are its choruses (and drops), not just its loudest.
    labels = _phrase_labels(deck, phrases, phrase_s)
    if labels and any(label in ("chorus", "drop") for label in labels):
        for p, label in zip(phrases, labels):
            p["label"] = label
            p["big"] = label in ("chorus", "drop")
    big = [i for i, p in enumerate(phrases) if p["big"]] or [int(np.argmax([p["energy"] for p in phrases]))]
    first_big = big[0]
    # In: one phrase before the first big one, so the transition builds into it.
    entry = max(0, first_big - 1)
    if phrases[entry]["start"] > deck.duration * 0.5:
        entry = 0
    # Out: after the second big section (a run of big phrases is one section).
    sections, run = [], []
    for i in big:
        if run and i != run[-1] + 1:
            sections.append(run)
            run = []
        run.append(i)
    sections.append(run)
    after = [s for s in sections if s[-1] >= entry]
    exit_phrase = (after[1][-1] if len(after) > 1 else after[0][-1]) + 1
    exit_phrase = min(exit_phrase, count)
    start_t = phrases[entry]["start"]
    end_t = deck.time_of_beat(exit_phrase * PHRASE)
    # Keep each song between MIN_PLAY and MAX_PLAY seconds where it can.
    while end_t - start_t < MIN_PLAY and exit_phrase < count:
        exit_phrase += 1
        end_t = deck.time_of_beat(exit_phrase * PHRASE)
    while end_t - start_t > MAX_PLAY and exit_phrase - 1 > entry + 1:
        exit_phrase -= 1
        end_t = deck.time_of_beat(exit_phrase * PHRASE)
    exit_phrase = max(exit_phrase, leave_floor(deck, count) + 1)
    return {"phrases": phrases, "big": big, "entry": entry, "exit": exit_phrase,
            "entry_beat": entry * PHRASE, "exit_beat": exit_phrase * PHRASE,
            "first_big_beat": first_big * PHRASE}


def _ai_entry(inn, style, rng):
    """Seconds into the incoming song to start from, from Gemini's entry options, or None for the built-in cue.

    The built-in cue is "just before the first big section", which is Gemini's "energetic" entry, so that one stays
    the default; the AI adds the song's clean intro ("safe") and "creative" spots. One choice per load is kept, and
    the song's play window (structure) follows it. Never raises.
    """
    try:
        pick = getattr(inn, "_ai_entry", None)
        if not pick or pick[0] != inn.wave_id:
            options = djbrain.entries((getattr(inn, "info", None) or {}).get("keys"))
            usable = []
            for option in options:
                if option["character"] == "energetic":
                    continue
                if inn.duration - option["at"] < MIN_PLAY * 1.3 or option["at"] > inn.duration * 0.6:
                    continue
                weight = ENTRY_WEIGHTS.get(option["character"], 1.0) * (2.0 if style in option["styles"] else 1.0)
                usable.append((option, weight))
            total = sum(w for _, w in usable) + ENTRY_WEIGHTS["energetic"]      # the built-in cue competes too
            choice = None
            point = rng.random() * total
            for option, weight in usable:
                point -= weight
                if point <= 0:
                    choice = option
                    break
            if choice is None:
                inn._ai_entry = (inn.wave_id, None, None)
            else:
                beat = int(round(inn.beat_at(choice["at"]) / 4)) * 4
                inn._ai_entry = (inn.wave_id, int(round(beat / PHRASE)), round(inn.time_of_beat(beat), 3))
            pick = inn._ai_entry
        return pick[2]
    except Exception:
        logger.debug("Gemini entry options skipped", exc_info=True)
        return None


def _ai_hook(m, low, high):
    """A hook Gemini marked between beats `low` and `high`, shaped like find_hooks() entries, or None."""
    try:
        for hook in djbrain.hooks((getattr(m, "info", None) or {}).get("keys")):
            beat = m.beat_at(hook["at"])
            if low <= beat <= high:
                return {"beat": int(round(beat)), "length": 2, "time": hook["at"], "score": 1.0}
    except Exception:
        pass
    return None


def _suggested_touches(m, boundary):
    """Kinds of touch Gemini put in the 8 beats up to this phrase end (and just after), or an empty set."""
    try:
        if not _ai(m):
            return set()
        keys = (getattr(m, "info", None) or {}).get("keys")
        return {x["type"] for x in djbrain.moves(keys, m.time_of_beat(boundary - 8), m.time_of_beat(boundary + 1))}
    except Exception:
        return set()


# --------------------------------------------------------------------------
# Choosing the next song
# --------------------------------------------------------------------------

def energy_target(minutes):
    """Where the set's energy should be: warm up, peak, a breather, peak again."""
    t = (minutes % SET_MINUTES) / SET_MINUTES
    return 0.5 + 0.32 * math.sin(math.pi * min(1.0, t * 1.6)) * (0.75 if 0.62 < t < 0.75 else 1.0)


def _artist(item):
    artist = (item.get("artist") or "").strip().lower()
    if artist:
        return artist
    title = (item.get("title") or "").lower()
    return title.split(" - ", 1)[0].strip() if " - " in title else ""


def score_candidate(meta, out_meta, target, recent_artists):
    """Lower is better. meta / out_meta: analysis dicts (bpm, camelot, energy)."""
    if not meta or not meta.get("bpm"):
        return 4.0
    ratio = mixer.tempo_ratio(out_meta.get("live_bpm") or out_meta.get("bpm"), meta.get("bpm"))
    gap = abs(math.log(ratio)) if ratio else 0.3
    tempo = gap * 6 if gap <= TEMPO_MATCH else 0.6 + gap * 8 if gap <= TEMPO_RIDE else 2.5
    steps = mixer.key_distance(out_meta.get("camelot"), meta.get("camelot"))
    key = (0.0, 0.15, 0.7)[steps] if steps < 3 else 1.1
    mood = abs((meta.get("energy") or 0.5) - target) * 2.2
    return tempo + key + mood


def sound_similarity(out, inn):
    """How alike two loaded decks sound (djbrain cosine; random pair ~0.5), or None when the brain has no opinion."""
    if not _ai(out):
        return None
    return djbrain.similarity((getattr(out, "info", None) or {}).get("keys"), (getattr(inn, "info", None) or {}).get("keys"))


#: How much a mix that is ready for these two songs speaks for playing them in a row. About what one step of energy or a
#: near key is worth: it decides between songs that fit, and does not drag in one that doesn't.
READY_BONUS = 0.45


def pick_next(items, out_deck, minutes, history, rng=random, lift=0.0, station=None):
    """Index of the crate item to play next (or None for an empty crate).

    lift: how far the crowd moves the set's energy target (club.CROWD_LIFT at most).
    station: the mood station the set plays to (stations.py): its songs first, and the set's energy arc around
    the station's own energy (a sad night stays low, a party high).
    """
    if not items:
        return None
    # /playnext is forced: someone asked for it next, so it is not a candidate to score.
    forced = next((index for index, item in enumerate(items[:100]) if item.get("next")), None)
    if forced is not None:
        return forced
    out_meta = dict(out_deck.meta or {}, live_bpm=out_deck.live_bpm()) if out_deck else {}
    out_keys = (getattr(out_deck, "info", None) or {}).get("keys") if out_deck and _ai(out_deck) else None
    centre = stations.STATIONS[station]["energy"] - 0.5 if station in stations.STATIONS else 0.0
    target = min(0.95, max(0.1, energy_target(minutes) * (0.6 if station else 1.0) + (0.2 if station else 0.0) + centre + lift))
    played = {(h.get("title") or "").lower() for h in history[:40]}
    ready = mixes.followers(getattr(out_deck, "info", None)) if out_deck else set()
    recent = [(h.get("artist") or "").lower() for h in history[:2]]
    best = None
    for index, item in enumerate(items[:100]):
        if (item.get("title") or "").lower() in played:
            continue
        meta = mixer.cache.get(*[k for k in item.get("keys") or [] if k])
        score = score_candidate(meta, out_meta, target, recent) if out_meta.get("bpm") else (
            abs(((meta or {}).get("energy") or 0.5) - target))
        if _artist(item) and _artist(item) in recent:
            score += 0.8
        if stems.enabled() and stems.lookup(item.get("keys") or []):
            score -= 0.25           # stems ready: the fancy transitions are possible
        if ready and mixes.song_id(item) in ready:
            score -= READY_BONUS    # a mix for these two is there already: drawn by someone, or practised on Oracle
        if station:
            score += stations.score(item.get("keys"), station)
        if out_keys:                # offline analysis: songs that sound like what is playing flow better
            score += djbrain.vibe_bonus(djbrain.similarity(out_keys, item.get("keys")))
        score += index * 0.004 + rng.random() * 0.15   # a hint of the queue's order, a hint of chance
        if best is None or score < best[0]:
            best = (score, index)
    if best is None:                # everything was played already
        return 0
    return best[1]


# --------------------------------------------------------------------------
# Planning a transition
# --------------------------------------------------------------------------

def cold_open(deck):
    """A song's opening before its beat comes in, when it is worth hearing on its own.

    Some songs open on a line or a figure everyone knows, a bar or so before the drums ("It's
    Britney, bitch"). A blend buries it and a cue further in skips it. This finds it from the
    stems: the first beat from which the drums stay, and what plays before it.

    {"drum_beat": the beat the drums land on, "beats": the opening's length in whole beats,
    "sung": whether it is a vocal}, or None: no stems or grid, drums from the first beat, an
    opening over two bars long (an intro to mix into, not a tag), or one too quiet to matter.
    Cached on the deck.
    """
    if not deck.has_stems or not deck.bpm:
        return None
    key = (deck.wave_id, deck.bpm, deck.first_beat, id(deck.stems))
    cached = getattr(deck, "_cold_open", None)
    if cached and cached[0] == key:
        return cached[1]
    result = _cold_open(deck)
    deck._cold_open = (key, result)
    return result


def _cold_open(deck):
    beat = deck.beat_seconds
    total = min(len(deck.audio), deck.stems.shape[1])
    di, vi = stems.NAMES.index("drums"), stems.NAMES.index("vocals")

    def rms(source, t0, t1):
        a, b = int(max(0.0, t0) * SR), min(total, int(max(0.0, t1) * SR))
        if b - a < 96:
            return 0.0
        x = source[a:b:24].astype(np.float32)
        return float(np.sqrt((x * x).mean()))

    # A kick sits a little ahead of the grid's beat more often than behind it.
    def drums_on(b):
        return rms(deck.stems[di], deck.time_of_beat(b) - 0.2 * beat, deck.time_of_beat(b) + 0.8 * beat)

    last = int(deck.beat_at(deck.music_end()))
    if last < 96:
        return None
    usual = float(np.median([drums_on(b) for b in range(32, min(last, 160))]))
    mix_usual = float(np.median([rms(deck.audio, deck.time_of_beat(b), deck.time_of_beat(b + 1))
                                 for b in range(32, min(last, 160))]))
    if usual <= 0 or mix_usual <= 0:
        return None
    start = max(0.0, float(deck.meta.get("music_start") or 0.0))
    first = int(math.floor(deck.beat_at(start)))
    drum_beat = next((b for b in range(first, first + 14)
                      if all(drums_on(k) >= 0.35 * usual for k in range(b, b + 4))), None)
    if drum_beat is None:
        return None
    lands = deck.time_of_beat(drum_beat) - 0.2 * beat
    length = (lands - start) / beat
    if length < 0.75 or length > 8.5:
        return None
    heard = rms(deck.audio, start, lands)
    if heard < 0.12 * mix_usual:
        return None
    sung = rms(deck.stems[vi], start, lands) >= 0.45 * heard
    if not sung and length > 4.5:
        return None
    return {"drum_beat": drum_beat, "beats": int(math.ceil(length - 0.1)), "sung": bool(sung)}


def top_entry(deck):
    """(cue in seconds, gap in beats, beats into the gap the song starts) for playing `deck` from the top.

    The gap is a bar, or two for an opening longer than a bar; the song's drums land when it is up. The
    cue is on the song's grid, a whole number of beats before the drums; an opening shorter than the gap
    starts that much into it. A song without an opening to hear starts on its cue with a bar's gap."""
    opening = cold_open(deck)
    if not opening or not deck.bpm:
        return deck.cue, 4, 0
    gap = 4 if opening["beats"] <= 4 else 8
    cue_beat = opening["drum_beat"] - gap
    at = max(cue_beat, int(math.ceil(deck.beat_at(0.0) - 1e-6)))
    return deck.time_of_beat(at), gap, at - cue_beat


class Plan:
    def __init__(self, style, beats, start_beat, in_cue, ride=0.0, why=""):
        self.script = None             # keyframes, for a routine
        self.label = None              # what the booth shows, for a routine
        self.move = style              # the move's name (routines: trade / tease)
        self.hooks = []                # (beat, length, repeats, word start s) on the old deck, to loop
        self.style = style
        self.beats = beats
        self.start_beat = start_beat   # on the outgoing deck
        self.in_cue = in_cue           # seconds into the incoming song
        self.ride = ride               # outgoing pitch (%) to walk to before mixing
        self.why = why
        self.loops = []                # borrowed parts to play over the mix (_loop_spec)
        self.made = None               # a change prepared as sound (djmoves.prepare_change)
        self.saved = None              # a mix from the mix editor (dj.saved_mix), played as drawn
        self.gap = None                # from the top: beats the old song is cut before the new beat lands
        self.in_delay = 0              # ... and beats into them the new song starts

    def json(self):
        return {"style": self.style, "beats": self.beats, "start_beat": self.start_beat, "gap": self.gap,
                "in_cue": round(self.in_cue, 2), "ride": round(self.ride, 2), "why": self.why,
                "label": self.label, "move": self.move,
                "hooks": [{"beat": b, "length": l, "repeats": r, "time": t} for b, l, r, t in self.hooks],
                "loops": [{"part": x["part"], "title": x.get("title"), "shift": x.get("shift")} for x in self.loops]}


DROP_STYLES = ("loop_roll", "echo", "cut", "top")

#: Minimum kick-to-beat steadiness (from beatgrid.refine) required for long beat-matched overlaps.
#: Live/breathing tracks sit below this and sound much better with clean drops/echo/filter cuts.
GRID_STEADY_MIN = 3.5


def steady_grid(deck):
    """Whether `deck` keeps a steady enough tempo for long beat-matched blends."""
    meta = getattr(deck, "meta", None) or {}
    steady = meta.get("grid_steady")
    if steady is not None:
        return float(steady) >= GRID_STEADY_MIN
    conf = meta.get("bpm_confidence")
    if conf is not None and float(conf) < 0.15:
        return False
    return True


def choose_style(out, inn, so, si, last_styles, rng=random, vibe="club"):
    """A style from the repertoire, from compatibility, energy, stems and vibe."""
    v = VIBES.get(vibe, VIBES["club"])
    ratio = mixer.tempo_ratio(out.live_bpm(), inn.bpm)
    gap = abs(math.log(ratio)) if ratio else 1.0
    keys_ok = mixer.key_distance(out.meta.get("camelot"), inn.meta.get("camelot")) <= 1
    both_stems = out.has_stems and inn.has_stems
    both_steady = steady_grid(out) and steady_grid(inn)
    e_out = out.meta.get("energy") or 0.5
    e_in = inn.meta.get("energy") or 0.5
    options = []
    if gap > TEMPO_RIDE or not both_steady:
        options = [("echo", 3), ("loop_roll", 2), ("filter", 2), ("spinback", 1), ("brake", 1)]
        if e_in > e_out + 0.15:
            options = [("loop_roll", 4), ("echo", 2), ("cut", 1)]
    elif not keys_ok:
        options = [("drum_bridge", 5)] if both_stems else []
        options += [("filter", 3), ("echo", 2), ("loop_roll", 2 if e_in > e_out else 1)]
    else:
        if both_stems:
            vocal_out = None
            if so:
                tail = [p for p in so["phrases"] if so["exit_beat"] - 2 * PHRASE <= p["beat"] < so["exit_beat"]]
                vocal_out = max((p["vocals"] or 0) for p in tail) if tail else None
            options += [("stem_swap", 4), ("mashup", 3 if vocal_out and vocal_out > 0.25 else 1),
                        ("acapella", 2 if vocal_out and vocal_out > 0.3 else 0)]
            if out.extra is not None and so:
                tail = [p for p in so["phrases"] if so["exit_beat"] - 2 * PHRASE <= p["beat"] < so["exit_beat"]]
                riff = max((p.get("guitar") or 0) for p in tail) if tail else 0
                options += [("guitar_ride", 3 if riff >= GUITAR_RIDE_MIN else 0)]
        options += [("blend", 3), ("fade", 1 if vibe == "chill" else 0.5)]
        if e_in > e_out + 0.2:
            options += [("loop_roll", 2), ("filter", 2)]
        # Club and hype: drop the next song's big moment in, not just blend.
        if e_in >= 0.45:
            options += [("loop_roll", v["drop_weight"]), ("cut", v["cut"]),
                        ("echo", v["drop_weight"] * 0.4)]
    brain_exit = (so or {}).get("brain_exit")
    if brain_exit:                                       # Gemini's suggestion for the exit it chose
        boost = {style: 3.0 if rank == 0 else 1.8 for rank, style in enumerate(brain_exit["styles"][:2])}
        options = [(s, w * boost.get(s, 1.0)) for s, w in options]
    sim = sound_similarity(out, inn)
    if sim is not None and sim >= djbrain.SIM_HIGH:       # sounds alike: long blends and swaps sit well
        options = [(s, w * (1.4 if s in ("blend", "stem_swap", "mashup", "fade") else 1.0)) for s, w in options]
    elif sim is not None and sim <= djbrain.SIM_LOW:      # a different world: make the change an event
        options = [(s, w * (1.5 if s in DROP_STYLES else 0.7 if s in ("blend", "fade") else 1.0)) for s, w in options]
    if vibe == "chill":
        options = [(s, w * (0.3 if s in ("loop_roll", "cut", "spinback", "brake") else 1.0))
                   for s, w in options]
    options = [(s, w) for s, w in options if w > 0]
    # Variety: what the last two transitions were weighs less.
    weighted = [(s, w * (0.25 if s in last_styles[-2:] else 1.0)) for s, w in options]
    total = sum(w for _, w in weighted)
    pick = rng.random() * total
    for style, weight in weighted:
        pick -= weight
        if pick <= 0:
            return style, gap
    return weighted[-1][0], gap


def plan_transition(out, inn, current_beat, last_styles, rng=random, vibe="club"):
    from dj import CUSTOM, saved_mix
    saved = saved_mix(out, inn)
    if saved:
        # These two songs have a mix someone drew in the mix editor: that one is played.
        plan = Plan(CUSTOM, saved["mix"]["beats"], saved["start_beat"], saved["cue"],
                    why="the mix saved for these two songs")
        plan.label, plan.move, plan.saved = "Your mix", "custom", saved
        return plan
    if out.has_stems and inn.has_stems:
        plan = plan_with_stems(out, inn, current_beat, last_styles, rng, vibe)
        if plan:
            return plan
    from dj import STYLES
    so, si = structure(out), structure(inn)
    style, gap = choose_style(out, inn, so, si, last_styles, rng, vibe)
    beats = STYLES[style][1]
    if style in ("echo", "cut", "brake", "spinback"):
        beats = 8 if style == "echo" else STYLES[style][1]
    # Where the new song comes in: blends build into its first big section;
    # drops land right on it.
    if si:
        target = si["first_big_beat"] if style in DROP_STYLES + ("brake", "spinback") else max(
            0, si["first_big_beat"] - beats)
        target = (target // 4) * 4
        in_cue = inn.time_of_beat(target)
        if in_cue > inn.duration * 0.5 or in_cue < 0:
            in_cue = inn.cue
    else:
        in_cue = inn.cue
    ai_cue = _ai_entry(inn, style, rng) if si and _ai(inn) else None
    if ai_cue is not None:
        in_cue = ai_cue
    # Where the old song goes out: ending at its planned exit phrase.
    if so:
        exit_beat = so["exit_beat"]
        tail = beats if style not in ("echo", "cut", "brake", "spinback") else 0
        start = max(exit_beat - tail, leave_floor(out, len(so["phrases"])) * PHRASE)
        start = math.floor(start / 8) * 8
    else:
        end_beat = out.beat_at(out.music_end())
        start = math.floor((end_beat - beats) / 8) * 8
    if start <= current_beat + 4:
        start = math.ceil((current_beat + 8) / 8) * 8
    ride = 0.0
    if TEMPO_MATCH < gap <= TEMPO_RIDE and style not in DROP_STYLES + ("brake", "spinback"):
        # Walk the outgoing song part of the way so sync covers the rest.
        want = (inn.bpm / (out.bpm or inn.bpm))
        factor = min((0.5, 1.0, 2.0), key=lambda f: abs(math.log(want * f)))
        needed = (want * factor - 1) * 100
        ride = max(-RIDE_MAX, min(RIDE_MAX, needed * 0.6))
    why = f"{style}: tempo gap {gap * 100:.0f}%, keys {out.meta.get('camelot')}→{inn.meta.get('camelot')}"
    sim = sound_similarity(out, inn)
    if sim is not None:
        why += f", sound {sim:.2f}"
    return Plan(style, beats, start, in_cue, ride, why)


# --------------------------------------------------------------------------
# Where the words are: a half-beat map from the stems, and the hooks
# --------------------------------------------------------------------------

def beat_profile(deck):
    """Vocal, drum and mix loudness every half beat, from the stems.

    {"vocals", "drums", "mix"}: float arrays, index i = beat i / 2, each scaled
    so its loud end (95th percentile) is 1, and "raw": the unscaled RMS of
    every part (drums, bass, vocals, other, mix, plus guitar and piano when the
    song has them) for predicting how loud a mix of the two songs will be. None without stems or a beat grid. Cached
    on the deck.
    """
    if not deck.has_stems or not deck.bpm:
        return None
    key = (deck.wave_id, deck.bpm, deck.first_beat, id(deck.stems), id(deck.extra))
    cached = getattr(deck, "_beat_profile", None)
    if cached and cached[0] == key:
        return cached[1]
    half = deck.beat_seconds / 2
    count = int((deck.music_end() - deck.first_beat) / half)
    if count < 32:
        return None
    vi, di, bi = (stems.NAMES.index(n) for n in ("vocals", "drums", "bass"))
    step = 24                          # 2 kHz is plenty for loudness
    total = min(len(deck.audio), deck.stems.shape[1])
    vocals = np.zeros(count, np.float32)
    drums = np.zeros(count, np.float32)
    bass = np.zeros(count, np.float32)
    mix = np.zeros(count, np.float32)
    extra = deck.extra
    guitar = np.zeros(count, np.float32) if extra is not None else None
    piano = np.zeros(count, np.float32) if extra is not None else None
    for i in range(count):
        a = int(max(0.0, deck.time_of_beat(i / 2)) * SR)
        b = min(total, a + int(half * SR))
        if b - a < step * 4:
            continue
        parts = [(vocals, deck.stems[vi, a:b:step]), (drums, deck.stems[di, a:b:step]),
                 (bass, deck.stems[bi, a:b:step]), (mix, deck.audio[a:b:step])]
        if extra is not None:
            parts += [(guitar, extra[0, a:b:step]), (piano, extra[1, a:b:step])]
        for out, source in parts:
            x = source.astype(np.float32)
            out[i] = float(np.sqrt((x * x).mean()))
    # "Other" isn't stored: what's left of the mix (parts taken as unrelated).
    rest = mix ** 2 - drums ** 2 - bass ** 2 - vocals ** 2
    if extra is not None:
        rest = rest - guitar ** 2 - piano ** 2
    other = np.sqrt(np.maximum(0.0, rest))
    result = {"raw": {"drums": drums, "bass": bass, "vocals": vocals, "other": other, "mix": mix}}
    if extra is not None:
        result["raw"].update(guitar=guitar, piano=piano)
    for name, values in (("vocals", vocals), ("drums", drums), ("mix", mix)):
        loud = float(np.percentile(values, 95)) if values.any() else 0.0
        result[name] = np.clip(values / loud, 0.0, 1.5) if loud > 0 else values
    deck._beat_profile = (key, result)
    return result


def find_hooks(deck, s=None):
    """The words worth repeating: strong vocal entries after a breath.

    A hook starts on a beat (an even half-beat) where the vocal comes in loud
    right after a dip, scored up in big sections, on the bar's one, and in
    louder phrases. "time" is where the word itself starts (from the stem, not
    the grid) and length is 1 beat for a single word, 2 for a line. Best
    first, at least 8 beats apart: [{"beat", "time", "length", "score"}].
    """
    s = s or structure(deck)
    prof = beat_profile(deck)
    if not s or prof is None:
        return []
    spans = lyric_spans(deck)
    key = (deck.wave_id, deck.bpm, deck.first_beat, id(deck.stems), spans is not None)
    cached = getattr(deck, "_hooks", None)
    if cached and cached[0] == key:
        return [dict(h) for h in cached[1]]
    v = prof["vocals"]
    phrases = s["phrases"]
    found = []
    for i in range(4, len(v) - 4, 2):
        beat = i // 2
        level = float(v[i])
        before = float(min(v[i - 1], v[i - 2]))
        onset = level - before
        if level < 0.55 or onset < 0.25:
            continue
        phrase = phrases[beat // PHRASE] if beat // PHRASE < len(phrases) else None
        if phrase is None:
            continue
        weight = 1.0 + (0.6 if phrase["big"] else 0.0) + 0.3 * phrase["energy"] + (0.25 if beat % 4 == 0 else 0.0)
        if spans:
            # FOLLOW LYRICS: a line that starts here is a better hook than a word in the middle of one.
            t = deck.time_of_beat(beat)
            if any(abs(a - t) <= 0.5 * deck.beat_seconds for a, _ in spans[0]):
                weight += 0.4
        found.append({"beat": beat, "score": round(level * onset * weight, 4)})
    found.sort(key=lambda h: -h["score"])
    picked = []
    for hook in found:
        if all(abs(hook["beat"] - other["beat"]) >= 8 for other in picked):
            # Where the word really starts, and whether it's one word or a line.
            start, sung = _word(deck, hook["beat"])
            hook["time"] = round(start, 3)
            hook["length"] = 1 if sung < 0.85 * deck.beat_seconds else 2
            if spans:
                _fit_hook_to_words(deck, hook, spans)
            picked.append(hook)
        if len(picked) >= 16:
            break
    deck._hooks = (key, picked)
    return [dict(h) for h in picked]


def _fit_hook_to_words(deck, hook, spans):
    """FOLLOW LYRICS: a hook loop starts on the sung word's own start and is 1 or 2 beats long, whichever
    ends between words (best: at the end of the line), so the repeat never chops a word in two."""
    bs = deck.beat_seconds
    near = [a for a, _ in spans[1] if abs(a - hook["time"]) <= 0.3 * bs]
    if near:
        hook["time"] = round(min(near, key=lambda a: abs(a - hook["time"])), 3)
    end_of_line = line_end_after(spans, hook["time"], 0.3 * bs)

    def cost(length):
        end = hook["time"] + length * bs
        clean = mid_line(spans, end)
        # Ending just after the line is sung through is the cleanest loop there is.
        bonus = -0.5 if end_of_line is not None and end_of_line - 0.05 <= end <= end_of_line + 0.5 * bs else 0.0
        return clean + bonus + (0.1 if length != hook["length"] else 0.0)

    hook["length"] = min((1, 2), key=cost)


def _word(deck, beat):
    """(start in seconds, sung length in seconds) of the word nearest `beat`,
    from the vocal stem at 10 ms: the first rise through 30% of the local peak
    within half a beat of the grid beat, and how long it holds above that.
    The analysed beat grid can be a little off; the word's own start isn't."""
    vi = stems.NAMES.index("vocals")
    bs = deck.beat_seconds
    t0 = max(0.0, deck.time_of_beat(beat - 0.5))
    a = int(t0 * SR)
    b = min(deck.stems.shape[1], int(deck.time_of_beat(beat + 2.5) * SR))
    hop = SR // 100
    x = deck.stems[vi, a:b, 0].astype(np.float32)
    frames = len(x) // hop
    if frames < 8:
        return deck.time_of_beat(beat), bs
    env = np.sqrt((x[: frames * hop].reshape(frames, hop) ** 2).mean(axis=1))
    near = env[: int(2 * bs / 0.01)]
    threshold = 0.3 * float(near.max()) if near.size else 0.0
    if threshold <= 0:
        return deck.time_of_beat(beat), bs
    # The onset is the sharpest rise within half a beat of the grid beat (the
    # biggest jump over the 50 ms before it), whether the word comes out of
    # silence or out of a hum; it starts where that rise crosses 30% of the way up.
    last = min(frames - 1, int(bs / 0.01) + 1)
    if last <= 6:
        return deck.time_of_beat(beat), bs
    rises = [(float(env[k] - env[k - 5:k].min()), k) for k in range(5, last)]
    rise, peak_at = max(rises)
    floor = float(env[peak_at - 5:peak_at].min())
    if rise < 0.5 * (float(near.max()) - floor) or rise <= 0:
        return deck.time_of_beat(beat), bs
    onset = next(k for k in range(peak_at - 5, peak_at + 1) if env[k] >= floor + 0.3 * rise)
    threshold = max(threshold, floor + 0.3 * rise)
    end, quiet = onset + 3, 0
    while end < frames:
        quiet = quiet + 1 if env[end] < threshold else 0
        if quiet >= 5:
            end -= 4
            break
        end += 1
    return t0 + onset * 0.01, (end - onset) * 0.01


def _hook_in(hooks, lo, hi):
    """The best hook starting in [lo, hi) deck beats, or None."""
    inside = [h for h in hooks if lo <= h["beat"] < hi]
    return max(inside, key=lambda h: h["score"]) if inside else None


def vocal_coverage(prof, beat0, beat1, threshold=0.35):
    """How much of [beat0, beat1) someone is singing (0..1), from the half-beat map."""
    if prof is None:
        return 0.0
    v = prof["vocals"][max(0, int(beat0 * 2)):max(0, int(beat1 * 2))]
    return float((v > threshold).mean()) if len(v) else 0.0


def predicted_drop(script, beats, prof_out, prof_in, start_beat, cue_beat):
    """How far (dB, ≤ 0) a routine's quietest beat falls below what the old
    song was playing just before it, predicted from both songs' stem levels,
    the script's stem gains and the crossfader. Hook loops are left out (they
    repeat a sung word, so they only ever fill)."""
    raw_o, raw_i = prof_out["raw"], prof_in["raw"]
    before = raw_o["mix"][max(0, (start_beat - PHRASE) * 2):start_beat * 2]
    reference = float(np.median(before)) if len(before) else float(np.median(raw_o["mix"]))
    if reference <= 0:
        return 0.0
    levels = []
    for j in range(int(beats * 2)):
        values = dj_script_at(script, j / 2)
        q = values["xf"]
        g_out, g_in = math.cos(q * math.pi / 2), math.sin(q * math.pi / 2)
        io, ii = start_beat * 2 + j, cue_beat * 2 + j
        power = 0.0
        for raw, index, gain, side in ((raw_o, io, g_out, "out."), (raw_i, ii, g_in, "in.")):
            if 0 <= index < len(raw["mix"]):
                for stem in ("drums", "bass", "vocals", "other", "guitar", "piano"):
                    if stem not in raw:
                        continue          # no separate guitar / piano: they're in "other"
                    level = values.get(side + stem, values[side + "other"])
                    power += (gain * level * float(raw[stem][index])) ** 2
        levels.append(math.sqrt(power))
    if len(levels) < 2:
        return 0.0
    # A beat at a time: a single quiet half-beat (a breath) is fine.
    beat_levels = np.convolve(np.array(levels), np.ones(2) / 2, mode="valid")
    worst = float(beat_levels.min())
    return min(0.0, 20 * math.log10(max(worst, 1e-6) / reference))


#: Reject stem transitions whose predicted quietest beat drops further than this (dB) below the outgoing song.
MAX_PREDICTED_DROP = -7.5


def loudness_score(drop):
    """Score for a predicted dip: smooth down to -3 dB, then penalized per dB; real holes are rejected before this."""
    return 0.18 * min(0.0, drop + 3.0)


def level_jump_penalty(prof_out, prof_in, start_beat, cue_beat, overlap_beats, out_trim=0.0, in_trim=0.0):
    """Penalty (≤ 0) when the incoming song's landing section is far quieter or louder than the outgoing song's
    section before the mix (> 4 dB difference after deck trim)."""
    if not prof_out or not prof_in:
        return 0.0
    raw_o, raw_i = prof_out["raw"]["mix"], prof_in["raw"]["mix"]
    before = raw_o[max(0, (start_beat - PHRASE) * 2):start_beat * 2]
    land = (cue_beat + overlap_beats) * 2
    after = raw_i[max(0, land):land + PHRASE * 2]
    if not len(before) or not len(after):
        return 0.0
    ref_o = float(np.median(before)) * (10 ** (out_trim / 20))
    ref_i = float(np.median(after)) * (10 ** (in_trim / 20))
    if ref_o <= 1e-6 or ref_i <= 1e-6:
        return 0.0
    jump = abs(20 * math.log10(ref_i / ref_o))
    return -0.12 * max(0.0, jump - 4.0)


def dj_script_at(script, beat):
    from dj import script_at
    return script_at(script, beat)


# --------------------------------------------------------------------------
# Routines: scripted back and forth between the two songs (dj.ROUTINE)
# --------------------------------------------------------------------------

def _frame(at, ramp, **values):
    """A keyframe; out_drums=0 sets "out.drums"."""
    return {"at": at, "ramp": ramp, "set": {k.replace("_", ".", 1): v for k, v in values.items()}}


ALL_IN_OFF = dict(in_drums=0.0, in_bass=0.0, in_other=0.0, in_vocals=0.0)
ALL_OUT_ON = dict(out_drums=1.0, out_bass=1.0, out_other=1.0, out_vocals=1.0)


def trade_script(variant, acappella_at=None):
    """Back and forth over three phrases, landing the new song on the fourth.

      phrase 1  the new song's drums take over under the old song
      phrase 2  "out": the old vocal rides the new song's music
                "in":  the new vocal rides the old song's music
      phrase 3  the old song comes back on its own, then builds into the new
                song: from `acappella_at` (the bar of its hook, which the
                plan loops) it goes a cappella over the new drums and bass
                while the new music rises. Without a hook to sing, the two
                songs' music layer instead (drums and bass handed over first).
      phrase 4  the new song lands whole, the old one is gone

    Beats are from the start of the routine. While the old song plays alone the
    crossfader is all the way over to it, so it doesn't lose 3 dB.
    """
    P = PHRASE
    frames = [_frame(0, 2, xf=0.5, in_drums=1.0, out_drums=0.0)]
    if variant == "out":
        frames.append(_frame(P - 1, 1, in_bass=1.0, in_other=1.0, out_bass=0.0, out_other=0.0))
    else:
        frames.append(_frame(P - 1, 1, in_vocals=1.0, out_vocals=0.0))
    frames.append(_frame(2 * P - 1, 1, xf=0.0, **ALL_OUT_ON, **ALL_IN_OFF))
    if acappella_at is not None:
        build = int(acappella_at)
        frames += [
            _frame(build - 1, 1, xf=0.5, out_drums=0.0, out_bass=0.0, out_other=0.0,
                   in_drums=1.0, in_bass=1.0, in_other=0.35),
            _frame(build, max(2, 3 * P - 2 - build), in_other=0.8),
        ]
    else:
        build = 2 * P + 16
        frames += [
            _frame(build - 1, 1, xf=0.5, out_drums=0.0, out_bass=0.0, in_drums=1.0, in_bass=1.0),
            _frame(build, 12, in_other=0.6, out_other=0.5),
        ]
    frames += [
        _frame(3 * P - 1, 1, in_other=1.0, in_vocals=1.0, out_vocals=0.0, out_other=0.0),
        _frame(3 * P, 2, xf=1.0),
    ]
    return frames, 3 * P + 2


def tease_script(clash, acappella_at=16):
    """A hook tease over one phrase: the new drums come in, then from the bar of
    the old song's hook (which the plan loops) it goes a cappella over them,
    and the new song drops whole on the next phrase. With clashing keys only
    the new drums play under the vocal."""
    P = PHRASE
    at = int(acappella_at)
    frames = [
        _frame(0, 2, xf=0.5, in_drums=1.0, out_drums=0.0),
        _frame(at - 1, 1, out_bass=0.0, out_other=0.0, in_bass=0.0 if clash else 1.0,
               in_other=0.0 if clash else 0.35),
    ]
    if not clash:
        frames.append(_frame(at, max(2, P - 2 - at), in_other=0.8))
    frames += [
        _frame(P - 1, 1, in_bass=1.0, in_other=1.0, in_vocals=1.0, out_vocals=0.0),
        _frame(P, 2, xf=1.0),
    ]
    return frames, P + 2


def classic_script(style, beats):
    """The classic stem moves (dj.py's mashup, stem swap, a cappella and drum
    bridge) as keyframes, for predicting how loud they'll be. They mirror the
    engine's curves: each (start, width) there is (at, ramp) here."""
    B = beats

    def f(start, width, **values):
        return _frame(start * B, width * B, **values)
    if style == "mashup":
        frames = [f(0, 0.2, xf=0.5), f(0, 0.12, in_drums=1.0), f(0.06, 0.15, in_other=1.0),
                  f(0.18, 0.15, out_other=0.0), f(0.22, 0.1, out_drums=0.0),
                  f(0.25, 0.03, in_bass=1.0, out_bass=0.0), f(0.8, 0.1, out_vocals=0.0),
                  f(0.86, 0.1, in_vocals=1.0), f(0.9, 0.1, xf=1.0)]
    elif style == "stem_swap":
        frames = [f(0, 0.06, xf=0.5), f(0, 0.2, in_drums=1.0), f(0.2, 0.25, out_vocals=0.0),
                  f(0.25, 0.2, in_other=1.0), f(0.48, 0.04, in_bass=1.0, out_bass=0.0),
                  f(0.55, 0.25, out_other=0.0), f(0.7, 0.2, out_drums=0.0),
                  f(0.75, 0.15, in_vocals=1.0), f(0.9, 0.1, xf=1.0)]
    elif style == "acapella":
        frames = [f(0, 0, in_drums=1.0, in_other=1.0), f(0, 0.3, xf=0.5),
                  f(0.3, 0.04, in_bass=1.0, out_bass=0.0), f(0.3, 0.12, out_drums=0.0),
                  f(0.3, 0.2, out_other=0.0), f(0.72, 0.16, out_vocals=0.0),
                  f(0.85, 0.12, in_vocals=1.0), f(0.9, 0.1, xf=1.0)]
    elif style == "guitar_ride":
        # Both guitars are pinned from the start: the old one stays when "other" leaves.
        frames = [f(0, 0, out_guitar=1.0, in_guitar=0.0), f(0, 0.1, xf=0.5), f(0, 0.2, in_drums=1.0),
                  f(0, 0.15, out_vocals=0.0), f(0.1, 0.2, out_other=0.0, out_piano=0.0),
                  f(0.25, 0.15, out_drums=0.0), f(0.4, 0.04, in_bass=1.0, out_bass=0.0),
                  f(0.55, 0.2, in_other=1.0, in_piano=1.0), f(0.68, 0.15, out_guitar=0.0),
                  f(0.84, 0.08, in_guitar=1.0), f(0.85, 0.12, in_vocals=1.0), f(0.9, 0.1, xf=1.0)]
    elif style == "drum_bridge":
        frames = [f(0, 0.06, xf=0.5), f(0, 0.18, in_drums=1.0), f(0.22, 0.24, out_vocals=0.0),
                  f(0.30, 0.18, out_other=0.0), f(0.48, 0.04, in_bass=1.0, out_bass=0.0),
                  f(0.48, 0.16, in_other=1.0), f(0.62, 0.22, out_drums=0.0),
                  f(0.72, 0.16, in_vocals=1.0), f(0.9, 0.1, xf=1.0)]
    else:
        return None
    return sorted(frames, key=lambda frame: frame["at"])


def dj_refill_below():
    from dj import REFILL_BELOW
    return REFILL_BELOW


def borrow_script(clash, riff_part):
    """A borrowed groove over one phrase: parts of two other songs from the loop
    crate (loops.py) carry the mix without leaving a volume hole.

      beat 0   a drum groove from another song takes over the old song's drums
      beat 7   the old song's music ducks slightly to make room for the borrowed riff
      beat 15  bass and drums swap cleanly to the new song (no empty gap); the new
               song's music ramps in smoothly over beats 16..24
      beat 28  the new vocal comes in and the new song lands whole on beat 31

    With clashing keys the old vocal leaves before the halfway swap (beats 13..15)
    and the borrowed riff enters at beat 16 in the new song's key.
    Returns (keyframes, beats, drum gains, riff gains): gains are (beat, level)
    points from the routine's start.
    """
    frames = [_frame(0, 1, xf=0.5, out_drums=0.0), _frame(7, 2, out_other=0.45)]
    if clash:
        frames += [_frame(13, 2, out_vocals=0.0),
                   _frame(15, 1, out_bass=0.0, out_other=0.0, in_drums=1.0, in_bass=1.0),
                   _frame(16, 6, in_other=0.75)]
    else:
        frames += [_frame(15, 1, out_bass=0.0, out_other=0.0, in_drums=1.0, in_bass=1.0),
                   _frame(16, 6, in_other=0.75),
                   _frame(22, 2, out_vocals=0.0)]
    frames += [_frame(24, 3, in_other=1.0), _frame(28, 2, in_vocals=1.0),
               _frame(31, 1, xf=1.0)]
    drums = [(-0.25, 0.0), (0.25, 1.0), (15.0, 1.0), (16.0, 0.0)]
    riff_in = 16 if clash else 8
    if riff_part == "bass":
        riff = [(riff_in - 0.25, 0.0), (riff_in, 1.0), (15.0 if not clash else 23.0, 1.0),
                (16.0 if not clash else 24.0, 0.0)]
    else:
        riff = [(riff_in - 0.5, 0.0), (riff_in, 0.9), (24.0, 0.9), (28.0, 0.35), (30.0, 0.0)]
    return sorted(frames, key=lambda frame: frame["at"]), PHRASE + 2, drums, riff


# How likely a drum bridge gets a borrowed riff over its middle, by vibe.
RIFF_CHANCE = {"chill": 0.35, "club": 0.5, "hype": 0.6}


def _digest(deck):
    try:
        return stems.lookup([k for k in (getattr(deck, "info", None) or {}).get("keys") or [] if k])
    except Exception:
        return None


#: FOLLOW LYRICS: what a mix costs (in plan score) for cutting the old song off in the middle of a sung line,
#: or bringing the new one in mid-line. 1.0 = in a word, 0.6 = between two words of a line. Moving the mix a
#: phrase costs 0.12, so a mid-line cut gives way to a clean one a few phrases off.
LYRIC_COST = 0.6
LYRIC_COST_IN = 0.4


def lyric_spans(deck):
    """(lines, words) of a deck's song: [(start, end)] in the deck's seconds, from the words Oracle timed
    (words.spans), when FOLLOW LYRICS is on, else None. Only for audio that is the cached song itself
    (same length as its stems): a stream of it may be offset."""
    if not getattr(deck, "lyrics", False) or getattr(deck, "stems", None) is None:
        return None
    key = (getattr(deck, "wave_id", None), id(deck.stems))
    cached = getattr(deck, "_lyric_spans", None)
    if cached and cached[0] == key:
        return cached[1]
    found = None
    try:
        digest = _digest(deck)
        if digest and stems.stem_frames(digest) == deck.stems.shape[1]:
            found = words.spans(digest)
    except Exception:
        logger.debug("No lyric timing for %s", getattr(deck, "name", "?"), exc_info=True)
    deck._lyric_spans = (key, found)
    return found


def mid_line(spans, t, margin=0.08):
    """How badly cutting at `t` seconds breaks a sung line: 1.0 inside a word, 0.6 between the words of a
    line, 0.0 between lines (or without timing)."""
    if not spans:
        return 0.0
    lines, timed = spans
    if not any(a + margin < t < b - margin for a, b in lines):
        return 0.0
    return 1.0 if any(a + margin < t < b - margin for a, b in timed) else 0.6


def line_end_after(spans, t, within):
    """The end of the line sung at `t` (or of the next one starting within `within` s), or None."""
    if not spans:
        return None
    for a, b in spans[0]:
        if a - within <= t < b or (t <= a <= t + within):
            return b
    return None


def _riff_parts(out, inn, so, si, start):
    """The parts to borrow a riff of, the likeliest to suit first: a guitar for
    songs with guitars in, else keys, else a bass line."""
    guitar = max(_guitar(so, start), max((p.get("guitar") or 0) for p in si["phrases"]) if si else 0)
    return ("guitar", "piano", "bass") if guitar >= 0.2 else ("piano", "guitar", "bass")


def _loop_spec(choice, bpm, start, end, gains, level=1.0):
    """A chosen loop rendered for a plan: what tick() turns into a dj.LoopVoice."""
    audio = loop_crate.render(choice, bpm) * level
    light = club.envelope(np.clip(audio * 32767, -32768, 32767).astype(np.int16))
    return {"audio": audio, "light": light, "beats": loop_crate.LOOP_BEATS * choice["factor"], "start": start,
            "end": end, "gains": gains, **loop_crate.describe(choice), "id": choice["loop"]["id"]}


def _fitting_riff(parts, bpm, key, energy, exclude, rng, start, end, gains, level, against, keys_also=None):
    """A riff for a plan, rendered: the crate's best for these songs, moved to the key where its notes agree with
    the music it will play over (`against`: (deck, t0, t1) windows of the songs under it). None when none does."""
    choice = loop_crate.pick(parts, bpm, key, energy, exclude, rng, keys_also=keys_also, against=against)
    if choice is None:
        return None
    spec = _loop_spec(choice, bpm, start, end, gains, level)
    spec["harmony"] = None if choice.get("harmony") is None else round(choice["harmony"], 2)
    return spec


ROUTINE_LABELS = {"trade": "Back and forth", "tease": "Hook tease", "borrow": "Borrowed groove"}

# How much each vibe likes each move (multiplies its score).
# From the top (cold_open): how much a song's opening is worth against the other moves.
TOP_SUNG = 3.4
TOP_PLAYED = 1.5

TASTE = {
    "chill": {"trade": 0.85, "tease": 0.5, "mashup": 1.2, "stem_swap": 1.3, "acapella": 1.0,
              "drum_bridge": 1.0, "guitar_ride": 1.25, "drop": 0.12, "blend": 1.0, "borrow": 0.75},
    "club": {"trade": 1.15, "tease": 1.1, "mashup": 1.0, "stem_swap": 1.05, "acapella": 0.9,
             "drum_bridge": 0.95, "guitar_ride": 1.0, "drop": 0.75, "blend": 0.7, "borrow": 0.8},
    "hype": {"trade": 1.0, "tease": 1.45, "mashup": 0.9, "stem_swap": 0.85, "acapella": 0.85,
             "drum_bridge": 0.95, "guitar_ride": 0.85, "drop": 1.25, "blend": 0.5, "borrow": 0.85},
}


def _vocal(s, phrase):
    phrases = s["phrases"]
    return float(phrases[phrase]["vocals"] or 0) if 0 <= phrase < len(phrases) else 0.0


def _guitar(s, phrase):
    """How much of the mix the guitar is in a phrase (0 when the song has no separate guitar)."""
    phrases = s["phrases"]
    return float(phrases[phrase].get("guitar") or 0) if 0 <= phrase < len(phrases) else 0.0


def _landing(si, offset):
    """(cue phrase, lands on a big phrase) for the new song, so that `offset`
    phrases after its cue it is in a big section (its first one it can reach)."""
    phrases = si["phrases"]
    half = len(phrases) // 2 + 1
    for index, phrase in enumerate(phrases):
        if phrase["big"] and index - offset >= 0 and index - offset <= half:
            return index - offset, True
    return max(0, min(si["entry"], half)), False


def plan_with_stems(out, inn, current, last_styles, rng=random, vibe="club"):
    """The best move for two songs that both have stems, by opportunity.

    Every move is tried at every phrase the old song could start it on, and
    scored on what the songs actually do there: whose vocal is singing, where
    the new song's big section lands, where the hooks are, the keys and
    tempos, the energy and the vibe; recent moves count a little against.
    Returns a Plan, or None when the songs give it nothing to work with.
    """
    so, si = structure(out), structure(inn)
    if not so or not si or not out.bpm or not inn.bpm:
        return None
    from dj import ROUTINE, STYLES
    taste = TASTE.get(vibe, TASTE["club"])
    ratio = mixer.tempo_ratio(out.live_bpm(), inn.bpm)
    gap = abs(math.log(ratio)) if ratio else 1.0
    if gap > TEMPO_RIDE:
        return None                      # the classic drops handle a tempo cliff
    both_steady = steady_grid(out) and steady_grid(inn)
    keys = mixer.key_distance(out.meta.get("camelot"), inn.meta.get("camelot"))
    clash = keys > 1
    lift = (inn.meta.get("energy") or 0.5) - (out.meta.get("energy") or 0.5)
    hooks = find_hooks(out, so)
    top_hook = hooks[0]["score"] if hooks else 1.0
    prof_out, prof_in = beat_profile(out), beat_profile(inn)
    out_trim = float(getattr(out, "trim", 0.0) or 0.0)
    in_trim = float(getattr(inn, "trim", 0.0) or 0.0)
    P = PHRASE
    count = len(so["phrases"])
    first_big = so["big"][0] if so["big"] else so["entry"]
    earliest = max(int(math.ceil((current + 6) / P)), first_big + 1, leave_floor(out, count))
    ideal_end = so["exit"]
    candidates = []
    # The loop crate: a drum groove and a riff from other songs, for a borrowed groove.
    exclude = {d for d in (_digest(out), _digest(inn)) if d}
    energy = ((out.meta.get("energy") or 0.5) + (inn.meta.get("energy") or 0.5)) / 2
    try:
        borrowed_drums = loop_crate.pick(("drums",), out.live_bpm(), None, energy, exclude, rng) if both_steady else None
    except Exception:
        logger.debug("Loop crate unavailable", exc_info=True)
        borrowed_drums = None

    lyrics_out, lyrics_in = lyric_spans(out), lyric_spans(inn)

    def consider(move, start, overlap, landing, base, why, **extra):
        if start < earliest or start + overlap > count:
            return
        cue, on_big = _landing(si, landing)
        score = base * taste.get(move if move in taste else "drop", 1.0)
        if lyrics_out or lyrics_in:
            # FOLLOW LYRICS: not mid-sentence where the old vocal goes, nor where the new song comes in.
            score -= LYRIC_COST * mid_line(lyrics_out, out.time_of_beat((start + overlap) * P))
            score -= LYRIC_COST_IN * mid_line(lyrics_in, inn.time_of_beat(cue * P))
        score += level_jump_penalty(prof_out, prof_in, start * P, cue * P, overlap * P, out_trim, in_trim)
        score += 0.35 if on_big else -0.3
        score -= 0.12 * abs(start + overlap - ideal_end)
        if move in last_styles[-2:]:
            score *= 0.6
        score += djbrain.review_bonus(move)       # how this move has sounded in this booth (the mix reviewer)
        score += rng.random() * 0.2
        candidates.append((score, move, start, cue, why, extra))

    def classic(move, start, overlap, landing, base, why):
        """A classic stem move, if it wouldn't leave a hole."""
        cue, _ = _landing(si, landing)
        beats = STYLES[move][1]
        drop = predicted_drop(classic_script(move, beats), beats, prof_out, prof_in, start * P, cue * P)
        if drop > MAX_PREDICTED_DROP:
            consider(move, start, overlap, landing, base + loudness_score(drop), why)

    for start in range(earliest, count):
        b0 = start * P
        # How much the old song actually sings: in the phrase it starts on, and the next.
        sing0 = vocal_coverage(prof_out, b0, b0 + P)
        sing1 = vocal_coverage(prof_out, b0 + P, b0 + 2 * P)
        if both_steady:
            if not clash:
                # Back and forth. The build into the landing goes a cappella on a hook.
                build_hook = _hook_in(hooks, b0 + 2 * P + 8, b0 + 3 * P - 6)
                hook_bonus = 0.45 * (build_hook["score"] / top_hook) if build_hook else -0.1
                cue, _ = _landing(si, 3)
                music_in = si["phrases"][cue + 1]["energy"] if cue + 1 < len(si["phrases"]) else 0.0
                trade = None
                if sing1 >= 0.45 and music_in >= 0.35:
                    trade = ("out", 1.4 + 0.7 * sing1 + 0.4 * music_in,
                             "back and forth: the old vocal rides the new music, the old song comes back, "
                             "then builds into the new one's chorus")
                else:
                    sing_in = vocal_coverage(prof_in, (cue + 1) * P, (cue + 2) * P)
                    if sing_in >= 0.45:
                        trade = ("in", 1.3 + 0.7 * sing_in,
                                 "back and forth: the new vocal rides the old song's music, the old song "
                                 "comes back, then builds into the new one's chorus")
                if trade:
                    variant, base, why = trade
                    acappella_at = (build_hook["beat"] - b0) // 4 * 4 if build_hook else None
                    script = trade_script(variant, acappella_at)
                    drop = predicted_drop(*script, prof_out, prof_in, b0, cue * P)
                    if drop > MAX_PREDICTED_DROP:
                        consider("trade", start, 3, 3, base + hook_bonus + loudness_score(drop), why,
                                 variant=variant, hook=build_hook, script=script)
                classic("mashup", start, 2, 2, 1.0 + 0.9 * (sing0 + sing1) / 2,
                        "mashup: the old vocal over the new instrumental")
                classic("acapella", start, 1, 1, 0.8 + 0.9 * sing0, "the old vocal a cappella over the new song")
                classic("stem_swap", start, 1, 1, 1.0 + 0.6 * (1 - sing0),
                        "stem swap: the parts change hands one by one")
                riff = _guitar(so, start)
                if riff >= GUITAR_RIDE_MIN and sing0 < 0.35:
                    classic("guitar_ride", start, 1, 1, 1.0 + 1.2 * riff - 0.6 * sing0,
                            "guitar ride: the old guitar carries on over the new drums and bass")
            else:
                classic("drum_bridge", start, 1, 1, 1.2, "keys clash: only the drums overlap")
            if borrowed_drums is not None:
                parts = _riff_parts(out, inn, so, si, start)
                riff = loop_crate.pick(parts, out.live_bpm(), inn.meta.get("camelot") if clash else out.meta.get("camelot"),
                                       energy, exclude | {borrowed_drums["loop"]["digest"]}, rng,
                                       keys_also=None if clash else inn.meta.get("camelot"))
                if riff is not None:
                    cue, _ = _landing(si, 1)
                    bscript = borrow_script(clash, riff["loop"]["part"])
                    drop = predicted_drop(bscript[0], bscript[1], prof_out, prof_in, b0, cue * P)
                    if drop > MAX_PREDICTED_DROP:
                        consider("borrow", start, 1, 1,
                                 0.9 + 0.35 * sing0 + 0.15 * (riff["loop"].get("score", 2) - 2) + loudness_score(drop),
                                 f"borrowed groove: drums from {borrowed_drums['loop'].get('title')}, "
                                 f"{riff['loop']['part']} from {riff['loop'].get('title')}",
                                 drums=borrowed_drums, riff=riff, script=bscript)
            tease_hook = _hook_in(hooks, b0 + 8, b0 + P - 6)
            if tease_hook:
                cue, _ = _landing(si, 1)
                script = tease_script(clash, (tease_hook["beat"] - b0) // 4 * 4)
                drop = predicted_drop(*script, prof_out, prof_in, b0, cue * P)
                if drop > MAX_PREDICTED_DROP:
                    consider("tease", start, 1, 1,
                             1.2 + 0.9 * tease_hook["score"] / top_hook + (0.2 if clash else 0.0) + loudness_score(drop),
                             "hook tease: the old song's hook loops over the new drums, then the drop",
                             hook=tease_hook, script=script)
        if lift > 0.15 or vibe == "hype" or not both_steady:
            consider("loop_roll", start, 0, 0, 0.5 + 1.5 * max(0.0, lift), "loop roll into the new song's big moment")
    opening = cold_open(inn) if getattr(inn, "top", True) else None
    if opening:
        # From the top: the new song's opening in the clear, its beat landing on the old song's phrase.
        for start in range(max(earliest, first_big + 2), count + 1):
            score = (TOP_SUNG if opening["sung"] else TOP_PLAYED) - 0.12 * abs(start - ideal_end) + rng.random() * 0.2
            if "top" in last_styles[-2:]:
                score *= 0.6
            score -= LYRIC_COST * mid_line(lyrics_out, out.time_of_beat(start * P))
            score += djbrain.review_bonus("top")
            candidates.append((score, "top", start, 0,
                               "from the top: the old song cuts with an echo, the new song's opening "
                               + ("line" if opening["sung"] else "bars") + " in the clear, then its beat", {}))
    for score, move, start, cue, why, extra in sorted(candidates, key=lambda c: -c[0]):
        plan = _make_plan(out, inn, si, gap, score, move, start, cue, why, extra, clash, exclude, energy, rng, vibe)
        if plan is not None:
            return plan
    return None


def _make_plan(out, inn, si, gap, score, move, start, cue, why, extra, clash, exclude, energy, rng, vibe):
    """The Plan for plan_with_stems' chosen candidate, or None when its loops can't be had (the next one is tried)."""
    from dj import ROUTINE, STYLES
    P = PHRASE
    start_beat = start * P
    hook = extra.get("hook")
    if move in ("trade", "tease", "borrow"):
        script, beats = extra["script"][:2]
        hooks_to_loop = []
        if hook:
            reps = 3 if hook["length"] == 1 else 2
            last = start_beat + (3 * P - 2 if move == "trade" else P - 2)
            # Loop until the bar before the landing at the latest.
            while reps > 1 and hook["beat"] + reps * hook["length"] > last:
                reps -= 1
            if reps > 1:
                hooks_to_loop.append((hook["beat"], hook["length"], reps, hook["time"]))
        plan = Plan(ROUTINE, beats, start_beat, inn.time_of_beat(cue * P), why=why)
        plan.script, plan.label, plan.move, plan.hooks = script, ROUTINE_LABELS[move], move, hooks_to_loop
    elif move == "top":
        in_cue, gap, delay = top_entry(inn)
        plan = Plan("top", gap + 4, start_beat - gap, in_cue, why=why)
        plan.move, plan.gap, plan.in_delay = move, gap, delay
    elif move == "loop_roll":
        cue_beat = si["first_big_beat"]
        plan = Plan("loop_roll", STYLES["loop_roll"][1], start_beat - STYLES["loop_roll"][1],
                    inn.time_of_beat(cue_beat), why=why)
        plan.move = move
    else:
        beats = STYLES[move][1]
        plan = Plan(move, beats, start_beat, inn.time_of_beat(cue * P), why=why)
        plan.move = move
    if TEMPO_MATCH < gap <= TEMPO_RIDE and plan.style != "loop_roll":
        want = inn.bpm / (out.bpm or inn.bpm)
        factor = min((0.5, 1.0, 2.0), key=lambda f: abs(math.log(want * f)))
        plan.ride = max(-RIDE_MAX, min(RIDE_MAX, (want * factor - 1) * 100 * 0.6))
    # The tempo the old song will be at when the mix starts (a tempo ride walks it there).
    bpm = out.bpm * (1 + plan.ride / 100) if plan.ride else out.live_bpm()
    # Where the new song will be, `b` beats into the mix (it plays from its cue from the start, synced).
    in_at = lambda b: plan.in_cue + b * inn.beat_seconds
    out_at = lambda b: out.time_of_beat(start_beat + b)
    if move == "borrow":
        _, _, drum_gains, riff_gains = extra["script"]
        r0, r1 = riff_gains[0][0], riff_gains[-1][0]
        # The riff has to agree with the old vocal it rides (not with clashing keys: it waits for the vocal to go)
        # and with the new song it hands over to.
        against = ([] if clash else [(out, out_at(max(r0, 8)), out_at(16))]) + [(inn, in_at(max(r0, 16)), in_at(r1))]
        try:
            first = extra["riff"]["loop"]["part"]
            riff = _fitting_riff((first,) + tuple(p for p in ("guitar", "piano", "bass") if p != first),
                                 bpm, inn.meta.get("camelot") if clash else out.meta.get("camelot"), energy,
                                 exclude | {extra["drums"]["loop"]["digest"]}, rng, r0, r1, riff_gains, 0.95, against,
                                 keys_also=None if clash else inn.meta.get("camelot"))
            if riff is None:
                logger.info("Borrowed groove skipped: no riff sits with these songs")
                return None
            plan.loops = [_loop_spec(extra["drums"], bpm, 0, 16, drum_gains), riff]
            if riff["title"] != extra["riff"]["loop"].get("title"):
                why = f"borrowed groove: drums from {extra['drums']['loop'].get('title')}, {riff['part']} from {riff['title']}"
        except Exception as error:
            logger.info("Borrowed groove skipped: its loops could not be rendered (%s)", error)
            return None
    elif move == "drum_bridge" and rng.random() < RIFF_CHANCE.get(vibe, 0.5):
        # Over the bridge's middle, where only drums and bass play: a riff from another song in the new song's key.
        try:
            gains = [(13.5, 0.0), (14.5, 0.85), (22.0, 0.85), (25.0, 0.0)]
            riff = _fitting_riff(("guitar", "piano"), bpm, inn.meta.get("camelot"), energy, exclude, rng,
                                 13.5, 25.0, gains, 1.0, [(inn, in_at(13.5), in_at(25.0))])
            if riff is not None:
                plan.loops = [riff]
                why += f", with a {riff['part']} riff from {riff['title']}"
        except Exception as error:
            logger.info("Drum bridge riff skipped (%s)", error)
            plan.loops = []
    plan.why = f"{why} (keys {out.meta.get('camelot')}→{inn.meta.get('camelot')}, score {score:.2f})"
    return plan


# --------------------------------------------------------------------------
# The performer
# --------------------------------------------------------------------------

class RealDJ:
    """Drives a dj.DJSession like a DJ would. tick() runs every 0.25 s."""

    def __init__(self, session, rng=None, vibe="club"):
        self.session = session
        self.rng = rng or random.Random()
        self.vibe = vibe if vibe in VIBES else "club"
        self.horn_at = -9                # transitions since the last air horn
        self.touches = []                # flourishes played (for the booth / tests)
        self.started_at = time.monotonic()
        self.plan = None
        self.plan_for = None           # (deck name, wave id) the plan is for
        self.styles = []               # recent transition styles
        self.flourish_at = {}          # deck name -> last phrase given a flourish
        self.next_title = None
        self.ride_from = None
        self.rewound = set()           # (deck, wave id): songs already pulled up once
        self.three = getattr(session, "three", False)   # 3 songs: layer a third song
        self.layer = None              # the third song in play: {"for", "title", "stage", ...}
        self.layered = set()           # (deck, wave id): songs that had (or tried) a layer
        self.teased = None             # the layered song's crate item: it plays next
        self.crowd = getattr(session, "crowd", None)   # club.Crowd: the club's say (Huddle rooms)
        self.lift = 0.0                # the crowd's push on the energy of the next songs
        self.drop_wanted = None        # when the crowd cheered for a drop (monotonic)
        self.borrow_for = None         # (deck, wave id) a borrowed part was prepared for, and the part (club.prepare_borrow)
        self.borrow_spec = None
        self.moves_for = set()         # (deck, wave id): songs whose own touches were asked for (djmoves.py)
        self.moves_task = None         # the one being prepared
        self.change = None             # its own change from the playing song to the next, prepared as sound (djmoves.prepare_change)
        self.change_for = None         # (deck, wave id, deck, wave id) it is for, or was asked for
        self.change_task = None
        self.changes_lately = ()
        self.soon_lately = False       # did the last song that came announce itself? Then the next one doesn't
        self.moves_doing = None        # and the (deck, wave id) it is for
        self.moves_lately = ()         # what the last prepared song got, so that the next one gets something else
        self.big_lately = ()           # (guest | break | None, who sang) of the last prepared songs, newest last (djmoves.too_soon)

    def minutes(self):
        return (time.monotonic() - self.started_at) / 60

    def state(self):
        moves = {d.name: [{"at": m["at"], "name": m["name"]} for m in d.moves] for d in self.session.engine.decks.values()
                 if d.loaded and getattr(d, "moves", None) is not None}
        return {"plan": self.plan.json() if self.plan else None, "next": self.next_title, "moves": moves,
                "vibe": self.vibe, "three": self.three,
                "layer": ({"title": self.layer["title"], "stage": self.layer["stage"]} if self.layer else None),
                "energy_target": round(energy_target(self.minutes()), 2)}

    async def tick(self):
        from dj import Transition, made_transition
        session = self.session
        engine = session.engine
        decks = engine.decks
        self._hear_crowd()
        with engine.lock:
            playing = [d for d in decks.values() if d.playing]
            tr = engine.transition
        if not playing:
            await self._start_cold()
            return
        with engine.lock:
            m = engine.master() or playing[0]
            other = decks["B" if m.name == "A" else "A"]
        self._own_moves(m, other, tr)
        self._own_change(m, other, tr)
        if tr:
            return
        if other.playing:
            return
        if (not other.loaded or other.ended) and not session._loading(other.name):
            if m.seconds > 3:
                await self._load_next(other, m)
            return
        if not other.loaded or session._loading(other.name):
            return
        await self._third_song(m)
        await self._prepare_borrow(m)
        plan_key = (other.name, other.wave_id, other.has_stems, m.has_stems)
        fresh = None
        if self.plan_for != plan_key or self.plan is None:
            # Reading two songs' stems takes a moment; plan off the audio
            # thread's lock and apply the result under it.
            current = m.beat_at(m.seconds) if m.bpm else 0
            fresh = await asyncio.get_running_loop().run_in_executor(
                None, plan_transition, m, other, current, list(self.styles), self.rng, self.vibe)
        with engine.lock:
            if fresh is not None and (other.wave_id, other.has_stems, m.has_stems) != plan_key[1:]:
                fresh = None             # the decks changed while planning: next tick plans again
            if fresh is not None:
                self.plan = fresh
                self.plan_for = plan_key
                self.ride_from = None
                # A drawn mix brings the new song in exactly where it was drawn, on the beat or not.
                other.cue = (other.snap(self.plan.in_cue, force=True) if other.bpm and not self.plan.saved
                             else self.plan.in_cue)
                other.seek(other.cue)
                ratio = mixer.tempo_ratio(m.live_bpm(), other.bpm) if (m.bpm and other.bpm) else None
                other.sync = bool(ratio and abs(ratio - 1) <= 0.08 + RIDE_MAX / 100)
                logger.info("Real DJ %s: next %r via %s at beat %s (cue %.1fs)%s", session.key,
                            other.info.get("title"), self.plan.style, self.plan.start_beat,
                            other.cue, f", tempo ride {self.plan.ride:+.1f}%" if self.plan.ride else "")
            if self.plan is None or self.plan_for != plan_key:
                return                   # still planning for these decks
            self._take_change(m, other)
            plan = self.plan
            if plan is None:
                return
            if not m.bpm:
                left = (m.music_end() - 12 - m.seconds) / max(0.05, m.base_rate())
                if left <= 0:
                    engine.transition = Transition(m, other, "fade", 16, None)
                    self._started(plan, "fade")
                return
            current = m.beat_at(m.seconds)
            if m.loop_on:
                return
            self._ride(m, plan, current)
            self._crowd_drop(m, plan, current)
            self._flourish(m, plan, current)
            seconds_left = (plan.start_beat - current) * m.beat_seconds / max(0.05, m.base_rate())
            if seconds_left < 1.2 and plan.made:
                engine.transition = made_transition(m, other, plan.made)
                engine.transition.move, engine.transition.why = plan.move, plan.why
                self.changes_lately = (*self.changes_lately, plan.made["kind"])[-2:]
                self.soon_lately = bool((plan.made.get("soon") or {}).get("told"))
                self.change = None
                self._started(plan, plan.move)
                self._schedule_horn(other)
            elif seconds_left < 1.2:
                engine.transition = Transition(m, other, plan.style, plan.beats, plan.start_beat)
                engine.transition.samples = self._transition_samples(plan.style)
                # For the mix reviewer's recording (mixtape.py): which move this was and why.
                engine.transition.move, engine.transition.why = plan.move, plan.why
                if plan.script:
                    engine.transition.script = plan.script
                    engine.transition.label = plan.label
                if plan.gap:
                    engine.transition.gap, engine.transition.in_delay = plan.gap, plan.in_delay
                if plan.saved:
                    engine.transition.lanes = plan.saved["mix"]["lanes"]
                    engine.transition.in_delay = plan.saved["mix"].get("in_start") or 0
                    engine.transition.label = plan.label
                for beat, length, repeats, at in plan.hooks:
                    self._hook_loop(m, beat, length, repeats, at=at)
                    self.touches = (self.touches + ["hook_repeat"])[-20:]
                self._lay_loops(m, plan, engine.transition)
                self._started(plan, plan.move)
                self._schedule_horn(other)

    def _lay_loops(self, m, plan, tr):
        """The plan's borrowed parts, on the old song's beat, for the mix just set up."""
        from dj import LoopVoice
        engine = self.session.engine
        feed = getattr(engine, "light", None)
        now_beat = m.beat_at(m.seconds)
        for spec in plan.loops:
            b = plan.start_beat
            voice = LoopVoice(spec["audio"], spec["beats"], m.name, b + spec["start"], b + spec["end"],
                              [(b + beat, level) for beat, level in spec["gains"]], spec["part"], spec.get("title"), tr)
            voice.light = spec.get("light")
            voice.loop_id = spec.get("id")
            engine.add_loop(voice)
            loop_crate.remember(spec.get("id"), m.info.get("title"))
            self.touches = (self.touches + [f"loop_{spec['part']}"])[-20:]
            if feed is not None:
                feed.event("loop", club._beat_ms(m, voice.start, now_beat), until=int(club._beat_ms(m, voice.end, now_beat)),
                           name=spec["part"])
            logger.info("Real DJ %s: %s from %r over the mix, beats %.0f-%.0f (%+d semitones)", self.session.key,
                        spec["part"], spec.get("title"), voice.start, voice.end, spec.get("shift") or 0)

    async def _prepare_borrow(self, m):
        """Ready a borrowed part for the playing song (once a song, in the background) for _flourish's remix touch:
        another song's drums, its bass line, or a guitar or piano riff whose notes agree with this song's."""
        key = (m.name, m.wave_id)
        if self._has_own(m):
            return
        if (self.borrow_for and self.borrow_for[0] == key) or not m.has_stems or not m.bpm or not loop_crate.enabled():
            return
        options = [("drums", 2.0), ("bass", 1.0)]
        guitar = m.stem_presence("guitar", m.seconds, m.seconds + 60) if m.extra is not None else None
        options += [("guitar", 2.0)] if guitar is not None and guitar >= 0.2 else [("piano", 0.8), ("guitar", 0.8)]
        total = sum(w for _, w in options)
        pick = self.rng.random() * total
        part = options[-1][0]
        for name, weight in options:
            pick -= weight
            if pick <= 0:
                part = name
                break
        self.borrow_for, self.borrow_spec = (key, part), None
        try:
            spec = await asyncio.get_running_loop().run_in_executor(None, club.prepare_borrow, m, part, self.rng)
        except Exception:
            logger.info("Real DJ %s: no borrowed %s for %r", self.session.key, part, m.info.get("title"), exc_info=True)
            return
        if self.borrow_for and self.borrow_for[0] == key:
            self.borrow_spec = spec

    def _transition_samples(self, style):
        """Sampler hits for a transition: a riser into a drop, an 808 on it."""
        if not VIBES[self.vibe]["samples"]:
            return {}
        if style == "loop_roll":
            return {"start": "riser", "drop": "boom"}
        if style == "cut":
            return {"drop": "boom"}
        if style == "spinback":
            return {}                   # the spinback itself is the real thing
        if style == "echo" and self.vibe == "hype":
            return {"drop": "clap"}
        return {}

    def _schedule_horn(self, inn):
        """Hype: now and then an air horn as the new song's big section hits."""
        self.horn_at += 1
        if not VIBES[self.vibe]["horn"] or self.horn_at < 3 or self.rng.random() > 0.5:
            return
        s = structure(inn)
        if not s:
            return
        self.horn_at = 0
        engine = self.session.engine
        beat = s["first_big_beat"]
        if inn.bpm and inn.beat_at(inn.cue) > beat - 1:
            later = [p["beat"] for p in s["phrases"] if p["big"] and p["beat"] > inn.beat_at(inn.cue) + 8]
            if not later:
                return
            beat = later[0]
        engine.schedule(inn.name, beat, beat + 0.5, lambda: self._sample("horn"), lambda: None)

    def _sample(self, name):
        self.session.engine.play_sample(name)

    def _started(self, plan, style):
        self.styles = (self.styles + [style])[-6:]
        logger.info("Real DJ %s: %s", self.session.key, plan.why)
        self.plan = None
        self.next_title = None

    async def _start_cold(self):
        """Nothing on air: play a loaded deck from its entry, else load one."""
        from dj import _xfader_toward, DECKS
        session = self.session
        engine = session.engine
        ready = next((d for d in engine.decks.values() if d.name in DECKS and d.loaded and not d.ended), None)
        if ready:
            with engine.lock:
                s = structure(ready)
                # Still parked where loading cued it (its first downbeat): start
                # it where a DJ would.
                if s and ready.seconds <= ready.cue + 0.5:
                    # Open the set with something to hear: past a near-silent
                    # intro, but still before the first big section.
                    entry = s["entry"]
                    while entry < s["big"][0] and s["phrases"][entry]["energy"] < 0.35:
                        entry += 1
                    ready.seek(ready.time_of_beat(entry * PHRASE))
                ready.playing = True
                ready.fader = 1.0
                engine.xfader = _xfader_toward(ready.xf if ready.xf in ("A", "B") else ready.name, 1.0)
                engine.master_name = ready.name
            return
        if any(session._loading(d) for d in DECKS):
            return
        items = session.crate.items()
        index = pick_next(items, None, self.minutes(), session.history, self.rng, self.lift, session.station)
        if index is None:
            await session.refill_crate()        # autoplay: songs from the library, for the next tick
            return
        item = await session.crate.take(index)
        if item:
            session.load_in_background("A", item, play=False)

    async def _load_next(self, deck, out):
        session = self.session
        if self.teased:
            # 3 songs: the song we teased over the last one plays next.
            item, self.teased = self.teased, None
            self.next_title = item.get("title")
            session.load_in_background(deck.name, item)
            return
        items = session.crate.items()
        if len(items) < dj_refill_below():
            await session.refill_crate()            # autoplay: more to choose from by the song after this one
        index = pick_next(items, out, self.minutes(), session.history, self.rng, self.lift, session.station)
        if index is None:
            item = await session._next_item()       # Discord: Smart Autoplay; Hoffle: the library, next tick
        else:
            item = await session.crate.take(index)
        if item:
            self.next_title = item.get("title")
            session.load_in_background(deck.name, item)

    def _hear_crowd(self):
        """The club's crowd steers the set: the vibe a step from the booth's, the
        energy of the songs picked next, and a drop when the room cheers together."""
        crowd = self.crowd
        if crowd is None:
            return
        now = time.monotonic()
        vibe = club.crowd_vibe(getattr(self.session, "vibe", self.vibe), crowd.follow(now))
        if vibe != self.vibe:
            logger.info("Real DJ %s: the crowd moves the vibe to %s", self.session.key, vibe)
            self.vibe = vibe
            self.plan_for = None           # plan the next mix again, in this vibe
        self.lift = club.CROWD_LIFT * crowd.mood(now)
        if self.drop_wanted is None and crowd.cheered(now):
            self.drop_wanted = now

    def _crowd_drop(self, m, plan, current):
        """The crowd cheered: a build and drop (club.perform) landing on the next
        half phrase, unless the mix comes first (a lift of its own)."""
        if self.drop_wanted is None:
            return
        if time.monotonic() - self.drop_wanted > CROWD_DROP_WAIT_S:
            self.drop_wanted = None
            return
        drop = math.ceil((current + 8.75) / (PHRASE // 2)) * (PHRASE // 2)
        if drop >= plan.start_beat - 4:
            self.drop_wanted = None
            if self.crowd is not None:
                self.crowd.cheers.clear()
            return
        if drop - 8 - current >= 4:
            return                         # perform builds from the next bar: wait for the one 8 beats out
        engine = self.session.engine
        if engine.fx.on or engine.transition or m.loop_on:
            return
        self.drop_wanted = None
        try:
            club.perform(self.session, "drop")
        except ValueError:
            return
        # No flourish of its own on the drop's phrase line.
        key = (m.name, m.wave_id)
        self.flourish_at[key] = max(self.flourish_at.get(key, -9), int((drop - 1) // PHRASE))
        if self.crowd is not None:
            self.crowd.dropping()
        logger.info("Real DJ %s: the crowd cheered: a build and drop on beat %d", self.session.key, drop)

    def _ride(self, m, plan, current):
        """Walk the outgoing tempo toward the next song over the last 32 beats."""
        if not plan.ride:
            return
        begin = plan.start_beat - PHRASE
        if current < begin:
            return
        if self.ride_from is None:
            self.ride_from = m.pitch
            m.sync = False
        q = min(1.0, (current - begin) / PHRASE)
        m.pitch = self.ride_from + (plan.ride - self.ride_from) * q

    def _own_moves(self, m, other, tr):
        """Have each song's own touches prepared, and say until where the playing song may play them (Deck._moved)."""
        session = self.session
        if not getattr(session, "moves", False) or not djmoves.enabled():
            return
        engine = session.engine
        for d in (m, other):
            key = (d.name, d.wave_id)
            if (self.moves_task is None and d.loaded and d.has_stems and d.stems_status == "ready" and key not in self.moves_for
                    and d.seconds < 0.6 * d.duration and djmoves.song_id(d.info.get("keys"))):
                self.moves_for.add(key)
                self.moves_doing = key
                self.moves_task = asyncio.create_task(self._prepare_moves(d, d.load_token, d.audio, list(d.info["keys"])))
        plan = self.plan if self.plan_for and self.plan_for[:2] == (other.name, other.wave_id) else None
        until = 0.5 * m.music_end()              # nothing is known yet about where it ends
        if plan and m.bpm:
            until = m.time_of_beat(plan.start_beat)
            for beat, _length, _repeats, at in plan.hooks or ():
                until = min(until, at if at is not None else m.time_of_beat(beat))
        busy = tr or other.playing or engine.loops or engine.fx.on or self.layer
        with engine.lock:
            self._announce(m, plan)
            m.moves_ok = (time.monotonic(), -1.0 if busy else until - 0.5)
            other.moves_ok = (0.0, 0.0)
        for t in m.moves or ():
            if t["on"] not in (None, False, "no") and not t.get("told"):
                t["told"] = True
                self.touches = (self.touches + [t["move"]])[-20:]
                logger.info("Real DJ: %s at %d s in %r", t["name"], t["at"], m.info.get("title"))

    def _announce(self, m, plan):
        """Under the engine's lock: the line of the next song that is heard before its change lies among the playing song's touches exactly as long as that
        change is the plan. A touch in the same place gives way to it, unless it is sounding already."""
        soon = plan.made.get("soon") if plan and plan.made else None
        moves = m.moves or []
        if any(t["move"] == "soon" and t is not soon and t["on"] is None for t in moves):
            m.moves = moves = [t for t in moves if t["move"] != "soon" or t is soon or t["on"] is not None]
        if not soon or any(t is soon for t in moves) or m.pos > soon["from"] - SR // 5:
            return
        ends = lambda t: t["from"] + len(t["sound"]) - t.get("back", 0)
        near = [t for t in moves if t["from"] < ends(soon) + SR and ends(t) > soon["from"] - SR]
        if any(t["on"] not in (None, False, "no") for t in near):
            return
        m.moves = [t for t in moves if not any(t is n for n in near)] + [soon]

    def _own_change(self, m, other, tr):
        """Have the change from the playing song to the next one worked out, once, as soon as both lie on their decks with their parts."""
        session = self.session
        key = (m.name, m.wave_id, other.name, other.wave_id)
        if self.change is not None and self.change_for != key and not tr:
            self.change = None
        if not djmoves.changes_enabled() or not getattr(session, "moves", False) or tr or self.change_task is not None or self.change_for == key:
            return
        if (m.loaded and other.loaded and not other.playing and m.bpm and other.bpm and all(d.has_stems and d.stems_status == "ready" for d in (m, other))
                and m.seconds < 0.55 * m.duration and djmoves.song_id(m.info.get("keys")) and djmoves.song_id(other.info.get("keys"))
                and not mixes.drawn(m.info, other.info)):
            self.change, self.change_for = None, key
            self.change_task = asyncio.create_task(self._prepare_change(m, other, key))

    async def _prepare_change(self, m, other, key):
        try:
            change = await djmoves.prepare_change(m.audio, list(m.info["keys"]), other.audio, list(other.info["keys"]),
                                                  other.trim - m.trim,
                                                  (*self.changes_lately, *(["not:soon"] if self.soon_lately else [])))
            if change is not None and self.change_for == key and key == (m.name, m.wave_id, other.name, other.wave_id):
                change["trims"] = (m.trim, other.trim)
                self.change = change
        finally:
            self.change_task = None

    def _take_change(self, m, other):
        """Under the engine's lock: its own change takes the place of the planned one while it is still ahead; let go when it can't be played."""
        from dj import CUSTOM
        plan, change = self.plan, self.change
        if change is None or self.change_for != (m.name, m.wave_id, other.name, other.wave_id):
            return
        fits = (abs(m.play_rate() - 1) < 1e-4 and not m.loop_on and not other.karaoke and m.pos < change["from"]
                and abs((other.trim - m.trim) - (change["trims"][1] - change["trims"][0])) < 0.3)
        if plan.made:
            if not fits:
                self.plan = self.change = None      # the next tick plans another way
            return
        if not fits or m.pos > change["from"] - 3 * SR:
            return
        own = Plan(CUSTOM, max(1, round(len(change["sound"]) / SR / m.beat_seconds)), m.beat_at(change["from"] / SR), change["new"] / SR,
                   why="its own change: %s" % change["name"])
        own.made, own.move, own.label = change, "made_" + change["kind"], change["name"]
        self.plan, self.ride_from = own, None
        other.sync, other.cue = False, own.in_cue
        other.seek(own.in_cue)
        logger.info("Real DJ %s: into %r with %s, from %.0f s", self.session.key, other.info.get("title"), own.why, change["from"] / SR)

    async def _prepare_moves(self, deck, token, audio, keys):
        try:
            moves = await djmoves.prepare(audio, keys, (*self.moves_lately, *djmoves.too_soon(self.big_lately)))
            with self.session.engine.lock:
                if moves is None or deck.load_token != token or not self.session.moves:
                    return
                deck.moves = moves
            if moves:
                self.moves_lately = tuple(t["move"] for t in moves)
            big = next(((t["move"], t.get("who")) for t in moves if t["move"] in djmoves.BIG), (None, None))
            self.big_lately = (*self.big_lately, big)[-6:]
        finally:
            self.moves_task = self.moves_doing = None

    def _has_own(self, m):
        """Its own touches are there, or on their way: the old ones stay out."""
        return getattr(m, "moves", None) is not None or self.moves_doing == (m.name, m.wave_id)

    def _flourish(self, m, plan, current):
        """A touch on the playing song at the end of a phrase (how often: vibe)."""
        if self._has_own(m):
            return
        s = structure(m)
        if not s or current < PHRASE:
            return
        phrase = int(current // PHRASE)
        if self.flourish_at.get((m.name, m.wave_id), -9) >= phrase:
            return
        boundary = (phrase + 1) * PHRASE
        if boundary >= plan.start_beat - 4 or boundary - current > 6 or boundary - current < 2.5:
            return
        self.flourish_at[(m.name, m.wave_id)] = phrase
        v = VIBES[self.vibe]
        suggested = _suggested_touches(m, boundary)
        if self.rng.random() > (max(v["flourish"], 0.75) if suggested else v["flourish"]):
            return
        phrases = s["phrases"]
        here = phrases[phrase] if phrase < len(phrases) else None
        nxt = phrases[phrase + 1] if phrase + 1 < len(phrases) else None
        engine = self.session.engine
        if engine.fx.on or engine.transition or m.loop_on:
            return
        into_big = bool(nxt and nxt["big"] and not (here and here["big"]))
        sung = bool(here and (here["vocals"] or 0) > 0.25)
        calm = bool(nxt and not nxt["big"] and (nxt["beat_strength"] or 0) < 0.45)
        options = []
        hook = None
        if nxt and nxt["big"] and m.has_stems and self.vibe != "chill":
            hook = _hook_in(find_hooks(m, s), boundary + 1, min(boundary + PHRASE - 4, plan.start_beat - 8))
        if hook is None and nxt and nxt["big"] and self.vibe != "chill" and _ai(m):
            hook = _ai_hook(m, boundary + 1, min(boundary + PHRASE - 4, plan.start_beat - 8))
        if hook:
            options += [("hook_repeat", 4 if self.vibe == "hype" else 3)]
        word = None
        if self.vibe != "chill":
            sung = _hook_in(find_hooks(m, s), boundary - PHRASE + 4, boundary - 3) if m.has_stems else None
            word = sung["time"] if sung else (m.time_of_beat(boundary - 4) if here and (here["vocals"] or 0) > 0.25 else None)
            if word is not None:
                options += [("scratch", 2.5 if self.vibe == "hype" else 1.2)]
        pull_up = self._pull_up_point(m, s, phrase, boundary, plan)
        if pull_up is not None:
            options += [("rewind", 1.2 if self.vibe == "hype" else 0.45)]
        if into_big:
            options += [("roll", 3), ("slip_loop", 3), ("sweep", 1)]
            if v["samples"]:
                options += [("riser", 2)]
        if sung:
            options += [("echo", 3)]
        if calm and self.vibe != "chill":
            options += [("flanger", 2)]
        # A remix touch: the next eight bars (a verse, not the big part) get another song's drums, bass line or riff.
        spec = self.borrow_spec if self.borrow_for and self.borrow_for[0] == (m.name, m.wave_id) else None
        # A verse, a solo, an instrumental part (by name when the song's sections are known), never a chorus.
        fits = nxt and not nxt["big"] and nxt.get("label", "verse") in ("verse", "solo", "inst", "bridge", "break", None)
        if (spec is not None and fits and boundary + club.BORROW_BEATS <= plan.start_beat - 8
                and not engine.loops):
            options += [("borrow", {"chill": 0.5, "club": 1.6, "hype": 2.2}.get(self.vibe, 1.0))]
        options += [("sweep", 1.5), ("slip_loop", 1 if self.vibe != "chill" else 0)]
        options = [(k, w) for k, w in options if w > 0]
        if suggested:       # a DJ listened to this song and put a touch here: favour it (if the engine can do it now)
            have = {k for k, _ in options}
            options = [(k, w * 6 if k in suggested else w) for k, w in options]
            options += [(k, 6) for k in suggested
                        if k not in have and (k in ("roll", "echo", "sweep", "slip_loop", "flanger")
                                              or (k == "riser" and v["samples"]))]
        total = sum(w for _, w in options)
        pick = self.rng.random() * total
        kind = options[-1][0]
        for name, weight in options:
            pick -= weight
            if pick <= 0:
                kind = name
                break
        if kind == "scratch":
            self._fl_scratch(m, boundary, word)
        elif kind == "rewind":
            self._fl_rewind(m, boundary, pull_up)
        elif kind == "hook_repeat":
            self._hook_loop(m, hook["beat"], hook["length"], 3 if hook["length"] == 1 else 2,
                            drop_drums=True, at=hook.get("time"))
        elif kind == "borrow":
            club.lay_borrow(self.session, m, spec, boundary)
            self.borrow_spec = None          # once a song
            logger.info("Real DJ %s: %s from %r over the next eight bars", self.session.key, spec["part"], spec.get("title"))
        else:
            getattr(self, "_fl_" + kind)(m, boundary, nxt)
        self.touches = (self.touches + [kind])[-20:]
        logger.info("Real DJ: %s at the end of a phrase in %r", kind.replace("_", " "), m.info.get("title"))

    def _fx(self, m, kind, beat, level):
        engine = self.session.engine
        fx = engine.fx

        def on():
            fx.set_on(False, engine.clock()[0])
            fx.type, fx.beat, fx.level, fx.target = kind, beat, level, m.name
            fx.set_on(True, engine.clock()[0])

        def off():
            fx.set_on(False, engine.clock()[0])
        return on, off

    def _fl_roll(self, m, boundary, nxt):
        on, off = self._fx(m, "roll", 2, 1.0)            # half-beat roll on the last beat
        self.session.engine.schedule(m.name, boundary - 1, boundary, on, off)

    def _fl_echo(self, m, boundary, nxt):
        on, off = self._fx(m, "echo", 3, 0.7)            # throw the last word
        self.session.engine.schedule(m.name, boundary - 1, boundary - 0.25, on, off)

    def _fl_flanger(self, m, boundary, nxt):
        on, off = self._fx(m, "flanger", 6, 0.55)        # into a calm phrase
        self.session.engine.schedule(m.name, boundary, boundary + 8, on, off)

    def _fl_sweep(self, m, boundary, nxt):
        def on():
            m.color_fx = "filter"
            m.color = 0.45

        def off():
            m.color = 0.0
        self.session.engine.schedule(m.name, boundary - 2, boundary, on, off)

    def _fl_riser(self, m, boundary, nxt):
        engine = self.session.engine
        engine.schedule(m.name, boundary - 8, boundary - 7.5, lambda: self._sample("riser"), lambda: None)
        engine.schedule(m.name, boundary, boundary + 0.5, lambda: self._sample("boom"), lambda: None)

    # ---- 3 songs ----------------------------------------------------------

    def _fits_as_layer(self, m, keys, meta):
        """Ready in the stems cache, within 3% in tempo (its vocal stays in key
        once synced) and in a key that fits: (score, lower is better) or None."""
        digest = stems.lookup(keys) if keys else None
        if not digest or not os.path.exists(stems.instrumental_path(digest)):
            return None
        ratio = mixer.tempo_ratio(m.live_bpm(), (meta or {}).get("bpm"))
        if not ratio or abs(math.log(ratio)) > 0.03:
            return None
        steps = mixer.key_distance(m.meta.get("camelot"), meta.get("camelot"))
        if steps > 1:
            return None
        return abs(math.log(ratio)) * 10 + steps + abs((meta.get("energy") or 0.5) - (m.meta.get("energy") or 0.5))

    def _upcoming_item(self, m):
        """The song waiting on the other deck, if it can be teased over this one
        (what a DJ does: a taste of the next tune before mixing into it)."""
        other = self.session.engine.decks["B" if m.name == "A" else "A"]
        if not other.loaded or other.playing:
            return None
        keys = [k for k in other.info.get("keys") or [] if k]
        meta = dict(other.meta or {}, bpm=other.bpm)
        if self._fits_as_layer(m, keys, meta) is None:
            return None
        return {"title": other.info.get("title"), "artist": other.info.get("artist"), "keys": keys,
                "query": other.info.get("query"), "thumbnail": other.info.get("thumbnail")}

    def _pick_third(self, m):
        """Index of a crate song to layer over m: it must be ready to load from
        the stems cache, within 3% in tempo (so its vocal stays in key once
        synced) and in a key that fits."""
        best = None
        for index, item in enumerate(self.session.crate.items()[:60]):
            keys = [k for k in item.get("keys") or [] if k]
            score = self._fits_as_layer(m, keys, mixer.cache.get(*keys) or {} if keys else {})
            if score is None:
                continue
            if best is None or score < best[0]:
                best = (score, index)
        return best[1] if best else None

    async def _third_song(self, m):
        """3 songs: in a coming chorus of the playing song, its own vocal steps
        out and a third song's best sung phrase rides its beat (deck C, synced),
        then the third song plays next. One layer per song."""
        from dj import LAYER
        if not self.three or self.plan is None or not m.has_stems or not m.bpm:
            return
        session, engine = self.session, self.session.engine
        key = (m.name, m.wave_id)
        layer = self.layer
        if layer and layer["for"] != key:
            layer = self.layer = None
        if layer is None:
            if key in self.layered:
                return
            s = structure(m)
            current = m.beat_at(m.seconds)
            target = next((i for i, p in enumerate(s["phrases"]) if p["big"] and i * PHRASE >= current + 24
                           and (i + 1) * PHRASE + 8 <= self.plan.start_beat), None) if s else None
            if target is None:
                return
            self.layered.add(key)
            item = self._upcoming_item(m)
            if item is None:
                # Not the next song: another one from the queue, which then plays next.
                index = self._pick_third(m)
                if index is None:
                    return
                item = await session.crate.take(index)
                if not item:
                    logger.info("Real DJ %s: third song: the crate changed, no layer", session.key)
                    return
                self.teased = item
            self.layer = {"for": key, "phrase": target, "title": item.get("title"), "stage": "loading"}
            session.load_in_background(LAYER, item)
            logger.info("Real DJ %s: third song %r for phrase %d of %r", session.key, item.get("title"),
                        target, m.info.get("title"))
            return
        if layer["stage"] != "loading" or session._loading(LAYER):
            return
        c = engine.decks[LAYER]
        sc = structure(c) if c.loaded else None
        prof = beat_profile(c) if c.loaded else None
        k = layer["phrase"]
        if not sc or prof is None or m.beat_at(m.seconds) > k * PHRASE - 2:
            layer["stage"] = "skipped"
            logger.info("Real DJ %s: third song %r skipped (%s)", session.key, layer["title"],
                        "no stems or beat grid" if not sc or prof is None else "its phrase went by while loading")
            return
        # Its best sung phrase: the most singing, a chorus if it can.
        best = max(range(len(sc["phrases"])), key=lambda j: vocal_coverage(prof, j * PHRASE, (j + 1) * PHRASE)
                   + (0.2 if sc["phrases"][j]["big"] else 0.0))
        if vocal_coverage(prof, best * PHRASE, (best + 1) * PHRASE) < 0.5:
            layer["stage"] = "skipped"
            logger.info("Real DJ %s: third song %r skipped (not enough singing)", session.key, layer["title"])
            return

        def on():
            c.seek(c.time_of_beat(best * PHRASE))
            c.xf, c.fader, c.sync, c.phase_snap = "THRU", 1.0, True, True
            c.stem_gain.update(drums=0.0, bass=0.0, other=0.0, vocals=1.0)
            c.playing = True
            m.stem_gain["vocals"] = 0.0
            layer["stage"] = "on air"
            logger.info("Real DJ %s: third song %r sings over %r", session.key, layer["title"], m.info.get("title"))

        def off():
            m.stem_gain["vocals"] = 1.0
            engine.unload(LAYER)
            layer["stage"] = "done"
        with engine.lock:
            engine.schedule(m.name, k * PHRASE, (k + 1) * PHRASE, on, off)
        layer["stage"] = "ready"
        self.touches = (self.touches + ["third_song"])[-20:]
        logger.info("Real DJ %s: third song %r set for phrase %d (its phrase %d)", session.key,
                    layer["title"], k, best)

    def _pull_up_point(self, m, s, phrase, boundary, plan):
        """Where a pull-up rewind would restart the song (seconds), or None.

        Once per song, in its first big section (we're in it and it carries
        on), when the next mix is far enough off to hear the chorus again.
        """
        if self.vibe == "chill" or (m.name, m.wave_id) in self.rewound:
            return None
        phrases = s["phrases"]
        if phrase + 1 >= len(phrases) or not phrases[phrase]["big"] or not phrases[phrase + 1]["big"]:
            return None
        first = phrase
        while first > 0 and phrases[first - 1]["big"]:
            first -= 1
        if s["big"] and first != s["big"][0]:
            return None                  # only the first chorus
        replay = boundary - first * PHRASE
        if plan.start_beat - boundary < replay + 2 * PHRASE:
            return None
        return m.time_of_beat(first * PHRASE)

    def _fl_scratch(self, m, boundary, word):
        """Two beats of baby scratches on a word from this phrase (on the vocal
        alone when there are stems), landing back on the one."""
        from dj import scratch_gesture
        engine = self.session.engine

        def on():
            if engine.transition is None:
                engine.start_gesture(scratch_gesture(m, beats=2, at=word, vocals_only=m.has_stems))
        engine.schedule(m.name, boundary - 2, boundary - 1.9, on, lambda: None)

    def _fl_rewind(self, m, boundary, to_seconds):
        """A pull-up: spin the record back and play the chorus again (hype:
        with an air horn as it drops back in)."""
        from dj import rewind_gesture
        engine = self.session.engine
        self.rewound.add((m.name, m.wave_id))
        horn = (lambda: self._sample("horn")) if VIBES[self.vibe]["horn"] else None

        def on():
            if engine.transition is None:
                engine.start_gesture(rewind_gesture(m, to_seconds, on_restart=horn))
        engine.schedule(m.name, boundary - 0.25, boundary - 0.15, on, lambda: None)

    def _hook_loop(self, deck, beat, length, repeats, drop_drums=False, at=None):
        """Loop `length` beats from the word at `at` seconds (else from grid
        beat `beat`) `repeats` times, then carry on where the song would have
        been (slip), so it stays on the phrase. With drop_drums the drums cut
        out while the word repeats. Armed half a beat early, so a grid that's
        a little late still catches the word from its start."""
        engine = self.session.engine
        state = {}

        def off():
            deck.loop_on = False
            deck.end_slip()
            deck.slip = state.get("slip", False)
            if "drums" in state:
                deck.stem_gain["drums"] = state["drums"]

        def on():
            state["slip"] = deck.slip
            deck.slip = True
            deck.shadow = deck.pos
            deck.loop_in = at if at is not None else deck.time_of_beat(beat)
            deck.loop_out = deck.loop_in + length * deck.beat_seconds
            deck.loop_on = True
            rate = max(0.05, deck.base_rate())
            lead_in = max(0.0, deck.loop_in - deck.seconds)
            if drop_drums and deck.has_stems and engine.transition is None:
                state["drums"] = deck.stem_gain["drums"]
                engine.schedule_after(lead_in / rate, lambda: deck.stem_gain.update(drums=0.0))
            # Inside the loop the deck's beat stands still, so the end is timed:
            # the way in to the word, then the repeats.
            engine.schedule_after((lead_in + repeats * length * deck.beat_seconds) / rate, off)
        engine.schedule(deck.name, beat - 0.5, beat + 0.5, on, lambda: None)

    def _fl_slip_loop(self, m, boundary, nxt):
        """A stutter: the last two beats loop on half a beat, then the song
        carries on where it would have been (slip), right on the one."""
        state = {}

        engine = self.session.engine

        def off():
            m.loop_on = False
            m.end_slip()
            m.slip = state.get("slip", False)

        def on():
            state["slip"] = m.slip
            m.slip = True
            m.shadow = m.pos
            m.loop_in = m.time_of_beat(boundary - 2)
            m.loop_out = m.loop_in + 0.5 * m.beat_seconds
            m.loop_on = True
            # Inside the loop the deck's beat stands still, so the end is
            # timed: two beats of real time from here.
            engine.schedule_after(2 * m.beat_seconds / max(0.05, m.base_rate()), off)
        engine.schedule(m.name, boundary - 2, boundary - 1.9, on, lambda: None)
