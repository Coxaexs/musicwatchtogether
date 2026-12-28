"""The DJ's own change from song to song (djmoves.prepare_change, DJEngine._run_made): prepared sound over the old song, and the new
song taking over from its own recording on the very sample."""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dj
import djmoves
import mixes
import realdj

SR, BLOCK = dj.SR, dj.BLOCK
FROM, HAND, NEW, RINGS = 2 * SR + 137, SR + 411, 3 * SR + 77, SR // 2


def booth(long=8):
    rng = np.random.default_rng(1)
    engine = dj.DJEngine()
    for name in "AB":
        d = engine.decks[name]
        x = rng.normal(0, 700, (long * SR // 48, 2))
        d.audio = np.repeat(x, 48, axis=0).astype(np.int16)
        d.meta, d.info, d.keylock = {"bpm": 120.0, "bpm_confidence": 1.0, "first_beat": 0.0}, {"title": name, "keys": ["yt:%s0000000000" % name]}, False
    a, b = engine.decks["A"], engine.decks["B"]
    a.playing, a.rate_now, engine.master_name, engine.xfader = True, 1.0, "A", -1.0
    b.sync = True
    sound = rng.normal(0, 500, (HAND + RINGS, 2)).astype(np.float32)
    made = {"kind": "chop", "name": "chopped", "sound": sound, "from": FROM, "hand": HAND, "new": NEW, "score": 2.0, "leaves": 3, "lands": 3}
    return engine, a, b, made


def play(engine, blocks, each=lambda k: None):
    out = []
    for k in range(blocks):
        each(k)
        out.append(np.frombuffer(engine.render(), "<i2").reshape(-1, 2).astype(np.float32))
    return np.concatenate(out)


def plain(seconds):
    engine, a, b, _ = booth()
    a.audio, k = a.audio, int(seconds * SR / BLOCK)
    got = play(engine, k)
    want = a.audio[: len(got)].astype(np.float32)
    return float((got * want).sum() / (want * want).sum())          # what the desk itself does to a song


class MadeChange(unittest.TestCase):
    def test_every_sample_is_where_it_belongs(self):
        engine, a, b, made = booth()
        engine.transition = dj.made_transition(a, b, made)
        got = play(engine, int(6 * SR / BLOCK)) / plain(1)
        hand = FROM + HAND
        want = a.audio[: len(got)].astype(np.float32).copy()
        want[FROM: hand] = made["sound"][:HAND]
        want[hand:] = b.audio[NEW: NEW + len(got) - hand]
        want[hand: hand + RINGS - 1] += made["sound"][HAND: HAND + RINGS - 1]
        wrong = np.abs(got - want).max(axis=1)
        self.assertLess(wrong[SR // 4:].max(), 6, "first at sample %s" % np.flatnonzero(wrong > 6)[:1])
        self.assertIsNone(engine.transition)
        self.assertEqual((engine.master_name, a.playing, a.ended, b.playing, a.made), ("B", False, True, True, None))

    def test_called_off_before_the_landing_the_old_song_is_itself_again(self):
        engine, a, b, made = booth()
        engine.transition = dj.made_transition(a, b, made)

        def human(k):
            if k == int(2.6 * SR / BLOCK):
                engine.transition = None
        got = play(engine, int(5 * SR / BLOCK), human) / plain(1)
        late = int(2.7 * SR)
        self.assertLess(np.abs(got[late:] - a.audio[late: len(got)]).max(), 6)
        self.assertFalse(b.playing)
        self.assertIsNone(a.made)

    def test_a_loop_or_a_turned_down_part_calls_it_off(self):
        for touch in (lambda a: setattr(a, "slip", True), lambda a: setattr(a, "bend", 0.2), lambda a: a.stem_gain.update(vocals=0.2)):
            engine, a, b, made = booth()
            a.stems, a.stems_status = np.stack([a.audio // 4] * 3), "ready"
            engine.transition = dj.made_transition(a, b, made)
            play(engine, int(3.5 * SR / BLOCK), lambda k: touch(a) if k == int(2.6 * SR / BLOCK) else None)
            self.assertIsNone(engine.transition)
            self.assertFalse(b.playing)
            self.assertTrue(a.playing)

    def test_taken_over_after_the_landing_the_old_song_does_not_come_back(self):
        engine, a, b, made = booth()
        engine.transition = dj.made_transition(a, b, made)
        play(engine, int(5 * SR / BLOCK), lambda k: setattr(engine, "transition", None) if engine.transition and engine.transition.landed else None)
        engine.xfader = 0.0
        silent = a.read(BLOCK, 0.0)
        self.assertTrue(silent is None or not np.abs(silent).any())
        self.assertTrue(b.playing)

    def test_a_song_landed_on_its_very_beginning(self):
        engine, a, b, made = booth()
        made["new"] = 0
        engine.transition = dj.made_transition(a, b, made)
        play(engine, int(5 * SR / BLOCK))
        self.assertTrue(b.playing)
        self.assertAlmostEqual(b.pos, int(5 * SR / BLOCK) * BLOCK - FROM - HAND, delta=1)

    def test_paused_it_waits(self):
        for rest in (0, 9000):              # it lands while the record comes up to speed again, or long after
            with self.subTest(rest=rest):
                self.paused(rest)

    def paused(self, rest):
        engine, a, b, made = booth()
        made["hand"] += rest
        made["sound"] = np.concatenate([made["sound"], made["sound"][:rest]])
        engine.transition = dj.made_transition(a, b, made)
        play(engine, int(2.5 * SR / BLOCK))
        a.spin_down()                       # as DJSession.pause does
        engine.paused = True
        play(engine, 200)
        self.assertFalse(a.playing)
        self.assertIs(engine.transition.made, made)
        engine.paused = False
        a.spin_up()
        play(engine, int(5 * SR / BLOCK))
        self.assertTrue(b.playing)
        self.assertEqual(engine.master_name, "B")
        self.assertIsNone(engine.transition)
        self.assertEqual(b.rate_now, 1.0)


class RealDJTakesIt(unittest.TestCase):
    def real(self):
        engine, a, b, made = booth()
        made["trims"] = (0.0, 0.0)
        r = realdj.RealDJ.__new__(realdj.RealDJ)
        r.session = types.SimpleNamespace(engine=engine, key="t", moves=True)
        r.plan = realdj.Plan("fade", 16, 14, 0.0)
        r.change, r.change_for, r.change_task, r.changes_lately, r.ride_from = made, ("A", a.wave_id, "B", b.wave_id), None, (), None
        return r, a, b, made

    def test_it_takes_the_place_of_the_planned_one(self):
        r, a, b, made = self.real()
        made["from"] = 5 * SR
        r._take_change(a, b)
        self.assertIs(r.plan.made, made)
        self.assertAlmostEqual(r.plan.start_beat, 10, places=3)
        self.assertFalse(b.sync)
        self.assertAlmostEqual(b.pos, NEW, delta=1)
        self.assertEqual(r.plan.json()["move"], "made_chop")

    def announced(self):
        r, a, b, made = self.real()
        made["from"] = 6 * SR
        sound = np.random.default_rng(2).normal(0, 400, (SR, 2)).astype(np.float32)
        made["soon"] = {"move": "soon", "name": "x", "from": 2 * SR, "at": 2.1, "until": 2.6, "line": "la", "sound": sound, "on": None}
        r.touches, r.layer, r.moves_task, r.plan_for, r.moves_for = [], None, None, ("B", b.wave_id), {("A", a.wave_id), ("B", b.wave_id)}
        for d in (a, b):
            d.stems, d.stems_status = np.zeros((3, len(d.audio), 2), np.int16), "ready"
        return r, a, b, made

    def test_the_next_song_announces_itself_before_its_change(self):
        r, a, b, made = self.announced()
        engine, soon = r.session.engine, made["soon"]
        early = {"move": "breath", "name": "b", "from": 2 * SR + 500, "at": 2.0, "until": 2.5, "sound": soon["sound"], "on": None}
        far = {**early, "from": 5 * SR}
        a.moves = [early, far]
        with mock.patch.dict(os.environ, {"DJ_MOVES": "1"}):
            def tick(k):
                if k % 5 == 0:
                    if not r.plan.made:
                        r._take_change(a, b)
                    r._own_moves(a, b, None)
            got = play(engine, int(4 * SR / BLOCK), tick) / plain(1)
        self.assertEqual([t is soon for t in a.moves], [False, True])               # the touch in its place gave way, the other stayed
        want = a.audio[: len(got)].astype(np.float32).copy()
        want[2 * SR: 3 * SR - 1] = soon["sound"][:-1]
        self.assertLess(np.abs(got - want)[SR // 2:].max(), 3)
        self.assertTrue(soon["told"])

    def test_another_song_comes_after_all_nothing_is_announced(self):
        r, a, b, made = self.announced()
        with mock.patch.dict(os.environ, {"DJ_MOVES": "1"}):
            r._take_change(a, b)
            r._own_moves(a, b, None)
            self.assertIs(a.moves[-1], made["soon"])
            r.plan = realdj.Plan("fade", 16, 14, 0.0)
            r._own_moves(a, b, None)
        self.assertEqual(a.moves, [])

    def test_too_late_or_off_tempo_the_planned_one_stays(self):
        r, a, b, made = self.real()
        a.pos = float(FROM - SR)
        r._take_change(a, b)
        self.assertIsNone(r.plan.made)
        r, a, b, made = self.real()
        made["from"], a.pitch = 5 * SR, 2.0
        r._take_change(a, b)
        self.assertIsNone(r.plan.made)

    def test_can_be_switched_off(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("DJ_CHANGES", None)
            self.assertTrue(djmoves.changes_enabled())
            os.environ["DJ_CHANGES"] = "0"
            self.assertFalse(djmoves.changes_enabled())
            r, a, b, made = self.real()
            r.change = r.change_for = None
            r._own_change(a, b, None)
            self.assertIsNone(r.change_task)


class Files(unittest.TestCase):
    def test_only_for_the_recordings_it_was_made_from(self):
        import json
        engine, a, b, made = booth()
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "c.npz")
            said = {k: v for k, v in made.items() if k not in ("sound", "name")}
            np.savez(p, sound=made["sound"], change=json.dumps(said), print_old=djmoves.fingerprint(a.audio), print_new=djmoves.fingerprint(b.audio))
            self.assertEqual(djmoves.read_change(p, a.audio, b.audio)["hand"], HAND)
            self.assertIsNone(djmoves.read_change(p, b.audio, a.audio))
            np.savez(p, change="null", print_old=0, print_new=0)
            self.assertIsNone(djmoves.read_change(p, a.audio, b.audio))

    def test_a_mix_somebody_drew_goes_first(self):
        a, b = {"keys": ["yt:A0000000000"]}, {"keys": ["yt:B0000000000"]}
        for by, want in (("oracle-rehearse", False), ("people", True)):
            with mock.patch.object(mixes, "_load", lambda: {"yt:A0000000000\nyt:B0000000000": {"mix": {}, "by": by}}):
                self.assertEqual(mixes.drawn(a, b), want)
        with mock.patch.object(mixes, "_load", dict):
            self.assertFalse(mixes.drawn(a, b))


if __name__ == "__main__":
    unittest.main()
