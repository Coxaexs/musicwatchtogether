import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lufs  # noqa: E402
from huddle_voice import RoomAudioTrack  # noqa: E402


class LufsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "music_lufs.json")
        self.old = (lufs.FILE, lufs.MUSICS_DIR, lufs.ENABLED, dict(lufs._state))
        lufs.FILE = self.file
        lufs.MUSICS_DIR = os.path.join(self.tmp.name, "musics")
        lufs.ENABLED = True
        self.write({
            "loudSong01": {"lufs": -6.0, "true_peak_db": 4.0},
            "loudClean1": {"lufs": -6.0, "true_peak_db": 1.2},
            "quietSng01": {"lufs": -18.0, "true_peak_db": -9.0},
            "rightOn001": {"lufs": -10.1, "true_peak_db": -3.0},
            "hotQuiet01": {"lufs": -14.0, "true_peak_db": -1.5},
            "brokenSng1": {"lufs": None},
        })

    def tearDown(self):
        lufs.FILE, lufs.MUSICS_DIR, lufs.ENABLED, state = self.old
        lufs._state.clear()
        lufs._state.update(state)
        self.tmp.cleanup()

    def write(self, data):
        with open(self.file, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        lufs._state.update(checked=0.0, mtime=None, data={})

    def path(self, video_id):
        return os.path.join(lufs.MUSICS_DIR, "Artist", f"Artist - Song - [{video_id}].mp3")

    def test_loud_song_is_turned_down_and_limited_only_if_peaks_stay_high(self):
        # +4.0 dBTP - 4 dB = 0 dBTP: over the -1 dB ceiling, so the limiter goes on.
        self.assertEqual(lufs.filters_for(self.path("loudSong01")), ["volume=-4.00dB", lufs.LIMITER])
        # +1.2 dBTP - 4 dB = -2.8 dBTP: the cut alone is enough.
        self.assertEqual(lufs.filters_for(self.path("loudClean1")), ["volume=-4.00dB"])

    def test_quiet_song_is_boosted_at_most_six_db(self):
        # -18 -> -10 would be +8 dB; the cap keeps it at +6, peaks stay well under the ceiling.
        self.assertEqual(lufs.filters_for(self.path("quietSng01")), ["volume=6.00dB"])

    def test_boost_that_would_clip_gets_the_limiter(self):
        self.assertEqual(lufs.filters_for(self.path("hotQuiet01")), ["volume=4.00dB", lufs.LIMITER])

    def test_song_at_the_target_is_left_alone(self):
        self.assertEqual(lufs.filters_for(self.path("rightOn001")), [])

    def test_unknown_streams_and_bad_records_play_as_they_are(self):
        self.assertEqual(lufs.filters_for(self.path("notMeasurd")), [])
        self.assertEqual(lufs.filters_for(self.path("brokenSng1")), [])
        self.assertEqual(lufs.filters_for("https://rr1.googlevideo.com/videoplayback?id=loudSong01"), [])
        self.assertEqual(lufs.filters_for("library:loudSong01"), [])
        self.assertEqual(lufs.filters_for(""), [])

    def test_file_without_an_id_uses_the_prep_hash(self):
        import hashlib

        path = os.path.join(lufs.MUSICS_DIR, "uploads", "my song.mp3")
        key = hashlib.sha1("uploads/my song.mp3".encode("utf-8")).hexdigest()[:12]
        self.write({key: {"lufs": -12.0, "true_peak_db": -6.0}})
        self.assertEqual(lufs.filters_for(path), ["volume=2.00dB"])

    def test_turned_off(self):
        lufs.ENABLED = False
        self.assertEqual(lufs.filters_for(self.path("loudSong01")), [])

    def test_missing_or_damaged_file(self):
        os.remove(self.file)
        lufs._state.update(checked=0.0, mtime=None, data={})
        self.assertEqual(lufs.filters_for(self.path("loudSong01")), [])
        with open(self.file, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        lufs._state.update(checked=0.0)
        self.assertEqual(lufs.filters_for(self.path("loudSong01")), [])

    def test_gain_goes_after_the_preset_and_before_the_resampler(self):
        base = RoomAudioTrack._base_filters({"audio_filter": "bassboost"})
        chain = RoomAudioTrack._with_gain(base, ["volume=-4.00dB", lufs.LIMITER])
        self.assertTrue(chain[0].startswith("bass="))
        self.assertEqual(chain[1:3], ["volume=-4.00dB", lufs.LIMITER])
        self.assertTrue(chain[-1].startswith("aresample"))
        self.assertEqual(RoomAudioTrack._with_gain(base, []), base)


if __name__ == "__main__":
    unittest.main()
