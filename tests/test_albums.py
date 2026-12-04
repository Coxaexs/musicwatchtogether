"""Finding albums by name and queueing all of one in album order."""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import albums  # noqa: E402
import huddle  # noqa: E402
import webui  # noqa: E402
from music import MusicCog  # noqa: E402


def search_item(identifier, title, artist, tracks=10):
    return {"id": identifier, "title": title, "artist": {"name": artist}, "nb_tracks": tracks,
            "cover_big": f"https://img/{identifier}.jpg"}


def song(title, disc=1, position=1, artist="Pink Floyd", seconds=100):
    return {"title": title, "disk_number": disc, "track_position": position, "duration": seconds,
            "artist": {"name": artist}}


class FakeDeezer:
    """Answers the paths albums.py asks, remembering them."""

    def __init__(self, routes):
        self.routes = routes
        self.asked = []

    async def __call__(self, path):
        self.asked.append(path)
        for prefix, answer in self.routes.items():
            if path.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer(path) if callable(answer) else answer
        raise albums.AlbumError("unexpected " + path)


class LinkTests(unittest.TestCase):
    def test_album_links_in_the_forms_people_paste(self):
        self.assertEqual(albums.album_id("https://www.deezer.com/album/12114240"), "12114240")
        self.assertEqual(albums.album_id("https://www.deezer.com/en/album/12114240?utm=x"), "12114240")
        self.assertEqual(albums.album_id("deezer:12114240"), "12114240")
        self.assertEqual(albums.album_id("  deezer:album:5 "), "5")

    def test_other_text_is_not_an_album(self):
        for text in ("dark side of the moon", "https://www.deezer.com/track/5", "https://open.spotify.com/album/abc", "", None):
            self.assertIsNone(albums.album_id(text))


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_results_carry_what_the_picker_shows_and_a_link_that_expands(self):
        fake = FakeDeezer({
            "/search/album": {"data": [search_item(1, "The Wall", "Pink Floyd", 26), search_item(2, "The Wall", "Pink Floyd", 26),
                                       search_item(3, "The Wall Live", "Pink Floyd", 20)]},
            "/album/1": {"release_date": "1979-11-30", "nb_tracks": 26},
            "/album/3": {"release_date": "2000-03-01", "nb_tracks": 21},
        })
        found = await albums.search_albums("the wall", get_json=fake)
        # The same title and artist twice is one entry.
        self.assertEqual([item["id"] for item in found], ["1", "3"])
        self.assertEqual(found[0], {
            "id": "1", "title": "The Wall", "artist": "Pink Floyd", "cover": "https://img/1.jpg", "year": 1979,
            "tracks": 26, "url": "https://www.deezer.com/album/1"})
        self.assertEqual(found[1]["tracks"], 21)
        self.assertEqual(albums.album_id(found[0]["url"]), "1")

    async def test_a_missing_year_does_not_lose_the_album(self):
        fake = FakeDeezer({
            "/search/album": {"data": [search_item(1, "A", "B", 5)]},
            "/album/1": albums.AlbumError("busy"),
        })
        found = await albums.search_albums("a", get_json=fake)
        self.assertEqual(len(found), 1)
        self.assertIsNone(found[0]["year"])
        self.assertEqual(found[0]["tracks"], 5)

    async def test_nothing_to_search_asks_nobody(self):
        fake = FakeDeezer({})
        self.assertEqual(await albums.search_albums("   ", get_json=fake), [])
        self.assertEqual(fake.asked, [])

    async def test_the_source_being_down_is_an_album_error(self):
        fake = FakeDeezer({"/search/album": albums.AlbumError("Deezer answered 503.")})
        with self.assertRaises(albums.AlbumError):
            await albums.search_albums("x", get_json=fake)

    async def test_deezer_errors_inside_a_200_answer_are_errors(self):
        class Response:
            status = 200

            async def json(self, content_type=None):
                return {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        class Session:
            def __init__(self, *_args, **_kwargs):
                pass

            def get(self, _url):
                return Response()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        with mock.patch.object(albums.aiohttp, "ClientSession", Session):
            with self.assertRaisesRegex(albums.AlbumError, "Quota"):
                await albums._get_json("/search/album?q=x")


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_long_two_disc_album_comes_whole_and_in_order(self):
        # 130 songs over two discs, returned in pages of 100 and out of order within a page.
        everything = [song(f"D1T{n}", 1, n) for n in range(1, 71)] + [song(f"D2T{n}", 2, n) for n in range(1, 61)]
        shuffled = list(reversed(everything))

        def tracks(path):
            index = int(path.split("index=")[1])
            return {"data": shuffled[index:index + 100]}

        fake = FakeDeezer({
            "/album/9/tracks": tracks,
            "/album/9": {"id": 9, "title": "Epic", "artist": {"name": "Band"}, "nb_tracks": 130,
                         "release_date": "1999-01-02", "cover_big": "https://img/9.jpg"},
        })
        payload = await albums.fetch_album("9", get_json=fake)
        titles = [track["name"] for track in payload["tracks"]]
        self.assertEqual(len(titles), 130)
        self.assertEqual(titles, [item["title"] for item in everything])
        self.assertEqual((payload["name"], payload["artist"], payload["year"], payload["total"]), ("Epic", "Band", 1999, 130))
        self.assertEqual(payload["tracks"][0]["search_query"], "D1T1 Pink Floyd")
        self.assertEqual(payload["tracks"][0]["duration_ms"], 100000)

    async def test_the_cap_is_only_the_queue_size(self):
        self.assertEqual(albums.MAX_TRACKS, 500)
        many = [song(f"T{n}", 1, n) for n in range(1, 101)]
        fake = FakeDeezer({
            "/album/9/tracks": lambda path: {"data": many[int(path.split("index=")[1]):][:100]},
            "/album/9": {"id": 9, "title": "Long", "artist": {"name": "x"}, "nb_tracks": 100},
        })
        self.assertEqual(len((await albums.fetch_album("9", get_json=fake))["tracks"]), 100)
        capped = await albums.fetch_album("9", limit=40, get_json=fake)
        self.assertEqual(len(capped["tracks"]), 40)

    async def test_an_unknown_or_empty_album_is_an_error(self):
        with self.assertRaises(albums.AlbumError):
            await albums.fetch_album("1", get_json=FakeDeezer({"/album/1": {}}))
        empty = FakeDeezer({"/album/1/tracks": {"data": []}, "/album/1": {"id": 1, "title": "T", "nb_tracks": 0}})
        with self.assertRaises(albums.AlbumError):
            await albums.fetch_album("1", get_json=empty)

    async def test_a_track_without_an_artist_takes_the_albums(self):
        fake = FakeDeezer({
            "/album/1/tracks": {"data": [{"title": "Solo", "duration": 0}]},
            "/album/1": {"id": 1, "title": "T", "artist": {"name": "Alb"}, "nb_tracks": 1},
        })
        track = (await albums.fetch_album("1", get_json=fake))["tracks"][0]
        self.assertEqual((track["artists"], track["duration_ms"]), (["Alb"], None))


PAYLOAD = {
    "kind": "album", "name": "Epic", "artist": "Band", "cover": "https://img/9.jpg", "year": 1999, "total": 3,
    "tracks": [{"name": n, "title": f"{n} — Band", "search_query": f"{n} Band", "artists": ["Band"],
                "duration_ms": 61000, "thumbnail": "https://img/9.jpg"} for n in ("One", "Two", "Three")],
}


def make_ui():
    cog = MusicCog.__new__(MusicCog)
    return webui.WebUI(SimpleNamespace(get_cog=lambda name: cog, user=None)), cog


class WebUiTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_album_endpoint_lists_placeholders_in_order(self):
        ui, cog = make_ui()
        with mock.patch.object(albums, "fetch_album", mock.AsyncMock(return_value=PAYLOAD)):
            response = await ui.api_huddle_album(make_mocked_request("GET", "/x?ref=https://www.deezer.com/album/9"))
        data = json.loads(response.text)
        self.assertEqual([t["title"] for t in data["tracks"]], ["One", "Two", "Three"])
        self.assertEqual(data["tracks"][0], {"title": "One", "artist": "Band", "duration": 61, "thumbnail": "https://img/9.jpg",
                                             "query": "One Band"})
        self.assertEqual((data["name"], data["year"], data["total"]), ("Epic", 1999, 3))

    async def test_a_source_that_is_down_is_a_502_with_a_plain_message(self):
        ui, _cog = make_ui()
        with mock.patch.object(albums, "fetch_album", mock.AsyncMock(side_effect=albums.AlbumError("Deezer answered 503."))):
            response = await ui.api_huddle_album(make_mocked_request("GET", "/x?ref=deezer:9"))
        self.assertEqual(response.status, 502)

    async def test_album_search_is_kept_ten_minutes_and_reports_the_source_down(self):
        ui, _cog = make_ui()
        found = [{"id": "1", "title": "T", "artist": "A", "cover": None, "year": 2000, "tracks": 3, "url": "https://www.deezer.com/album/1"}]
        search = mock.AsyncMock(return_value=found)
        with mock.patch.object(albums, "search_albums", search):
            first = json.loads((await ui.api_albums(make_mocked_request("GET", "/x?q=Hello+World"))).text)
            again = json.loads((await ui.api_albums(make_mocked_request("GET", "/x?q=hello world"))).text)
        self.assertEqual(first, {"results": found})
        self.assertEqual(again, first)
        search.assert_awaited_once()
        with mock.patch.object(albums, "search_albums", mock.AsyncMock(side_effect=albums.AlbumError("down"))):
            response = await ui.api_albums(make_mocked_request("GET", "/x?q=other"))
        self.assertEqual(response.status, 502)
        empty = await ui.api_albums(make_mocked_request("GET", "/x?q=%20"))
        self.assertEqual(json.loads(empty.text), {"results": []})

    async def test_a_hoffle_room_gets_the_whole_album_as_one_action(self):
        ui, cog = make_ui()
        ui.bot.user = None
        cog.album_collection = mock.AsyncMock(return_value=(PAYLOAD, []))
        sent = mock.AsyncMock(return_value={"queue": []})
        request = make_mocked_request("POST", "/api/guilds/huddle:abc/play", match_info={"guild_id": "huddle:abc"})
        request.json = mock.AsyncMock(return_value={"query": "https://www.deezer.com/album/9", "next": True})
        with mock.patch.object(huddle, "is_huddle_id", return_value=True), mock.patch.object(huddle, "play_many", sent):
            data = json.loads((await ui.api_play(request)).text)
        self.assertEqual(data["added"], 3)
        entries = sent.await_args.args[1]
        self.assertEqual([e["title"] for e in entries], ["One", "Two", "Three"])
        self.assertEqual(sent.await_args.kwargs["next_up"], True)
        self.assertEqual(sent.await_args.args[2], "Epic")


class HuddlePlaceholderTests(unittest.IsolatedAsyncioTestCase):
    async def test_play_many_keeps_album_order_artist_and_next(self):
        sent = {}

        async def request(method, path, body=None):
            sent.update(body)
            return {}

        entries = [{"title": "One", "url": "spotify:search:One Band", "artist": "Band", "duration": 61, "thumbnail": "t"},
                   {"title": "Two", "url": "spotify:search:Two Band", "artist": "Band"}]
        with mock.patch.object(huddle, "_request", request), \
                mock.patch.object(huddle, "room_state", mock.AsyncMock(return_value={})), \
                mock.patch.object(huddle, "channel_id_from", return_value="c1"):
            await huddle.play_many("huddle:c1", entries, "Epic", cover="cv", next_up=True)
        self.assertEqual([(t["title"], t["artist"], t["query"]) for t in sent["tracks"]],
                         [("One", "Band", "One Band"), ("Two", "Band", "Two Band")])
        self.assertTrue(sent["next"])
        self.assertFalse(sent["startNow"])


if __name__ == "__main__":
    unittest.main()
