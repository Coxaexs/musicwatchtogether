"""Which word the DJ says again before a chorus (dj_moves/own.py): a whole one, as it is written, never a piece of it."""
import os
import sys
import unittest
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dj_moves"))
here = os.getcwd()
import own  # noqa: E402
os.chdir(here)

SR = own.M.SR


class Song:
    """A beat a second, somebody singing wherever `sung` says so."""

    def __init__(self, *sung):
        self.sung = sung

    def time(self, beat):
        return beat

    def part(self, name, a, b):
        t = np.arange(int(round(a * SR)), int(round(b * SR))) / SR
        on = np.zeros(len(t), bool)
        for x, y in self.sung:
            on |= (t >= x) & (t < y)
        return np.repeat((0.2 * np.sin(2 * np.pi * 220 * t) * on)[:, None], 2, axis=1).astype(np.float32)


def words(*said, sure=0.7):
    """(text, start, end[, when its first letter is over]) -> what the word times look like."""
    out = []
    for text, a, b, *first in said:
        letters = sum(c.isalpha() for c in text)
        ends = np.linspace(first[0] - a if first else 0.1, b - a, letters)
        out.append([a, b, text, [int(1000 * e) for e in ends], sure])
    return SimpleNamespace(beat_of=lambda t: t, lines=[{"words": out}])


class WordTests(unittest.TestCase):
    def test_the_whole_long_word_and_not_its_last_syllable(self):
        # "Yak" is written early: its first letter holds the end of the word before.
        found = own.word(words(("üzerinde", 16.7, 19.2), ("Yak,", 19.3, 21, 20.12)), Song((16.7, 22)), 20)
        self.assertAlmostEqual(found[0], 16.7, delta=0.05)
        self.assertEqual((found[1], found[3]), (20.0, "üzerinde"))

    def test_nothing_of_the_word_before_it(self):
        found = own.word(words(("sınıfta", 17.4, 18.3), ("kalıyo'", 18.4, 19.1)), Song((17.4, 18.36), (18.4, 19.4)), 20)
        self.assertAlmostEqual(found[0], 18.4, delta=0.05)
        self.assertAlmostEqual(found[1], 19.4, delta=0.1)               # held until the voice stops

    def test_a_very_short_word_takes_the_one_before_with_it(self):
        self.assertEqual(own.word(words(("benim", 18.9, 19.4), ("ol", 19.45, 19.7)), Song((18.9, 19.7)), 20)[3], "benim ol")

    def test_words_that_say_nothing_are_left_alone(self):
        for text in ("And", "Her", "İçin"):
            self.assertIsNone(own.word(words((text, 19, 20), ("again", 20.1, 21)), Song((19, 21)), 20), text)

    def test_none_without_word_times_or_across_the_landing(self):
        self.assertIsNone(own.word(words(), Song((16, 22)), 20))
        self.assertIsNone(own.word(words(("gözlerinde", 18, 21)), Song((18, 21)), 20))

    def test_the_kind_people_picked_for_such_a_word_comes_first(self):
        first = lambda end: max(own.AGAIN, key=lambda k: own.LIKING[k][0] * own.suits(k, end, 20))
        self.assertEqual((first(20), first(19.4)), ("hook_roll", "hook_sides"))

    def test_every_kind_says_it_whole_first_and_never_twice_at_once(self):
        for a, b, vowel in ((16.65, 20, 19), (18.39, 19.5, 19), (19.5, 20, 19.75), (18.2, 20, 19.4), (17, 19.4, 18.8)):
            for kind in own.AGAIN:
                put = own.said_again(kind, a, b, vowel, 20)
                voice = put["voice"]
                self.assertAlmostEqual(voice[0][1] - voice[0][0], b - a, delta=0.12, msg=(kind, a))
                self.assertGreaterEqual(voice[0][2], -0.02)
                for v, then in zip(voice, voice[1:]):
                    self.assertLessEqual(v[2] + v[1] - v[0], then[2] + 0.02, (kind, a, voice))
                self.assertLessEqual(voice[-1][2] + voice[-1][1] - voice[-1][0], 8.06)


if __name__ == "__main__":
    unittest.main()
