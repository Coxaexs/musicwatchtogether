"""Client for Huddle, the self-hosted chat app that shares this bot.

Huddle voice rooms play music the same way a Discord voice channel does, except
the mixing happens in each listener's browser against a position the Huddle hub
hands out. That means this module never touches audio: it reads and writes the
shared player state over HTTP, and the dashboard treats each Huddle voice room
as one more "guild" it can drive.

Nothing here runs unless HUDDLE_BASE_URL and HUDDLE_BOT_TOKEN are configured,
so a bot with no Huddle beside it behaves exactly as before.
"""

import asyncio
import logging
import json
import os
import hashlib
import re
import time
from collections import Counter, deque
from datetime import datetime

import aiohttp

import config

logger = logging.getLogger('MusicBot.Huddle')

#: Dashboard ids for Huddle rooms are prefixed so they cannot collide with
#: Discord's numeric guild ids.
PREFIX = 'huddle:'

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=12)
_CACHE_TTL = 2.0

_session = None
_cache = {'at': 0.0, 'servers': []}
_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.getenv("DATA_DIR") or _BOT_DIR
_SETTINGS_FILE = os.path.join(_DATA_DIR, 'guild_settings.json')
_DISLIKES_FILE = os.path.join(_DATA_DIR, 'dislikes.json')
_FAVORITES_FILE = os.path.join(_DATA_DIR, 'favorites.json')
_STATS_FILE = os.path.join(_DATA_DIR, 'stats.jsonl')

_DEFAULT_SETTINGS = {
    'autoplay': False,
    'artist_diversity': True,
    'vibe_match': True,
    'automix': False,
    'automix_blend': 8,
    'audio_filter': None,
    'crossfade_seconds': 0,
    'karaoke_mode': False,
    'radio': None,           # a mood radio station (stations.py id) the room plays forever, or None
}


_json_cache = {}   # path -> (checked at, mtime, value)


def _read_json(path, fallback):
    """A JSON file's content, read again only when it changed (checked every 2 s).

    Room settings are read on every state poll and every 2 s by a live DJ booth,
    on the event loop that feeds the room's audio; a slow disk stalled it.
    Callers must not change what they get back (copy first).
    """
    now = time.monotonic()
    cached = _json_cache.get(path)
    if cached and now - cached[0] < 2:
        return cached[2] if isinstance(cached[2], type(fallback)) else fallback
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = None
    if cached and cached[1] == mtime and mtime is not None:
        _json_cache[path] = (now, mtime, cached[2])
        return cached[2] if isinstance(cached[2], type(fallback)) else fallback
    value = _read_json_file(path, fallback)
    _json_cache[path] = (now, mtime, value)
    return value


def _read_json_file(path, fallback):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            value = json.load(handle)
        return value if isinstance(value, type(fallback)) else fallback
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return fallback


def _write_json(path, value):
    temporary = path + '.tmp'
    with open(temporary, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(temporary, path)
    _json_cache.pop(path, None)


def settings_for(channel_or_guild_id):
    guild_id = (channel_or_guild_id if is_huddle_id(channel_or_guild_id)
                else PREFIX + str(channel_or_guild_id))
    stored = _read_json(_SETTINGS_FILE, {}).get(guild_id) or {}
    return {**_DEFAULT_SETTINGS, **stored}


def update_settings(channel_or_guild_id, **patch):
    guild_id = (channel_or_guild_id if is_huddle_id(channel_or_guild_id)
                else PREFIX + str(channel_or_guild_id))
    all_settings = dict(_read_json(_SETTINGS_FILE, {}))      # a copy: the read is cached
    settings = {**_DEFAULT_SETTINGS, **(all_settings.get(guild_id) or {})}
    settings.update(patch)
    all_settings[guild_id] = settings
    _write_json(_SETTINGS_FILE, all_settings)
    return settings


def enabled():
    return bool(config.HUDDLE_BASE_URL and config.HUDDLE_BOT_TOKEN)


#: Hoffle's audioUrl for a song we play from our own download. huddle_voice swaps
#: it for the file, so no YouTube stream is needed.
LIBRARY_AUDIO = 'library:'
#: The YouTube id in a library filename: "Title - [id].mp3", or the older "ytdl_id.mp3".
LIBRARY_VIDEO_ID = re.compile(r'\[([0-9A-Za-z_-]{11})\]\.\w+$|^ytdl_([0-9A-Za-z_-]{11})\.')


def library_video_id(path):
    match = LIBRARY_VIDEO_ID.search(os.path.basename(path or ''))
    return (match.group(1) or match.group(2)) if match else None


def as_hub_knows_it(track):
    """A room's track without our local file in it, to send back to Hoffle."""
    known = dict(track)
    if 'hubAudioUrl' in known:
        known['audioUrl'] = known.pop('hubAudioUrl')
    return known


def is_huddle_id(guild_id):
    return isinstance(guild_id, str) and guild_id.startswith(PREFIX)


def channel_id_from(guild_id):
    return guild_id[len(PREFIX):] if is_huddle_id(guild_id) else None


async def _client():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=_REQUEST_TIMEOUT,
            headers={'Authorization': f'Bearer {config.HUDDLE_BOT_TOKEN}'},
        )
    return _session


async def close():
    global _session
    if _session and not _session.closed:
        await _session.close()
    _session = None


def _url(path):
    return config.HUDDLE_BASE_URL.rstrip('/') + path


async def _request(method, path, payload=None):
    session = await _client()
    async with session.request(method, _url(path), json=payload) as response:
        body = await response.json(content_type=None)
        if response.status >= 400:
            raise RuntimeError((body or {}).get('error') or f'Huddle returned {response.status}')
        return body or {}


async def fetch_servers(force=False):
    """Huddle's servers, their voice rooms, and who/what is in them."""
    if not enabled():
        return []
    now = time.monotonic()
    if not force and now - _cache['at'] < _CACHE_TTL:
        return _cache['servers']
    try:
        data = await _request('GET', '/api/bot/servers')
    except Exception as error:  # a Huddle that is down must not break Discord
        logger.debug('Huddle unreachable: %s', error)
        return _cache['servers'] if now - _cache['at'] < 30 else []
    _cache['servers'] = data.get('servers') or []
    _cache['at'] = now
    return _cache['servers']


async def guild_entries():
    """Voice rooms shaped like the dashboard's guild list entries."""
    entries = []
    for server in await fetch_servers():
        for room in server.get('voiceChannels') or []:
            player = room.get('player') or {}
            track = player.get('track')
            entries.append({
                'id': PREFIX + room['id'],
                'name': f"{server['name']} · {room['name']}",
                'icon': None,
                'platform': 'huddle',
                'connected': bool(track),
                'playing': bool(track) and not player.get('paused'),
                'title': track.get('title') if track else None,
                'listeners': len([m for m in room.get('members') or [] if not m.get('bot')]),
            })
    return entries


def _position_seconds(player):
    """Where the track is now, from the position the hub last published."""
    if not player or not player.get('track'):
        return 0.0
    position = player.get('positionMs') or 0
    if not player.get('paused'):
        # updatedAt is the hub's clock; both machines are this same server.
        position += max(0, time.time() * 1000 - (player.get('updatedAt') or 0))
    return round(position / 1000, 1)


def _song_json(track, requester=None):
    duration = track.get('duration')
    return {
        'title': track.get('title') or 'Unknown',
        'duration': _format_duration(duration),
        'duration_seconds': duration,
        'requester': requester or track.get('requestedBy') or 'Huddle',
        'source_type': 'huddle',
        'thumbnail': track.get('thumbnail'),
        'autoplay_score': None,
        'autoplay_reason': None,
    }


def _radio_stations():
    import stations
    return stations.catalog()


def _stems_available():
    import stems              # late: stems imports config, which is fine, but keep huddle light
    return stems.enabled()


def _format_duration(seconds):
    if not seconds:
        return None
    seconds = int(seconds)
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{secs:02d}'
    return f'{minutes}:{secs:02d}'


async def room_state(guild_id):
    """The dashboard's guild-state shape for one Huddle voice room."""
    channel_id = channel_id_from(guild_id)
    servers = await fetch_servers()
    room = None
    server = None
    for candidate in servers:
        for entry in candidate.get('voiceChannels') or []:
            if entry['id'] == channel_id:
                room, server = entry, candidate
                break
        if room:
            break
    if not room:
        raise KeyError(guild_id)

    player = room.get('player') or {}
    track = player.get('track')
    current = None
    if track:
        current = _song_json(track)
        current['position_seconds'] = _position_seconds(player)

    members = room.get('members') or []
    settings = settings_for(guild_id)
    return {
        'id': guild_id,
        'name': f"{server['name']} · {room['name']}",
        'icon': None,
        'platform': 'huddle',
        'connected': bool(track),
        'channel': room['name'],
        'playing': bool(track) and not player.get('paused'),
        'paused': bool(player.get('paused')),
        'volume': int(player.get('volume') or 100),
        'loop': {'track': 'song', 'queue': 'queue'}.get(player.get('loop'), 'off'),
        'autoplay': settings['autoplay'],
        'artist_diversity': settings['artist_diversity'],
        'vibe_match': settings['vibe_match'],
        'audio_filter': settings['audio_filter'] or 'off',
        'crossfade_seconds': settings['crossfade_seconds'],
        'automix': settings['automix'],
        'automix_blend_seconds': settings['automix_blend'],
        'karaoke': settings['karaoke_mode'],
        'radio': settings.get('radio'),
        'radio_stations': _radio_stations(),
        'idle_disconnect_minutes': 0,
        'sleep_timer_ends_at': 0,
        'is_247': False,
        'current': current,
        'stems_available': _stems_available(),
        'queue': [_song_json(item) for item in (player.get('queue') or [])[:100]],
        'queue_length': len(player.get('queue') or []),
        'history': [],
        'active_playlist': (track or {}).get('playlist', {}).get('name') if (track or {}).get('playlist') else None,
        'active_playlist_cover': (track or {}).get('playlist', {}).get('cover') if (track or {}).get('playlist') else None,
        'listeners': [m.get('name') for m in members if not m.get('bot')],
    }


async def play(guild_id, query, requested_by='Music dashboard'):
    channel_id = channel_id_from(guild_id)
    await _request('POST', '/api/bot/player', {
        'channelId': channel_id,
        'query': query,
        'requestedBy': requested_by,
    })
    _cache['at'] = 0.0
    return await room_state(guild_id)


def _seconds(duration):
    if isinstance(duration, (int, float)):
        return duration
    try:
        parts = [int(p) for p in str(duration).split(':')]
    except ValueError:
        return None
    total = 0
    for part in parts:
        total = total * 60 + part
    return total or None


def _playlist_track(entry):
    """A saved playlist entry as a Huddle placeholder track."""
    url = entry.get('url') or ''
    # Spotify imports store "spotify:search:<title artist>"; that is a search.
    query = url[len('spotify:search:'):] if url.startswith('spotify:search:') else url
    title = entry.get('title') or query
    artist = ''
    if ' — ' in title:
        title, artist = title.split(' — ', 1)
    artist = entry.get('artist') or artist
    return {
        'query': query or title,
        'title': title,
        'artist': artist,
        'thumbnail': entry.get('thumbnail'),
        'duration': _seconds(entry.get('duration')),
    }


async def play_many(guild_id, entries, playlist_name, cover=None, start_now=False,
                    mixes=None, next_up=False):
    """Queue a whole playlist at once; the bot resolves each one as it nears.

    `mixes` holds each entry's transition into the next when the playlist is
    mixed (see webui.playlist_mix_specs).  `next_up` puts them ahead of what is
    already queued, in order."""
    tracks = [_playlist_track(entry) for entry in entries]
    for track, spec in zip(tracks, mixes or []):
        track['mix'] = spec
    await _request('POST', '/api/bot/player', {
        'channelId': channel_id_from(guild_id),
        'tracks': tracks,
        'startNow': bool(start_now),
        'next': bool(next_up),
        'playlist': {'name': playlist_name, 'cover': cover},
        'requestedBy': f'Playlist: {playlist_name}',
    })
    _cache['at'] = 0.0
    return await room_state(guild_id)


async def _room_player(guild_id):
    channel_id = channel_id_from(guild_id)
    for server in await fetch_servers(force=True):
        for room in server.get('voiceChannels') or []:
            if room.get('id') == channel_id:
                return room.get('player') or {}
    raise KeyError(guild_id)


async def radio_next(guild_id, player=None, now=False):
    """Queue the next song of the room's mood radio (settings 'radio'): the next of its shuffled lap through the
    station (stations.radio_next), skipping what the room heard lately (its queue, the stats log) or disliked.
    `now` plays it at once in place of the queue, like a playlist's ▶. Returns its title, or None when the radio
    is off or has no songs."""
    import stations
    station = settings_for(guild_id).get('radio')
    if station not in stations.STATIONS:
        return None
    if player is None:
        player = await _room_player(guild_id)
    tracks = [player.get('track')] + list(player.get('queue') or [])
    recent = [t.get(k) for t in reversed([t for t in tracks if t]) for k in ('pageUrl', 'query', 'title')]
    recent += [p.get('url') for p in await asyncio.to_thread(played, guild_id, 250)]
    never = [e.get('url') for entries in _read_json(_DISLIKES_FILE, {}).values() for e in entries or ()
             if str(e.get('guild_id')) == guild_id]
    pick = await asyncio.to_thread(stations.radio_next, guild_id, station, recent, never)
    if not pick:
        return None
    vid, title = pick
    url = f'https://www.youtube.com/watch?v={vid}'
    if now:
        await play_many(guild_id, [{'title': stations.clean_title(title) or url, 'url': url, 'source_type': 'youtube',
                                    'thumbnail': f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'}],
                        f'📻 {stations.label(station)} radio', start_now=True)
    else:
        await play(guild_id, url, requested_by=f'📻 {stations.label(station)} radio')
    logger.info('Radio %s for %s: %s', station, guild_id, title)
    return title


async def resolve(channel_id, track_id):
    """Ask Huddle to look up the audio for one queued placeholder."""
    return await _request('POST', '/api/bot/player', {
        'channelId': channel_id,
        'resolveTrackId': track_id,
    })


#: Dashboard action names that map straight onto a hub player action.
_SIMPLE_ACTIONS = {
    'pause': {'name': 'pause'},
    'resume': {'name': 'resume'},
    'skip': {'name': 'skip'},
    'stop': {'name': 'stop'},
    'shuffle': {'name': 'shuffle'},
    'clear': {'name': 'clear'},
}


def queue_action(name, body, length):
    """The hub player action for the web player's reorder / top / skipto buttons (0-based on both sides)."""
    def position(key):
        try:
            value = int(body.get(key, -1))
        except (TypeError, ValueError):
            value = -1
        if not 0 <= value < length:
            raise ValueError('That queue position no longer exists.')
        return value
    if name == 'reorder':
        return {'name': 'move', 'from': position('from'), 'to': position('to')}
    if name == 'top':
        return {'name': 'move', 'from': position('index'), 'to': 0}
    return {'name': 'skipto', 'index': position('index')}


async def action(guild_id, body):
    """Translates a dashboard action into a hub player action."""
    name = body.get('action')
    if name == 'settings':
        return await room_state(guild_id)
    if name in ('like', 'dislike'):
        result = await feedback(guild_id, body.get('user_id') or 'huddle', name)
        state = await room_state(guild_id)
        state['feedback'] = {**result, 'kind': name}
        return state
    if name == 'longhistory':
        return {'plays': played(guild_id, int(body.get('limit') or 250))}
    if name in ('stats', 'wrapped'):
        state = await room_state(guild_id)
        state['report'] = stats(guild_id, wrapped=name == 'wrapped')
        return state
    settings = settings_for(guild_id)
    if name == 'radio':
        import stations
        raw = str(body.get('station') or 'off').strip()
        station = None if raw.lower() in ('off', 'none', 'stop') else stations.station_id(raw)
        if station is None and raw.lower() not in ('off', 'none', 'stop'):
            raise ValueError('Unknown radio station. Try: ' + ', '.join(stations.STATIONS))
        update_settings(guild_id, radio=station)
        player = await _room_player(guild_id) if station else {}
        if station and body.get('now'):
            await radio_next(guild_id, player, now=True)    # the web player's ▶: the station, right now
        elif station and not player.get('queue'):
            await radio_next(guild_id, player)      # its first song now (or next, after the one playing)
        return await room_state(guild_id)
    if name in ('autoplay', 'artist_diversity', 'vibe_match', 'automix', 'karaoke'):
        key = 'karaoke_mode' if name == 'karaoke' else name
        enabled = body.get('enabled')
        if enabled is None:
            enabled = not bool(settings.get(key))
        update_settings(guild_id, **{key: bool(enabled)})
        return await room_state(guild_id)
    if name == 'automix_blend':
        update_settings(
            guild_id,
            automix_blend=max(4, min(15, int(body.get('seconds') or 8))),
        )
        return await room_state(guild_id)
    if name == 'filter':
        preset = str(body.get('preset') or 'off')
        if preset not in ('off', 'bassboost', 'nightcore', 'slowed', '8d', 'karaoke'):
            raise ValueError('invalid filter preset')
        update_settings(
            guild_id,
            audio_filter=None if preset == 'off' else preset,
            karaoke_mode=preset == 'karaoke',
        )
        return await room_state(guild_id)
    if name == 'crossfade':
        update_settings(
            guild_id,
            crossfade_seconds=max(0, min(10, int(body.get('seconds') or 0))),
        )
        return await room_state(guild_id)

    if name in _SIMPLE_ACTIONS:
        payload = dict(_SIMPLE_ACTIONS[name])
    elif name == 'volume':
        payload = {'name': 'volume', 'volume': int(body.get('level') or 0)}
    elif name == 'seek':
        payload = {'name': 'seek', 'positionMs': int(float(body.get('seconds') or 0) * 1000)}
    elif name == 'loop':
        mode = body.get('mode') or 'off'
        payload = {'name': 'loop',
                   'mode': {'song': 'track', 'track': 'track', 'queue': 'queue'}.get(mode, 'off')}
    elif name == 'remove':
        payload = {'name': 'remove', 'index': int(body.get('index') or 0)}
    elif name in ('reorder', 'top', 'skipto'):
        # The hub clamps positions instead of refusing them, so a stale click (the queue moved on since the page drew
        # it) would move or play the wrong song: check against the queue as it is now, like the Discord player does.
        length = len((await _room_player(guild_id)).get('queue') or [])
        payload = queue_action(name, body, length)
    elif name == 'previous':
        # Huddle keeps no history yet; restarting the track is the closest thing.
        payload = {'name': 'seek', 'positionMs': 0}
    else:
        raise ValueError(f'{name} is not supported for Huddle rooms')

    channel_id = channel_id_from(guild_id)
    await _request('POST', '/api/bot/player', {'channelId': channel_id, 'action': payload})
    _cache['at'] = 0.0
    return await room_state(guild_id)


def _feedback_file(kind):
    return _FAVORITES_FILE if kind == 'like' else _DISLIKES_FILE


async def feedback(guild_id, user_id, kind):
    """Toggle a room-scoped like/dislike in the bot's existing data files."""
    if kind not in ('like', 'dislike'):
        raise ValueError('feedback must be like or dislike')
    state = await room_state(guild_id)
    current = state.get('current')
    if not current:
        raise ValueError('Nothing is playing.')
    channel_id = channel_id_from(guild_id)
    servers = await fetch_servers(force=True)
    track = None
    for server in servers:
        for room in server.get('voiceChannels') or []:
            if room.get('id') == channel_id:
                track = (room.get('player') or {}).get('track')
                break
    if not track:
        raise ValueError('Nothing is playing.')

    path = _feedback_file(kind)
    data = _read_json_file(path, {})          # edited in place below: never the cached copy
    stable_user_id = int.from_bytes(
        hashlib.sha256(str(user_id).encode('utf-8')).digest()[:8], 'big'
    ) & 0x7FFFFFFFFFFFFFFF
    entries = data.setdefault(str(stable_user_id), [])
    url = track.get('pageUrl') or track.get('audioUrl')
    for index, entry in enumerate(entries):
        if entry.get('url') == url and str(entry.get('guild_id')) == guild_id:
            entries.pop(index)
            _write_json(path, data)
            return {'added': False, 'title': track.get('title') or 'track'}
    entries.append({
        'title': track.get('title') or 'Unknown',
        'url': url,
        'artist': track.get('artist'),
        'guild_id': guild_id,
    })
    _write_json(path, data)
    return {'added': True, 'title': track.get('title') or 'track'}


def record_play(channel_id, track):
    """Write Huddle plays into the exact stats stream used by /stats/wrapped."""
    if not track:
        return
    entry = {
        'ts': int(time.time()),
        'guild_id': PREFIX + str(channel_id),
        'user_id': track.get('requestedBy'),
        'user_name': track.get('requestedBy') or 'Huddle',
        'title': track.get('title') or 'Unknown',
        'url': track.get('pageUrl') or track.get('audioUrl'),
        'seconds': track.get('duration') or 0,
        'channel_id': channel_id,
    }
    try:
        # A publisher restart can rediscover the track already in progress. Avoid
        # counting that as a second listen in stats/wrapped.
        try:
            with open(_STATS_FILE, 'rb') as handle:
                handle.seek(0, 2)
                end = handle.tell()
                handle.seek(max(0, end - 16384))
                recent_lines = handle.read().decode('utf-8', errors='ignore').splitlines()
            for line in reversed(recent_lines[-50:]):
                try:
                    recent = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    recent.get('guild_id') == entry['guild_id']
                    and recent.get('url') == entry['url']
                    and entry['ts'] - int(recent.get('ts') or 0) < 120
                ):
                    return
        except FileNotFoundError:
            pass
        with open(_STATS_FILE, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError as error:
        logger.debug('Could not log Huddle play: %s', error)


def played(guild_id, limit=250):
    """The room's last `limit` plays from the stats log, newest first.

    Unlike the hub's own history this survives restarts and includes Smart
    Autoplay picks, so /longhistory can find a song from earlier in the day."""
    limit = max(1, min(250, limit))
    recent = deque(maxlen=limit)
    try:
        with open(_STATS_FILE, 'r', encoding='utf-8') as handle:
            for line in handle:
                if guild_id not in line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(entry.get('guild_id')) == guild_id:
                    recent.append(entry)
    except FileNotFoundError:
        pass
    return [{
        'title': item.get('title') or 'Unknown',
        'url': item.get('url'),
        'seconds': item.get('seconds') or None,
        'ts': int(item.get('ts') or 0),
        'requestedBy': item.get('user_name'),
    } for item in reversed(recent)]


def stats(guild_id, wrapped=False):
    now = datetime.now()
    start = None
    label = 'All time'
    if wrapped:
        start = datetime(now.year, now.month, 1)
        label = f"{now.strftime('%B %Y')} so far"
    plays = []
    try:
        with open(_STATS_FILE, 'r', encoding='utf-8') as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(entry.get('guild_id')) != guild_id:
                    continue
                if start and int(entry.get('ts') or 0) < int(start.timestamp()):
                    continue
                plays.append(entry)
    except FileNotFoundError:
        pass
    songs = Counter(item.get('title') or 'Unknown' for item in plays).most_common(5)
    requesters = Counter(
        item.get('user_name') or 'Unknown' for item in plays
    ).most_common(5)
    return {
        'label': label,
        'plays': len(plays),
        'unique': len({item.get('url') for item in plays}),
        'hours': round(sum(item.get('seconds') or 0 for item in plays) / 3600, 1),
        'topSongs': songs,
        'topRequesters': requesters,
    }


async def say(channel_id, text, link=None, action_label=None):
    """Posts a bot message into a Huddle text channel."""
    if not enabled():
        return
    try:
        await _request('POST', '/api/bots/messages', {
            'channelId': channel_id,
            'content': text,
            'name': 'Music + Watch',
            'avatar': '♫',
            'link': link,
            'actionLabel': action_label,
        })
    except Exception as error:
        logger.debug('Could not post to Huddle: %s', error)
