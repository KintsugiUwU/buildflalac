"""Keeps each Mac's Music / iTunes library in step with the mirror, and its play counts in step
with Jellyfin.

The Mac runs a small AppleScript (static/flalac-mac.applescript) that sends one line per file
track and applies the answer, so every decision is made and tested here.

Request (UTF-8 text, tab-separated):
    mac   <name>
    root  <the mirror folder as this Mac sees it>
    track <persistent ID> <play count> <POSIX path, empty when the file is missing>
or, from newer scripts, with how long ago the song was last played (seconds, empty if never):
    track <persistent ID> <play count> <seconds ago> <POSIX path>
and, for changes of the last answer that Music refused:
    failed <refresh|readd> <persistent ID>
Answer, one action per line:
    add <path> | remove <id> | move <id> <path> | refresh <id> | plays <id> <count>
    | readd <id> <path> <count> | info <text>

`readd` is for a song whose cover changed: Music would go on showing (and syncing to iPods) the
cover it cached, so the entry is deleted and the file added again with the given play count. Its
play counts are paired again on the next sync, when the new entry is known.

Play counts follow the iOpenPod Jellyfin rule: a memory per Mac and track keeps the agreed
total and the count last seen on each side; the new total is the agreed one plus new plays on
either side. The first time a track is paired the larger count wins, and decreases are never
passed on. Tracks Jellyfin does not know are remembered too (unpaired), so a renamed song is
still followed. The memory is saved before Jellyfin is updated; a failed update is remembered with
Jellyfin's old count, so it is retried. A play can be missed after an interruption, never
counted twice. The memory belongs to the audio: when files trade names, each song's plays go with
it to the entry that now plays it, and a song with no entry yet keeps its memory until it has one.

Jellyfin also gets the song's last-played date from the Mac when it is newer than its own, with
a new count or, to set right the dates older syncs left behind, on its own when it is more than
DATE_SLACK newer. Jellyfin's own later date is never moved back.

Plays new on the Mac side (made on an iPod, which syncs through this library) also go to
ListenBrainz when a token is set: queued in the same transaction as the memory, then sent;
what could not be sent is sent on a later sync. Jellyfin's own plays are left to Jellyfin's
ListenBrainz plugin.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings
from .db import UNPAIRED, Database, MacMemory, Track
from .jellyfin import Jellyfin, JellyfinError
from .listenbrainz import BATCH, ListenBrainz, ListenBrainzError, describe, play_times
from .sync import song_name

# The Mac says how long ago a song was played: read a few seconds late, and an hour off across a
# daylight saving change. A date only this much newer than Jellyfin's gets no save of its own.
DATE_SLACK = 2 * 3600.0
# How the note about last-played dates saved on their own ends
DATES_DONE = " last-played dates updated in Jellyfin"


@dataclass(frozen=True, slots=True)
class MacTrack:
    pid: str
    plays: int
    path: str
    played: float = 0.0  # when last played (Unix time), 0 when never or not known


@dataclass(frozen=True, slots=True)
class Request:
    mac: str
    root: str
    tracks: list[MacTrack]
    # Refreshes and re-adds of the last sync that Music did not carry out: persistent ID to
    # "refresh" or "readd"
    failed: dict[str, str] = field(default_factory=dict)


# How the notes about ListenBrainz read (the Mac app adds up the rounds of a sync)
SENT = " plays sent to ListenBrainz"
WAITING = " plays not sent to ListenBrainz yet; sent on the next sync"
REFUSED = " plays refused by ListenBrainz and dropped; see the log"
# Memory of a song that has no entry in the library right now, kept under this plus its identity
HOMELESS = "audio:"


class RequestError(ValueError):
    pass


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


AGO = re.compile(r"[0-9.,Ee+-]*")


def seconds_ago(text: str, now: float) -> float:
    """ "how long ago" as AppleScript wrote it (it may write 1.2E+9, or a decimal comma)."""
    try:
        ago = float(text.replace(",", "."))
    except ValueError:
        return 0.0
    return now - ago if ago >= 0 else 0.0


def parse_request(text: str) -> Request:
    mac, root, tracks = "", "", []
    failed: dict[str, str] = {}
    now = time.time()
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        parts = line.split("\t")
        if parts[0] == "mac" and len(parts) > 1:
            mac = parts[1].strip()
        elif parts[0] == "root" and len(parts) > 1:
            root = nfc(parts[1].strip()).rstrip("/")
        elif parts[0] == "failed" and len(parts) > 2 and parts[1] in ("refresh", "readd"):
            failed[parts[2].strip()] = parts[1]
        elif parts[0] == "track" and len(parts) >= 4:
            try:
                plays = int(parts[2] or 0)
            except ValueError:
                plays = 0
            played = 0.0
            # Newer scripts put "seconds ago" before the path, which starts with "/" or is empty
            if len(parts) >= 5 and not parts[3].startswith("/") and AGO.fullmatch(parts[3]):
                played = seconds_ago(parts[3], now) if parts[3] else 0.0
                parts = parts[:3] + parts[4:]
            tracks.append(MacTrack(parts[1], plays, nfc("\t".join(parts[3:])), played))
    if not mac or not root:
        raise RequestError("the request needs a 'mac' and a 'root' line")
    return Request(mac, root, tracks, failed)


def unapplied_key(mac: str) -> str:
    return f"mac_unapplied:{mac}"


def unapplied(db: Database, mac: str) -> dict[str, str]:
    """The refreshes and re-adds of the last answer, until `set_unapplied` says how they went.
    Only the Mac app does; the Mac script reports failures in its next request instead."""
    return json.loads(db.meta(unapplied_key(mac)) or "{}")


def set_unapplied(db: Database, mac: str, actions: dict[str, str]) -> None:
    db.set_meta(unapplied_key(mac), json.dumps(actions))


class MacSync:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        jellyfin: Jellyfin | None,
        listenbrainz: ListenBrainz | None = None,
    ) -> None:
        self.s = settings
        self.db = db
        self.jellyfin = jellyfin
        self.listenbrainz = listenbrainz
        # What the last sync changed, song by song, for the summary and the log:
        # {"kind": added|removed|moved|refreshed|readded|plays, "song", and for plays
        # "music" and "jellyfin" (the counts before; "jellyfin" absent without Jellyfin) and
        # "plays" (the count both sides have now)}
        self.changes: list[dict] = []
        self.jellyfin_updated = 0
        self.jellyfin_dates = 0  # last-played dates saved with no new count
        self.listenbrainz_sent = 0
        self.listenbrainz_waiting = 0  # plays that could not be sent yet

    def sync(self, request: Request) -> list[str]:
        root = request.root
        mirrored: dict[str, Track] = {}
        by_identity: dict[str, list[Track]] = {}  # one recording can be on a single and an album
        for track in self.db.tracks().values():
            # Every song that has a copy, also one whose last retag or re-encode failed: its
            # copy is still there and playable. Leaving it out would remove it from the
            # library, and adding it back later loses its playlists, rating and date added.
            if track.target_rel:
                mirrored[nfc(track.target_rel)] = track
                by_identity.setdefault(track.identity, []).append(track)
        # A drive that ignores case may still spell a path the old way after a rename
        by_folded: dict[str, list[str]] = {}
        for rel in mirrored:
            by_folded.setdefault(rel.casefold(), []).append(rel)

        def located(path: str) -> str:
            """The mirrored path a Mac path stands for; as given when there is none."""
            rel = path[len(root) + 1 :]
            alike = by_folded.get(rel.casefold(), [])
            return alike[0] if rel not in mirrored and len(alike) == 1 else rel

        memory = self.db.mac_memory(request.mac)
        last_sync = self.db.mac_last_sync(request.mac)
        now = time.time()
        entries = {t.pid: t for t in request.tracks}
        playing = {  # the mirrored path each entry points at
            t.pid: rel
            for t in request.tracks
            if t.path.startswith(root + "/") and (rel := located(t.path)) in mirrored
        }
        present = set(playing.values())
        # Memory whose entry no longer plays that audio, by identity: files traded names, or the
        # song had no entry last time
        displaced = {
            m.identity: (pid, m)
            for pid, m in memory.items()
            if m.identity in by_identity
            and (pid.startswith(HOMELESS) or pid in entries)
            and (pid not in playing or mirrored[playing[pid]].identity != m.identity)
        }
        claimed: set[str] = set()
        jelly, info = {}, []
        if self.jellyfin is not None:
            try:
                jelly = self.jellyfin.play_counts()
            except JellyfinError as error:
                info.append(f"Jellyfin unreachable, play counts not synced: {error}")
                jelly = {}

        actions: list[str] = []
        changes: list[dict] = []
        plays_changes: dict[str, dict] = {}  # by persistent ID, to mark failed Jellyfin saves
        seen: set[str] = set()
        new_memory: dict[str, MacMemory] = {}
        # pid, item id, old count, new count, the Mac's last-played date (0: leave Jellyfin's)
        jelly_updates: list[tuple[str, str, int, int, float]] = []
        heard: list[tuple[Track, int, float]] = []  # new plays on the Mac side, for ListenBrainz
        for mac_track in request.tracks:
            inside = mac_track.path.startswith(root + "/")
            if mac_track.path and not inside:
                continue  # not a mirrored song; leave the rest of the library alone
            rel = located(mac_track.path) if inside else ""
            track = mirrored.get(rel)
            remembered = memory.get(mac_track.pid)
            moved_here = False
            if track is None:
                # Only to a copy no other entry has: on a single and an album, the album's own
                # entry stays (with its playlists and rating) when the single goes
                copies = by_identity.get(remembered.identity, []) if remembered else []
                free = [t for t in copies if nfc(t.target_rel or "") not in seen | present]
                moved = free[0] if free else None
                if moved is not None:
                    track, rel = moved, nfc(moved.target_rel or "")
                    moved_here = True
                elif inside or remembered:
                    actions.append(f"remove\t{mac_track.pid}")
                    changes.append(
                        {"kind": "removed", "song": song_name(rel) if rel else "a missing file"}
                    )
                    continue
                else:
                    continue  # a missing file flalac never knew about
            if rel in seen:
                actions.append(f"remove\t{mac_track.pid}")  # a duplicate entry
                changes.append({"kind": "removed", "song": song_name(track.rel) + " (duplicate)"})
                continue
            seen.add(rel)
            song = song_name(track.rel)
            again = request.failed.get(mac_track.pid)
            readd = again == "readd" or (bool(last_sync) and track.art_changed > last_sync)
            if readd:
                changes.append({"kind": "readded", "song": song})
            if moved_here and not readd:
                actions.append(f"move\t{mac_track.pid}\t{root}/{rel}")
                changes.append({"kind": "moved", "song": song})
            # `changed` is when the copy's tags or audio last changed; older rows only have
            # `updated`, which also moves when nothing in the file did
            changed = bool(last_sync) and (track.changed or track.updated) > last_sync
            if not readd and (changed or again):
                actions.append(f"refresh\t{mac_track.pid}")
                changes.append({"kind": "refreshed", "song": song})
            item = jelly.get(nfc(track.rel))
            music = mac_track.plays  # what the entry shows
            counted, played_at = music, mac_track.played  # what is known of this song's own plays
            here = remembered  # what this entry was, when it now plays other audio
            swapped = False
            if remembered is None or remembered.identity != track.identity:
                remembered = None
                if track.identity in displaced:
                    source, theirs = displaced[track.identity]
                    if item is None and theirs.last_jelly != UNPAIRED:
                        # Jellyfin may just be down: settle it when it answers
                        if here is not None:
                            new_memory[mac_track.pid] = here
                        if readd:
                            actions.append(f"readd\t{mac_track.pid}\t{root}/{rel}\t{music}")
                        continue
                    swapped, remembered = True, theirs
                    claimed.add(track.identity)
                    entry = entries.get(source)
                    counted = entry.plays if entry else theirs.last_music
                    played_at = entry.played if entry else 0.0
                elif here is not None and here.identity in displaced:
                    # The entry's plays are another song's, which is elsewhere now. (Audio that
                    # is gone was replaced, by a better rip say: then the plays stay.)
                    swapped, counted, played_at = True, 0, 0.0
            new_here = max(0, counted - remembered.last_music) if remembered else 0
            if item is None:
                if swapped:
                    counted = remembered.agreed + new_here if remembered else 0
                    if not readd and music != counted:
                        actions.append(f"plays\t{mac_track.pid}\t{counted}")
                        change = {"kind": "plays", "song": song, "music": music, "plays": counted}
                        changes.append(change)
                if readd:
                    actions.append(f"readd\t{mac_track.pid}\t{root}/{rel}\t{counted}")
                elif remembered and remembered.last_jelly != UNPAIRED:
                    new_memory[mac_track.pid] = remembered  # paired; Jellyfin may just be down
                    new_here = 0  # still counted from the remembered count next time
                else:
                    new_memory[mac_track.pid] = MacMemory(
                        track.identity, counted, counted, UNPAIRED
                    )
                if new_here:
                    heard.append((track, new_here, played_at))
                continue
            if new_here:
                heard.append((track, new_here, played_at))
            if remembered is None or remembered.last_jelly == UNPAIRED:
                agreed = max(remembered.agreed + new_here if swapped and remembered else 0, counted)
                agreed = max(agreed, item.plays)
            else:
                new_there = max(0, item.plays - remembered.last_jelly)
                if swapped and here is not None and item.plays == here.last_jelly:
                    new_there = 0  # Jellyfin kept the count with the file name: not this song's
                agreed = remembered.agreed + new_here + new_there
            if readd:
                # The new entry starts at the agreed count; it is paired on the next sync
                actions.append(f"readd\t{mac_track.pid}\t{root}/{rel}\t{agreed}")
            elif music != agreed:
                actions.append(f"plays\t{mac_track.pid}\t{agreed}")
            played = played_at if played_at > item.last_played else 0.0
            if item.plays != agreed or played > item.last_played + DATE_SLACK:
                jelly_updates.append((mac_track.pid, item.id, item.plays, agreed, played))
            if music != agreed or item.plays != agreed:
                change = {"kind": "plays", "song": song, "music": music, "jellyfin": item.plays}
                change["plays"] = agreed
                changes.append(change)
                plays_changes[mac_track.pid] = change
            if not readd:
                new_memory[mac_track.pid] = MacMemory(track.identity, agreed, agreed, agreed)

        for rel in sorted(set(mirrored) - seen):
            actions.append(f"add\t{root}/{rel}")
            changes.append({"kind": "added", "song": song_name(mirrored[rel].rel)})

        # Songs whose old entry now plays something else and that have none of their own yet (added
        # just now): their plays wait for the new entry
        kept_identities = {m.identity for m in new_memory.values()}
        for identity, (source, theirs) in displaced.items():
            if identity in claimed or identity in kept_identities:
                continue
            entry = entries.get(source)
            new_here = max(0, entry.plays - theirs.last_music) if entry else 0
            total = theirs.agreed + new_here
            new_memory[HOMELESS + identity] = MacMemory(identity, total, total, theirs.last_jelly)
            if new_here and entry:
                heard.append((by_identity[identity][0], new_here, entry.played))

        # Before the new sync time is saved: if the Mac is stopped halfway, they are done again
        redo = [a.split("\t") for a in actions if a.startswith(("refresh\t", "readd\t"))]
        set_unapplied(self.db, request.mac, {parts[1]: parts[0] for parts in redo})
        listens = self._listens(heard, last_sync, now) if self.listenbrainz else []
        self.db.save_mac_sync(request.mac, new_memory, now, listens)
        failed = dates_failed = 0
        for pid, item_id, old, new, played in jelly_updates:
            try:
                assert self.jellyfin is not None
                self.jellyfin.set_play_count(item_id, new, played)
            except JellyfinError:
                if old == new:
                    dates_failed += 1  # tried again next time: the date is still newer
                    continue
                failed += 1
                if pid in plays_changes:
                    plays_changes[pid]["jellyfin_failed"] = True
                kept = new_memory.get(pid)
                if kept is not None:  # a re-added song is paired afresh next time anyway
                    new_memory[pid] = MacMemory(kept.identity, kept.agreed, kept.last_music, old)
        if failed:
            self.db.save_mac_sync(request.mac, new_memory, time.time())
            info.append(f"{failed} Jellyfin play counts could not be saved; retried next time")
        dates = sum(1 for update in jelly_updates if update[2] == update[3])
        counts = len(jelly_updates) - dates
        if counts:
            info.append(f"{counts - failed} play counts updated in Jellyfin")
        if dates - dates_failed:
            info.append(f"{dates - dates_failed}{DATES_DONE}")
        info += self._send_listens()
        self.changes = changes
        self.jellyfin_updated = counts - failed
        self.jellyfin_dates = dates - dates_failed
        self.db.event(
            "mac-sync",
            None,
            f"{request.mac}: {len(request.tracks)} tracks, {len(actions)} changes, "
            f"{counts - failed} Jellyfin updates, {dates - dates_failed} last-played dates, "
            f"{self.listenbrainz_sent} plays sent to ListenBrainz",
        )
        return actions + [f"info\t{text}" for text in info]

    def _listens(self, heard: list[tuple[Track, int, float]], since: float, now: float) -> list:
        """The new Mac-side plays as ListenBrainz listens, read from the songs' tags."""
        listens = []
        for track, count, played in heard:
            path = self.s.source / track.rel
            if not path.exists() and track.target_rel:
                path = Path(self.s.target) / track.target_rel
            found = describe(path)
            if found is None:
                self.db.event("listenbrainz", track.rel, "no artist or title: plays not sent")
                continue
            metadata, seconds = found
            for when in play_times(count, played, since, now, seconds):
                listens.append({"listened_at": when, "track_metadata": metadata})
        return listens

    def _send_listens(self) -> list[str]:
        """Sends every queued play, in batches; a batch that fails waits for the next sync. A play
        ListenBrainz refuses for good is dropped, so it can't hold up the ones behind it."""
        self.listenbrainz_sent = self.listenbrainz_waiting = 0
        if self.listenbrainz is None:
            return []
        pending = self.db.pending_listens()
        problem = ""
        refused = 0
        batches = [pending[i : i + BATCH] for i in range(0, len(pending), BATCH)]
        while batches:
            batch = batches.pop(0)
            try:
                self.listenbrainz.submit([listen for _, listen in batch])
            except ListenBrainzError as error:
                if not error.refused:
                    problem = str(error)
                    self.listenbrainz_waiting = len(batch) + sum(map(len, batches))
                    break
                if len(batch) > 1:  # one bad play refuses the whole batch: halve it to find it
                    half = len(batch) // 2
                    batches[:0] = [batch[:half], batch[half:]]
                    continue
                refused += 1
                names = batch[0][1].get("track_metadata", {})
                song = f"{names.get('artist_name', '')} - {names.get('track_name', '')}"
                self.db.event("listenbrainz", None, f"play refused, dropped: {song} ({error})")
                self.db.listens_sent([batch[0][0]])
                continue
            self.db.listens_sent([i for i, _ in batch])
            self.listenbrainz_sent += len(batch)
        notes = []
        if self.listenbrainz_sent:
            notes.append(f"{self.listenbrainz_sent}{SENT}")
        if refused:
            notes.append(f"{refused}{REFUSED}")
        if self.listenbrainz_waiting:
            notes.append(f"{self.listenbrainz_waiting}{WAITING} ({problem})")
        return notes
