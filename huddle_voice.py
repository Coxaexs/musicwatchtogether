"""Real WebRTC audio publishing for Huddle voice rooms.

The existing Huddle player remains the command/queue control plane. This module
watches that state, decodes each room's current source exactly once with FFmpeg,
and publishes the resulting audio as a genuine WebRTC bot participant.
"""

import asyncio
from collections import deque
import gc
from fractions import Fraction
import json
import logging
import os
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

import aiohttp
import numpy as np
from av import AudioFrame
from aiortc import MediaStreamTrack, RTCPeerConnection
from aiortc.contrib.media import MediaRelay

import club
import config
import dj
import huddle
import huddle_rtc
from huddle_rtc import OPUS_BITRATE, MusicOpusEncoder  # noqa: F401
import huddle_sender
import melody
import lufs
import mixer
from loop_watchdog import LoopWatchdog
import stems


def _mix_keys(track: dict):
    """Cache keys for a Huddle track's analysis."""
    return [mixer.track_key(track.get("pageUrl")),
            mixer.track_key(track.get("query"))]


logger = logging.getLogger("MusicBot.HuddleVoice")
#: The running HuddleVoiceManager, so the DJ booth can see room players.
MANAGER = None
SAMPLE_RATE = 48_000
SAMPLES_PER_FRAME = 960
CHANNELS = 2
BYTES_PER_FRAME = SAMPLES_PER_FRAME * CHANNELS * 2
# Keep three seconds of already-decoded PCM ahead of the sender. This does not
# add three seconds of playback latency: FFmpeg fills it faster than realtime,
# while the first frame is still sent immediately. It does absorb CDN and
# scheduler stalls that otherwise arrive as tiny silent "dips".
BUFFERED_FRAMES = 150
MUSIC_FILTERS = {
    "bassboost": "bass=g=10:f=110:w=0.6",
    "nightcore": "aresample=48000,asetrate=48000*1.25",
    "slowed": "aresample=48000,asetrate=48000*0.85",
    "8d": "apulsator=hz=0.09",
    "karaoke": "pan=stereo|c0=c0-c1|c1=c1-c0",
}


def _api_url(path: str) -> str:
    return urljoin(config.HUDDLE_BASE_URL.rstrip("/") + "/", path.lstrip("/"))


def _socket_url() -> str:
    parsed = urlparse(_api_url("api/realtime"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse(parsed._replace(scheme=scheme))


class RoomAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self):
        super().__init__()
        self._process = None
        self._reader_task = None
        # Nearly half a second absorbs FFmpeg/network scheduling jitter. The
        # WebRTC sender consumes this queue at an exact 20 ms cadence.
        self._frames = asyncio.Queue(maxsize=BUFFERED_FRAMES)
        self._process_lock = asyncio.Lock()
        self._paused = True
        self._volume = 1.0
        self._pts = 0
        self._next_frame_at = None
        self._url = None
        self.track_id = None
        self._filters = []
        #: Level for the song playing (lufs.filters_for), spliced into every decoder for it.
        self._gain = []
        self._mix = None
        # Seconds into the source that the decoder has delivered so far.
        self._start_pos = 0.0
        self._src_pos = 0.0
        # A live DJ booth (dj.DJEngine) replaces the FFmpeg source entirely.
        self.dj = None
        # The club's lights for the ordinary player (club.Feed, set by the
        # publisher), measured off the decoded blocks waiting to be sent.
        self.light = None
        self.meter = club.PlayerMeter()
        #: AutoMix's analysis of the song playing (its beat grid), or None.
        self.analysis = None
        # Blocks put into the queue and taken out of it since it was last
        # emptied, and the blocks of a spliced AutoMix transition among them
        # (first, end, and the outgoing song's mix point): the lights' beat
        # for a block depends on which song (or the blend) it belongs to.
        self._queued = 0
        self._taken = 0
        self._segment = None
        #: Called when what was already handed to the sender must not be heard any more (a seek, a pause, another song).
        self.on_flush = None
        self._marker = None
        #: The AutoMix blend the lights are showing ({"style", "progress"}), or None.
        self.mix_info = None

    async def configure(
        self,
        url: str,
        position_seconds: float,
        paused: bool,
        volume: int,
        duration_seconds: float = 0,
        settings: dict | None = None,
        track_id: str | None = None,
        gain_url: str | None = None,
    ):
        """gain_url: the song's own file when `url` is something else for it (the karaoke
        instrumental), so both play at the song's measured level."""
        self._volume = max(0.0, min(1.0, volume / 100))
        async with self._process_lock:
            await self._stop_process()
            self._paused = paused
            self._url = url
            if track_id != self.track_id:
                self.meter.reset()
            self.track_id = track_id
            self._start_pos = self._src_pos = max(0.0, position_seconds)
            if paused or not url:
                return
            settings = settings or {}
            self._gain = lufs.filters_for(gain_url or url)
            filters = self._with_gain(self._base_filters(settings), self._gain)
            # With AutoMix the mixer renders the transition; the old
            # fade-out/fade-in only applies to the plain crossfade setting.
            fade = 0 if settings.get("automix") else int(settings.get("crossfade_seconds") or 0)
            if fade:
                filters.append(f"afade=t=in:st=0:d={min(fade, 2)}")
                remaining = max(0, duration_seconds - position_seconds)
                fade_start = remaining - fade
                if fade_start > fade:
                    filters.append(
                        f"afade=t=out:st={fade_start:.2f}:d={fade}"
                    )
            self._filters = self._base_filters(settings)
            self._process = await self._spawn(url, position_seconds, filters)
            logger.info(
                "Started Huddle audio at %.2fs (pid %s)",
                position_seconds,
                self._process.pid,
            )
            self._reader_task = asyncio.create_task(self._pump_frames())

    @staticmethod
    def _with_gain(filters: list, gain: list) -> list:
        """Put the song's level after the preset (so a bass boost is limited too), before the resampler."""
        if not gain:
            return list(filters)
        at = next((i for i, f in enumerate(filters) if f.startswith("aresample")), len(filters))
        return [*filters[:at], *gain, *filters[at:]]

    @staticmethod
    def _base_filters(settings: dict) -> list:
        filters = []
        preset = settings.get("audio_filter")
        if preset in MUSIC_FILTERS:
            filters.append(MUSIC_FILTERS[preset])
        # Use libsoxr's high-quality resampler. `async=1000` used to
        # continuously stretch/drop samples to chase source timestamps,
        # which can sound like a faint watery noise on music.
        filters.append("aresample=48000:resampler=soxr:precision=28")
        return filters

    @staticmethod
    async def _spawn(url: str, position_seconds: float, filters: list):
        # ffmpeg refuses to open a file with these: they are http options.
        network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
        command = [
            "ffmpeg", "-nostdin", "-loglevel", "error",
            "-ss", f"{max(0.0, position_seconds):.3f}",
            *(network if url.startswith("http") else []),
            "-i", url, "-vn", "-af", ",".join(filters),
            "-acodec", "pcm_s16le", "-f", "s16le",
            "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1",
        ]
        return await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    def set_mix(self, mix: dict | None):
        """Arm a rendered transition out of the song now playing.

        mix: {url, out_at, segment (s16le bytes), next_url, next_resume,
              next_track_id, on_start (called when the segment goes out)}
        """
        self._mix = mix

    def mix_armed_for(self, url: str) -> dict | None:
        mix = self._mix
        if mix and mix["url"] == url and self._start_pos < mix["out_at"] - 0.25:
            return mix
        return None

    def set_volume(self, volume: int):
        self._volume = max(0.0, min(1.0, volume / 100))

    async def _stop_process(self):
        reader_task = self._reader_task
        self._reader_task = None
        if reader_task:
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
        while not self._frames.empty():
            try:
                self._frames.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._queued = self._taken = 0
        self._segment = None
        if self._marker is not None:
            self._marker.cancel()
            self._marker = None
        if self.on_flush is not None:
            self.on_flush()

        process = self._process
        self._process = None
        await self._kill(process)

    @staticmethod
    async def _kill(process):
        if not process or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), timeout=2)
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()

    async def _put_bytes(self, pending: bytearray):
        while len(pending) >= BYTES_PER_FRAME:
            await self._frames.put(bytes(pending[:BYTES_PER_FRAME]))
            self._queued += 1
            del pending[:BYTES_PER_FRAME]

    async def _pump_frames(self):
        pending = bytearray()
        bytes_per_second = SAMPLE_RATE * CHANNELS * 2
        try:
            while True:
                process = self._process
                if not process or not process.stdout:
                    return
                try:
                    data = await process.stdout.readexactly(BYTES_PER_FRAME)
                except asyncio.IncompleteReadError as partial:
                    pending.extend(partial.partial)
                    await self._put_bytes(pending)
                    return
                mix = self.mix_armed_for(self._url)
                frame_seconds = len(data) / bytes_per_second
                if mix and self._src_pos + frame_seconds >= mix["out_at"]:
                    # Cut the outgoing song on the exact sample, splice in
                    # the rendered transition, then carry on with the next
                    # song where the transition leaves it.
                    keep = int((mix["out_at"] - self._src_pos) * SAMPLE_RATE) * CHANNELS * 2
                    pending.extend(data[: max(0, keep)])
                    await self._put_bytes(pending)
                    await self._frames.put(mix["on_start"])
                    pending.extend(mix["segment"])
                    first = self._queued
                    self._segment = (first, first + len(pending) // BYTES_PER_FRAME, mix["out_at"])
                    self._mix = None
                    self._url = mix["next_url"]
                    self.track_id = mix["next_track_id"]
                    self._start_pos = self._src_pos = mix["next_resume"]
                    self._gain = mix.get("next_gain") or []
                    replacement = await self._spawn(
                        mix["next_url"], mix["next_resume"],
                        self._with_gain(self._filters, self._gain))
                    self._process = replacement
                    asyncio.create_task(self._kill(process))
                    logger.info("AutoMix: transition into %s (pid %s)",
                                mix["next_track_id"], replacement.pid)
                    await self._put_bytes(pending)
                    continue
                self._src_pos += frame_seconds
                pending.extend(data)
                # Backpressure keeps FFmpeg close to the listener instead of
                # racing through the track and dropping decoded music.
                await self._put_bytes(pending)
        except (asyncio.CancelledError, ConnectionError):
            return

    async def shutdown(self):
        async with self._process_lock:
            await self._stop_process()
        super().stop()

    def _light_ahead(self):
        """The club's light LOOKAHEAD ahead of this block: from the decoded
        block that will be sent then (FFmpeg keeps seconds of them queued)."""
        queue = getattr(self._frames, "_queue", None)
        if not queue:
            return
        ahead = min(len(queue) - 1, int(club.LOOKAHEAD * SAMPLE_RATE / SAMPLES_PER_FRAME))
        item = queue[ahead]
        if not isinstance(item, bytes):
            return                       # a mix marker: the next block will do
        values = self.meter.frame(item)
        block = SAMPLES_PER_FRAME / SAMPLE_RATE
        index = self._taken + sum(1 for i in range(ahead) if isinstance(queue[i], bytes))
        segment = self._segment
        mix = None
        if segment and index < segment[1]:
            first, end, out_at = segment
            if index >= first:
                # The blend itself: neither song's grid holds, so the
                # listeners find the beat from the kicks until it is over.
                beat = bpm = None
                mix = {"style": "AutoMix", "progress": round((index - first) / max(1, end - first) * 20) / 20}
            else:
                beat, bpm = club.player_beat(self.analysis, out_at - (first - index) * block)
        else:
            self._segment = None
            position = self._src_pos - (len(queue) - ahead) * block
            beat, bpm = club.player_beat(self.analysis, position)
        if mix != self.mix_info:
            self.mix_info = mix
            self.light.info = {**(self.light.info or {"mode": "player"}), "mix": mix}
        self.light.add(time.time() * 1000 + ahead * 1000 * block, values, beat, bpm, notes=self.meter.notes)

    def take(self, ahead: float):
        """The next block for the sender, heard `ahead` seconds from now, or None when there is none (yet)."""
        engine = self.dj
        if engine is not None:
            light = getattr(engine, "light", None)
            if light is not None:
                light.delay = ahead * 1000
            try:
                return engine.render()
            except Exception:
                logger.exception("DJ render failed")
                return bytes(BYTES_PER_FRAME)
        if self._paused:
            return None
        while True:
            try:
                item = self._frames.get_nowait()
            except asyncio.QueueEmpty:
                return None
            if not callable(item):
                break
            # A transition marker: the mix starts with the next frame.
            self._marker = asyncio.get_running_loop().call_later(ahead, self._mix_begins, item)
        self._taken += 1
        if self.light is not None and self.light.wanted:
            self.light.delay = ahead * 1000
            self._light_ahead()
        return item

    @staticmethod
    def _mix_begins(item):
        try:
            item()
        except Exception:
            logger.exception("AutoMix start callback failed")

    async def recv(self):
        loop = asyncio.get_running_loop()
        frame_duration = SAMPLES_PER_FRAME / SAMPLE_RATE
        if self._next_frame_at is None:
            self._next_frame_at = loop.time()
        else:
            self._next_frame_at += frame_duration
            now = loop.time()
            # Never burst several packets to "catch up" after FFmpeg/network
            # briefly delayed a frame. Bursts sound like tiny dips at the
            # receiver even though no PCM was lost.
            if self._next_frame_at < now:
                self._next_frame_at = now
            else:
                await asyncio.sleep(self._next_frame_at - now)

        data = bytes(BYTES_PER_FRAME)
        engine = self.dj
        if engine is not None:
            try:
                data = engine.render()
            except Exception:
                logger.exception("DJ render failed")
            frame = AudioFrame(format="s16", layout="stereo", samples=SAMPLES_PER_FRAME)
            frame.planes[0].update(data)
            frame.sample_rate = SAMPLE_RATE
            frame.pts = self._pts
            frame.time_base = Fraction(1, SAMPLE_RATE)
            self._pts += SAMPLES_PER_FRAME
            return frame
        if not self._paused:
            try:
                # Wait for real PCM instead of injecting a silent frame every
                # time FFmpeg and the sender wake a few milliseconds apart.
                item = await asyncio.wait_for(self._frames.get(), timeout=1)
                if callable(item):
                    # A transition marker: the mix starts with this frame.
                    try:
                        item()
                    except Exception:
                        logger.exception("AutoMix start callback failed")
                    item = await asyncio.wait_for(self._frames.get(), timeout=1)
                if isinstance(item, bytes):
                    self._taken += 1
                    data = item
            except asyncio.TimeoutError:
                pass
            if self.light is not None and self.light.wanted:
                self._light_ahead()

        if self._volume < 0.999 and data.strip(b"\0"):
            # Vectorised: the per-sample Python loop cost ~0.4 ms of every
            # 20 ms frame on the event loop the sender shares with everything.
            samples = np.frombuffer(data, dtype="<i2").astype(np.float32)
            data = np.clip(samples * self._volume, -32768, 32767).astype("<i2").tobytes()

        frame = AudioFrame(format="s16", layout="stereo", samples=SAMPLES_PER_FRAME)
        frame.planes[0].update(data)
        frame.sample_rate = SAMPLE_RATE
        frame.pts = self._pts
        frame.time_base = Fraction(1, SAMPLE_RATE)
        self._pts += SAMPLES_PER_FRAME
        return frame


class Sender:
    """The process that sends the music (huddle_sender.py), one for all rooms: started with the first room that needs it."""

    def __init__(self):
        self.process = None
        self.lines = {}
        self.numbers = 0
        self.starting = asyncio.Lock()
        self.tasks = []

    @staticmethod
    def wanted() -> bool:
        return os.getenv("HUDDLE_SENDER", "1") != "0"

    async def ready(self) -> bool:
        async with self.starting:
            if self.process is not None and self.process.returncode is None:
                return True
            up = None
            try:
                up = await asyncio.create_subprocess_exec(
                    sys.executable, "-B", huddle_sender.__file__, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=1 << 20, env={**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
                first = json.loads(await asyncio.wait_for(up.stdout.readline(), 30))
                if first.get("t") != "ready":
                    raise RuntimeError("it said %r" % first)
            except Exception as error:
                logger.warning("The music sender did not start (%s: %s); the bot sends the music itself", type(error).__name__, error)
                if up is not None and up.returncode is None:
                    up.kill()
                return False
            self.process = up
            self.tasks = [asyncio.create_task(self._listen(up))]
            logger.info("Music sender started (pid %s)", up.pid)
            return True

    async def _listen(self, process):
        while True:
            try:
                line = await process.stdout.readline()
            except (ValueError, ConnectionError):
                break
            if not line:
                break
            try:
                message = json.loads(line)
                room = self.lines.get(message.get("room"))
                if message["t"] == "error":
                    logger.warning("Music sender: %s", message["text"])
                elif room is not None:
                    await room.hear(message)
            except Exception:
                logger.exception("Music sender: could not follow %r", line[:120])
        if self.process is process:
            self.process = None
        gone = list(self.lines.values())
        self.lines.clear()
        if gone:
            logger.warning("The music sender ended (%s); %d room(s) start again", process.returncode, len(gone))
        for line in gone:
            await line.lost()

    async def stop(self):
        process, self.process = self.process, None
        self.lines.clear()
        if process is not None and process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                process.kill()


class Line:
    """A room's way to the sender: blocks and messages out, how far it has played back in."""

    #: Seconds of music made ahead. With somebody at the booth a move has to be heard at once; on its own the DJ needs no hurry,
    #: and the ordinary player's blocks are thrown away at a seek or a pause, so there more costs nothing.
    HANDS_ON, ALONE, PLAYER = 0.12, 0.8, 1.6
    WATCHED = 4.0

    def __init__(self, sender: Sender, publisher):
        sender.numbers = (sender.numbers + 1) % 65_536
        self.sender, self.publisher, self.number = sender, publisher, sender.numbers
        self.process = sender.process
        self.gen = self.sent = self.played = 0
        self.at = time.monotonic()
        self.playing, self.volume = None, None
        self.health, self.health_at = [], time.monotonic()
        sender.lines[self.number] = self
        self.task = asyncio.create_task(self._feed())

    def _write(self, kind: bytes, body: bytes):
        process = self.process
        if process.returncode is None and not process.stdin.is_closing():
            process.stdin.write(huddle_sender.HEAD.pack(kind, self.number, len(body)) + body)

    def tell(self, message: dict):
        self._write(b"J", json.dumps(message).encode())

    def flush(self):
        self.gen += 1
        self.sent = self.played = 0
        self.at = time.monotonic()
        self.tell({"t": "flush", "gen": self.gen})

    def ahead(self) -> float:
        """Seconds of music the sender still has, going by the clock since it last said so."""
        since = min(time.monotonic() - self.at, 0.3) if self.played else 0.0
        return max(0.0, (self.sent - self.played) * huddle_sender.BLOCK - since)

    def target(self) -> float:
        source = self.publisher.source
        if source.dj is None:
            return self.PLAYER
        session = dj.sessions.get(huddle.PREFIX + self.publisher.channel_id)
        watched = getattr(session, "watched_at", 0.0) if session else 0.0
        return self.HANDS_ON if time.monotonic() - watched < self.WATCHED else self.ALONE

    def step(self) -> int:
        """Hands over what is missing, a few blocks at a time: filling up must not hold the bot up in turn."""
        source, made = self.publisher.source, 0
        playing = source.dj is not None or not source._paused
        if playing != self.playing:
            self.playing = playing
            self.tell({"t": "play", "on": playing})
        volume = 1.0 if source.dj is not None else source._volume
        if volume != self.volume:
            self.volume = volume
            self.tell({"t": "volume", "v": volume})
        target, ahead = self.target(), self.ahead()
        while ahead < target and made < 3:
            data = source.take(ahead)
            if data is None:
                break
            self._write(b"A", data)
            self.sent += 1
            made += 1
            ahead += huddle_sender.BLOCK
        return made

    async def _feed(self):
        while True:
            try:
                self.step()
            except Exception:
                logger.exception("Music for room %s could not be handed over", self.publisher.channel_id)
                await asyncio.sleep(0.5)
            await asyncio.sleep(0.01)

    async def hear(self, message: dict):
        kind = message["t"]
        if kind == "tick":
            if message["gen"] == self.gen:
                self.played, self.at = message["played"], message["at"]
        elif kind == "answer":
            await self.publisher._send_answer(message["peer"], message["type"], message["sdp"])
        elif kind == "health":
            self.health.append(message)
            if time.monotonic() - self.health_at > 300:
                self.report()

    def report(self):
        """How the sound went, in the log: nobody has to remember when it stuttered."""
        heard = [h for h in self.health if h["listeners"]]
        self.health, self.health_at = [], time.monotonic()
        if heard:
            logger.info("Sound in %s, %d min, %d listeners: %d dips (%d ms); worst line lost %.1f %% in ten seconds, %.1f %% on average, %d ms round trip",
                        self.publisher.channel_id, round(len(heard) / 6), max(h["listeners"] for h in heard), sum(h["dips"] for h in heard), sum(h["dip_ms"] for h in heard),
                        max(h["lost"] for h in heard), sum(h["lost"] for h in heard) / len(heard), max(h["trip"] for h in heard))

    async def lost(self):
        """The sender is gone: join the room anew, and every listener asks for the music again."""
        self.task.cancel()
        self.publisher.line = None
        self.publisher.source.on_flush = None
        self.publisher.answered.clear()
        if self.publisher.websocket is not None and not self.publisher.websocket.closed:
            await self.publisher.websocket.close()

    def close(self):
        self.report()
        self.task.cancel()
        self.sender.lines.pop(self.number, None)
        self.tell({"t": "close"})


class RoomPublisher:
    #: The room's line to the sender process, or None: then the bot sends the music itself.
    line = None

    def __init__(self, channel_id: str, headers: dict, sender: Sender | None = None):
        self.sender = sender
        self.answered = set()
        self.channel_id = channel_id
        self.headers = headers
        self.source = RoomAudioTrack()
        self.relay = MediaRelay()
        self.peers = {}
        self.pending_candidates = {}
        self.state_key = None
        self.active = True
        self.websocket = None
        self.mix_key = None
        self.mix_task = None
        self.last_player = None
        self.karaoke_tasks = {}          # track id -> instrumental prep task
        self.sung_for = {}               # track id -> what the room was told of it ("key", "melody")
        # The club's lights while the ordinary player plays (the booth has its own).
        self.lights = club.Feed()
        self.source.light = self.lights
        self.light_socket = None
        self.task = asyncio.create_task(self._run())
        self.light_task = asyncio.create_task(self._lights())

    async def _update_dj(self, session, player: dict):
        """The booth is on air: keep the room's own player out of the way."""
        if self.source.dj is not session.engine:
            await self.source.configure("", 0, True, 100)  # stop FFmpeg
            self.source.set_mix(None)
            self.mix_key = None
            self.source.dj = session.engine
            logger.info("DJ booth is live in Huddle room %s", self.channel_id)
        # Someone pressed play on the room player. The booth has the room, so
        # that play is for the booth: a paused set carries on. The room's own
        # player is parked again, or the hub would run through the DJ's queue.
        if player.get("track") and not player.get("paused"):
            now = time.monotonic()
            if now - getattr(self, "_dj_paused_at", 0) > 3:
                self._dj_paused_at = now
                if getattr(session, "paused", False):
                    session.resume()
                    logger.info("Play pressed in Huddle room %s: the paused DJ set carries on", self.channel_id)
                asyncio.create_task(session.pause_hub())

    async def update(self, player: dict):
        session = dj.sessions.get(huddle.PREFIX + self.channel_id)
        if session and session.live:
            await self._update_dj(session, player)
            return
        if self.source.dj is not None:
            self.source.dj = None
            self.state_key = None  # pick the room player back up from scratch
        self.last_player = player
        track = player.get("track") or {}
        track_id = track.get("id")
        if track_id != getattr(self, "_analysis_for", None):
            # The beat grid AutoMix has for the song, if any: the lights' beat.
            self._analysis_for = track_id
            keys = [key for key in _mix_keys(track) if key]
            self.source.analysis = mixer.cache.get(*keys) if keys else None
        upcoming = (player.get("queue") or [{}])[0]
        self.lights.info = {"mode": "player", "next": upcoming.get("title") or None, "mix": self.source.mix_info}
        settings = huddle.settings_for(self.channel_id)
        settings_key = tuple(sorted(settings.items()))
        self._sing_along(track, bool(settings.get("karaoke_mode") or settings.get("audio_filter") == "karaoke"))
        url = str(track.get("audioUrl") or "")
        instrumental = self._karaoke(player, settings)
        if instrumental:
            # Real stems karaoke: the song minus its vocal track, so the
            # phase-cancel filter is not needed (and would damage it).
            url, settings = instrumental, {**settings, "audio_filter": None}
        key = (
            track_id,
            bool(player.get("paused")),
            int(player.get("positionMs") or 0),
            int(player.get("updatedAt") or 0),
            settings_key,
            url,
        )
        volume = int(player.get("volume") or 100)
        if key == self.state_key:
            self.source.set_volume(volume)
            self._maybe_plan(player, settings)
            return
        # The hub catching up with a transition we already played: the new
        # song is running from the mix, so don't restart it. A state_key
        # cleared on purpose is the opposite: it asks for a restart.
        previous_id = self.state_key[0] if self.state_key else None
        if (track_id and previous_id and track_id != previous_id
                and track_id == self.source.track_id
                and not player.get("paused")):
            self.state_key = key
            self.source.set_volume(volume)
            self._maybe_plan(player, settings)
            return

        # A seek or pause keeps the rendered transition: the source only
        # plays it if the new position is still before the mix point.
        self.state_key = key
        position_ms = int(player.get("positionMs") or 0)
        if track_id and not player.get("paused"):
            position_ms += max(
                0,
                int(time.time() * 1000) - int(player.get("updatedAt") or 0),
            )
        await self.source.configure(
            url,
            position_ms / 1000,
            bool(player.get("paused")),
            volume,
            float(track.get("duration") or 0),
            settings,
            track_id,
            gain_url=str(track.get("audioUrl") or ""),
        )
        self._maybe_plan(player, settings)

    # ---------------------------------------------------------------- karaoke

    def _karaoke(self, player: dict, settings: dict):
        """The instrumental to play for the current song in karaoke mode.

        Returns None (keep the phase-cancel filter) until it is ready; the
        current and next songs are prepared in the background, and the room
        switches over at the same position when the current one is done.
        """
        if not (settings.get("karaoke_mode") or settings.get("audio_filter") == "karaoke"):
            return None
        if not stems.enabled():
            return None
        track = player.get("track") or {}
        upcoming = (player.get("queue") or [None])[0]
        for item in (track, upcoming):
            if item and item.get("audioUrl") and item.get("id") not in self.karaoke_tasks:
                self.karaoke_tasks[item["id"]] = asyncio.create_task(self._prepare_karaoke(item))
        if len(self.karaoke_tasks) > 20:
            for done in [k for k, t in self.karaoke_tasks.items() if t.done()][:10]:
                self.karaoke_tasks.pop(done, None)
        return stems.instrumental_for(_mix_keys(track)) if track.get("audioUrl") else None

    async def _prepare_karaoke(self, track: dict):
        try:
            try:
                await stems.prepare(track["audioUrl"], _mix_keys(track), track.get("title"),
                                    instrumental=True)
            except Exception:
                # The queued song's stream link may have expired (403).
                lookup = track.get("pageUrl") or track.get("query") or track.get("title")
                resolve = dj.fallback_resolver or dj.resolver
                if not (resolve and lookup):
                    raise
                resolved = await resolve(lookup)
                await stems.prepare(resolved["audio_url"], _mix_keys(track), track.get("title"),
                                    instrumental=True)
        except Exception as error:
            logger.warning("Karaoke: could not split %r: %s", track.get("title"), error)
            return
        player = self.last_player or {}
        # The stems are there now, so the melody can be read off them.
        self.sung_for.get(track.get("id"), set()).discard("melody")
        if (player.get("track") or {}).get("id") == track.get("id") and self.source.dj is None:
            self.state_key = None            # re-sync onto the instrumental
            await self.update(player)

    # ---------------------------------------------------------- singing along

    def _sing_along(self, track: dict, karaoke: bool = False):
        """Tell the room the song's key and melody, for Hoffle's singing voice,
        and whether the room is in karaoke mode (a singer may then send the
        song in time with their voice; see Hoffle's useVoice).

        The key comes from AutoMix's analysis, the melody from the vocal stem
        (melody.py), so only songs analysed or split have them. Each is sent
        once per track, as a patch to it (the hub's "resolve").
        """
        track_id = track.get("id")
        if not track_id or not track.get("audioUrl"):
            return
        told = self.sung_for.setdefault(track_id, set())
        if len(self.sung_for) > 50:
            for old in list(self.sung_for)[:25]:
                if old != track_id:
                    self.sung_for.pop(old, None)
        patch = {}
        camelot = (self.source.analysis or {}).get("camelot")
        if camelot and not track.get("key") and "key" not in told:
            told.add("key")
            patch["key"] = camelot
        mode = "karaoke:on" if karaoke else "karaoke:off"
        if bool(track.get("karaoke")) != karaoke and mode not in told:
            told.discard("karaoke:off" if karaoke else "karaoke:on")
            told.add(mode)
            patch["karaoke"] = karaoke
        if patch:
            asyncio.create_task(self._tell_track(track_id, patch))
        if not track.get("melody") and "melody" not in told:
            told.add("melody")
            asyncio.create_task(self._send_melody(track))

    async def _send_melody(self, track: dict):
        digest = stems.lookup(_mix_keys(track))
        if not digest:
            # No stems yet; karaoke mode splits the song, and _prepare_karaoke asks again.
            return
        notes = await asyncio.to_thread(melody.melody, digest)
        if notes:
            await self._tell_track(track["id"], {"melody": notes})

    async def _tell_track(self, track_id: str, patch: dict):
        player = self.last_player or {}
        if (player.get("track") or {}).get("id") != track_id:
            return                           # moved on already
        try:
            await huddle._request("POST", "/api/bot/player", {
                "channelId": self.channel_id,
                "action": {"name": "resolve", "trackId": track_id, "track": patch},
            })
        except Exception as error:
            logger.debug("Could not tell room %s about %s: %s", self.channel_id, track_id, error)

    # ---------------------------------------------------------------- mixing

    def _mix_spec(self, track: dict, settings: dict):
        """The transition out of `track`: its own, else Auto with AutoMix."""
        spec = track.get("mix")
        if spec:
            return spec
        if settings.get("automix"):
            return {"preset": "auto"}
        return None

    def _maybe_plan(self, player: dict, settings: dict):
        track = player.get("track") or {}
        queue = player.get("queue") or []
        upcoming = queue[0] if queue else None
        spec = self._mix_spec(track, settings)
        if (not spec or not upcoming
                or player.get("loop") == "track"
                or settings.get("audio_filter") in ("nightcore", "slowed")
                or not track.get("audioUrl") or not upcoming.get("audioUrl")):
            if self.mix_key is not None:
                self.mix_key = None
                self.source.set_mix(None)
            return
        key = (track.get("id"), upcoming.get("id"), json.dumps(spec, sort_keys=True))
        if key == self.mix_key or player.get("paused"):
            return
        self.mix_key = key
        self.source.set_mix(None)
        if self.mix_task and not self.mix_task.done():
            self.mix_task.cancel()
        self.mix_task = asyncio.create_task(self._prepare_mix(key, track, upcoming, spec))

    async def _prepare_mix(self, key, track: dict, upcoming: dict, spec: dict):
        out_url, in_url = track["audioUrl"], upcoming["audioUrl"]
        try:
            out_meta, in_meta = await asyncio.gather(
                mixer.analyze_async(out_url, *_mix_keys(track)),
                mixer.analyze_async(in_url, *_mix_keys(upcoming)),
            )
            plan = mixer.plan(out_meta, in_meta, spec, track.get("duration"),
                              self.source._src_pos)
            if not plan:
                return
            loop = asyncio.get_running_loop()
            # Each side at its own measured level, the same as the songs around the blend.
            out_gain, in_gain = lufs.filters_for(out_url), lufs.filters_for(in_url)
            segment = await loop.run_in_executor(
                None, lambda: mixer.render(out_url, in_url, plan,
                                           out_filters=out_gain, in_filters=in_gain))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("AutoMix: could not prepare %r -> %r: %s",
                           track.get("title"), upcoming.get("title"), error)
            return
        if self.mix_key != key or self.source._url != out_url:
            return
        channel_id, from_id = self.channel_id, track["id"]
        position_ms = int(plan["in_at"] * 1000)

        def on_start():
            asyncio.create_task(huddle._request("POST", "/api/bot/player", {
                "channelId": channel_id,
                "action": {"name": "mixAdvance", "fromTrackId": from_id,
                           "positionMs": position_ms},
            }))

        self.source.set_mix({
            "url": out_url, "out_at": plan["out_at"], "segment": segment,
            "next_url": in_url, "next_resume": plan["in_resume_at"], "next_gain": in_gain,
            "next_track_id": upcoming["id"], "on_start": on_start,
        })
        logger.info("AutoMix: %s (%s bars) %r -> %r at %.1fs",
                    plan["spec"]["preset"], plan["spec"]["bars"],
                    track.get("title"), upcoming.get("title"), plan["out_at"])

    async def stop(self):
        self.active = False
        if self.mix_task and not self.mix_task.done():
            self.mix_task.cancel()
        if self.websocket and not self.websocket.closed:
            await self.websocket.close()
        if self.light_socket and not self.light_socket.closed:
            await self.light_socket.close()
        if self.light_task is not asyncio.current_task():
            self.light_task.cancel()
            await asyncio.gather(self.light_task, return_exceptions=True)
        if self.line is not None:
            self.source.on_flush = None
            self.line.close()
            self.line = None
        for peer in list(self.peers.values()):
            await peer.close()
        self.peers.clear()
        await self.source.shutdown()
        if self.task is not asyncio.current_task():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self):
        while self.active:
            if self.line is None and self.sender is not None and self.sender.wanted() and await self.sender.ready() and self.active:
                self.line = Line(self.sender, self)
                self.source.on_flush = self.line.flush
            try:
                async with aiohttp.ClientSession(headers=self.headers) as session:
                    async with session.ws_connect(
                        _socket_url(), heartbeat=20
                    ) as websocket:
                        self.websocket = websocket
                        await websocket.send_json(
                            {"t": "voice-join", "channelId": self.channel_id}
                        )
                        # A music publisher only sends. Marking it deafened is
                        # both truthful in the UI and prevents browsers from
                        # treating it like another microphone listener.
                        await websocket.send_json(
                            {
                                "t": "voice-state",
                                "muted": False,
                                "deafened": True,
                            }
                        )
                        logger.info(
                            "Music publisher joined Huddle room %s",
                            self.channel_id,
                        )
                        async for message in websocket:
                            if message.type == aiohttp.WSMsgType.TEXT:
                                await self._message(json.loads(message.data))
                            elif message.type in (
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break
            except asyncio.CancelledError:
                break
            except Exception as error:
                if self.active:
                    logger.warning(
                        "Huddle publisher %s reconnecting: %s",
                        self.channel_id,
                        error,
                    )
            self.websocket = None
            if self.active:
                await asyncio.sleep(2)

    def _light_feed(self):
        """Where the room's light comes from: the booth while it is on air."""
        engine = self.source.dj
        if engine is not None and engine.light is not None:
            return engine.light
        return self.lights

    async def _lights(self):
        """The club's light feed (club.py) to the room's hub shard.

        A socket of its own, which the hub keeps out of the room's roster.
        Light goes out while someone has the club open; told nobody has
        (club-idle) it waits a few seconds and tries again, or sooner when
        someone opens it (club-wake). It also hears the crowd (club-crowd:
        taps of More / Chill and cheers, for Real DJ).
        """
        query = urlencode({"room": self.channel_id, "feed": "1"})
        url = f"{_socket_url()}?{query}"
        while self.active:
            try:
                async with aiohttp.ClientSession(headers=self.headers) as session:
                    async with session.ws_connect(url, heartbeat=20) as websocket:
                        self.light_socket = websocket
                        idle = {"until": 0.0}

                        async def listen():
                            async for message in websocket:
                                if message.type != aiohttp.WSMsgType.TEXT:
                                    if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                        return
                                    continue
                                try:
                                    data = json.loads(message.data)
                                    kind = data.get("t")
                                except (ValueError, AttributeError):
                                    continue
                                if kind == "club-idle":
                                    idle["until"] = time.monotonic() + 5
                                elif kind == "club-wake":
                                    idle["until"] = 0.0
                                elif kind == "club-crowd":
                                    # A tap of More / Chill or a cheer: Real DJ hears it (club.Crowd).
                                    club.crowd(self.channel_id).hear(data.get("kind"), data.get("by"), data.get("people"))

                        reader = asyncio.create_task(listen())
                        try:
                            while self.active and not websocket.closed and not reader.done():
                                await asyncio.sleep(club.SEND_EVERY)
                                feed = self._light_feed()
                                feed.wanted = time.monotonic() >= idle["until"]
                                messages = feed.take()
                                if not messages or not feed.wanted:
                                    continue
                                for message in messages:
                                    await websocket.send_str(club.wire(message))
                        finally:
                            reader.cancel()
            except asyncio.CancelledError:
                break
            except Exception as error:
                if self.active:
                    logger.debug("Club lights for %s reconnecting: %s", self.channel_id, error)
            self.light_socket = None
            if self.active:
                await asyncio.sleep(3)

    async def _message(self, payload: dict):
        if payload.get("t") != "signal":
            return
        remote_id = payload.get("from")
        data = payload.get("data") or {}
        kind = data.get("kind")
        if not remote_id:
            return
        if kind == "offer" and data.get("description"):
            await self._answer(remote_id, data["description"])
        elif kind == "candidate" and data.get("candidate"):
            await self._candidate(remote_id, data["candidate"])

    async def _answer(self, remote_id: str, description: dict):
        if self.line is not None:
            if len(self.answered) > 500:
                self.answered.clear()
            self.answered.add(remote_id)
            self.line.tell({"t": "answer", "peer": remote_id, "sdp": description["sdp"], "type": description["type"],
                            "candidates": self.pending_candidates.pop(remote_id, [])})
            return
        peer = self.peers.get(remote_id)
        if peer is None or peer.connectionState in ("closed", "failed"):
            peer = RTCPeerConnection()
            self.peers[remote_id] = peer

            @peer.on("connectionstatechange")
            async def connectionstatechange():
                if peer.connectionState in ("failed", "closed"):
                    await peer.close()
                    if self.peers.get(remote_id) is peer:
                        self.peers.pop(remote_id, None)

        await huddle_rtc.answer(peer, {**description, "candidates": self.pending_candidates.pop(remote_id, [])}, lambda: self.relay.subscribe(self.source))
        await self._send_answer(remote_id, peer.localDescription.type, peer.localDescription.sdp)

    async def _send_answer(self, remote_id: str, kind: str, sdp: str):
        if self.websocket is None:
            return
        await self.websocket.send_json(
            {
                "t": "signal",
                "to": remote_id,
                "data": {
                    "kind": "answer",
                    "description": {
                        "type": kind,
                        "sdp": sdp,
                    },
                },
            }
        )

    async def _candidate(self, remote_id: str, raw: dict):
        if not raw.get("candidate"):
            return
        if self.line is not None:
            if remote_id in self.answered:
                self.line.tell({"t": "candidate", "peer": remote_id, "candidate": raw})
            else:
                self.pending_candidates.setdefault(remote_id, []).append(raw)
            return
        peer = self.peers.get(remote_id)
        if peer and peer.remoteDescription:
            await huddle_rtc.add_candidate(peer, raw)
        else:
            self.pending_candidates.setdefault(remote_id, []).append(raw)


def keep_audio_loop_responsive():
    """Settings that stop the rest of the bot from starving the audio sender.

    - Thread switch interval 5 ms -> 0.5 ms: with two busy Python threads
      (DJ, stems, analysis) driving the real sender for 15 s, the default lost
      72% of the audio in holes up to ~900 ms; 1 ms still lost 5-9% (holes up
      to ~100 ms); 0.5 ms lost 0-0.6%.
    - gc.freeze(): everything loaded by now (modules, caches, the library
      index) leaves the collector's scans, so a full collection no longer
      walks it and freezes the loop for hundreds of milliseconds. Frozen
      objects are still freed normally when nothing refers to them.
    """
    sys.setswitchinterval(0.0005)
    gc.collect()
    gc.freeze()
    logger.info("Audio loop: 0.5 ms thread switching, %d startup objects frozen out of GC", gc.get_freeze_count())


#: Autoplay picks a song in the last 75 s of the one playing. Each try costs a
#: YouTube lookup, so a room gets this many per song, this far apart, and then
#: waits for the next song.
AUTOPLAY_TRIES = 3
AUTOPLAY_WAITS = (15, 30)
#: Picks a room could not play, so the next try asks for something else.
AUTOPLAY_SKIP_KEEP = 50

#: Forget which file each track uses past this many, so it cannot grow forever.
TRACK_FILES_KEEP = 5000


def hoffle_query(song) -> str:
    """What to ask Hoffle for: it streams through yt-dlp, which cannot open a
    file on this disk, so a library song goes by its YouTube id, or else its name."""
    if song.source_type != "local":
        return song.url
    video_id = huddle.library_video_id(song.url)
    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"
    return f"{song.artist or ''} {song.title}".strip()


class HuddleVoiceManager:
    def __init__(self, cog=None, song_class=None, download_of=None):
        self.headers = {
            "Authorization": f"Bearer {config.HUDDLE_BOT_TOKEN}",
            "Accept": "application/json",
        }
        self.publishers = {}
        self.sender = Sender()
        self.cog = cog
        self.song_class = song_class
        #: link -> the file we already have for it, or None
        self.download_of = download_of
        #: track id -> the file it plays from, or None. Decided once per track,
        #: so a download finishing halfway through a song cannot restart it.
        self.track_files = {}
        self.autoplay_tasks = {}
        #: channel id -> {"track", "tries", "at"}: the song a room is failing to follow
        self.autoplay_retries = {}
        #: channel id -> the Songs it could not play
        self.autoplay_skipped = {}
        self.resolve_tasks = {}
        self.recorded_tracks = {}
        #: channel id -> the room's raw hub player, refreshed every poll
        self.players = {}
        self.task = None

    async def start(self):
        # Logs where the loop was stuck whenever a stall makes audio drop out.
        if getattr(self, "watchdog", None) is None:
            self.watchdog = LoopWatchdog.maybe_start()
            keep_audio_loop_responsive()
        global MANAGER
        if not config.HUDDLE_BASE_URL or not config.HUDDLE_BOT_TOKEN:
            logger.info("Huddle WebRTC publisher disabled (not configured)")
            return
        MANAGER = self
        self.task = asyncio.create_task(self._run())
        logger.info("Huddle WebRTC publisher started")

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        for publisher in list(self.publishers.values()):
            await publisher.stop()
        self.publishers.clear()
        await self.sender.stop()
        for task in self.autoplay_tasks.values():
            task.cancel()
        self.autoplay_tasks.clear()
        self.autoplay_retries.clear()

    async def _run(self):
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(
            headers=self.headers, timeout=timeout
        ) as session:
            while True:
                try:
                    async with session.get(_api_url("api/bot/servers")) as response:
                        data = await response.json(content_type=None)
                        if response.status >= 400:
                            raise RuntimeError(
                                data.get("error") or f"Huddle returned {response.status}"
                            )
                    await self._sync(data)
                    delay = self._poll_delay(data)
                except asyncio.CancelledError:
                    break
                except Exception as error:
                    logger.warning("Huddle voice state poll failed: %s", error)
                    delay = 1
                await asyncio.sleep(delay)

    #: Seconds between polls while someone is in voice or something plays.
    POLL_ACTIVE = 1
    #: Seconds between polls while every voice room is empty and silent.
    POLL_IDLE = 5

    def _poll_delay(self, data: dict) -> float:
        """Poll every second only while music could start or is playing.

        Music only plays in a voice room someone is in, and /play needs its
        caller in voice, so while every room is empty nothing can start; the
        once-a-second poll was ~10,000 requests every three hours to Huddle
        regardless.
        """
        if self.publishers:
            return self.POLL_ACTIVE
        for server in data.get("servers") or []:
            for room in server.get("voiceChannels") or []:
                if (room.get("player") or {}).get("track"):
                    return self.POLL_ACTIVE
                if any(not member.get("bot") for member in room.get("members") or []):
                    return self.POLL_ACTIVE
        return self.POLL_IDLE

    #: How many queued placeholders to have resolved ahead of time.
    RESOLVE_AHEAD = 2
    #: A placeholder that could not be found is not looked up again for this long.
    RESOLVE_RETRY_SECONDS = 600

    def _resolve_upcoming(self, channel_id: str, player: dict):
        """Look up playlist placeholders just before they are needed."""
        upcoming = [player.get("track")] + list(player.get("queue") or [])[: self.RESOLVE_AHEAD]
        for index, track in enumerate(upcoming):
            if not track or track.get("audioUrl") or not track.get("query"):
                continue
            track_id = track.get("id")
            task = self.resolve_tasks.get(track_id)
            if task and not task.done():
                continue
            failures = self.__dict__.setdefault("resolve_failed", {})
            if (index > 0 and time.monotonic() - failures.get(track_id, -1e9)
                    < self.RESOLVE_RETRY_SECONDS):
                continue
            self.resolve_tasks[track_id] = asyncio.create_task(
                self._resolve_track(channel_id, track, current=index == 0)
            )
        for track_id, task in list(self.resolve_tasks.items()):
            if task.done():
                self.resolve_tasks.pop(track_id, None)

    async def _resolve_track(self, channel_id: str, track: dict, current: bool):
        try:
            await huddle.resolve(channel_id, track["id"])
        except Exception as error:
            logger.warning("Could not resolve %r: %s", track.get("title"), error)
            failures = self.__dict__.setdefault("resolve_failed", {})
            failures[track.get("id")] = time.monotonic()
            if len(failures) > 200:
                for key in sorted(failures, key=failures.get)[:100]:
                    failures.pop(key, None)
            if current:
                # Don't sit silently on a song that cannot be found.
                try:
                    await huddle._request("POST", "/api/bot/player", {
                        "channelId": channel_id,
                        "action": {"name": "skip"},
                    })
                except Exception:
                    pass

    async def _sync(self, data: dict):
        active = {}
        players = {}
        for server in data.get("servers") or []:
            for room in server.get("voiceChannels") or []:
                player = room.get("player") or {}
                await self._use_downloads(player)
                players[room["id"]] = player
                if player.get("track"):
                    self._resolve_upcoming(room["id"], player)
                    active[room["id"]] = player
                    await self._observe_room(room["id"], player)
        self.players = players
        # A room with the DJ booth on stays published even with no track.
        for key, session in list(dj.sessions.items()):
            channel_id = huddle.channel_id_from(key)
            if channel_id and session.live:
                if channel_id not in players:
                    await session.stop()  # the room was deleted
                    continue
                active.setdefault(channel_id, players[channel_id])

        for channel_id in set(self.publishers) - set(active):
            publisher = self.publishers.pop(channel_id)
            await publisher.stop()
            logger.info("Music publisher left Huddle room %s", channel_id)

        for channel_id, player in active.items():
            publisher = self.publishers.get(channel_id)
            if publisher is None:
                publisher = RoomPublisher(channel_id, self.headers, self.sender)
                self.publishers[channel_id] = publisher
            await publisher.update(player)

    async def _use_downloads(self, player: dict):
        """Point a room's songs at the files we already have, so they play from disk.

        Done here, as the room's state arrives, so everything after it (the player,
        AutoMix, karaoke, the DJ booth) sees one source for a song. A placeholder is
        left alone: Hoffle has to resolve it first, and that finds the download too.
        """
        tracks = [track for track in [player.get("track"), *(player.get("queue") or [])] if track]
        unseen = [track for track in tracks if track.get("audioUrl") and track.get("id") not in self.track_files]
        if unseen:
            if len(self.track_files) > TRACK_FILES_KEEP:
                self.track_files.clear()
            self.track_files.update(await asyncio.to_thread(self._find_downloads, unseen))
        for track in tracks:
            audio = str(track.get("audioUrl") or "")
            path = self.track_files.get(track.get("id"))
            if audio and path:
                track["hubAudioUrl"] = audio
                track["audioUrl"] = path
            elif audio.startswith(huddle.LIBRARY_AUDIO):
                track["audioUrl"] = ""  # the file has gone: _resolve_upcoming asks Hoffle again

    def _find_downloads(self, tracks: list) -> dict:
        found = {}
        for track in tracks:
            try:
                found[track.get("id")] = self.download_of(track.get("pageUrl")) if self.download_of else None
            except Exception as error:
                logger.warning("Could not look for a download of %r: %s", track.get("title"), error)
                found[track.get("id")] = None
        return found

    async def _observe_room(self, channel_id: str, player: dict):
        track = player.get("track") or {}
        track_id = track.get("id")
        if track_id and self.recorded_tracks.get(channel_id) != track_id:
            self.recorded_tracks[channel_id] = track_id
            huddle.record_play(channel_id, track)

        settings = huddle.settings_for(channel_id)
        radio = settings.get("radio")
        if not (settings.get("autoplay") or radio) or player.get("queue"):
            return
        session = dj.sessions.get(huddle.PREFIX + channel_id) if radio else None
        if session and session.live:
            return  # the booth picks its own songs (its own mood stations)
        duration = float(track.get("duration") or 0)
        if not duration:
            return
        position = float(player.get("positionMs") or 0) / 1000
        if not player.get("paused"):
            position += max(
                0,
                time.time() - float(player.get("updatedAt") or 0) / 1000,
            )
        if duration - position > 75:
            return
        existing = self.autoplay_tasks.get(channel_id)
        if existing and not existing.done():
            return
        retry = self.autoplay_retries.get(channel_id)
        if retry and retry["track"] == track_id and (
            retry["tries"] >= AUTOPLAY_TRIES or time.monotonic() < retry["at"]
        ):
            return
        self.autoplay_tasks[channel_id] = asyncio.create_task(
            self._fill_queue(channel_id, player, track, bool(radio))
        )

    async def _fill_queue(self, channel_id: str, player: dict, track: dict, radio: bool):
        """One try at the next song. A failed one is counted against the song playing."""
        if radio:
            queued = await self._queue_radio(channel_id, player)
        else:
            queued = await self._queue_autoplay(channel_id, track)
        if queued:
            self.autoplay_retries.pop(channel_id, None)
            return
        track_id = track.get("id")
        retry = self.autoplay_retries.get(channel_id)
        tries = retry["tries"] + 1 if retry and retry["track"] == track_id else 1
        wait = AUTOPLAY_WAITS[min(tries, len(AUTOPLAY_WAITS)) - 1]
        self.autoplay_retries[channel_id] = {"track": track_id, "tries": tries, "at": time.monotonic() + wait}

    async def _queue_radio(self, channel_id: str, player: dict) -> bool:
        """The room's mood radio (huddle.radio_next) wins over Smart Autoplay: one more song from its station."""
        try:
            return bool(await huddle.radio_next(huddle.PREFIX + channel_id, player))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("Huddle radio failed for %s: %s", channel_id, error)
            return False

    async def _queue_autoplay(self, channel_id: str, track: dict) -> bool:
        if not self.cog or not self.song_class:
            return False
        try:
            guild = SimpleNamespace(
                id=huddle.PREFIX + channel_id,
                name=f"Huddle · {channel_id}",
                voice_client=None,
                me=SimpleNamespace(
                    id=0,
                    bot=True,
                    display_name="Huddle Autoplay",
                ),
            )
            player = self.cog.get_player(guild)
            requester = guild.me
            song = self.song_class(
                title=track.get("title") or "Unknown",
                url=track.get("pageUrl") or track.get("audioUrl"),
                duration=huddle._format_duration(track.get("duration")) or "Unknown",
                requester=requester,
                source_type="youtube",
                thumbnail=track.get("thumbnail"),
                artist=track.get("artist"),
            )
            if not player.current or player.current.url != song.url:
                if player.current:
                    player.history.appendleft(player.current)
                player.current = song
            settings = huddle.settings_for(channel_id)
            player.autoplay = True
            player.artist_diversity = bool(settings.get("artist_diversity"))
            player.vibe_match = bool(settings.get("vibe_match"))
            skipped = self.autoplay_skipped.setdefault(channel_id, deque(maxlen=AUTOPLAY_SKIP_KEEP))
            recommendation = await self.cog.pick_autoplay_recommendation(player, skip=skipped)
            if not recommendation:
                return False
            try:
                await huddle.play(
                    huddle.PREFIX + channel_id,
                    hoffle_query(recommendation),
                    requested_by="Smart Autoplay",
                )
            except Exception:
                skipped.append(recommendation)
                raise
            logger.info(
                "Queued Huddle autoplay for %s: %s",
                channel_id,
                recommendation.title,
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("Huddle autoplay failed for %s: %s", channel_id, error)
            return False
