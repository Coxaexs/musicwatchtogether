"""Sends a Hoffle room's music, as a small process of its own beside the bot (huddle_voice.py starts it).

Why apart: in the bot, everything shares one Python. A blocked event loop, a garbage collection or eight slow jobs in the work queue
the Opus encoder waited in held the music up, and listeners heard it stutter (measured 2026-12-27: a full queue is silence for as long
as it lasts). Here nothing else runs, and a cushion of blocks already made (the bot decides how many) carries the music over whatever
holds the bot up. The music is encoded once for all listeners, not once for each.

stdin, from the bot: 1 byte kind, 2 bytes room, 4 bytes length, then the body:
    A  one block of s16le stereo, 20 ms
    J  a message as JSON: {"t": "answer", "peer", "sdp", "type", "candidates": [...]}, {"t": "candidate", "peer", ...},
       {"t": "flush", "gen"}, {"t": "volume", "v"}, {"t": "play", "on"}, {"t": "close"}
stdout, to the bot: a JSON line each: {"t": "answer", ...}, {"t": "tick", "gen", "played", "left", "at"} five times a second,
    {"t": "health", ...} every ten seconds, {"t": "ready"}.
"""
import asyncio
from collections import deque
from fractions import Fraction
import gc
import json
import logging
import os
import struct
import sys
import time

import numpy as np

SAMPLE_RATE = 48_000
SAMPLES = 960
BLOCK = SAMPLES / SAMPLE_RATE
BYTES = SAMPLES * 4
HEAD = struct.Struct("!cHI")
TICK_EVERY = 10
HEALTH_EVERY = 10.0
#: Later than this and the clock starts anew (the machine slept) instead of a burst of packets.
CATCH_UP = 0.2


class Mouth:
    """A room's blocks in, encoded packets out, one each 20 ms by the clock. An empty cushion is a soft gap, not a click."""

    kind = "audio"

    def __init__(self, room, say):
        self.room, self.say = room, say
        self.blocks = deque()
        self.gen = self.played = self.dips = self.dip_blocks = self.count = 0
        self.playing = False
        self.volume = 1.0
        self.last = np.zeros(2, np.float32)
        self.quiet = True
        self.next_at = None
        self.encoder = None

    def next_block(self):
        """The next 20 ms as s16le bytes, whatever there is."""
        if not self.blocks:
            if self.playing and not self.quiet:
                self.dips += 1
            if self.playing and self.played:
                self.dip_blocks += 1
            if self.quiet:
                return bytes(BYTES)
            # From the last sample down to nothing in 5 ms.
            out = np.zeros((SAMPLES, 2), np.float32)
            out[:240] = self.last * np.linspace(1, 0, 240, dtype=np.float32)[:, None]
            self.quiet, self.last = True, np.zeros(2, np.float32)
            return out.astype("<i2").tobytes()
        data = self.blocks.popleft()
        self.played += 1
        if self.volume < 0.999 or self.quiet:
            x = np.frombuffer(data, "<i2").reshape(-1, 2).astype(np.float32) * self.volume
            if self.quiet:
                x[:240] *= np.linspace(0, 1, 240, dtype=np.float32)[:, None]
            data = np.clip(x, -32768, 32767).astype("<i2").tobytes()
        self.quiet = False
        self.last = np.frombuffer(data[-4:], "<i2").astype(np.float32)
        return data

    def tick(self):
        self.say({"t": "tick", "room": self.room, "gen": self.gen, "played": self.played, "left": len(self.blocks), "at": time.monotonic()})

    def hear(self, message):
        kind = message["t"]
        if kind == "flush":
            self.blocks.clear()
            self.gen, self.played = message["gen"], 0
        elif kind == "volume":
            self.volume = max(0.0, min(1.0, float(message["v"])))
        elif kind == "play":
            self.playing = bool(message["on"])


def main():
    import av
    from av import AudioFrame
    from av.packet import Packet
    from aiortc import MediaStreamTrack, RTCPeerConnection
    from aiortc.contrib.media import MediaRelay
    import huddle_rtc

    class Track(MediaStreamTrack):
        kind = "audio"

        def __init__(self, mouth):
            super().__init__()
            self.mouth, self.pts = mouth, 0
            self.encoder = huddle_rtc.MusicOpusEncoder()

        async def recv(self):
            loop, mouth = asyncio.get_running_loop(), self.mouth
            while True:
                now = loop.time()
                if mouth.next_at is None or now - mouth.next_at > CATCH_UP:
                    mouth.next_at = now
                elif mouth.next_at > now:
                    await asyncio.sleep(mouth.next_at - now)
                mouth.next_at += BLOCK
                frame = AudioFrame(format="s16", layout="stereo", samples=SAMPLES)
                frame.planes[0].update(mouth.next_block())
                frame.sample_rate, frame.pts, frame.time_base = SAMPLE_RATE, self.pts, Fraction(1, SAMPLE_RATE)
                self.pts += SAMPLES
                mouth.count += 1
                if mouth.count % TICK_EVERY == 0:
                    mouth.tick()
                payloads, timestamp = self.encoder.encode(frame)
                if payloads:
                    packet = Packet(payloads[0])
                    packet.pts, packet.time_base = timestamp, Fraction(1, SAMPLE_RATE)
                    return packet

    out = sys.stdout.buffer

    def say(message):
        out.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        out.flush()

    class Room:
        def __init__(self, number):
            self.mouth = Mouth(number, say)
            self.track, self.relay = Track(self.mouth), MediaRelay()
            self.peers, self.lost = {}, {}

        async def answer(self, message):
            who = message["peer"]
            peer = self.peers.get(who)
            if peer is None or peer.connectionState in ("closed", "failed"):
                peer = self.peers[who] = RTCPeerConnection()

                @peer.on("connectionstatechange")
                async def changed():
                    if peer.connectionState in ("failed", "closed"):
                        await peer.close()
                        if self.peers.get(who) is peer:
                            self.peers.pop(who, None)
                            self.lost.pop(who, None)
            description = await huddle_rtc.answer(peer, message, lambda: self.relay.subscribe(self.track))
            say({"t": "answer", "room": self.mouth.room, "peer": who, "type": description.type, "sdp": description.sdp})

        async def health(self):
            """How each listener's line does, as their browser reports it back."""
            worst = {"lost": 0.0, "jitter": 0, "trip": 0}
            for who, peer in list(self.peers.items()):
                if peer.connectionState != "connected":
                    continue
                for s in (await peer.getStats()).values():
                    if s.type != "remote-inbound-rtp":
                        continue
                    sent = sum(t.sender._RTCRtpSender__packet_count for t in peer.getTransceivers() if t.sender.track)
                    before = self.lost.get(who, (0, 0))
                    self.lost[who] = (s.packetsLost, sent)
                    lost = 100 * max(0, s.packetsLost - before[0]) / max(1, sent - before[1])
                    worst = {"lost": max(worst["lost"], round(lost, 2)), "jitter": max(worst["jitter"], round(1000 * s.jitter / SAMPLE_RATE if s.jitter > 1 else 1000 * s.jitter)),
                             "trip": max(worst["trip"], round(1000 * (s.roundTripTime or 0)))}
            m = self.mouth
            say({"t": "health", "room": m.room, "listeners": sum(p.connectionState == "connected" for p in self.peers.values()), **worst, "dips": m.dips, "dip_ms": m.dip_blocks * 20})
            m.dips = m.dip_blocks = 0

        async def close(self):
            for peer in list(self.peers.values()):
                await peer.close()
            self.track.stop()

    async def run():
        rooms, loop = {}, asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=1 << 22)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        tasks = set()

        def later(work):
            async def safely():
                try:
                    await work
                except Exception as error:  # noqa: BLE001
                    say({"t": "error", "text": "%s: %s" % (type(error).__name__, error)})
            task = asyncio.create_task(safely())
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        async def healths():
            while True:
                await asyncio.sleep(HEALTH_EVERY)
                for room in list(rooms.values()):
                    if room.mouth.count:
                        await room.health()

        later(healths())
        gc.collect()
        gc.freeze()
        say({"t": "ready"})
        while True:
            try:
                kind, number, size = HEAD.unpack(await reader.readexactly(HEAD.size))
                body = await reader.readexactly(size)
            except asyncio.IncompleteReadError:
                break                                   # the bot is gone
            room = rooms.get(number)
            if room is None:
                room = rooms[number] = Room(number)
            if kind == b"A":
                room.mouth.blocks.append(body)
                continue
            message = json.loads(body)
            if message["t"] == "answer":
                later(room.answer(message))
            elif message["t"] == "candidate":
                peer = room.peers.get(message["peer"])
                if peer:
                    later(huddle_rtc.add_candidate(peer, message["candidate"]))
            elif message["t"] == "close":
                rooms.pop(number, None)
                later(room.close())
            else:
                room.mouth.hear(message)
        for room in rooms.values():
            await room.close()

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    av.logging.set_level(av.logging.ERROR)
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
