"""The Mac sync: library actions for the AppleScript and play counts with Jellyfin."""

from __future__ import annotations

import time
import unicodedata
from pathlib import Path

import pytest
from conftest import make_flac

from flalac.config import Settings
from flalac.db import Database, Track
from flalac.jellyfin import Item, JellyfinError
from flalac.listenbrainz import ListenBrainzError
from flalac.macsync import MacSync, parse_request

ROOT = "/Volumes/Music/ALAC"


class FakeJellyfin:
    def __init__(self, counts: dict[str, int], dates: dict[str, float] | None = None) -> None:
        self.counts = counts
        self.dates = dates or {}  # last-played dates (Unix time)
        self.saves = 0
        self.fail = False

    def play_counts(self) -> dict[str, Item]:
        return {
            rel: Item(f"id-{rel}", n, self.dates.get(rel, 0.0)) for rel, n in self.counts.items()
        }

    def set_play_count(self, item_id: str, plays: int, last_played: float = 0.0) -> None:
        if self.fail:
            raise JellyfinError("down")
        self.saves += 1
        self.counts[item_id.removeprefix("id-")] = plays
        if last_played:
            self.dates[item_id.removeprefix("id-")] = last_played


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "flalac.db")
    yield database
    database.close()


def mirror(db: Database, name: str, identity: str, updated: float = 1.0) -> None:
    db.save(
        Track(
            rel=f"A/{name}.flac",
            size=1,
            mtime=1.0,
            identity=identity,
            tag_hash="t",
            target_rel=f"A/{name}.m4a",
            output_key="k",
            lyrics_source="none",
            lyrics_hash=None,
            lyrics_locked=0,
            status="synced",
            error=None,
            updated=updated,
        )
    )


def request(*tracks: tuple[str, int, str]) -> str:
    lines = ["mac\tMacBook", f"root\t{ROOT}/"]
    lines += [f"track\t{pid}\t{plays}\t{path}" for pid, plays, path in tracks]
    return "\n".join(lines)


def run(db: Database, jellyfin: FakeJellyfin | None, text: str) -> list[str]:
    return MacSync(Settings(), db, jellyfin).sync(parse_request(text))


def test_first_sync_adds_every_mirrored_song(db):
    mirror(db, "One", "i1")
    mirror(db, "Two", "i2")
    assert run(db, None, request()) == [f"add\t{ROOT}/A/One.m4a", f"add\t{ROOT}/A/Two.m4a"]


def test_first_pairing_keeps_the_larger_count_then_plays_add_up(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 7})
    actions = run(db, jelly, request(("P1", 3, f"{ROOT}/A/One.m4a")))
    assert actions == ["plays\tP1\t7"]
    assert jelly.counts["A/One.flac"] == 7
    jelly.counts["A/One.flac"] = 10  # 3 plays on Jellyfin
    actions = run(db, jelly, request(("P1", 9, f"{ROOT}/A/One.m4a")))  # 2 on this Mac
    assert actions[0] == "plays\tP1\t12"
    assert jelly.counts["A/One.flac"] == 12


def test_decreases_are_not_passed_on(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 5})
    run(db, jelly, request(("P1", 5, f"{ROOT}/A/One.m4a")))
    actions = run(db, jelly, request(("P1", 0, f"{ROOT}/A/One.m4a")))  # count reset on the Mac
    assert actions == ["plays\tP1\t5"]
    assert jelly.counts["A/One.flac"] == 5


def test_renamed_song_is_followed_and_keeps_its_plays(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 4})
    run(db, jelly, request(("P1", 4, f"{ROOT}/A/One.m4a")))
    db.rename("A/One.flac", "A/Uno.flac")
    track = db.get("A/Uno.flac")
    track.target_rel = "A/Uno.m4a"
    db.save(track)
    jelly.counts = {"A/Uno.flac": 4}
    actions = run(db, jelly, request(("P1", 4, "")))  # Music shows the old file as missing
    assert actions == [f"move\tP1\t{ROOT}/A/Uno.m4a", "refresh\tP1"]


def test_deleted_song_is_removed_and_other_songs_are_left_alone(db):
    mirror(db, "One", "i1")
    actions = run(
        db,
        None,
        request(
            ("P1", 0, f"{ROOT}/A/One.m4a"),
            ("P2", 0, f"{ROOT}/A/Gone.m4a"),
            ("P3", 9, "/Users/me/Music/Podcast.mp3"),
            ("P4", 0, ""),
        ),
    )
    assert actions == ["remove\tP2"]


def test_retagged_song_is_refreshed(db):
    mirror(db, "One", "i1", updated=1.0)
    run(db, None, request(("P1", 0, f"{ROOT}/A/One.m4a")))
    mirror(db, "One", "i1", updated=4_000_000_000.0)  # retagged after the last sync
    assert run(db, None, request(("P1", 0, f"{ROOT}/A/One.m4a"))) == ["refresh\tP1"]


def test_failed_jellyfin_update_is_retried(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 1})
    jelly.fail = True
    actions = run(db, jelly, request(("P1", 6, f"{ROOT}/A/One.m4a")))
    assert any(a.startswith("info\t1 Jellyfin play counts could not be saved") for a in actions)
    jelly.fail = False
    run(db, jelly, request(("P1", 6, f"{ROOT}/A/One.m4a")))
    assert jelly.counts["A/One.flac"] == 6  # not 11: the 5 plays are not counted twice


def test_accented_paths_match_whatever_the_normalization(db):
    mirror(db, "Réel", "i1")
    nfd = unicodedata.normalize("NFD", f"{ROOT}/A/Réel.m4a")
    assert run(db, None, request(("P1", 0, nfd))) == []


def test_a_song_whose_last_retag_failed_stays_in_the_library(db):
    mirror(db, "One", "i1")
    mirror(db, "Two", "i2")
    text = request(("P1", 5, f"{ROOT}/A/One.m4a"), ("P2", 9, f"{ROOT}/A/Two.m4a"))
    assert run(db, None, text) == []
    track = db.get("A/Two.flac")
    track.status, track.error = "error", "RemoteDisconnected"  # the copy is still on disk
    db.save(track)
    assert not [action for action in run(db, None, text) if action.startswith("remove")]


def test_only_a_changed_copy_is_refreshed(db):
    mirror(db, "One", "i1")
    text = request(("P1", 0, f"{ROOT}/A/One.m4a"))
    run(db, None, text)
    track = db.get("A/One.flac")
    track.changed = 1.0  # checked again since (updated moves), but the file is as it was
    db.save(track)
    assert run(db, None, text) == []
    track.changed = 4_000_000_000.0
    db.save(track)
    assert run(db, None, text) == ["refresh\tP1"]


def test_renamed_song_is_followed_without_jellyfin(db):
    mirror(db, "One", "i1")
    run(db, None, request(("P1", 2, f"{ROOT}/A/One.m4a")))
    db.rename("A/One.flac", "A/Uno.flac")
    track = db.get("A/Uno.flac")
    track.target_rel = "A/Uno.m4a"
    db.save(track)
    actions = run(db, None, request(("P1", 2, "")))
    assert actions == [f"move\tP1\t{ROOT}/A/Uno.m4a", "refresh\tP1"]


def test_tracks_remembered_before_jellyfin_take_the_larger_count_when_first_paired(db):
    mirror(db, "One", "i1")
    run(db, None, request(("P1", 3, f"{ROOT}/A/One.m4a")))  # Jellyfin not set up yet
    jelly = FakeJellyfin({"A/One.flac": 5})  # the same plays, counted on both sides
    assert run(db, jelly, request(("P1", 3, f"{ROOT}/A/One.m4a"))) == ["plays\tP1\t5"]
    assert jelly.counts["A/One.flac"] == 5


def test_a_new_cover_re_adds_the_song_with_its_plays(db):
    mirror(db, "One", "i1")
    run(db, None, request(("P1", 4, f"{ROOT}/A/One.m4a")))
    track = db.get("A/One.flac")
    track.changed = track.art_changed = 4_000_000_000.0  # new cover after the last sync
    db.save(track)
    actions = run(db, None, request(("P1", 4, f"{ROOT}/A/One.m4a")))
    assert actions == [f"readd\tP1\t{ROOT}/A/One.m4a\t4"]
    assert "P1" not in db.mac_memory("MacBook")  # the new entry is paired next time


def test_a_re_added_song_carries_the_agreed_count_and_updates_jellyfin(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 4})
    run(db, jelly, request(("P1", 4, f"{ROOT}/A/One.m4a")))
    track = db.get("A/One.flac")
    track.art_changed = time.time()  # new cover after the last sync
    db.save(track)
    jelly.counts["A/One.flac"] = 6  # two plays on Jellyfin, one on this Mac
    actions = run(db, jelly, request(("P1", 5, f"{ROOT}/A/One.m4a")))
    assert actions[0] == f"readd\tP1\t{ROOT}/A/One.m4a\t7"
    assert not [a for a in actions if a.startswith(("plays", "refresh", "move"))]
    assert jelly.counts["A/One.flac"] == 7
    # next sync: the new entry (P9) is paired with the larger count, nothing is doubled
    actions = run(db, jelly, request(("P9", 7, f"{ROOT}/A/One.m4a")))
    assert not [a for a in actions if not a.startswith("info")]
    assert jelly.counts["A/One.flac"] == 7


def test_a_renamed_song_with_a_new_cover_is_re_added_at_its_new_path(db):
    mirror(db, "One", "i1")
    run(db, None, request(("P1", 1, f"{ROOT}/A/One.m4a")))
    db.rename("A/One.flac", "A/Uno.flac")
    track = db.get("A/Uno.flac")
    track.target_rel = "A/Uno.m4a"
    track.art_changed = 4_000_000_000.0
    db.save(track)
    assert run(db, None, request(("P1", 1, ""))) == [f"readd\tP1\t{ROOT}/A/Uno.m4a\t1"]


def test_each_change_is_listed_with_the_play_counts_before_and_after(db):
    mirror(db, "One", "i1")
    mirror(db, "Two", "i2")
    jelly = FakeJellyfin({"A/One.flac": 4, "A/Two.flac": 1})
    syncer = MacSync(Settings(), db, jelly)
    syncer.sync(
        parse_request(request(("P1", 3, f"{ROOT}/A/One.m4a"), ("P9", 0, f"{ROOT}/A/Gone.m4a")))
    )
    assert syncer.changes == [
        {"kind": "plays", "song": "A/One", "music": 3, "jellyfin": 4, "plays": 4},
        {"kind": "removed", "song": "A/Gone"},
        {"kind": "added", "song": "A/Two"},
    ]
    assert syncer.jellyfin_updated == 0
    jelly.counts["A/One.flac"] = 5
    syncer.sync(parse_request(request(("P1", 6, f"{ROOT}/A/One.m4a"))))
    assert syncer.changes[0] == {
        "kind": "plays",
        "song": "A/One",
        "music": 6,
        "jellyfin": 5,
        "plays": 7,
    }
    assert syncer.jellyfin_updated == 1


def test_a_failed_jellyfin_save_is_marked(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 1})
    jelly.fail = True
    syncer = MacSync(Settings(), db, jelly)
    syncer.sync(parse_request(request(("P1", 3, f"{ROOT}/A/One.m4a"))))
    assert syncer.changes[0]["jellyfin_failed"] is True
    assert syncer.jellyfin_updated == 0


class FakeMusic:
    """The Music app as itunes.py drives it: persistent IDs to paths and play counts."""

    def __init__(self) -> None:
        self.tracks: dict[str, tuple[str, int]] = {}
        self.next = 1
        self.refuses: set[str] = set()  # kinds of change that fail
        self.broken = False  # the whole script fails
        self.applied: list[str] = []

    def run(self, script: str, app: str, payload: str | None = None) -> str:
        from flalac import itunes

        if script is itunes.READ:
            # pid, plays, seconds since last played (never), path
            return "\n".join(f"{pid}\t{n}\t\t{p}" for pid, (p, n) in self.tracks.items())
        if script is itunes.ADD:
            for path in filter(None, (payload or "").split("\n")):
                self.tracks[f"N{self.next}"] = (path, 0)
                self.next += 1
            return "0"
        if self.broken:
            raise itunes.LibraryError("Music quit")
        failed = []
        for line in (payload or "").split("\n"):
            kind, pid, *rest = line.split("\t")
            path, plays = self.tracks[pid]
            self.applied.append(kind)
            if kind in self.refuses:
                failed.append(pid)
                continue
            if kind == "plays":
                self.tracks[pid] = (path, int(rest[0]))
        return "\n".join(failed)


def test_the_library_sync_keeps_notes_and_changes_of_both_rounds(db, tmp_path, monkeypatch):
    import dataclasses

    from flalac import itunes

    mirror(db, "One", "i1")
    mirror(db, "Two", "i2")
    music = FakeMusic()
    music.tracks["P1"] = (f"{ROOT}/A/One.m4a", 2)
    jelly = FakeJellyfin({"A/One.flac": 5, "A/Two.flac": 3})
    monkeypatch.setattr(itunes, "_run", music.run)
    monkeypatch.setattr(itunes.Jellyfin, "from_settings", staticmethod(lambda s: jelly))
    settings = dataclasses.replace(Settings(), target=Path(ROOT))
    result = itunes.sync_library(settings, db, "MacBook", app="Music")
    kinds = [(c["kind"], c["song"]) for c in result.changes]
    # round 1: P1 paired, Two added; round 2: the new entry for Two gets Jellyfin's count
    assert kinds == [("plays", "A/One"), ("added", "A/Two"), ("plays", "A/Two")]
    assert (result.added, result.plays, result.jellyfin) == (1, 2, 0)
    assert music.tracks["N1"] == (f"{ROOT}/A/Two.m4a", 3)
    jelly.counts["A/One.flac"] = 6
    music.tracks["P1"] = (f"{ROOT}/A/One.m4a", 6)
    music.tracks["N1"] = (f"{ROOT}/A/Two.m4a", 4)
    mirror(db, "Three", "i3")  # an add: a second round runs after Jellyfin was updated
    result = itunes.sync_library(settings, db, "MacBook", app="Music")
    assert result.added == 1 and result.jellyfin == 2
    assert result.notes == ["2 play counts updated in Jellyfin"]


def test_a_jellyfin_save_retried_in_the_second_round_is_listed_once(db, monkeypatch):
    import dataclasses

    from flalac import itunes

    mirror(db, "One", "i1")
    music = FakeMusic()
    music.tracks["P1"] = (f"{ROOT}/A/One.m4a", 5)
    jelly = FakeJellyfin({"A/One.flac": 2})
    real_save = jelly.set_play_count
    calls = []

    def flaky(item_id, plays, last_played=0.0):
        calls.append(plays)
        if len(calls) == 1:
            raise JellyfinError("down")
        real_save(item_id, plays, last_played)

    jelly.set_play_count = flaky
    monkeypatch.setattr(itunes, "_run", music.run)
    monkeypatch.setattr(itunes.Jellyfin, "from_settings", staticmethod(lambda s: jelly))
    mirror(db, "Two", "i2")  # an add, so a second round runs and retries the save
    result = itunes.sync_library(
        dataclasses.replace(Settings(), target=Path(ROOT)), db, "MacBook", app="Music"
    )
    one = [c for c in result.changes if c["song"] == "A/One"]
    assert len(one) == 1 and not one[0].get("jellyfin_failed")
    assert jelly.counts["A/One.flac"] == 5
    assert result.notes == ["1 play counts updated in Jellyfin"]


# Last-played dates -------------------------------------------------------------------------

DAY = 86400.0


def request_ago(pid: str, plays: int, ago: float, name: str = "One") -> str:
    """A newer script's request: the song was last played `ago` seconds ago."""
    return "\n".join(
        ["mac\tMacBook", f"root\t{ROOT}/", f"track\t{pid}\t{plays}\t{ago:.0f}\t{ROOT}/A/{name}.m4a"]
    )


def test_a_new_ipod_play_brings_its_date_to_jellyfin(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 4}, {"A/One.flac": time.time() - 30 * DAY})
    run(db, jelly, request_ago("P1", 4, 30 * DAY))  # paired, same plays, same date
    assert jelly.saves == 0
    run(db, jelly, request_ago("P1", 5, 3600))  # played on the iPod an hour ago
    assert jelly.counts["A/One.flac"] == 5
    assert jelly.dates["A/One.flac"] == pytest.approx(time.time() - 3600, abs=60)


def test_jellyfins_later_date_is_not_moved_back(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 4}, {"A/One.flac": time.time() - 60})
    run(db, jelly, request_ago("P1", 4, 5 * DAY))
    jelly.counts["A/One.flac"] = 5  # one more play in Jellyfin, a minute ago
    run(db, jelly, request_ago("P1", 6, DAY))  # and two on the iPod, yesterday at the latest
    assert jelly.counts["A/One.flac"] == 7
    assert jelly.dates["A/One.flac"] == pytest.approx(time.time() - 60, abs=60)


def test_dates_older_syncs_left_behind_are_set_right_once(db):
    mirror(db, "One", "i1")
    old = time.time() - 120 * DAY
    jelly = FakeJellyfin({"A/One.flac": 4}, {"A/One.flac": old})
    syncer = MacSync(Settings(), db, jelly)
    actions = syncer.sync(parse_request(request_ago("P1", 4, 2 * DAY)))  # no new count
    assert jelly.counts["A/One.flac"] == 4
    assert jelly.dates["A/One.flac"] == pytest.approx(time.time() - 2 * DAY, abs=60)
    assert "info\t1 last-played dates updated in Jellyfin" in actions
    assert not any("play counts updated" in action for action in actions)
    assert (syncer.jellyfin_updated, syncer.jellyfin_dates, syncer.changes) == (0, 1, [])
    syncer.sync(parse_request(request_ago("P1", 4, 2 * DAY)))
    assert jelly.saves == 1  # the second sync finds the dates in step


def test_a_date_only_a_little_newer_gets_no_save_of_its_own(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 4}, {"A/One.flac": time.time() - 2 * DAY})
    run(db, jelly, request_ago("P1", 4, 2 * DAY - 3600))  # an hour off: daylight saving time
    assert jelly.saves == 0


def test_no_date_is_sent_when_the_mac_has_none(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 2}, {"A/One.flac": time.time() - DAY})
    run(db, jelly, request(("P1", 2, f"{ROOT}/A/One.m4a")))  # an older script: no "ago"
    run(db, jelly, request(("P1", 3, f"{ROOT}/A/One.m4a")))
    assert jelly.counts["A/One.flac"] == 3
    assert jelly.dates["A/One.flac"] == pytest.approx(time.time() - DAY, abs=60)


def test_a_failed_date_save_is_tried_again(db):
    mirror(db, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 4}, {"A/One.flac": time.time() - 90 * DAY})
    jelly.fail = True
    actions = run(db, jelly, request_ago("P1", 4, DAY))
    assert not any("could not be saved" in action for action in actions)
    jelly.fail = False
    run(db, jelly, request_ago("P1", 4, DAY))
    assert jelly.dates["A/One.flac"] == pytest.approx(time.time() - DAY, abs=60)


# ListenBrainz ------------------------------------------------------------------------------


class FakeListenBrainz:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fail = False

    def submit(self, listens: list[dict]) -> None:
        if self.fail:
            raise ListenBrainzError("down")
        self.sent += listens


def tagged(db: Database, tmp_path: Path, name: str, identity: str, **tags: str) -> Settings:
    """A mirrored song whose source file has real tags; settings pointing at it."""
    mirror(db, name, identity)
    make_flac(
        tmp_path / "src" / "A" / f"{name}.flac",
        seconds=2.0,
        picture=False,
        tags={"TITLE": name, "ARTIST": "Flume", "ALBUM": "Skin", **tags},
    )
    return Settings(source=tmp_path / "src", target=tmp_path / "out")


def lb_run(db, settings, jellyfin, lb, text: str) -> MacSync:
    syncer = MacSync(settings, db, jellyfin, lb)
    syncer.actions = syncer.sync(parse_request(text))
    return syncer


def dated(*tracks: tuple[str, int, str, str]) -> str:
    """A request from a newer script: pid, plays, seconds ago, path."""
    lines = ["mac\tMacBook", f"root\t{ROOT}/"]
    lines += [f"track\t{pid}\t{plays}\t{ago}\t{path}" for pid, plays, ago, path in tracks]
    return "\n".join(lines)


RECORDING = "8f3b1c2d-1111-4222-8333-944455556666"


def test_new_ipod_plays_go_to_listenbrainz_with_their_tags(db, tmp_path):
    settings = tagged(db, tmp_path, "Say It", "i1", MUSICBRAINZ_TRACKID=RECORDING)
    jelly, lb = FakeJellyfin({"A/Say It.flac": 2}), FakeListenBrainz()
    lb_run(db, settings, jelly, lb, dated(("P1", 2, "", f"{ROOT}/A/Say It.m4a")))
    assert lb.sent == []  # the first pairing sends no history
    db.save_mac_sync("MacBook", db.mac_memory("MacBook"), time.time() - 3600)  # an hour ago
    syncer = lb_run(db, settings, jelly, lb, dated(("P1", 5, "600", f"{ROOT}/A/Say It.m4a")))
    assert len(lb.sent) == 3
    assert syncer.listenbrainz_sent == 3
    metadata = lb.sent[0]["track_metadata"]
    assert metadata["artist_name"] == "Flume"
    assert metadata["track_name"] == "Say It"
    assert metadata["release_name"] == "Skin"
    assert metadata["additional_info"]["recording_mbid"] == RECORDING
    assert metadata["additional_info"]["media_player"] == "iPod"
    times = [listen["listened_at"] for listen in lb.sent]
    assert abs(times[0] - (time.time() - 600)) < 5  # the newest has its real time
    assert times == sorted(times, reverse=True) and len(set(times)) == 3
    assert jelly.counts["A/Say It.flac"] == 5
    assert "info\t3 plays sent to ListenBrainz" in syncer.actions


def test_jellyfin_plays_are_not_sent_and_nothing_is_sent_twice(db, tmp_path):
    settings = tagged(db, tmp_path, "One", "i1")
    jelly, lb = FakeJellyfin({"A/One.flac": 1}), FakeListenBrainz()
    lb_run(db, settings, jelly, lb, dated(("P1", 1, "", f"{ROOT}/A/One.m4a")))
    jelly.counts["A/One.flac"] = 4  # 3 plays in Jellyfin: its plugin sends those
    lb_run(db, settings, jelly, lb, dated(("P1", 1, "", f"{ROOT}/A/One.m4a")))
    assert lb.sent == []
    lb_run(db, settings, jelly, lb, dated(("P1", 4, "", f"{ROOT}/A/One.m4a")))  # Music synced
    assert lb.sent == []


def test_plays_wait_while_listenbrainz_is_down(db, tmp_path):
    settings = tagged(db, tmp_path, "One", "i1")
    jelly, lb = FakeJellyfin({"A/One.flac": 0}), FakeListenBrainz()
    lb_run(db, settings, jelly, lb, dated(("P1", 0, "", f"{ROOT}/A/One.m4a")))
    lb.fail = True
    syncer = lb_run(db, settings, jelly, lb, dated(("P1", 2, "60", f"{ROOT}/A/One.m4a")))
    assert syncer.listenbrainz_waiting == 2
    assert any("not sent to ListenBrainz yet" in a for a in syncer.actions)
    lb.fail = False
    syncer = lb_run(db, settings, jelly, lb, dated(("P1", 2, "60", f"{ROOT}/A/One.m4a")))
    assert len(lb.sent) == 2 and syncer.listenbrainz_sent == 2
    lb_run(db, settings, jelly, lb, dated(("P1", 2, "60", f"{ROOT}/A/One.m4a")))
    assert len(lb.sent) == 2


def test_plays_wait_for_jellyfin_when_it_is_down(db, tmp_path):
    settings = tagged(db, tmp_path, "One", "i1")
    jelly, lb = FakeJellyfin({"A/One.flac": 0}), FakeListenBrainz()
    lb_run(db, settings, jelly, lb, dated(("P1", 0, "", f"{ROOT}/A/One.m4a")))
    lb_run(db, settings, FakeJellyfin({}), lb, dated(("P1", 1, "", f"{ROOT}/A/One.m4a")))
    assert lb.sent == []  # Jellyfin didn't answer: the play stays to be counted
    lb_run(db, settings, jelly, lb, dated(("P1", 1, "", f"{ROOT}/A/One.m4a")))
    assert len(lb.sent) == 1


def test_without_a_token_nothing_is_queued(db, tmp_path):
    settings = tagged(db, tmp_path, "One", "i1")
    jelly = FakeJellyfin({"A/One.flac": 0})
    lb_run(db, settings, jelly, None, dated(("P1", 0, "", f"{ROOT}/A/One.m4a")))
    lb_run(db, settings, jelly, None, dated(("P1", 3, "", f"{ROOT}/A/One.m4a")))
    assert db.pending_listens() == []


def test_old_and_new_request_lines_both_parse():
    now = time.time()
    old = parse_request("mac\tM\nroot\t/r\ntrack\tP1\t3\t/r/A/x.m4a\ntrack\tP2\t1\t")
    assert [(t.pid, t.plays, t.path, t.played) for t in old.tracks] == [
        ("P1", 3, "/r/A/x.m4a", 0.0),
        ("P2", 1, "", 0.0),
    ]
    new = parse_request(
        "mac\tM\nroot\t/r\ntrack\tP1\t3\t120\t/r/A/x.m4a\ntrack\tP2\t0\t\t\n"
        "track\tP3\t1\t5,4E+8\t/r/A/y.m4a"
    )
    assert [(t.pid, t.path) for t in new.tracks] == [
        ("P1", "/r/A/x.m4a"),
        ("P2", ""),
        ("P3", "/r/A/y.m4a"),
    ]
    assert abs(new.tracks[0].played - (now - 120)) < 5
    assert new.tracks[1].played == 0.0
    assert abs(new.tracks[2].played - (now - 5.4e8)) < 5


# Songs that share or trade files -------------------------------------------------------------


def path(name: str) -> str:
    return f"{ROOT}/A/{name}.m4a"


def identity(db: Database, name: str, value: str) -> None:
    track = db.get(f"A/{name}.flac")
    track.identity = value
    db.save(track)


def test_the_albums_entry_stays_when_a_single_with_the_same_audio_goes(db):
    mirror(db, "Single", "same")
    mirror(db, "Album", "same")
    jelly = FakeJellyfin({"A/Single.flac": 20, "A/Album.flac": 3})
    text = request(("P1", 20, path("Single")), ("P2", 3, path("Album")))
    assert run(db, jelly, text) == []
    db.delete("A/Single.flac")
    del jelly.counts["A/Single.flac"]
    assert run(db, jelly, text) == ["remove\tP1"]
    assert jelly.counts == {"A/Album.flac": 3}
    assert run(db, jelly, request(("P2", 3, path("Album")))) == []


@pytest.mark.parametrize("jellyfin_follows", [True, False])
def test_plays_follow_the_audio_when_files_trade_names(db, jellyfin_follows):
    mirror(db, "01", "X")
    mirror(db, "02", "Y")
    jelly = FakeJellyfin({"A/01.flac": 50, "A/02.flac": 1})
    run(db, jelly, request(("P1", 50, path("01")), ("P2", 1, path("02"))))
    identity(db, "01", "Y")
    identity(db, "02", "X")
    if jellyfin_follows:
        jelly.counts = {"A/01.flac": 1, "A/02.flac": 50}
    # two more plays of X, on the iPod, from before it had the new names
    actions = run(db, jelly, request(("P1", 52, path("01")), ("P2", 1, path("02"))))
    assert "plays\tP1\t1" in actions and "plays\tP2\t52" in actions
    assert jelly.counts == {"A/01.flac": 1, "A/02.flac": 52}
    actions = run(db, jelly, request(("P1", 1, path("01")), ("P2", 52, path("02"))))
    assert not [a for a in actions if a.startswith("plays")]
    assert jelly.counts == {"A/01.flac": 1, "A/02.flac": 52}


def test_traded_names_wait_for_jellyfin_when_it_is_down(db):
    mirror(db, "01", "X")
    mirror(db, "02", "Y")
    jelly = FakeJellyfin({"A/01.flac": 50, "A/02.flac": 1})
    text = request(("P1", 50, path("01")), ("P2", 1, path("02")))
    run(db, jelly, text)
    identity(db, "01", "Y")
    identity(db, "02", "X")
    actions = run(db, FakeJellyfin({}), text)
    assert not [a for a in actions if a.startswith("plays")]
    run(db, jelly, text)
    assert jelly.counts == {"A/01.flac": 1, "A/02.flac": 50}


def test_renumbered_songs_keep_their_plays_without_jellyfin(db):
    """A new track 01 pushes the others down: 01 -> 02, 02 -> 03 (which has no entry yet)."""
    mirror(db, "01", "X")
    mirror(db, "02", "Y")
    run(db, None, request(("P1", 5, path("01")), ("P2", 9, path("02"))))
    identity(db, "01", "new")
    identity(db, "02", "X")
    mirror(db, "03", "Y")
    actions = run(db, None, request(("P1", 5, path("01")), ("P2", 9, path("02"))))
    assert [a for a in actions if not a.startswith("refresh")] == [
        "plays\tP1\t0",
        "plays\tP2\t5",
        f"add\t{path('03')}",
    ]
    text = request(("P1", 0, path("01")), ("P2", 5, path("02")), ("P3", 0, path("03")))
    actions = run(db, None, text)
    assert [a for a in actions if a.startswith("plays")] == ["plays\tP3\t9"]
    text = request(("P1", 0, path("01")), ("P2", 5, path("02")), ("P3", 9, path("03")))
    assert not [a for a in run(db, None, text) if a.startswith("plays")]
    assert set(db.mac_memory("MacBook")) == {"P1", "P2", "P3"}


def test_a_better_rip_keeps_the_plays(db):
    mirror(db, "01", "X")
    jelly = FakeJellyfin({"A/01.flac": 7})
    text = request(("P1", 7, path("01")))
    run(db, jelly, text)
    identity(db, "01", "better")
    jelly.counts["A/01.flac"] = 0
    run(db, jelly, text)
    assert jelly.counts["A/01.flac"] == 7


def test_a_path_that_differs_only_in_case_is_the_same_song(db):
    mirror(db, "The Song", "X")
    assert run(db, None, request(("P1", 0, path("the song")))) == []


# Changes Music did not carry out --------------------------------------------------------------


def test_a_change_the_script_reports_as_failed_is_done_again(db):
    mirror(db, "One", "i1")
    mirror(db, "Two", "i2")
    text = request(("P1", 0, path("One")), ("P2", 0, path("Two")))
    run(db, None, text)
    assert run(
        db, None, text + "\nfailed\trefresh\tP1\nfailed\treadd\tP2\nfailed\trefresh\tP9"
    ) == [
        "refresh\tP1",
        f"readd\tP2\t{path('Two')}\t0",
    ]
    assert run(db, None, text) == []


@pytest.mark.parametrize("whole_script", [True, False])
@pytest.mark.parametrize("kind", ["refresh", "readd"])
def test_the_app_does_failed_changes_again(db, monkeypatch, kind, whole_script):
    import dataclasses

    from flalac import itunes

    mirror(db, "One", "i1")
    music = FakeMusic()
    music.tracks["P1"] = (path("One"), 0)
    monkeypatch.setattr(itunes, "_run", music.run)
    settings = dataclasses.replace(Settings(), target=Path(ROOT))

    def sync():
        music.applied.clear()
        return itunes.sync_library(settings, db, "MacBook", app="Music")

    sync()
    track = db.get("A/One.flac")
    track.changed = time.time()
    track.art_changed = track.changed if kind == "readd" else 0.0
    db.save(track)
    if whole_script:
        music.broken = True
        with pytest.raises(itunes.LibraryError):
            sync()
        music.broken = False
    else:
        music.refuses = {kind}
        assert sync().failed == 1
        music.refuses = set()
    assert sync().failed == 0 and music.applied == [kind]
    sync()
    assert music.applied == []


def test_a_refused_play_does_not_hold_up_the_others(db):
    listens = [{"listened_at": n, "track_metadata": {"track_name": str(n)}} for n in range(5)]
    db.save_mac_sync("MacBook", {}, 1.0, listens)
    lb = FakeListenBrainz()
    take = lb.submit

    def submit(batch):
        if any(listen["listened_at"] == 3 for listen in batch):
            error = ListenBrainzError("HTTP Error 400")
            error.refused = True
            raise error
        take(batch)

    lb.submit = submit
    syncer = MacSync(Settings(), db, None, lb)
    actions = syncer.sync(parse_request(request()))
    assert [listen["listened_at"] for listen in lb.sent] == [0, 1, 2, 4]
    assert (syncer.listenbrainz_sent, syncer.listenbrainz_waiting) == (4, 0)
    assert "info\t1 plays refused by ListenBrainz and dropped; see the log" in actions
    assert db.pending_listens() == []
