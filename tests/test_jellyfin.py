"""The Jellyfin client waits for macOS's local network question instead of failing at once,
and reads and sets play counts with their last-played dates."""

import errno
import io
import json
import urllib.error

import pytest

from flalac import jellyfin
from flalac.jellyfin import UNREACHABLE_STEP, Jellyfin, JellyfinError

USERS = [{"Name": "kintsugi", "Id": "u1"}]
WAIT = 30.0


class Opener:
    """Fails with the given errors first, then answers like Jellyfin's /Users."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = 0

    def __call__(self, request, timeout):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return io.BytesIO(json.dumps(USERS).encode())


class Clock:
    """Time that moves only when the client sleeps, or when a connection attempt takes time."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def unreachable(code=errno.EHOSTUNREACH):
    return urllib.error.URLError(OSError(code, "No route to host"))


def client(opener, clock, wait=WAIT):
    return Jellyfin(
        "http://nas:8096", "key", "kintsugi", "/music",
        opener=opener, sleep=clock.sleep, clock=clock, wait=wait,
    )  # fmt: skip


def test_waits_for_local_network_access():
    clock = Clock()
    opener = Opener(unreachable(), unreachable(errno.ENETUNREACH))
    assert client(opener, clock).user_id() == "u1"
    assert opener.calls == 3
    assert clock.slept == [UNREACHABLE_STEP, UNREACHABLE_STEP]


def test_gives_up_after_the_wait_and_then_fails_at_once(monkeypatch):
    monkeypatch.setattr(jellyfin, "UNREACHABLE_HINT", " (allow it)")
    clock = Clock()
    opener = Opener(*[unreachable() for _ in range(100)])
    jelly = client(opener, clock)
    with pytest.raises(JellyfinError, match=r"No route to host> \(allow it\)$"):
        jelly.user_id()
    assert sum(clock.slept) == pytest.approx(WAIT)
    calls, slept = opener.calls, len(clock.slept)
    with pytest.raises(JellyfinError):
        jelly.user_id()
    assert opener.calls == calls + 1  # no second wait in the same run
    assert len(clock.slept) == slept


def test_the_wait_counts_slow_attempts_too():
    """A server that is really gone can take seconds per attempt (ARP): 30 s in all, not more."""
    clock = Clock()

    def slow(request, timeout):
        clock.now += 5.0
        raise unreachable()

    with pytest.raises(JellyfinError):
        client(slow, clock).user_id()
    # The last attempt may start just before the end of the wait
    assert clock.now - 1000.0 <= WAIT + UNREACHABLE_STEP + 5.0


def test_no_wait_off_a_mac():
    clock = Clock()
    opener = Opener(unreachable())
    with pytest.raises(JellyfinError):
        client(opener, clock, wait=0.0).user_id()
    assert (opener.calls, clock.slept) == (1, [])


def test_other_errors_are_not_retried():
    clock = Clock()
    opener = Opener(urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused")))
    with pytest.raises(JellyfinError, match="refused"):
        client(opener, clock).user_id()
    assert (opener.calls, clock.slept) == (1, [])


def test_the_wait_is_only_for_macs():
    on_a_mac = jellyfin.sys.platform == "darwin"
    assert (jellyfin.UNREACHABLE_WAIT > 0) is on_a_mac
    assert bool(jellyfin.UNREACHABLE_HINT) is on_a_mac


class Server:
    """Answers /Users and /Items like Jellyfin and keeps what is posted."""

    def __init__(self, items):
        self.items = items
        self.posted = []

    def __call__(self, request, timeout):
        if request.get_method() == "POST":
            self.posted.append((request.full_url, json.loads(request.data)))
            return io.BytesIO(b"")
        answer = {"Items": self.items} if "/Items?" in request.full_url else USERS
        return io.BytesIO(json.dumps(answer).encode())


def test_play_counts_come_with_the_last_played_date():
    server = Server(
        [
            {"Id": "a", "Path": "/music/A/One.flac",
             "UserData": {"PlayCount": 3, "LastPlayedDate": "2026-12-17T15:26:00.1234567Z"}},
            {"Id": "b", "Path": "/music/A/Two.flac", "UserData": {"PlayCount": 0}},
            {"Id": "c", "Path": "/elsewhere/Three.flac", "UserData": {"PlayCount": 9}},
        ]
    )  # fmt: skip
    counts = client(server, Clock()).play_counts()
    assert set(counts) == {"A/One.flac", "A/Two.flac"}
    assert counts["A/One.flac"].plays == 3
    assert counts["A/One.flac"].last_played == pytest.approx(1797521160.123456)
    assert counts["A/Two.flac"].last_played == 0.0


def test_the_last_played_date_is_sent_only_when_given():
    server = Server([])
    jelly = client(server, Clock())
    jelly.set_play_count("a", 4)
    jelly.set_play_count("a", 5, 1797521160.9)
    assert [body for _, body in server.posted] == [
        {"PlayCount": 4, "Played": True},
        {"PlayCount": 5, "Played": True, "LastPlayedDate": "2026-12-17T15:26:00Z"},
    ]
    assert server.posted[0][0] == "http://nas:8096/UserItems/a/UserData?userId=u1"
