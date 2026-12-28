"""The roll and the echo of a custom mix: kept by the mix format, switched on the booth's effect unit, off when the mix is over."""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dj  # noqa: E402
import mixes  # noqa: E402

LANES = {"out.vol": [[0, 1.0], [32, 0.0]], "out.roll": [[0, 0.0], [24, 1.0], [28, 0.5], [31, 0.0]], "out.echo": [[0, 0.0], [31, 0.7], [35, 0.0]]}


class LaneEffects(unittest.TestCase):
    def test_they_switch_and_do_not_glide(self):
        mix = mixes.clean({"beats": 36, "lanes": LANES})
        self.assertEqual(mix["lanes"]["out.roll"], LANES["out.roll"])
        rolls = [mixes.at(mix["lanes"], b)["out.roll"] for b in (0, 23.9, 24, 26, 28, 30.9, 31, 36)]
        self.assertEqual(rolls, [0, 0, 1.0, 1.0, 0.5, 0.5, 0, 0])
        self.assertAlmostEqual(mixes.at(mix["lanes"], 16)["out.vol"], 0.5)

    def test_the_effect_unit_follows_and_is_left_off(self):
        engine = dj.DJEngine.__new__(dj.DJEngine)
        engine.fx = dj.BeatFX()
        engine.clock = lambda: (0.5, 0.0)
        tr = types.SimpleNamespace(out=types.SimpleNamespace(name="A"), inn=types.SimpleNamespace(name="B"), effect=None)
        seen = []
        for beat in (0, 24, 28, 31, 35):
            engine._lane_effect(tr, mixes.at(LANES, beat))
            seen.append((engine.fx.type, dj.FX_BEATS[engine.fx.beat], engine.fx.target) if engine.fx.on else None)
        self.assertEqual(seen, [None, ("roll", 1, "A"), ("roll", 1 / 2, "A"), ("echo", 3 / 4, "A"), None])
        self.assertIsNone(tr.effect)

    def test_a_guitar_left_playing_stays_where_it_is_not_apart(self):
        engine = dj.DJEngine.__new__(dj.DJEngine)
        engine._lane_effect = lambda *_: None
        class Deck(types.SimpleNamespace):
            has_stems = True
        for extra, other in ((object(), 0.0), (None, 1.0)):
            out = Deck(name="A", extra=extra, stem_gain=dj.stems.StemGains())
            tr = types.SimpleNamespace(out=out, inn=Deck(name="B", extra=None, stem_gain=dj.stems.StemGains()), lanes={"out.other": [[0, 0.0]], "out.guitar": [[0, 1.0]]})
            engine._apply_lanes(tr, 5)
            self.assertEqual((out.stem_gain["other"], out.stem_gain["guitar"]), (other, 1.0))
            self.assertEqual(out.stem_gain["piano"], other)


if __name__ == "__main__":
    unittest.main()
