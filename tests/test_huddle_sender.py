"""The process that sends a Hoffle room's music (huddle_sender.py) and the bot's line to it (huddle_voice.Line)."""
import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription

import club
import huddle_sender
import huddle_voice

BLOCK = np.full((960, 2), 8000, "<i2").tobytes()


def samples(data):
    return np.frombuffer(data, "<i2").reshape(-1, 2).astype(int)


class MouthTests(unittest.TestCase):
    def setUp(self):
        self.said = []
        self.mouth = huddle_sender.Mouth(1, self.said.append)
        self.mouth.hear({"t": "play", "on": True})

    def test_an_empty_cushion_is_a_soft_gap_and_is_counted_once(self):
        self.mouth.blocks.extend([BLOCK, BLOCK])
        sound = np.concatenate([samples(self.mouth.next_block()) for _ in range(5)])
        self.assertEqual((self.mouth.dips, self.mouth.dip_blocks, self.mouth.played), (1, 3, 2))
        self.assertLess(np.abs(np.diff(sound[:, 0])).max(), 60)              # no click where it stops or begins
        self.assertEqual(sound[1500, 0], 8000)
        self.assertFalse(sound[-960:].any())

    def test_nothing_playing_is_no_dip(self):
        self.mouth.hear({"t": "play", "on": False})
        self.mouth.next_block()
        self.assertEqual((self.mouth.dips, self.mouth.dip_blocks), (0, 0))

    def test_flush_drops_what_waits_and_counts_anew(self):
        self.mouth.blocks.extend([BLOCK] * 4)
        self.mouth.next_block()
        self.mouth.hear({"t": "flush", "gen": 7})
        self.assertEqual((len(self.mouth.blocks), self.mouth.gen, self.mouth.played), (0, 7, 0))

    def test_volume(self):
        self.mouth.hear({"t": "volume", "v": 0.5})
        self.mouth.blocks.extend([BLOCK, BLOCK])
        self.mouth.next_block()
        self.assertEqual(samples(self.mouth.next_block())[0, 0], 4000)


def line(source, **more):
    publisher = SimpleNamespace(source=source, channel_id="room", **more)
    it = object.__new__(huddle_voice.Line)
    it.publisher, it.gen, it.sent, it.played, it.at, it.playing, it.volume, it.wrote = publisher, 0, 0, 0, time.monotonic(), None, None, []
    it._write = lambda kind, body: it.wrote.append((kind, body))
    return it


class LineTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_booth_open_means_a_short_cushion(self):
        engine = SimpleNamespace(light=club.Feed(), render=lambda: BLOCK)
        it = line(SimpleNamespace(dj=engine, _paused=True, take=lambda ahead: BLOCK))
        session = SimpleNamespace(watched_at=time.monotonic())
        with mock.patch.dict(huddle_voice.dj.sessions, {huddle_voice.huddle.PREFIX + "room": session}):
            self.assertEqual(it.target(), it.HANDS_ON)
            session.watched_at -= 60
            self.assertEqual(it.target(), it.ALONE)

    async def test_it_fills_to_the_target_and_no_further(self):
        it = line(SimpleNamespace(dj=object(), _paused=True, take=lambda ahead: BLOCK))
        for _ in range(100):
            self.assertLessEqual(it.step(), 3)
        self.assertEqual(it.sent, round(it.ALONE / 0.02))
        it.played, it.at = 10, time.monotonic()
        self.assertAlmostEqual(sum(it.step() for _ in range(10)), 10, delta=1)      # the clock runs on

    async def test_a_seek_throws_the_cushion_away(self):
        track = huddle_voice.RoomAudioTrack()
        it = line(track)
        track.on_flush = it.flush
        track._paused = False
        for _ in range(5):
            track._frames.put_nowait(BLOCK)
        it.step(), it.step()
        self.assertEqual(it.sent, 5)
        await track._stop_process()
        self.assertEqual((it.sent, it.gen), (0, 1))
        self.assertEqual(json.loads(it.wrote[-1][1]), {"t": "flush", "gen": 1})
        await it.hear({"t": "tick", "gen": 0, "played": 4, "at": time.monotonic()})         # said before the flush
        self.assertEqual(it.played, 0)

    async def test_an_automix_begins_when_it_is_heard_not_when_it_is_handed_over(self):
        track, begun = huddle_voice.RoomAudioTrack(), []
        track._paused = False
        for item in (BLOCK, lambda: begun.append(1), BLOCK):
            track._frames.put_nowait(item)
        self.assertEqual([track.take(0.05), track.take(0.05), track.take(0.05)], [BLOCK, BLOCK, None])
        self.assertEqual(begun, [])
        await asyncio.sleep(0.1)
        self.assertEqual(begun, [1])

    async def test_the_lights_wait_for_the_music(self):
        feed = club.Feed()
        feed.delay = 800
        feed.add(1000.0, [0.5] * 6)
        feed.event("build", 1000, until=2000)
        self.assertEqual(feed.frames[0][0], 1800)
        self.assertEqual((feed.events[0]["at"], feed.events[0]["until"]), (1800, 2800))


class WholeWay(unittest.IsolatedAsyncioTestCase):
    """The real process, a real WebRTC listener."""

    def publisher(self):
        pub = object.__new__(huddle_voice.RoomPublisher)
        pub.channel_id, pub.source, pub.answered, pub.pending_candidates, pub.sent = "room", huddle_voice.RoomAudioTrack(), set(), {}, asyncio.Queue()
        pub.websocket = SimpleNamespace(send_json=pub.sent.put, closed=False, close=mock.AsyncMock())
        return pub

    async def test_a_tone_arrives_whole_though_the_bot_is_stuck(self):
        pub, at = self.publisher(), [0]

        def render():
            t = np.arange(at[0], at[0] + 960) / 48000
            at[0] += 960
            return np.column_stack([9000 * np.sin(2 * np.pi * 440 * t), 5000 * np.sin(2 * np.pi * 660 * t)]).astype("<i2").tobytes()
        pub.source.dj = SimpleNamespace(render=render)
        sender = huddle_voice.Sender()
        self.assertTrue(await sender.ready())
        pub.line = huddle_voice.Line(sender, pub)
        peer, track = RTCPeerConnection(), asyncio.get_running_loop().create_future()
        peer.addTransceiver("audio", direction="recvonly")
        peer.on("track", lambda t: track.set_result(t))
        await peer.setLocalDescription(await peer.createOffer())
        await pub._answer("me", {"sdp": peer.localDescription.sdp, "type": peer.localDescription.type})
        answer = (await asyncio.wait_for(pub.sent.get(), 10))["data"]["description"]
        await peer.setRemoteDescription(RTCSessionDescription(**answer))
        track, got = await track, []
        for k in range(100):
            frame = await asyncio.wait_for(track.recv(), 5)
            got.append(frame.to_ndarray().reshape(-1, 2).astype(float))
            if k == 60:
                time.sleep(0.4)
        sound = np.concatenate(got[20:])
        for side, hz, loud in ((0, 440, 9000), (1, 660, 5000)):
            x = sound[:, side]
            t = np.arange(len(x)) / 48000
            basis = np.column_stack([np.sin(2 * np.pi * hz * t), np.cos(2 * np.pi * hz * t)])
            fit, *_ = np.linalg.lstsq(basis, x, rcond=None)
            self.assertAlmostEqual(np.hypot(*fit), loud, delta=0.05 * loud)
            self.assertLess(np.abs(x - basis @ fit).max(), 0.1 * loud)          # one unbroken tone, both sides apart
        # The process dies: the room is joined anew, so that every listener asks again.
        sender.process.kill()
        for _ in range(100):
            if pub.line is None:
                break
            await asyncio.sleep(0.05)
        self.assertIsNone(pub.line)
        pub.websocket.close.assert_awaited_once()
        self.assertTrue(await sender.ready())
        await sender.stop()
        await peer.close()

    async def test_a_room_from_joining_to_sound_and_again_after_a_crash(self):
        """The publisher as it runs, against a stand-in for Hoffle's hub."""
        from aiohttp import web
        joined, answers, sockets = asyncio.Queue(), asyncio.Queue(), []

        async def hub(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sockets.append(ws)
            async for message in ws:
                data = json.loads(message.data)
                if data["t"] == "voice-join":
                    joined.put_nowait(ws)
                elif data["t"] == "signal":
                    answers.put_nowait(data)
            return ws
        app = web.Application()
        app.router.add_get("/api/realtime", hub)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        async def listen(ws):
            peer, track = RTCPeerConnection(), asyncio.get_running_loop().create_future()
            peer.addTransceiver("audio", direction="recvonly")
            peer.on("track", lambda t: track.set_result(t))
            await peer.setLocalDescription(await peer.createOffer())
            await ws.send_json({"t": "signal", "from": "ear", "data": {"kind": "offer", "description": {"type": "offer", "sdp": peer.localDescription.sdp}}})
            said = await asyncio.wait_for(answers.get(), 15)
            self.assertEqual((said["to"], said["data"]["kind"]), ("ear", "answer"))
            await peer.setRemoteDescription(RTCSessionDescription(**said["data"]["description"]))
            music = await track
            for _ in range(40):
                frame = await asyncio.wait_for(music.recv(), 5)
            await peer.close()
            return np.abs(frame.to_ndarray()).max()

        sender = huddle_voice.Sender()
        with mock.patch.object(huddle_voice.config, "HUDDLE_BASE_URL", "http://127.0.0.1:%d/" % port):
            pub = huddle_voice.RoomPublisher("room", {}, sender)
            tone = (9000 * np.sin(2 * np.pi * 500 * np.arange(960) / 48000)).astype("<i2")
            pub.source.dj = SimpleNamespace(render=lambda: np.column_stack([tone, tone]).tobytes(), light=None)
            try:
                self.assertGreater(await listen(await asyncio.wait_for(joined.get(), 15)), 5000)
                sender.process.kill()
                self.assertGreater(await listen(await asyncio.wait_for(joined.get(), 15)), 5000)
                self.assertIsNotNone(pub.line)
            finally:
                await pub.stop()
                await sender.stop()
                await runner.cleanup()
        self.assertEqual(sender.lines, {})

    async def test_without_the_process_the_bot_sends_itself(self):
        sender = huddle_voice.Sender()
        with mock.patch.object(huddle_voice.huddle_sender, "__file__", "/nowhere/sender.py"):
            self.assertFalse(await sender.ready())


if __name__ == "__main__":
    unittest.main()
