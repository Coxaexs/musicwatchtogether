"""What Hoffle's WebRTC needs changed in aiortc and aioice, and how a listener is answered. Used by the bot (huddle_voice.py) and by
the process that sends its music (huddle_sender.py)."""
import logging
import os
import socket

import aioice.ice
import aiortc.codecs
from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.codecs import OpusEncoder as DefaultOpusEncoder
from aiortc.exceptions import InvalidStateError
from aiortc.sdp import candidate_from_sdp

logger = logging.getLogger("MusicBot.HuddleVoice")
OPUS_BITRATE = 256_000


class MusicOpusEncoder(DefaultOpusEncoder):
    """Use Discord-like music bandwidth instead of aiortc's 96 kbps default."""

    def __init__(self):
        super().__init__()
        self.codec.bit_rate = OPUS_BITRATE
        # aiortc defaults to Opus' speech-tuned VOIP mode. That aggressively
        # models voices and can add a faint watery/noisy texture to music.
        self.codec.options = {
            "application": "audio",
            "vbr": "on",
            "compression_level": "10",
        }


# aiortc resolves this module global when an RTP sender starts.
aiortc.codecs.OpusEncoder = MusicOpusEncoder
aiortc.codecs.CODECS["audio"][0].parameters.update(
    {
        "stereo": 1,
        "sprop-stereo": 1,
        "useinbandfec": 1,
        "maxaveragebitrate": OPUS_BITRATE,
    }
)


def _main_address() -> str | None:
    """The address this machine reaches the internet from (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("1.1.1.1", 9))
            return probe.getsockname()[0]
    except OSError:
        return None


_all_host_addresses = aioice.ice.get_host_addresses


def _host_addresses(use_ipv4: bool, use_ipv6: bool) -> list[str]:
    """Offer callers only the address they can reach this bot on.

    aioice offers every interface by default: Docker bridges, Tailscale and
    WireGuard included. That tells everyone in a call how this server's network
    is laid out, and their relay then tries (and refuses) each of them.
    HUDDLE_BOT_ICE_ADDRESS picks the address; otherwise the default route's.
    """
    addresses = _all_host_addresses(use_ipv4, use_ipv6)
    main = os.environ.get("HUDDLE_BOT_ICE_ADDRESS") or _main_address()
    return [main] if main in addresses else addresses


# aioice resolves this module global each time it gathers candidates.
aioice.ice.get_host_addresses = _host_addresses


_send_stun = aioice.ice.StunProtocol.send_stun


def _send_stun_while_open(self, message, addr):
    """Drop STUN sends on a socket that has already closed.

    When a listener leaves mid-handshake, aioice closes the socket but a check's
    retry timer still fires and sends on it. That raised inside a timer callback
    nobody could catch ("Exception in callback Transaction.__retry()", 39 times
    in Nov 2026). Dropped, the check simply times out as it would have anyway.
    """
    transport = getattr(self, "transport", None)
    if transport is None or transport.is_closing():
        return
    _send_stun(self, message, addr)


aioice.ice.StunProtocol.send_stun = _send_stun_while_open


_pc_connect = RTCPeerConnection._RTCPeerConnection__connect


async def _pc_connect_or_give_up(self):
    """aiortc starts this as a task nobody awaits. When ICE fails or the call is
    closed before it finishes, it raised "RTCIceTransport is closed" into the void
    ("Task exception was never retrieved"). The failed or closed state already
    tells the room to reconnect, so this is only noted."""
    try:
        await _pc_connect(self)
    except InvalidStateError as error:
        if self.connectionState not in ("failed", "closed") and "is closed" not in str(error):
            raise
        logger.debug("WebRTC connect stopped: the call had failed or closed (%s)", error)


RTCPeerConnection._RTCPeerConnection__connect = _pc_connect_or_give_up


def parsed_candidate(raw: dict):
    """A browser's ICE candidate as aiortc wants it, or None for the empty one that ends the list."""
    text = raw.get("candidate") or ""
    if not text:
        return None
    candidate = candidate_from_sdp(text.removeprefix("candidate:"))
    candidate.sdpMid = raw.get("sdpMid")
    candidate.sdpMLineIndex = raw.get("sdpMLineIndex")
    return candidate


async def add_candidate(peer, raw: dict):
    candidate = parsed_candidate(raw)
    if candidate is not None:
        await peer.addIceCandidate(candidate)


async def answer(peer, offer: dict, music):
    """Answer a listener's offer ({"sdp", "type", "candidates"}) with the track that music() gives; the local description."""
    await peer.setRemoteDescription(RTCSessionDescription(sdp=offer["sdp"], type=offer["type"]))
    # Reuse the offer's first audio m-line for the music stream and reject
    # every incoming media section. The bot is permanently deafened but
    # never muted: it sends music and receives no microphones/screens.
    music_attached = False
    for transceiver in peer.getTransceivers():
        if transceiver.kind == "audio" and not music_attached:
            transceiver.direction = "sendonly"
            if transceiver.sender.track is None:
                transceiver.sender.replaceTrack(music())
            music_attached = True
        else:
            transceiver.direction = "inactive"
            if transceiver.sender.track is not None:
                transceiver.sender.replaceTrack(None)
    if not music_attached:
        peer.addTransceiver(music(), direction="sendonly")
    for raw in offer.get("candidates") or ():
        await add_candidate(peer, raw)
    await peer.setLocalDescription(await peer.createAnswer())
    return peer.localDescription
