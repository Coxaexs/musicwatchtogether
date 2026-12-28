"""Web dashboard for the music bot.

Runs an aiohttp server inside the bot process so the browser can see and
control the same MusicPlayer objects the Discord commands use.

Config (via .env / config.py):
    WEB_UI_ENABLED  - "1" (default) or "0"
    WEB_UI_HOST     - bind address, default 0.0.0.0
    WEB_UI_PORT     - default 8722
    WEB_UI_PASSWORD - optional; when set, every API call must carry it
"""

import asyncio
import concurrent.futures
from types import SimpleNamespace
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import struct
import time

from urllib.parse import quote

import aiohttp
from aiohttp import web

import club
import config
import dj
import albums
import huddle
import mixer
import songlib
import stations
import stem_mixes
import stems
import words
from music import Song, get_autocomplete_suggestions, state_store, ytdl_playlist
from musixmatch import MusixmatchLyrics
from security import SlidingWindowLimiter, client_identity
from storage import load_json, save_bytes_atomic, save_json

logger = logging.getLogger('MusicBot.WebUI')

# Tokens persist to disk so /web links survive bot restarts
DATA_DIR = os.getenv("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
TOKENS_FILE = os.path.join(DATA_DIR, 'web_tokens.json')
PLAYLIST_COVERS_DIR = os.path.join(DATA_DIR, 'playlist_covers')


WEB_TOKEN_TTL = 24 * 3600
LOGIN_LIMITER = SlidingWindowLimiter(10, 5 * 60)


def _write_tokens(tokens):
    state_store.save('web_tokens', tokens)
    save_json(TOKENS_FILE, tokens, logger)


# One thread, so saves land in order.
_token_writer = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='web-tokens')


def _save_tokens():
    """Saves the login tokens. Both writes fsync, which on the bot's disk can
    take ~100 ms, so from the event loop they run on a thread: blocking the
    loop that long makes the Huddle audio stutter. Tokens are checked from
    memory, so a login works before the save lands."""
    snapshot = dict(temp_tokens)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _write_tokens(snapshot)
        return
    _token_writer.submit(_write_tokens, snapshot)


temp_tokens = state_store.load('web_tokens', {}, TOKENS_FILE)


def _valid_token_info(token):
    info = temp_tokens.get(token or '')
    if not info:
        return None
    if time.time() - info.get('created_at', 0) >= WEB_TOKEN_TTL:
        temp_tokens.pop(token, None)
        _save_tokens()
        return None
    return info

# ---------------------------------------------------------------- mix storage

#: (guild id, playlist name) -> background analysis task
_mix_jobs = {}
#: entry key -> (resolved audio URL, expires at)
_audio_urls = {}


def _entry_keys(entry):
    url = entry.get('url') or ''
    query = url[len('spotify:search:'):] if url.startswith('spotify:search:') else url
    return [mixer.track_key(url), mixer.track_key(query)]


def _pair_key(entries, index):
    """Transitions follow the two songs, so they survive reordering."""
    return f"{entries[index].get('url')}\n{entries[index + 1].get('url')}"


def _playlist_mix(guild_id, owner, name):
    if owner == 'global':                       # a playlist shown in every room keeps one mix
        guild_id, owner = '*', 'shared'
    mixes = state_store.load('playlist_mixes', {})
    record = mixes.get(str(guild_id), {}).get(owner, {}).get(name) or {}
    return {'enabled': bool(record.get('enabled')),
            'transitions': dict(record.get('transitions') or {})}


def _save_playlist_mix(guild_id, owner, name, record):
    if owner == 'global':
        guild_id, owner = '*', 'shared'
    mixes = state_store.load('playlist_mixes', {})
    mixes.setdefault(str(guild_id), {}).setdefault(owner, {})[name] = record
    state_store.save('playlist_mixes', mixes)


def _playlist_creators(guild_id):
    """Who made each of a Hoffle room's playlists: {name: Hoffle account id}."""
    return state_store.load('playlist_creators', {}).get(str(guild_id), {})


def _save_playlist_creator(guild_id, name, creator):
    """Remembers who made a playlist, or forgets it with creator=None."""
    creators = state_store.load('playlist_creators', {})
    room = creators.setdefault(str(guild_id), {})
    if creator:
        room[name] = creator
    else:
        room.pop(name, None)
    state_store.save('playlist_creators', creators)


def _may_change_playlist(creators, owner, name, actor):
    """A Hoffle room's playlist changes only for an admin or whoever made it.

    Lists older than these records and the ones shown in every room have no
    creator, so they are admin-only. `actor` is (Hoffle account id, admin?).
    """
    person, admin = actor
    return admin or bool(person and owner != 'global' and creators.get(name) == person)


def playlist_mix_specs(guild_id, owner, name, entries):
    """Per-entry transition specs for queueing, or None when not mixed."""
    record = _playlist_mix(guild_id, owner, name)
    if not record['enabled']:
        return None
    return [record['transitions'].get(_pair_key(entries, i)) or {'preset': 'auto'}
            if i < len(entries) - 1 else None for i in range(len(entries))]


def _resolve_with_bot(query):
    """The bot's own yt-dlp (has the YouTube cookies) as a fallback."""
    opts = {'format': 'bestaudio/best', 'default_search': 'ytsearch1', 'noplaylist': True,
            'quiet': True, 'no_warnings': True, 'skip_download': True}
    if getattr(config, 'YTDLP_COOKIEFILE', None):
        opts['cookiefile'] = config.YTDLP_COOKIEFILE
    import yt_dlp
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
    if info and info.get('entries'):
        info = next((entry for entry in info['entries'] if entry), None)
    if not info or not info.get('url'):
        raise RuntimeError('No playable result was found.')
    return {'audio_url': info['url'], 'page_url': info.get('webpage_url'),
            'duration': info.get('duration')}


async def _resolve_audio(query):
    """Stream URL + page URL for a search or link, via the yt-dlp helper."""
    helper = getattr(config, 'MUSIC_HELPER_URL', 'http://127.0.0.1:8731').rstrip('/')
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f'{helper}/resolve', json={'query': query},
                                    timeout=aiohttp.ClientTimeout(total=60)) as response:
                data = await response.json(content_type=None)
                if response.status < 400 and data.get('audio_url'):
                    return data
                error = data.get('error') or 'could not resolve'
    except Exception as exc:
        error = str(exc)
    try:
        return await asyncio.get_running_loop().run_in_executor(None, _resolve_with_bot, query)
    except Exception as exc:
        raise RuntimeError(f'{error} / {exc}')


async def _entry_audio(entry, attempts=2):
    """(audio URL, analysis) for a playlist entry, analysing if needed.

    A failed stream URL is dropped and looked up again: YouTube links go
    stale or get throttled, and retrying the dead link only fails again.
    """
    keys = _entry_keys(entry)
    for attempt in range(attempts):
        cached = _audio_urls.get(keys[1])
        if cached and cached[1] > time.time():
            source = cached[0]
        else:
            query = huddle._playlist_track(entry)['query']
            resolved = await _resolve_audio(query)
            source = resolved['audio_url']
            keys = keys[:2] + [mixer.track_key(resolved.get('page_url'))]
            _audio_urls[keys[1]] = (source, time.time() + 3 * 3600)
        try:
            return source, await mixer.analyze_async(source, *keys)
        except Exception:
            _audio_urls.pop(keys[1], None)
            if attempt == attempts - 1:
                raise


async def _resolve_direct(query):
    """A fresh link from the bot's own yt-dlp, skipping the helper.

    Used for retries: links that stall or crawl come from the helper, while
    yt-dlp's own links are not throttled.
    """
    return await asyncio.get_running_loop().run_in_executor(None, _resolve_with_bot, query)


#: entry key -> why it could not be analysed (shown in the editor)
_mix_failures = {}


async def _analyze_entries(entries):
    for entry in entries:
        if mixer.cache.get(*_entry_keys(entry)):
            continue
        try:
            await _entry_audio(entry)
            _mix_failures.pop(_entry_keys(entry)[1], None)
        except Exception as error:
            _mix_failures[_entry_keys(entry)[1]] = str(error)[:200]
            logger.warning(f"Mix analysis skipped {entry.get('title')!r}: {error}")


# ------------------------------------------------------------ stems prep
#
# Separating a song takes ~15 s of GPU time, so songs that come back again
# and again are prepared once and kept: songs in playlists someone pressed
# "Prepare" on, and the most played songs overall. Their stems and karaoke
# instrumentals are pinned in the stems cache and never evicted.

#: (guild id, playlist name) -> {"task", "done", "total", "failed", "force"}
_prep_jobs = {}
TOP_PINNED = int(os.environ.get('DJ_STEMS_TOP', '40'))
TOP_REFRESH_SECONDS = 6 * 3600


def _playlist_pin(guild_id, owner, name):
    return f'playlist:{guild_id}:{owner}:{name}'


async def _prepare_entry(entry, force=False, pin_reason=None, background=True):
    """Analysis (BPM, key, beat grid) plus stems and karaoke instrumental."""
    keys = _entry_keys(entry)
    if force:
        mixer.cache.drop(*keys)
        stems.forget(keys)
    for attempt in range(2):
        if attempt:
            source = (await _resolve_direct(huddle._playlist_track(entry)['query']))['audio_url']
        else:
            source, _meta = await _entry_audio(entry)
        try:
            await stems.prepare(source, keys, entry.get('title'), instrumental=True,
                                pin_reason=pin_reason, background=background)
            return
        except Exception:
            # A throttled or expired stream link: drop it and fetch a fresh one.
            _audio_urls.pop(keys[1], None)
            if attempt:
                raise


async def _prepare_entries(job, entries, pin_reason, force=False):
    for entry in entries:
        try:
            await _prepare_entry(entry, force, pin_reason)
            _mix_failures.pop(_entry_keys(entry)[1], None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            job['failed'].append(entry.get('title') or entry.get('url'))
            _mix_failures[_entry_keys(entry)[1]] = str(error)[:200]
            logger.warning(f"Prepare skipped {entry.get('title')!r}: {error}")
        job['done'] += 1
    # Pins follow the playlist as it is now: removed songs are let go.
    stems.set_pins(pin_reason, [d for d in (stems.lookup(_entry_keys(e)) for e in entries) if d])


#: Songs someone added to "Stemmed songs": track key -> {"title", "status"},
#: status being queued, separating or failed. One song separates at a time.
_stem_requests = {}
_stem_queue = None
STEMS_PIN = 'stems-playlist'

#: Errors no retry will fix: the video itself can't be fetched from here.
_PERMANENT_STEM_ERRORS = ('age-restricted', 'confirm your age', 'private video', 'video is unavailable',
                          'has been removed', 'not available in your country', 'members-only', 'members only')
#: How long background requests (stem mixes, every 10 min) leave a failed song alone. Someone asking
#: for the song still tries at once. Before this, an age-restricted song a mix borrowed was fetched
#: from YouTube again every 10 minutes (65 times in Nov 2026).
STEM_RETRY_AFTER = {'permanent': 7 * 86400, 'other': 3600}
#: track key -> (when it failed, whether the error was permanent)
_stem_failures = {}


def _stem_retry_waits(key):
    """True while a background request should not queue this failed song again."""
    failed = _stem_failures.get(key)
    if not failed:
        return False
    when, permanent = failed
    return time.time() - when < STEM_RETRY_AFTER['permanent' if permanent else 'other']


async def _stem_worker():
    while True:
        entry, background = await _stem_queue.get()
        key = _entry_keys(entry)[1]
        request = _stem_requests.get(key)
        if request:
            request['status'] = 'separating'
        try:
            # Someone asked for these, so they don't wait behind a live DJ set;
            # songs a stem mix borrowed do.
            await _prepare_entry(entry, pin_reason=STEMS_PIN, background=background)
            _stem_requests.pop(key, None)
            _stem_failures.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            permanent = any(words in str(error).lower() for words in _PERMANENT_STEM_ERRORS)
            logger.warning(f"Could not separate {entry.get('title')!r}: {error}"
                           + (" (background requests leave it alone for a week)" if permanent else ""))
            _stem_failures[key] = (time.time(), permanent)
            if request:
                request['status'] = 'failed'
        finally:
            _stem_queue.task_done()


def request_stems(entries, background=False):
    """Queue songs for separation. Returns (queued, already had stems)."""
    global _stem_queue
    if _stem_queue is None:
        _stem_queue = asyncio.Queue()
        asyncio.ensure_future(_stem_worker())
    queued = ready = 0
    for entry in entries:
        keys = _entry_keys(entry)
        digest = stems.lookup(keys)
        if digest and os.path.exists(stems.instrumental_path(digest)):
            stems.pin(digest, STEMS_PIN)
            ready += 1
            continue
        current = _stem_requests.get(keys[1])
        if current and current['status'] != 'failed':
            continue
        if background and _stem_retry_waits(keys[1]):
            continue
        _stem_requests[keys[1]] = {'title': entry.get('title') or 'Unknown', 'status': 'queued'}
        _stem_queue.put_nowait((entry, background))
        queued += 1
    return queued, ready


def _known_songs():
    """(title, url) of songs people saved or played: playlists, favourites and
    play history (skipping anything over 15 minutes, which isn't a song)."""
    here = os.path.dirname(os.path.abspath(__file__))
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get('url') and node.get('title'):
                found.append((node['title'], node['url']))
            else:
                for value in node.values():
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for name in ('playlists.json', 'favorites.json'):
        try:
            with open(os.path.join(here, name), encoding='utf-8') as handle:
                walk(json.load(handle))
        except (OSError, ValueError):
            pass
    try:
        with open(os.path.join(here, 'stats.jsonl'), encoding='utf-8') as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get('url') and entry.get('title') and (entry.get('seconds') or 0) <= 15 * 60:
                    found.append((entry['title'], entry['url']))
    except OSError:
        pass
    return found


def stem_mix_pool(library):
    """Songs for stem_mixes.build: every stemmed song with an analysis, plus
    analysed songs people saved or played that have no stems yet."""
    pool, seen = [], set()
    for song in library:
        seen.update(song['keys'])
        meta = mixer.cache.get(*song['keys']) or {}
        if not song.get('youtube') or not meta.get('bpm'):
            continue
        pool.append({
            'title': song['title'], 'url': f"https://www.youtube.com/watch?v={song['youtube']}",
            'bpm': meta.get('bpm'), 'camelot': meta.get('camelot'), 'energy': meta.get('energy'),
            'duration': meta.get('duration') or song['seconds'], 'stemmed': True, 'karaoke': song['karaoke'],
        })
    for title, url in _known_songs():
        key = mixer.track_key(url)
        if not key or not key.startswith('yt:') or key in seen:
            continue
        seen.add(key)
        meta = mixer.cache.get(key) or {}
        if not meta.get('bpm') or (meta.get('duration') or 0) > 10 * 60:
            continue
        pool.append({
            'title': title, 'url': f"https://www.youtube.com/watch?v={key[3:]}",
            'bpm': meta.get('bpm'), 'camelot': meta.get('camelot'), 'energy': meta.get('energy'),
            'duration': meta.get('duration') or 0, 'stemmed': False, 'karaoke': False,
        })
    return pool


def stem_mix_entries(mix):
    """A stem mix as playlist entries; songs without stems yet are marked."""
    return [{
        'title': song['title'], 'url': song['url'], 'duration': _duration_text(song['duration']),
        'source_type': 'youtube', 'thumbnail': _thumbnail_from_url(song['url']),
        'karaoke': bool(song['karaoke']), 'stems': 'ready' if song['stemmed'] else 'pending',
    } for song in mix['songs']]


def _start_index(body, entries):
    """Where a playlist starts playing: the double-clicked song, else the top.

    The page sends the song's position and title; if the list moved since the
    page drew it (a song finished separating, say), the title finds it again."""
    try:
        start = int(body.get('start') or 0)
    except (TypeError, ValueError):
        start = 0
    if not 0 <= start < len(entries):
        start = 0
    title = body.get('start_title')
    if title and entries and entries[start].get('title') != title:
        start = next((i for i, entry in enumerate(entries) if entry.get('title') == title), 0)
    return start


def _prep_json(guild_id, name, entries):
    job = _prep_jobs.get((str(guild_id), name))
    ready = sum(1 for entry in entries if stems.lookup(_entry_keys(entry)))
    return {
        'available': stems.enabled(),
        'ready': ready,
        'total': len(entries),
        'running': bool(job and not job['task'].done()),
        'done': job['done'] if job else 0,
        'job_total': job['total'] if job else 0,
        'failed': job['failed'] if job else [],
    }


def _top_played(limit):
    """Most played track keys (and a URL to fetch them) from the stats log."""
    counts, urls = {}, {}
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'stats.jsonl'),
                  encoding='utf-8') as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                url = entry.get('url') or ''
                # Long things (films, podcasts in Watch Together) are not songs.
                if not url or (entry.get('seconds') or 0) > 15 * 60:
                    continue
                key = mixer.track_key(url)
                counts[key] = counts.get(key, 0) + 1
                urls.setdefault(key, (url, entry.get('title')))
    except OSError:
        return []
    top = sorted(counts, key=counts.get, reverse=True)[:limit]
    return [(key, *urls[key]) for key in top if counts[key] >= 2]


async def _warm_top_songs():
    """Keep the most played songs split and pinned. Runs in the background."""
    await asyncio.sleep(600)                     # let the bot settle first
    while True:
        try:
            if stems.enabled() and not stems.gpu_ok():
                logger.info("Top songs: GPU unavailable, not warming stems on the CPU")
            elif stems.enabled():
                digests = []
                for key, url, title in _top_played(TOP_PINNED):
                    digest = stems.lookup([key])
                    if not digest:
                        try:
                            source = url if os.path.exists(url) else (await _resolve_audio(url))['audio_url']
                            digest = await stems.prepare(source, [key], title, instrumental=True,
                                                         background=True)
                        except Exception as error:
                            logger.info(f"Top songs: skipped {title!r}: {error}")
                    if digest:
                        digests.append(digest)
                stems.set_pins('top', digests)
                logger.info(f"Top songs: {len(digests)} kept split and pinned")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Top songs warm-up failed")
        await asyncio.sleep(TOP_REFRESH_SECONDS)


def generate_token(guild_id, user_id=None, hoffle_user=None, hoffle_admin=False):
    token = secrets.token_urlsafe(16)
    # Clean up expired tokens (older than 24 hours)
    now = time.time()
    for k, v in list(temp_tokens.items()):
        if now - v.get('created_at', 0) >= WEB_TOKEN_TTL:
            temp_tokens.pop(k, None)
    temp_tokens[token] = {'guild_id': guild_id, 'user_id': user_id, 'created_at': now,
                          'hoffle_user': hoffle_user, 'hoffle_admin': hoffle_admin}
    _save_tokens()
    return token



def _duration_to_seconds(duration):
    """Parse '3:45' / '1:02:03' style strings into seconds, or None."""
    if not duration or not isinstance(duration, str):
        return None
    parts = duration.strip().split(':')
    try:
        parts = [int(p) for p in parts]
    except ValueError:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


STEMS_PLAYLIST = 'Stemmed songs'


def _duration_text(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02d}:{seconds:02d}' if hours else f'{minutes}:{seconds:02d}'


def stems_playlist_entries(library, limit=200):
    """The automatic "Stemmed songs" playlist: every song that has stems and a
    YouTube link to play it from, most recently used first. Songs only known by
    a search (no YouTube id in the stems index) are left out, since there is
    nothing exact to queue."""
    entries = []
    for song in library:
        if not song.get('youtube'):
            continue
        url = f"https://www.youtube.com/watch?v={song['youtube']}"
        entries.append({
            'title': song['title'],
            'url': url,
            'duration': _duration_text(song['seconds']),
            'source_type': 'youtube',
            'thumbnail': _thumbnail_from_url(url),
            'karaoke': bool(song.get('karaoke')),
        })
    return entries[:limit] if limit else entries


#: Autoplay leaves near-silent tracks (a speech, an ambient interlude) out of a club or hype night.
AUTOPLAY_MIN_ENERGY = 0.15


def autoplay_entries(entries, vibe='club'):
    """The library songs autoplay may queue for a DJ set, best first: songs the bot has analysed (so Real DJ can
    match their tempo, key and energy; it ranks a song it knows nothing about last), then the rest. Outside a
    chill set, songs it knows to be near silent are left out."""
    known, unknown = [], []
    for entry in entries:
        meta = mixer.cache.get(mixer.track_key(entry.get('url'))) or {}
        if not meta.get('bpm') or (meta.get('bpm_confidence') or 0) < 0.3:
            unknown.append(entry)
        elif vibe != 'chill' and (meta.get('energy') or 0) < AUTOPLAY_MIN_ENERGY:
            continue
        else:
            known.append(entry)
    return known if len(known) >= 16 else known + unknown


def station_entries(station, stemmed, taken=(), count=16, rng=None, heard=()):
    """Songs for a mood station (stations.py), shuffled: the ones with stems first (the fancy mixes need them), then
    the station's other songs; none the set has played or the queue holds. `stemmed` is the whole stems library
    (stems_playlist_entries(library, limit=None)), not just its most recent songs, or a station only ever sees the
    handful it played lately. `heard` is what the room played lately (huddle.played, newest first): those songs
    come after every fresh one, the longest ago first, so a station goes round all of itself before repeating."""
    import stations
    rng = rng or random.Random()
    taken = {str(x).lower() for x in taken if x}
    by_id = {}
    for entry in stemmed:
        vid = (mixer.track_key(entry.get('url')) or '')[3:]
        if vid:
            by_id[vid] = entry
    ago = {}                         # youtube id or title -> how many plays ago
    for n, value in enumerate(heard):
        value = str(value or '').lower()
        for key in (value, stations.youtube_id(value)):
            if key and key not in ago:
                ago[key] = n
    with_stems, without, stale = [], [], []
    for vid, title, _rank in stations.songs(station):
        entry = by_id.get(vid)
        url = f"https://www.youtube.com/watch?v={vid}"
        names = {(title or '').lower(), url.lower(), (entry.get('title') or '').lower() if entry else ''} - {''}
        if names & taken:
            continue
        if not entry and not title:
            continue
        song = entry or {'title': title, 'url': url, 'source_type': 'youtube', 'thumbnail': _thumbnail_from_url(url)}
        last = min([ago[k] for k in names | {vid.lower()} if k in ago], default=None)
        if last is not None:
            stale.append((-last, rng.random(), song))
        else:
            (with_stems if entry else without).append(song)
    rng.shuffle(with_stems)
    rng.shuffle(without)
    stale.sort(key=lambda x: x[:2])
    return (with_stems + without + [song for *_k, song in stale])[:count]


#: Lyrics someone in Hoffle picked by hand ("Wrong lyrics?"), one folder per
#: Hoffle server, so a pick only changes that server's lyrics.
LYRICS_PICKS_DIR = os.path.join(DATA_DIR, 'lyrics_picks')


def _pick_scope(value):
    return re.sub(r'[^A-Za-z0-9_-]', '', str(value or ''))[:64] or 'all'


def _lyrics_source(source, track, artist, lrclib_id=None):
    """Where lyrics came from and a page about them there, for Hoffle's
    "Lyrics from …" line: lrclib's own track page when its id is known (else
    an lrclib search), or the song's Musixmatch page."""
    if source == 'musixmatch':
        def slug(text):
            text = re.sub(r"[^\w\s'-]+", ' ', str(text or ''))
            return quote(re.sub(r'\s+', '-', text.strip()))
        url = (f'https://www.musixmatch.com/lyrics/{slug(artist)}/{slug(track)}'
               if slug(artist) and slug(track) else 'https://www.musixmatch.com/')
        return {'source': 'musixmatch', 'source_url': url}
    try:
        lrclib_id = int(lrclib_id) if lrclib_id else None
    except (TypeError, ValueError):
        lrclib_id = None
    if lrclib_id:
        return {'source': 'lrclib', 'source_url': f'https://lrclib.net/tracks/{lrclib_id}'}
    words = ' '.join(str(part) for part in (artist, track) if part).strip()
    return {'source': 'lrclib',
            'source_url': f'https://lrclib.net/search/{quote(words)}' if words else 'https://lrclib.net/'}


def _thumbnail_from_url(url, thumbnail=None):
    """Return stored art, or derive a stable YouTube thumbnail for older playlists."""
    if thumbnail:
        return thumbnail
    value = str(url or '')
    match = re.search(r'(?:youtu\.be/|[?&]v=|/shorts/|/embed/)([A-Za-z0-9_-]{11})', value)
    if match:
        return f'https://i.ytimg.com/vi/{match.group(1)}/hqdefault.jpg'
    return None


def _song_json(song):
    return {
        'title': song.title,
        'duration': song.duration,
        'duration_seconds': _duration_to_seconds(song.duration),
        'requester': getattr(song.requester, 'display_name', str(song.requester)),
        'source_type': song.source_type,
        'thumbnail': _thumbnail_from_url(song.url, song.thumbnail),
        'autoplay_score': getattr(song, 'autoplay_score', None),
        'autoplay_reason': getattr(song, 'autoplay_reason', None),
    }


def _image_dimensions(image, extension):
    """Read dimensions without decoding untrusted image pixels."""
    try:
        if extension == 'png' and len(image) >= 24:
            return struct.unpack('>II', image[16:24])
        if extension == 'jpg':
            offset = 2
            while offset + 9 < len(image):
                if image[offset] != 0xff:
                    offset += 1
                    continue
                marker = image[offset + 1]
                offset += 2
                if marker in (0xd8, 0xd9) or 0xd0 <= marker <= 0xd7:
                    continue
                size = struct.unpack('>H', image[offset:offset + 2])[0]
                if marker in range(0xc0, 0xc4) or marker in range(0xc5, 0xc8) or \
                        marker in range(0xc9, 0xcc) or marker in range(0xcd, 0xd0):
                    height, width = struct.unpack('>HH', image[offset + 3:offset + 7])
                    return width, height
                offset += max(2, size)
        if extension == 'webp' and len(image) >= 30:
            chunk = image[12:16]
            if chunk == b'VP8X':
                return (1 + int.from_bytes(image[24:27], 'little'),
                        1 + int.from_bytes(image[27:30], 'little'))
            if chunk == b'VP8L' and image[20] == 0x2f:
                bits = int.from_bytes(image[21:25], 'little')
                return (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
            if chunk == b'VP8 ':
                marker = image.find(b'\x9d\x01\x2a', 20, 40)
                if marker >= 0:
                    return (int.from_bytes(image[marker + 3:marker + 5], 'little') & 0x3fff,
                            int.from_bytes(image[marker + 5:marker + 7], 'little') & 0x3fff)
    except (IndexError, struct.error):
        pass
    return None


#: What Hoffle may call with its bot key (HOFFLE_BOT_KEY). Everything else on
#: the dashboard stays behind the dashboard password.
HOFFLE_BOT_PATHS = re.compile(
    r'^/api/(?:'
    r'admin/(?:huddle-link|watch-ticket|watch-command|musixmatch)'
    r'|huddle/(?:resolve|search|album)'
    r'|albums'
    r'|autocomplete'
    r'|lyrics/(?:search|candidates|pick|ask-musixmatch)'
    r'|words'
    r'|library/(?:songs|delete)'
    r'|guilds(?:/[^/]+(?:/(?:action|play|lyrics|playlists|dj))?)?'
    r')$')


class WebUI:
    def __init__(self, bot):
        self.bot = bot
        self.lyrics_cache = {}
        self.playlist_lock = None
        self._musixmatch = None
        self._search_cache = {}
        self._album_cache = {}

    def _playlist_lock(self):
        if self.playlist_lock is None:
            self.playlist_lock = asyncio.Lock()
        return self.playlist_lock

    @property
    def cog(self):
        return self.bot.get_cog('MusicCog')

    # ---------- auth ----------

    @staticmethod
    def _supplied_token(request):
        # The DJ booth also sends its link token as a header, so it keeps
        # working where the SameSite cookie is not sent (embedded frames).
        # The header wins: a stale cookie from another room's link must not
        # override the token of the page that is open now.
        header_val = ""
        if hasattr(request, "headers") and hasattr(request.headers, "get"):
            raw = request.headers.get("X-MB-Session", "")
            if isinstance(raw, str):
                header_val = raw.strip()
        cookie_val = ""
        if hasattr(request, "cookies") and hasattr(request.cookies, "get"):
            raw_c = request.cookies.get("mb_session")
            if isinstance(raw_c, str):
                cookie_val = raw_c
        return header_val or cookie_val

    @staticmethod
    def _set_session_cookie(request, response, token):
        forwarded_proto = request.headers.get('X-Forwarded-Proto', '')
        response.set_cookie(
            'mb_session', token, max_age=WEB_TOKEN_TTL, httponly=True,
            secure=request.secure or forwarded_proto == 'https',
            samesite='Strict', path='/')

    def _hoffle_bot(self, request):
        """Hoffle calling with its bot key, on a route that key may use."""
        key = config.HOFFLE_BOT_KEY
        if not key or not HOFFLE_BOT_PATHS.match(request.path):
            return False
        sent = request.headers.get('Authorization', '')
        return hmac.compare_digest(sent.encode(), f'Bearer {key}'.encode())

    def _authorized(self, request):
        if self._hoffle_bot(request):
            return True
        supplied = self._supplied_token(request)
        
        # Passwords are exchanged at /api/session; API calls only accept an
        # opaque session/invitation token.
        if supplied:
            if _valid_token_info(supplied):
                return True
            return False # Supplied token was invalid/expired
            
        # If no token was supplied:
        password = config.WEB_UI_PASSWORD
        if not password:
            return True # Allowed if no password is set in config
            
        return False

    def _authorized_admin(self, request):
        """Only a master-password session or Hoffle's bot key may use the cross-product admin API."""
        if self._hoffle_bot(request):
            return True
        info = _valid_token_info(self._supplied_token(request))
        return bool(info and info.get('kind') == 'session'
                    and info.get('guild_id') is None)


    def _get_allowed_guild_id(self, request):
        supplied = self._supplied_token(request)
        if not supplied:
            return None
        # Return guild ID for invitation tokens; password sessions have None.
        token_info = _valid_token_info(supplied)
        if token_info:
            return token_info['guild_id']
        return None

    def _get_acting_user_id(self, request):
        """Discord user carried by the validated invitation session."""
        token_info = _valid_token_info(self._supplied_token(request))
        return token_info.get('user_id') if token_info else None

    def _playlist_actor(self, request, fields):
        """(Hoffle account, admin?) behind a change to a Hoffle room's playlists.

        Hoffle names who it acts for in `fields` (the body or the query); a /web
        link carries the person it was made for, and cannot claim anyone else.
        The dashboard password on its own may change anything.
        """
        if self._authorized_admin(request):
            by = str(fields.get('by') or '').strip()
            return (by, fields.get('admin') in (True, '1')) if by else (None, True)
        info = _valid_token_info(self._supplied_token(request)) or {}
        return info.get('hoffle_user'), bool(info.get('hoffle_admin'))

    def _acting_member(self, request, guild):
        user_id = self._get_acting_user_id(request)
        member = guild.get_member(user_id) if user_id else None
        return member or guild.me

    @web.middleware
    async def auth_middleware(self, request, handler):
        if request.path == '/api/session':
            return await handler(request)
        if request.path.startswith('/api/admin/') and not self._authorized_admin(request):
            return web.json_response({'error': 'admin password required'}, status=401)
        if request.path.startswith('/api/') and not self._authorized(request):
            return web.json_response({'error': 'unauthorized'}, status=401)
        # Huddle rooms skip _get_guild_and_player, so hold a room-scoped link
        # to its own room here.
        if request.path.startswith('/api/'):
            requested = (request.match_info.get('guild_id')
                         or request.query.get('guild_id', ''))
            if huddle.is_huddle_id(requested):
                allowed = self._get_allowed_guild_id(request)
                if allowed is not None and str(allowed) != requested:
                    return web.json_response({'error': 'forbidden'}, status=403)
        return await handler(request)

    # ---------- helpers ----------

    def _get_guild_and_player(self, request):
        try:
            guild_id = int(request.match_info['guild_id'])
        except (KeyError, ValueError):
            raise web.HTTPBadRequest(text='bad guild id')
            
        allowed_guild = self._get_allowed_guild_id(request)
        if allowed_guild is not None and allowed_guild != guild_id:
            raise web.HTTPForbidden(text='Forbidden: access to this guild is restricted')
            
        guild = self.bot.get_guild(guild_id)
        if not guild or not self.cog:
            raise web.HTTPNotFound(text='guild not found')
        return guild, self.cog.get_player(guild)


    def _guild_state(self, guild, player):
        vc = guild.voice_client
        connected = bool(vc and vc.is_connected())
        # Songs queued from a saved playlist carry its name; once something
        # else is playing (autoplay, ad-hoc search) drop the active-playlist
        # state. The 5s grace covers the gap while the first song spins up.
        active_name = getattr(player, 'web_playlist_name', None)
        playlist_started_at = getattr(player, 'web_playlist_started_at', 0)
        if (player.current and active_name
                and getattr(player.current, 'playlist', None) != active_name
                and time.time() - playlist_started_at > 5):
            player.web_playlist_name = None
            player.web_playlist_cover = None
        current = None
        if player.current:
            current = _song_json(player.current)
            current['position_seconds'] = round(player.get_playback_position_seconds(), 1)
        return {
            'id': str(guild.id),
            'name': guild.name,
            'icon': str(guild.icon.url) if guild.icon else None,
            'connected': connected,
            'channel': vc.channel.name if connected and vc.channel else None,
            'playing': bool(vc and vc.is_playing()),
            'paused': bool(vc and vc.is_paused()),
            'volume': int(player.volume * 100),
            'loop': 'song' if player.loop else ('queue' if player.loop_queue else 'off'),
            'autoplay': player.autoplay,
            'radio': getattr(player, 'radio', None),
            'radio_stations': stations.catalog(),
            'artist_diversity': player.artist_diversity,
            'vibe_match': player.vibe_match,
            'audio_filter': player.audio_filter or 'off',
            'crossfade_seconds': player.crossfade_seconds,
            'automix': player.automix_enabled,
            'automix_blend_seconds': player.automix_blend_seconds,
            'dj': str(guild.id) in dj.sessions,
            'karaoke': player.karaoke_mode,
            'idle_disconnect_minutes': player.idle_disconnect_seconds // 60,
            'sleep_timer_ends_at': player.sleep_timer_ends_at,
            'is_247': player.is_247_mode,
            'current': current,
            'stems_available': stems.enabled(),
            'queue': [_song_json(s) for s in list(player.queue)[:100]],
            'queue_length': len(player.queue),
            'history': [_song_json(s) for s in list(player.history)[:10]],
            'active_playlist': getattr(player, 'web_playlist_name', None),
            'active_playlist_cover': getattr(player, 'web_playlist_cover', None),
        }

    # ---------- routes ----------

    async def index(self, request):
        # The dashboard contains its live-connection client inline. Never let
        # a browser keep an older reconnect implementation after a deploy.
        return web.Response(
            text=INDEX_HTML, content_type='text/html',
            headers={'Cache-Control': 'no-store'},
        )

    async def api_session(self, request):
        peer = client_identity(request)
        # Only wrong passwords and bad links count, so a correct login is never
        # throttled (Huddle signs in for admins, mods and everyone else).
        if LOGIN_LIMITER.blocked(peer):
            return web.json_response({'error': 'too many login attempts'}, status=429)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        invitation = str(body.get('token') or '')
        if invitation:
            info = _valid_token_info(invitation)
            guild_id = str(body.get('guild_id') or '')
            if not info or str(info.get('guild_id')) != guild_id:
                LOGIN_LIMITER.record(peer)
                return web.json_response({'error': 'invalid or expired link'}, status=401)
            response = web.json_response({'ok': True})
            self._set_session_cookie(request, response, invitation)
            return response
        password = str(body.get('password') or '')
        configured = config.WEB_UI_PASSWORD
        if not configured or not secrets.compare_digest(password, configured):
            LOGIN_LIMITER.record(peer)
            return web.json_response({'error': 'invalid password'}, status=401)
        token = secrets.token_urlsafe(24)
        temp_tokens[token] = {
            'guild_id': None, 'created_at': time.time(), 'kind': 'session'
        }
        _save_tokens()
        response = web.json_response({'ok': True})
        self._set_session_cookie(request, response, token)
        return response

    async def health(self, request):
        try:
            import watchtogether
            watch = watchtogether.runtime_stats()
        except Exception:
            watch = {}
        checks = {
            'discord': bool(self.bot and self.bot.is_ready()),
            'database': state_store.healthy(),
            'storage_writable': os.access(os.path.dirname(TOKENS_FILE), os.W_OK),
            'ffmpeg': bool(shutil.which('ffmpeg')),
        }
        ready = all(checks.values())
        return web.json_response({
            'status': 'ok' if ready else 'degraded',
            'ready': ready,
            'checks': checks,
            'watch': watch,
        }, headers={'Cache-Control': 'no-store'})

    async def api_metrics(self, request):
        import watchtogether
        return web.Response(
            text=watchtogether.metrics_text(),
            content_type='text/plain',
            charset='utf-8',
            headers={'Cache-Control': 'no-store'},
        )

    async def admin_index(self, request):
        return web.Response(
            text=ADMIN_HTML, content_type='text/html',
            headers={'Cache-Control': 'no-store'},
        )

    def _admin_music_state(self):
        items = []
        if not self.cog:
            return items
        for guild in sorted(self.bot.guilds, key=lambda value: value.name.lower()):
            player = self.cog.get_player(guild)
            vc = guild.voice_client
            items.append({
                'id': str(guild.id), 'name': guild.name,
                'connected': bool(vc and vc.is_connected()),
                'channel': vc.channel.name if vc and vc.channel else None,
                'current': player.current.title if player.current else None,
                'queue': len(player.queue), 'volume': round(player.volume * 100),
                'autoplay': player.autoplay,
                'artist_diversity': player.artist_diversity,
                'vibe_match': player.vibe_match,
                'automix': player.automix_enabled,
                'automix_blend_seconds': player.automix_blend_seconds,
                'karaoke': player.karaoke_mode,
            })
        return items

    async def api_admin_state(self, request):
        import watchtogether
        return web.json_response({
            'ready': bool(self.bot and self.bot.is_ready()),
            'music': self._admin_music_state(),
            'rooms': watchtogether.admin_snapshot(),
            'runtime': watchtogether.runtime_stats(),
        }, headers={'Cache-Control': 'no-store'})

    async def api_admin_update(self, request):
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        target = body.get('target')
        if target == 'music':
            try:
                guild_id = int(body.get('guild_id'))
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text='bad guild id')
            guild = self.bot.get_guild(guild_id)
            if not guild or not self.cog:
                raise web.HTTPNotFound(text='guild not found')
            player = self.cog.get_player(guild)
            if 'volume' in body:
                player.volume = max(0, min(100, int(body['volume']))) / 100
                if guild.voice_client and guild.voice_client.source:
                    guild.voice_client.source.volume = player.volume
            autoplay_changed = 'autoplay' in body
            for field in ('autoplay', 'artist_diversity', 'vibe_match'):
                if field in body:
                    setattr(player, field, bool(body[field]))
            if 'automix' in body:
                player.automix_enabled = bool(body['automix'])
                player.clear_preloads()
                if player.automix_enabled:
                    player.schedule_automix()
                else:
                    player.cancel_automix()
            if 'automix_blend_seconds' in body:
                player.automix_blend_seconds = max(
                    4, min(15, int(body['automix_blend_seconds'])))
            if autoplay_changed:
                if player.autoplay:
                    player.schedule_autoplay_prefetch()
                else:
                    player.cancel_autoplay_prefetch()
            self.cog.save_player_settings(player)
        elif target == 'room':
            import watchtogether
            try:
                watchtogether.admin_update_room(str(body.get('room_id') or ''), body)
            except ValueError as exc:
                return web.json_response({'error': str(exc)}, status=400)
        else:
            return web.json_response({'error': 'unknown admin target'}, status=400)
        return await self.api_admin_state(request)

    async def api_admin_delete_room(self, request):
        import watchtogether
        try:
            await watchtogether.admin_delete_room(request.match_info['room_id'])
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except KeyError:
            return web.json_response({'error': 'room not found'}, status=404)
        return await self.api_admin_state(request)

    async def api_admin_huddle_link(self, request):
        """Huddle's /web: a link token scoped to one Huddle voice room.

        Huddle signs in with the master password (admin middleware) and hands
        the link to the member who asked, like Discord's /web.
        """
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        channel_id = str(body.get('channel_id') or '').strip()
        if not channel_id or len(channel_id) > 100:
            return web.json_response({'error': 'channel_id required'}, status=400)
        guild_id = huddle.PREFIX + channel_id
        # Who it is for, so the link can only do to playlists what they may.
        token = generate_token(guild_id, None, hoffle_user=str(body.get('by') or '').strip() or None,
                               hoffle_admin=body.get('admin') is True)
        return web.json_response({'guild_id': guild_id, 'token': token})

    async def api_admin_watch_ticket(self, request):
        """Hoffle letting one of its members into a Watch/Reels Together room.

        Hoffle has already checked the member may be in that voice room; the
        ticket is one-time and lasts two minutes (watchtogether.issue_ticket).
        """
        if not getattr(config, 'WATCHTOGETHER_ENABLED', True):
            return web.json_response({'error': 'Watch Together is turned off on the bot'}, status=503)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        import watchtogether
        try:
            return web.json_response(watchtogether.issue_ticket(body if isinstance(body, dict) else {}))
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)

    async def api_admin_watch_command(self, request):
        """Hoffle's /watch <link> and /reels <topics> acting on a room."""
        if not getattr(config, 'WATCHTOGETHER_ENABLED', True):
            return web.json_response({'error': 'Watch Together is turned off on the bot'}, status=503)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        import watchtogether
        try:
            return web.json_response(await watchtogether.command(body if isinstance(body, dict) else {}))
        except (ValueError, RuntimeError) as exc:
            return web.json_response({'error': str(exc)}, status=400)

    # ------------------------------------------------------------ playlist mix

    def _mix_target(self, request):
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            guild, _player = self._huddle_playlist_target(requested)
        else:
            guild, _player = self._get_guild_and_player(request)
        return guild

    def _mix_playlist(self, request, guild, name):
        """(entries, owner_key, mix record) for a playlist this user can see."""
        cog = self.cog
        user_id = self._get_acting_user_id(request)
        data = cog._read_playlists()
        owner = cog.resolve_playlist_owner(data, guild.id, user_id, name)
        if not owner:
            raise web.HTTPNotFound(text=f'No playlist named {name}.')
        entries = cog._bucket_for(data.get(cog._guild_for(guild.id, owner), {}), owner).get(name, [])
        return data, entries, owner, _playlist_mix(guild.id, owner, name)

    def _mix_json(self, guild, name, entries, record):
        tracks = []
        metas = []
        for entry in entries:
            meta = mixer.cache.get(*_entry_keys(entry))
            metas.append(meta)
            track = huddle._playlist_track(entry)
            tracks.append({
                'title': track['title'], 'artist': track['artist'],
                'thumbnail': _thumbnail_from_url(entry.get('url'), entry.get('thumbnail')),
                'duration': entry.get('duration'),
                'bpm': round(meta['bpm']) if meta and meta.get('bpm') else None,
                'camelot': meta.get('camelot') if meta else None,
                'energy': meta.get('energy') if meta else None,
            })
        transitions = []
        for index in range(max(0, len(entries) - 1)):
            spec = mixer.normalize_spec(record['transitions'].get(_pair_key(entries, index)))
            resolved = None
            if metas[index] and metas[index + 1]:
                resolved = mixer.resolve_spec(spec, metas[index], metas[index + 1])
            transitions.append({'index': index, 'spec': spec, 'resolved': resolved})
        job = _mix_jobs.get((str(guild.id), name))
        return {
            'name': name,
            'enabled': bool(record.get('enabled')),
            'tracks': tracks,
            'transitions': transitions,
            'analysis': {
                'done': sum(1 for meta in metas if meta),
                'total': len(entries),
                'running': bool(job and not job.done()),
                'failed': [tracks[i]['title'] for i, entry in enumerate(entries)
                           if not metas[i] and _entry_keys(entry)[1] in _mix_failures],
            },
            'catalog': mixer.catalog(),
            'prep': _prep_json(guild.id, name, entries),
        }

    async def api_playlist_mix(self, request):
        guild = self._mix_target(request)
        name = (request.query.get('name') or '').strip()[:50]
        _data, entries, _owner, record = self._mix_playlist(request, guild, name)
        return web.json_response(self._mix_json(guild, name, entries, record))

    async def api_playlist_mix_action(self, request):
        guild = self._mix_target(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        name = (body.get('name') or '').strip()[:50]
        action = body.get('action')
        async with self._playlist_lock():
            data, entries, owner, record = self._mix_playlist(request, guild, name)
            if action in ('enable', 'disable'):
                record['enabled'] = action == 'enable'
                _save_playlist_mix(guild.id, owner, name, record)
                if record['enabled']:
                    self._start_mix_analysis(guild.id, name, entries)
            elif action == 'set':
                index = int(body.get('index', -1))
                if not 0 <= index < len(entries) - 1:
                    return web.json_response({'error': 'No such transition.'}, status=404)
                spec = mixer.normalize_spec(body.get('spec'))
                key = _pair_key(entries, index)
                if spec['preset'] == 'auto':
                    record['transitions'].pop(key, None)
                else:
                    record['transitions'][key] = spec
                _save_playlist_mix(guild.id, owner, name, record)
            elif action == 'analyze':
                self._start_mix_analysis(guild.id, name, entries)
            elif action in ('prepare', 'recompute'):
                if not stems.enabled():
                    return web.json_response({'error': 'Stem separation is not installed on this bot.'},
                                             status=409)
                key = (str(guild.id), name)
                job = _prep_jobs.get(key)
                if job and not job['task'].done():
                    if action == 'recompute':
                        job['task'].cancel()
                    else:
                        return web.json_response(self._mix_json(guild, name, entries, record))
                job = {'done': 0, 'total': len(entries), 'failed': [], 'force': action == 'recompute'}
                job['task'] = asyncio.ensure_future(_prepare_entries(
                    job, list(entries), _playlist_pin(guild.id, owner, name), force=job['force']))
                _prep_jobs[key] = job
            elif action == 'reorder':
                metas = [mixer.cache.get(*_entry_keys(entry)) for entry in entries]
                known = [i for i, meta in enumerate(metas) if meta]
                if len(known) < 3:
                    return web.json_response(
                        {'error': 'Analyse the playlist first so songs can be ordered by BPM and key.'},
                        status=409)
                order = [known[i] for i in mixer.smart_order([metas[i] for i in known])]
                order += [i for i in range(len(entries)) if i not in set(known)]
                reordered = [entries[i] for i in order]
                self.cog._bucket_for(data.setdefault(self.cog._guild_for(guild.id, owner), {}), owner)[name] = reordered
                self.cog._write_playlists(data)
                entries = reordered
            else:
                return web.json_response({'error': f'unknown mix action {action!r}'}, status=400)
        return web.json_response(self._mix_json(guild, name, entries, record))

    async def api_playlist_mix_preview(self, request):
        """An MP3 of one transition: 6 s before, the blend, 6 s after."""
        guild = self._mix_target(request)
        name = (request.query.get('name') or '').strip()[:50]
        index = int(request.query.get('index', -1))
        _data, entries, _owner, record = self._mix_playlist(request, guild, name)
        if not 0 <= index < len(entries) - 1:
            raise web.HTTPNotFound(text='No such transition.')
        spec = request.query.get('spec')
        try:
            spec = json.loads(spec) if spec else record['transitions'].get(_pair_key(entries, index))
        except ValueError:
            spec = None
        try:
            (out_src, out_meta), (in_src, in_meta) = await asyncio.gather(
                _entry_audio(entries[index]), _entry_audio(entries[index + 1]))
            plan = mixer.plan(out_meta, in_meta, spec, out_meta.get('duration'))
            if not plan:
                return web.json_response({'error': 'This transition is a straight cut.'}, status=409)
            loop = asyncio.get_running_loop()
            pcm = await loop.run_in_executor(None, mixer.render_preview, out_src, in_src, plan)
            process = await asyncio.create_subprocess_exec(
                'ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 's16le', '-ar', '48000',
                '-ac', '2', '-i', 'pipe:0', '-b:a', '160k', '-f', 'mp3', 'pipe:1',
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            mp3, _ = await process.communicate(pcm)
        except Exception as error:
            logger.warning(f'Mix preview failed: {error}', exc_info=True)
            return web.json_response({'error': f'Could not render the preview: {error}'}, status=502)
        return web.Response(body=mp3, content_type='audio/mpeg',
                            headers={'Cache-Control': 'no-store',
                                     'X-Mix-Preset': plan['spec']['preset'],
                                     'X-Mix-Bars': str(plan['spec']['bars'])})

    def _start_mix_analysis(self, guild_id, name, entries):
        key = (str(guild_id), name)
        job = _mix_jobs.get(key)
        if job and not job.done():
            return
        _mix_jobs[key] = asyncio.ensure_future(_analyze_entries(list(entries)))

    async def api_guilds(self, request):
        guilds = []
        allowed_guild_id = self._get_allowed_guild_id(request)
        if self.cog:
            for guild in sorted(self.bot.guilds, key=lambda g: g.name.lower()):
                if allowed_guild_id is not None and allowed_guild_id != guild.id:
                    continue
                player = self.cog.players.get(guild.id)
                vc = guild.voice_client
                guilds.append({
                    'id': str(guild.id),
                    'name': guild.name,
                    'icon': str(guild.icon.url) if guild.icon else None,
                    'connected': bool(vc and vc.is_connected()),
                    'playing': bool(vc and vc.is_playing()),
                    'title': player.current.title if player and player.current else None,
                })
        # Huddle voice rooms sit alongside the Discord guilds; a Huddle that is
        # offline simply contributes nothing.
        if allowed_guild_id is None:
            guilds.extend(await huddle.guild_entries())
        elif huddle.is_huddle_id(str(allowed_guild_id)):
            guilds.extend(entry for entry in await huddle.guild_entries()
                          if entry['id'] == allowed_guild_id)

        return web.json_response({
            'ready': self.bot.is_ready(),
            'guilds': guilds,
            'auth_required': bool(config.WEB_UI_PASSWORD) and allowed_guild_id is None
        })


    # ---------- DJ booth ----------

    async def dj_page(self, request):
        import dj_ui
        return web.Response(text=dj_ui.DJ_HTML, content_type='text/html',
                            headers={'Cache-Control': 'no-store'})

    def _dj_target(self, request):
        """(session key, Discord player or None for a Huddle room)."""
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            return requested, None
        guild, player = self._get_guild_and_player(request)
        return str(guild.id), player

    async def api_dj_state(self, request):
        key, _player = self._dj_target(request)
        session = dj.sessions.get(key)
        if not session:
            return web.json_response(dj.inactive_state())
        full = request.query.get('full') == '1'
        session.watched_at = time.monotonic()        # somebody has the booth open: what they do has to be heard at once
        state = session.state(full=full)
        if full:
            state['catalog'] = dj.catalog()
        return web.json_response(state)

    async def api_dj_action(self, request):
        key, player = self._dj_target(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        op = body.get('op')
        try:
            if op == 'start':
                auto = bool(body.get('auto', True))
                if player is None:
                    import huddle_voice
                    if not huddle_voice.MANAGER:
                        raise RuntimeError('Huddle voice publishing is not running on the bot.')
                    await huddle.room_state(key)  # KeyError for an unknown room
                    session = await dj.start_huddle(huddle.channel_id_from(key), auto=auto)
                else:
                    session = await dj.start_discord(player, auto=auto)
            elif op == 'club':
                if player is not None:
                    raise ValueError('The club is in Hoffle rooms.')
                session = await self._start_club(key, body.get('vibe'), body.get('mode'), body.get('station'))
            elif op == 'stop':
                session = dj.sessions.get(key)
                if session:
                    await session.stop()
                return web.json_response(dj.inactive_state())
            else:
                session = dj.sessions.get(key)
                if not session:
                    return web.json_response({'error': 'DJ mode is off. Start it first.'}, status=409)
                requester = self._acting_member(request, player.guild) if player else None
                await session.handle(body, requester)
        except KeyError:
            return web.json_response({'error': 'Huddle room not found.'}, status=404)
        except (ValueError, RuntimeError, TypeError) as error:
            return web.json_response({'error': str(error)}, status=400)
        state = session.state(full=bool(body.get('full')))
        if body.get('full'):
            state['catalog'] = dj.catalog()
        return web.json_response(state)

    async def api_dj_preview(self, request):
        """The mix editor's PREVIEW: a drawn mix played off air on a copy of the two decks, as an MP3."""
        key, _player = self._dj_target(request)
        session = dj.sessions.get(key)
        if not session:
            return web.json_response({'error': 'DJ mode is off. Start it first.'}, status=409)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        try:
            import mixes
            import subprocess
            mix = mixes.clean(body.get('mix'))
            with session.engine.lock:
                out, inn = session.mix_pair(body)
            loop = asyncio.get_running_loop()
            pcm, lead = await loop.run_in_executor(None, dj.preview_mix, out, inn, mix)

            def encode():
                return subprocess.run(
                    ['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 's16le', '-ar', str(dj.SR), '-ac', '2',
                     '-i', 'pipe:0', '-c:a', 'libmp3lame', '-b:a', '192k', '-f', 'mp3', 'pipe:1'],
                    input=pcm, capture_output=True, timeout=120).stdout
            audio = await loop.run_in_executor(None, encode)
            if not audio:
                raise RuntimeError('The preview could not be made.')
        except (ValueError, RuntimeError, TypeError) as error:
            return web.json_response({'error': str(error)}, status=400)
        return web.Response(body=audio, content_type='audio/mpeg',
                            headers={'Cache-Control': 'no-store', 'X-Mix-Lead': f'{lead:.3f}'})

    async def _refill_dj_queue(self, session, count=16):
        """Autoplay for a Hoffle room's DJ set (dj.refill): when its queue runs low, a shuffled handful of stemmed
        songs from the library that the set hasn't played and the queue doesn't hold. Real DJ then picks the one
        that fits best each time, as from any queue. Returns how many were queued."""
        library = await self._refresh_stems_library()
        items = session.crate.items()
        taken = [i.get('query') for i in items] + [i.get('title') for i in items] + sorted(session.played)
        if getattr(session, 'station', None):
            plays = await asyncio.to_thread(huddle.played, session.key, 250)
            heard = [value for play in plays for value in (play.get('url'), play.get('title'))]
            picks = station_entries(session.station, stems_playlist_entries(library, limit=None), taken, count,
                                    heard=heard)
        else:
            entries = autoplay_entries(stems_playlist_entries(library), getattr(session, 'vibe', 'club'))
            picks = club.night_entries(entries, taken, count=count)
        if not picks:
            return 0
        await huddle.play_many(session.key, picks, STEMS_PLAYLIST)
        return len(picks)

    async def _start_club(self, key, vibe=None, mode=None, station=None):
        """A night in a Hoffle room's club: the booth on air with Real DJ in club
        mode (or Auto DJ, mixing the queue in order) and stems on, and a
        shuffled handful of stemmed songs in the room's queue for it to pick
        from (unless the queue is well stocked already)."""
        import huddle_voice
        if not huddle_voice.MANAGER:
            raise RuntimeError('Huddle voice publishing is not running on the bot.')
        await huddle.room_state(key)  # KeyError for an unknown room
        channel_id = huddle.channel_id_from(key)
        session = await dj.start_huddle(channel_id, auto=True)
        auto_dj = mode == 'auto'
        await session.handle({'op': 'auto', 'mode': 'auto' if auto_dj else 'real', 'on': True,
                              'vibe': vibe if vibe in ('chill', 'club', 'hype') else 'club'})
        if stems.enabled() and not session.stems_on:
            session.set_stems(True)
        if station:
            # A night to a mood: the station sets the vibe and brings its own songs (no shuffled handful).
            await session.handle({'op': 'auto', 'station': station})
            session.station_fresh = False
            await session.refill_crate()
            return session
        room = huddle_voice.MANAGER.players.get(channel_id) or {}
        queued = [room.get('track')] + list(room.get('queue') or [])
        queued = [track for track in queued if track]
        if len(queued) < 8:
            names = [t.get('pageUrl') or t.get('query') for t in queued] + [t.get('title') for t in queued]
            picks = club.night_entries(stems_playlist_entries(await self._refresh_stems_library()), names)
            if picks:
                await huddle.play_many(key, picks, STEMS_PLAYLIST)
                session.notice = f'Queued {len(picks)} stemmed songs for tonight'
            elif not queued:
                session.notice = f"No stemmed songs yet: queue anything and {'Auto DJ' if auto_dj else 'Real DJ'} will play it"
        return session

    async def api_guild_state(self, request):
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            try:
                return web.json_response(await huddle.room_state(requested))
            except KeyError:
                raise web.HTTPNotFound(text='huddle room not found')
        guild, player = self._get_guild_and_player(request)
        return web.json_response(self._guild_state(guild, player))

    async def api_live(self, request):
        """Push changed player state to the dashboard without HTTP polling."""
        requested = request.query.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            return await self._huddle_live(request, requested)
        try:
            guild_id = int(request.query.get('guild_id', ''))
        except ValueError:
            raise web.HTTPBadRequest(text='bad guild id')
        allowed = self._get_allowed_guild_id(request)
        if allowed is not None and allowed != guild_id:
            raise web.HTTPForbidden(text='forbidden')
        guild = self.bot.get_guild(guild_id)
        if not guild or not self.cog:
            raise web.HTTPNotFound(text='guild not found')
        player = self.cog.get_player(guild)
        socket = web.WebSocketResponse(heartbeat=25)
        await socket.prepare(request)
        previous = None
        try:
            while not socket.closed:
                payload = self._guild_state(guild, player)
                encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'))
                if encoded != previous:
                    await socket.send_str(encoded)
                    previous = encoded
                try:
                    message = await socket.receive(timeout=0.8)
                    if message.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED,
                                        web.WSMsgType.ERROR):
                        break
                except asyncio.TimeoutError:
                    pass
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            await socket.close()
        return socket

    async def _huddle_live(self, request, guild_id):
        """Same live channel for Huddle rooms, fed by polling the Huddle hub."""
        socket = web.WebSocketResponse(heartbeat=25)
        await socket.prepare(request)
        previous = None
        try:
            while not socket.closed:
                try:
                    payload = await huddle.room_state(guild_id)
                except KeyError:
                    break
                except Exception:
                    payload = None
                if payload is not None:
                    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'))
                    if encoded != previous:
                        await socket.send_str(encoded)
                        previous = encoded
                try:
                    message = await socket.receive(timeout=1.0)
                    if message.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED,
                                        web.WSMsgType.ERROR):
                        break
                except asyncio.TimeoutError:
                    pass
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            await socket.close()
        return socket

    async def api_split_stems(self, request):
        """Split the playing song or a queued one into stems, without the DJ booth.

        Body: {"target": "current" | "queue", "index": n}. Uses the same queue as
        the "Stemmed songs" playlist; the song joins that playlist when ready.
        """
        if not stems.enabled():
            return web.json_response({'error': 'Stem separation is not installed on this bot.'}, status=409)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        target = body.get('target') or 'current'
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            import huddle_voice
            manager = huddle_voice.MANAGER
            player = (manager.players.get(huddle.channel_id_from(requested)) if manager else None) or {}
            if target == 'queue':
                queue = list(player.get('queue') or [])
                index = int(body.get('index', -1))
                track = queue[index] if 0 <= index < len(queue) else None
            else:
                track = player.get('track')
            if not track:
                return web.json_response({'error': 'That song is no longer there.'}, status=404)
            name = ' — '.join(x for x in (track.get('title'), track.get('artist')) if x) or 'Unknown'
            page = track.get('pageUrl') or ''
            entry = {'title': track.get('title') or 'Unknown',
                     'url': page or 'spotify:search:' + (track.get('query') or name),
                     'thumbnail': track.get('thumbnail'), 'source_type': 'huddle'}
        else:
            guild, player = self._get_guild_and_player(request)
            if target == 'queue':
                queue = list(player.queue)
                index = int(body.get('index', -1))
                song = queue[index] if 0 <= index < len(queue) else None
            else:
                song = player.current
            if not song:
                return web.json_response({'error': 'That song is no longer there.'}, status=404)
            entry = {'title': song.title, 'url': song.url, 'duration': song.duration,
                     'source_type': song.source_type,
                     'thumbnail': _thumbnail_from_url(song.url, song.thumbnail)}
        if (entry.get('url') or '').startswith(('http://', 'https://')) and not mixer.track_key(entry['url']):
            return web.json_response({'error': "That song can't be split."}, status=400)
        queued, ready = request_stems([entry])
        title = entry['title']
        if ready:
            message = f'{title} already has stems.'
        elif queued:
            waiting = max(0, _stem_queue.qsize() - 1) if _stem_queue else 0
            message = (f'Splitting {title} into stems' + (f' after {waiting} other songs' if waiting else '')
                       + f'. It shows up in {STEMS_PLAYLIST} when it is ready.')
        else:
            message = f'Already splitting {title}.'
        return web.json_response({'message': message})

    async def api_action(self, request):
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            try:
                body = await request.json()
            except Exception:
                raise web.HTTPBadRequest(text='invalid json')
            try:
                return web.json_response(await huddle.action(requested, body))
            except KeyError:
                raise web.HTTPNotFound(text='huddle room not found')
            except (ValueError, RuntimeError) as error:
                return web.json_response({'error': str(error)}, status=400)

        guild, player = self._get_guild_and_player(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        action = body.get('action')
        vc = guild.voice_client
        cog = self.cog

        try:
            if action == 'pause':
                if vc and vc.is_playing():
                    player.mark_paused()
                    vc.pause()
            elif action == 'resume':
                if vc and vc.is_paused():
                    player.mark_resumed()
                    vc.resume()
            elif action == 'skip':
                player.loop = False
                if vc:
                    player._end_reason = 'skip'
                    vc.stop()
            elif action == 'previous':
                history = list(player.history)
                previous = None
                if history:
                    if player.current and history[0].url == player.current.url:
                        previous = history[1] if len(history) > 1 else history[0]
                    else:
                        previous = history[0]
                if previous:
                    player.loop = False
                    player.queue.appendleft(previous)
                    player.clear_preloads()
                    if vc and (vc.is_playing() or vc.is_paused()):
                        player._end_reason = 'manual'
                        vc.stop()
                    elif vc:
                        await player.play_next()
            elif action == 'stop':
                for stopper in ('_stop_now_playing_task', '_stop_lyricsnow_task'):
                    fn = getattr(cog, stopper, None)
                    if fn:
                        fn(guild.id)
                player.queue.clear()
                player.current = None
                player.loop = False
                player.loop_queue = False
                player.pending_playlist = None
                player.web_playlist_name = None
                player.web_playlist_cover = None
                player.clear_preloads()
                player.cancel_autoplay_prefetch()
                player.reset_playback_clock()
                if vc:
                    player._end_reason = 'stop'
                    vc.stop()
            elif action == 'shuffle':
                import random
                queue_list = list(player.queue)
                random.shuffle(queue_list)
                from collections import deque
                player.queue = deque(queue_list)
                player.clear_preloads()
                asyncio.create_task(player.preload_next_song())
            elif action == 'clear':
                player.queue.clear()
                player.clear_preloads()
                player.schedule_idle_disconnect()
            elif action == 'volume':
                level = max(0, min(100, int(body.get('level', 50))))
                player.volume = level / 100
                if vc and vc.source:
                    vc.source.volume = player.volume
                cog.save_player_settings(player)
            elif action == 'loop':
                mode = body.get('mode', 'off')
                player.loop = mode == 'song'
                player.loop_queue = mode == 'queue'
                cog.save_player_settings(player)
            elif action == 'autoplay':
                player.autoplay = not player.autoplay
                if not player.autoplay:
                    player.radio = None         # the radio rides autoplay
                if player.autoplay:
                    player.schedule_autoplay_prefetch()
                else:
                    player.cancel_autoplay_prefetch()
                cog.save_player_settings(player)
            elif action == 'radio':
                raw = str(body.get('station') or 'off')
                station = None if raw.lower() == 'off' else stations.station_id(raw)
                cog.set_radio(player, station)
                if station and body.get('now') and vc and vc.is_connected():
                    # The web player's ▶ on a station: it plays now, in place of the queue, like a playlist.
                    player.queue.clear()
                    player.loop = player.loop_queue = False
                    player.clear_preloads()
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                    else:
                        await player.play_next()
                elif station and vc and vc.is_connected() and not vc.is_playing() and not vc.is_paused() \
                        and not player.queue:
                    await player.play_next()
            elif action == 'artist_diversity':
                cog.set_artist_diversity(player, not player.artist_diversity)
            elif action == 'vibe_match':
                player.vibe_match = not player.vibe_match
                cog.save_player_settings(player)
            elif action == 'filter':
                preset = body.get('preset', 'off')
                if preset not in ('off', 'bassboost', 'nightcore', 'slowed', '8d', 'karaoke'):
                    return web.json_response({'error': 'invalid filter preset'}, status=400)
                player.audio_filter = None if preset == 'off' else preset
                if player.karaoke_mode and preset != 'karaoke':
                    player.karaoke_mode = False
                    cog._stop_lyricsnow_task(guild.id)
                player.clear_preloads()
                cog.save_player_settings(player)
                if vc and (vc.is_playing() or vc.is_paused()) and player.current:
                    await player.seek_to(int(player.get_playback_position_seconds()))
            elif action == 'crossfade':
                seconds = max(0, min(10, int(body.get('seconds', 0))))
                player.crossfade_seconds = seconds
                player.clear_preloads()
                cog.save_player_settings(player)
            elif action == 'automix':
                player.automix_enabled = not player.automix_enabled
                player.clear_preloads()
                if player.automix_enabled:
                    player.schedule_automix()
                else:
                    player.cancel_automix()
                cog.save_player_settings(player)
            elif action == 'automix_blend':
                seconds = max(4, min(15, int(body.get('seconds', 8))))
                player.automix_blend_seconds = seconds
                cog.save_player_settings(player)
            elif action == 'karaoke':
                player.karaoke_mode = not player.karaoke_mode
                if player.karaoke_mode:
                    player.audio_filter = 'karaoke'
                else:
                    if player.audio_filter == 'karaoke':
                        player.audio_filter = None
                    cog._stop_lyricsnow_task(guild.id)
                player.clear_preloads()
                cog.save_player_settings(player)
                if vc and (vc.is_playing() or vc.is_paused()) and player.current:
                    await player.seek_to(int(player.get_playback_position_seconds()))
                    if player.karaoke_mode and player.last_message_channel:
                        await cog._start_lyricsnow_for_current(player)
            elif action == 'idle_disconnect':
                minutes = max(0, min(60, int(body.get('minutes', 5))))
                player.idle_disconnect_seconds = minutes * 60
                player.cancel_idle_disconnect()
                if minutes:
                    player.schedule_idle_disconnect()
                cog.save_player_settings(player)
            elif action == 'sleep_timer':
                minutes = max(0, min(480, int(body.get('minutes', 0))))
                task = player.sleep_timer_task
                if task and not task.done():
                    task.cancel()
                player.sleep_timer_task = None
                player.sleep_timer_ends_at = None
                if minutes:
                    if not vc or not vc.is_connected():
                        return web.json_response(
                            {'error': 'Bot must be in voice to start a sleep timer'}, status=409
                        )
                    player.sleep_timer_ends_at = time.time() + minutes * 60
                    player.sleep_timer_task = asyncio.create_task(
                        cog._run_sleep_timer(player, minutes)
                    )
            elif action == 'remove':
                index = int(body.get('index', -1))
                queue_list = list(player.queue)
                if 0 <= index < len(queue_list):
                    queue_list.pop(index)
                    from collections import deque
                    player.queue = deque(queue_list)
            elif action == 'top':
                index = int(body.get('index', -1))
                queue_list = list(player.queue)
                if 0 <= index < len(queue_list):
                    song = queue_list.pop(index)
                    queue_list.insert(0, song)
                    from collections import deque
                    player.queue = deque(queue_list)
                    player.clear_preloads()
            elif action == 'reorder':
                from collections import deque
                source = int(body.get('from', -1))
                target = int(body.get('to', -1))
                queue_list = list(player.queue)
                if not (0 <= source < len(queue_list) and 0 <= target < len(queue_list)):
                    return web.json_response({'error': 'That queue position no longer exists.'}, status=409)
                song = queue_list.pop(source)
                queue_list.insert(target, song)
                player.queue = deque(queue_list)
                player.clear_preloads()
            elif action == 'skipto':
                index = int(body.get('index', -1))
                if 0 <= index < len(player.queue) and vc:
                    for _ in range(index):
                        player.queue.popleft()
                    player.loop = False
                    player._end_reason = 'manual'
                    vc.stop()  # after_playing advances to the new queue head
            elif action == 'seek':
                seconds = body.get('seconds')
                if seconds is not None:
                    try:
                        seconds = int(seconds)
                        success = await player.seek_to(seconds)
                        if not success:
                            return web.json_response({'error': 'Seeking failed (only cached/downloaded songs support seeking)'}, status=400)
                    except Exception as e:
                        logger.error(f"Failed to seek: {e}")
                        return web.json_response({'error': str(e)}, status=400)
            else:
                return web.json_response({'error': f'unknown action {action!r}'}, status=400)
        except Exception as e:
            logger.error(f"Web action {action!r} failed for {guild.name}: {e}", exc_info=True)
            return web.json_response({'error': str(e)}, status=500)

        return web.json_response(self._guild_state(guild, player))

    async def api_play(self, request):
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            try:
                body = await request.json()
            except Exception:
                raise web.HTTPBadRequest(text='invalid json')
            query = (body.get('query') or '').strip()
            if not query:
                return web.json_response({'error': 'empty query'}, status=400)
            if albums.album_id(query) or re.search(r'spotify\.com/(?:intl-[a-z]+/)?album/|^spotify:album:', query):
                # A whole album in album order, as one action (plain /play keeps only the first song).
                try:
                    payload, _songs = await self.cog.album_collection(query, self.bot.user)
                    entries = [{'title': track.get('name') or track['title'],
                                'url': f"spotify:search:{track['search_query']}",
                                'artist': ', '.join(track.get('artists') or []),
                                'thumbnail': track.get('thumbnail'),
                                'duration': (track['duration_ms'] // 1000) if track.get('duration_ms') else None}
                               for track in payload['tracks']]
                    state = await huddle.play_many(
                        requested, entries, payload['name'], cover=payload.get('cover'),
                        next_up=bool(body.get('next')))
                except KeyError:
                    raise web.HTTPNotFound(text='huddle room not found')
                except (albums.AlbumError, ValueError) as error:
                    return web.json_response({'error': str(error)}, status=502)
                except RuntimeError as error:
                    return web.json_response({'error': str(error)}, status=502)
                return web.json_response({
                    'ok': True, 'added': len(entries), 'first_title': payload['name'], 'state': state})
            try:
                state = await huddle.play(requested, query)
            except KeyError:
                raise web.HTTPNotFound(text='huddle room not found')
            except RuntimeError as error:
                return web.json_response({'error': str(error)}, status=502)
            title = state['current']['title'] if state.get('current') else query
            return web.json_response({'ok': True, 'first_title': title, 'state': state})

        guild, player = self._get_guild_and_player(request)
        cog = self.cog
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        query = (body.get('query') or '').strip()
        if not query:
            return web.json_response({'error': 'empty query'}, status=400)

        vc = guild.voice_client
        if not vc or not vc.is_connected():
            return web.json_response(
                {'error': 'Bot is not in a voice channel. Use /join in Discord first.'},
                status=409,
            )

        requester = self._acting_member(request, guild)
        songs = []
        try:
            if albums.album_id(query):
                _album, songs = await cog.album_collection(query, requester)
            elif 'spotify.com' in query or query.startswith('spotify:'):
                if 'playlist' in query or 'album' in query:
                    songs, _total = await cog.process_spotify_playlist_fast(query, requester)
                else:
                    songs = await cog.process_spotify(query, requester)
            elif 'list=' in query:
                songs, _total = await cog.process_youtube_playlist_fast(query, requester)
            else:
                song = await cog.process_youtube(query, requester)
                if song:
                    songs = [song]
        except Exception as e:
            logger.error(f"Web play failed for {query!r}: {e}", exc_info=True)
            return web.json_response({'error': str(e)}, status=500)

        if not songs:
            return web.json_response({'error': 'No results found for that query.'}, status=404)

        player.web_playlist_name = None
        player.web_playlist_cover = None
        if not player.last_message_channel:
            # Voice-channel text chat: guarantees now-playing updates land
            # somewhere even when playback was started purely from the web
            player.last_message_channel = vc.channel

        if body.get('next'):
            for song in reversed(songs):
                player.queue.appendleft(song)
        else:
            for song in songs:
                player.queue.append(song)

        started = False
        if not vc.is_playing() and not vc.is_paused():
            await player.play_next()
            started = True

        return web.json_response({
            'added': len(songs),
            'started': started,
            'first_title': songs[0].title,
            'state': self._guild_state(guild, player),
        })

    async def api_huddle_resolve(self, request):
        """Run Huddle queries through the exact resolver used by /play.

        Huddle owns the WebRTC output, but source matching (Spotify, YouTube
        playlists, local-library preference and metadata) remains MusicCog's
        job.  The returned URLs are then converted to browser-safe streams by
        Huddle's small audio helper.
        """
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        query = (body.get('query') or '').strip()
        # Spotify imports store "spotify:search:<title artist>" placeholders;
        # those are plain searches, not Spotify links.
        if query.startswith('spotify:search:'):
            query = query[len('spotify:search:'):].strip()
        if not query:
            return web.json_response({'error': 'empty query'}, status=400)

        guild = next((item for item in self.bot.guilds if item.me), None)
        if not guild:
            return web.json_response(
                {'error': 'The music bot is not connected to Discord yet.'},
                status=503,
            )
        requester = guild.me
        songs = []
        try:
            if albums.album_id(query):
                _album, songs = await self.cog.album_collection(query, requester)
            elif 'spotify.com' in query or query.startswith('spotify:'):
                if 'playlist' in query or 'album' in query:
                    songs, _total = await self.cog.process_spotify_playlist_fast(
                        query, requester)
                else:
                    songs = await self.cog.process_spotify(query, requester)
            elif 'list=' in query:
                songs, _total = await self.cog.process_youtube_playlist_fast(
                    query, requester)
            else:
                song = await self.bot.loop.run_in_executor(
                    None, self.cog._local_song_for_query, query, requester)
                if not song:
                    song = await self.bot.loop.run_in_executor(
                        None, self.cog._download_for_link, query, requester)
                if not song:
                    song = await self.cog.process_youtube(query, requester)
                if song:
                    songs = [song]
        except Exception as error:
            logger.error("Huddle resolve failed for %r: %s",
                         query, error, exc_info=True)
            return web.json_response({'error': str(error)}, status=500)

        if not songs:
            return web.json_response(
                {'error': 'No results found for that query.'}, status=404)

        def song_key(url):
            # Camelot, from AutoMix's analysis: Hoffle's singing voice tunes to it.
            key = mixer.track_key(url) if url else None
            return (mixer.cache.get(key) or {}).get('camelot') if key else None

        def duration_seconds(value):
            if isinstance(value, (int, float)):
                return value
            parts = str(value or '').split(':')
            try:
                return sum(int(part) * (60 ** index)
                           for index, part in enumerate(reversed(parts)))
            except (TypeError, ValueError):
                return None

        def download_id(song):
            if song.source_type == 'local':
                return huddle.library_video_id(song.url)
            return self.cog.downloaded_video_id(song.url)

        def described(song, video_id):
            # A song on our disk goes by its YouTube link: Hoffle never sees the
            # path, and `library` tells it no stream is needed.
            link = f'https://www.youtube.com/watch?v={video_id}' if video_id else song.url
            cover = f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg' if video_id else None
            return {
                'title': song.title,
                'artist': getattr(song, 'artist', None),
                'duration': duration_seconds(song.duration),
                'thumbnail': song.thumbnail or cover,
                'page_url': link,
                'source_type': song.source_type,
                'key': song_key(link),
                'library': video_id,
                # Lazy Spotify entries use this form; yt-dlp needs the search
                # text rather than the pseudo URL.
                'resolve_query': (
                    link.replace('spotify:search:', '', 1)
                    if str(link).startswith('spotify:search:')
                    else link
                ),
            }

        songs = songs[:50]
        # Off the loop: a miss can rescan the library on disk.
        ids = await self.bot.loop.run_in_executor(None, lambda: [download_id(song) for song in songs])
        return web.json_response({'tracks': [described(song, video_id) for song, video_id in zip(songs, ids)]})

    async def api_lyrics(self, request):
        if huddle.is_huddle_id(request.match_info.get('guild_id', '')):
            # Synced lyrics come from the Discord-side player for now.
            return web.json_response({'track': None, 'artist': None, 'lines': []})
        guild, player = self._get_guild_and_player(request)
        if not player.current:
            return web.json_response({'track': None, 'artist': None, 'lines': []})
            
        cog = self.cog
        song_title = player.current.title
        song_artists = cog._lyrics_artist_candidates_for_song(player.current) \
            if hasattr(cog, '_lyrics_artist_candidates_for_song') else [player.current.artist]
        song_artists = [artist for artist in song_artists if artist]
        cache_key = f'{"|".join(artist.casefold() for artist in song_artists)}|{song_title}'
        
        # Check cache
        if cache_key in self.lyrics_cache:
            return web.json_response(self.lyrics_cache[cache_key])
            
        # Fetch synced lyrics
        lyrics_data = await cog._fetch_synced_lyrics_for_song(player.current) \
            if hasattr(cog, '_fetch_synced_lyrics_for_song') else None
                    
        if not lyrics_data:
            # Store empty result in cache to avoid spamming lrclib for unfound tracks
            self.lyrics_cache[cache_key] = {
                'track': song_title,
                'artist': ', '.join(song_artists) or 'Unknown', 'lines': []}
            return web.json_response(self.lyrics_cache[cache_key])
            
        # Cache and return
        res = {
            'track': lyrics_data.get('track'),
            'artist': (cog._format_artist_display(lyrics_data.get('artist'))
                       if hasattr(cog, '_format_artist_display')
                       else lyrics_data.get('artist')),
            'lines': lyrics_data.get('lines'), # list of [timestamp, text]
            'loose': bool(lyrics_data.get('loose')),
        }
        self.lyrics_cache[cache_key] = res
        return web.json_response(res)

    async def api_autocomplete(self, request):
        query = request.query.get('q', '').strip()
        suggestions = await asyncio.get_event_loop().run_in_executor(None, get_autocomplete_suggestions, query)
        return web.json_response(suggestions)

    def _playlist_json(self, guild_id, user_id, actor=(None, False)):
        """The acting user's playlists (own + guild-shared, own shadows shared)."""
        cog = self.cog
        all_lists = cog._read_playlists()
        all_meta = cog._read_playlist_meta()
        guild_data = all_lists.get(str(guild_id), {})
        meta = all_meta.get(str(guild_id), {})
        own = guild_data.get('users', {}).get(str(user_id), {}) if user_id else {}
        shared = guild_data.get('shared', {})
        everywhere = all_lists.get(cog.GLOBAL_GUILD, {}).get('shared', {})
        hoffle_room = huddle.is_huddle_id(str(guild_id))
        creators = _playlist_creators(guild_id) if hoffle_room else {}

        def track_json(entry):
            return {
                'title': entry.get('title', 'Unknown'),
                'duration': entry.get('duration', 'Unknown'),
                'thumbnail': _thumbnail_from_url(entry.get('url'), entry.get('thumbnail')),
                'source_type': entry.get('source_type', 'youtube'),
            }

        def playlist_json(name, entries, owner_key, is_shared):
            source = all_meta.get(cog.GLOBAL_GUILD, {}) if owner_key == 'global' else meta
            custom = cog._bucket_for(source, owner_key).get(name) if source else None
            return {
                'name': name,
                'count': len(entries),
                'cover': custom or next(
                    (_thumbnail_from_url(entry.get('url'), entry.get('thumbnail')) for entry in entries
                     if _thumbnail_from_url(entry.get('url'), entry.get('thumbnail'))), None),
                'custom_cover': bool(custom),
                'shared': is_shared,
                'everywhere': owner_key == 'global',
                'can_edit': not hoffle_room or _may_change_playlist(creators, owner_key, name, actor),
                'tracks': [track_json(entry) for entry in entries[:200]],
            }

        items = {name: playlist_json(name, entries, 'global', True) for name, entries in everywhere.items()}
        items.update({name: playlist_json(name, entries, 'shared', True) for name, entries in shared.items()})
        items.update({name: playlist_json(name, entries, str(user_id), False) for name, entries in own.items()})
        result = [items[name] for name in sorted(items, key=str.lower) if name != STEMS_PLAYLIST]
        stem_entries = stems_playlist_entries(self._stems_library)
        pending = [dict(request) for request in _stem_requests.values()]
        if stem_entries or pending or stems.enabled():
            result.insert(0, {
                'name': STEMS_PLAYLIST,
                'count': len(stem_entries),
                'cover': stem_entries[0]['thumbnail'] if stem_entries else None,
                'custom_cover': False,
                'shared': True,
                'auto': 'stems',
                'description': 'every song split into vocals, drums and bass for karaoke and the DJ booth, '
                               'most recently used first',
                'tracks': [dict(track_json(entry), karaoke=entry['karaoke']) for entry in stem_entries],
                'pending': pending,
            })
            for offset, mix in enumerate(self._stem_mixes, 1):
                entries = stem_mix_entries(mix)
                result.insert(offset, {
                    'name': mix['name'],
                    'count': len(entries),
                    'cover': entries[0]['thumbnail'] if entries else None,
                    'custom_cover': False,
                    'shared': True,
                    'auto': 'mix',
                    'description': mix['description'] + ' Made from your stems, new every day.',
                    'tracks': [dict(track_json(entry), karaoke=entry['karaoke'], stems=entry['stems'])
                               for entry in entries],
                })
        return result

    #: Last read of stems.library(); refreshed off the event loop (it reads
    #: every stems file header, which takes seconds on a cold disk).
    _stems_library = []

    #: The day's stem mixes, and what they were built from (rebuilt when the
    #: library changes, the day turns, or every 10 minutes).
    _stem_mixes = []
    _stem_mixes_for = None

    async def _refresh_stems_library(self):
        loop = asyncio.get_running_loop()
        try:
            self._stems_library = await loop.run_in_executor(None, stems.library)
        except Exception:
            logger.warning('Could not read the stems library', exc_info=True)
        stamp = (len(self._stems_library), time.strftime('%Y-%m-%d'), int(time.time() // 600))
        if stamp != self._stem_mixes_for:
            self._stem_mixes_for = stamp
            try:
                library = self._stems_library
                self._stem_mixes = await loop.run_in_executor(
                    None, lambda: stem_mixes.build(stem_mix_pool(library)))
                # Songs a mix borrowed without stems get separated in the background.
                missing = [entry for mix in self._stem_mixes for entry in stem_mix_entries(mix)
                           if entry['stems'] == 'pending']
                if missing and stems.enabled():
                    request_stems(missing, background=True)
            except Exception:
                logger.warning('Could not build the stem mixes', exc_info=True)
        return self._stems_library

    async def api_library_songs(self, request):
        """Downloaded songs matching ?q=, for the admin panel's song library."""
        query = (request.query.get('q') or '').strip()[:100]
        loop = asyncio.get_running_loop()
        songs = await loop.run_in_executor(None, songlib.search, query)
        return web.json_response({'songs': songs})

    async def api_library_delete(self, request):
        """Delete a song's file, stems and analysis so the next play starts from scratch."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        vid = str(body.get('id') or '').strip()
        for session in list(dj.sessions.values()):
            try:
                for deck in session.engine.decks.values():
                    if deck.playing and f'yt:{vid}' in (deck.info.get('keys') or []):
                        return web.json_response({'error': 'That song is playing in the DJ booth right now.'}, status=409)
            except Exception:
                continue
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, songlib.delete, vid)
        except ValueError as error:
            return web.json_response({'error': str(error)}, status=400)
        except LookupError as error:
            return web.json_response({'error': str(error)}, status=404)
        except Exception as error:
            logger.warning('Could not delete song %s', vid, exc_info=True)
            return web.json_response({'error': str(error)}, status=500)
        return web.json_response(result)

    async def api_stems_status(self, request):
        """What the stem separator is doing: the song in progress with its
        percent, how many are waiting, and how many were made this session."""
        data = stems.status() if stems.enabled() else {'current': None, 'finished': 0, 'failed': 0,
                                                      'average_seconds': None, 'library': 0}
        queued = [r['title'] for r in _stem_requests.values() if r['status'] == 'queued']
        preps = [{'name': key[1], 'done': job['done'], 'total': job['total']}
                 for key, job in _prep_jobs.items() if not job['task'].done()]
        running = 1 if data['current'] else 0
        waiting = len(queued) + sum(max(0, p['total'] - p['done']) for p in preps) - running
        data.update(
            enabled=stems.enabled(),
            queued=queued[:8],
            preps=preps,
            waiting=max(0, waiting),
            failed_titles=[r['title'] for r in _stem_requests.values() if r['status'] == 'failed'][:5],
        )
        avg = data.get('average_seconds')
        data['eta_all'] = round(avg * (data['waiting'] + running)) if avg and (data['waiting'] or running) else None
        return web.json_response(data)

    async def api_lyrics_search(self, request):
        """Lyrics for an arbitrary track, so Huddle rooms can show them too.

        With ?key= (the track's page URL and query, as many as it has) and stems for
        that song, the answer also carries "words": per line, when each word is sung
        (words.py), once Oracle has timed them; until then this asks for them."""
        response = await self._lyrics_search_answer(request)
        keys = [mixer.track_key(k) for k in request.query.getall('key', [])[:4]]
        keys = [k for k in keys if k]
        if response.status != 200 or not keys:
            return response
        try:
            data = json.loads(response.body)
            lines = data.get('lines') or []
            if not lines:
                return response
            loop = asyncio.get_running_loop()
            digest = await loop.run_in_executor(None, stems.lookup, keys)
            timed = await loop.run_in_executor(None, words.for_lines, digest, lines) if digest else None
            if not timed:
                # Another upload's words, shifted onto this one (words.py "twins": found by words-sync, or
                # borrowed by hand in the player); "words_from" lets the player say so and save a timing.
                timed = await loop.run_in_executor(None, words.twin_lines, keys, lines)
                if timed:
                    data['words_from'] = await loop.run_in_executor(None, words.twin_info, keys)
            if not timed:
                if digest:
                    await loop.run_in_executor(None, words.want, digest, lines, data.get('source'),
                                               data.get('track'))
                else:
                    await loop.run_in_executor(None, words.want_twin, keys, lines, data.get('track'),
                                               request.query.get('duration'))
                return response
            data['words'] = timed
            return web.json_response(data)
        except Exception:
            logger.warning('Could not add timed words to the lyrics', exc_info=True)
        return response

    async def api_words(self, request):
        """Borrowing another version's timed words in Hoffle's music player (words.py):
        {"action": "donors" | "borrow" | "shift" | "confirm" | "clear", "keys": [page URL, query], "lines": [[at, text]],
         "from": <hash> (borrow), "delta": seconds (shift), "by": who}."""
        if not self._authorized_admin(request):
            return web.json_response({'error': 'admin password required'}, status=403)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        keys = [k for k in (mixer.track_key(str(x)) for x in (body.get('keys') or [])[:4] if x) if k]
        lines = [[float(line[0]) if line[0] is not None else None, str(line[1])[:300]]
                 for line in (body.get('lines') or [])[:400]
                 if isinstance(line, (list, tuple)) and len(line) == 2]
        by = str(body.get('by') or '')[:80] or None
        action = body.get('action')
        loop = asyncio.get_running_loop()
        try:
            if action == 'donors':
                found = await loop.run_in_executor(None, words.donors, lines)
                return web.json_response({'donors': found})
            if action == 'borrow':
                timed = await loop.run_in_executor(None, words.borrow, keys, lines, str(body.get('from') or ''), by)
                info = await loop.run_in_executor(None, words.twin_info, keys)
                logger.info('Words for %s borrowed from %s by %s', keys, body.get('from'), by)
                return web.json_response({'words': timed, 'words_from': info})
            if action == 'shift':
                shift = await loop.run_in_executor(None, words.reshift, keys, float(body.get('delta') or 0), by)
                return web.json_response({'shift': shift})
            if action == 'confirm':
                await loop.run_in_executor(None, words.confirm, keys, by)
                return web.json_response({'confirmed': True})
            if action == 'clear':
                cleared = await loop.run_in_executor(None, words.unborrow, keys)
                return web.json_response({'cleared': cleared})
        except (ValueError, TypeError) as error:
            return web.json_response({'error': str(error)}, status=400)
        return web.json_response({'error': 'Unknown action.'}, status=400)

    async def _lyrics_search_answer(self, request):
        query = (request.query.get('q') or '').strip()[:200]
        if not query:
            return web.json_response({'error': 'give a track name'}, status=400)
        artist = (request.query.get('artist') or '').strip()[:120] or None
        try:
            duration = int(float(request.query.get('duration') or 0)) or None
        except ValueError:
            duration = None

        cog = self.cog
        if not cog:
            return web.json_response({'track': None, 'lines': [], 'lyrics': None})
        started = time.time()

        # Someone in this Hoffle server picked the right lyrics by hand: those win.
        if self._authorized_admin(request):
            pick = self._lyrics_pick(cog, request.query.get('pick_scope'), query, artist)
            if pick:
                return web.json_response(self._picked_json(pick))

        # Musixmatch spends requests from a small monthly plan, so only Hoffle's
        # /lyricsnow for the song that is playing asks it (musixmatch=1), and
        # only Hoffle's master-password session may: dashboard invite links
        # reach this endpoint too. musixmatch=cached (Hoffle's music player)
        # reads what Musixmatch already answered and never sends a request.
        mode = request.query.get('musixmatch')
        mxm = self.musixmatch() if (mode in ('1', 'cached')
                                    and self._authorized_admin(request)) else None
        terms = cog._musixmatch_terms(query, artist) if mxm else None
        found, checked = None, False
        if mxm:
            found, checked = mxm.cached(*terms, duration)
            if found and found['lines']:
                return web.json_response(self._musixmatch_json(cog, terms, found))

        if request.query.get('cached_only') == '1':
            # Hoffle's music player on a new song: only lyrics already saved,
            # nothing is looked up until someone presses "Search for lyrics".
            saved = cog._cached_synced_lyrics(query, artist)
            if saved:
                return web.json_response({
                    'track': saved.get('track'),
                    'artist': saved.get('artist'),
                    'lines': saved.get('lines') or [],
                    'synced': True,
                    'loose': bool(saved.get('loose')),
                    **_lyrics_source('lrclib', saved.get('track'), saved.get('artist'), saved.get('lrclib_id')),
                })
            if found and found.get('lyrics'):
                return web.json_response(dict(self._musixmatch_json(cog, terms, found),
                                              musixmatch_checked=checked))
            return web.json_response({'track': None, 'lines': [], 'lyrics': None,
                                      'musixmatch_checked': checked})

        # Only Huddle's /lyrics and /lyricsnow call this, so a person is asking:
        # look again even if the play-time prefetch missed a few minutes ago.
        synced = await cog._fetch_synced_lyrics(query, artist, duration, fresh=True)
        if synced:
            return web.json_response({
                'track': synced.get('track'),
                'artist': synced.get('artist'),
                'lines': synced.get('lines') or [],
                'synced': True,
                'loose': bool(synced.get('loose')),
                **_lyrics_source('lrclib', synced.get('track'), synced.get('artist'), synced.get('lrclib_id')),
            })

        if mxm and mode == '1' and float(getattr(cog, '_lrclib_failed_at', 0) or 0) >= started:
            # lrclib did not answer just now: a Musixmatch request could be
            # spent on a song lrclib has. Say so; asking again soon is free.
            return web.json_response({'track': None, 'lines': [], 'lyrics': None,
                                      'lrclib_down': True, 'musixmatch_checked': checked})
        if mxm and mode == '1':
            found = await mxm.lookup(*terms, duration)
            checked = True
            if found and found['lines']:
                return web.json_response(self._musixmatch_json(cog, terms, found))

        plain = await cog._fetch_lyrics(query, artist, duration)
        if not plain and found and found.get('lyrics'):
            return web.json_response(dict(self._musixmatch_json(cog, terms, found),
                                          musixmatch_checked=checked))
        if not plain:
            return web.json_response({'track': None, 'lines': [], 'lyrics': None,
                                      'musixmatch_checked': checked})
        return web.json_response({
            'track': plain.get('track'),
            'artist': plain.get('artist'),
            'lines': [],
            'lyrics': plain.get('lyrics'),
            'synced': False,
            'loose': bool(plain.get('loose')),
            'musixmatch_checked': checked,
            **_lyrics_source('lrclib', plain.get('track'), plain.get('artist'), plain.get('lrclib_id')),
        })

    def _lyrics_pick_path(self, cog, scope, query, artist):
        track, artist = cog._lyrics_search_context(query, artist)
        name = os.path.basename(cog._get_lyrics_cache_path(track, artist))
        return os.path.join(LYRICS_PICKS_DIR, _pick_scope(scope), name)

    def _lyrics_pick(self, cog, scope, query, artist):
        pick = load_json(self._lyrics_pick_path(cog, scope, query, artist), None, logger)
        return pick if isinstance(pick, dict) and (pick.get('lines') or pick.get('lyrics')) else None

    @staticmethod
    def _picked_json(pick):
        lines = pick.get('lines') or []
        source = 'musixmatch' if pick.get('source') == 'musixmatch' else 'lrclib'
        return {
            'track': pick.get('track'),
            'artist': pick.get('artist'),
            'lines': lines,
            'lyrics': None if lines else pick.get('lyrics'),
            'synced': bool(lines),
            'loose': False,
            'picked': True,
            **_lyrics_source(source, pick.get('track'), pick.get('artist'), pick.get('lrclib_id')),
        }

    @staticmethod
    def _picker_terms(cog, title, artist, text):
        """What to ask Musixmatch from the picker: "Artist - Song" typed in its
        search box, else the playing song's own title."""
        if text and re.search(r'\s[-–—]\s', text):
            return cog._musixmatch_terms(text, None)
        return cog._musixmatch_terms(title, artist)

    def _musixmatch_offer(self, cog, terms, duration, found, answered):
        """The picker's Musixmatch box: what would be asked, and its answer if it has one."""
        mxm = self.musixmatch()
        candidate = None
        if found:
            words = [text for _, text in found.get('lines') or [] if text and text != '♪'] or [
                line.strip() for line in (found.get('lyrics') or '').splitlines() if line.strip()]
            candidate = {
                'track': found.get('track') or terms[0],
                'artist': found.get('artist') or terms[1] or '',
                'duration': int(found['length']) if found.get('length') else None,
                'synced': bool(found.get('lines')),
                'snippet': words[:3],
                'url': _lyrics_source('musixmatch', found.get('track') or terms[0],
                                      found.get('artist') or terms[1])['source_url'],
            }
        return {'track': terms[0], 'artist': terms[1], 'answered': bool(answered),
                'candidate': candidate, 'left': mxm.left() if mxm.api_key else 0}

    async def api_lyrics_candidates(self, request):
        """Songs on lrclib that could be the one playing, with a few lines of
        each, for Hoffle's "Wrong lyrics?" picker. lrclib is free; Musixmatch
        is never asked here."""
        if not self._authorized_admin(request):
            return web.json_response({'error': 'admin password required'}, status=403)
        cog = self.cog
        if not cog:
            return web.json_response({'error': 'The music bot is starting.'}, status=503)
        title = (request.query.get('title') or '').strip()[:200]
        artist = (request.query.get('artist') or '').strip()[:120] or None
        text = (request.query.get('q') or '').strip()[:200]
        if not text and title:
            track, who = cog._musixmatch_terms(title, artist)
            text = f'{who} {track}'.strip() if who else track
        if not text:
            return web.json_response({'query': '', 'candidates': []})
        try:
            duration = int(float(request.query.get('duration') or 0)) or None
        except ValueError:
            duration = None
        data = await cog._lrclib_search(text)
        if data is None:
            return web.json_response({'error': 'lrclib could not be reached. Try again in a moment.'}, status=502)

        def off_length(item):
            try:
                return bool(duration) and abs(float(item.get('duration') or 0) - duration) > 15
            except (TypeError, ValueError):
                return True

        # lrclib's own order is its relevance; synced ones and ones about as
        # long as the playing song come first.
        ranked = sorted(data, key=lambda item: (not item.get('syncedLyrics'), off_length(item)))
        candidates, seen = [], set()
        for item in ranked:
            if not isinstance(item, dict) or not item.get('id'):
                continue
            words = [text for _, text in cog._parse_synced_lyrics(item.get('syncedLyrics') or '')]
            if not words:
                words = [line.strip() for line in (item.get('plainLyrics') or '').splitlines()]
            words = [line for line in words if line and line != '♪']
            if not words:
                continue
            key = ((item.get('artistName') or '').casefold(), (item.get('trackName') or '').casefold(),
                   words[0].casefold(), bool(item.get('syncedLyrics')))
            if key in seen:      # the same lyrics uploaded again
                continue
            seen.add(key)
            try:
                length = int(float(item['duration'])) if item.get('duration') else None
            except (TypeError, ValueError):
                length = None
            candidates.append({
                'id': int(item['id']),
                'track': item.get('trackName') or '',
                'artist': cog._format_artist_display(item.get('artistName') or ''),
                'album': item.get('albumName') or None,
                'duration': length,
                'synced': bool(item.get('syncedLyrics')),
                'snippet': words[:3],
                'url': f"https://lrclib.net/tracks/{int(item['id'])}",
            })
            if len(candidates) >= 5:
                break
        terms = self._picker_terms(cog, title, artist, request.query.get('q'))
        found, answered = self.musixmatch().cached(*terms, duration) if terms[0] else (None, True)
        return web.json_response({
            'query': text,
            'candidates': candidates,
            'musixmatch': self._musixmatch_offer(cog, terms, duration, found, answered) if terms[0] else None,
        })

    async def api_lyrics_ask_musixmatch(self, request):
        """The picker's "Ask Musixmatch": someone asking on purpose, so it may
        spend one request (never twice for a song: every answer is kept)."""
        if not self._authorized_admin(request):
            return web.json_response({'error': 'admin password required'}, status=403)
        cog = self.cog
        if not cog:
            return web.json_response({'error': 'The music bot is starting.'}, status=503)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        title = str(body.get('title') or '').strip()[:200]
        artist = str(body.get('artist') or '').strip()[:120] or None
        try:
            duration = int(float(body.get('duration') or 0)) or None
        except (TypeError, ValueError):
            duration = None
        terms = self._picker_terms(cog, title, artist, str(body.get('q') or '').strip()[:200])
        if not terms[0]:
            return web.json_response({'error': 'Which song?'}, status=400)
        found = await self.musixmatch().lookup(*terms, duration)
        _found, answered = self.musixmatch().cached(*terms, duration)
        return web.json_response({'musixmatch': self._musixmatch_offer(cog, terms, duration, found, answered)})

    async def api_lyrics_pick(self, request):
        """Save (or with no lrclib_id, forget) the lyrics someone picked by hand
        for a song in one Hoffle server."""
        if not self._authorized_admin(request):
            return web.json_response({'error': 'admin password required'}, status=403)
        cog = self.cog
        if not cog:
            return web.json_response({'error': 'The music bot is starting.'}, status=503)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')
        title = str(body.get('title') or '').strip()[:200]
        artist = str(body.get('artist') or '').strip()[:120] or None
        if not title:
            return web.json_response({'error': 'Which song?'}, status=400)
        path = self._lyrics_pick_path(cog, body.get('scope'), title, artist)
        chosen = body.get('musixmatch')
        if isinstance(chosen, dict) and chosen.get('track'):
            try:
                duration = int(float(body.get('duration') or 0)) or None
            except (TypeError, ValueError):
                duration = None
            found, _known = self.musixmatch().cached(
                str(chosen['track'])[:200], str(chosen.get('artist') or '')[:120] or None, duration)
            if not found:
                return web.json_response({'error': 'Ask Musixmatch first.'}, status=409)
            pick = {
                'track': found.get('track') or chosen['track'],
                'artist': found.get('artist') or chosen.get('artist') or '',
                'lines': found.get('lines') or [],
                'lyrics': '' if found.get('lines') else found.get('lyrics') or '',
                'source': 'musixmatch',
                'picked_by': str(body.get('by') or '')[:80],
                'picked_at': time.time(),
            }
            await asyncio.to_thread(save_json, path, pick, logger)
            return web.json_response(self._picked_json(pick))
        if not body.get('lrclib_id'):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            return web.json_response({'cleared': True})
        try:
            lrclib_id = int(body['lrclib_id'])
        except (TypeError, ValueError):
            return web.json_response({'error': 'Pick lyrics from the list.'}, status=400)
        item = await cog._lrclib_get(lrclib_id)
        if not item:
            return web.json_response({'error': 'lrclib does not have those lyrics any more.'}, status=404)
        lines = [list(line) for line in cog._parse_synced_lyrics(item.get('syncedLyrics') or '')]
        plain = (item.get('plainLyrics') or re.sub(
            r'^\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]\s*', '', item.get('syncedLyrics') or '', flags=re.MULTILINE)).strip()
        if not lines and not plain:
            return web.json_response({'error': 'Those lyrics are empty.'}, status=404)
        pick = {
            'track': item.get('trackName') or title,
            'artist': cog._format_artist_display(item.get('artistName') or ''),
            'lines': lines,
            'lyrics': '' if lines else plain,
            'lrclib_id': lrclib_id,
            'picked_by': str(body.get('by') or '')[:80],
            'picked_at': time.time(),
        }
        await asyncio.to_thread(save_json, path, pick, logger)
        return web.json_response(self._picked_json(pick))

    async def api_albums(self, request):
        """Albums matching a name, for Hoffle's player and this page's search.

        Each carries `url`, a link /play (api_play, api_huddle_resolve) and
        /api/huddle/album expand to the whole album in album order.  Answers
        are kept ten minutes."""
        query = re.sub(r'\s+', ' ', request.query.get('q') or '').strip()[:200]
        if not query:
            return web.json_response({'results': []})
        key = query.casefold()
        cached = self._album_cache.get(key)
        if cached and time.monotonic() - cached[0] < 600:
            return web.json_response({'results': cached[1]})
        try:
            # Hoffle shows songs and albums together: a slow catalogue must not hold up the songs.
            results = await asyncio.wait_for(albums.search_albums(query), timeout=6)
        except (albums.AlbumError, asyncio.TimeoutError) as error:
            logger.warning('Album search failed for %r: %s', query, error)
            return web.json_response(
                {'error': 'Album search is not answering right now. Try again in a moment.'}, status=502)
        if len(self._album_cache) > 200:
            self._album_cache.clear()
        self._album_cache[key] = (time.monotonic(), results)
        return web.json_response({'results': results})

    async def api_huddle_album(self, request):
        """Every song of one album, in album order, as queue placeholders.

        `ref` is a Deezer album link or id ("deezer:<id>"), or a Spotify album
        link.  Hoffle queues these at once and the bot finds the audio of each
        as it comes up, like a saved playlist, so a 30-song album costs one
        request."""
        ref = (request.query.get('ref') or '').strip()
        if not ref:
            return web.json_response({'error': 'empty album'}, status=400)
        try:
            payload, songs = await self.cog.album_collection(ref, self.bot.user)
        except albums.AlbumError as error:
            logger.warning('Album lookup failed for %r: %s', ref, error)
            return web.json_response({'error': str(error)}, status=502)
        except (ValueError, RuntimeError) as error:
            return web.json_response({'error': str(error)}, status=400)
        except Exception as error:
            logger.error('Album lookup failed for %r: %s', ref, error, exc_info=True)
            return web.json_response({'error': 'Could not load that album.'}, status=500)
        tracks = [{
            'title': track.get('name') or track['title'],
            'artist': ', '.join(track.get('artists') or []),
            'duration': round(track['duration_ms'] / 1000) if track.get('duration_ms') else None,
            'thumbnail': track.get('thumbnail'),
            'query': track['search_query'],
        } for track in payload['tracks']]
        return web.json_response({
            'name': payload['name'],
            'artist': payload.get('artist') or '',
            'cover': payload.get('cover'),
            'year': payload.get('year'),
            'total': payload['total'],
            'tracks': tracks,
        })

    async def api_huddle_search(self, request):
        """Several YouTube matches for Hoffle's music player search.

        Titles only (a flat search, about a second): Hoffle plays the one that
        is picked through /api/huddle/resolve, exactly like /play. Answers are
        kept ten minutes, so going back to a search costs nothing.
        """
        query = re.sub(r'\s+', ' ', request.query.get('q') or '').strip()[:200]
        if not query:
            return web.json_response({'results': []})
        key = query.casefold()
        cached = self._search_cache.get(key)
        if cached and time.monotonic() - cached[0] < 600:
            return web.json_response({'results': await self._mark_words(cached[1])})
        loop = asyncio.get_running_loop()
        try:
            data = await loop.run_in_executor(
                None, lambda: ytdl_playlist.extract_info(f'ytsearch10:{query}', download=False))
        except Exception as error:
            logger.warning('Hoffle player search failed for %r: %s', query, error)
            return web.json_response(
                {'error': 'Search failed. YouTube may be busy, try again in a moment.'}, status=502)
        results = []
        for entry in (data or {}).get('entries') or []:
            if not entry:
                continue
            url = entry.get('webpage_url') or entry.get('url') or ''
            if not str(url).startswith('http') and entry.get('id'):
                url = f"https://www.youtube.com/watch?v={entry['id']}"
            if not str(url).startswith('http'):
                continue
            try:
                duration = int(float(entry.get('duration'))) if entry.get('duration') else None
            except (TypeError, ValueError):
                duration = None
            results.append({
                'title': entry.get('title') or 'Unknown',
                'artist': entry.get('channel') or entry.get('uploader') or '',
                'duration': duration,
                'thumbnail': _thumbnail_from_url(url),
                'url': url,
            })
        if len(self._search_cache) > 200:
            self._search_cache.clear()
        self._search_cache[key] = (time.monotonic(), results)
        return web.json_response({'results': await self._mark_words(results)})

    async def _mark_words(self, results):
        """The search results with "words": true on the ones whose lyrics light up word by word (words.py).
        Worked out on every answer, not cached: Oracle times more songs all the time."""
        try:
            have = await asyncio.get_running_loop().run_in_executor(
                None, words.available, [r['url'] for r in results])
        except Exception:
            logger.debug('Could not check for timed words', exc_info=True)
            return results
        return [dict(r, words=True) if r['url'] in have else r for r in results]

    def musixmatch(self):
        if self._musixmatch is None:
            self._musixmatch = MusixmatchLyrics(
                DATA_DIR, getattr(config, 'MUSIXMATCH_API_KEY', ''),
                getattr(config, 'MUSIXMATCH_HOST', 'musixmatch-lyrics-songs.p.rapidapi.com'),
                monthly_limit=getattr(config, 'MUSIXMATCH_MONTHLY_LIMIT', 300),
                daily_limit=getattr(config, 'MUSIXMATCH_DAILY_LIMIT', 30),
                logger=logger)
        return self._musixmatch

    @staticmethod
    def _musixmatch_json(cog, terms, found):
        track, artist = terms
        matched_track, matched_artist = found.get('track') or '', found.get('artist') or ''
        loose = bool(matched_track and not cog._is_query_match(track, matched_track)) or bool(
            artist and matched_artist and not cog._lyrics_artist_matches(artist, matched_artist))
        data = {
            'track': matched_track or track,
            'artist': matched_artist or artist,
            'lines': found.get('lines') or [],
            'synced': bool(found.get('lines')),
            'loose': loose,
            **_lyrics_source('musixmatch', matched_track or track, matched_artist or artist),
        }
        if found.get('lines'):
            if found.get('version_length'):
                data['version_length'] = found['version_length']
        else:
            data['lyrics'] = found.get('lyrics')
        return data

    async def api_musixmatch_usage(self, request):
        """How much of the Musixmatch plan is left (for the owner, read-only)."""
        mxm = self.musixmatch()
        usage = mxm.usage()
        now = time.time()
        calls = [float(stamp) for stamp in usage.get('calls') or []]
        return web.json_response({
            'configured': bool(mxm.api_key),
            'can_send_now': mxm.left(usage, now),
            'left_this_month': mxm.budget(usage, now)[0],
            'left_today': mxm.budget(usage, now)[1],
            'plan_remaining': usage.get('remaining'),
            'plan_limit': usage.get('limit'),
            'plan_resets_at': usage.get('reset_at'),
            'sent_last_24h': sum(1 for stamp in calls if stamp > now - 86400),
            'sent_last_30d': sum(1 for stamp in calls if stamp > now - 30 * 86400),
            'daily_limit': mxm.daily_limit,
            'blocked_until': usage.get('blocked_until'),
        })

    async def api_playlists(self, request):
        await self._refresh_stems_library()
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            user_id = self._get_acting_user_id(request)
            actor = self._playlist_actor(request, request.query)
            return web.json_response({'playlists': self._playlist_json(requested, user_id, actor)})
        guild, _player = self._get_guild_and_player(request)
        user_id = self._get_acting_user_id(request)
        return web.json_response({'playlists': self._playlist_json(guild.id, user_id)})

    async def _search_songs(self, body, guild):
        """Songs for a search, a YouTube/Spotify link or a playlist link, or an
        error response to send back."""
        query = (body.get('query') or '').strip()
        if not query:
            return web.json_response({'error': 'Search for a song first.'}, status=400)
        try:
            if 'spotify.com' in query or query.startswith('spotify:'):
                if 'playlist' in query or 'album' in query:
                    songs, _total = await self.cog.process_spotify_playlist_fast(query, guild.me)
                else:
                    songs = await self.cog.process_spotify(query, guild.me)
            elif 'list=' in query:
                songs, _total = await self.cog.process_youtube_playlist_fast(query, guild.me)
            else:
                song = await self.cog.process_youtube(query, guild.me)
                songs = [song] if song else []
        except Exception as error:
            logger.error(f"Playlist search failed for {query!r}: {error}", exc_info=True)
            return web.json_response({'error': str(error)}, status=500)
        if not songs:
            return web.json_response({'error': 'No songs found.'}, status=404)
        return songs

    async def api_playlist_action(self, request):
        async with self._playlist_lock():
            return await self._api_playlist_action(request)

    def _huddle_playlist_target(self, guild_id):
        """Stand-ins so the playlist code can store a Huddle room's playlists.

        Playlists are keyed by guild id, so a Huddle room gets its own set.
        Huddle has no Discord member or voice client; imports are attributed
        to the bot, and load/play go through Huddle's player instead.
        """
        me = next((g.me for g in self.bot.guilds if g.me), None)
        guild = SimpleNamespace(id=guild_id, me=me, voice_client=None,
                                get_member=lambda _user_id: None)
        player = SimpleNamespace(current=None, queue=[])
        return guild, player

    async def _api_playlist_action(self, request):
        requested = request.match_info.get('guild_id', '')
        is_huddle = huddle.is_huddle_id(requested)
        if is_huddle:
            guild, player = self._huddle_playlist_target(requested)
        else:
            guild, player = self._get_guild_and_player(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='invalid json')

        action = body.get('action')
        name = (body.get('name') or '').strip()[:50]
        if action != 'import_spotify' and not name:
            return web.json_response({'error': 'Give the playlist a name.'}, status=400)

        cog = self.cog
        user_id = self._get_acting_user_id(request)
        owner_key = cog._owner_key(user_id)
        data = cog._read_playlists()
        guild_data = data.setdefault(str(guild.id), {'shared': {}, 'users': {}})
        # Writes go to the acting user's own bucket; reads/edits find the
        # playlist wherever this user can see it (own first, then shared)
        own_lists = cog._bucket_for(guild_data, owner_key, create=True)
        found_owner = cog.resolve_playlist_owner(data, guild.id, user_id, name)
        found_lists = (cog._bucket_for(data.setdefault(cog._guild_for(guild.id, found_owner), {}), found_owner)
                       if found_owner else None)
        imported_name = None
        actor = self._playlist_actor(request, body) if is_huddle else (None, False)
        if (is_huddle and found_owner and action in ('add_song', 'remove_song', 'delete')
                and not _may_change_playlist(_playlist_creators(guild.id), found_owner, name, actor)):
            return web.json_response({'error': f'Only an admin or whoever made {name} can change it.'}, status=403)

        # The day's stem mixes play and queue like any playlist, and are never edited.
        if name.startswith(stem_mixes.PREFIX):
            if action not in ('load', 'play'):
                return web.json_response({'error': f"{name} is made from your stems every day, so it can't be changed."},
                                         status=400)
            await self._refresh_stems_library()
            mix = next((m for m in self._stem_mixes if m['name'] == name), None)
            if not mix:
                return web.json_response({'error': f'{name} is gone; today has new mixes.'}, status=404)
            found_owner = 'shared'
            found_lists = {name: stem_mix_entries(mix)}
        # "Stemmed songs" builds itself: it can be played and queued, not edited.
        if name == STEMS_PLAYLIST:
            if action == 'add_song' and not body.get('by'):
                if not stems.enabled():
                    return web.json_response({'error': 'Stem separation is off on this server.'}, status=409)
                songs = await self._search_songs(body, guild)
                if isinstance(songs, web.Response):
                    return songs
                queued, ready = request_stems([{
                    'title': song.title,
                    'url': song.url,
                    'duration': song.duration,
                    'source_type': song.source_type,
                    'thumbnail': _thumbnail_from_url(song.url, song.thumbnail),
                } for song in songs[:50]])
                if queued == 1:
                    message = f'Separating {songs[0].title}. It shows up in {STEMS_PLAYLIST} when it is ready.'
                elif queued:
                    message = f'Separating {queued} songs. Each shows up in {STEMS_PLAYLIST} when it is ready.'
                elif ready:
                    message = f'{songs[0].title} already has stems.' if ready == 1 else 'Those songs already have stems.'
                else:
                    message = 'Already separating that.'
                return web.json_response({
                    'message': message,
                    'imported_name': None,
                    'playlists': self._playlist_json(guild.id, user_id, actor),
                    'state': (await huddle.room_state(requested) if is_huddle
                              else self._guild_state(guild, player)),
                })
            if action not in ('load', 'play'):
                return web.json_response(
                    {'error': f"{STEMS_PLAYLIST} fills itself with every song that has stems, so it can't be changed."},
                    status=400,
                )
            found_owner = 'shared'
            found_lists = {name: stems_playlist_entries(await self._refresh_stems_library())}

        if action == 'import_spotify':
            url = str(body.get('url') or '').strip()[:500]
            try:
                payload, songs = await cog.spotify_collection(
                    url, self._acting_member(request, guild), limit=200
                )
            except ValueError as error:
                return web.json_response({'error': str(error)}, status=400)
            except RuntimeError as error:
                return web.json_response({'error': str(error)}, status=503)
            except Exception as error:
                logger.error('Spotify playlist import failed', exc_info=True)
                return web.json_response(
                    {'error': 'Spotify could not load that playlist. It may be private or unavailable.'},
                    status=502,
                )
            if not songs:
                return web.json_response({'error': 'Spotify returned no playable tracks.'}, status=404)

            base_name = re.sub(r'\s+', ' ', payload['name']).strip()[:50] or 'Spotify import'
            imported_name = base_name
            visible_names = set(guild_data.get('shared', {})) | set(own_lists)
            suffix = 2
            while imported_name in visible_names:
                ending = f' ({suffix})'
                imported_name = base_name[:50 - len(ending)].rstrip() + ending
                suffix += 1
            own_lists[imported_name] = [{
                'title': song.title,
                'url': song.url,
                'duration': song.duration,
                'source_type': song.source_type,
                'thumbnail': song.thumbnail,
            } for song in songs]
            cog._write_playlists(data)
            if is_huddle and actor[0]:
                await asyncio.to_thread(_save_playlist_creator, guild.id, imported_name, actor[0])
            if payload.get('cover'):
                meta_data = cog._read_playlist_meta()
                guild_meta = cog._bucket_for(
                    meta_data.setdefault(str(guild.id), {}), owner_key, create=True
                )
                guild_meta[imported_name] = payload['cover']
                cog._write_playlist_meta(meta_data)
            imported = len(songs)
            message = f'Imported {imported} track' + ('' if imported == 1 else 's')
            if payload['total'] > imported:
                message += f' of {payload["total"]}'
            message += f' from Spotify as {imported_name}.'
        elif action == 'create':
            if name.startswith(stem_mixes.PREFIX):
                return web.json_response({'error': 'That name is kept for the daily stem mixes.'}, status=400)
            if found_owner:
                return web.json_response({'error': f'A playlist named {name} already exists.'}, status=409)
            own_lists[name] = []
            # Off the event loop: these saves fsync, and rooms stutter if it waits.
            await asyncio.to_thread(cog._write_playlists, data)
            if is_huddle and actor[0]:
                await asyncio.to_thread(_save_playlist_creator, guild.id, name, actor[0])
            message = f'Created {name}.'
        elif action == 'save':
            songs = ([player.current] if player.current else []) + list(player.queue)
            songs = [song for song in songs if song.source_type != 'local'][:200]
            if not songs:
                return web.json_response({'error': 'There is nothing in the player to save yet.'}, status=409)
            own_lists[name] = [
                {
                    'title': song.title,
                    'url': song.url,
                    'duration': song.duration,
                    'source_type': song.source_type,
                    'thumbnail': _thumbnail_from_url(song.url, song.thumbnail),
                }
                for song in songs
            ]
            cog._write_playlists(data)
            message = f'Saved {name} with {len(songs)} songs.'
        elif action == 'delete':
            if found_lists is None:
                return web.json_response({'error': f'No playlist named {name}.'}, status=404)
            if name.rstrip().endswith(' FLAC') or found_owner == 'global':
                # The AI-planned FLAC playlists stay: their songs are kept split in high quality for them.
                return web.json_response({'error': f'{name} is protected and cannot be deleted.'}, status=403)
            del found_lists[name]
            cog._write_playlists(data)
            if is_huddle:
                await asyncio.to_thread(_save_playlist_creator, guild.id, name, None)
            meta_data = cog._read_playlist_meta()
            guild_meta = cog._bucket_for(meta_data.setdefault(cog._guild_for(guild.id, found_owner), {}), found_owner)
            cover_url = guild_meta.pop(name, None)
            if cover_url and cover_url.startswith('/playlist-covers/'):
                try:
                    os.remove(os.path.join(PLAYLIST_COVERS_DIR, os.path.basename(cover_url)))
                except FileNotFoundError:
                    pass
                cog._write_playlist_meta(meta_data)
            message = f'Deleted {name}.'
        elif action == 'add_song':
            entries = found_lists.get(name) if found_lists is not None else None
            if entries is None:
                return web.json_response({'error': f'No playlist named {name}.'}, status=404)
            songs = await self._search_songs(body, guild)
            if isinstance(songs, web.Response):
                return songs
            if len(songs) == 1 and any(entry.get('url') == songs[0].url for entry in entries):
                return web.json_response({'error': f'{songs[0].title} is already in {name}.'}, status=409)
            room = max(0, 200 - len(entries))
            songs = songs[:room]
            if not songs:
                return web.json_response({'error': 'This playlist already has 200 songs.'}, status=409)
            entries.extend({
                'title': song.title,
                'url': song.url,
                'duration': song.duration,
                'source_type': song.source_type,
                'thumbnail': _thumbnail_from_url(song.url, song.thumbnail),
            } for song in songs)
            await asyncio.to_thread(cog._write_playlists, data)
            message = f'Added {len(songs)} song' + ('' if len(songs) == 1 else 's') + f' to {name}.'
        elif action == 'remove_song':
            entries = found_lists.get(name) if found_lists is not None else None
            if entries is None:
                return web.json_response({'error': f'No playlist named {name}.'}, status=404)
            index = int(body.get('index', -1))
            if not 0 <= index < len(entries):
                return web.json_response({'error': 'That song is no longer in the playlist.'}, status=404)
            removed = entries.pop(index)
            cog._write_playlists(data)
            message = f"Removed {removed.get('title', 'song')} from {name}."
        elif action in ('load', 'play') and is_huddle:
            entries = found_lists.get(name) if found_lists is not None else None
            if entries is None:
                return web.json_response({'error': f'No playlist named {name}.'}, status=404)
            if not entries:
                return web.json_response({'error': f'{name} is empty.'}, status=409)
            # Absolute URL so Huddle's vinyl can load an uploaded cover.
            cover = cog.playlist_cover_url(guild.id, found_owner, name, entries)
            if cover and cover.startswith('/'):
                cover = config.WEB_SERVER_URL.rstrip('/') + '/musicbot' + cover
            specs = playlist_mix_specs(guild.id, found_owner, name, entries)
            start = _start_index(body, entries)
            try:
                await huddle.play_many(requested, entries[start:], name, cover,
                                       start_now=action == 'play',
                                       mixes=specs[start:] if specs else specs)
            except (KeyError, ValueError, RuntimeError) as error:
                return web.json_response({'error': str(error) or 'Huddle room not found.'},
                                         status=400)
            message = (f"Playing {name} from {entries[start].get('title', 'that song')}." if start
                       else ('Playing' if action == 'play' else 'Added') + f' {name} ({len(entries)} songs).')
        elif action in ('load', 'play'):
            entries = found_lists.get(name) if found_lists is not None else None
            if entries is None:
                return web.json_response({'error': f'No playlist named {name}.'}, status=404)
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                return web.json_response(
                    {'error': 'Bot is not in a voice channel. Use /join in Discord first.'},
                    status=409,
                )
            requester = self._acting_member(request, guild)
            if not player.last_message_channel:
                player.last_message_channel = vc.channel
            if action == 'play':
                player.queue.clear()
                player.loop = False
                player.loop_queue = False
                player.pending_playlist = None
                player.clear_preloads()
                player.web_playlist_name = name
                player.web_playlist_cover = cog.playlist_cover_url(guild.id, found_owner, name, entries)
                player.web_playlist_started_at = time.time()
            specs = playlist_mix_specs(guild.id, found_owner, name, entries) or []
            start = _start_index(body, entries)
            for index, entry in enumerate(entries[start:], start):
                player.queue.append(Song(
                    title=entry.get('title', 'Unknown'),
                    url=entry['url'],
                    duration=entry.get('duration', 'Unknown'),
                    requester=requester,
                    source_type=entry.get('source_type', 'youtube'),
                    thumbnail=entry.get('thumbnail'),
                    playlist=name,
                    mix=specs[index] if index < len(specs) else None,
                ))
            if specs and not player.automix_enabled:
                # A mixed playlist plays mixed, like on Spotify.
                player.automix_enabled = True
                player.clear_preloads()
                player.schedule_automix()
                cog.save_player_settings(player)
            if action == 'play' and (vc.is_playing() or vc.is_paused()):
                vc.stop()
            elif not vc.is_playing() and not vc.is_paused():
                await player.play_next()
            message = (f"Playing {name} from {entries[start].get('title', 'that song')}." if start
                       else ('Playing' if action == 'play' else 'Added') + f' {name} ({len(entries)} songs).')
        else:
            return web.json_response({'error': f'unknown playlist action {action!r}'}, status=400)

        return web.json_response({
            'message': message,
            'imported_name': imported_name,
            'playlists': self._playlist_json(guild.id, user_id, actor),
            'state': (await huddle.room_state(requested) if is_huddle
                      else self._guild_state(guild, player)),
        })

    async def api_playlist_cover(self, request):
        async with self._playlist_lock():
            return await self._api_playlist_cover(request)

    async def _api_playlist_cover(self, request):
        requested = request.match_info.get('guild_id', '')
        if huddle.is_huddle_id(requested):
            guild, _player = self._huddle_playlist_target(requested)
        else:
            guild, _player = self._get_guild_and_player(request)
        reader = await request.multipart()
        name = ''
        image = b''
        content_type = ''
        async for part in reader:
            if part.name == 'name':
                name = (await part.text()).strip()[:50]
            elif part.name == 'cover':
                content_type = part.headers.get('Content-Type', '')
                image = await part.read(decode=False)
        cog = self.cog
        user_id = self._get_acting_user_id(request)
        found_owner = cog.resolve_playlist_owner(cog._read_playlists(), guild.id, user_id, name) if name else None
        if not found_owner:
            return web.json_response({'error': 'Playlist not found.'}, status=404)
        if not image or len(image) > 4 * 1024 * 1024:
            return web.json_response({'error': 'Choose an image smaller than 4 MB.'}, status=400)
        signatures = {
            'png': image.startswith(b'\x89PNG\r\n\x1a\n'),
            'jpg': image.startswith(b'\xff\xd8\xff'),
            'webp': image.startswith(b'RIFF') and image[8:12] == b'WEBP',
        }
        extension = next((ext for ext, matches in signatures.items() if matches), None)
        if not extension or not content_type.startswith('image/'):
            return web.json_response({'error': 'Use a PNG, JPEG, or WebP image.'}, status=400)
        dimensions = _image_dimensions(image, extension)
        if not dimensions:
            return web.json_response({'error': 'That image appears to be damaged.'}, status=400)
        if not all(1 <= value <= 4096 for value in dimensions):
            return web.json_response({'error': 'Cover dimensions must be 4096×4096 or smaller.'}, status=400)
        os.makedirs(PLAYLIST_COVERS_DIR, exist_ok=True)
        filename = hashlib.sha256(f'{guild.id}:{found_owner}:{name}'.encode()).hexdigest()[:28] + '.' + extension
        if not save_bytes_atomic(os.path.join(PLAYLIST_COVERS_DIR, filename), image, logger):
            return web.json_response({'error': 'Could not safely store that cover.'}, status=503)
        meta_data = cog._read_playlist_meta()
        guild_meta = cog._bucket_for(meta_data.setdefault(cog._guild_for(guild.id, found_owner), {}), found_owner,
                                     create=True)
        old_cover = guild_meta.get(name)
        guild_meta[name] = '/playlist-covers/' + filename
        cog._write_playlist_meta(meta_data)
        if old_cover and old_cover.startswith('/playlist-covers/') \
                and old_cover != guild_meta[name]:
            try:
                os.remove(os.path.join(PLAYLIST_COVERS_DIR, os.path.basename(old_cover)))
            except FileNotFoundError:
                pass
        return web.json_response({'playlists': self._playlist_json(guild.id, user_id)})



async def start_web_server(bot):
    if not config.WEB_UI_ENABLED:
        logger.info("Web UI disabled (WEB_UI_ENABLED=0)")
        return
    if config.WEB_UI_HOST not in ('127.0.0.1', '::1', 'localhost') and \
            not config.WEB_UI_PASSWORD:
        raise RuntimeError(
            'WEB_UI_PASSWORD is required when WEB_UI_HOST is not loopback')

    ui = WebUI(bot)
    app = web.Application(middlewares=[ui.auth_middleware], client_max_size=6 * 1024 ** 2)
    app.router.add_get('/', ui.index)
    app.router.add_get('/admin/', ui.admin_index)
    app.router.add_get('/healthz', ui.health)
    app.router.add_post('/api/session', ui.api_session)
    app.router.add_get('/api/metrics', ui.api_metrics)
    app.router.add_get('/api/admin/state', ui.api_admin_state)
    app.router.add_post('/api/admin/huddle-link', ui.api_admin_huddle_link)
    app.router.add_post('/api/admin/watch-ticket', ui.api_admin_watch_ticket)
    app.router.add_post('/api/admin/watch-command', ui.api_admin_watch_command)
    app.router.add_post('/api/admin/update', ui.api_admin_update)
    app.router.add_delete('/api/admin/rooms/{room_id}', ui.api_admin_delete_room)
    app.router.add_get('/api/guilds', ui.api_guilds)
    app.router.add_get('/api/guilds/{guild_id}', ui.api_guild_state)
    app.router.add_get('/api/live', ui.api_live)
    app.router.add_post('/api/guilds/{guild_id}/action', ui.api_action)
    app.router.add_post('/api/guilds/{guild_id}/stems', ui.api_split_stems)
    app.router.add_post('/api/guilds/{guild_id}/play', ui.api_play)
    app.router.add_post('/api/huddle/resolve', ui.api_huddle_resolve)
    app.router.add_get('/api/huddle/search', ui.api_huddle_search)
    app.router.add_get('/api/huddle/album', ui.api_huddle_album)
    app.router.add_get('/api/albums', ui.api_albums)
    app.router.add_get('/api/guilds/{guild_id}/lyrics', ui.api_lyrics)
    app.router.add_get('/api/guilds/{guild_id}/playlists', ui.api_playlists)
    app.router.add_post('/api/guilds/{guild_id}/playlists', ui.api_playlist_action)
    app.router.add_get('/api/guilds/{guild_id}/playlists/mix', ui.api_playlist_mix)
    app.router.add_post('/api/guilds/{guild_id}/playlists/mix', ui.api_playlist_mix_action)
    app.router.add_get('/api/guilds/{guild_id}/playlists/mix/preview', ui.api_playlist_mix_preview)
    if getattr(config, 'DJ_ENABLED', True):
        app.router.add_get('/dj/', ui.dj_page)
        app.router.add_get('/api/guilds/{guild_id}/dj', ui.api_dj_state)
        app.router.add_post('/api/guilds/{guild_id}/dj', ui.api_dj_action)
        app.router.add_post('/api/guilds/{guild_id}/dj/preview', ui.api_dj_preview)
        import loops_ui
        loops_ui.setup(app)          # the loop crate's page: listen to and rate Real DJ's borrowed loops
        dj.refill = ui._refill_dj_queue
        dj.resolver = _resolve_audio
        dj.fallback_resolver = _resolve_direct
    else:
        logger.info("DJ booth disabled by configuration (DJ_ENABLED=0)")

    asyncio.ensure_future(_warm_top_songs())
    app.router.add_get('/api/autocomplete', ui.api_autocomplete)
    app.router.add_get('/api/lyrics/search', ui.api_lyrics_search)
    app.router.add_get('/api/lyrics/candidates', ui.api_lyrics_candidates)
    app.router.add_post('/api/lyrics/pick', ui.api_lyrics_pick)
    app.router.add_post('/api/words', ui.api_words)
    app.router.add_post('/api/lyrics/ask-musixmatch', ui.api_lyrics_ask_musixmatch)
    app.router.add_get('/api/admin/musixmatch', ui.api_musixmatch_usage)
    app.router.add_get('/api/stems/status', ui.api_stems_status)
    app.router.add_get('/api/library/songs', ui.api_library_songs)
    app.router.add_post('/api/library/delete', ui.api_library_delete)
    os.makedirs(PLAYLIST_COVERS_DIR, exist_ok=True)
    app.router.add_static('/playlist-covers/', PLAYLIST_COVERS_DIR)

    if getattr(config, 'WATCHTOGETHER_ENABLED', True):
        try:
            import watchtogether
            watchtogether.setup(app, bot)
        except Exception as e:
            logger.error(f"Watch Together failed to mount (dashboard still works): {e}", exc_info=True)
    else:
        logger.info("Watch Together disabled by configuration (WATCHTOGETHER_ENABLED=0)")

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, config.WEB_UI_HOST, config.WEB_UI_PORT)
    await site.start()
    protected = "password-protected" if config.WEB_UI_PASSWORD else "no password set"
    logger.info(f"🌐 Web UI running on http://{config.WEB_UI_HOST}:{config.WEB_UI_PORT} ({protected})")
    return runner


ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MusicWatch Admin</title><style>
:root{color-scheme:dark;--bg:#090b11;--card:#151925;--line:#283044;--text:#f4f6fb;--muted:#9aa6ba;--accent:#8b7cff;--ok:#58d6a9;--danger:#ff647c}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(900px 550px at 10% -10%,#382b6844,transparent),var(--bg);color:var(--text);font:14px system-ui,sans-serif}.wrap{max-width:1180px;margin:auto;padding:24px}.top{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.top h1{margin-right:auto}.pill,.nav a{border:1px solid var(--line);background:#111622;color:var(--text);border-radius:999px;padding:9px 13px;text-decoration:none}.pill.ok{color:var(--ok)}.nav{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 22px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:14px}.card{background:#151925e8;border:1px solid var(--line);border-radius:17px;padding:16px;box-shadow:0 12px 40px #0004}.card h2,.card h3{margin:0 0 10px}.muted{color:var(--muted)}.row{display:flex;align-items:center;justify-content:space-between;gap:14px;border-top:1px solid #ffffff0d;padding:9px 0}.row:first-of-type{border-top:0}input,select,button{background:#0f1420;color:var(--text);border:1px solid var(--line);border-radius:9px;padding:8px}input[type=range]{width:120px}button{cursor:pointer;background:var(--accent);border:0;font-weight:700}.danger-row{margin-top:6px;padding-bottom:0}.danger{background:#2a1219;color:#ffb5c0;border:1px solid #ff647c66}.danger:hover{background:#421622}.login{position:fixed;inset:0;background:#070910ee;display:grid;place-items:center;z-index:5}.login.hidden{display:none}.login .card{width:min(360px,calc(100% - 32px))}.login input{width:100%;margin:12px 0}.empty{padding:20px;color:var(--muted);text-align:center}
</style></head><body><div class="wrap">
<div class="top"><h1>🛠️ MusicWatch Admin</h1><span id="health" class="pill">Connecting…</span></div>
<div class="nav"><a id="dashboardLink">🎵 MusicBot dashboard</a></div>
<div id="summary" class="grid"></div><h2>MusicBot servers</h2><div id="music" class="grid"></div>
<h2>Watch Together &amp; Reels Together rooms (Hoffle voice rooms)</h2><div id="rooms" class="grid"></div></div>
<div id="login" class="login"><div class="card"><h2>Admin password</h2><div class="muted">Use the MusicBot admin password to manage every surface.</div><input id="password" type="password" placeholder="Password" onkeydown="if(event.key==='Enter')signIn()"><button style="width:100%" onclick="signIn()">Open admin</button><div id="error" class="muted" style="margin-top:10px"></div></div></div>
<script>
const basePath=location.pathname.replace(/admin\/?$/,'');
document.getElementById('dashboardLink').href=basePath;
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let latestRooms=[];
async function request(path,opts={}){const r=await fetch(basePath+path,{credentials:'same-origin',headers:{'Content-Type':'application/json',...(opts.headers||{})},...opts});if(r.status===401)throw new Error('auth');const d=await r.json();if(!r.ok)throw new Error(d.error||'Request failed');return d}
async function signIn(){const password=document.getElementById('password').value;const r=await fetch(basePath+'api/session',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({password})});if(!r.ok){document.getElementById('error').textContent='Wrong password';return}document.getElementById('login').classList.add('hidden');load()}
function checked(v){return v?'checked':''}
function musicCard(g){return `<div class="card"><h3>${esc(g.name)}</h3><div class="muted">${g.connected?'🔊 '+esc(g.channel||'Connected'):'Disconnected'} · ${g.current?esc(g.current):'Nothing playing'} · ${g.queue} queued</div><div class="row"><span>Volume <b>${g.volume}%</b></span><input type="range" min="0" max="100" value="${g.volume}" onchange="updateMusic('${g.id}',{volume:+this.value})"></div><div class="row"><span>Smart autoplay</span><input type="checkbox" ${checked(g.autoplay)} onchange="updateMusic('${g.id}',{autoplay:this.checked})"></div><div class="row"><span>Avoid artist streaks</span><input type="checkbox" ${checked(g.artist_diversity)} onchange="updateMusic('${g.id}',{artist_diversity:this.checked})"></div><div class="row"><span>Vibe matching</span><input type="checkbox" ${checked(g.vibe_match)} onchange="updateMusic('${g.id}',{vibe_match:this.checked})"></div><div class="row"><span>AutoMix</span><input type="checkbox" ${checked(g.automix)} onchange="updateMusic('${g.id}',{automix:this.checked})"></div><div class="row"><span>AutoMix blend</span><select onchange="updateMusic('${g.id}',{automix_blend_seconds:+this.value})">${[4,6,8,10,12,15].map(n=>`<option ${n===g.automix_blend_seconds?'selected':''}>${n}</option>`).join('')}</select></div></div>`}
function roomCard(r){const s=r.settings||{};return `<div class="card"><h3>${r.mode==='reels'?'📱':'🎬'} ${esc(r.name)}</h3><div class="muted">${esc(r.id)} · ${r.active?r.participants+' online · '+r.queued+' queued':'saved settings'}</div><div class="row"><span>Controls</span><select onchange="updateRoom('${esc(r.id)}',{control_policy:this.value})">${['everyone','managers'].map(v=>`<option ${v===s.control_policy?'selected':''}>${v}</option>`).join('')}</select></div><div class="row"><span>Skipping</span><select onchange="updateRoom('${esc(r.id)}',{skip_policy:this.value})">${['everyone','vote','managers'].map(v=>`<option ${v===s.skip_policy?'selected':''}>${v}</option>`).join('')}</select></div><div class="row"><span>Vote threshold</span><select onchange="updateRoom('${esc(r.id)}',{vote_threshold:+this.value})">${[.25,.5,.67,1].map(v=>`<option value="${v}" ${v===s.vote_threshold?'selected':''}>${Math.round(v*100)}%</option>`).join('')}</select></div><div class="row"><span>Quality</span><select onchange="updateRoom('${esc(r.id)}',{quality:+this.value})">${[360,480,720,1080].map(v=>`<option ${v===s.quality?'selected':''}>${v}</option>`).join('')}</select></div><div class="row"><span>Adblock</span><input type="checkbox" ${checked(s.adblock)} onchange="updateRoom('${esc(r.id)}',{adblock:this.checked})"></div><div class="row"><span>SponsorBlock</span><input type="checkbox" ${checked(s.sponsorblock)} onchange="updateRoom('${esc(r.id)}',{sponsorblock:this.checked})"></div><div class="row danger-row"><span>${r.active?'Closes the active room and forgets its settings':'Forgets its settings, playlists and Reels feed'}</span><button class="danger" onclick="deleteRoom('${esc(r.id)}')">Delete room</button></div></div>`}
function render(d){latestRooms=d.rooms;document.getElementById('health').textContent=d.ready?'● Bot healthy':'● Bot not ready';document.getElementById('health').classList.toggle('ok',d.ready);document.getElementById('summary').innerHTML=`<div class="card"><h3>Runtime</h3><div class="row"><span>Active rooms</span><b>${d.runtime.rooms}</b></div><div class="row"><span>Participants</span><b>${d.runtime.participants}</b></div><div class="row"><span>Background tasks</span><b>${d.runtime.background_tasks}</b></div></div>`;document.getElementById('music').innerHTML=d.music.length?d.music.map(musicCard).join(''):'<div class="card empty">No Discord servers</div>';document.getElementById('rooms').innerHTML=d.rooms.length?d.rooms.map(roomCard).join(''):'<div class="card empty">No WatchTogether or ReelsTogether rooms have been created yet.</div>'}
async function load(){try{render(await request('api/admin/state'));document.getElementById('login').classList.add('hidden')}catch(e){if(e.message==='auth')document.getElementById('login').classList.remove('hidden')}}
async function updateMusic(id,changes){render(await request('api/admin/update',{method:'POST',body:JSON.stringify({target:'music',guild_id:id,...changes})}))}
async function updateRoom(id,changes){render(await request('api/admin/update',{method:'POST',body:JSON.stringify({target:'room',room_id:id,...changes})}))}
async function deleteRoom(id){const room=latestRooms.find(r=>r.id===id);if(!room)return;const warning=room.active?' This room is active; everyone inside will be disconnected.':'';if(!confirm(`Delete “${room.name}”?${warning}\n\nIts saved settings, playlists, moderators and Reels feed will be permanently removed.`))return;try{render(await request(`api/admin/rooms/${encodeURIComponent(id)}`,{method:'DELETE'}))}catch(e){alert(e.message)}}
load();setInterval(load,10000);
</script></body></html>"""


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kivi Yesili</title>
<style>
  :root {
    --bg: #12121a; --panel: #1c1c28; --panel2: #24243a; --text: #e8e8f0;
    --muted: #9a9ab0; --accent: #7c6cf0; --accent2: #4ec9a0; --danger: #e06c75;
    --border: #333350; --border2: #2a2a40; --card-border: transparent;
    --bg-image: none; --radius: 12px;
  }
  body[data-theme="light"] {
    --bg: #eef0f5; --panel: #ffffff; --panel2: #e7e9f2; --text: #23233a;
    --muted: #6b6b80; --accent: #6a5ae0; --accent2: #1f9e77; --danger: #c94f4f;
    --border: #d5d8e6; --border2: #e6e8f2; --card-border: #e0e2ee;
  }
  body[data-theme="modern"] {
    --bg: #07090f; --panel: #10161f; --panel2: #1a2230; --text: #e6edf5;
    --muted: #8b98ab; --accent: #38bdf8; --accent2: #4ade80; --danger: #f87171;
    --border: #243044; --border2: #1c2636; --card-border: #ffffff12; --radius: 16px;
    --bg-image: radial-gradient(900px 500px at 15% -10%, rgba(56,189,248,.13), transparent 60%),
                radial-gradient(800px 500px at 100% 0%, rgba(124,108,240,.10), transparent 60%);
  }
  body[data-theme="vinyl-modern"] {
    --bg: #161210; --panel: #211a15; --panel2: #2c231b; --text: #f2e9dd;
    --muted: #a89a88; --accent: #e8843c; --accent2: #d4b06a; --danger: #d05f4a;
    --border: #3a2f24; --border2: #332920; --card-border: #3a2f24; --radius: 14px;
  }
  body[data-theme="vinyl-classic"] {
    --bg: #241708; --panel: #3b2713; --panel2: #4a3118; --text: #f4e6c8;
    --muted: #c2a878; --accent: #c9932a; --accent2: #8fae5d; --danger: #c05436;
    --border: #5a3d1e; --border2: #4d341a; --card-border: #5a3d1e;
    --bg-image: repeating-linear-gradient(90deg, rgba(0,0,0,.10) 0px, rgba(0,0,0,.10) 2px, transparent 2px, transparent 7px),
                linear-gradient(180deg, #2b1b0b, #201306);
  }
  body[data-theme="glass"], body[data-theme="vinyl-glass"] {
    --bg: #090a0e; --panel: rgba(23,24,30,.58); --panel2: rgba(255,255,255,.09);
    --text: #f8f8fb; --muted: #b8bac5; --accent: #a887ff; --accent2: #89f2d0;
    --danger: #ff8290; --border: rgba(255,255,255,.16); --border2: rgba(255,255,255,.09);
    --card-border: rgba(255,255,255,.14); --radius: 22px;
    --bg-image: radial-gradient(900px 600px at 15% 5%, rgba(145,92,255,.24), transparent 65%),
                radial-gradient(900px 650px at 92% 18%, rgba(55,195,203,.20), transparent 64%),
                linear-gradient(145deg, #090a10, #121018 55%, #07090d);
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); background-image: var(--bg-image);
         background-attachment: fixed; color: var(--text); min-height: 100vh;
         font-family: system-ui, -apple-system, 'Segoe UI', sans-serif; }
  body[data-theme="vinyl-classic"] { font-family: Georgia, 'Palatino Linotype', 'Times New Roman', serif; }
  button, input, select { font-family: inherit; }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 16px 16px 136px; }
  h1 { font-size: 20px; margin: 8px 0 16px; display: flex; align-items: center; gap: 10px; }
  h1 .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--danger); }
  h1 .dot.on { background: var(--accent2); }
  h1 select { margin-left: auto; background: var(--panel); color: var(--text);
              border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px;
              font-size: 13px; cursor: pointer; }
  h1 .settings-toggle { white-space: nowrap; padding: 7px 11px; font-size: 13px; }
  .tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
  .tab { background: var(--panel); border: 1px solid transparent; color: var(--text);
         padding: 8px 14px; border-radius: 999px; cursor: pointer; font-size: 14px;
         display: flex; align-items: center; gap: 8px; }
  .tab img { width: 20px; height: 20px; border-radius: 50%; }
  .tab.active { border-color: var(--accent); background: var(--panel2); }
  .tab .live { color: var(--accent2); font-size: 11px; }
  .card { background: var(--panel); border: 1px solid var(--card-border);
          border-radius: var(--radius); padding: 16px; margin-bottom: 14px; }
  body[data-theme="light"] .card { box-shadow: 0 1px 3px rgba(30,30,60,.08); }
  body[data-theme="vinyl-classic"] .card { box-shadow: inset 0 1px 0 rgba(255,235,200,.05), 0 2px 8px rgba(0,0,0,.4); }
  .np { display: flex; gap: 16px; align-items: center; }
  .np img { width: 110px; height: 82px; object-fit: cover; border-radius: 8px; background: var(--panel2); }
  .stem-split { margin-top: 8px; padding: 4px 10px; font-size: 12px; }
  .np .title { font-size: 17px; font-weight: 600; margin-bottom: 4px; }
  .np .sub { color: var(--muted); font-size: 13px; }
  .bar { height: 6px; background: var(--panel2); border-radius: 3px; margin: 10px 0 4px; overflow: hidden; cursor: pointer; }
  .bar > div { height: 100%; background: var(--accent); border-radius: 3px; width: 0%; transition: width .5s linear; }
  .times { display: flex; justify-content: space-between; color: var(--muted); font-size: 12px; }
  .controls { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 12px; }
  button { background: var(--panel2); color: var(--text); border: none; border-radius: 8px;
           padding: 9px 14px; cursor: pointer; font-size: 14px; }
  button:hover { filter: brightness(1.2); }
  button.primary { background: var(--accent); }
  body[data-theme="light"] button.primary { color: #fff; }
  body[data-theme="modern"] button:not(.primary):not(.danger) { border: 1px solid var(--border); }
  body[data-theme="modern"] button.primary { background: linear-gradient(135deg, #38bdf8, #6366f1); color: #fff; }
  button.danger { background: transparent; color: var(--danger); border: 1px solid var(--danger); }
  button.toggled { outline: 2px solid var(--accent2); }
  .vol { display: flex; align-items: center; gap: 8px; margin-left: auto; color: var(--muted); font-size: 13px; }
  input[type=range] { accent-color: var(--accent); width: 120px; }
  .addrow { display: flex; gap: 8px; }
  .addrow input[type=text] { flex: 1; background: var(--panel2); border: 1px solid var(--border);
      color: var(--text); border-radius: 8px; padding: 10px 12px; font-size: 14px; }
  .addrow input[type=text]:focus { outline: 1px solid var(--accent); }
  .albums { margin-top: 10px; display: grid; gap: 6px; }
  .album { display: flex; align-items: center; gap: 10px; padding: 6px; border-radius: 8px; background: var(--panel2); }
  .album img, .album .nocover { width: 48px; height: 48px; border-radius: 6px; object-fit: cover; flex: none; background: var(--border); }
  .album .meta { flex: 1; min-width: 0; }
  .album .meta b, .album .meta span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .album .meta span { color: var(--muted); font-size: 12px; }
  .qhead { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
  .qhead h2 { font-size: 15px; margin: 0; }
  .section-actions { display:flex; align-items:center; gap:5px; }
  .section-actions button { padding:6px 9px; font-size:12px; }
  .setting { display: flex; align-items: center; gap: 14px; padding: 10px 0;
             border-bottom: 1px solid var(--border2); }
  .setting:last-child { border-bottom: none; }
  .setting .setting-text { flex: 1; min-width: 0; }
  .setting .setting-title { font-size: 14px; font-weight: 600; }
  .setting .setting-desc { color: var(--muted); font-size: 12px; margin-top: 3px; }
  .setting button { min-width: 82px; }
  .setting.radio-setting { flex-wrap: wrap; }
  .radio-moods { display: flex; flex-wrap: wrap; gap: 6px; width: 100%; }
  .setting .radio-moods button { min-width: 0; padding: 6px 10px; font-size: 12px; }
  .setting select { min-width: 110px; max-width: 170px; background: var(--panel2);
                    color: var(--text); border: 1px solid var(--border);
                    border-radius: 8px; padding: 8px; }
  .qitem { display: flex; align-items: center; gap: 10px; padding: 8px 6px;
           border-bottom: 1px solid var(--border2); font-size: 14px; }
  .qitem:last-child { border-bottom: none; }
  .qitem .n { color: var(--muted); min-width: 22px; text-align: right; }
  .qitem .t { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .qitem .d { color: var(--muted); font-size: 12px; }
  .qitem .btns { display: flex; gap: 4px; }
  .qitem .btns button { padding: 4px 8px; font-size: 12px; }
  .empty { color: var(--muted); text-align: center; padding: 18px 0; font-size: 14px; }
  .msg { position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%);
         background: var(--panel2); border: 1px solid var(--accent); padding: 10px 18px;
         border-radius: 10px; font-size: 14px; opacity: 0; transition: opacity .3s; pointer-events: none; }
  .msg.show { opacity: 1; }
  #login { position: fixed; inset: 0; background: rgba(10,10,16,.92); display: none;
           align-items: center; justify-content: center; z-index: 10; }
  #login .box { background: var(--panel); padding: 24px; border-radius: var(--radius); width: 300px; }
  #login input { width: 100%; margin: 12px 0; background: var(--panel2); border: 1px solid var(--border);
                 color: var(--text); border-radius: 8px; padding: 10px; }
  details summary { cursor: pointer; color: var(--muted); font-size: 14px; }
  #stemsPanel { position: fixed; left: 14px; bottom: 14px; z-index: 50; width: 280px; display: none;
                background: var(--panel2); border: 1px solid var(--border); border-radius: 10px;
                padding: 10px 12px; font-size: 12px; box-shadow: 0 4px 18px rgba(0,0,0,.35); }
  #stemsPanel .sp-head { display: flex; justify-content: space-between; color: var(--muted); margin-bottom: 4px; }
  #stemsPanel .sp-title { color: var(--text); font-size: 13px; white-space: nowrap; overflow: hidden;
                          text-overflow: ellipsis; margin-bottom: 6px; }
  #stemsPanel .sp-bar { height: 6px; border-radius: 3px; background: var(--border); overflow: hidden; }
  #stemsPanel .sp-bar > div { height: 100%; width: 0; background: #f59e0b; transition: width .6s linear; }
  #stemsPanel .sp-meta { display: flex; justify-content: space-between; color: var(--muted); margin-top: 6px; }
  .lyric-line {
    padding: 8px 0;
    font-size: 15px;
    color: var(--muted);
    transition: all 0.3s ease;
    text-align: center;
  }
  .lyric-line.active {
    color: var(--accent2);
    font-weight: bold;
    font-size: 18px;
    transform: scale(1.05);
  }
  body[data-theme="glass"]::before, body[data-theme="vinyl-glass"]::before {
    content: ''; position: fixed; inset: -50px; z-index: -1; pointer-events: none;
    background-image: linear-gradient(rgba(8,9,13,.55), rgba(8,9,13,.82)), var(--ambient-art, none);
    background-size: cover; background-position: center; filter: blur(38px) saturate(1.35);
    transform: scale(1.08); opacity: .82;
  }
  body[data-theme="glass"] .card, body[data-theme="vinyl-glass"] .card,
  body[data-theme="glass"] h1 select, body[data-theme="vinyl-glass"] h1 select,
  body[data-theme="glass"] .tab, body[data-theme="vinyl-glass"] .tab {
    background: linear-gradient(145deg, rgba(255,255,255,.12), rgba(255,255,255,.045));
    border: 1px solid rgba(255,255,255,.16);
    box-shadow: inset 0 1px 0 rgba(255,255,255,.18), 0 18px 50px rgba(0,0,0,.28);
    -webkit-backdrop-filter: blur(26px) saturate(1.35); backdrop-filter: blur(26px) saturate(1.35);
  }
  .playlist-grid { display: grid; grid-template-columns: repeat(auto-fill,minmax(190px,1fr)); gap: 14px; }
  .station-head { margin: 4px 0 10px; } .station-head h3 { margin: 0 0 2px; font-size: 16px; }
  .station-head p { margin: 0; color: var(--muted); font-size: 13px; }
  .station-grid { display: grid; grid-template-columns: repeat(auto-fill,minmax(230px,1fr)); gap: 10px; margin-bottom: 22px; }
  .station-card { display: flex; align-items: center; gap: 12px; padding: 12px; border-radius: 14px;
    background: color-mix(in srgb, var(--text) 4%, transparent); border: 1px solid color-mix(in srgb, var(--text) 10%, transparent); }
  .station-card.on { border-color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
  .station-emoji { font-size: 28px; width: 44px; height: 44px; display: grid; place-items: center;
    border-radius: 12px; background: color-mix(in srgb, var(--text) 7%, transparent); flex: none; }
  .station-text { flex: 1; min-width: 0; } .station-text .playlist-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .station-live { color: var(--accent); font-weight: 600; }
  .station-card button { flex: none; }
  .playlist-card { min-width: 0; padding: 12px; border-radius: 18px; background: var(--panel2);
                   border: 1px solid var(--border2); transition: transform .2s, border-color .2s; }
  .playlist-card:hover { transform: translateY(-3px); border-color: var(--accent); }
  .playlist-disc { position: relative; width: 100%; aspect-ratio: 1; border-radius: 12px; overflow: hidden;
                   background: linear-gradient(145deg,#282834,#111117);
                   box-shadow: 0 14px 26px rgba(0,0,0,.38), inset 0 0 0 2px rgba(255,255,255,.08); }
  .playlist-disc .cover { position: absolute; inset: 0; background-size: cover;
                          background-position: center; }
  .playlist-card.no-cover .playlist-disc::after { content:'♫'; position:absolute; inset:0; display:grid; place-items:center;
                                                    font-size:54px; color:var(--muted); }
  .playlist-name { margin-top: 12px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .playlist-meta { color: var(--muted); font-size: 12px; margin: 4px 0 10px; }
  .playlist-actions { display: grid; grid-template-columns: 1fr 1fr auto; gap: 6px; }
  .playlist-actions button { padding: 7px 8px; font-size: 12px; }
  .playlist-create { display:flex; gap:8px; margin-bottom:14px; }
  .playlist-create input { flex:1; min-width:0; background:var(--panel2); color:var(--text);
                           border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
  .view-nav { display:flex; gap:8px; margin:0 0 16px; }
  .view-nav button { border-radius:999px; padding:9px 18px; border:1px solid var(--border); }
  .view-nav button.active { background:var(--text); color:var(--bg); font-weight:750; }
  .library-head { display:flex; align-items:flex-end; justify-content:space-between; gap:18px; margin-bottom:20px; }
  .library-head h2 { font-size:30px; margin:0 0 4px; }
  .library-head p { color:var(--muted); margin:0; }
  .library-create { display:flex; gap:8px; width:min(420px,100%); }
  .library-tools { display:grid; gap:8px; width:min(520px,100%); }
  .spotify-import { display:flex; gap:8px; }
  .spotify-import button { background:#1ed760; color:#07130a; font-weight:750; white-space:nowrap; }
  .library-create input, .spotify-import input, .playlist-add input { flex:1; min-width:0; background:var(--panel2); color:var(--text);
    border:1px solid var(--border); border-radius:999px; padding:11px 16px; }
  .playlist-card { cursor:pointer; }
  .playlist-card .playlist-actions { opacity:0; transition:opacity .18s; }
  .playlist-card:hover .playlist-actions, .playlist-card:focus-within .playlist-actions { opacity:1; }
  .playlist-page { overflow:hidden; padding:0; }
  .playlist-hero { min-height:310px; display:flex; align-items:flex-end; gap:26px; padding:34px;
    background:linear-gradient(180deg,rgba(255,255,255,.13),rgba(0,0,0,.34)); }
  .playlist-cover-large { position:relative; flex:0 0 230px; width:230px; height:230px; border-radius:12px;
    background:linear-gradient(145deg,#31313d,#111117); background-size:cover; background-position:center;
    box-shadow:0 22px 55px rgba(0,0,0,.5); overflow:hidden; }
  .playlist-cover-large.empty::after { content:'♫'; position:absolute; inset:0; display:grid; place-items:center;
    font-size:74px; color:var(--muted); }
  .cover-upload { position:absolute; inset:auto 12px 12px; z-index:2; display:block; text-align:center; cursor:pointer;
    background:rgba(10,10,14,.76); color:white; border:1px solid rgba(255,255,255,.25); border-radius:999px;
    padding:9px 12px; font-size:12px; backdrop-filter:blur(12px); }
  .cover-upload input { display:none; }
  .playlist-eyebrow { text-transform:uppercase; letter-spacing:.11em; font-size:11px; font-weight:800; }
  .playlist-hero h2 { font-size:clamp(32px,6vw,68px); line-height:.96; margin:10px 0 14px; letter-spacing:-.04em; }
  .playlist-hero .playlist-meta { font-size:14px; }
  .playlist-body { padding:24px 34px 34px; background:linear-gradient(180deg,rgba(0,0,0,.24),transparent 220px); }
  .playlist-toolbar { display:flex; gap:10px; align-items:center; margin-bottom:22px; flex-wrap:wrap; }
  .playlist-play { width:56px; height:56px; padding:0; border-radius:50%; background:#1ed760; color:#07130a;
    font-size:22px; font-weight:900; box-shadow:0 12px 30px rgba(30,215,96,.24); }
  .playlist-add { display:flex; gap:8px; flex:1; min-width:min(100%,340px); }
  .track-head, .playlist-track { display:grid; grid-template-columns:34px minmax(220px,2fr) minmax(120px,1fr) 90px 42px;
    gap:12px; align-items:center; padding:10px 8px; }
  .track-head { color:var(--muted); font-size:12px; border-bottom:1px solid var(--border2); }
  .playlist-track { border-radius:9px; user-select:none; }
  .playlist-track.pending { opacity:.75; }
  .playlist-track:hover { background:var(--panel2); }
  .track-main { display:flex; align-items:center; gap:11px; min-width:0; }
  .track-art { position:relative; flex:0 0 44px; width:44px; height:44px; display:grid; place-items:center;
               overflow:hidden; border-radius:5px; background:linear-gradient(145deg,var(--panel2),var(--panel)); }
  .track-art img { position:absolute; inset:0; width:100%; height:100%; object-fit:cover; }
  .track-art.missing::after { content:'♫'; color:var(--muted); font-size:17px; }
  .track-title { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .track-source, .track-duration, .track-number { color:var(--muted); font-size:13px; }
  .controls { position: fixed; z-index: 20; left: 14px; right: 14px; bottom: 12px; margin: 0;
              min-height: 88px; padding: 12px 18px; border: 1px solid var(--border);
              border-radius: 24px; background: color-mix(in srgb, var(--panel) 88%, transparent);
              box-shadow: 0 20px 70px rgba(0,0,0,.55), inset 0 1px 0 rgba(255,255,255,.08);
              -webkit-backdrop-filter: blur(28px) saturate(1.35); backdrop-filter: blur(28px) saturate(1.35); }
  .bottom-track { display:flex; align-items:center; gap:10px; width:min(280px,24vw); min-width:180px; }
  .bottom-track img { width:52px; height:52px; border-radius:12px; object-fit:cover; background:var(--panel2); }
  .bottom-track .bt-copy { min-width:0; }
  .bottom-track .bt-title { font-weight:700; font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .bottom-track .bt-sub { color:var(--muted); font-size:11px; margin-top:4px; }
  .transport { display:flex; gap:7px; align-items:center; margin:auto; }
  .transport .play-main { width:46px; height:46px; border-radius:50%; padding:0; font-size:18px;
                          color:#111; background:var(--text); }
  .bottom-progress { position:absolute; height:4px; left:18px; right:18px; bottom:6px; background:var(--panel2); border-radius:5px; cursor:pointer; overflow:hidden; }
  .bottom-progress > div { height:100%; width:0; background:linear-gradient(90deg,var(--accent),var(--accent2)); }
  @media (max-width: 760px) {
    .wrap { padding-left:10px; padding-right:10px; padding-bottom:150px; }
    h1 { flex-wrap:wrap; } h1 select { margin-left:0; flex:1; }
    .controls { left:7px; right:7px; bottom:7px; padding:10px; justify-content:center; }
    .bottom-track { width:100%; min-width:0; } .bottom-track img { width:40px; height:40px; }
    .transport { margin:0; } .controls .vol { margin-left:0; } .controls .vol span { display:none; }
    .controls .vol input { width:76px; } .playlist-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
    .library-head { align-items:stretch; flex-direction:column; } .library-create { width:100%; }
    .playlist-hero { min-height:0; align-items:center; flex-direction:column; text-align:center; padding:24px 18px; }
    .playlist-cover-large { width:190px; height:190px; flex-basis:190px; }
    .playlist-body { padding:18px 14px 28px; }
    .track-head { display:none; }
    .playlist-track { grid-template-columns:26px minmax(0,1fr) 52px 36px; gap:7px; }
    .playlist-track .track-source { display:none; }
  }

  /* ---------- playlist mix (Spotify-style transitions) ---------- */
  .mix-toggle.on { background:var(--accent); color:#fff; border-color:var(--accent); }
  .mix-progress { color:var(--muted); font-size:12px; }
  .mix-layout { display:grid; grid-template-columns:minmax(0,1fr); gap:18px; }
  .mix-layout.editing { grid-template-columns:minmax(0,1fr) 340px; }
  .playlist-track.mixed { grid-template-columns:34px minmax(220px,2fr) 64px 52px 90px 42px; }
  .track-head.mixed { grid-template-columns:34px minmax(220px,2fr) 64px 52px 90px 42px; }
  .bpm { font-variant-numeric:tabular-nums; color:var(--muted); }
  .camelot { display:inline-block; min-width:30px; text-align:center; padding:2px 6px; border-radius:5px;
             font-size:11px; font-weight:700; color:#fff; }
  .camelot.pending { background:var(--panel2); color:var(--muted); }
  .transition-row { display:flex; align-items:center; gap:10px; margin:-2px 0 -2px 46px; padding:2px 0; position:relative; }
  .transition-row::before { content:''; position:absolute; left:-12px; top:-8px; bottom:-8px; width:2px;
                            background:linear-gradient(var(--accent),var(--accent2)); opacity:.45; border-radius:2px; }
  .transition-chip { font-size:12px; padding:4px 11px; border-radius:999px; background:var(--panel2);
                     border:1px solid var(--border); color:var(--text); cursor:pointer; }
  .transition-chip.custom { border-color:var(--accent); }
  .transition-chip.active { background:var(--text); color:var(--bg); }
  .mix-editor { position:sticky; top:12px; align-self:start; background:var(--panel2); border-radius:var(--radius);
                padding:16px; display:flex; flex-direction:column; gap:12px; max-height:calc(100vh - 40px); overflow:auto; }
  .mix-editor h3 { margin:0; font-size:16px; display:flex; justify-content:space-between; align-items:center; }
  .mix-editor .beta { font-size:10px; padding:2px 6px; border-radius:5px; background:var(--accent2); color:#000; margin-left:6px; }
  .mix-pair { display:flex; flex-direction:column; gap:8px; font-size:13px; }
  .mix-pair div { display:flex; justify-content:space-between; gap:8px; }
  .mix-pair .t { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .mix-wave { height:74px; border-radius:10px; background:var(--panel); position:relative; overflow:hidden; }
  .mix-wave canvas { width:100%; height:100%; display:block; }
  .preset-row { display:flex; gap:6px; flex-wrap:wrap; }
  .preset-row button { padding:6px 11px; border-radius:999px; font-size:12px; }
  .preset-row button.on { background:var(--text); color:var(--bg); }
  .lane { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:9px 11px;
          border-radius:10px; background:var(--panel); border-left:3px solid var(--lane,var(--accent)); font-size:13px; }
  .lane select { max-width:190px; background:transparent; color:var(--text); border:none; text-align:right; }
  .mix-editor .actions { display:flex; gap:8px; }
  .mix-editor .actions button { flex:1; }
  @media (max-width: 900px) {
    .mix-layout.editing { grid-template-columns:minmax(0,1fr); }
    .mix-editor { position:static; max-height:none; }
    .playlist-track.mixed, .track-head.mixed { grid-template-columns:26px minmax(0,1fr) 44px 40px 36px; }
    .playlist-track.mixed .track-duration { display:none; }
  }

  /* ---------- turntable (vinyl themes) ---------- */
  .deck { position: relative; width: 380px; height: 336px; max-width: 100%;
          margin: 0 auto; user-select: none; -webkit-user-select: none; }
  .plinth { position: absolute; inset: 0 0 20px 0; border-radius: 18px; }
  .platter { position: absolute; left: 22px; top: 28px; width: 264px; height: 264px; border-radius: 50%; }
  .vinyl-wrap { position: absolute; left: 34px; top: 40px; width: 240px; height: 240px; }
  .vinyl { position: absolute; inset: 0; border-radius: 50%; cursor: pointer;
           box-shadow: 0 5px 16px rgba(0,0,0,.55); }
  /* Grooves are concentric (symmetric), so a rotating conic glint + a couple of
     off-centre specks are what actually make the spin visible to the eye. */
  .disc { position: absolute; inset: 0; border-radius: 50%; will-change: transform;
          background:
            conic-gradient(from 0deg, rgba(255,255,255,.11), transparent 22%, transparent 48%,
              rgba(255,255,255,.06) 60%, transparent 78%, rgba(255,255,255,.11) 100%),
            repeating-radial-gradient(circle at 50% 50%, #101010 0px, #1b1b1b 1px, #0e0e0e 2px, #161616 3px);
          box-shadow: inset 0 0 0 2px rgba(0,0,0,.8); }
  .disc .label { position: absolute; inset: 33%; border-radius: 50%;
                 background-size: cover; background-position: center;
                 box-shadow: 0 0 0 3px rgba(0,0,0,.75), inset 0 0 10px rgba(0,0,0,.3); }
  /* tiny reference mark near the rim — gives the eye something to track while spinning */
  .disc .mark { position: absolute; left: 50%; top: 7%; width: 5px; height: 5px;
                margin-left: -2.5px; border-radius: 50%; background: rgba(200,200,210,.5); }
  .vinyl .sheen { position: absolute; inset: 0; border-radius: 50%; pointer-events: none;
    background: conic-gradient(from 40deg, transparent 0deg, rgba(255,255,255,.07) 24deg, transparent 60deg,
                transparent 175deg, rgba(255,255,255,.05) 205deg, transparent 245deg); }
  .vinyl .spindle { position: absolute; left: 50%; top: 50%; width: 9px; height: 9px;
    margin: -4.5px 0 0 -4.5px; border-radius: 50%; z-index: 2;
    background: radial-gradient(circle at 35% 30%, #eee, #888); box-shadow: 0 1px 2px rgba(0,0,0,.7); }
  .arm-mount { position: absolute; right: 26px; top: 22px; width: 40px; height: 40px; z-index: 5; }
  .tonearm { position: absolute; left: 50%; top: 50%; width: 12px; height: 204px;
             margin-left: -6px; margin-top: -6px; transform-origin: 6px 6px;
             cursor: grab; touch-action: none; will-change: transform; }
  .tonearm:active { cursor: grabbing; }
  .tonearm::before { content: ''; position: absolute; left: -14px; right: -14px; top: -32px; bottom: -8px; }
  .tonearm .pivot { position: absolute; left: -4px; top: -4px; width: 20px; height: 20px;
                    border-radius: 50%; box-shadow: 0 2px 5px rgba(0,0,0,.5); }
  .tonearm .weight { position: absolute; left: -2px; top: -28px; width: 16px; height: 24px;
                     border-radius: 4px; box-shadow: 0 2px 4px rgba(0,0,0,.4); }
  .tonearm .shaft { position: absolute; left: 4px; top: 12px; width: 4px; height: 156px; border-radius: 2px; }
  .tonearm .head { position: absolute; left: -2px; top: 166px; width: 16px; height: 28px;
                   border-radius: 3px; box-shadow: 0 2px 4px rgba(0,0,0,.4); }
  .tonearm .needle { position: absolute; left: 5px; top: 193px; width: 2px; height: 7px; }
  /* lift shading transitions smoothly; the vertical rise itself is eased in JS */
  .tonearm { transition: filter .28s ease; }
  .tonearm.lifted { filter: brightness(1.16) drop-shadow(0 15px 10px rgba(0,0,0,.55)); }
  .tonearm.lifted .head { box-shadow: 0 16px 12px rgba(0,0,0,.55); }
  .tonearm.lifted .needle { box-shadow: 0 0 6px 1px rgba(255,255,255,.4); }
  .deck-hint { position: absolute; left: 0; right: 0; bottom: 0; text-align: center;
               font-size: 11px; color: var(--muted); min-height: 14px; }
  .vinyl-info { text-align: center; margin-top: 6px; }
  .vinyl-info .title { font-size: 17px; font-weight: 600; margin-bottom: 4px; }
  .vinyl-info .sub { color: var(--muted); font-size: 13px; }
  .vinyl-info .times { justify-content: center; gap: 6px; margin-top: 6px; }
  .vinyl-info .times span:first-child::after { content: ' /'; }
  @media (max-width: 430px) {
    .deck { transform: scale(.8); transform-origin: top center; margin-bottom: -60px; }
  }

  body[data-theme="vinyl-modern"] .plinth {
    background: linear-gradient(180deg, #2b221a, #201913);
    border: 1px solid #3d3126;
    box-shadow: 0 12px 28px rgba(0,0,0,.45), inset 0 1px 0 rgba(255,255,255,.04);
  }
  body[data-theme="vinyl-modern"] .platter {
    background: radial-gradient(circle, #0d0d0f 62%, #23232a 63%, #101014 72%, #17171c 100%);
    box-shadow: 0 4px 12px rgba(0,0,0,.5), inset 0 0 0 1px rgba(255,255,255,.05);
  }
  body[data-theme="vinyl-modern"] .label { background-color: #e8843c; }
  body[data-theme="vinyl-modern"] .pivot { background: radial-gradient(circle at 35% 30%, #d9d9de, #74747c); }
  body[data-theme="vinyl-modern"] .weight { background: linear-gradient(90deg, #46464e, #2c2c33); }
  body[data-theme="vinyl-modern"] .shaft { background: linear-gradient(90deg, #c2c2c9, #8b8b94); }
  body[data-theme="vinyl-modern"] .head { background: #2b2b31; border: 1px solid #56565e; }
  body[data-theme="vinyl-modern"] .needle { background: #e8e8ee; }

  body[data-theme="vinyl-classic"] .plinth {
    background:
      repeating-linear-gradient(94deg, rgba(0,0,0,.13) 0px, rgba(0,0,0,.13) 3px, transparent 3px, transparent 10px),
      linear-gradient(180deg, #6b4423, #4a2c12);
    border: 1px solid #7a5230;
    box-shadow: 0 14px 30px rgba(0,0,0,.55), inset 0 1px 0 rgba(255,220,160,.15);
  }
  body[data-theme="vinyl-classic"] .platter {
    background: radial-gradient(circle at 50% 46%, #3c3c40 57%, #c9c9cf 58%, #7e7e86 62%, #b9b9c0 65%, #55555c 69%, #3a3a40 100%);
    box-shadow: 0 5px 14px rgba(0,0,0,.6), inset 0 0 0 1px rgba(255,255,255,.08);
  }
  body[data-theme="vinyl-classic"] .label { background-color: #8a2a1e; }
  body[data-theme="vinyl-classic"] .pivot { background: radial-gradient(circle at 35% 30%, #f3d98a, #a3781c); }
  body[data-theme="vinyl-classic"] .weight { background: radial-gradient(circle at 40% 30%, #eecf7d, #93701c); }
  body[data-theme="vinyl-classic"] .shaft { background: linear-gradient(90deg, #e6c268, #a9821f); }
  body[data-theme="vinyl-classic"] .head { background: linear-gradient(180deg, #caa14a, #7d6015); }
  body[data-theme="vinyl-classic"] .needle { background: #f0e2b0; }
  body[data-theme="vinyl-glass"] .plinth {
    background: linear-gradient(145deg,rgba(255,255,255,.16),rgba(255,255,255,.045));
    border: 1px solid rgba(255,255,255,.22);
    box-shadow: 0 24px 60px rgba(0,0,0,.45), inset 0 1px 0 rgba(255,255,255,.25);
    -webkit-backdrop-filter: blur(26px); backdrop-filter: blur(26px);
  }
  body[data-theme="vinyl-glass"] .platter { background:radial-gradient(circle,#08090c 60%,#8d91a0 61%,#282a31 68%,#08090c 73%); }
  body[data-theme="vinyl-glass"] .pivot { background:radial-gradient(circle at 35% 30%,#fff,#777b88); }
  body[data-theme="vinyl-glass"] .weight { background:linear-gradient(90deg,#737784,#292b32); }
  body[data-theme="vinyl-glass"] .shaft { background:linear-gradient(90deg,#f5f7ff,#9499a8); }
  body[data-theme="vinyl-glass"] .head { background:rgba(20,22,28,.82); border:1px solid rgba(255,255,255,.3); }
  body[data-theme="vinyl-glass"] .needle { background:#fff; }
  .disc .album-art { position:absolute; inset:0; border-radius:50%; background-size:cover; background-position:center; }
  .disc .label { inset:44%; z-index:1; background:rgba(8,9,12,.42) !important;
                 box-shadow:0 0 0 3px rgba(255,255,255,.2), inset 0 0 8px rgba(0,0,0,.45); }
  .disc::after { content:''; position:absolute; inset:0; border-radius:50%; pointer-events:none;
    background:repeating-radial-gradient(circle,transparent 0 5px,rgba(255,255,255,.055) 6px,rgba(0,0,0,.10) 7px),
               radial-gradient(circle,transparent 0 13%,rgba(0,0,0,.28) 13.5% 16%,transparent 16.5%),
               conic-gradient(from 12deg,rgba(255,255,255,.14),transparent 14%,transparent 48%,rgba(255,255,255,.09),transparent 68%); }
  .connection-banner { position:sticky; top:8px; z-index:80; margin:0 auto 10px; width:max-content;
    max-width:calc(100% - 24px); padding:8px 14px; border-radius:999px; background:#6b3c13;
    color:#fff3df; box-shadow:0 8px 28px rgba(0,0,0,.3); font-size:13px; }
  .qitem[draggable="true"] { cursor:grab; }
  .qitem.dragging { opacity:.42; border:1px dashed var(--accent); }
  .qitem.drag-over { box-shadow:inset 0 2px 0 var(--accent); }
  button:focus-visible,input:focus-visible,select:focus-visible,[tabindex]:focus-visible {
    outline:3px solid var(--accent); outline-offset:2px; }
  @media (prefers-reduced-motion:reduce) { *,*::before,*::after { animation-duration:.01ms!important;
    animation-iteration-count:1!important; transition-duration:.01ms!important; scroll-behavior:auto!important; } }
</style>
</head>
<body>
<div id="connectionBanner" class="connection-banner" hidden role="status">Reconnecting to live updates…</div>
<div class="wrap">
  <h1><span class="dot" id="statusDot"></span>🎵 Kivi Yeşili
    <select id="themeSel" onchange="applyTheme(this.value)" title="Theme">
      <option value="default">🌙 Kivi Dark</option>
      <option value="vinyl-modern">💿 Vinyl · Modern</option>
      <option value="vinyl-classic">🎻 Vinyl · Classic</option>
      <option value="vinyl-glass">🫧 Vinyl · Liquid Glass</option>
      <option value="glass">💎 Liquid Glass</option>
      <option value="modern">✨ Modern</option>
      <option value="light">☀️ Light</option>
    </select>
    <button id="settingsBtn" class="settings-toggle" onclick="toggleSettings()"
            aria-expanded="false" aria-controls="settingsPanel">⚙️ Settings</button>
    <button class="settings-toggle" onclick="location.href=basePath+'admin/'">🛠️ Admin</button>
  </h1>
  <div class="tabs" id="tabs"></div>
  <nav class="view-nav" aria-label="Main views">
    <button id="playerViewBtn" class="active" onclick="showView('player')">▶ Player</button>
    <button id="playlistViewBtn" onclick="showView('playlists')">▦ Playlists</button>
    <button onclick="if(selected)location.href=basePath+'dj/?guild_id='+encodeURIComponent(selected)">🎧 DJ booth</button>
  </nav>
  <div id="content"><div class="empty">Loading…</div></div>
</div>
<div class="msg" id="msg"></div>
<div id="login"><div class="box">
  <b>Password required</b>
  <input type="password" id="pw" placeholder="Web UI password">
  <button class="primary" onclick="savePw()" style="width:100%">Unlock</button>
</div></div>
<script>
const urlParams = new URLSearchParams(window.location.search);
const urlGuild = urlParams.get('guild_id');
const linkToken = new URLSearchParams(window.location.hash.slice(1)).get('token') || '';

if (urlGuild) {
  sessionStorage.setItem('mb_guild', urlGuild);
} else {
  sessionStorage.removeItem('mb_guild');
}

let guilds = [], selected = sessionStorage.getItem('mb_guild') || localStorage.getItem('mb_guild') || null;
let state = null, lastStateAt = 0, playlists = [], playlistsGuild = null;
let liveSocket = null, liveGuild = null, liveRetry = null, liveFailures = 0, queueDragFrom = -1;
let activeView = localStorage.getItem('mb_view') || 'player', openPlaylistName = null;
let lyricsData = null, lastLyricsTitle = null, lyricsVisible = localStorage.getItem('mb_lyrics_hidden') !== '1';
let settingsOpen = false; // intentionally closed on every fresh page load
let queueCollapsed = localStorage.getItem('mb_queue_collapsed') === '1';
let historyCollapsed = localStorage.getItem('mb_history_collapsed') === '1';
const DEFAULT_SECTION_ORDER = ['queue', 'history', 'lyrics'];
let sectionOrder;
try {
  const savedOrder = JSON.parse(localStorage.getItem('mb_section_order') || 'null');
  sectionOrder = Array.isArray(savedOrder) && DEFAULT_SECTION_ORDER.every(key => savedOrder.includes(key))
    ? savedOrder.filter(key => DEFAULT_SECTION_ORDER.includes(key)).slice(0, 3) : [...DEFAULT_SECTION_ORDER];
} catch (_) { sectionOrder = [...DEFAULT_SECTION_ORDER]; }

// ---------- themes ----------
const THEMES = ['default', 'vinyl-modern', 'vinyl-classic', 'vinyl-glass', 'glass', 'modern', 'light'];
let theme = localStorage.getItem('mb_theme') || 'default';
function isVinyl() { return theme.startsWith('vinyl-'); }
function applyTheme(t) {
  if (!THEMES.includes(t)) t = 'default';
  theme = t;
  document.body.dataset.theme = t;
  localStorage.setItem('mb_theme', t);
  const sel = document.getElementById('themeSel');
  if (sel && sel.value !== t) sel.value = t;
  if (state) render();
}
applyTheme(theme);

const basePath = window.location.pathname.endsWith('/') ? window.location.pathname : window.location.pathname + '/';

function hdrs() { return {'Content-Type': 'application/json'}; }
async function api(path, opts) {
  const r = await fetch(path, Object.assign({headers: hdrs()}, opts || {}));
  if (r.status === 401) { document.getElementById('login').style.display = 'flex'; throw new Error('auth'); }
  document.getElementById('login').style.display = 'none';
  if (!r.ok) {
    let e = 'Request failed'; try { e = (await r.json()).error || e; } catch(_){}
    throw new Error(e);
  }
  return r.json();
}
async function exchangeLinkToken() {
  if(!linkToken || !urlGuild)return true;
  const r = await fetch(basePath + 'api/session', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({token:linkToken,guild_id:urlGuild})
  });
  history.replaceState(null,'',location.pathname+'?guild_id='+encodeURIComponent(urlGuild));
  if(!r.ok){document.getElementById('login').style.display='flex';return false}
  return true;
}
async function savePw() {
  const password = document.getElementById('pw').value;
  const r = await fetch(basePath + 'api/session', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password})
  });
  if(!r.ok){ toast('❌ Invalid password'); return; }
  document.getElementById('pw').value = '';
  document.getElementById('login').style.display = 'none';
  refreshGuilds();
}
function toast(text) {
  const el = document.getElementById('msg');
  el.textContent = text; el.classList.add('show');
  clearTimeout(el._t); el._t = setTimeout(() => el.classList.remove('show'), 2500);
}
function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }
function fmt(sec) {
  if (sec == null || isNaN(sec)) return '?:??';
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec/3600), m = Math.floor(sec%3600/60), s = sec%60;
  return (h ? h + ':' + String(m).padStart(2,'0') : m) + ':' + String(s).padStart(2,'0');
}
function cssUrl(url) {
  return encodeURI(String(url || '')).replace(/['()]/g, ch => '%' + ch.charCodeAt(0).toString(16));
}
function mediaUrl(url) {
  const value = String(url || '');
  if (!value || /^(?:data:|blob:|https?:)/i.test(value)) return value;
  return basePath + value.replace(/^\/+/, '');
}

function showView(view) {
  activeView = view === 'playlists' ? 'playlists' : 'player';
  localStorage.setItem('mb_view', activeView);
  if (activeView === 'player') openPlaylistName = null;
  renderViewNav();
  render();
}
function renderViewNav() {
  const playerBtn = document.getElementById('playerViewBtn');
  const playlistBtn = document.getElementById('playlistViewBtn');
  if (playerBtn) playerBtn.classList.toggle('active', activeView === 'player');
  if (playlistBtn) playlistBtn.classList.toggle('active', activeView === 'playlists');
  const settingsBtn = document.getElementById('settingsBtn');
  if (settingsBtn) settingsBtn.style.display = activeView === 'player' ? '' : 'none';
}

function radioSettingHTML(s) {
  const moods = (s.radio_stations || []).filter(m => m.songs);
  if (!moods.length) return '';
  const on = moods.find(m => m.id === s.radio);
  return `<div class="setting radio-setting">
      <div class="setting-text"><div class="setting-title">📻 Mood radio${on ? ': ' + esc(on.emoji + ' ' + on.label) : ''}</div>
        <div class="setting-desc">Endless songs from the library that fit a mood, one after another when the queue runs out. No repeats until the station has played them all.</div></div>
      <div class="radio-moods">${moods.map(m => `<button class="${m.id === s.radio ? 'toggled' : ''}" title="${m.songs} songs" onclick="act('radio',{station:'${m.id === s.radio ? 'off' : m.id}'})">${esc(m.emoji + ' ' + m.label)}</button>`).join('')}${on ? `<button onclick="act('radio',{station:'off'})">Off</button>` : ''}</div>
    </div>`;
}

function playerControlsHTML(s) {
  const current = s.current;
  return `<div class="controls">
    <div class="bottom-track">${current && current.thumbnail ? `<img src="${esc(mediaUrl(current.thumbnail))}" alt="">` : '<img alt="">'}
      <div class="bt-copy"><div class="bt-title">${current ? esc(current.title) : 'Nothing playing'}</div>
      <div class="bt-sub">${current ? esc(current.requester) : (s.connected ? 'Choose something to play' : 'Join voice in Discord')}</div></div></div>
    <div class="transport">
      <button class="${s.autoplay ? 'toggled' : ''}" onclick="act('autoplay')" title="Autoplay" aria-label="Autoplay">🎲</button>
      <button onclick="act('shuffle')" title="Shuffle" aria-label="Shuffle">🔀</button>
      <button onclick="act('previous')" title="Previous track" aria-label="Previous track">⏮</button>
      <button class="play-main" onclick="act('${s.paused ? 'resume' : 'pause'}')" title="${s.paused ? 'Resume' : 'Pause'}">${s.paused ? '▶' : 'Ⅱ'}</button>
      <button onclick="doSkip()" title="Next track" aria-label="Next track">⏭</button>
      <button class="${s.loop !== 'off' ? 'toggled' : ''}" onclick="cycleLoop()" title="${s.loop === 'song' ? 'Repeat song' : s.loop === 'queue' ? 'Repeat queue' : 'Loop off'}" aria-label="Loop">${s.loop === 'song' ? '🔂' : '🔁'}</button>
    </div>
    <button class="danger" onclick="if(confirm('Stop and clear the queue?'))act('stop')" title="Stop" aria-label="Stop">⏹</button>
    <div class="vol">🔊 <input type="range" min="0" max="100" value="${s.volume}" onchange="act('volume',{level:+this.value})"><span>${s.volume}%</span></div>
    <div class="bottom-progress" onclick="seekProgress(event)"><div id="bottomPbar"></div></div>
  </div>`;
}

// The DJ's mood stations: not playlists but endless radios. ▶ plays one now (in place of the queue); it then
// goes through every song of the mood in a shuffled order, and shuffles again for the next lap.
function stationCardsHTML() {
  const moods = ((state && state.radio_stations) || []).filter(m => m.songs);
  if (!moods.length) return '';
  const on = state.radio;
  return `<div class="station-head"><h3>📻 Stations</h3><p>Endless mood radio: every song of the mood, shuffled, then shuffled again.</p></div>
    <div class="station-grid">${moods.map(m => `<article class="station-card${m.id === on ? ' on' : ''}">
      <div class="station-emoji" aria-hidden="true">${esc(m.emoji)}</div>
      <div class="station-text"><div class="playlist-name">${esc(m.label)}</div>
        <div class="playlist-meta">${m.id === on ? '<span class="station-live">● On air</span> · ' : ''}${m.songs} songs · endless</div></div>
      ${m.id === on
        ? `<button onclick="act('radio',{station:'off'})" title="Stop the radio (the song playing finishes)">■ Stop</button>`
        : `<button class="primary" onclick="act('radio',{station:'${m.id}',now:true});toast('📻 ${esc(m.label)} radio')" title="Play this station now, in place of the queue">▶ Play</button>`}
    </article>`).join('')}</div>`;
}

function playlistCardsHTML() {
  if (!playlists.length) return '<div class="empty">No playlists yet. Create one, then search for songs to add.</div>';
  return playlists.map((playlist, index) => {
    const cover = playlist.cover ? ` style="background-image:url('${cssUrl(mediaUrl(playlist.cover))}')"` : '';
    return `<article class="playlist-card ${playlist.cover ? '' : 'no-cover'}" tabindex="0" onclick="openPlaylist(${index})" onkeydown="if(event.key==='Enter')openPlaylist(${index})">
      <div class="playlist-disc"><div class="cover"${cover}></div></div>
      <div class="playlist-name">${esc(playlist.name)}</div>
      <div class="playlist-meta">${playlist.count} song${playlist.count === 1 ? '' : 's'}${playlist.auto ? ' · automatic' : playlist.shared ? ' · shared' : ''}</div>
      <div class="playlist-actions">
        <button class="primary" onclick="event.stopPropagation();playlistByIndex('play',${index})">▶ Play</button>
        <button onclick="event.stopPropagation();playlistByIndex('load',${index})">＋ Queue</button>
        ${playlist.auto ? '' : `<button class="danger" onclick="event.stopPropagation();deletePlaylist(${index})" title="Delete playlist">✕</button>`}
      </div></article>`;
  }).join('');
}

function renderPlaylistPage() {
  // Redrawing would close a dropdown the user has open in the mix editor;
  // wait until they pick something or leave it.
  const focused = document.activeElement;
  if (focused && focused.tagName === 'SELECT' && focused.closest('.mix-editor')) {
    mixRenderDeferred = true;
    return;
  }
  mixRenderDeferred = false;
  const content = document.getElementById('content');
  const oldSearch = document.getElementById('playlistSongSearch');
  const oldSpotify = document.getElementById('spotifyImportUrl');
  const oldValue = oldSearch ? oldSearch.value : '';
  const oldSpotifyValue = oldSpotify ? oldSpotify.value : '';
  const wasFocused = document.activeElement === oldSearch;
  const spotifyWasFocused = document.activeElement === oldSpotify;
  const playlist = playlists.find(item => item.name === openPlaylistName);
  let html = '';
  if (!playlist) {
    openPlaylistName = null;
    html = `<section class="card"><div class="library-head"><div><h2>Your library</h2><p>Create your own collection or bring one over from Spotify.</p></div>
      <div class="library-tools"><div class="library-create"><input id="playlistName" maxlength="50" placeholder="New playlist name" onkeydown="if(event.key==='Enter')createPlaylist()">
      <button class="primary" onclick="createPlaylist()">＋ Create</button></div>
      <div class="spotify-import"><input id="spotifyImportUrl" placeholder="Spotify playlist or album link" aria-label="Spotify playlist or album link" onkeydown="if(event.key==='Enter')importSpotifyPlaylist()">
      <button id="spotifyImportBtn" onclick="importSpotifyPlaylist()">♫ Import Spotify</button></div></div></div>
      ${stationCardsHTML()}
      <div class="playlist-grid">${playlistCardsHTML()}</div></section>`;
  } else {
    const cover = playlist.cover ? `style="background-image:url('${cssUrl(mediaUrl(playlist.cover))}')"` : '';
    if (!playlist.auto && (!mixData || mixData.name !== playlist.name)) loadMix(playlist.name);
    const mix = mixData && mixData.name === playlist.name ? mixData : null;
    const mixing = Boolean(mix && mix.enabled);
    const rows = playlist.tracks.length ? playlist.tracks.map((track, index) => {
      const info = mixing ? (mix.tracks[index] || {}) : null;
      const middle = mixing
        ? `<div class="bpm">${info.bpm || '···'}</div><div>${camelotBadge(info.camelot)}</div>`
        : playlist.auto
          ? `<div class="track-source">${track.stems === 'pending' ? '⏳ Stems on the way' : track.karaoke ? '🎤 Karaoke ready' : 'Stems'}</div>`
          : `<div class="track-source">${esc(track.source_type === 'spotify' ? 'Spotify' : 'YouTube')}</div>`;
      const row = `<div class="playlist-track${mixing ? ' mixed' : ''}" ondblclick="playFromTrack(${index})" title="Double-click to play from here">
      <div class="track-number">${index + 1}</div>
      <div class="track-main"><span class="track-art ${track.thumbnail ? '' : 'missing'}">${track.thumbnail ? `<img src="${esc(mediaUrl(track.thumbnail))}" alt="" onerror="this.parentElement.classList.add('missing');this.remove()">` : ''}</span><div class="track-title">${esc(track.title)}</div></div>
      ${middle}
      <div class="track-duration">${esc(track.duration)}</div>
      ${playlist.auto ? '<span></span>' : `<button class="danger" onclick="removePlaylistSong(${index})" title="Remove song">✕</button>`}
    </div>`;
      const transition = mixing && mix.transitions[index] ? transitionChip(mix.transitions[index]) : '';
      return row + transition;
    }).join('') : '<div class="empty">This playlist is empty. Search above to add its first song.</div>';
    const pendingRows = playlist.auto ? (playlist.pending || []).map(item => `<div class="playlist-track pending">
      <div class="track-number">·</div>
      <div class="track-main"><span class="track-art missing"></span><div class="track-title">${esc(item.title)}</div></div>
      <div class="track-source">${item.status === 'separating' ? '⏳ Separating…' : item.status === 'failed' ? "⚠ Couldn't separate" : 'Queued'}</div>
      <div class="track-duration"></div><span></span></div>`).join('') : '';
    const head = mixing
      ? '<div class="track-head mixed"><span>#</span><span>Title</span><span>BPM</span><span>Key</span><span>Duration</span><span></span></div>'
      : `<div class="track-head"><span>#</span><span>Title</span><span>${playlist.auto ? 'Stems' : 'Source'}</span><span>Duration</span><span></span></div>`;
    const analysis = mix && mix.analysis;
    const failed = (analysis && analysis.failed) || [];
    const progress = !mixing || !analysis || analysis.done >= analysis.total ? ''
      : analysis.running
        ? `<span class="mix-progress">⏳ Analysing ${analysis.done}/${analysis.total}</span>`
        : `<span class="mix-progress" title="${esc(failed.join('\n'))}">${analysis.done}/${analysis.total} analysed${failed.length ? ` · ${failed.length} couldn't be analysed (they use a plain fade)` : ''} · <a href="#" onclick="mixAction('analyze');return false">retry</a></span>`;
    const mixButtons = `<button class="mix-toggle ${mixing ? 'on' : ''}" onclick="mixAction('${mixing ? 'disable' : 'enable'}')" title="Mix: DJ-style transitions between songs">⧉ Mix</button>`
      + (mixing ? `<button onclick="mixAction('reorder')" title="Reorder by BPM and key so transitions flow">✦ Smart reorder</button>` : '') + progress
      + prepButtonsHTML(mix && mix.prep);
    const editing = mixing && mixEditIndex !== null && mix.transitions[mixEditIndex];
    html = `<section class="card playlist-page"><div class="playlist-hero">
      <div class="playlist-cover-large ${playlist.cover ? '' : 'empty'}" ${cover}>
        ${playlist.auto ? '' : '<label class="cover-upload">▣ Change photo<input type="file" accept="image/png,image/jpeg,image/webp" onchange="uploadPlaylistCover(this.files[0])"></label>'}
      </div><div><div class="playlist-eyebrow">${playlist.auto ? 'Automatic playlist' : 'Playlist'}</div><h2>${esc(playlist.name)}</h2>
      <div class="playlist-meta">${playlist.count} song${playlist.count === 1 ? '' : 's'} · ${playlist.auto ? esc(playlist.description || '') : playlist.shared ? 'shared with the server' : 'your library'}</div></div></div>
      <div class="playlist-body"><div class="playlist-toolbar">
        <button class="playlist-play" onclick="playlistAction('play',openPlaylistName)" title="Play playlist">▶</button>
        <button onclick="playlistAction('load',openPlaylistName)">＋ Add to queue</button>
        <button onclick="openPlaylistName=null;render()">← Library</button>
        ${playlist.auto ? '' : mixButtons}
        ${playlist.auto === 'mix' ? '' : `<div class="playlist-add"><input id="playlistSongSearch" list="playlistSuggestions" placeholder="${playlist.auto ? 'Add a song to split it into stems' : 'Search a song or paste a Spotify / YouTube link'}" oninput="handleAutocomplete(this.value,'playlistSuggestions')" onkeydown="if(event.key==='Enter')addSongToPlaylist()">
          <datalist id="playlistSuggestions"></datalist><button class="primary" onclick="addSongToPlaylist()">＋ Add song</button></div>`}
      </div><div class="mix-layout${editing ? ' editing' : ''}"><div>${head}${pendingRows}${rows}</div>${editing ? mixEditorHTML(mix) : ''}</div></div>
    </section>`;
  }
  content.innerHTML = html + playerControlsHTML(state);
  scheduleStemsPoll(playlist);
  const restored = document.getElementById('playlistSongSearch');
  if (restored) { restored.value = oldValue; if (wasFocused) restored.focus(); }
  const restoredSpotify = document.getElementById('spotifyImportUrl');
  if (restoredSpotify) {
    restoredSpotify.value = oldSpotifyValue;
    if (spotifyWasFocused) restoredSpotify.focus();
  }
  const lyricsCard = document.getElementById('lyricsCard');
  if (lyricsCard) lyricsCard.style.display = 'none';
  drawMixWave();
  tickProgress();
}

// ---------------------------------------------------------------- mix editor
let mixData = null, mixLoading = null, mixEditIndex = null, mixDraft = null, mixPoll = null;
let mixRenderDeferred = false;
// Catch up on a redraw that was held while a mix-editor dropdown was open.
document.addEventListener('focusout', event => {
  if (event.target.tagName === 'SELECT' && event.target.closest('.mix-editor')) {
    setTimeout(() => { if (mixRenderDeferred && activeView === 'playlists') render(); }, 0);
  }
});
const mixAudio = new Audio();
const CAMELOT_COLORS = ['#e8615a','#f08a4b','#f4b04a','#d9c84a','#9fcf4f','#5ec46a','#48c1a0','#3fb6c9','#4a93d9','#6a78e0','#9168d8','#c35fb6'];
function camelotBadge(code) {
  if (!code) return '<span class="camelot pending">···</span>';
  const n = parseInt(code, 10) || 1;
  return `<span class="camelot" style="background:${CAMELOT_COLORS[(n - 1) % 12]}${code.endsWith('A') ? 'cc' : ''}">${esc(code)}</span>`;
}
function mixLabel(id, lane) {
  if (!mixData) return id;
  const list = lane ? mixData.catalog.lanes[lane] : mixData.catalog.presets;
  const item = (list || []).find(entry => entry.id === id);
  return item ? item.en : id;
}
function transitionChip(transition) {
  const spec = transition.spec, resolved = transition.resolved;
  const auto = spec.preset === 'auto';
  const shown = auto ? resolved : spec;
  const label = auto
    ? (resolved ? `✦ Auto · ${mixLabel(resolved.preset)} · ${resolved.bars} bars` : '✦ Auto')
    : `✎ ${spec.preset === 'custom' ? 'Custom' : mixLabel(spec.preset)} · ${shown.bars} bars`;
  return `<div class="transition-row"><button class="transition-chip ${auto ? '' : 'custom'} ${mixEditIndex === transition.index ? 'active' : ''}"
    onclick="openTransition(${transition.index})">${esc(label)}</button></div>`;
}
function prepButtonsHTML(prep) {
  if (!prep || !prep.available || !prep.total) return '';
  const all = prep.ready >= prep.total;
  const failed = prep.failed || [];
  const status = prep.running
    ? `<span class="mix-progress">⏳ Preparing ${prep.done}/${prep.job_total}…</span>`
    : failed.length ? `<span class="mix-progress" title="${esc(failed.join('\n'))}">${failed.length} couldn't be prepared</span>` : '';
  return `<button class="${all ? 'mix-toggle on' : ''}" onclick="mixAction('prepare')" ${prep.running ? 'disabled' : ''}
      title="Analyse every song and split it into stems (drums, bass, vocals, melody) now, and keep them: the DJ booth, transitions and karaoke then start instantly">${all ? '✓ Prepared' : '⚡ Prepare'} ${prep.ready}/${prep.total}</button>`
    + `<button onclick="if(confirm('Analyse and split every song in this playlist again, from scratch?'))mixAction('recompute')" title="Redo the analysis and stems for every song">↻ Recompute</button>`
    + status;
}
async function loadMix(name) {
  if (mixLoading === name) return;
  mixLoading = name;
  try {
    mixData = await api(basePath + 'api/guilds/' + selected + '/playlists/mix?name=' + encodeURIComponent(name));
  } catch (e) { mixData = {name, enabled:false, tracks:[], transitions:[], analysis:{done:0,total:0}, catalog:{presets:[],lanes:{}}}; }
  mixLoading = null;
  scheduleMixPoll();
  if (activeView === 'playlists') render();
}
function scheduleMixPoll() {
  clearTimeout(mixPoll);
  if (mixData && ((mixData.enabled && mixData.analysis && mixData.analysis.running)
      || (mixData.prep && mixData.prep.running))) {
    mixPoll = setTimeout(() => { if (openPlaylistName) { mixData = null; loadMix(openPlaylistName); } }, 3000);
  }
}
async function mixAction(action, extra) {
  if (!openPlaylistName) return;
  try {
    if (action === 'reorder') toast('⏳ Reordering by BPM and key…');
    mixData = await api(basePath + 'api/guilds/' + selected + '/playlists/mix',
      {method:'POST', body:JSON.stringify(Object.assign({action, name:openPlaylistName}, extra || {}))});
    if (action === 'enable') toast('⧉ Mix on — every song now flows into the next.');
    if (action === 'prepare' || action === 'recompute') toast('⚡ Preparing the playlist in the background. You can leave this page.');
    if (action === 'disable') { toast('Mix off.'); mixEditIndex = null; }
    if (action === 'reorder') {
      toast('✦ Reordered for smoother transitions.');
      const res = await api(basePath + 'api/guilds/' + selected + '/playlists');
      playlists = res.playlists || playlists;
    }
    scheduleMixPoll();
    render();
  } catch (e) { toast('❌ ' + e.message); }
}
function openTransition(index) {
  if (mixEditIndex === index) { closeTransition(); return; }
  mixEditIndex = index;
  const transition = mixData.transitions[index];
  const base = transition.spec.preset === 'auto' ? {preset:'auto'} : Object.assign({}, transition.spec);
  mixDraft = base;
  render();
}
function closeTransition() { mixEditIndex = null; mixDraft = null; mixAudio.pause(); render(); }
function draftShown() {
  const transition = mixData.transitions[mixEditIndex];
  if (mixDraft.preset === 'auto') return transition.resolved || {preset:'auto', bars:8, volume:'smooth_fade', eq:'none', filter:'none', effects:'none', loop:'none'};
  return mixDraft;
}
function setPreset(id) {
  if (id === 'auto') { mixDraft = {preset:'auto'}; render(); return; }
  const preset = mixData.catalog.presets.find(entry => entry.id === id);
  const defaults = {fade:['smooth_fade','bass_fade','none','none'], rise:['fade_in_out','end_bass_swap','noise_out','none'],
    blend:['overlay','mid_bass_swap','none','none'], wave:['smooth_fade','three_band','hp_in_lp_out','none'],
    melt:['fade','long_bass_cut','lp_out','reverb_end_out'], slam:['fade_in_cut_out','fast_bass_cut','none','echo_half_cut'],
    none:['overlay','none','none','none']}[id];
  mixDraft = {preset:id, bars:preset ? preset.bars : 8, volume:defaults[0], eq:defaults[1], filter:defaults[2], effects:defaults[3], loop:'none'};
  render();
}
function setLane(lane, value) {
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  const shown = Object.assign({}, draftShown());
  delete shown.auto; delete shown.label;
  shown[lane] = lane === 'bars' ? parseInt(value, 10) : value;
  if (mixDraft.preset === 'auto' || lane !== 'bars') shown.preset = 'custom';
  mixDraft = shown;
  render();
}
function mixEditorHTML(mix) {
  const transition = mix.transitions[mixEditIndex];
  const a = mix.tracks[mixEditIndex] || {}, b = mix.tracks[mixEditIndex + 1] || {};
  const shown = draftShown();
  const presets = [{id:'auto', en:'✦ Auto'}].concat(mix.catalog.presets);
  const lanes = [['volume','Volume','#4a93d9'],['eq','EQ','#f4b04a'],['filter','Filter','#c35fb6'],['effects','Effects','#5ec46a'],['loop','Loop','#e8615a']];
  const laneHTML = lanes.map(([lane, title, color]) => `<div class="lane" style="--lane:${color}"><span>${title}</span>
    <select onchange="setLane('${lane}',this.value)">${(mix.catalog.lanes[lane] || []).map(option =>
      `<option value="${option.id}" ${shown[lane] === option.id ? 'selected' : ''}>${esc(option.en)}</option>`).join('')}</select></div>`).join('');
  const bars = mix.catalog.bars.map(n => `<option value="${n}" ${shown.bars === n ? 'selected' : ''}>${n} bar${n === 1 ? '' : 's'}</option>`).join('');
  const current = mixDraft.preset === 'custom' ? 'custom' : mixDraft.preset;
  return `<aside class="mix-editor"><h3><span>Edit transition<span class="beta">Beta</span></span>
      <button onclick="closeTransition()" title="Close">✕</button></h3>
    <div class="mix-pair">
      <div><span class="t">${esc(a.title || '')} · <span class="bpm">${esc(a.artist || '')}</span></span><span>${a.bpm || '···'} BPM ${camelotBadge(a.camelot)}</span></div>
      <div class="mix-wave"><canvas id="mixWave" width="600" height="148"></canvas></div>
      <div><span class="t">${esc(b.title || '')} · <span class="bpm">${esc(b.artist || '')}</span></span><span>${b.bpm || '···'} BPM ${camelotBadge(b.camelot)}</span></div>
    </div>
    <div class="preset-row">${presets.map(preset => `<button class="${current === preset.id ? 'on' : ''}" onclick="setPreset('${preset.id}')">${esc(preset.en)}</button>`).join('')}</div>
    ${mixDraft.preset === 'auto' ? `<div class="mix-progress">${transition.resolved ? `Auto picked <b>${esc(mixLabel(transition.resolved.preset))}</b> from tempo, key and energy.` : 'Auto will choose once both songs are analysed.'}</div>` : ''}
    <div class="lane" style="--lane:var(--muted)"><span>Length</span><select onchange="setLane('bars',this.value)">${bars}</select></div>
    ${laneHTML}
    <div class="actions"><button id="mixPreviewBtn" onclick="previewTransition()">▶ Preview</button>
      <button class="primary" onclick="saveTransition()">Save</button></div>
  </aside>`;
}
function drawMixWave() {
  const canvas = document.getElementById('mixWave');
  if (!canvas || !mixData || mixEditIndex === null) return;
  const ctx = canvas.getContext('2d'), w = canvas.width, h = canvas.height;
  const shown = draftShown();
  const style = getComputedStyle(document.body);
  ctx.clearRect(0, 0, w, h);
  // Two stylised waveforms, outgoing on top, incoming below, with the volume
  // lane drawn over them the way Spotify's editor shows the crossfade.
  const bars = Math.max(1, shown.bars || 8);
  for (let i = 0; i < w; i += 3) {
    const t = i / w, beat = Math.abs(Math.sin(t * Math.PI * bars * 4)) * 0.6 + 0.4;
    const outAmp = (1 - Math.max(0, Math.min(1, (t - 0.15) / 0.8))) * beat * 30 + 3;
    const inAmp = Math.max(0, Math.min(1, t / 0.85)) * beat * 30 + 3;
    ctx.fillStyle = '#e8843c'; ctx.fillRect(i, h * 0.28 - outAmp / 2, 2, outAmp);
    ctx.fillStyle = '#4a93d9'; ctx.fillRect(i, h * 0.72 - inAmp / 2, 2, inAmp);
  }
  ctx.strokeStyle = style.getPropertyValue('--text') || '#fff'; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.moveTo(0, h * 0.12);
  ctx.bezierCurveTo(w * 0.45, h * 0.12, w * 0.55, h * 0.44, w, h * 0.44); ctx.stroke();
  ctx.strokeStyle = '#f4b04a';
  ctx.beginPath(); ctx.moveTo(0, h * 0.9);
  ctx.bezierCurveTo(w * 0.45, h * 0.9, w * 0.55, h * 0.56, w, h * 0.56); ctx.stroke();
  ctx.fillStyle = style.getPropertyValue('--muted') || '#aaa'; ctx.font = '20px sans-serif';
  ctx.fillText(`${shown.bars || 0} bars`, w / 2 - 30, h / 2 + 7);
}
async function previewTransition() {
  const button = document.getElementById('mixPreviewBtn');
  if (!mixAudio.paused) { mixAudio.pause(); if (button) button.textContent = '▶ Preview'; return; }
  if (button) { button.disabled = true; button.textContent = '⏳ Rendering…'; }
  const spec = mixDraft.preset === 'auto' ? null : mixDraft;
  const url = basePath + 'api/guilds/' + selected + '/playlists/mix/preview?name=' + encodeURIComponent(openPlaylistName)
    + '&index=' + mixEditIndex + (spec ? '&spec=' + encodeURIComponent(JSON.stringify(spec)) : '');
  try {
    const response = await fetch(url, {headers: hdrs()});
    if (!response.ok) { let e = 'Preview failed'; try { e = (await response.json()).error || e; } catch (_) {} throw new Error(e); }
    mixAudio.src = URL.createObjectURL(await response.blob());
    await mixAudio.play();
    const btn = document.getElementById('mixPreviewBtn');
    if (btn) { btn.disabled = false; btn.textContent = '⏸ Stop'; }
    mixAudio.onended = () => { const b2 = document.getElementById('mixPreviewBtn'); if (b2) b2.textContent = '▶ Preview'; };
  } catch (e) {
    toast('❌ ' + e.message);
    const btn = document.getElementById('mixPreviewBtn');
    if (btn) { btn.disabled = false; btn.textContent = '▶ Preview'; }
  }
}
async function saveTransition() {
  const spec = mixDraft.preset === 'auto' ? {preset:'auto'} : mixDraft;
  await mixAction('set', {index: mixEditIndex, spec});
  toast('✓ Transition saved.');
}

async function playlistAction(action, name, extra) {
  try {
    const res = await api(basePath + 'api/guilds/' + selected + '/playlists',
      {method:'POST', body:JSON.stringify(Object.assign({action, name}, extra || {}))});
    playlists = res.playlists || playlists;
    if (res.state) { state = res.state; lastStateAt = Date.now(); }
    if (action === 'add_song') {
      const search = document.getElementById('playlistSongSearch');
      if (search) search.value = '';
    }
    if (action === 'import_spotify' && res.imported_name) openPlaylistName = res.imported_name;
    toast((action === 'play' ? '▶ ' : '✓ ') + res.message);
    render();
    return res;
  } catch (e) { toast('❌ ' + e.message); return null; }
}
function playlistByIndex(action, index) {
  const playlist = playlists[index];
  if (playlist) playlistAction(action, playlist.name);
}
function openPlaylist(index) {
  const playlist = playlists[index];
  if (playlist) { openPlaylistName = playlist.name; activeView = 'playlists'; render(); }
}
function createPlaylist() {
  const input = document.getElementById('playlistName');
  const name = input ? input.value.trim() : '';
  if (!name) { toast('Name the playlist first.'); if (input) input.focus(); return; }
  openPlaylistName = name;
  playlistAction('create', name);
}
let spotifyImportBusy = false;
async function importSpotifyPlaylist() {
  const input = document.getElementById('spotifyImportUrl');
  const button = document.getElementById('spotifyImportBtn');
  const url = input ? input.value.trim() : '';
  if (!/^(?:https?:\/\/open\.spotify\.com\/(?:playlist|album)\/|spotify:(?:playlist|album):)/i.test(url)) {
    toast('❌ Paste a Spotify playlist or album link.');
    if (input) input.focus();
    return;
  }
  if (spotifyImportBusy) return;
  spotifyImportBusy = true;
  if (button) { button.disabled = true; button.textContent = '⏳ Importing…'; }
  toast('⏳ Importing Spotify tracks…');
  const result = await playlistAction('import_spotify', '', {url});
  spotifyImportBusy = false;
  if (!result && button) { button.disabled = false; button.textContent = '♫ Import Spotify'; }
}
function addSongToPlaylist() {
  const input = document.getElementById('playlistSongSearch');
  const query = input ? input.value.trim() : '';
  if (!query) { toast('Search for a song first.'); if (input) input.focus(); return; }
  toast('⏳ Finding that song…');
  playlistAction('add_song', openPlaylistName, {query});
}
function playFromTrack(index) {
  if (window.getSelection) window.getSelection().removeAllRanges();
  const playlist = playlists.find(item => item.name === openPlaylistName);
  const track = playlist && playlist.tracks[index];
  playlistAction('play', openPlaylistName, {start: index, start_title: track ? track.title : undefined});
}
// While songs added to "Stemmed songs" are separating, refresh it every few seconds.
let stemsPoll = null;
function scheduleStemsPoll(playlist) {
  clearTimeout(stemsPoll);
  if (!playlist || !playlist.auto || !(playlist.pending || []).some(item => item.status !== 'failed')) return;
  stemsPoll = setTimeout(async () => {
    try {
      const res = await api(basePath + 'api/guilds/' + selected + '/playlists');
      playlists = res.playlists || playlists;
      if (openPlaylistName === playlist.name) renderPlaylistPage();
    } catch (e) {}
  }, 4000);
}
function removePlaylistSong(index) {
  playlistAction('remove_song', openPlaylistName, {index});
}
async function uploadPlaylistCover(file) {
  if (!file) return;
  if (file.size > 4 * 1024 * 1024) { toast('❌ Cover must be smaller than 4 MB.'); return; }
  const form = new FormData(); form.append('name', openPlaylistName); form.append('cover', file);
  try {
    toast('⏳ Uploading cover…');
    const response = await fetch(basePath + 'api/guilds/' + selected + '/playlist-cover', {method:'POST', body:form});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Upload failed');
    playlists = result.playlists || playlists; toast('✓ Playlist cover updated.'); render();
  } catch (error) { toast('❌ ' + error.message); }
}
function deletePlaylist(index) {
  const playlist = playlists[index];
  if (playlist && confirm(`Delete “${playlist.name}”?`)) playlistAction('delete', playlist.name);
}

function toggleSettings() {
  settingsOpen = !settingsOpen;
  if (state) render();
}
function toggleQueue() {
  queueCollapsed = !queueCollapsed;
  localStorage.setItem('mb_queue_collapsed', queueCollapsed ? '1' : '0');
  render();
}
function toggleHistory() {
  historyCollapsed = !historyCollapsed;
  localStorage.setItem('mb_history_collapsed', historyCollapsed ? '1' : '0');
  render();
}
function moveSection(key, direction) {
  const index = sectionOrder.indexOf(key);
  const target = index + direction;
  if (index < 0 || target < 0 || target >= sectionOrder.length) return;
  [sectionOrder[index], sectionOrder[target]] = [sectionOrder[target], sectionOrder[index]];
  localStorage.setItem('mb_section_order', JSON.stringify(sectionOrder));
  render();
}
function sectionActions(key, extra) {
  const index = sectionOrder.indexOf(key);
  return `<div class="section-actions">${extra || ''}
    <button onclick="moveSection('${key}',-1)" ${index === 0 ? 'disabled' : ''} title="Move section up">↑</button>
    <button onclick="moveSection('${key}',1)" ${index === sectionOrder.length - 1 ? 'disabled' : ''} title="Move section down">↓</button>
  </div>`;
}

async function refreshGuilds() {
  try {
    const data = await api(basePath + 'api/guilds');
    document.getElementById('statusDot').classList.toggle('on', data.ready);
    guilds = data.guilds;
    if (!selected && guilds.length) selected = (guilds.find(g => g.connected) || guilds[0]).id;
    renderTabs();
    if (selected) refreshState();
    else document.getElementById('content').innerHTML = '<div class="card empty">Bot is not in any server yet.</div>';
  } catch (e) { if (e.message !== 'auth') console.error(e); }
}
function renderTabs() {
  const tabsEl = document.getElementById('tabs');
  if (guilds.length <= 1) {
    tabsEl.style.display = 'none';
  } else {
    tabsEl.style.display = 'flex';
    tabsEl.innerHTML = guilds.map(g =>
      `<div class="tab ${g.id === selected ? 'active' : ''}" onclick="pick('${g.id}')">` +
      (g.icon ? `<img src="${g.icon}">` : '') + esc(g.name) +
      (g.playing ? ' <span class="live">● live</span>' : '') + `</div>`).join('');
  }
}
function pick(id) { selected = id; playlists = []; playlistsGuild = null; localStorage.setItem('mb_guild', id); renderTabs(); refreshState(); connectLive(); }

function setConnectionProblem(problem) {
  const banner=document.getElementById('connectionBanner');
  if(banner)banner.hidden=!problem;
  const dot=document.getElementById('statusDot');
  if(dot)dot.classList.toggle('on',!problem&&!!state);
}
function connectLive() {
  if(!selected||(liveSocket&&liveGuild===selected&&liveSocket.readyState<2))return;
  if(liveSocket)liveSocket.close();
  clearTimeout(liveRetry);liveGuild=selected;
  const guild=selected;
  const target=new URL(basePath+'api/live',location.href);
  target.protocol=location.protocol==='https:'?'wss:':'ws:';
  target.searchParams.set('guild_id',selected);
  const socket=new WebSocket(target);
  liveSocket=socket;
  socket.onopen=()=>{if(socket!==liveSocket)return;liveFailures=0;setConnectionProblem(false)};
  socket.onmessage=event=>{
    if(socket!==liveSocket||guild!==selected)return;
    try{state=JSON.parse(event.data);lastStateAt=Date.now();liveFailures=0;render();setConnectionProblem(false)}catch(_){ }
  };
  socket.onerror=()=>{};
  socket.onclose=()=>{
    if(socket!==liveSocket||guild!==selected)return;
    liveFailures++;
    // HTTP polling remains fully functional, so only show the warning after
    // repeated failures and hide it again as soon as a poll succeeds.
    setConnectionProblem(liveFailures>=2);
    const delay=Math.min(15000,1000*Math.pow(2,Math.min(liveFailures,4)));
    liveRetry=setTimeout(connectLive,delay);
  };
}
function queueDragStart(event,index){queueDragFrom=index;event.currentTarget.classList.add('dragging');event.dataTransfer.effectAllowed='move'}
function queueDragOver(event){event.preventDefault();event.currentTarget.classList.add('drag-over');event.dataTransfer.dropEffect='move'}
function queueDragEnd(){document.querySelectorAll('.qitem').forEach(el=>el.classList.remove('dragging','drag-over'));queueDragFrom=-1}
function queueDrop(event,index){event.preventDefault();if(queueDragFrom>=0&&queueDragFrom!==index)act('reorder',{from:queueDragFrom,to:index});queueDragEnd()}
function moveQueue(source,target){if(state&&target>=0&&target<state.queue_length)act('reorder',{from:source,to:target})}

async function refreshPlaylists() {
  if (!selected) return;
  try {
    const data = await api(basePath + 'api/guilds/' + selected + '/playlists');
    playlists = data.playlists || [];
    playlistsGuild = selected;
    if (state) render();
  } catch (e) { if (e.message !== 'auth') console.error(e); }
}

async function refreshState() {
  if (!selected) return;
  try {
    state = await api(basePath + 'api/guilds/' + selected);
    lastStateAt = Date.now();
    setConnectionProblem(false);
    render();
    if (playlistsGuild !== selected) refreshPlaylists();
    
    // Fetch lyrics if song changed
    if (state.current) {
      if (state.current.title !== lastLyricsTitle) {
        lastLyricsTitle = state.current.title;
        lyricsData = null;
        try {
          lyricsData = await api(basePath + 'api/guilds/' + selected + '/lyrics');
        } catch (e) {
          console.error("Failed to load lyrics:", e);
        }
      }
    } else {
      lastLyricsTitle = null;
      lyricsData = null;
    }
  } catch (e) { if (e.message !== 'auth') console.error(e); }
}

function render() {
  if (!state) return;
  
  // Preserve input value and focus state before rendering to prevent wipes
  const oldInput = document.getElementById('q');
  const inputVal = oldInput ? oldInput.value : '';
  const isFocused = (document.activeElement === oldInput);
  const oldPlaylistInput = document.getElementById('playlistName');
  const playlistInputVal = oldPlaylistInput ? oldPlaylistInput.value : '';
  const playlistInputFocused = (document.activeElement === oldPlaylistInput);
  const s = state;
  const ambientArt = s.current && s.current.thumbnail ? `url("${cssUrl(s.current.thumbnail)}")` : 'none';
  document.body.style.setProperty('--ambient-art', ambientArt);
  renderViewNav();
  if (activeView === 'playlists') {
    renderPlaylistPage();
    return;
  }
  const sleepMinutes = s.sleep_timer_ends_at
    ? Math.max(0, Math.ceil((s.sleep_timer_ends_at * 1000 - Date.now()) / 60000)) : 0;
  let html = '';

  // Detect track change for the vinyl record-swap animation
  const curTitle = s.current ? s.current.title : null;
  if (isVinyl() && curTitle && lastVinylTitle && curTitle !== lastVinylTitle &&
      !swapAnim && Date.now() - lastManualSkipAt > 2500) {
    swapAnim = {phase: 'in', start: performance.now()};
  }
  lastVinylTitle = curTitle;

  html += '<div class="card">';
  if (isVinyl()) {
    html += turntableHTML(s);
    if (s.current) {
      const c = s.current;
      html += `<div class="vinyl-info">
        <div class="title">${esc(c.title)}</div>
        <div class="sub">requested by ${esc(c.requester)}${s.channel ? ' • 🔊 ' + esc(s.channel) : ''}${s.is_247 ? ' • 🔄 24/7' : ''}</div>
        ${c.autoplay_reason ? `<div class="sub" title="${esc(c.autoplay_reason)}">🧭 ${esc(c.autoplay_reason)}</div>` : ''}
        <div class="times"><span id="pos"></span><span>${esc(c.duration)}</span></div>
        ${s.stems_available ? `<button class="stem-split" title="Split this song into drums, bass, vocals and the rest (no DJ booth needed)" onclick="splitStems('current')">✂ Stems</button>` : ''}
      </div>`;
    } else {
      html += `<div class="empty">${s.connected ? 'No record on the platter — add a song below.' : 'Not in a voice channel. Use /join in Discord.'}</div>`;
    }
  } else if (s.current) {
    const c = s.current;
    html += `<div class="np">` +
      (c.thumbnail ? `<img src="${esc(mediaUrl(c.thumbnail))}" alt="">` : '<img alt="">') +
      `<div style="flex:1;min-width:0">
        <div class="title">${esc(c.title)}</div>
        <div class="sub">requested by ${esc(c.requester)}${s.channel ? ' • 🔊 ' + esc(s.channel) : ''}` +
        `${s.is_247 ? ' • 🔄 24/7' : ''}</div>
        ${c.autoplay_reason ? `<div class="sub" title="${esc(c.autoplay_reason)}">🧭 ${esc(c.autoplay_reason)}</div>` : ''}
        <div class="bar" onclick="seekProgress(event)"><div id="pbar"></div></div>
        <div class="times"><span id="pos"></span><span>${esc(c.duration)}</span></div>
        ${s.stems_available ? `<button class="stem-split" title="Split this song into drums, bass, vocals and the rest (no DJ booth needed)" onclick="splitStems('current')">✂ Stems</button>` : ''}
      </div></div>`;
  } else {
    html += `<div class="empty">${s.connected ? 'Nothing playing — add a song below.' : 'Not in a voice channel. Use /join in Discord.'}</div>`;
  }
  html += '</div>';
  html += playerControlsHTML(s);

  html += `<div class="card"><div class="addrow" style="position:relative;">
      <input type="text" id="q" list="suggestions" placeholder="Song name or YouTube / Spotify link…" onkeydown="if(event.key==='Enter')addSong(false)" oninput="handleAutocomplete(this.value)" autocomplete="off">
      <datalist id="suggestions"></datalist>
      <button class="primary" onclick="addSong(false)">Add</button>
      <button onclick="addSong(true)">Play next</button>
      <button onclick="findAlbums()" title="Search albums by name and add a whole one">💿 Albums</button>
    </div>${albumPanelHTML()}</div>`;

  const settingsHtml = `<div class="card" id="settingsPanel"><div class="qhead"><h2>⚙️ All settings</h2>
      <button onclick="toggleSettings()" aria-label="Close settings">✕ Close</button></div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Volume</div>
        <div class="setting-desc">Current playback level: ${s.volume}%.</div></div>
      <input type="range" min="0" max="100" value="${s.volume}"
        onchange="act('volume',{level:+this.value})">
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Loop mode</div>
        <div class="setting-desc">Repeat one song, the full queue, or neither.</div></div>
      <select onchange="act('loop',{mode:this.value})">
        <option value="off" ${s.loop==='off'?'selected':''}>Off</option>
        <option value="song" ${s.loop==='song'?'selected':''}>Song</option>
        <option value="queue" ${s.loop==='queue'?'selected':''}>Queue</option>
      </select>
    </div>
    ${radioSettingHTML(s)}
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Smart Autoplay</div>
        <div class="setting-desc">Keep playing related music when the queue runs out.</div></div>
      <button class="${s.autoplay ? 'toggled' : ''}" onclick="act('autoplay')">${s.autoplay ? 'Enabled' : 'Disabled'}</button>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Artist variety after 3 songs</div>
        <div class="setting-desc">When AutoPlay plays the same artist three times in a row, prefer a related artist next.</div></div>
      <button class="${s.artist_diversity ? 'toggled' : ''}" onclick="act('artist_diversity')">${s.artist_diversity ? 'Enabled' : 'Disabled'}</button>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Vibe matching</div>
        <div class="setting-desc">AutoPlay follows the current song's energy and genre and weighs ❤️ likes. Off = classic artist/album radio.</div></div>
      <button class="${s.vibe_match ? 'toggled' : ''}" onclick="act('vibe_match')">${s.vibe_match ? 'Enabled' : 'Disabled'}</button>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Audio filter</div>
        <div class="setting-desc">Apply an effect to playback.</div></div>
      <select onchange="act('filter',{preset:this.value})">
        <option value="off" ${s.audio_filter==='off'?'selected':''}>Off</option>
        <option value="bassboost" ${s.audio_filter==='bassboost'?'selected':''}>Bass Boost</option>
        <option value="nightcore" ${s.audio_filter==='nightcore'?'selected':''}>Nightcore</option>
        <option value="slowed" ${s.audio_filter==='slowed'?'selected':''}>Slowed</option>
        <option value="8d" ${s.audio_filter==='8d'?'selected':''}>8D</option>
        <option value="karaoke" ${s.audio_filter==='karaoke'?'selected':''}>Karaoke filter</option>
      </select>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Crossfade</div>
        <div class="setting-desc">Fade songs in and out; AutoMix takes priority when enabled.</div></div>
      <select onchange="act('crossfade',{seconds:+this.value})">
        ${[0,1,2,3,4,5,6,8,10].map(n=>`<option value="${n}" ${s.crossfade_seconds===n?'selected':''}>${n?n+' seconds':'Off'}</option>`).join('')}
      </select>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">AutoMix</div>
        <div class="setting-desc">Beat-aware DJ transitions between songs.</div></div>
      <button class="${s.automix ? 'toggled' : ''}" onclick="act('automix')">${s.automix ? 'Enabled' : 'Disabled'}</button>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">AutoMix blend</div>
        <div class="setting-desc">Maximum overlap between outgoing and incoming tracks.</div></div>
      <select onchange="act('automix_blend',{seconds:+this.value})">
        ${Array.from({length:12},(_,i)=>i+4).map(n=>`<option value="${n}" ${s.automix_blend_seconds===n?'selected':''}>${n} seconds</option>`).join('')}
      </select>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Karaoke mode</div>
        <div class="setting-desc">Remove vocals and post live synced lyrics for every song.</div></div>
      <button class="${s.karaoke ? 'toggled' : ''}" onclick="act('karaoke')">${s.karaoke ? 'Enabled' : 'Disabled'}</button>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Idle disconnect</div>
        <div class="setting-desc">Leave voice after the player has been idle.</div></div>
      <select onchange="act('idle_disconnect',{minutes:+this.value})">
        ${[0,1,5,10,15,30,60].map(n=>`<option value="${n}" ${s.idle_disconnect_minutes===n?'selected':''}>${n?n+' min':'Never'}</option>`).join('')}
      </select>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">Sleep timer</div>
        <div class="setting-desc">${sleepMinutes ? sleepMinutes+' min remaining' : 'No timer active'}; fades out, stops, and leaves.</div></div>
      <select onchange="if(this.value!=='')act('sleep_timer',{minutes:+this.value})">
        <option value="">Choose…</option>
        <option value="0">Cancel</option>
        <option value="15">15 min</option><option value="30">30 min</option>
        <option value="45">45 min</option><option value="60">1 hour</option>
        <option value="120">2 hours</option><option value="240">4 hours</option>
        <option value="480">8 hours</option>
      </select>
    </div>
    <div class="setting">
      <div class="setting-text"><div class="setting-title">24/7 mode</div>
        <div class="setting-desc">Admin-managed continuous library playback; use /247start or /247stop in Discord.</div></div>
      <button disabled class="${s.is_247 ? 'toggled' : ''}">${s.is_247 ? 'Active' : 'Off'}</button>
    </div>
  </div>`;

  const queueButtons = `<button onclick="toggleQueue()">${queueCollapsed ? '▾ Show queue' : '▴ Hide queue'}</button>` +
    (s.queue_length ? `<button class="danger" onclick="if(confirm('Clear the queue?'))act('clear')">Clear</button>` : '');
  let queueHtml = `<div class="card"><div class="qhead"><h2>📜 Queue (${s.queue_length})</h2>${sectionActions('queue', queueButtons)}</div>`;
  if (!queueCollapsed && s.queue.length) {
    queueHtml += s.queue.map((q, i) =>
      `<div class="qitem" draggable="true" data-queue-index="${i}" ondragstart="queueDragStart(event,${i})" ondragover="queueDragOver(event)" ondragleave="this.classList.remove('drag-over')" ondrop="queueDrop(event,${i})" ondragend="queueDragEnd()"><span class="n" title="Drag to reorder">☷ ${i + 1}.</span><span class="t">${esc(q.title)}</span>` +
      `<span class="d">${esc(q.duration)}</span><span class="btns">` +
      `<button title="Play now" onclick="act('skipto',{index:${i}})">▶</button>` +
      (s.stems_available ? `<button title="Split into stems" aria-label="Split ${esc(q.title)} into stems" onclick="splitStems('queue',${i})">✂</button>` : '') +
      `<button title="Move up" aria-label="Move ${esc(q.title)} up" onclick="moveQueue(${i},${i-1})">↑</button>` +
      `<button title="Move down" aria-label="Move ${esc(q.title)} down" onclick="moveQueue(${i},${i+1})">↓</button>` +
      `<button title="Remove" onclick="act('remove',{index:${i}})">✖</button></span></div>`).join('');
    if (s.queue_length > s.queue.length) html += `<div class="empty">…and ${s.queue_length - s.queue.length} more</div>`;
  } else if (!queueCollapsed) {
    queueHtml += '<div class="empty">Queue is empty.</div>';
  }
  queueHtml += '</div>';

  const historyButtons = `<button onclick="toggleHistory()">${historyCollapsed ? '▾ Show history' : '▴ Hide history'}</button>`;
  const historyHtml = `<div class="card"><div class="qhead"><h2>🕘 Recently played (${s.history.length})</h2>
    ${sectionActions('history', historyButtons)}</div>` +
    (!historyCollapsed && s.history.length
      ? s.history.map((q, i) => `<div class="qitem"><span class="n">${i + 1}.</span><span class="t">${esc(q.title)}</span><span class="d">${esc(q.duration)}</span></div>`).join('')
      : !historyCollapsed ? '<div class="empty">Your listening history will appear here after the first song finishes.</div>' : '') +
    '</div>';

  const lyricsButtons = `<button id="lyricsToggleBtn" onclick="toggleLyrics()">${lyricsVisible ? '▴ Hide lyrics' : '▾ Show lyrics'}</button>`;
  const lyricsHtml = `<div class="card" id="lyricsCard" ${s.current ? '' : 'style="display:none"'}>
    <div class="qhead"><h2>🎙️ LyricsNow</h2>${sectionActions('lyrics', lyricsButtons)}</div>
    <div id="lyricsContent" style="margin-top:10px;display:${lyricsVisible ? 'block' : 'none'}"></div></div>`;

  const movableSections = {queue: queueHtml, history: historyHtml, lyrics: lyricsHtml};
  html += sectionOrder.map(key => movableSections[key]).join('');

  if (settingsOpen) html = settingsHtml + html;
  document.getElementById('content').innerHTML = html;
  const settingsBtn = document.getElementById('settingsBtn');
  if (settingsBtn) {
    settingsBtn.classList.toggle('toggled', settingsOpen);
    settingsBtn.setAttribute('aria-expanded', settingsOpen ? 'true' : 'false');
  }
  
  // Restore input value and focus state
  const newInput = document.getElementById('q');
  if (newInput) {
    newInput.value = inputVal;
    if (isFocused) newInput.focus();
  }
  const newPlaylistInput = document.getElementById('playlistName');
  if (newPlaylistInput) {
    newPlaylistInput.value = playlistInputVal;
    if (playlistInputFocused) newPlaylistInput.focus();
  }
  
  // Show/hide lyrics card based on playing state
  const lyricsCard = document.getElementById('lyricsCard');
  if (lyricsCard) {
    if (s.current) {
      lyricsCard.style.display = 'block';
    } else {
      lyricsCard.style.display = 'none';
    }
  }
  
  tickProgress();
}

function tickProgress() {
  if (!state || !state.current) {
    if (lyricsVisible && document.getElementById('lyricsContent')) {
      document.getElementById('lyricsContent').innerHTML = '<div class="empty">Nothing playing.</div>';
    }
    return;
  }
  const c = state.current;
  let pos = c.position_seconds || 0;
  if (state.playing && !state.paused) pos += (Date.now() - lastStateAt) / 1000;
  const total = c.duration_seconds;
  const bar = document.getElementById('pbar'), bottomBar = document.getElementById('bottomPbar'), posEl = document.getElementById('pos');
  if (bar && total) bar.style.width = Math.min(100, pos / total * 100) + '%';
  if (bottomBar && total) bottomBar.style.width = Math.min(100, pos / total * 100) + '%';
  if (posEl) posEl.textContent = fmt(pos);
  
  // Update lyrics scroll progress
  updateLyricsProgress(pos);
}

async function act(action, extra) {
  try {
    state = await api(basePath + 'api/guilds/' + selected + '/action',
      {method: 'POST', body: JSON.stringify(Object.assign({action}, extra || {}))});
    lastStateAt = Date.now();
    render();
  } catch (e) { toast('❌ ' + e.message); }
}

// Split a song into stems (drums, bass, vocals, rest) without the DJ booth.
async function splitStems(target, index) {
  try {
    const res = await api(basePath + 'api/guilds/' + selected + '/stems',
      {method: 'POST', body: JSON.stringify({target, index})});
    toast('✂ ' + res.message);
  } catch (e) { toast('❌ ' + e.message); }
}

// Albums found by name (api/albums): "Add album" queues every song in album order.
let albumHits = null;

async function findAlbums() {
  const input = document.getElementById('q');
  const query = input ? input.value.trim() : '';
  if (!query) return;
  toast('⏳ Searching albums…');
  try {
    const res = await api(basePath + 'api/albums?q=' + encodeURIComponent(query));
    albumHits = res.results || [];
    if (!albumHits.length) toast('No album found for “' + query + '”');
    render();
  } catch (e) { toast('❌ ' + e.message); }
}

function albumPanelHTML() {
  if (!albumHits || !albumHits.length) return '';
  return `<div class="albums">` + albumHits.map((a, i) => {
    const info = [a.artist, a.year, a.tracks ? a.tracks + ' songs' : ''].filter(Boolean).join(' · ');
    return `<div class="album">${a.cover ? `<img src="${esc(mediaUrl(a.cover))}" alt="" loading="lazy">` : '<span class="nocover"></span>'}
      <div class="meta"><b>${esc(a.title)}</b><span>${esc(info)}</span></div>
      <button class="primary" onclick="addAlbum(${i}, false)">Add album</button>
      <button onclick="addAlbum(${i}, true)" title="Play the whole album next, in order">Next</button>
    </div>`;
  }).join('') + `<button onclick="albumHits=null;render()">Close albums</button></div>`;
}

async function addAlbum(index, playNext) {
  const album = albumHits && albumHits[index];
  if (!album) return;
  toast('⏳ Adding ' + album.title + '…');
  try {
    const res = await api(basePath + 'api/guilds/' + selected + '/play',
      {method: 'POST', body: JSON.stringify({query: album.url, next: playNext})});
    const count = res.added || (album.tracks || 0);
    toast(res.started ? '▶️ Playing album: ' + album.title
        : '✅ Added album ' + album.title + (count ? ' (' + count + ' songs)' : ''));
    if (res.state) { state = res.state; lastStateAt = Date.now(); }
    albumHits = null;
    render();
  } catch (e) { toast('❌ ' + e.message); }
}

async function addSong(playNext) {
  const input = document.getElementById('q');
  const query = input.value.trim();
  if (!query) return;
  input.disabled = true;
  toast('⏳ Searching…');
  try {
    const res = await api(basePath + 'api/guilds/' + selected + '/play',
      {method: 'POST', body: JSON.stringify({query, next: playNext})});
    toast(res.started ? '▶️ Playing: ' + res.first_title
        : '✅ Added ' + (res.added > 1 ? res.added + ' songs' : res.first_title));
    state = res.state; lastStateAt = Date.now(); render();
    const el = document.getElementById('q'); if (el) { el.value = ''; el.disabled = false; }
  } catch (e) {
    toast('❌ ' + e.message);
    input.disabled = false;
  }
}

function seekProgress(event) {
  if (!state || !state.current || !state.current.duration_seconds) return;
  const rect = event.currentTarget.getBoundingClientRect();
  const clickX = event.clientX - rect.left;
  const pct = clickX / rect.width;
  const sec = Math.round(pct * state.current.duration_seconds);
    act('seek', {seconds: sec});
}

function toggleLyrics() {
  lyricsVisible = !lyricsVisible;
  localStorage.setItem('mb_lyrics_hidden', lyricsVisible ? '0' : '1');
  const content = document.getElementById('lyricsContent');
  const button = document.getElementById('lyricsToggleBtn');
  if (content) content.style.display = lyricsVisible ? 'block' : 'none';
  if (button) button.textContent = lyricsVisible ? '▴ Hide lyrics' : '▾ Show lyrics';
}

function updateLyricsProgress(pos) {
  const contentEl = document.getElementById('lyricsContent');
  if (!contentEl) return;
  
  if (!lyricsVisible) return;
  
  if (!lyricsData || !lyricsData.lines || lyricsData.lines.length === 0) {
    contentEl.innerHTML = '<div class="empty">No synced lyrics available.</div>';
    return;
  }
  
  const lines = lyricsData.lines;
  let currentIdx = -1;
  
  for (let i = 0; i < lines.length; i++) {
    if (lines[i][0] <= pos) {
      currentIdx = i;
    } else {
      break;
    }
  }
  
  if (currentIdx === -1 && lines.length > 0) {
    currentIdx = 0;
  }
  
  const startIndex = Math.max(0, currentIdx - 2);
  const endIndex = Math.min(lines.length, currentIdx + 3);
  
  let html = '';
  for (let i = startIndex; i < endIndex; i++) {
    const isActive = (i === currentIdx);
    const lineText = lines[i][1];
    html += `<div class="lyric-line ${isActive ? 'active' : ''}">${isActive ? '▶ ' : ''}${esc(lineText)}</div>`;
  }
  
  contentEl.innerHTML = html || '<div class="empty">Instrumental</div>';
}

let autocompleteTimeout = null;

function handleAutocomplete(val, targetId) {
  targetId = targetId || 'suggestions';
  clearTimeout(autocompleteTimeout);
  if (!val || val.trim().length < 2) {
    const dl = document.getElementById(targetId);
    if (dl) dl.innerHTML = '';
    return;
  }
  
  autocompleteTimeout = setTimeout(async () => {
    try {
      const suggestions = await api(basePath + 'api/autocomplete?q=' + encodeURIComponent(val));
      const dl = document.getElementById(targetId);
      if (dl) {
        dl.innerHTML = suggestions.map(s => `<option value="${esc(s)}">`).join('');
      }
    } catch (e) {
      console.error(e);
    }
  }, 250); // 250ms debounce
}

// ---------- turntable engine (vinyl themes) ----------
// Geometry: tonearm pivot sits top-right; rotate() angle 0 = arm hanging straight
// down, positive = tip swings left onto the record. Angles below are derived from
// the .deck CSS layout (pivot at (334,42), record centre (154,160), needle 200px
// from pivot) — keep them in sync if the deck geometry changes.
const ARM_REST = 6, ARM_OUT = 25.5, ARM_IN = 44;
let discAngle = 0, armAngle = ARM_REST, armLift = 0, armDrag = null, swapAnim = null;
let lastVinylTitle = null, lastManualSkipAt = 0, lastFrame = null;

function turntableHTML(s) {
  const c = s.current;
  const vinylCover = mediaUrl(s.active_playlist_cover || (c && c.thumbnail));
  const art = vinylCover ? ` style="background-image:url('${cssUrl(vinylCover)}')"` : '';
  return `<div class="deck">
      <div class="plinth"></div>
      <div class="platter"></div>
      <div class="vinyl-wrap" id="vinylWrap">
        <div class="vinyl" onclick="vinylClick()" title="Click record: pause / resume">
          <div class="disc" id="disc"><div class="album-art"${art}></div><div class="mark"></div><div class="label"></div></div>
          <div class="sheen"></div>
          <div class="spindle"></div>
        </div>
      </div>
      <div class="arm-mount" id="armMount">
        <div class="tonearm" id="tonearm" title="Drag the arm to seek">
          <div class="weight"></div><div class="pivot"></div>
          <div class="shaft"></div><div class="head"></div><div class="needle"></div>
        </div>
      </div>
      <div class="deck-hint" id="deckHint"></div>
    </div>`;
}

function vinylClick() {
  if (!state || !state.current || swapAnim || armDrag) return;
  act(state.paused ? 'resume' : 'pause');
}

function doSkip() {
  if (isVinyl() && state && state.current && !swapAnim) {
    lastManualSkipAt = Date.now();
    swapAnim = {phase: 'out', start: performance.now()};
    act('skip');
  } else {
    act('skip');
  }
}

function currentPosSeconds() {
  const c = state && state.current;
  if (!c) return 0;
  let pos = c.position_seconds || 0;
  if (state.playing && !state.paused) pos += (Date.now() - lastStateAt) / 1000;
  return pos;
}

function armTargetAngle() {
  if (!state || !state.current || (swapAnim && swapAnim.phase === 'out')) return ARM_REST;
  if (armDrag) return armDrag.angle;
  const c = state.current;
  const p = c.duration_seconds ? Math.min(1, currentPosSeconds() / c.duration_seconds) : 0;
  return ARM_OUT + p * (ARM_IN - ARM_OUT);
}

function updateDragAngle(e) {
  const mount = document.getElementById('armMount');
  if (!mount || !armDrag) return;
  const r = mount.getBoundingClientRect();
  const dx = e.clientX - (r.left + r.width / 2);
  const dy = e.clientY - (r.top + r.height / 2);
  let a = Math.atan2(-dx, dy) * 180 / Math.PI;
  a = Math.max(ARM_OUT, Math.min(ARM_IN, a));
  armDrag.angle = a;
  const c = state && state.current;
  const hint = document.getElementById('deckHint');
  if (hint && c && c.duration_seconds) {
    const p = (a - ARM_OUT) / (ARM_IN - ARM_OUT);
    hint.textContent = '⏩ ' + fmt(p * c.duration_seconds);
  }
}

document.addEventListener('pointerdown', e => {
  if (!isVinyl() || !state || !state.current || swapAnim) return;
  if (!e.target.closest('#tonearm')) return;
  e.preventDefault();
  armDrag = {angle: Math.max(ARM_OUT, Math.min(ARM_IN, armAngle))};
  updateDragAngle(e);
});
document.addEventListener('pointermove', e => { if (armDrag) { e.preventDefault(); updateDragAngle(e); } });
document.addEventListener('pointerup', () => {
  if (!armDrag) return;
  const p = (armDrag.angle - ARM_OUT) / (ARM_IN - ARM_OUT);
  armDrag = null;
  const c = state && state.current;
  if (c && c.duration_seconds) {
    const sec = Math.round(Math.max(0, Math.min(0.995, p)) * c.duration_seconds);
    toast('⏩ Dropping the needle at ' + fmt(sec) + '…');
    act('seek', {seconds: sec});
  }
});
document.addEventListener('pointercancel', () => { armDrag = null; });

function deckFrame(ts) {
  requestAnimationFrame(deckFrame);
  const dt = lastFrame ? Math.min(0.1, (ts - lastFrame) / 1000) : 0;
  lastFrame = ts;
  if (!isVinyl()) return;
  const disc = document.getElementById('disc');
  const tonearm = document.getElementById('tonearm');
  const wrap = document.getElementById('vinylWrap');
  if (!disc || !tonearm || !wrap) return;

  // record spin (33 1/3 rpm = 200 deg/s)
  const spinning = state && state.current && state.playing && !state.paused && !armDrag;
  if (spinning) discAngle = (discAngle + dt * 200) % 360;
  // real records are slightly warped: they bob up/down and tilt once per revolution.
  // translateY (screen-vertical bob) before rotate; skewX fakes the tilt of the far edge.
  const rad = discAngle * Math.PI / 180;
  const bob = Math.sin(rad) * 2.2;          // px — the "up and down just a bit"
  const warp = Math.cos(rad) * 0.8;         // deg — subtle wobble of the plane
  disc.style.transform = 'translateY(' + bob + 'px) skewX(' + warp + 'deg) rotate(' + discAngle + 'deg)';

  // tonearm follows its target with easing; lifted when not tracking a groove
  const target = armTargetAngle();
  armAngle += (target - armAngle) * Math.min(1, dt * 5);
  const lifted = !state || !state.current || state.paused || !!armDrag || !!swapAnim;
  // ease the physical lift so the arm visibly rises off / lands on the record
  armLift += ((lifted ? 1 : 0) - armLift) * Math.min(1, dt * 7);
  // rise straight up on screen (translateY before rotate) and swing the tip
  // a few degrees back off the groove — reads as the needle clearing the record
  const rise = armLift * 16;
  const tilt = armAngle - armLift * 5;
  tonearm.style.transform = 'translateY(' + (-rise) + 'px) rotate(' + tilt + 'deg)';
  tonearm.classList.toggle('lifted', armLift > 0.15);

  // record swap animation (skip / track change)
  const hasTrack = !!(state && state.current);
  wrap.style.display = (hasTrack || (swapAnim && swapAnim.phase === 'out')) ? 'block' : 'none';
  if (swapAnim) {
    const now = performance.now();
    if (swapAnim.phase === 'out') {
      const t = (now - swapAnim.start) / 550;
      if (t >= 1) {
        swapAnim = hasTrack ? {phase: 'in', start: now} : null;
        if (!swapAnim) { wrap.style.transform = ''; wrap.style.opacity = '1'; }
      } else {
        const lift = Math.min(1, t * 2.5);
        wrap.style.transform = 'translate(' + (-t * t * 320) + 'px, ' + (-26 * lift) + 'px)';
        wrap.style.opacity = String(1 - Math.max(0, t - 0.55) / 0.45);
      }
    } else {
      const t = (now - swapAnim.start) / 550;
      if (t >= 1 || !hasTrack) {
        swapAnim = null;
        wrap.style.transform = '';
        wrap.style.opacity = '1';
      } else {
        const ease = 1 - Math.pow(1 - t, 3);
        wrap.style.transform = 'translate(0px, ' + (-140 * (1 - ease)) + 'px) scale(' + (0.96 + 0.04 * ease) + ')';
        wrap.style.opacity = String(Math.min(1, t * 2));
      }
    }
  }

  const hint = document.getElementById('deckHint');
  if (hint && !armDrag) {
    const def = hasTrack ? 'tap the record to pause · drag the arm to seek' : '';
    if (hint.textContent !== def) hint.textContent = def;
  }
}
requestAnimationFrame(deckFrame);

setInterval(refreshGuilds, 10000);
setInterval(()=>{if(!liveSocket||liveSocket.readyState!==1)refreshState()},15000);
setInterval(tickProgress, 500);

function fmtSecs(n) {
  if (n == null) return '…';
  const m = Math.floor(n / 60);
  return m ? `${m}m ${String(n % 60).padStart(2, '0')}s` : `${n}s`;
}
async function refreshStemsPanel() {
  let panel = document.getElementById('stemsPanel');
  if (!panel) {
    panel = document.createElement('div');
    panel.id = 'stemsPanel';
    document.body.appendChild(panel);
  }
  let d;
  try { d = await api(basePath + 'api/stems/status'); } catch (_) { return; }
  const busy = d.enabled && (d.current || d.waiting > 0);
  panel.style.display = busy ? 'block' : 'none';
  if (!busy) return;
  const cur = d.current;
  const prep = d.preps && d.preps[0];
  const left = d.waiting;
  panel.innerHTML = `
    <div class="sp-head"><span>✂️ Splitting stems${cur && cur.device ? ' · ' + esc(cur.device) : ''}</span>
      <span>${cur ? cur.percent + '%' : 'waiting…'}</span></div>
    <div class="sp-title" title="${esc(cur ? cur.title : '')}">${cur ? esc(cur.title) : 'Starting the separator…'}</div>
    <div class="sp-bar"><div style="width:${cur ? cur.percent : 0}%"></div></div>
    <div class="sp-meta"><span>${cur ? fmtSecs(cur.elapsed) + ' in' + (cur.eta != null ? ' · ~' + fmtSecs(cur.eta) + ' left' : '') : ''}</span>
      <span>${d.finished} done · ${left} left${d.failed ? ' · ' + d.failed + ' failed' : ''}</span></div>
    ${prep ? `<div class="sp-meta"><span>${esc(prep.name)}</span><span>${prep.done}/${prep.total}</span></div>` : ''}
    ${d.eta_all ? `<div class="sp-meta"><span>All done in about</span><span>${fmtSecs(d.eta_all)}</span></div>` : ''}`;
}
setInterval(refreshStemsPanel, 2000);
exchangeLinkToken().then(async ok=>{if(ok){await refreshGuilds();connectLive()}});
</script>
</body>
</html>
"""
