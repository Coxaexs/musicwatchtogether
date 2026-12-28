"""Real DJ's own touches inside a song (djmoves.py, Deck._moved): they sound where they lie, and give way to everything else."""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dj
import djmoves
import realdj
import stems

SR, BLOCK = dj.SR, dj.BLOCK
FIRST, LONG = 2 * SR + 137, SR


def loaded(seconds=6, with_stems=True):
    d = dj.Deck("A")
    t = np.arange(seconds * SR)
    tone = (6000 * np.sin(2 * np.pi * 220 * t / SR)).astype(np.int16)
    d.audio = np.column_stack([tone, tone])
    if with_stems:
        d.stems = np.stack([d.audio // 4] * 3)
        d.stems_status = "ready"
    d.meta = {"bpm": 120.0, "bpm_confidence": 1.0, "first_beat": 0.0}
    d.playing, d.rate_now = True, 1.0
    d.keylock = False
    sound = d.audio[FIRST:FIRST + LONG].astype(np.float32) * 0.25
    ends = np.minimum(1, np.minimum(np.arange(LONG), np.arange(LONG)[::-1]) / 480)[:, None]
    sound = d.audio[FIRST:FIRST + LONG] * (1 - ends) + sound * ends
    d.moves = [{"move": "half", "name": "half-time drums", "from": FIRST, "at": FIRST / SR, "until": (FIRST + LONG) / SR,
                "sound": sound.astype(np.float32), "on": None}]
    d.moves_ok = (time.monotonic(), 99.0)
    return d


def play(d, seconds, at_block=lambda k: None):
    out = []
    for k in range(int(seconds * SR / BLOCK)):
        at_block(k)
        out.append(d.read(BLOCK, time.monotonic()))
    return np.concatenate(out)


class DeckMoves(unittest.TestCase):
    def test_the_touch_sounds_exactly_where_it_lies(self):
        d = loaded()
        out, song = play(d, 5), d.audio / 32768
        want = song[: len(out)].copy()
        want[FIRST:FIRST + LONG - 1] = d.moves[0]["sound"][:-1] / 32768
        self.assertLess(np.abs(out - want).max(), 1e-4)

    def test_it_stays_out_when_real_dj_does_not_say_so(self):
        for ok in ((time.monotonic(), 2.5), (time.monotonic() - 60, 99.0), (time.monotonic(), -1.0)):
            d = loaded()
            d.moves_ok = ok
            out = play(d, 5)
            self.assertLess(np.abs(out - d.audio[: len(out)] / 32768).max(), 1e-4)

    def test_a_jump_into_its_middle_does_not_start_it(self):
        d = loaded()
        d.pos = float(FIRST + LONG // 2)
        out, at = play(d, 1), FIRST + LONG // 2
        self.assertLess(np.abs(out - d.audio[at: at + len(out)] / 32768).max(), 1e-4)

    def test_it_gives_way_without_a_click(self):
        for what in ("stems", "loop"):
            d = loaded()

            def hand(k, d=d, what=what):
                if k == (FIRST + LONG // 2) // BLOCK:
                    if what == "stems":
                        d.stem_gain = dict(stems.StemGains(), drums=0.9999)
                    else:
                        d.loop_in, d.loop_out, d.loop_on = 0.0, 5.9, True
            out = play(d, 4, hand)
            tail = slice(FIRST + LONG // 2 + 2 * BLOCK, FIRST + LONG)
            self.assertLess(np.abs(out[tail] - d.audio[tail] / 32768).max(), 1e-3, what)
            self.assertLess(np.abs(np.diff(out[:, 0])).max(), 0.012, what)

    def test_key_lock_plays_it_too(self):
        if not dj.keylock.available():
            self.skipTest("no stretcher")
        d = loaded()
        d.keylock, d.pitch, d.rate_now = True, 3.0, 1.03
        out = play(d, 4)
        level = lambda t: np.sqrt((out[int(t * SR): int((t + 0.3) * SR)] ** 2).mean())
        middle = (FIRST / SR + 0.3) / 1.03
        self.assertLess(level(middle), 0.45 * level(0.8))
        self.assertGreater(level((FIRST + LONG) / SR / 1.03 + 0.3), 0.9 * level(0.8))

    def test_a_new_song_has_none_of_the_last_ones(self):
        d = loaded()
        d.reset_track_state()
        self.assertIsNone(d.moves)


BACK, LAND = 4 * SR // 2, 3 * SR + 777                  # four beats of 120


def with_word(**changes):
    """A deck whose song counts its own samples up, so that one hears where it is, and a touch that goes back four beats."""
    d = loaded(8)
    ramp = (np.arange(8 * SR) // 24 % 20000).astype(np.int16)
    d.audio = np.column_stack([ramp, ramp])
    d.stems = np.stack([d.audio // 4] * 3)
    first = LAND - SR // 2
    sound = np.full((SR // 2 + BACK + SR // 4, 2), -9000, np.float32)
    d.moves = [{"move": "hook", "name": "the word again", "from": first, "lands": LAND, "back": BACK, "at": 2.5, "until": 3.6, "sound": sound, "on": None}]
    for k, v in changes.items():
        setattr(d, k, v)
    return d


class WordAgain(unittest.TestCase):
    def test_the_song_waits_whole_beats_and_goes_on_from_its_landing(self):
        d, beats = with_word(), []
        out = play(d, 7, lambda k: beats.append(d.beat_at(d.seconds)))[:, 0] * 32768
        song = d.audio[:, 0].astype(float)
        first, ends = LAND - SR // 2, LAND + BACK + SR // 4 - 1
        self.assertLess(np.abs(out[:first] - song[:first]).max(), 0.01)
        self.assertLess(np.abs(out[first:ends] + 9000).max(), 0.01)
        self.assertLess(np.abs(out[ends:] - song[ends - BACK: len(out) - BACK]).max(), 0.01)
        steps = np.diff(beats)
        self.assertEqual(sum(s < 0 for s in steps), 1)                  # back once, by four beats, and never standing still
        self.assertAlmostEqual(min(steps), 0.04 - 4, places=3)
        self.assertGreater(min(abs(steps)), 0.03)
        self.assertEqual(d.moves[0]["on"], "no")

    def test_not_when_real_dj_says_no_or_a_part_is_down(self):
        for d in (with_word(moves_ok=(time.monotonic(), 3.0)), with_word(stem_gain=dict(stems.StemGains(), vocals=0.5)), with_word(slip=True)):
            play(d, 5)
            self.assertAlmostEqual(d.seconds, 5, places=3)
            self.assertEqual(d.shift, 0)

    def test_let_go_half_way(self):
        d = with_word()

        def hand(k):
            if k == (LAND + BACK // 2) // BLOCK:
                d.stem_gain = dict(stems.StemGains(), drums=0.9999)
        out = play(d, 6, hand)[:, 0] * 32768
        at = LAND + BACK // 2 + 3 * BLOCK
        self.assertLess(np.abs(out[at:] - d.audio[at - BACK: len(out) - BACK, 0]).max(), 3)
        self.assertAlmostEqual(d.seconds, 6 - BACK / SR, places=3)

    def test_the_key_lock_hears_no_jump(self):
        if not dj.keylock.available():
            self.skipTest("no stretcher")
        d = loaded(8)
        t = np.arange(SR // 2 + BACK + SR // 4) / SR
        first = LAND - SR // 2
        whole = 6000 * np.sin(2 * np.pi * 220 * (np.arange(first, first + len(t))) / SR)     # as the song: any break is ours
        d.moves = [{"move": "hook", "name": "x", "from": first, "lands": LAND, "back": BACK, "at": 2.5, "until": 3.6, "on": None,
                    "sound": np.column_stack([whole, whole]).astype(np.float32)}]
        d.keylock, d.pitch, d.rate_now = True, 3.0, 1.03
        primed = []
        real = d.stretch._prime
        d.stretch._prime = lambda *a: (primed.append(1), real(*a))[1]
        play(d, 7)
        self.assertEqual(len(primed), 1)
        self.assertEqual(d.shift, BACK)
        self.assertAlmostEqual(d.seconds, 7 * 1.03 - BACK / SR, places=2)

    def test_it_can_come_again_after_a_jump_back(self):
        d = with_word()
        play(d, 7)
        d.seek(1.0)
        play(d, 4)
        self.assertEqual(d.moves[0]["on"], "again")


class Prepared(unittest.TestCase):
    def test_another_recording_is_refused(self):
        d = loaded()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "m.npz")
            np.savez(path, print=np.int64(djmoves.fingerprint(d.audio)), sound0=d.moves[0]["sound"],
                     moves=json.dumps({"moves": [{"move": "half", "from": FIRST, "at": 2.0, "until": 3.0}]}))
            self.assertEqual([m["name"] for m in djmoves.read(path, d.audio)], ["half-time drums"])
            self.assertIsNone(djmoves.read(path, d.audio[:-1]))

    def test_a_song_that_cannot_be_prepared_is_no_trouble(self):
        audio = loaded().audio
        with mock.patch.object(djmoves, "enabled", return_value=True), mock.patch.object(djmoves, "spare_mb", return_value=10):
            self.assertIsNone(asyncio.run(djmoves.prepare(audio, ["yt:none"])))
        self.assertIsNone(asyncio.run(djmoves.prepare(audio, ["file:x"])))


class FakeSession:
    key = "test"

    def __init__(self):
        self.engine = dj.DJEngine()
        self.moves = True
        a = loaded()
        a.info = {"title": "Song", "keys": ["yt:abc"]}
        a.moves = None
        a.wave_id = 1
        self.engine.decks["A"] = a


class RealDJMoves(unittest.TestCase):
    def run_moves(self, session, real, prepared):
        async def go():
            asked = []

            async def prepare(audio, keys, lately=()):
                asked.append((keys, lately))
                return prepared
            with mock.patch.object(djmoves, "enabled", return_value=True), mock.patch.object(djmoves, "prepare", prepare):
                m, other = session.engine.decks["A"], session.engine.decks["B"]
                real._own_moves(m, other, None)
                doing = real._has_own(m)
                if real.moves_task:
                    await real.moves_task
                real._own_moves(m, other, None)
            return asked, doing
        return asyncio.run(go())

    def test_prepared_once_and_the_old_touches_stay_out(self):
        session = FakeSession()
        real, touch = realdj.RealDJ(session), loaded().moves
        asked, doing = self.run_moves(session, real, touch)
        self.assertEqual(asked, [(["yt:abc"], ())])
        self.assertTrue(doing)
        m = session.engine.decks["A"]
        self.assertIs(m.moves, touch)
        self.assertEqual(real.moves_lately, ("half",))
        with mock.patch.object(realdj, "structure", side_effect=AssertionError("an old touch was looked for")):
            real._flourish(m, None, 60)
        self.assertAlmostEqual(m.moves_ok[1], 0.5 * m.music_end() - 0.5, places=2)

    def test_none_begins_during_a_mix(self):
        session = FakeSession()
        real = realdj.RealDJ(session)
        with mock.patch.object(djmoves, "enabled", return_value=True), mock.patch.object(realdj.asyncio, "create_task", side_effect=lambda c: c.close()):
            real._own_moves(session.engine.decks["A"], session.engine.decks["B"], object())
        self.assertLess(session.engine.decks["A"].moves_ok[1], 0)

    def test_failed_or_switched_off_means_the_old_way(self):
        session = FakeSession()
        real = realdj.RealDJ(session)
        self.run_moves(session, real, None)
        self.assertFalse(real._has_own(session.engine.decks["A"]))
        session = FakeSession()
        session.moves = False
        asked, _ = self.run_moves(session, realdj.RealDJ(session), loaded().moves)
        self.assertEqual(asked, [])


if __name__ == "__main__":
    unittest.main()
