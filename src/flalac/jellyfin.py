"""The few Jellyfin calls flalac needs: read and set the play counts and last-played dates of
the songs in one library.

Jellyfin 10.9 or later. Authentication is an API key (Dashboard → API Keys) sent with the
`Authorization: MediaBrowser` scheme, the only one Jellyfin 12 accepts by default.
"""

from __future__ import annotations

import errno
import json
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from . import __version__
from .config import Settings


class JellyfinError(RuntimeError):
    pass


# macOS 15 and later ask before an app reaches the local network. While the question is open,
# and after a "Don't Allow", connecting fails at once with "No route to host". On a Mac, Jellyfin
# is tried again for this long, so the sync or test that raised the question still works once
# access is allowed. Elsewhere that error means the server is gone: it fails at once.
UNREACHABLE_WAIT = 30.0 if sys.platform == "darwin" else 0.0
UNREACHABLE_STEP = 2.0
UNREACHABLE = {errno.EHOSTUNREACH, errno.ENETUNREACH}
# Added to the error when the wait was not enough (shown in the app's summary and Settings)
UNREACHABLE_HINT = (
    " (is Flalac allowed in System Settings → Privacy & Security → Local Network?)"
    if sys.platform == "darwin"
    else ""
)


def _unreachable(error: BaseException) -> bool:
    """No route to the server: local network access not allowed (yet), or the server is gone."""
    reason = getattr(error, "reason", error)
    return isinstance(reason, OSError) and reason.errno in UNREACHABLE


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    plays: int
    last_played: float = 0.0  # when Jellyfin last saw it played (Unix time), 0 when never


def _unix_time(text: object) -> float:
    """Jellyfin's ISO 8601 UTC time (seven decimals, "Z") as Unix time; 0 when missing."""
    try:
        when = datetime.fromisoformat(str(text))
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp())


class Jellyfin:
    def __init__(
        self,
        url: str,
        api_key: str,
        user: str,
        music_path: str,
        opener: Callable = urllib.request.urlopen,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wait: float = UNREACHABLE_WAIT,
    ) -> None:
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.user = user
        self.music_path = music_path.rstrip("/")
        self._open = opener
        self._sleep = sleep
        self._clock = clock
        self._wait = wait  # waited out once per run: after that, no route fails at once
        self._user_id = ""

    @classmethod
    def from_settings(cls, settings: Settings) -> Jellyfin | None:
        if not (settings.jellyfin_url and settings.jellyfin_api_key and settings.jellyfin_user):
            return None
        return cls(
            settings.jellyfin_url,
            settings.jellyfin_api_key,
            settings.jellyfin_user,
            settings.jellyfin_music_path,
        )

    def _call(self, method: str, path: str, body: dict | None = None) -> object:
        auth = (
            f'MediaBrowser Client="flalac", Device="flalac", DeviceId="flalac", '
            f'Version="{__version__}", Token="{self.api_key}"'
        )
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method)
        request.add_header("Authorization", auth)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        deadline = self._clock() + self._wait
        while True:
            try:
                with self._open(request, timeout=60) as response:
                    raw = response.read()
                break
            except Exception as error:
                hint = ""
                if _unreachable(error):
                    if self._clock() < deadline:
                        self._sleep(UNREACHABLE_STEP)
                        continue
                    self._wait = 0.0
                    hint = UNREACHABLE_HINT
                raise JellyfinError(f"{method} {path.split('?')[0]}: {error}{hint}") from error
        return json.loads(raw) if raw else None

    def user_id(self) -> str:
        if not self._user_id:
            users = self._call("GET", "/Users") or []
            for user in users if isinstance(users, list) else []:
                if str(user.get("Name", "")).casefold() == self.user.casefold():
                    self._user_id = str(user["Id"])
                    break
            else:
                raise JellyfinError(f"no Jellyfin user named {self.user!r}")
        return self._user_id

    def play_counts(self) -> dict[str, Item]:
        """Songs under the music path, by path relative to it (NFC), with their play counts and
        last-played dates."""
        query = urllib.parse.urlencode(
            {
                "userId": self.user_id(),
                "IncludeItemTypes": "Audio",
                "Recursive": "true",
                "Fields": "Path",
                "EnableUserData": "true",
            }
        )
        result = self._call("GET", f"/Items?{query}") or {}
        prefix = self.music_path + "/"
        found: dict[str, Item] = {}
        for item in result.get("Items", []) if isinstance(result, dict) else []:
            path = str(item.get("Path") or "")
            if not path.startswith(prefix):
                continue
            rel = unicodedata.normalize("NFC", path[len(prefix) :])
            data = item.get("UserData") or {}
            plays = int(data.get("PlayCount") or 0)
            last = _unix_time(data["LastPlayedDate"]) if data.get("LastPlayedDate") else 0.0
            found[rel] = Item(str(item["Id"]), plays, last)
        return found

    def set_play_count(self, item_id: str, plays: int, last_played: float = 0.0) -> None:
        """Set the play count, and the last-played date when one is given (Unix time)."""
        query = urllib.parse.urlencode({"userId": self.user_id()})
        item = urllib.parse.quote(item_id, safe="")
        body: dict[str, object] = {"PlayCount": plays, "Played": plays > 0}
        if last_played > 0:
            when = datetime.fromtimestamp(last_played, UTC)
            body["LastPlayedDate"] = when.isoformat(timespec="seconds").replace("+00:00", "Z")
        self._call("POST", f"/UserItems/{item}/UserData?{query}", body)
