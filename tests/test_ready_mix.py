"""The booth prefers a song it has a ready mix for (drawn in the mix editor, or practised on Oracle), when it fits."""
import json
import os
import random
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mixer  # noqa: E402
import mixes  # noqa: E402
import realdj  # noqa: E402


class ReadyMix(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for owner, name, value in ((mixes, "FILE", os.path.join(self.dir.name, "dj_mixes.json")), (mixes, "_data", None),
                                   (mixes, "_mtime", None), (mixes, "_checked", 0.0)):
            self.addCleanup(setattr, owner, name, getattr(owner, name))
            setattr(owner, name, value)
        self.metas = {}
        get = mixer.cache.get
        self.addCleanup(setattr, mixer.cache, "get", get)
        mixer.cache.get = lambda *keys: self.metas.get(keys[0]) if keys else None

    def picks(self, metas, ready):
        with open(mixes.FILE, "w", encoding="utf-8") as f:
            json.dump({"yt:now\nyt:%s" % r: {"mix": {}} for r in ready}, f)
        mixes._data = None
        self.metas = {"yt:" + k: m for k, m in metas.items()}
        items = [{"title": k, "keys": ["yt:" + k]} for k in metas]
        out = types.SimpleNamespace(meta={"bpm": 120, "camelot": "8A"}, live_bpm=lambda: 120, info={"keys": ["yt:now"]})
        return [items[realdj.pick_next(items, out, 10, [], random.Random(s))]["title"] for s in range(30)]

    def test_a_ready_mix_decides_between_songs_that_fit(self):
        alike = {"bpm": 121, "camelot": "8A", "energy": 0.5}
        self.assertEqual(set(self.picks({"a": alike, "b": alike, "c": alike}, ["c"])), {"c"})
        self.assertGreater(len(set(self.picks({"a": alike, "b": alike, "c": alike}, []))), 1)

    def test_it_does_not_drag_in_a_song_that_does_not_fit(self):
        metas = {"fits": {"bpm": 121, "camelot": "8A", "energy": 0.5}, "far": {"bpm": 97, "camelot": "2B", "energy": 0.5}}
        self.assertEqual(set(self.picks(metas, ["far"])), {"fits"})


if __name__ == "__main__":
    unittest.main()
