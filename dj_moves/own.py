"""The DJ writes a song's script itself: where something may happen, what suits the song there, and whether one would hear it.

    <bot>/env/bin/python -B own.py <out.json> <song> [<song> ...]      scripts for moments.py ("own", and "plain" beside it), its reasons printed

1. Places: section starts and beats on which the drums come back, all on the song's real bars (alike.py).
2. Moves: each looks for the room it needs (nobody singing, a line that ends there, drums that keep their pattern ...). LIKING says how
   much a move suits a lively and how much a dramatic song; the numbers come from what was said about 24 effects and three earlier rounds.
3. Every idea is played by itself and compared with the untouched song (heard.py): one that cannot be heard, falls silent or lands
   weaker than the song does by itself is dropped.
4. Of what is left the best set is taken: spread over the song, no two silences near each other, nothing twice."""
import json
import os
import sys

import numpy as np

BOT = os.environ.get("DJ_BOT", "/mnt/harddisk/data/bot/musicbot-main")
sys.path[:0] = [os.path.expanduser("~/huddle-ops/lab"), BOT]
import alike
import heard
import moments as M

#: move: (lively, dramatic).
LIKING = {"half": (1.0, 0.85), "chop": (1.0, 0.3), "chop_sung": (0.8, 0.2), "hook": (0.88, 0.0), "hook_roll": (0.97, 0.0), "hook_climb": (0.8, 0.0), "hook_sides": (0.97, 0.0), "strip": (0.55, 1.0), "sink": (0.5, 0.95), "sung_strip": (0.5, 0.95),
          "breath": (0.6, 0.85), "phone": (0.2, 0.85), "backs": (-0.3, 0.75), "sides": (0.6, 1.05), "rise": (0.65, 0.4)}
NAMES = {"half": "davul yarım hıza iniyor", "chop": "müzik gittikçe sıklaşarak doğranıyor", "chop_sung": "söz sürerken müzik kesik kesik", "hook": "son kelime tekrar ediyor", "hook_roll": "son kelime gittikçe hızlanarak tekrar ediyor",
         "hook_climb": "son kelime her seferinde incelerek tekrar ediyor", "hook_sides": "son kelime bir solda bir sağda tekrar ediyor",
         "strip": "müzik uzun uzun çekilip geri geliyor", "sink": "müzik suya batıp çıkıyor", "sung_strip": "müzik çekiliyor, ses yalnız kalıyor", "breath": "nakarattan önce kısa bir nefes",
         "phone": "ses telefondan geliyor", "backs": "müzik ters sarılıyor", "sides": "kelimeler bir solda bir sağda", "rise": "müzik suyun altından yüzeye çıkıyor"}
QUIET, BIG = {"strip", "sink", "sung_strip", "breath", "backs"}, {"strip", "sink", "sung_strip"}
AGAIN = ("hook", "hook_roll", "hook_climb", "hook_sides")
MUSIC = ("drums", "bass", "guitar", "piano", "other")
HEARD = 1.5             # dB (heard.py): below that three of four were not noticed
LEAST = 0.5             # an idea worth less than this is left out rather than used to fill the song


def mood(yt):
    """0 = dramatic ... 1 = lively, by how the song sounds (CLAP's words, against the whole library)."""
    try:
        said = json.load(open(os.path.join(os.environ.get("DJ_BRAIN_DIR") or os.path.join(BOT, "dj_brain"), "sound.json")))["logits"]
    except (OSError, ValueError, KeyError):
        said = {}
    if yt not in said or len(said) < 20:                        # nobody listened to it yet
        return float(os.environ.get("DJ_LIVELY") or 0.3)
    all_ = np.array(list(said.values()))
    z = (np.array(said[yt]) - all_.mean(axis=0)) / all_.std(axis=0)
    dance, energy, party = z[16], z[40], z[49]                  # "dance pop", "energetic and aggressive", "party music"
    import djbrain
    name = (djbrain.mood(["yt:" + yt]) or {}).get("name")       # what the language model wrote about it
    return float(0.7 * np.clip((dance + energy + party - 0.4) / 1.9, 0, 1) + 0.3 * {"bright": 1, "fierce": 0.7}.get(name, 0))


class Map:
    def __init__(self, yt):
        f = self.f = alike.features(yt)
        self.yt, self.times, self.n, loud = yt, f["times"], len(f["times"]), f["loud"]
        self.voice = (loud[:, 2] > np.percentile(loud[:, 2], 90) - 12) & (loud[:, 2] > loud[:, 6] - 16)
        # Drums a bar at a time: in a slow song every other beat is empty.
        bars = [10 * np.log10((10 ** (loud[i: i + 4, 0] / 10)).mean()) for i in range(0, self.n, 4)]
        self.drums = np.repeat(np.array(bars) > np.percentile(bars, 90) - 9, 4)[: self.n]
        self.music = 10 * np.log10(np.maximum(10 ** (loud[:, 6] / 10) - 10 ** (loud[:, 2] / 10), 1e-8))
        self.loud = loud
        beat_of = lambda t: float(np.interp(t, self.times, np.arange(self.n)))
        self.beat_of = beat_of
        self.sections = [(int(round(beat_of(s["at"]) / 4) * 4), s["label"]) for s in alike.sections_of(yt)]
        self.lines = [dict(l, a=beat_of(l["at"]), b=beat_of(l["end"])) for l in alike.words_of(yt) if l.get("at") is not None and l.get("end") is not None]
        back = [i for i in range(16, self.n - 16, 4) if self.drums[i: i + 4].mean() > 0.7 and self.drums[i - 8: i].mean() < 0.3 and self.drums[i: i + 16].mean() > 0.7]
        # Where the model and the drums name two bars close together, the band's full weight says which one is meant.
        self.landings = []
        for b in sorted({b for b, _ in self.sections if 16 <= b < self.n - 16} | set(back)):
            if self.landings and b - self.landings[-1] < 8:
                if self.step(b) > self.step(self.landings[-1]):
                    self.landings[-1] = b
            else:
                self.landings.append(b)
        # Most songs count in eights. Where nearly all places agree, the odd one is a drum fill before the real place, or after it.
        rest = np.bincount([b % 8 for b in self.landings], minlength=8)
        if rest.max() >= 0.8 * rest.sum():
            right = {b: b if b % 8 == rest.argmax() else b + 4 if self.drummed(b + 4, b + 12) >= self.drummed(b, b + 8) else b - 4 for b in self.landings}
            self.landings = [right[b] for b in self.landings]
            self.sections = [(right.get(b, b), l) for b, l in self.sections]
        # Bars in a stretch without singing on which a phrase of the music begins: something may lead up to those too.
        starts = [b for b, _ in self.sections]
        self.phrases = [b + k for b, e in zip(starts, starts[1:] + [self.n]) for k in range(16, e - b - 7, 8) if self.sung(b + k - 8, b + k + 8) < 0.25 and b + k not in self.landings]

    def step(self, beat):
        """How much more music there is from this beat on than before it, in dB."""
        return float(self.music[beat: beat + 4].mean() - self.music[beat - 4: beat].mean())

    def label(self, beat):
        return next((l for b, l in reversed(self.sections) if b <= beat), "?")

    def sung(self, a, b):
        return float(self.voice[max(0, a): b].mean())

    def drummed(self, a, b):
        return float(self.drums[max(0, a): b].mean())


#: Words that say nothing on their own: "and, and, and".
EMPTY = set("""a an and the so but or if cause because as at by in on of to for from with than then that this these those there theres its it is im ive id ill youre youve youll were weve theyre
are was am be been i he she we they my your his her our their like just only not dont ever what who when where how do does did have has had can could will would should
ve ama ki da de mi mı mu mü bu şu o bir bi her ya hem çünkü gibi için ile en çok daha ne ben sen biz siz ise diye kadar""".split())
VOWELS = set("aeıioöuüâîûéAEIİOÖUÜ")


def written(m):
    """Every sung word in order: (beat it is first heard, beat it ends, letters' ends in seconds, text, how sure the timing is). The first letter's time holds
    the pause or the held note before it as well, so a word begins shortly before that letter ends."""
    out = []
    for l in m.lines:
        for w in l.get("words") or ():
            if len(w) < 5 or not w[3] or "(" in w[2] or ")" in w[2]:           # in brackets: the voices behind
                continue
            begins = w[0] + max(0.0, w[3][0] / 1000 - 0.12)
            out.append((m.beat_of(begins), m.beat_of(w[1]), [w[0] + e / 1000 for e in w[3]], "".join(c for c in w[2] if c.isalpha()), float(w[4])))
    return sorted(out)


def word(m, song, land):
    """(start, end, last vowel, text) in beats: the whole last word sung before `land`, or two when it is very short, as the written words have it. The end is
    `land` itself where the voice runs on into what comes. None without word times, or where a word is sung across the landing."""
    words = [w for w in written(m) if land - 9 < w[0] < land + 6]
    before = [w for w in words if w[0] < land - 0.3]
    if not before:
        return None
    after = next((w[0] for w in words if w[0] >= land - 0.3), land + 9)
    last = before[-1]
    if last[1] > land + 0.3 or land - last[1] > 4:
        return None
    first = last
    if min(last[1], land) - last[0] < 0.42 and len(before) > 1 and last[0] - before[-2][1] < 0.3:       # "ol": "benim ol"
        first = before[-2]
    if last[3].replace("İ", "i").lower() in EMPTY or min(first[4], last[4]) < 0.04:
        return None
    # Its start, moved to the quietest moment close by, so that nothing of the word before it is heard.
    fine = lambda t: M.level(song.part("vocals", t - 0.01, t + 0.01))
    t = song.time(first[0])
    a = m.beat_of(min((t + k / 100 for k in range(-4, 5)), key=lambda x: fine(x) * (1 + 4 * abs(x - t))))
    step = 0.0625
    q = np.arange(first[0], land, step)
    e = np.array([20 * np.log10(M.level(song.part("vocals", song.time(b), song.time(b + step))) + 1e-5) for b in q])
    top = np.percentile(e, 90) if len(e) else -99
    on = e > top - 14
    if top < -34 or on[q < last[1]].mean() < 0.7:
        return None
    b = last[1]                                             # held as long as it sounds
    while b < min(land, after) and on[min(len(on) - 1, int((b - q[0]) / step))]:
        b += step
    if b > min(land, after) - 0.2:
        b = land
    if not 0.42 <= b - a <= 3.7 or land - b > 2.5 or (b - a > 1.95 and land - a > 4.05):
        return None
    text, ends = last[3], last[2]
    k = max((i for i, ch in enumerate(text) if ch in VOWELS), default=0)
    vowel = m.beat_of(ends[k - 1]) if 0 < k < len(ends) and len(ends) == len(text) else None
    return float(a), float(b), vowel, " ".join(w[3] for w in ((first, last) if first is not last else (last,)))


CLIMB = {1: (3,), 2: (0, 4), 3: (0, 3, 5), 4: (0, 2, 4, 5), 5: (0, 0, 2, 4, 5), 6: (0, 0, 2, 4, 5, 7)}


def suits(kind, b, land):
    """How well this way of saying it again goes with where the word ends: quicker and quicker where it runs into the landing, from side to side
    where the voice pauses before it."""
    return 1.0 if kind == ("hook_roll" if b >= land else "hook_sides") else 0.92


def said_again(kind, a, b, vowel, land):
    """Eight beats put in before the landing that say the word again, in one of four ways, always where it stood against the beat: a short word on every beat, a
    longer one on every second, a long one twice. None where that kind does not fit the word."""
    size, at, runs_in = b - a, a - land, b >= land
    long = size > 1.95
    every = (4, 8) if long else (2, 4, 6, 8) if size > 1.15 else (1, 2, 4, 5, 6, 7, 8)
    turns = [t for t in every if t + at >= -0.01]
    final = [a, land + 0.05 if runs_in else b, 8 + at]
    if kind == "hook_roll":
        if long:                            # the whole word once, then its last vowel, quicker and quicker
            if vowel is None or b - vowel < 0.25:
                return None
            said = [[a, b, 4 + at]] + [[vowel, min(b, vowel + d), t, 0.95] for t, d in ((4, 0.9), (5, 0.9), (6, 0.47), (6.5, 0.47), (7, 0.23), (7.25, 0.23), (7.5, 0.23), (7.75, 0.23))]
        else:                               # the word, then its first sound, quicker and quicker, up to the word itself or the landing
            said = [[a, b, t + at] for t in turns if t + at + size <= 6.05]
            if runs_in:
                said += [[a, a + 0.23, 6 + k / 4, 0.95] for k in range(8) if 6.25 + k / 4 <= 8 - size + 1e-6] + [final]
            else:
                said += [[a, a + 0.47, 6, 0.95], [a, a + 0.47, 6.5, 0.95]] + [[a, a + 0.23, 7 + k / 4, 0.95] for k in range(4)]
    else:
        said = [[a, b, t + at] for t in turns[:-1]]
        if kind == "hook_climb":            # a step higher every time
            said = [v + [1, h] for v, h in zip(said, CLIMB.get(len(said), ()))] + [final if runs_in else final + [1, 7]]
        elif kind == "hook_sides":          # left, right, left, right, everywhere
            said = [v + [1.1, 0, -0.95 if n % 2 == 0 else 0.95] for n, v in enumerate(said)] + [final]
        else:
            said.append(final)
    for v, then in zip(said, said[1:]):     # never two at once
        v[1] = min(v[1], v[0] + then[2] - v[2])
    snare = [4, 5, 6, 6.5, 7, 7.25] + ([7.5, 7.75] if kind == "hook_roll" else [])
    return {"at": land, "beats": 8, "voice": [[round(float(x), 4) for x in v] for v in said], "drums": [[0, 4, 300, 0.8], [4, 3.5, 200, 0.85]] if runs_in else [[0, 4, 900, 0.7], [4, 3.5, 350, 0.8]], "snare": snare,
            "echo": 0.0 if kind == "hook_roll" else 0.2}


def chopped(land):
    """Twice as fast from the middle on, and right up to the landing: where it stopped 2.5 beats early the music seemed to freeze."""
    return [[land - 8, land - 4, "x.", "music"], [land - 4, land, "x.", "music", 8]]


def shape(move, L, size=None):
    """(from, to, the script's piece) of a move that lands at L (half and phone: that begins at L)."""
    rest = [k for k in MUSIC if k != "bass"]
    band = ("guitar", "piano", "other")
    if move == "breath":
        return L - 8, L + 1, dict(lanes={"bass": [[L - 8, 0], [L, 1]], **{k: [[L - 4, 0], [L, 1]] for k in rest}}, sends={"reverb": [[L - 4, 0.4], [L, 0]]}, swells=[L])
    if move == "strip":
        size = size or 16
        hats = L - size + size // 3 // 4 * 4 + (0 if size == 24 else 4)
        return L - size, L + 1, dict(lanes={"bass": [[L - size, 0], [L, 1]], "drums": [[hats, 0], [L, 1]], **{k: [[L - 1, 0], [L, 1]] for k in band}}, hats=[[L - size, hats]], tails=[[L - 1, 2, 0.7]], swells=[L])
    if move == "sink":
        return L - 16, L + 1, dict(under=[[L - 16, L, 9000, 220, "music"]])
    if move == "sung_strip":
        return L - 16, L + 1, dict(lanes={"bass": [[L - 16, 0], [L, 1]], "drums": [[L - 8, 0], [L, 1]], **{k: [[L - 12, 0, 4], [L, 1]] for k in band}}, sends={"reverb": [[L - 8, 0.3, 4], [L, 0]]}, swells=[L])
    if move == "chop":
        return L - 8, L + 1, dict(gates=chopped(L), swells=[L])
    if move == "chop_sung":
        return L - 8, L, dict(gates=[[L - 8, L, "x.xx.xx.", "music"]])
    if move == "backs":
        return L - 7, L + 1, dict(lanes={k: [[L - 6, 0, 5], [L, 1]] for k in MUSIC}, backs=[[L, L, 6, 0.9]])
    if move == "rise":
        size = size or 24
        return L - size, L + 1, dict(under=[[L - size, L, 300, 9000, "all"]])
    if move == "half":
        return L, L + 16, dict(half=[[L, L + 16]])
    if move == "phone":
        return L, size, dict(phones=[[L, size]])
    raise ValueError(move)


def placed(m, song, move, seconds):
    """A move somebody asked for by hand: the DJ's own idea of it when it has one there, else the same shape on the nearest beat that fits.
    `seconds` is where the song comes back (half and phone: where it begins)."""
    if move in ("guest", "say", "bed", "twist", "break", "ahead", "soon"):
        raise ValueError("bunun yerini DJ kendi seçiyor")
    at = m.beat_of(seconds)
    where = lambda i: i["part"]["inserts"][0]["at"] if "inserts" in i["part"] else i["mark"][0] if move in ("half", "phone", "sides") else i["mark"][1] - (0 if move == "chop_sung" else 1)
    near = min((i for i in ideas(m, song, 1.0) if i["move"] == move and abs(where(i) - at) <= (2.5 if move in AGAIN else 4)), key=lambda i: abs(where(i) - at), default=None)
    if near:
        return near
    if move == "sides":
        raise ValueError("burada üç kez söylenen bir kelime yok")
    if move == "phone":
        line = min(m.lines, key=lambda l: 0 if l["a"] - 1 <= at <= l["b"] else min(abs(l["a"] - at), abs(l["b"] - at)), default=None)
        if not line or not line["a"] - 5 <= at <= line["b"] + 1:
            raise ValueError("burada söz yok")
        start = round(line["a"] - 0.3, 2)
        a, b, part = shape(move, start, min(int(np.ceil(line["b"])) + 1, start + 17))
    else:
        phase = int(np.bincount([b % 4 for b in m.landings] or [0], minlength=4).argmax())
        L = int(round((at - phase) / 4)) * 4 + phase
        if not 26 <= L <= m.n - 20:
            raise ValueError("şarkının çok başı ya da çok sonu")
        if move in AGAIN:
            said = word(m, song, L)
            put_in = said and said_again(move, *said[:3], L)
            if not put_in:
                raise ValueError("burada tekrar edilecek net bir kelime duyulmuyor")
            a, b, part = L - 3, L + 0.5, dict(inserts=[put_in], swells=[L])
        else:
            a, b, part = shape(move, L)
    return {"move": move, "mark": [a, b], "fit": 1.0, "part": part}


def ideas(m, song, lively=1.0):
    """Every move wherever it has room: {"move", "mark", "fit", "part": a piece of a script}."""
    out, n = [], m.n
    chorus = [b for b, l in m.sections if l == "chorus"]
    last = max((b for b in chorus if m.label(b - 4) != "chorus"), default=None)
    first = min((b for b in m.landings if m.label(b) == "chorus"), default=0)

    def add(move, a, b, fit, **part):
        if a >= 0.1 * n and b <= 0.95 * n:
            out.append({"move": move, "mark": [a, b], "fit": round(float(fit), 2), "part": part})

    def put(move, L, fit, size=None):
        a, b, part = shape(move, L, size)
        add(move, a, b, fit, **part)

    for L in m.landings:
        where, big = L / n, L == last and L > 0.55 * n
        if m.drummed(L, L + 4) < 0.5 and m.drummed(L + 4, L + 12) > 0.9 and m.drummed(L - 8, L) > 0.5:
            L += 4                                                                 # the voice begins alone there, the band a bar later
        by_itself = m.drummed(L, L + 8) < 0.6 or m.drummed(L - 8, L) < 0.5       # the song goes quiet or comes back by itself here
        full = m.loud[L - 4: L, 6].mean() > m.loud[L - 20: L - 4, 6].mean() - 3    # it does not hold its own breath already
        kept_up = m.loud[L: L + 8, 6].mean() > m.loud[L - 8: L, 6].mean() - 1.5       # and what comes is no weaker than what was
        playing = lambda size: m.drummed(L - size - (24 if size > 8 else 16), L - size) > 0.8        # nothing to take away where the band has only just come in
        goes_up = {"chorus": 1.0, "solo": 1.0, "inst": 1.0, "outro": 0.6}.get(m.label(L), 0.75)
        late = 1.15 if big else 0.8 + 0.3 * where
        if not by_itself and kept_up and full:
            if m.sung(L - 4, L) >= 0.5 and playing(8):
                put("breath", L, goes_up * (1.1 if L == first else 0.85))
            size = 24 if m.sung(L - 24, L - 1) <= 0.25 and m.drummed(L - 24, L) > 0.7 else 16
            if m.sung(L - size, L - 1) <= 0.3 and where > 0.25 and playing(size):
                put("strip", L, goes_up * late, size)
            if m.sung(L - 16, L - 1) <= 0.3 and where > 0.15 and playing(16):
                put("sink", L, goes_up * late)
            if m.sung(L - 8, L) >= 0.6 and where > 0.45 and playing(16):
                put("sung_strip", L, goes_up * late)
            if m.sung(L - 8, L - 1) <= 0.25:
                put("chop", L, goes_up)
            elif m.sung(L - 8, L) >= 0.6:
                put("chop_sung", L, goes_up)
            if m.sung(L - 6, L) <= 0.45 and where > 0.4 and playing(8):
                put("backs", L, late)
        if m.drummed(L, L + 8) > 0.6 and m.drummed(L - 24, L - 8) < 0.2 and m.music[L - 24: L].mean() > -30 and where > 0.35:
            size = 32 if m.drummed(L - 32, L - 8) < 0.2 else 24
            put("rise", L, goes_up, size)
        said = word(m, song, L) if 0.2 < where < 0.9 and m.drummed(L, L + 8) > 0.6 and lively > 0.5 else None
        if said:
            fit = (1.0 if m.label(L) == "chorus" or by_itself else 0.85) * (1.0 if L - said[1] < 1.6 else 0.9)
            for kind in AGAIN:
                put_in = said_again(kind, *said[:3], L)
                if put_in:
                    add(kind, L - 3, L + 0.5, fit * suits(kind, said[1], L), inserts=[put_in], swells=[L])
    for L in m.phrases:
        if m.drummed(L - 8, L + 8) > 0.6:
            put("chop", L, 0.95 if any((L - b) % 16 == 0 for b, _ in m.sections) else 0.9)
    # Drums at half the pace: sixteen beats of a steady pattern with the snare on two and four, from a section's start or its middle.
    kick, back = m.f["hits"][:, 0, 0], m.f["hits"][:, 1, 0]
    for b, l in m.sections:
        for a in (b, b + 16):
            if a + 24 > n or m.drummed(a, a + 20) < 0.7 or m.label(a) != l or a < first:
                continue
            one, two, three, four = back[a: a + 16].reshape(4, 4).mean(axis=0)
            if three > 1.5 * one and three > 0.75 * (two + four):       # the snare comes once a bar already: this is half the pace
                continue
            steady = two + four - one - three
            put("half", a, (1.0 if l in ("verse", "bridge", "solo", "inst") else 0.65) * (1.0 if steady > 0 else 0.9) * (1.0 if a == b else 0.9))
    # A line through a telephone: a short one that ends where something starts, or one that is sung a second time.
    for i, l in enumerate(m.lines):
        a, b = l["a"], l["b"]
        if not 3 <= b - a <= 10:
            continue
        L = next((x for x in m.landings if -0.5 <= x - b <= 2.5), None)
        again = i and m.lines[i - 1].get("text") == l.get("text") and l.get("text")
        if L or again:
            end = min(int(np.ceil(b)) + 1, L or n)
            free = lambda x: not any(o["a"] + 0.05 < x < o["b"] - 0.05 for o in m.lines)
            if free(end):
                put("phone", round(a - 0.3, 2), 1.0 if again else 0.9, end)
        # One word three times: left, right, middle, with the music away.
        w = l.get("words") or []
        for j in range(len(w) - 2):
            if len({x[2].strip(" ,.!?").lower() for x in w[j: j + 3]}) == 1 and (j + 3 == len(w)):
                t = [m.beat_of(x[0]) for x in w[j: j + 3]]
                close = int(np.ceil(m.beat_of(w[j + 2][1]) / 4) * 4)
                if all(0.75 <= q - p <= 3 for p, q in zip(t, t[1:])) and close - t[0] <= 9 and rises_at(song, t):
                    s = round(t[0] - 0.15, 2)
                    add("sides", s - 1, close + 1, 1.0, lanes={k: [[np.floor(s), 0], [close, 1]] for k in MUSIC}, sends={"reverb": [[s, 0.35], [t[2], 0.6], [close, 0]]},
                        sides=[[s, 0], [s + 0.05, -0.95, 0.05], [round(t[1] - 0.12, 2), 0.95, 0.08], [round(t[2] - 0.12, 2), 0, 0.08]])
    return out


def rises_at(song, beats):
    """Do words really begin on these beats? Written timings are often off."""
    for b in beats:
        before = M.level(song.part("vocals", song.time(b - 0.3), song.time(b - 0.05)))
        after = M.level(song.part("vocals", song.time(b + 0.05), song.time(b + 0.4)))
        if after < 1.6 * before:
            return False
    return True


def joined(parts, base):
    s = dict(base)
    for p in parts:
        for key, x in p.items():
            if key in ("lanes", "sends"):
                s[key] = dict(s.get(key) or {})
                for k, steps in x.items():
                    s[key][k] = sorted((s[key].get(k) or []) + steps, key=lambda q: q[0])
            else:
                s[key] = (s.get(key) or []) + x
    s.setdefault("lanes", {})
    if s.get("swells"):
        s["swell"], s["lands"] = 2, s["swells"][0]
        s["swells"] = s["swells"][1:]
    else:
        s["swell"], s["lands"] = 0, s["window"][0]
    return s


def tried(song, idea):
    """What the idea does, played by itself: (heard in dB, None or why it is out)."""
    a, b = idea["mark"]
    window = [int(a) - 8, int(np.ceil(b)) + 8]
    if "inserts" in idea["part"]:
        return 6.0, None
    x, _ = M.play(song, joined([idea["part"]], {"window": window}))
    y, _ = M.play(song, joined([], {"window": window}))
    at = lambda q: int((song.time(q) - song.time(window[0])) * M.SR)
    far, _ = heard.change(x[at(a): at(b)], y[at(a): at(b)])
    if far < HEARD:
        return far, "cannot be heard"
    step = int(0.25 * song.beat * M.SR)
    level = lambda z: np.array([20 * np.log10(M.level(z[i: i + step]) + 1e-5) for i in range(at(a), at(b), step)])
    p, q = level(x), level(y)
    gone = (p < q - 22) & (p < -40)
    run = best = 0
    for g in gone:
        run = run + 1 if g else 0
        best = max(best, run)
    if best > 2:
        return far, "falls silent for %.2f beats" % (best / 4)
    beats = len(p) // 4 * 4
    whole = lambda z: 10 * np.log10((10 ** (z[:beats].reshape(-1, 4) / 10)).mean(axis=1))      # a beat at a time
    deep = float((whole(q) - whole(p)).max())
    if deep > (9.5 if idea["move"] == "breath" else 12.5):              # 11 dB was too much of a fall; the liked ones have 7 to 8
        return far, "leaves a hole of %.0f dB" % deep
    end = int(np.floor(b))
    after = [20 * np.log10(M.level(z[at(end): at(end + 2)]) + 1e-5) for z in (x, y)]
    if after[0] < after[1] - 1.5:
        return far, "lands %.1f dB weaker" % (after[1] - after[0])
    return far, None


def together(i, taken, lively):
    """May this idea stand beside those?"""
    a, b = i["mark"]
    for j in taken:
        gap = max(a - j["mark"][1], j["mark"][0] - b)
        if j["move"] == i["move"] or gap < 12 or gap < 40 and {i["move"], j["move"]} <= QUIET or gap < 20 and "sides" in (i["move"], j["move"]) and {i["move"], j["move"]} & QUIET:
            return False
        if gap < 64 and i["move"] in AGAIN and j["move"] in AGAIN:      # half a minute between two words said again
            return False
    if i["move"] in AGAIN and sum(j["move"] in AGAIN for j in taken) >= 2:
        return False
    if i["move"] in BIG and sum(j["move"] in BIG for j in taken) >= (1 if lively > 0.5 else 2):
        return False
    return True


def best(found, count, lively):
    """The set with the most in it, a touch counting by what it is worth above LEAST: one strong one before two so-so. Strongest ideas first, and a branch that cannot win any more is left."""
    top = [0.0, []]

    def go(k, taken, value):
        if value > top[0] + 1e-9:
            top[:] = [value, taken]
        if k == len(found) or len(taken) == count or value + sum(i["score"] - LEAST for i in found[k: k + count - len(taken)]) <= top[0]:
            return
        if together(found[k], taken, lively):
            go(k + 1, taken + [found[k]], value + found[k]["score"] - LEAST)
        go(k + 1, taken, value)
    go(0, [], 0.0)
    return top[1]


def choose(m, song, lively, count=6, say=print, without=(), heard_lately=(), off=(), by_hand=()):
    """`without`: moves not to use at all. `heard_lately`: the last song's moves, worth less so that an evening does not repeat itself.
    `off`: [(move, seconds)] not to do in this song. `by_hand`: ideas (placed) that people put in it: these stand, the rest goes around them."""
    gone = lambda i: any(i["move"] == k and abs(song.time(i["mark"][0]) - s) < 2.5 for k, s in off)
    hand = [i for i in by_hand if not gone(i)]
    for i in hand:
        i["score"], i["heard"], i["out"] = 1.0, 6.0, None
    apart = lambda i: all(max(i["mark"][0] - j["mark"][1], j["mark"][0] - i["mark"][1]) >= 8 and i["move"] != j["move"] for j in hand)
    found = [i for i in ideas(m, song, lively) if i["move"] not in without and not gone(i) and apart(i)]
    for i in found:
        a, b = LIKING[i["move"]]
        i["score"] = (lively * a + (1 - lively) * b) * i["fit"] * (0.75 if i["move"] in heard_lately else 1)
    found, good, out = sorted((i for i in found if i["score"] >= LEAST), key=lambda i: -i["score"]), [], []
    tries = {}
    for i in found:                                             # at most four places a move: the rest would not win anyway
        tries[i["move"]] = tries.get(i["move"], 0) + 1
        if tries[i["move"]] <= 4:
            i["heard"], i["out"] = tried(song, i)
            (out if i["out"] else good).append(i)
    taken = best(good, max(0, count - len(hand)), lively) + hand
    for i in good + out:
        say("  %s %-10s beats %5.1f to %5.1f  %-7s score %.2f  heard %4.1f dB  %s" % ("*" if i in taken else " ", i["move"], *i["mark"], m.label(i["mark"][0]), i["score"], i["heard"], i["out"] or ""))
    return sorted(taken, key=lambda i: i["mark"][0])


def write(yt, count=6, say=print):
    m, lively = Map(yt), mood(yt)
    window = [0, m.n - 1]
    song = M.song_of(yt, [{"true": True, "window": window}])
    say("%s: %s (%.2f), %d beats, landings %s, phrases %s" % (yt, "lively" if lively > 0.5 else "dramatic", lively, m.n, m.landings, m.phrases))
    taken = choose(m, song, lively, count, say)
    base = {"song": yt, "true": True, "window": window, "marks": [i["mark"] for i in taken]}
    return [dict(joined([i["part"] for i in taken], base), kind="own", why=[NAMES[i["move"]] for i in taken], moves=[i["move"] for i in taken]), dict(joined([], base), kind="plain")]


def main():
    out = [s for yt in sys.argv[2:] for s in write(yt)]
    with open(sys.argv[1], "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(" " + json.dumps(s, ensure_ascii=False) for s in out) + "\n]\n")


if __name__ == "__main__":
    main()
