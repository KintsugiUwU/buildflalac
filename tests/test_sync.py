"""End-to-end behaviour on real files: encode, retag, move, delete, guards, lyrics."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from conftest import FakeLrclib, default_tags, make_flac, tiny_png
from mutagen.flac import FLAC
from mutagen.mp4 import MP4

from flalac.media import pcm_md5

ALBUM = "Pola & Bryson/Test Album"


def song(source: Path, name: str = "01 First", track: int = 1, **kwargs) -> Path:
    return make_flac(source / ALBUM / f"{name}.flac", tags=default_tags(name[3:], track), **kwargs)


def events(engine, kind: str) -> list[str]:
    return [row["rel"] for row in engine.db.events(1000) if row["kind"] == kind]


def test_first_pass_mirrors_bit_identical_with_tags_cover_and_lyrics(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    flac.with_suffix(".lrc").write_text("[00:00.50]Hello there\n[00:01.00]General\n")
    engine = make_engine(lyrics="sidecar")
    engine.run_pass()

    out = target / ALBUM / "01 First.m4a"
    mp4 = MP4(out)
    assert mp4.info.codec == "alac"
    assert pcm_md5(flac, 16) == pcm_md5(out, 16)
    assert mp4["\xa9nam"] == ["First"]
    assert mp4["\xa9ART"] == ["Pola & Bryson × Emily Makis"]
    assert mp4["aART"] == ["Pola & Bryson"]
    assert mp4["trkn"] == [(1, 10)] and mp4["disk"] == [(1, 1)]
    assert mp4["\xa9day"] == ["2024-05-17"]
    artists = [bytes(v).decode() for v in mp4["----:com.apple.iTunes:ARTISTS"]]
    assert artists == ["Pola & Bryson", "Emily Makis"]
    assert bytes(mp4["----:com.apple.iTunes:MusicBrainz Track Id"][0]).decode().endswith("01")
    assert not any("ACOUSTID" in key.upper() for key in mp4)
    assert bytes(mp4["covr"][0]) == tiny_png()
    assert mp4["\xa9lyr"] == ["Hello there\nGeneral"]
    assert out.with_suffix(".txt").read_text() == "Hello there\nGeneral\n"
    assert engine.db.get(f"{ALBUM}/01 First.flac").status == "synced"


def test_second_pass_changes_nothing(workspace, make_engine):
    song(workspace[0])
    engine = make_engine()
    engine.run_pass()
    assert engine.run_pass().empty


def test_tag_edit_retags_without_reencoding(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    engine = make_engine()
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    audio_before = pcm_md5(out, 16)
    tags = FLAC(flac)
    tags["TITLE"] = "First (Remastered)"
    tags.save()
    plan = engine.run_pass()
    assert len(plan.retag) == 1 and not plan.encode
    assert MP4(out)["\xa9nam"] == ["First (Remastered)"]
    assert pcm_md5(out, 16) == audio_before
    assert events(engine, "encoded") == [f"{ALBUM}/01 First.flac"]


def test_rename_moves_target_and_txt(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    flac.with_suffix(".lrc").write_text("[00:00.50]Words\n")
    engine = make_engine(lyrics="sidecar")
    engine.run_pass()
    new_dir = source / "Pola & Bryson" / "Renamed Album"
    new_dir.mkdir()
    os.rename(flac, new_dir / "01 First.flac")
    os.rename(flac.with_suffix(".lrc"), new_dir / "01 First.lrc")
    plan = engine.run_pass()
    assert len(plan.moves) == 1 and not plan.encode and not plan.deletes
    moved = target / "Pola & Bryson" / "Renamed Album" / "01 First.m4a"
    assert moved.is_file() and moved.with_suffix(".txt").read_text() == "Words\n"
    assert not (target / ALBUM).exists()  # emptied folder pruned


def test_delete_removes_target_and_empty_folders(workspace, make_engine):
    source, target, _ = workspace
    flacs = [song(source, f"0{i} Song", i) for i in range(1, 4)]
    engine = make_engine(delete_guard_percent=50)
    engine.run_pass()
    flacs[0].unlink()
    plan = engine.run_pass()
    assert plan.deletes == [f"{ALBUM}/01 Song.flac"]
    assert not (target / ALBUM / "01 Song.m4a").exists()
    assert (target / ALBUM / "02 Song.m4a").exists()


def test_mass_delete_is_held_until_confirmed(workspace, make_engine):
    source, target, _ = workspace
    flacs = [song(source, f"0{i} Song", i) for i in range(1, 6)]
    engine = make_engine()
    engine.run_pass()
    for flac in flacs[:4]:
        flac.unlink()
    plan = engine.run_pass()
    assert plan.held_deletes and not plan.deletes
    assert len(list((target / ALBUM).glob("*.m4a"))) == 5
    engine.confirm_deletes()
    plan = engine.run_pass()
    assert len(plan.deletes) == 4
    assert len(list((target / ALBUM).glob("*.m4a"))) == 1


def test_missing_source_pauses_and_deletes_nothing(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    engine = make_engine()
    engine.run_pass()
    for path in sorted(source.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    assert engine.run_pass() is None
    assert engine.status["phase"] == "paused"
    assert (target / ALBUM / "01 First.m4a").exists()


def test_unreadable_folder_pauses_instead_of_deleting(workspace, make_engine, monkeypatch):
    source, target, _ = workspace
    song(source)
    engine = make_engine()
    engine.run_pass()
    real_walk = os.walk

    def failing_walk(top, onerror=None, **kwargs):
        onerror(PermissionError(13, "Permission denied", str(source / ALBUM)))
        yield from real_walk(top, onerror=onerror, **kwargs)

    monkeypatch.setattr("flalac.sync.os.walk", failing_walk)
    assert engine.run_pass() is None
    assert engine.status["phase"] == "paused"
    assert (target / ALBUM / "01 First.m4a").exists()


def test_target_inside_source_is_refused(workspace, make_engine):
    source, _, _ = workspace
    song(source)
    engine = make_engine(target=source / "ALAC")
    assert engine.run_pass() is None
    assert "inside the source" in engine.status["current"]


def test_files_still_being_written_wait(workspace, make_engine):
    song(workspace[0])
    engine = make_engine(settle_seconds=3600)
    plan = engine.run_pass()
    assert plan.unsettled == 1 and plan.empty


def test_edited_txt_is_embedded_and_never_overwritten(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    flac.with_suffix(".lrc").write_text("[00:00.50]Original\n")
    engine = make_engine(lyrics="sidecar")
    engine.run_pass()
    txt = target / ALBUM / "01 First.txt"
    txt.write_text("[Verse]\nMy own lyrics\n")
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    assert MP4(out)["\xa9lyr"] == ["[Verse]\nMy own lyrics"]
    tags = FLAC(flac)
    tags["TITLE"] = "Retitled"
    tags.save()
    flac.with_suffix(".lrc").write_text("[00:00.50]Changed upstream\n")
    engine.run_pass()
    assert MP4(out)["\xa9lyr"] == ["[Verse]\nMy own lyrics"]
    assert txt.read_text() == "[Verse]\nMy own lyrics\n"
    assert engine.db.get(f"{ALBUM}/01 First.flac").lyrics_locked == 1


def test_lrclib_plain_is_used_and_cached(workspace, make_engine):
    source, target, _ = workspace
    song(source, seconds=3.0)
    client = FakeLrclib(
        {
            ("First", "Pola & Bryson × Emily Makis"): [
                {
                    "trackName": "First",
                    "artistName": "Pola & Bryson, Emily Makis",
                    "duration": 3,
                    "plainLyrics": "Verse one\n\nVerse two",
                }
            ]
        }
    )
    engine = make_engine(client)
    engine.run_pass()
    assert MP4(target / ALBUM / "01 First.m4a")["\xa9lyr"] == ["Verse one\n\nVerse two"]
    engine.db._conn.execute("UPDATE tracks SET status='error'")
    engine.run_pass()  # re-encode, lyrics come from the cache
    assert len(client.calls) == 1


def test_hi_res_is_reduced_for_ipods(workspace, make_engine):
    source, target, _ = workspace
    song(source, rate=96000, bits=24)
    engine = make_engine()
    engine.run_pass()
    info = MP4(target / ALBUM / "01 First.m4a").info
    assert (info.sample_rate, info.bits_per_sample) == (44100, 16)


def test_hi_res_kept_when_limits_are_off(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source, rate=96000, bits=24)
    engine = make_engine(max_bit_depth=0, max_sample_rate=0)
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    assert (MP4(out).info.sample_rate, MP4(out).info.bits_per_sample) == (96000, 24)
    assert pcm_md5(flac, 24) == pcm_md5(out, 24)


def test_foreign_target_files_are_never_overwritten(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    foreign = target / ALBUM / "01 First.m4a"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"not ours")
    engine = make_engine()
    engine.run_pass()
    assert foreign.read_bytes() == b"not ours"
    assert "already exists" in (engine.db.events(10)[0]["detail"] or "")


def test_alac_source_to_flac_target(workspace, make_engine):
    source, target, _ = workspace
    flac = make_flac(source / "tmp" / "x.flac", tags=default_tags("Back"))
    alac = source / ALBUM / "01 Back.m4a"
    alac.parent.mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(flac),
            "-map",
            "0:a",
            "-c:a",
            "alac",
            str(alac),
        ],
        check=True,
    )
    flac.unlink()
    (source / "tmp").rmdir()
    MP4(alac).save()
    engine = make_engine(target_format="flac")
    engine.run_pass()
    out = target / ALBUM / "01 Back.flac"
    assert pcm_md5(alac, 16) == pcm_md5(out, 16)


def test_aac_target_is_lossy_but_valid(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    engine = make_engine(target_format="aac")
    engine.run_pass()
    assert MP4(target / ALBUM / "01 First.m4a").info.codec.startswith("mp4a")


def test_dry_run_writes_nothing(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    engine = make_engine(dry_run=True)
    engine.run_pass()
    assert not any(target.iterdir())
    assert events(engine, "would-encode") == [f"{ALBUM}/01 First.flac"]


def test_non_lossless_m4a_is_skipped_once(workspace, make_engine):
    source, target, _ = workspace
    aac = source / ALBUM / "lossy.m4a"
    aac.parent.mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:a",
            "aac",
            str(aac),
        ],
        check=True,
    )
    engine = make_engine()
    engine.run_pass()
    engine.run_pass()
    assert events(engine, "skipped") == [f"{ALBUM}/lossy.m4a"]
    assert not any(target.rglob("*.m4a"))


def test_changing_output_settings_reencodes(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    make_engine().run_pass()
    engine = make_engine(target_format="flac")
    time.sleep(0.01)
    plan = engine.run_pass()
    assert len(plan.encode) == 1
    assert (target / ALBUM / "01 First.flac").exists()
    assert not (target / ALBUM / "01 First.m4a").exists()


def test_no_temp_files_are_left_behind(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    stale = target / ALBUM / ".02 Old.flalac-tmp.m4a"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"half written")
    keep = target / ALBUM / ".hidden-but-not-ours"
    keep.write_bytes(b"x")
    engine = make_engine()
    assert engine.remove_stale_temp_files() == 1
    engine.run_pass()
    assert keep.exists() and not stale.exists()
    assert not list(target.rglob("*flalac-tmp*"))


def test_lrclib_down_is_not_cached_and_is_retried_later(workspace, make_engine):
    source, target, _ = workspace
    first = song(source, "01 First", 1, seconds=3.0)
    first.with_suffix(".lrc").write_text("[00:00.50]local words\n")  # ignored in lrclib mode
    song(source, "02 Second", 2, seconds=3.0)
    client = FakeLrclib(
        {
            ("First", "Pola & Bryson × Emily Makis"): [
                {
                    "trackName": "First",
                    "artistName": "Pola & Bryson",
                    "duration": 3,
                    "plainLyrics": "Verse one\n\nVerse two",
                }
            ]
        }
    )
    client.down = True
    engine = make_engine(client)
    engine.run_pass()
    track = engine.db.get(f"{ALBUM}/01 First.flac")
    assert (track.lyrics_source, track.lyrics_retry) == ("none", 1)
    assert len(client.calls) == 1  # LRCLIB is paused after the first failure
    assert engine.db.cached_lyrics("pola bryson emily makis|first|3") is None
    assert engine.run_pass().empty  # not retried before an hour has passed

    client.down = False
    engine.clock = lambda: time.time() + 4000
    engine._lrclib_paused_until = 0
    plan = engine.run_pass()
    assert len(plan.retag) == 2 and not plan.encode  # lyrics refresh only, no re-encode
    track = engine.db.get(f"{ALBUM}/01 First.flac")
    assert (track.lyrics_source, track.lyrics_retry) == ("lrclib", 0)
    assert MP4(target / ALBUM / "01 First.m4a")["\xa9lyr"] == ["Verse one\n\nVerse two"]


def test_instrumental_songs_are_labelled(workspace, make_engine):
    source, target, _ = workspace
    song(source, seconds=3.0)
    client = FakeLrclib(
        {
            ("First", "Pola & Bryson × Emily Makis"): [
                {
                    "trackName": "First",
                    "artistName": "Pola & Bryson",
                    "duration": 3,
                    "instrumental": True,
                    "plainLyrics": None,
                }
            ]
        }
    )
    engine = make_engine(client)
    engine.run_pass()
    assert engine.db.get(f"{ALBUM}/01 First.flac").lyrics_source == "instrumental"
    assert not (target / ALBUM / "01 First.txt").exists()


def test_synced_style_and_switching_back_to_plain(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    flac.with_suffix(".lrc").write_text("[00:00.50]Hello there\n[00:01.00]General\n")
    engine = make_engine(lyrics="sidecar", lyrics_style="synced")
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    assert MP4(out)["\xa9lyr"] == ["[00:00.50]Hello there\n[00:01.00]General"]
    assert out.with_suffix(".lrc").exists() and not out.with_suffix(".txt").exists()
    assert engine.db.get(f"{ALBUM}/01 First.flac").lyrics_source == "lrc-synced"

    engine.set_lyrics_style("plain")
    plan = engine.run_pass()
    assert len(plan.retag) == 1 and not plan.encode  # lyrics refresh only
    assert MP4(out)["\xa9lyr"] == ["Hello there\nGeneral"]
    assert out.with_suffix(".txt").exists() and not out.with_suffix(".lrc").exists()
    assert engine.run_pass().empty


def test_lrclib_is_asked_again_with_the_main_artist(workspace, make_engine):
    source, target, _ = workspace
    make_flac(
        source / "Flume/Sleepless/01 Sleepless.flac",
        seconds=3.0,
        tags={"TITLE": "Sleepless", "ARTIST": "Flume feat. Anthony for Cleopatra"},
    )
    client = FakeLrclib(
        {
            ("Sleepless", "Flume"): [
                {
                    "trackName": "Sleepless",
                    "artistName": "Flume feat. Jezzabell Doran",
                    "duration": 3,
                    "plainLyrics": "Sleepless words",
                },
                {
                    "trackName": "Sleepless",
                    "artistName": "Flume",
                    "duration": 9,
                    "plainLyrics": "a different edit",
                },
            ]
        }
    )
    engine = make_engine(client)
    engine.run_pass()
    assert client.calls == [
        ("Sleepless", "Flume feat. Anthony for Cleopatra"),
        ("Sleepless", "Flume"),
    ]
    out = target / "Flume/Sleepless/01 Sleepless.m4a"
    assert MP4(out)["\xa9lyr"] == ["Sleepless words"]


def test_48k_sources_follow_the_limit(workspace, make_engine):
    source, target, _ = workspace
    song(source, rate=48000, bits=16)
    make_engine().run_pass()
    assert MP4(target / ALBUM / "01 First.m4a").info.sample_rate == 44100
    song(source, "02 Second", 2, rate=48000, bits=16)
    make_engine(max_sample_rate=48000).run_pass()
    assert MP4(target / ALBUM / "02 Second.m4a").info.sample_rate == 48000


def test_new_matching_rules_ask_lrclib_again_once(workspace, make_engine):
    source, _, _ = workspace
    song(source)
    engine = make_engine()
    engine.run_pass()
    assert engine.db.get(f"{ALBUM}/01 First.flac").lyrics_source == "none"
    engine.db.set_meta("lrclib_rules", "1")  # looked up with the old rules
    found = {
        "trackName": "First",
        "artistName": "Pola & Bryson",
        "duration": 30,  # another length: still fine for plain lyrics
        "plainLyrics": "Found now",
    }
    again = make_engine(FakeLrclib({("First", "Pola & Bryson × Emily Makis"): [found]}))
    again.run_pass()
    assert again.db.get(f"{ALBUM}/01 First.flac").lyrics_source == "lrclib"
    assert again.db.meta("lrclib_rules") == "2"
    assert again.run_pass().empty  # only once


def test_lyrics_files_off_embeds_only_and_removes_written_files(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    flac.with_suffix(".lrc").write_text("[00:00.50]Words\n")
    engine = make_engine(lyrics="sidecar")
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    assert out.with_suffix(".txt").is_file()
    second = song(source, "02 Second", 2)
    second.with_suffix(".lrc").write_text("[00:00.50]Mine\n")
    engine.run_pass()
    edited = target / ALBUM / "02 Second.txt"
    edited.write_text("My own version\n")
    engine.run_pass()  # the edit is noticed and kept

    quiet = make_engine(lyrics="sidecar", lyrics_files=False)
    assert not out.with_suffix(".txt").exists()  # flalac's own file is gone
    assert edited.read_text() == "My own version\n"  # the edited one stays
    assert quiet.run_pass().empty  # and is not written again
    assert MP4(out)["\xa9lyr"] == ["Words"]
    third = song(source, "03 Third", 3)
    third.with_suffix(".lrc").write_text("[00:00.50]New\n")
    quiet.run_pass()
    assert MP4(target / ALBUM / "03 Third.m4a")["\xa9lyr"] == ["New"]
    assert not (target / ALBUM / "03 Third.txt").exists()


def test_no_lyrics_list(workspace, make_engine):
    source, target, config = workspace
    song(source)
    found = {
        "trackName": "First",
        "artistName": "Pola & Bryson",
        "duration": 30,
        "plainLyrics": "Words LRCLIB has",
    }
    engine = make_engine(FakeLrclib({("First", "Pola & Bryson × Emily Makis"): [found]}))
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    assert MP4(out)["\xa9lyr"] == ["Words LRCLIB has"]
    (config / "no-lyrics.txt").write_text(f"# instrumental here\n{ALBUM}/01 First.flac\n")
    engine.run_pass()
    assert "\xa9lyr" not in MP4(out)
    assert engine.db.get(f"{ALBUM}/01 First.flac").lyrics_source == "none"
    assert engine.run_pass().empty
    (config / "no-lyrics.txt").write_text("")
    engine.run_pass()
    assert MP4(out)["\xa9lyr"] == ["Words LRCLIB has"]


def test_an_unexpected_error_pauses_the_pass(workspace, make_engine, monkeypatch):
    source, _, _ = workspace
    song(source)
    engine = make_engine()

    def failing_scan():
        raise PermissionError(13, "Permission denied", str(source / ALBUM))

    monkeypatch.setattr(engine, "scan", failing_scan)
    assert engine.run_pass() is None
    assert engine.status["phase"] == "paused"
    assert "Permission denied" in engine.status["current"]
    monkeypatch.undo()
    assert engine.run_pass() is not None  # the next pass runs normally
    assert engine.status["phase"] == "idle"


def test_your_lyrics_file_is_kept_where_lrclib_has_none(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    engine = make_engine()  # LRCLIB has nothing for this song
    engine.run_pass()
    txt = target / ALBUM / "01 First.txt"
    assert not txt.exists()
    txt.write_text("Words I typed in\n")
    engine.run_pass()
    assert txt.read_text() == "Words I typed in\n"
    assert MP4(target / ALBUM / "01 First.m4a")["\xa9lyr"] == ["Words I typed in"]
    track = engine.db.get(f"{ALBUM}/01 First.flac")
    assert (track.lyrics_locked, track.lyrics_source) == (1, "edited")
    assert engine.run_pass().empty


def test_your_lrc_next_to_flalacs_txt_replaces_it(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    found = {"trackName": "First", "artistName": "Pola & Bryson × Emily Makis", "duration": 2}
    engine = make_engine(
        FakeLrclib({("First", found["artistName"]): [found | {"plainLyrics": "LRCLIB words"}]})
    )
    engine.run_pass()
    txt, lrc = target / ALBUM / "01 First.txt", target / ALBUM / "01 First.lrc"
    assert txt.read_text() == "LRCLIB words\n"
    lrc.write_text("[00:00.50]My timing\n")
    engine.run_pass()
    assert lrc.read_text() == "[00:00.50]My timing\n"
    assert not txt.exists()  # flalac's own file of the other kind goes
    assert engine.db.get(f"{ALBUM}/01 First.flac").lyrics_source == "edited-synced"
    assert engine.run_pass().empty


def test_edited_lyrics_survive_a_change_of_output_format(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    found = {"trackName": "First", "artistName": "Pola & Bryson × Emily Makis", "duration": 2}
    client = FakeLrclib({("First", found["artistName"]): [found | {"plainLyrics": "LRCLIB words"}]})
    engine = make_engine(client, target_format="alac")
    engine.run_pass()
    txt = target / ALBUM / "01 First.txt"
    txt.write_text("My corrected lyrics\n")
    engine.run_pass()
    engine.db.close()
    engine = make_engine(client, target_format="flac")
    engine.run_pass()
    assert not (target / ALBUM / "01 First.m4a").exists()
    assert txt.read_text() == "My corrected lyrics\n"
    tags = FLAC(flac)
    tags["GENRE"] = "Changed"
    tags.save()
    old = time.time() - 60
    os.utime(flac, (old, old))
    engine.run_pass()
    assert FLAC(target / ALBUM / "01 First.flac")["LYRICS"] == ["My corrected lyrics"]


def test_lrclib_misses_are_asked_again_after_a_while(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    clock = [time.time()]
    client = FakeLrclib()
    engine = make_engine(client, clock=lambda: clock[0])
    engine.run_pass()
    asked = len(client.calls)
    assert engine.run_pass().empty and len(client.calls) == asked  # the miss is cached
    found = {"trackName": "First", "artistName": "Pola & Bryson × Emily Makis", "duration": 2}
    client.results[("First", found["artistName"])] = [found | {"plainLyrics": "New on LRCLIB"}]
    clock[0] += 38 * 86400  # past the 30 days and the per-song spread
    engine.run_pass()
    assert (target / ALBUM / "01 First.txt").read_text() == "New on LRCLIB\n"


def test_confirmed_deletes_are_only_the_ones_shown(workspace, make_engine):
    source, target, _ = workspace
    flacs = [song(source, f"0{i} Song", i) for i in range(1, 7)]
    engine = make_engine()
    engine.run_pass()
    for flac in flacs[:4]:
        flac.unlink()
    assert engine.run_pass().held_deletes
    flacs[4].unlink()  # one more vanishes after the person saw "4"
    engine.confirm_deletes(4)
    plan = engine.run_pass()
    assert plan.held_deletes and not plan.deletes
    engine.confirm_deletes(5)
    assert len(engine.run_pass().deletes) == 5


def test_a_lyrics_file_copied_in_with_an_old_date_is_noticed(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    engine = make_engine()
    engine.run_pass()
    txt = target / ALBUM / "01 First.txt"
    txt.write_text("Prepared last week\n")
    old = time.time() - 7 * 86400
    os.utime(txt, (old, old))  # Finder and cp -p keep a file's modification date
    engine.run_pass()
    assert MP4(target / ALBUM / "01 First.m4a")["\xa9lyr"] == ["Prepared last week"]


def test_an_unreadable_no_lyrics_list_pauses_the_pass(workspace, make_engine, monkeypatch):
    song(workspace[0])
    engine = make_engine()

    def unreadable():
        raise PermissionError(13, "Permission denied", "no-lyrics.txt")

    monkeypatch.setattr(engine, "_no_lyrics", unreadable)
    assert engine.run_pass() is None
    assert engine.status["phase"] == "paused"


def test_asking_lrclib_again_leaves_an_unchanged_copy_alone(workspace, make_engine):
    source, target, _ = workspace
    song(source)
    clock = [time.time()]
    engine = make_engine(FakeLrclib(), clock=lambda: clock[0])
    engine.run_pass()
    out = target / ALBUM / "01 First.m4a"
    before = (out.stat().st_mtime_ns, engine.db.get(f"{ALBUM}/01 First.flac").changed)
    clock[0] += 40 * 86400  # past the 30 days and the per-song spread
    plan = engine.run_pass()
    assert len(plan.retag) == 1  # LRCLIB was asked again and still has nothing
    assert (out.stat().st_mtime_ns, engine.db.get(f"{ALBUM}/01 First.flac").changed) == before


def test_no_lyrics_list_matches_accented_names_in_either_form(workspace, make_engine):
    import unicodedata

    source, target, config = workspace
    name = "01 Perché"
    make_flac(source / ALBUM / f"{name}.flac", tags=default_tags("First"))
    found = {"trackName": "First", "artistName": "Pola & Bryson × Emily Makis", "duration": 2}
    words = found | {"plainLyrics": "Words"}
    config.mkdir(exist_ok=True)
    listed = unicodedata.normalize("NFD", f"{ALBUM}/{name}.flac")  # as a Mac may write it
    (config / "no-lyrics.txt").write_text(listed + "\n", encoding="utf-8")
    engine = make_engine(FakeLrclib({("First", found["artistName"]): [words]}))
    engine.run_pass()
    assert engine.db.get(f"{ALBUM}/{name}.flac").lyrics_source == "none"


def _new_cover(flac: Path) -> None:
    from mutagen.flac import Picture

    tags = FLAC(flac)
    tags.clear_pictures()
    picture = Picture()
    picture.type, picture.mime, picture.data = 3, "image/png", tiny_png((30, 30, 200))
    tags.add_picture(picture)
    tags.save()


def test_a_new_cover_is_recorded_for_the_mac_library(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    engine = make_engine()
    engine.run_pass()
    rel = f"{ALBUM}/01 First.flac"
    assert engine.db.get(rel).art_hash and engine.db.get(rel).art_changed == 0
    tags = FLAC(flac)
    tags["TITLE"] = "First (Remastered)"  # other tags only: a refresh is enough
    tags.save()
    engine.run_pass()
    assert engine.db.get(rel).art_changed == 0
    _new_cover(flac)
    engine.run_pass()
    track = engine.db.get(rel)
    assert track.art_changed == track.changed > 0
    assert bytes(MP4(target / ALBUM / "01 First.m4a")["covr"][0]) == tiny_png((30, 30, 200))


def test_a_new_cover_is_noticed_in_rows_from_before_covers_were_recorded(workspace, make_engine):
    source, _, _ = workspace
    flac = song(source)
    engine = make_engine()
    engine.run_pass()
    rel = f"{ALBUM}/01 First.flac"
    track = engine.db.get(rel)
    track.art_hash = None  # as written by flalac 0.4.2
    engine.db.save(track)
    _new_cover(flac)
    engine.run_pass()
    assert engine.db.get(rel).art_changed > 0


def test_a_moved_song_with_a_new_cover_is_noticed(workspace, make_engine):
    source, _, _ = workspace
    flac = song(source)
    engine = make_engine()
    engine.run_pass()
    new_dir = source / "Pola & Bryson" / "Other Album"
    new_dir.mkdir()
    moved = new_dir / "09 First.flac"
    os.rename(flac, moved)
    _new_cover(moved)
    plan = engine.run_pass()
    assert len(plan.moves) == 1
    assert engine.db.get("Pola & Bryson/Other Album/09 First.flac").art_changed > 0


def test_a_rename_that_only_changes_case_on_a_drive_that_ignores_it(
    workspace, make_engine, monkeypatch
):
    """The target acts like a Mac's usual drive: any case finds the file, the first one stays."""
    source, target, _ = workspace
    flac = song(source)
    engine = make_engine()
    engine.run_pass()

    def actual(path):
        found = target
        for name in Path(path).relative_to(target).parts:
            names = os.listdir(found) if found.is_dir() else []
            found /= next((n for n in names if n.casefold() == name.casefold()), name)
        return found

    real_exists, real_replace, real_mkdir = Path.exists, os.replace, Path.mkdir
    real_file, real_same = Path.is_file, Path.samefile

    def on_drive(path):
        return actual(path) if Path(path).is_relative_to(target) else Path(path)

    monkeypatch.setattr(Path, "exists", lambda self: real_exists(on_drive(self)))
    monkeypatch.setattr(Path, "is_file", lambda self: real_file(on_drive(self)))
    monkeypatch.setattr(Path, "samefile", lambda a, b: real_same(on_drive(a), on_drive(b)))
    monkeypatch.setattr(Path, "mkdir", lambda self, *a, **k: real_mkdir(on_drive(self), *a, **k))
    monkeypatch.setattr(
        os, "replace", lambda a, b: real_replace(on_drive(a), on_drive(Path(b).parent) / b.name)
    )
    new = source / "POLA & Bryson" / flac.parent.name / flac.name.upper().replace("FLAC", "flac")
    new.parent.mkdir(parents=True)
    os.rename(flac, new)
    engine.run_pass()
    assert [entry["kind"] for entry in engine.done] == ["renamed"]
    rel = new.relative_to(source).with_suffix(".m4a").as_posix()
    monkeypatch.undo()
    assert [p.relative_to(target).as_posix() for p in target.rglob("*.m4a")] == [rel]


def test_a_rename_never_replaces_another_file(workspace, make_engine):
    source, target, _ = workspace
    flac = song(source)
    engine = make_engine()
    engine.run_pass()
    copy = next(target.rglob("*.m4a"))
    other = copy.with_name("Mine.m4a")
    other.write_bytes(b"mine")
    os.rename(flac, flac.with_name("Mine.flac"))
    engine.run_pass()
    assert [entry["kind"] for entry in engine.done] == ["failed"]
    assert other.read_bytes() == b"mine" and copy.is_file()
