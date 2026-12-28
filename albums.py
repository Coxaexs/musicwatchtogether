"""Finding albums by name and listing their songs in album order.

Deezer's public catalogue needs no key, so album search works whether or not
the Spotify credentials are set.  An album is addressed by a link
(https://www.deezer.com/album/<id>) that webui.py and music.py expand to its
songs the same way they expand a Spotify album link.
"""
import asyncio
import re
from urllib.parse import quote

import aiohttp

API = 'https://api.deezer.com'
# Hoffle's queue holds 500 songs at most, and no real album is longer.
MAX_TRACKS = 500
_ALBUM_LINK = re.compile(
    r'(?:https?://)?(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?album/(\d+)'
    r'|^deezer:(?:album:)?(\d+)$',
    re.IGNORECASE,
)


class AlbumError(RuntimeError):
    """The album source could not answer (down, rate limited, unknown album)."""


def album_id(text):
    """The Deezer album id in a link or "deezer:<id>", else None."""
    match = _ALBUM_LINK.search(str(text or '').strip())
    return (match.group(1) or match.group(2)) if match else None


def album_link(identifier):
    return f'https://www.deezer.com/album/{identifier}'


async def _get_json(path):
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f'{API}{path}') as response:
                if response.status != 200:
                    raise AlbumError(f'Deezer answered {response.status}.')
                data = await response.json(content_type=None)
    except AlbumError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
        raise AlbumError(f'Album search is unavailable: {error}') from error
    # Deezer reports problems inside a 200 answer.
    if isinstance(data, dict) and data.get('error'):
        raise AlbumError(str((data['error'] or {}).get('message') or 'Deezer refused the request.'))
    return data


def _year(date):
    match = re.match(r'(\d{4})', str(date or ''))
    return int(match.group(1)) if match else None


def _album_json(item, detail=None):
    detail = detail or {}
    return {
        'id': str(item.get('id')),
        'title': str(item.get('title') or 'Unknown album').strip(),
        'artist': str((item.get('artist') or {}).get('name') or '').strip(),
        'cover': item.get('cover_big') or item.get('cover_medium') or item.get('cover') or None,
        'year': _year(detail.get('release_date') or item.get('release_date')),
        'tracks': int(detail.get('nb_tracks') or item.get('nb_tracks') or 0) or None,
        'url': album_link(item.get('id')),
    }


async def search_albums(query, limit=8, get_json=_get_json, years=True):
    """Albums matching a name, best match first, one entry per title and artist.

    The year only comes with an album's own record, so those are fetched side
    by side; one that fails just goes without a year.  `years=False` skips
    them: Deezer allows 50 requests in 5 seconds, too few for as-you-type."""
    query = re.sub(r'\s+', ' ', str(query or '')).strip()
    if not query:
        return []
    data = await get_json(f'/search/album?q={quote(query)}&limit={limit * 2}')
    seen, items = set(), []
    for item in (data or {}).get('data') or []:
        if not item.get('id'):
            continue
        key = (str(item.get('title') or '').casefold(), str((item.get('artist') or {}).get('name') or '').casefold())
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= limit:
            break

    async def detail(item):
        try:
            return await get_json(f"/album/{item['id']}")
        except AlbumError:
            return {}

    details = await asyncio.gather(*(detail(item) for item in items)) if years else [{}] * len(items)
    return [_album_json(item, extra) for item, extra in zip(items, details)]


async def fetch_album(identifier, limit=MAX_TRACKS, get_json=_get_json):
    """One album with every song in album order (disc by disc).

    Shaped like the Spotify collection payload (`kind`, `name`, `cover`,
    `total`, `tracks` with `title`, `search_query`, `artists`, `duration_ms`,
    `thumbnail`) so both expand the same way."""
    identifier = str(identifier)
    meta = await get_json(f'/album/{identifier}')
    if not isinstance(meta, dict) or not meta.get('id'):
        raise AlbumError('That album was not found.')
    total = int(meta.get('nb_tracks') or 0)
    items, index = [], 0
    while len(items) < limit:
        page = (await get_json(f'/album/{identifier}/tracks?limit=100&index={index}')).get('data') or []
        if not page:
            break
        items.extend(page)
        index += len(page)
        if total and len(items) >= total:
            break
    # Normally already in order; sorted in case a disc comes back out of turn.
    if all(item.get('disk_number') and item.get('track_position') for item in items):
        items.sort(key=lambda item: (item['disk_number'], item['track_position']))
    cover = meta.get('cover_big') or meta.get('cover_medium') or None
    album_artist = str((meta.get('artist') or {}).get('name') or '').strip()
    tracks = []
    for item in items[:limit]:
        title = str(item.get('title') or '').strip()
        if not title:
            continue
        artist = str((item.get('artist') or {}).get('name') or album_artist).strip()
        tracks.append({
            'name': title,
            'title': f'{title} — {artist}' if artist else title,
            'search_query': f'{title} {artist}'.strip(),
            'artists': [artist] if artist else [],
            'duration_ms': (int(item['duration']) * 1000) if item.get('duration') else None,
            'thumbnail': cover,
        })
    if not tracks:
        raise AlbumError('That album has no songs.')
    return {
        'kind': 'album',
        'name': str(meta.get('title') or 'Album').strip(),
        'artist': album_artist,
        'cover': cover,
        'year': _year(meta.get('release_date')),
        'total': max(total, len(tracks)),
        'tracks': tracks,
    }
