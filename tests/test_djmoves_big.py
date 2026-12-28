"""The DJ's big touches (dj_moves/guest.py): how often, never a singer over his own song, never a hole."""
import os
import sys
import unittest
from types import SimpleNamespace

import numpy as np

sys.path[:0] = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), p) for p in ("dj_moves", "")]
here = os.getcwd()
import djmoves  # noqa: E402
import guest  # noqa: E402
import own  # noqa: E402
import say  # noqa: E402
os.chdir(here)
live_chosen = ("guest", "say", "bed", "twist", "break", "ahead", "soon")


def song(*lines):
    return SimpleNamespace(lines=[{"text": t} for t in lines])


class BigTests(unittest.TestCase):
    def test_another_song_every_third_song_at_most_a_break_every_second(self):
        others = ("not:guest", "not:say", "not:bed", "not:twist")
        self.assertEqual(djmoves.too_soon(()), ())
        none, with_guest, with_break = (None, None), ("guest", "abc"), ("break", None)
        self.assertEqual(djmoves.too_soon((with_guest,)), (*others, "not:abc"))
        self.assertEqual(djmoves.too_soon((with_guest, with_break)), (*others, "not:break", "not:abc"))
        self.assertEqual(djmoves.too_soon((("say", "abc"), none)), (*others, "not:abc"))
        self.assertEqual(djmoves.too_soon((("bed", "abc"), none, none)), ("not:bed", "not:abc"))        # another trick with another song may

    def test_wordplay_needs_the_same_word_not_a_small_one(self):
        self.assertEqual(say.same(say.bare("Kuyuya"), say.bare("kuyuya,")), 1.0)
        self.assertEqual(say.same(say.bare("İçinde"), say.bare("içinden")), 0.7)
        self.assertEqual(say.same("bana", "bana"), 0.0)
        self.assertEqual(say.same("kuyu", "duman"), 0.0)

    def test_every_big_one_has_a_name_and_no_place_by_hand(self):
        for move in live_chosen:
            self.assertIn(move, djmoves.NAMES)
            with self.assertRaises(ValueError):
                own.placed(None, None, move, 10.0)

    def test_nobody_is_a_guest_in_another_recording_of_his_own_song(self):
        a = song("Sabah oldu, uyanmam", "Kahvemi çok sıcak içtim", "Bekleyemem, hayır")
        self.assertTrue(guest.same_song(a, song("sabah oldu, uyanmam!", "kahvemi çok sıcak içtim")))
        self.assertFalse(guest.same_song(a, song("Akşam oldu, ışıkları yakmadım henüz", "Yollar nereye varır?")))

    def test_a_hole_is_noticed(self):
        rate, beat = guest.SR, 0.5
        x = np.random.default_rng(1).normal(0, 0.1, (20 * rate, 2)).astype(np.float32)
        y = x.copy()
        self.assertTrue(guest.no_hole(y, x, beat, 4, 16))
        y[8 * rate:9 * rate] *= 0.1
        self.assertFalse(guest.no_hole(y, x, beat, 4, 16))


if __name__ == "__main__":
    unittest.main()
