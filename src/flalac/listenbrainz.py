"""Sends the plays made away from Jellyfin (on an iPod, synced through iTunes or Music) to
ListenBrainz, so its statistics and recommendations see them too.

Plays made in Jellyfin are not sent here: Jellyfin's ListenBrainz plugin sends those.

iTunes keeps only a play count and the date of the last play, so when a song was played several
times since the last sync, only the newest play has its real time. The others are placed before
it, one song length apart, and spread evenly back to the previous sync when they don't fit.

Authentication is a user token (listenbrainz.org → Settings → User token) sent as
`Authorization: Token …`.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import __version__
from .config import Settings
from .media import facts, read_tags

API = "https://api.listenbrainz.org"
# ListenBrainz accepts up to 1000 listens per request; smaller batches keep requests small
BATCH = 100
# Plays without a usable length are spaced this far apart
DEFAULT_SECONDS = 240


class ListenBrainzError(RuntimeError):
    refused = False  # True when ListenBrainz will never take what was sent (HTTP 400)


class ListenBrainz:
    def __init__(self, token: str, url: str = API, opener: Callable = urllib.request.urlopen):
        self.token = token
        self.url = url.rstrip("/")
        self._open = opener

    @classmethod
    def from_settings(cls, settings: Settings) -> ListenBrainz | None:
        return cls(settings.listenbrainz_token) if settings.listenbrainz_token else None

    def _call(self, method: str, path: str, body: dict | None = None) -> object:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method)
        request.add_header("Authorization", f"Token {self.token}")
        request.add_header("User-Agent", f"flalac/{__version__}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._open(request, timeout=60) as response:
                raw = response.read()
        except Exception as error:
            problem = ListenBrainzError(f"{method} {path}: {error}")
            problem.refused = isinstance(error, urllib.error.HTTPError) and error.code == 400
            raise problem from error
        return json.loads(raw) if raw else None

    def user(self) -> str:
        """The user name the token belongs to; ListenBrainzError when it is not valid."""
        answer = self._call("GET", "/1/validate-token")
        if not isinstance(answer, dict) or not answer.get("valid"):
            raise ListenBrainzError("the token is not valid")
        return str(answer.get("user_name", ""))

    def submit(self, listens: list[dict]) -> None:
        """Past plays, sent as an import (no "playing now")."""
        for start in range(0, len(listens), BATCH):
            body = {"listen_type": "import", "payload": listens[start : start + BATCH]}
            self._call("POST", "/1/submit-listens", body)


def play_times(count: int, last_played: float, since: float, now: float, seconds: float) -> list:
    """When `count` plays made between `since` (the previous sync, 0 when unknown) and `now`
    happened, newest first, as whole seconds. The newest is the last played date when iTunes
    has one in that window."""
    if count <= 0:
        return []
    newest = last_played if since < last_played <= now else now
    step = max(seconds, 30.0) if seconds > 0 else DEFAULT_SECONDS
    times = [newest - k * step for k in range(count)]
    if since and times[-1] <= since:
        # They don't fit one song apart: spread them over the time there was
        gap = (newest - since) / count
        times = [newest - k * gap for k in range(count)]
    return [int(t) for t in times]


def _ids(values: list[str]) -> list[str]:
    """MBIDs from tag values; Picard writes several in one value with "; " in some formats."""
    found = []
    for value in values:
        for part in re.split(r"[;,/]", value):
            part = part.strip().lower()
            if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", part):
                found.append(part)
    return found


def describe(path: Path) -> tuple[dict, float] | None:
    """The song's track_metadata for ListenBrainz and its length in seconds, read from its tags.
    None when the file can't be read or has no artist or title."""
    try:
        tags = read_tags(path)
    except Exception:
        return None
    artist = tags.first("artist") or tags.first("albumartist")
    title = tags.first("title")
    if not artist or not title:
        return None
    audio = facts(path)
    seconds = audio.seconds if audio else 0.0
    info: dict[str, object] = {
        "media_player": "iPod",
        "submission_client": "flalac",
        "submission_client_version": __version__,
    }
    single = {
        "recording_mbid": "musicbrainz_trackid",
        "release_mbid": "musicbrainz_albumid",
        "release_group_mbid": "musicbrainz_releasegroupid",
        "track_mbid": "musicbrainz_releasetrackid",
    }
    for field, key in single.items():
        ids = _ids(tags.values.get(key, []))
        if ids:
            info[field] = ids[0]
    artists = _ids(tags.values.get("musicbrainz_artistid", []))
    if artists:
        info["artist_mbids"] = artists
    number = tags.first("tracknumber").split("/")[0].strip()
    if number.isdigit():
        info["tracknumber"] = int(number)
    if seconds > 0:
        info["duration_ms"] = int(seconds * 1000)
    metadata: dict[str, object] = {"artist_name": artist, "track_name": title}
    album = tags.first("album")
    if album:
        metadata["release_name"] = album
    metadata["additional_info"] = info
    return metadata, seconds
