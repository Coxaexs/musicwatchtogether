"""What the DJ does inside one song, as a script, played off air. Nothing of the live booth is touched.

    <bot>/env/bin/python -B moments.py <scripts.json> <out folder> [<song> ...]      a wav and an mp3 per script, facts.json

A script counts in the song's own beats, those of the bot's straight grid, or with "true": true the real ones (alike.py: they follow the
drummer, beat 0 is a bar, and the two counts differ by whole bars). "marks": [[from, to], ...] come back in seconds in facts.json.

    {"song": yt, "kind": "strip_return", "window": [252, 320], "lands": 292,
     "lanes":  {"bass": [[276, 0], [292, 1]], "other": [[280, 0, 4], [292, 1]]},     from that beat on; third number: over so many beats
     "sends":  {"reverb": [[284, 0.3], [292, 0]], "echo": [[286, 0.5], [288, 0]]},   of the voice
     "hats":   [[284, 288]],                                                         the drums without their kick
     "swell":  2,                                                                    a breath in before the landing, so many beats
     "swells": [224],                                                                and before these beats too
     "loops":  [{"steps": [[264, 264, 4], [268, 264, 2], [270, 264, 1]]}],            music that comes round: at, from, so many beats
     "insert": {"at": 292, "beats": 12, "voice": [[from, to, at, gain], ...], "drums": [[at, beats, highpass Hz, level]],
                "snare": [at, ...]},                                                 bars put in before the landing; at: beats into them
     "inserts": [...],                                                               or several of those
     "guests": [{"loop": id, "from": 160, "to": 191.5, "like": ["guitar", "other"], "db": 0, "turn": 0}]}

More effects, each a list ("music": everything but the voice):

     "brakes": [[at, beats, "music"|"all"]]           a tape that is stopped: slower and lower until it stands
     "backs":  [[lands, src, beats, gain]]            so many beats of the music from `src`, backwards, ending on `lands`
     "gates":  [[from, to, "x.xx.x.x", "music"]]      chopped in sixteenths; a fifth value = steps to a beat, where that is not 4
     "half":   [[from, to]]                           the song's own drums at half the pace
     "twins":  [[from, to, semitones, dB]]            the voice a second time, higher or lower
     "phones": [[from, to]]                           the voice as if through a telephone
     "sides":  [[beat, -1..1, over]]                  where the voice stands between the ears
     "under":  [[from, to, Hz, Hz, "music"|"all"]]    under water: only what lies below, gliding from one height to the other
     "tails":  [[at, beats, gain]]                    the music's last beats before `at` ring on in a hall
     "claps":  [[beat, ...]]                          the song's own snare in a hall
     "slowed": [from, speed]                          the ending gets slower, down to that speed

Changes at once end just before the drum hit they belong to, so the hit comes whole."""
import json
import os
import subprocess
import sys

import numpy as np
from scipy import signal

SR, PARTS = 48_000, ("drums", "bass", "vocals", "guitar", "piano", "other")
EDGE, EARLY = 0.010, 0.006          # how long a cut takes, and how long before the beat it is over
CACHE = os.environ.get("DJ_CACHE") or os.path.expanduser("~/.cache/dj-moments")
LOUD = 0.2                          # what the untouched song comes to in its window (-14 dB)


class Song:
    """A song's parts by beats of its own grid."""

    def __init__(self, deck):
        self.deck, self.first, self.beat = deck, deck.first_beat, deck.beat_seconds

    def time(self, beat):
        return self.first + beat * self.beat

    def part(self, name, t0, t1):
        """Float32 (n, 2) of one part (or "all") between two of the song's seconds; silence beyond its ends."""
        a, b = round(t0 * SR), round(t1 * SR)
        d, n = self.deck, len(self.deck.audio)
        i, j = min(max(0, a), n), min(max(0, b), n)
        get = lambda x: x[i:j].astype(np.float32) / 32768
        extra = [get(d.extra[k]) for k in (0, 1)] if d.extra is not None and name in ("guitar", "piano", "other") else None
        if name == "all":
            x = get(d.audio)
        elif name in PARTS[:3]:
            x = get(d.stems[PARTS.index(name)])
        elif name in PARTS[3:5]:
            x = extra[PARTS.index(name) - 3] if extra else np.zeros((j - i, 2), np.float32)
        else:
            x = get(d.audio) - sum(get(d.stems[k]) for k in range(3)) - (sum(extra) if extra else 0)
        if a >= n or b <= 0:
            return np.zeros((b - a, 2), np.float32)
        return np.pad(x, ((i - a, b - j), (0, 0))) if i > a or j < b else x


class TrueSong(Song):
    """The same by the beats the song really has (alike.features), so that a drummer who drifts is followed."""

    def __init__(self, deck, times, offset=0.0):
        super().__init__(deck)
        self.times, self.beat = np.asarray(times) - offset, float(np.median(np.diff(times)))

    def time(self, beat):
        t, n = self.times, len(self.times)
        if beat < 0:
            return float(t[0] + beat * self.beat)
        if beat > n - 1:
            return float(t[-1] + (beat - n + 1) * self.beat)
        return float(np.interp(beat, np.arange(n), t))


def ramp(points, times):
    """The value of [(seconds, value), ...] at each of `times`; held before the first and after the last."""
    xs, ys = zip(*points)
    return np.interp(times, xs, ys).astype(np.float32)


def lane_points(lane, at, beat, rest):
    """A lane's steps as points in seconds: `at` gives the second of a beat."""
    points, now = [(at(lane[0][0]) - 1.0, rest)], rest
    for step in lane:
        t, value, over = at(step[0]) - EARLY, step[1], (step[2] * beat if len(step) > 2 else 0)
        points += [(t, now), (t + over, value)] if over else [(t - EDGE, now), (t, value)]
        now = value
    return sorted(points, key=lambda p: p[0])


def edges(x, fade_in=0.004, fade_out=0.015):
    x = x.copy()
    a, b = min(len(x), int(fade_in * SR)), min(len(x), int(fade_out * SR))
    x[:a] *= np.linspace(0, 1, a, dtype=np.float32)[:, None]
    x[len(x) - b:] *= np.linspace(1, 0, b, dtype=np.float32)[:, None]
    return x


def cut_low(x, hz, order=2):
    return signal.sosfilt(signal.butter(order, hz, "highpass", fs=SR, output="sos"), x, axis=0).astype(np.float32)


def cut_high(x, hz, order=2):
    return signal.sosfilt(signal.butter(order, hz, "lowpass", fs=SR, output="sos"), x, axis=0).astype(np.float32)


_room = None


def room():
    """A hall as an impulse: two seconds of noise dying away, darker as it goes."""
    global _room
    if _room is None:
        rng, n = np.random.default_rng(7), int(2.4 * SR)
        t = np.arange(n) / SR
        x = rng.normal(size=(n, 2)).astype(np.float32)
        x = cut_low(x * np.exp(-t * 6.9 / 2.2)[:, None], 260) * 0.55 + cut_high(cut_low(x * np.exp(-t * 6.9 / 1.1)[:, None], 260), 7000) * 0.45
        x[: int(0.004 * SR)] *= np.linspace(0, 1, int(0.004 * SR))[:, None]
        _room = np.pad(x / np.sqrt((x ** 2).sum(axis=0)), ((int(0.018 * SR), 0), (0, 0))).astype(np.float32)
    return _room


def reverb(x):
    return signal.fftconvolve(x, room(), axes=0).astype(np.float32)


def echo(x, seconds, back=0.52, times=7):
    """Repeats of x, each a little quieter and darker."""
    step, out = int(seconds * SR), np.zeros((len(x) + int(seconds * SR) * times, 2), np.float32)
    wet = cut_low(x, 300)
    for k in range(1, times + 1):
        wet = cut_high(wet, 5200) * (back if k > 1 else 1.0)
        out[k * step: k * step + len(x)] += wet
    return out


def level(x):
    return float(np.sqrt(np.mean(np.square(x)))) if len(x) else 0.0


def true_place(loop, deck, bars):
    """The loop moved onto its own song's beat and bar. The crate knows its place only roughly (35 to 200 ms off),
    which nobody forgives a drum kit. `deck`: that song, `bars`: its bar starts (djbrain.downbeats)."""
    start = min(bars, key=lambda t: abs(t - loop["start"]))
    beat, n = deck.beat_seconds, loop["beats"]
    a = start - 0.2
    m = deck.stems[0][int(a * SR): int((start + (n + 1) * beat) * SR)].astype(np.float32).mean(axis=1) / 32768
    hop = SR // 500
    e = 20 * np.log10(np.sqrt((m[: len(m) // hop * hop].reshape(-1, hop) ** 2).mean(axis=1)) + 1e-4)
    rise = np.maximum(0, np.diff(e, prepend=e[0])) * (e > e.max() - 30)
    rise = np.convolve(np.minimum(rise, 12), np.hanning(9), "same")
    best = (-1.0, start, beat)
    for b in beat * np.linspace(0.985, 1.015, 31):
        for t in np.arange(start - 0.07, start + 0.0701, 0.002):
            i = np.round((t - a + np.arange(n) * b) * 500).astype(int)
            hit = float(rise[i[(i >= 0) & (i < len(rise))]].sum())
            if hit > best[0]:
                best = (hit, float(t), float(b))
    return dict(loop, start=best[1] - 0.004, bpm=60 / best[2])


def even(x, how=0.6):
    """A part played by somebody else, its loud strokes and its quiet ones brought closer together, and not all on one side."""
    x = np.column_stack([0.7 * x[:, 0] + 0.3 * x[:, 1], 0.3 * x[:, 0] + 0.7 * x[:, 1]])
    smooth = signal.butter(1, 5, fs=SR, output="sos")
    loud = np.sqrt(np.maximum(signal.sosfiltfilt(smooth, (x ** 2).mean(axis=1)), 1e-9))
    return (x * np.clip((loud / level(x)) ** -how, 0.35, 1.8)[:, None]).astype(np.float32)


def drag(x, speed):
    """x played at a changing speed (one value per sample of the result), as a tape does: pitch goes with it."""
    at = np.cumsum(speed) - speed[0]
    at = at[at < len(x) - 1]
    grid = np.arange(len(x))
    return np.column_stack([np.interp(at, grid, x[:, k]) for k in (0, 1)]).astype(np.float32)


def shifted(x, semitones):
    """x higher or lower at the same pace, the voice keeping its colour."""
    out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "pipe:0", "-af",
                          "rubberband=pitch=%f:formant=preserved:pitchq=quality" % 2 ** (semitones / 12), "-f", "f32le", "pipe:1"], input=x.astype("<f4").tobytes(), capture_output=True, check=True, timeout=60).stdout
    y = np.frombuffer(out, "<f4").reshape(-1, 2)
    return np.pad(y[: len(x)], ((0, max(0, len(x) - len(y))), (0, 0)))


def phone(x):
    y = cut_high(cut_low(x, 420, 4), 3000, 4)
    y = np.repeat(y.mean(axis=1, keepdims=True), 2, axis=1)
    return (np.tanh(y * 6 / (np.abs(y).max() + 1e-6)) * level(x) / (level(np.tanh(y * 6 / (np.abs(y).max() + 1e-6))) + 1e-9) * 0.9).astype(np.float32)


def under(x, hz0, hz1):
    """Only what lies below a height that glides from hz0 to hz1."""
    f, t, z = signal.stft(x.T, SR, nperseg=2048, noverlap=1536)
    height = hz0 * (hz1 / hz0) ** np.clip(t / (len(x) / SR), 0, 1)
    y = signal.istft(z / np.sqrt(1 + (f[:, None] / height[None, :]) ** 6), SR, nperseg=2048, noverlap=1536)[1].T[: len(x)]
    return np.pad(y, ((0, len(x) - len(y)), (0, 0))).astype(np.float32)


class Canvas:
    def __init__(self, seconds):
        self.x = np.zeros((int(seconds * SR) + 4 * SR, 2), np.float32)

    def put(self, x, at, gain=1.0):
        i = round(at * SR)
        if i < 0:
            x, i = x[-i:], 0
        x = x[: max(0, len(self.x) - i)]
        self.x[i: i + len(x)] += x * gain


def snare(song, near):
    """The song's own snare: the hit on beat 2 or 4 near `near` that stands out most above its kick."""
    best = None
    for beat in range(int(near), int(near) + 32):
        if beat % 2:
            hit = song.part("drums", song.time(beat) - 0.004, song.time(beat) + 0.16)
            clear = level(cut_low(hit, 400)) * 2 - level(cut_high(hit, 120))
            if best is None or clear > best[0]:
                best = (clear, hit)
    return edges(best[1], 0.002, 0.06)


def play(song, script, raw=False):
    """(the sound as float32 (n, 2) seconds from its start to the landing). raw: as loud as the song's own file, for the booth to play."""
    w0, w1 = script["window"]
    puts = sorted(script.get("inserts") or [i for i in [script.get("insert")] if i], key=lambda i: i["at"])
    beat, where = song.beat, lambda b: song.time(b) - song.time(w0) + sum(i["beats"] for i in puts if b >= i["at"] - 1e-6) * song.beat
    canvas = Canvas(where(w1))
    lanes, sends = script.get("lanes") or {}, script.get("sends") or {}
    # The song itself, in one piece or with room between its pieces.
    cuts = [w0, *(i["at"] for i in puts), w1]
    pieces = list(zip(cuts, cuts[1:]))
    for b0, b1 in pieces:
        early = EARLY + EDGE if b0 > w0 else 0.0
        t0, t1 = song.time(b0) - early, song.time(b1) - (EARLY if b1 < w1 else 0)
        x, times = song.part("all", t0, t1), np.arange(round(t1 * SR) - round(t0 * SR)) / SR + t0
        for name, lane in lanes.items():
            gain = ramp(lane_points(lane, song.time, beat, 1.0), times)
            if (gain != 1).any():
                x = x + song.part(name, t0, t1) * (gain - 1)[:, None]
        for a, b in script.get("hats") or ():
            on = ramp([(song.time(a) - EARLY - EDGE, 0), (song.time(a) - EARLY, 1), (song.time(b) - EARLY - EDGE, 1), (song.time(b) - EARLY, 0)], times)
            if on.any():
                drums = song.part("drums", t0, t1)
                x = x + (cut_low(drums, 900) - drums) * on[:, None]
        def window(a, b):
            return ramp([(song.time(a) - EARLY - EDGE, 0), (song.time(a) - EARLY, 1), (song.time(b) - EARLY - EDGE, 1), (song.time(b) - EARLY, 0)], times)[:, None]

        def within(a, b):
            return a < b1 and b > b0

        voices = lambda: song.part("vocals", t0, t1)
        for a, b, *_ in script.get("phones") or ():
            if within(a, b):
                x = x + (phone(voices() * window(a, b)) - voices() * window(a, b))
        if script.get("sides"):
            place = ramp(lane_points(script["sides"], song.time, beat, 0.0), times)
            if place.any():
                v = voices()
                turned = v.mean(axis=1, keepdims=True) * np.column_stack([np.sqrt(np.clip(1 - place, 0, 2)), np.sqrt(np.clip(1 + place, 0, 2))])
                x = x + (turned - v) * np.minimum(1, np.abs(place) * 4)[:, None]
        for a, b, pattern, what, *steps in script.get("gates") or ():
            if within(a, b):
                part = song.part("all", t0, t1) - voices() if what == "music" else song.part(what, t0, t1)
                points = []
                per = steps[0] if steps else 4
                for k in range(round((b - a) * per)):
                    if pattern[k % len(pattern)] != "x":
                        c = song.time(a + k / per) - EARLY
                        points += [(c - 0.006, 0), (c, 1), (c + beat / per - 0.006, 1), (c + beat / per, 0)]
                x = x - part * (ramp(points, times) * 0.94)[:, None]
        for a, b, *_ in script.get("half") or ():
            if within(a, b):
                drums = song.part("drums", t0, t1)
                x = x + (cut_low(drums, 6500) * 0.7 - drums) * window(a, b)
        for a, b, hz0, hz1, what in script.get("under") or ():
            if within(a, b):
                i, j = (np.searchsorted(times, song.time(q) - EARLY) for q in (a, b))
                part = song.part("all", t0, t1)[i:j] - (voices()[i:j] if what == "music" else 0)
                fade = np.minimum(1, np.minimum(np.arange(j - i), np.arange(j - i)[::-1]) / (0.02 * SR))[:, None]
                x[i:j] += (under(part, hz0, hz1) - part) * fade
        for at, beats, what in script.get("brakes") or ():
            if within(at, at + beats):
                x = x - (song.part("all", t0, t1) - (voices() if what == "music" else 0)) * window(at, at + beats)
        if b0 > w0 or b1 < w1:
            x = edges(x, EDGE if b0 > w0 else 0.0005, EDGE if b1 < w1 else 0.0005)
        canvas.put(x, where(b0) - early)
        voice = {}
        for kind, lane in sends.items():
            gain = ramp(lane_points(lane, song.time, beat, 0.0), times)
            if gain.any():
                voice[kind] = song.part("vocals", t0, t1) * gain[:, None]
        if "reverb" in voice:
            canvas.put(reverb(voice["reverb"]), where(b0) - early)
        if "echo" in voice:
            canvas.put(echo(voice["echo"], 0.75 * beat), where(b0) - early)
    for loop in script.get("loops") or ():
        # The music (without the voice) of a few beats, again and again; the lanes keep the song's own quiet meanwhile.
        for at, src, beats in loop["steps"]:
            t0, t1 = song.time(src) - EARLY - EDGE, song.time(src + beats) - EARLY
            x = song.part("all", t0, t1) - song.part("vocals", t0, t1)
            canvas.put(edges(x, EDGE, EDGE), where(at) - EARLY - EDGE)
    for put_in in puts:
        start = where(put_in["at"]) - put_in["beats"] * beat
        ahead = 2 * beat                                    # a word may begin before the first of these beats
        build, sung = Canvas(put_in["beats"] * beat + ahead), Canvas(put_in["beats"] * beat + ahead)
        for a, b, at, *more in put_in.get("voice") or ():       # more: how loud, how many semitones higher, where between the ears (-1..1)
            gain, higher, place = (*more, *(1.0, 0, 0)[len(more):])
            x = song.part("vocals", song.time(a) - 0.012, song.time(b))
            if higher:
                x = shifted(x, higher)
            if place:
                x = x.mean(axis=1, keepdims=True) * np.array([[np.sqrt(1 - place), np.sqrt(1 + place)]], np.float32)
            sung.put(edges(x, 0.006, 0.03), at * beat - 0.012 + ahead, gain)
        for at, beats, hz, gain in put_in.get("drums") or ():
            src = put_in.get("drums_from", put_in["at"])            # a song that ends here has no drums of its own after it
            bar = song.part("drums", song.time(src), song.time(src + beats))
            build.put(edges(cut_low(bar, hz), 0.003, 0.008), at * beat + ahead, gain)
        if put_in.get("snare"):
            hit = snare(song, put_in.get("snare_from", put_in["at"]))
            for k, at in enumerate(put_in["snare"]):
                build.put(hit, at * beat - 0.004 + ahead, 0.35 + 0.5 * k / len(put_in["snare"]))
        loud, end = put_in.get("level", 0.85), start + put_in["beats"] * beat
        canvas.put(build.x, start - ahead, loud)
        canvas.put(sung.x, start - ahead, loud)
        # The hall and the echoes give way as the song lands: it has to come clean.
        wet = reverb(sung.x) * put_in.get("reverb", 0.3)
        if put_in.get("echo"):
            more = echo(sung.x, 0.75 * beat) * put_in["echo"]
            n = max(len(wet), len(more))
            wet = np.pad(wet, ((0, n - len(wet)), (0, 0))) + np.pad(more, ((0, n - len(more)), (0, 0)))
        away = ramp([(end - 0.02, 1.0), (end + 0.35 * beat, 0.0)], start - ahead + np.arange(len(wet)) / SR)
        canvas.put(wet * away[:, None], start - ahead, loud)
    music = lambda a, b: song.part("all", song.time(a), song.time(b)) - song.part("vocals", song.time(a), song.time(b))
    for at, beats, what in script.get("brakes") or ():
        n = int(beats * beat * SR)
        x = song.part("all", song.time(at), song.time(at + beats)) if what == "all" else music(at, at + beats)
        x = drag(x, np.linspace(1, 0.02, n) ** 0.8)
        x *= np.linspace(1, 0.25, len(x), dtype=np.float32)[:, None] ** 0.7
        canvas.put(edges(x, 0.004, 0.12), where(at) - EARLY)
    for to, src, beats, gain in script.get("backs") or ():
        x = music(src, src + beats)[::-1] * np.linspace(0.05, 1, round(song.time(src + beats) * SR) - round(song.time(src) * SR), dtype=np.float32)[:, None] ** 1.3
        canvas.put(edges(x, 0.05, 0.006), where(to) - len(x) / SR - EARLY, gain)
    for a, b, *_ in script.get("half") or ():
        hit = snare(song, a)
        kick = edges(cut_high(song.part("drums", song.time(a) - 0.004, song.time(a) + 0.24), 1800), 0.002, 0.08)
        for k in range(0, round(b - a), 4):
            for at, x, gain in ((0, kick, 1.1), (1.5, kick, 0.7), (2, hit, 1.15)):
                canvas.put(x, where(a + k + at) - 0.004, gain)
            canvas.put(reverb(hit)[: int(1.5 * beat * SR)] * 0.35, where(a + k + 2) - 0.004)
    for a, b, semitones, db in script.get("twins") or ():
        x = shifted(song.part("vocals", song.time(a), song.time(b)), semitones) * 10 ** (db / 20)
        canvas.put(edges(x, 0.03, 0.08), where(a))
        canvas.put(reverb(x) * 0.18, where(a))
    for at, beats, gain in script.get("tails") or ():
        canvas.put(edges(reverb(cut_low(music(at - beats, at), 180))[int(beats * beat * SR):], 0.004, 0.3), where(at) - EARLY, gain)
    if script.get("claps"):
        hit = snare(song, script["claps"][0])
        hit = np.pad(hit, ((0, int(1.2 * SR)), (0, 0)))
        hit = hit + reverb(hit)[: len(hit)] * 0.5
        for at in script["claps"]:
            canvas.put(hit, where(at) - 0.004, 0.55)
    lands = where(script["lands"])
    for b in ([script["lands"]] + list(script.get("swells") or ())) if script.get("swell") else ():
        # The landing's own first hit, run backwards through the hall: a breath in that ends on the beat.
        hit = song.part("all", song.time(b) - 0.004, song.time(b) + 0.35)
        tail = reverb(edges(hit, 0.002, 0.1))[: int(script["swell"] * beat * SR)][::-1]
        tail = tail * np.linspace(0, 1, len(tail), dtype=np.float32)[:, None] ** 1.5
        whole = level(song.part("all", song.time(b), song.time(b + 8)))
        canvas.put(edges(tail, 0.05, 0.004), where(b) - len(tail) / SR - 0.004, script.get("swell_level", 0.5) * whole / (level(tail[-int(0.25 * SR):]) + 1e-6))
    for g in script.get("guests") or ():
        audio, title = borrowed(g["loop"], 60 / beat, g.get("shift", 0))
        audio = np.roll(audio, round(g.get("turn", 0) * beat * SR), axis=0)
        length = round((g["to"] - g["from"]) * beat * SR)
        own = [level(sum(song.part(p, song.time(a), song.time(b)) for p in g["like"])) for a, b in [g.get("as_at") or (g["from"], g["to"])]][0]
        x = np.tile(audio, (length // len(audio) + 2, 1))[: length + int(EDGE * SR)]
        x = edges(x, 0.004, g.get("out", 0.02))
        canvas.put(x, where(g["from"]) - 0.003, own / (level(audio) + 1e-6) * 10 ** (g.get("db", 0) / 20))
        script.setdefault("titles", []).append(title)
    x = canvas.x[: int(where(w1) * SR)]
    if script.get("slowed"):
        at, speed = script["slowed"]
        i = round(where(at) * SR)
        n = int((len(x) - i) / ((1 + speed) / 2))
        slow = drag(x[i:], np.linspace(1, speed, n))
        x = np.concatenate([x[:i], slow + reverb(slow)[: len(slow)] * np.linspace(0, 0.35, len(slow), dtype=np.float32)[:, None]])
    if raw:
        return x, lands
    # Every version of a song alike, and every song about as loud as the next.
    x = edges(x, 0.6, 1.6) * LOUD / level(song.part("all", song.time(w0), song.time(w1)))
    over = np.abs(x) > 0.8                                  # the booth's limiter
    x[over] = np.sign(x[over]) * (0.8 + 0.2 * np.tanh((np.abs(x[over]) - 0.8) / 0.2))
    return x, lands


def save(x, path):
    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
    for args, name in ((["-c:a", "libmp3lame", "-b:a", "192k"], path + ".mp3"), ([], path + ".wav")):
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "2", "-i", "pipe:0", *args, name], input=pcm, check=True, timeout=120)


class Piece:
    """The stretch of a song that its scripts need, kept on disk: home has little memory, and a whole song takes 300 MB."""

    def __init__(self, path):
        with np.load(path) as d:
            self.audio, self.stems, self.extra = d["audio"], d["stems"], d["extra"] if "extra" in d.files else None
            self.first_beat, self.beat_seconds = float(d["first"]), float(d["beat"])
            self.offset = float(d["offset"]) if "offset" in d.files else 0.0


def piece(yt, windows, times=None):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "%s%s-%g-%g.npz" % ("true-" if times is not None else "", yt, min(w[0] for w in windows), max(w[1] for w in windows)))
    if not os.path.exists(path):
        import booth
        d = booth.deck("A", yt)
        place = d.time_of_beat if times is None else TrueSong(d, times).time
        a = max(0, int((place(min(w[0] for w in windows)) - 3) * SR))
        b = min(len(d.audio), int((place(max(w[1] for w in windows)) + 25) * SR))
        kept = {"audio": d.audio[a:b], "stems": d.stems[:, a:b], "first": d.first_beat - a / SR, "beat": d.beat_seconds, "offset": a / SR}
        if d.extra is not None:
            kept["extra"] = d.extra[:, a:b]
        part = "%s.%d.part.npz" % (path, os.getpid())          # two runs may want the same song at once
        np.savez(part, **kept)
        os.replace(part, path)
    return Piece(path)


def borrowed(loop_id, bpm, shift=0):
    """(another song's part at this tempo, from its own beat and bar on, that song's title)."""
    path = os.path.join(CACHE, "%s-%.3f-%d.npz" % (loop_id, bpm, shift))
    if not os.path.exists(path):
        import booth
        import djbrain
        import loops
        loop = next(l for l in loops.crate() if l["id"] == loop_id)
        keys = [k for k in loop["keys"] if k.startswith("yt:")]
        there = true_place(loop, booth.deck("B", keys[0][3:]), djbrain.downbeats(keys))
        print("  borrowed from", loop["title"], "start %.3f -> %.3f, bpm %.2f -> %.2f" % (loop["start"], there["start"], loop["bpm"], there["bpm"]), flush=True)
        factor = min((0.5, 1.0, 2.0), key=lambda f: abs(np.log(bpm / there["bpm"] * f)))
        audio = loops.render({"loop": there, "shift": shift, "factor": factor, "tempo": bpm * factor / there["bpm"]}, bpm)
        np.savez(path, audio=audio if loop["part"] == "drums" else even(audio), title=loop["title"])
    with np.load(path) as d:
        return d["audio"], str(d["title"])


def song_of(yt, scripts):
    """The song as its scripts count it."""
    if not scripts[0].get("true"):
        return Song(piece(yt, [s["window"] for s in scripts]))
    import alike
    times = alike.features(yt)["times"]
    deck = piece(yt, [s["window"] for s in scripts], times)
    return TrueSong(deck, times, deck.offset)


def seconds_of(song, script):
    """The script's marks as [start, seconds] in its sound."""
    added = lambda b: sum(i["beats"] for i in script.get("inserts") or () if b > i["at"]) * song.beat
    at = lambda b: song.time(b) - song.time(script["window"][0]) + added(b)
    return [[round(at(a), 1), round(at(b) - at(a), 1)] for a, b in script.get("marks") or ()]


def main():
    sys.path.insert(0, os.path.expanduser("~/huddle-ops/lab"))
    scripts, out = json.load(open(sys.argv[1], encoding="utf-8")), os.path.abspath(sys.argv[2])
    os.makedirs(out, exist_ok=True)
    for yt in sys.argv[3:] or list(dict.fromkeys(s["song"] for s in scripts)):
        mine, facts = [s for s in scripts if s["song"] == yt], {}
        song = song_of(yt, mine)
        for s in mine:
            name = "%s-%s" % (yt, s["kind"])
            x, lands = play(song, s)
            save(x, os.path.join(out, name))
            facts[name] = {"seconds": round(len(x) / SR, 1), "lands": round(lands, 6), "beat": song.beat, "peak": round(float(np.abs(x).max()), 2), "guests": s.get("titles")}
            if s.get("marks"):
                facts[name]["marks"] = seconds_of(song, s)
            print(name, facts[name], flush=True)
        with open(os.path.join(out, yt + ".facts.json"), "w") as f:
            json.dump(facts, f)


if __name__ == "__main__":
    main()
