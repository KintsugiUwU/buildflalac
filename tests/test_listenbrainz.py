"""ListenBrainz: times given to plays, the listen built from tags, and the HTTP calls."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest
from conftest import make_flac

from flalac.listenbrainz import ListenBrainz, ListenBrainzError, describe, play_times


def test_one_play_takes_the_last_played_date():
    assert play_times(1, 1000.0, 500.0, 2000.0, 200.0) == [1000]


def test_several_plays_go_back_one_song_length_apart():
    assert play_times(3, 1000.0, 0.0, 2000.0, 200.0) == [1000, 800, 600]


def test_plays_that_do_not_fit_are_spread_back_to_the_last_sync():
    assert play_times(4, 1000.0, 900.0, 2000.0, 200.0) == [1000, 975, 950, 925]


def test_without_a_usable_last_played_date_the_sync_time_is_used():
    assert play_times(1, 0.0, 500.0, 2000.0, 200.0) == [2000]
    assert play_times(1, 400.0, 500.0, 2000.0, 200.0) == [2000]  # older than the last sync


def test_describe_reads_names_and_ids(tmp_path):
    path = make_flac(
        tmp_path / "a.flac",
        seconds=3.0,
        picture=False,
        tags={
            "TITLE": "Rushing Back",
            "ARTIST": "Flume feat. Vera Blue",
            "ALBUM": "Rushing Back",
            "TRACKNUMBER": "1",
            "MUSICBRAINZ_TRACKID": "AAAAAAAA-1111-4222-8333-944455556666",
            "MUSICBRAINZ_ARTISTID": [
                "bbbbbbbb-1111-4222-8333-944455556666",
                "cccccccc-1111-4222-8333-944455556666",
            ],
            "MUSICBRAINZ_ALBUMID": "not an id",
        },
    )
    metadata, seconds = describe(path)
    assert abs(seconds - 3.0) < 0.1
    assert metadata["artist_name"] == "Flume feat. Vera Blue"
    info = metadata["additional_info"]
    assert info["recording_mbid"] == "aaaaaaaa-1111-4222-8333-944455556666"
    assert info["artist_mbids"] == [
        "bbbbbbbb-1111-4222-8333-944455556666",
        "cccccccc-1111-4222-8333-944455556666",
    ]
    assert "release_mbid" not in info
    assert info["tracknumber"] == 1
    assert info["duration_ms"] == 3000


def test_describe_skips_songs_without_artist_or_title(tmp_path):
    path = make_flac(tmp_path / "a.flac", picture=False, tags={"TITLE": "x"})
    assert describe(path) is None
    assert describe(tmp_path / "missing.flac") is None


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_submit_sends_an_import_with_the_token():
    seen = []

    def opener(request, timeout):
        seen.append(request)
        return Response(b'{"status": "ok"}')

    client = ListenBrainz("secret", opener=opener)
    client.submit([{"listened_at": 1, "track_metadata": {}}])
    request = seen[0]
    assert request.full_url == "https://api.listenbrainz.org/1/submit-listens"
    assert request.get_header("Authorization") == "Token secret"
    body = json.loads(request.data)
    assert body["listen_type"] == "import" and len(body["payload"]) == 1


def test_user_checks_the_token():
    client = ListenBrainz(
        "t", opener=lambda r, timeout: Response(b'{"valid": true, "user_name": "KintsugiUwU"}')
    )
    assert client.user() == "KintsugiUwU"


@pytest.mark.parametrize(("code", "refused"), [(400, True), (401, False), (429, False)])
def test_only_a_bad_request_is_refused_for_good(code, refused):
    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, code, "no", {}, None)

    with pytest.raises(ListenBrainzError) as caught:
        ListenBrainz("t", opener=opener).submit([{}])
    assert caught.value.refused is refused
