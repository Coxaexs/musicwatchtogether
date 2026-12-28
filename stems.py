"""Stem separation for the DJ booth (drums / bass / vocals / other).

The separation itself runs in stems_worker.py, a long-lived subprocess in its
own venv with torch and Demucs, so the bot never loads torch. This module is
the bot-side client: it hashes a decoded track, serves the result from the
disk cache when it has one, and otherwise queues the track for the worker.

Results are int16 arrays of shape (3, n, 2): drums, bass, vocals at 48 kHz,
aligned with the deck's audio. "Other" is derived by the engine as the mix
minus every stored stem.

Guitar and piano: songs upgraded on Oracle (huddle-ops stems-sync) also have
"<hash>.gp.npy", int16 (2, n, 2) from htdemucs_6s, aligned the same way.

Storage: either raw arrays (<hash>.npy, <hash>.gp.npy; what the separator
writes) or lossless FLAC (<hash>.stems.flac with 6 channels = drums, bass,
vocals L/R; <hash>.gp.flac with 4). FLAC is about a third of the size, which
is what lets the whole library have stems (huddle-ops stems-sync converts
the cache and installs Oracle's splits that way). Readers take either.
Songs without it simply have no separate guitar / piano: those stay in
"other". See extras() and StemGains.

Set DJ_STEMS=0 to turn it off. Without the worker venv it is off too, and the
booth simply works without stems.

Set DJ_STEMS_LOCAL=0 to never split on this machine: songs that already have
stems (from Oracle via huddle-ops stems-sync, or the cache) keep working, and
songs without them play without stems until Oracle has split them. Home's disk
and CPU cannot take Demucs next to the live chat server (2026-11-17 outage).

Beyond the DJ booth, the cache also serves:
  * karaoke: instrumental() writes "<hash>.inst.flac" (the mix minus vocals),
    which the players stream instead of the phase-cancel filter;
  * an index (index.json) from track keys (mixer.track_key of the page URL /
    query) to content hashes, so a song can be found before it is decoded;
  * pins: songs the cache never evicts (the room's most played songs and
    songs in playlists someone prepared). Only unpinned songs count against
    DJ_STEMS_CACHE_GB.
"""

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import threading
import time

import numpy as np

logger = logging.getLogger("MusicBot.Stems")

HERE = os.path.dirname(os.path.abspath(__file__))
NAMES = ("drums", "bass", "vocals")          # stored, in this order
CONTROLS = ("drums", "bass", "vocals", "other")
EXTRA_NAMES = ("guitar", "piano")             # only some songs have these (extras())
ALL_CONTROLS = CONTROLS + EXTRA_NAMES


class StemGains(dict):
    """A deck's stem gains, every control at 1.0 to start.

    "other" means everything but drums, bass and vocals, so setting it also
    sets guitar and piano unless the same call sets them too. Every move
    written before guitar and piano existed (other=0 to take the music out)
    keeps doing what it says. set_one() changes a single control (the booth's
    buttons: muting "other" leaves the guitar playing).
    """

    def __init__(self, values=None):
        super().__init__({name: 1.0 for name in ALL_CONTROLS})
        if values:
            self.update(values)

    def update(self, *args, **kwargs):
        new = dict(*args, **kwargs)
        if "other" in new:
            for name in EXTRA_NAMES:
                new.setdefault(name, new["other"])
        dict.update(self, new)

    def __setitem__(self, key, value):
        self.update({key: value})

    def set_one(self, key, value):
        dict.__setitem__(self, key, value)
PYTHON = os.environ.get("DJ_STEMS_PYTHON") or os.path.join(HERE, "stems-env", "bin", "python")
WORKER = os.path.join(HERE, "stems_worker.py")
DATA_DIR = os.getenv("DATA_DIR") or HERE
CACHE_DIR = os.environ.get("DJ_STEMS_CACHE") or os.path.join(DATA_DIR, "stems_cache")
CACHE_BYTES = int(float(os.environ.get("DJ_STEMS_CACHE_GB") or 15) * 1024 ** 3)
IDLE_SECONDS = 15 * 60                       # free the GPU after this long unused
JOB_TIMEOUT = 15 * 60


_enabled_cache = (0.0, False, None)          # (checked at, answer, for which PYTHON)


def local_enabled():
    """Whether this machine may run the Demucs worker itself (DJ_STEMS_LOCAL)."""
    return os.environ.get("DJ_STEMS_LOCAL", "1") != "0"


def enabled():
    """Whether stem separation is on. Asked many times a second (booth state, every
    deck load), and the venv lives on a hard disk that can take seconds to answer,
    so the file check is cached for 30 s."""
    global _enabled_cache
    import config
    if not getattr(config, "STEMS_ENABLED", True) or os.environ.get("DJ_STEMS", "1") == "0":
        return False
    at, ok, python = _enabled_cache
    if time.monotonic() - at > 30 or python != PYTHON:
        ok = os.path.exists(PYTHON)
        _enabled_cache = (time.monotonic(), ok, PYTHON)
    return ok


_gpu_checked = (0.0, False)
GPU_PROC_DIR = "/proc/driver/nvidia/gpus"      # one entry per GPU the loaded NVIDIA driver has bound


def gpu_present():
    """Whether the NVIDIA driver has a GPU at all, read from /proc: no process, no waiting.

    Without a card (or with the driver not loaded) every nvidia-smi call hangs for about a second while it tries to
    load the kernel module, and these checks run on the bot's audio loop. DJ_STEMS_GPU_CHECK=0 skips this shortcut.
    """
    if os.environ.get("DJ_STEMS_GPU_CHECK", "1") == "0":
        return True
    try:
        return bool(os.listdir(GPU_PROC_DIR))
    except OSError:
        return False


def gpu_ok():
    """Whether the GPU answers (checked at most once a minute). Without it a
    song takes minutes on the CPU, so only on-demand work should run."""
    global _gpu_checked
    at, ok = _gpu_checked
    if time.monotonic() - at > 60:
        if not gpu_present():
            _gpu_checked = (time.monotonic(), False)
            return False
        try:
            out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=10)
            ok = out.returncode == 0 and "GPU" in out.stdout
        except Exception:
            ok = False
        _gpu_checked = (time.monotonic(), ok)
    return ok


_temp_checked = (0.0, None)
GPU_HOT = 78


def gpu_temperature():
    """GPU temperature in °C (checked at most every 30 s), or None."""
    global _temp_checked
    at, temp = _temp_checked
    if time.monotonic() - at > 30:
        if not gpu_present():
            _temp_checked = (time.monotonic(), None)
            return None
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=10).stdout
            temp = int(out.split()[0])
        except Exception:
            temp = None
        _temp_checked = (time.monotonic(), temp)
    return temp


#: () -> bool, set by dj.py: True while a DJ set is on air. Background work
#: (playlist prep, top songs) waits then, so the live mix keeps the CPU.
pause_background = lambda: False  # noqa: E731


def background_should_wait():
    if pause_background():
        return True
    temp = gpu_temperature()
    return temp is not None and temp >= GPU_HOT


def track_hash(audio):
    return hashlib.blake2b(np.ascontiguousarray(audio).data, digest_size=16).hexdigest()


def stems_path(digest):
    return os.path.join(CACHE_DIR, digest + ".npy")


def extra_path(digest):
    return os.path.join(CACHE_DIR, digest + ".gp.npy")


def stems_flac_path(digest):
    return os.path.join(CACHE_DIR, digest + ".stems.flac")


def extra_flac_path(digest):
    return os.path.join(CACHE_DIR, digest + ".gp.flac")


def source_path(digest):
    """A text file naming the downloaded song the stems were made from (library songs)."""
    return os.path.join(CACHE_DIR, digest + ".src")


def song_files(digest):
    """Every file the cache can hold for a song."""
    return [stems_path(digest), stems_flac_path(digest), instrumental_path(digest),
            extra_path(digest), extra_flac_path(digest), source_path(digest)]


def _source_audio(digest):
    """The song's audio from its downloaded file, if a .src names one that still decodes
    to exactly these samples (a re-download or a different ffmpeg would not)."""
    try:
        with open(source_path(digest), encoding="utf-8") as f:
            path = f.read().strip()
    except OSError:
        return None
    if not path or not os.path.exists(path):
        return None
    audio = decode(path)
    return audio if track_hash(audio) == digest else None


def has_stems(digest):
    return bool(digest) and (os.path.exists(stems_path(digest)) or os.path.exists(stems_flac_path(digest)))


def _stem_file(digest):
    """The file holding a song's main stems (raw first), or None."""
    for path in (stems_path(digest), stems_flac_path(digest)):
        if os.path.exists(path):
            return path
    return None


def read_flac_stems(path, parts):
    """A FLAC of `parts` stereo stems -> int16 (parts, n, 2)."""
    result = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-f", "s16le",
                             "-ac", str(parts * 2), "-ar", str(SR), "pipe:1"], capture_output=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace").strip()[-200:] or "could not read " + path)
    data = np.frombuffer(result.stdout, dtype="<i2")
    data = data[: len(data) // (parts * 2) * parts * 2]
    return np.ascontiguousarray(data.reshape(-1, parts, 2).transpose(1, 0, 2))


def load_stems(digest):
    """A song's (3, n, 2) stems from whichever file it has; marks the song used (LRU)."""
    path = _stem_file(digest)
    if path is None:
        raise FileNotFoundError(digest)
    data = np.load(path) if path.endswith(".npy") else read_flac_stems(path, len(NAMES))
    try:
        os.utime(path)                       # LRU: recently used survives pruning
    except OSError:
        pass
    return data


def stem_frames(digest):
    """Length (frames) of a song's stems, without reading them all."""
    path = _stem_file(digest)
    if path is None:
        raise FileNotFoundError(digest)
    if path.endswith(".npy"):
        return np.load(path, mmap_mode="r").shape[1]
    # The DJ asks this on the event loop that sends room audio: ffprobe only once per file.
    return _frames_of(digest, path, os.path.getsize(path))


def _probe_frames(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=duration_ts", "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
    return int(out.stdout.strip())


def extras(keys=None, audio=None, frames=None):
    """Guitar and piano for a song, int16 (2, n, 2), or None when it has none.

    Found by the song's track keys (a song rebuilt from the cache) or by
    hashing its decoded audio; `frames` (default: len(audio)) must match.
    """
    digest = lookup(keys) if keys else None
    if digest is None and audio is not None:
        digest = track_hash(audio)
    if not digest:
        return None
    path = next((p for p in (extra_path(digest), extra_flac_path(digest)) if os.path.exists(p)), None)
    if not path:
        return None
    try:
        data = np.load(path) if path.endswith(".npy") else read_flac_stems(path, len(EXTRA_NAMES))
    except (OSError, ValueError, RuntimeError) as error:
        logger.warning("Could not read guitar/piano for %s: %s", digest, error)
        return None
    want = frames if frames is not None else (len(audio) if audio is not None else data.shape[1])
    if data.shape[0] != len(EXTRA_NAMES) or data.shape[2:] != (2,) or data.shape[1] != want:
        logger.warning("Guitar/piano for %s has shape %s, expected %d frames", digest, data.shape, want)
        return None
    return data


def instrumental_path(digest):
    return os.path.join(CACHE_DIR, digest + ".inst.flac")


def _load(path):
    """Stems from a raw .npy path (what the separator just wrote)."""
    stems = np.load(path)
    os.utime(path)                           # LRU: recently used survives pruning
    return stems


# --------------------------------------------------------------------------
# Index (track key -> hash) and pins
# --------------------------------------------------------------------------

_index_lock = threading.Lock()


def _index_file():
    return os.path.join(CACHE_DIR, "index.json")


def load_index():
    try:
        with open(_index_file(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.setdefault("tracks", {})            # track key -> {"hash", "title"}
    data.setdefault("pins", {})              # hash -> [reason, ...]
    return data


_index_memo = (None, None, None, 0.0)    # (index path, file stamp, parsed index, when the stamp was checked)


def index_for_reading():
    """The stems index for lookups, parsed again only when the file changed (checked every 2 s).

    The DJ looks songs up while it picks the next one, on the event loop that sends room audio,
    and parsing the whole index (430 KB) each time stalled it. Callers must not change what they
    get back; writers use load_index() under _index_lock.
    """
    global _index_memo
    path = _index_file()
    memo_path, stamp, data, checked = _index_memo
    if memo_path != path:
        data = None
    now = time.monotonic()
    if data is not None and now - checked < 2:
        return data
    try:
        st = os.stat(path)
        current = (st.st_mtime_ns, st.st_size)
    except OSError:
        current = None
    if data is None or current is None or current != stamp:
        data = load_index()
    _index_memo = (path, current, data, now)
    return data


def _save_index(data):
    global _index_memo
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = _index_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _index_file())
    _index_memo = (None, None, None, 0.0)


def remember(keys, digest, title=None):
    """Record that these track keys decode to the audio with this hash."""
    keys = [k for k in keys or () if k]
    if not keys:
        return
    with _index_lock:
        data = load_index()
        for key in keys:
            data["tracks"][key] = {"hash": digest, "title": title}
        _save_index(data)


def lookup(keys):
    """Hash of a song whose stems are on disk, from any of its track keys."""
    tracks = index_for_reading()["tracks"]
    for key in keys or ():
        entry = tracks.get(key) if key else None
        if entry and has_stems(entry["hash"]):
            return entry["hash"]
    return None


def instrumental_for(keys):
    """Path of a ready karaoke instrumental for this song, or None."""
    digest = lookup(keys)
    path = digest and instrumental_path(digest)
    return path if path and os.path.exists(path) else None


def set_pins(reason, digests):
    """Make `reason` pin exactly these hashes (and nothing else)."""
    digests = set(digests)
    with _index_lock:
        data = load_index()
        pins = data["pins"]
        for digest in list(pins):
            if reason in pins[digest] and digest not in digests:
                pins[digest].remove(reason)
                if not pins[digest]:
                    del pins[digest]
        for digest in digests:
            if reason not in pins.setdefault(digest, []):
                pins[digest].append(reason)
        _save_index(data)


def pin(digest, reason):
    with _index_lock:
        data = load_index()
        if reason not in data["pins"].setdefault(digest, []):
            data["pins"][digest].append(reason)
            _save_index(data)


def pinned():
    return set(index_for_reading()["pins"])


_library_cache = (None, [])

#: Each stems file's length in frames, by path and size, kept on disk: ffprobing every FLAC took about a minute for
#: 800 songs, and library() reads them all again whenever the cache changes. The files are write-once, so the size
#: tells a rebuilt one apart. (Beside CACHE_DIR, not in it: writing there would change library()'s stamp.)
def _frames_file():
    return CACHE_DIR.rstrip("/\\") + "_frames.json"

_frames_memo = None
_frames_dirty = False
_frames_lock = threading.Lock()


def _frames_of(digest, path, size):
    """stem_frames(digest), from the memo when it measured this same file."""
    global _frames_memo, _frames_dirty
    with _frames_lock:
        if _frames_memo is None:
            try:
                with open(_frames_file(), encoding="utf-8") as f:
                    _frames_memo = json.load(f)
            except (OSError, ValueError):
                _frames_memo = {}
        known = _frames_memo.get(path)
    if known and known[0] == size:
        return known[1]
    frames = _probe_frames(path) if not path.endswith(".npy") else stem_frames(digest)
    with _frames_lock:
        _frames_memo[path] = [size, frames]
        _frames_dirty = True
    return frames


def _save_frames():
    global _frames_dirty
    with _frames_lock:
        if not _frames_dirty:
            return
        _frames_dirty = False
        data = json.dumps(_frames_memo)
    tmp = _frames_file() + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, _frames_file())
    except OSError:
        logger.debug("Could not save the stems frame memo", exc_info=True)


def library():
    """Every song with stems on disk, most recently used first.

    One entry per separated song: {"hash", "title", "youtube" (video id or
    None), "keys", "seconds", "karaoke" (instrumental ready), "extra" (guitar /
    piano too), "pinned",
    "used" (epoch of last use)}. Songs whose stems file was pruned are left
    out. Reading this never touches the files, so browsing the list doesn't
    change what the cache keeps.
    """
    global _library_cache
    try:
        stamp = (os.path.getmtime(_index_file()), os.path.getmtime(CACHE_DIR))
    except OSError:
        return []
    if _library_cache[0] == stamp:
        return [dict(item) for item in _library_cache[1]]
    data = load_index()
    songs = {}
    for key, info in data["tracks"].items():
        digest = (info or {}).get("hash")
        if not digest:
            continue
        song = songs.setdefault(digest, {"hash": digest, "title": None, "youtube": None, "keys": []})
        song["keys"].append(key)
        song["title"] = song["title"] or (info or {}).get("title")
        if key.startswith("yt:") and not song["youtube"]:
            song["youtube"] = key[3:]
    out = []
    for digest, song in songs.items():
        path = _stem_file(digest)
        try:
            st = os.stat(path)
            used = st.st_mtime
            frames = _frames_of(digest, path, st.st_size)
        except (OSError, ValueError, IndexError, TypeError):
            continue
        song.update(
            title=song["title"] or "Unknown",
            seconds=int(frames / SR),
            karaoke=os.path.exists(instrumental_path(digest)),
            extra=os.path.exists(extra_path(digest)) or os.path.exists(extra_flac_path(digest)),
            pinned=digest in data["pins"],
            used=used,
        )
        out.append(song)
    out.sort(key=lambda song: song["used"], reverse=True)
    _save_frames()
    _library_cache = (stamp, out)
    return [dict(item) for item in out]


def forget(keys):
    """Drop a song's stems and instrumental (a "recompute" starts from scratch)."""
    digest = lookup(keys)
    if not digest:
        return
    for path in song_files(digest):
        try:
            os.remove(path)
        except OSError:
            pass


def forget_song(keys):
    """Remove a song from the stems cache entirely: its files, its index entries and its pins.

    Unlike forget() this finds the song through the index even when its stems file is already gone or damaged.
    Returns True when the cache knew the song.
    """
    keys = [k for k in keys or () if k]
    with _index_lock:
        data = load_index()
        digests = {(data["tracks"].get(k) or {}).get("hash") for k in keys} - {None}
        if not digests:
            return False
        for key in [k for k, v in data["tracks"].items() if (v or {}).get("hash") in digests]:
            del data["tracks"][key]
        for digest in digests:
            data["pins"].pop(digest, None)
        _save_index(data)
    for digest in digests:
        for path in song_files(digest):
            try:
                os.remove(path)
            except OSError:
                pass
    return True


def _prune():
    """Evict least recently used, unpinned songs beyond the size budget."""
    keep = pinned()
    sizes, used = {}, {}
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return
    for name in names:
        if not name.endswith((".npy", ".inst.flac", ".stems.flac", ".gp.flac", ".src")):
            continue
        digest = name.split(".", 1)[0]
        if digest in keep:
            continue
        try:
            st = os.stat(os.path.join(CACHE_DIR, name))
        except OSError:
            continue
        sizes[digest] = sizes.get(digest, 0) + st.st_size
        used[digest] = max(used.get(digest, 0), st.st_mtime)
    total = 0
    for digest in sorted(sizes, key=used.get, reverse=True):
        total += sizes[digest]
        if total > CACHE_BYTES:
            for path in song_files(digest):
                try:
                    os.remove(path)
                except OSError:
                    pass


# --------------------------------------------------------------------------
# Decoding and karaoke instrumentals
# --------------------------------------------------------------------------

SR = 48_000
MAX_SECONDS = 6 * 60  # Max 6 minutes
KARAOKE_GUIDE = 0.0          # how much of the original vocal stays in karaoke


def decode(source):
    """Whole track as int16 (n, 2) at 48 kHz (same as the DJ deck's audio)."""
    command = ["ffmpeg", "-nostdin", "-loglevel", "error"]
    if str(source).startswith(("http://", "https://")):
        # A stalled stream fails after 20 s instead of hanging to the timeout.
        command += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
                    "-rw_timeout", "20000000"]
    command += ["-i", str(source), "-vn", "-t", str(MAX_SECONDS),
                "-f", "s16le", "-ac", "2", "-ar", str(SR), "pipe:1"]
    result = subprocess.run(command, capture_output=True, timeout=300)
    audio = np.frombuffer(result.stdout, dtype=np.int16)
    audio = audio[: len(audio) // 2 * 2].reshape(-1, 2)
    if len(audio) < SR * 3:
        detail = result.stderr.decode(errors="replace").strip()[-200:]
        raise RuntimeError(detail or "The track has no audio.")
    return audio


def local_audio(keys):
    """(audio, stems) of a song rebuilt entirely from the cache, or None.

    The karaoke instrumental is the mix minus the vocal stem, so adding the
    vocal back gives the original track: a prepared song plays without
    fetching it from YouTube again (stream links expire and get throttled).
    """
    digest = lookup(keys)
    if not digest:
        return None
    if not os.path.exists(instrumental_path(digest)):
        # A library song: no instrumental is kept, its download is the audio.
        if not os.path.exists(source_path(digest)):
            return None
        try:
            audio = _source_audio(digest)
            if audio is None:
                return None
            stems = load_stems(digest)
        except Exception as error:
            logger.warning("Could not load %s from its download: %s", digest, error)
            return None
        return (audio, stems) if stems.shape[1] == len(audio) else None
    try:
        stems = load_stems(digest)
        inst = decode(instrumental_path(digest))
    except Exception as error:
        logger.warning("Could not rebuild %s from the cache: %s", digest, error)
        return None
    n = stems.shape[1]
    if len(inst) < n:
        inst = np.pad(inst, ((0, n - len(inst)), (0, 0)))
    vocals = stems[NAMES.index("vocals")].astype(np.int32) * (1 - KARAOKE_GUIDE)
    audio = np.clip(inst[:n].astype(np.int32) + vocals, -32768, 32767).astype(np.int16)
    return audio, stems


def write_instrumental(audio, stems, digest):
    """The mix minus its vocals, as FLAC next to the stems."""
    vocals = stems[NAMES.index("vocals")].astype(np.float32)
    mix = audio.astype(np.float32) - vocals * (1 - KARAOKE_GUIDE)
    pcm = np.clip(mix, -32768, 32767).astype("<i2").tobytes()
    path = instrumental_path(digest)
    tmp = path + ".part.flac"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "s16le",
                    "-ar", str(SR), "-ac", "2", "-i", "pipe:0", "-c:a", "flac", tmp],
                   input=pcm, check=True, timeout=300)
    os.replace(tmp, path)
    return path


async def prepare(source, keys, title=None, instrumental=False, pin_reason=None,
                  background=False):
    """Make sure a song's stems (and optionally its karaoke instrumental) exist.

    `source` is a stream URL or file path. Returns the song's hash, or None
    when stems are off. Cheap when everything is cached already.
    """
    if not enabled():
        return None
    loop = asyncio.get_running_loop()
    digest = lookup(keys)
    if digest and (not instrumental or os.path.exists(instrumental_path(digest))):
        if pin_reason:
            pin(digest, pin_reason)
        return digest
    audio = await loop.run_in_executor(None, decode, source)
    if len(audio) > SR * (6 * 60):
        logger.info("Track '%.50s' is %.1fs (> 360s / 6m); skipping stem separation.", title or source, len(audio) / SR)
        return None
    result = await SEPARATOR.separate(audio, background=background, title=title)
    if result is None:
        return None
    digest = await loop.run_in_executor(None, track_hash, audio)
    remember(keys, digest, title)
    if instrumental and not os.path.exists(instrumental_path(digest)):
        await loop.run_in_executor(None, write_instrumental, audio, result, digest)
    if pin_reason:
        pin(digest, pin_reason)
    return digest


class Separator:
    def __init__(self):
        self.proc = None
        self.lock = asyncio.Lock()
        self.next_id = 0
        self.last_used = 0.0
        self.idle_task = None
        self.device = None
        self.interactive_waiting = 0     # background work yields to these
        # Progress for the web UI's stems panel (status()).
        self.current = None              # {title, started, seconds} while a song is being split
        self.finished = 0
        self.failed = 0
        self.ratios = []                 # seconds of work per second of audio, last 20 songs

    async def _start(self):
        os.makedirs(os.path.join(CACHE_DIR, "models"), exist_ok=True)
        env = dict(os.environ, TORCH_HOME=os.path.join(CACHE_DIR, "models"))
        log = open(os.path.join(CACHE_DIR, "worker.log"), "ab")
        self.proc = await asyncio.create_subprocess_exec(
            "nice", "-n", "19", PYTHON, WORKER,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
            env=env, limit=1 << 20)
        log.close()
        line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=600)
        try:
            hello = json.loads(line or b"{}")
        except ValueError:
            hello = {}
        if not hello.get("ready"):
            await self._kill()
            raise RuntimeError("The stem separator did not start (see stems_cache/worker.log).")
        self.device = hello.get("device")
        logger.info("Stem separator up (%s on %s)", hello.get("model"), self.device)
        if not self.idle_task:
            self.idle_task = asyncio.create_task(self._idle_loop())

    async def _kill(self):
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()

    async def _idle_loop(self):
        try:
            while True:
                await asyncio.sleep(60)
                if self.proc and not self.lock.locked() and time.monotonic() - self.last_used > IDLE_SECONDS:
                    async with self.lock:
                        logger.info("Stem separator idle, stopping it")
                        await self._kill()
        finally:
            self.idle_task = None

    async def separate(self, audio, wanted=lambda: True, background=False, title=None):
        """Stems for a decoded track, or None when off/unwanted. Raises on failure.

        Background work (playlist prep, warming the most played songs) waits
        until no one is waiting for a song they are about to hear.
        """
        if not enabled():
            return None
        if len(audio) > SR * (6 * 60):
            logger.info("Track is %.1fs (> 360s / 6m); skipping stem separation.", len(audio) / SR)
            return None
        loop = asyncio.get_running_loop()
        key = await loop.run_in_executor(None, track_hash, audio)
        path = os.path.join(CACHE_DIR, key + ".npy")
        if has_stems(key):
            return await loop.run_in_executor(None, load_stems, key)
        if not local_enabled():
            # Stems are made on Oracle only; this song waits for stems-sync.
            return None
        if background:
            # Yield to listeners, to a live DJ set, and to a hot GPU (whose
            # jobs would otherwise fall back to the CPU).
            while self.interactive_waiting or self.lock.locked() or background_should_wait():
                await asyncio.sleep(5 if background_should_wait() else 1)
        else:
            self.interactive_waiting += 1
        try:
            await self.lock.acquire()
        finally:
            if not background:
                self.interactive_waiting -= 1
        try:
            # The deck may have moved on while this waited behind another song.
            if not wanted():
                return None
            if has_stems(key):
                return await loop.run_in_executor(None, load_stems, key)
            os.makedirs(CACHE_DIR, exist_ok=True)
            self.current = {"title": title or "Song in the DJ booth", "started": time.monotonic(),
                            "seconds": len(audio) / SR}
            raw = os.path.join(CACHE_DIR, key + ".raw")
            await loop.run_in_executor(None, np.ascontiguousarray(audio, dtype="<i2").tofile, raw)
            try:
                if not self.proc or self.proc.returncode is not None:
                    await self._start()
                self.next_id += 1
                job = {"id": self.next_id, "input": raw, "output": path}
                self.proc.stdin.write((json.dumps(job) + "\n").encode())
                await self.proc.stdin.drain()
                line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=JOB_TIMEOUT)
                if not line:
                    await self._kill()
                    raise RuntimeError("The stem separator crashed (see stems_cache/worker.log).")
                reply = json.loads(line)
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "Stem separation failed.")
                logger.info("Separated %.0f s of audio in %.1f s", len(audio) / 48000, reply.get("seconds", 0))
                self.finished += 1
                self.ratios = (self.ratios + [(time.monotonic() - self.current["started"])
                                              / max(1.0, self.current["seconds"])])[-20:]
            except (asyncio.TimeoutError, asyncio.CancelledError):
                await self._kill()           # a half-read reply would desync the pipe
                raise
            except Exception:
                self.failed += 1
                raise
            finally:
                self.current = None
                self.last_used = time.monotonic()
                try:
                    os.remove(raw)
                except OSError:
                    pass
        finally:
            self.lock.release()
        await loop.run_in_executor(None, _prune)
        return await loop.run_in_executor(None, _load, path)


SEPARATOR = Separator()


def status():
    """What the separator is doing, for the web UI's stems panel.

    {"current": {title, percent, elapsed, eta, device} or None, "finished", "failed",
     "average_seconds" (per finished song), "library" (songs with stems on disk)}.
    The worker reports no progress, so percent / eta are estimated from how long recent songs took
    (before any has finished: a rough per-device guess, with no eta).
    """
    sep = SEPARATOR
    current = None
    snap = sep.current
    if snap:
        elapsed = time.monotonic() - snap["started"]
        ratio = sum(sep.ratios) / len(sep.ratios) if sep.ratios else (0.08 if sep.device == "cuda" else 1.0)
        expected = max(1.0, ratio * snap["seconds"])
        current = {"title": snap["title"], "percent": int(max(0, min(99, elapsed / expected * 100))),
                   "elapsed": round(elapsed), "eta": max(0, round(expected - elapsed)) if sep.ratios else None,
                   "device": sep.device}
    average = (sum(sep.ratios) / len(sep.ratios)) * 200 if sep.ratios else None     # a typical 200 s song
    try:
        library_count = len({name.split(".", 1)[0] for name in os.listdir(CACHE_DIR)
                             if (name.endswith(".npy") and not name.endswith(".gp.npy"))
                             or name.endswith(".stems.flac")})
    except OSError:
        library_count = 0
    return {"current": current, "finished": sep.finished, "failed": sep.failed,
            "average_seconds": round(average, 1) if average else None, "library": library_count}
