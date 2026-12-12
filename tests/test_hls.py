"""Tests for reading the title of an HLS stream from its playlists."""

from pathlib import Path

import pytest

from radioplayer.hls import (
    Segment,
    behind_seconds,
    extinf_title,
    media_playlist_url,
    parse_playlist,
    read_point,
    segment_title,
)

HLS = Path(__file__).parent / "hls"
BASE = "https://stream.example/live/master.m3u8"


def _text(name: str) -> str:
    return (HLS / name).read_text(encoding="utf-8")


def _titles(name: str) -> list[str | None]:
    return [segment_title(s) for s in parse_playlist(_text(name), BASE).segments]


def test_media_playlists_name_the_song() -> None:
    """Each captured media playlist gives the title its stream carries, or none."""
    assert set(_titles("revma_media.m3u8")) == {"Huey Lewis & The News - The Power of Love"}
    assert _titles("triton_tml_media.m3u8") == [
        None,
        None,
        "MARTIN GARRIX - Live from Tomorrowland Thailand",
        "MARTIN GARRIX - Live from Tomorrowland Thailand",
    ]
    assert set(_titles("vrt_media.m3u8")) == {None}
    assert set(_titles("nelonen_media.m3u8")) == {None}
    # the id of an ad inside `comment` is no title
    assert set(_titles("jpbg_media.m3u8")) == {None}


@pytest.mark.parametrize(
    ("line", "title"),
    [
        ("#EXTINF:3.994,", None),
        ("#EXTINF:5.99467, no desc", None),
        ("#EXTINF:9.98,Advertisement", None),
        ("#EXTINF:9.98,AdEndbreak", None),
        ("#EXTINF:10,Some Artist - Some Song", "Some Artist - Some Song"),
        ('#EXTINF:10,title="Only Title"', "Only Title"),
        ('#EXTINF:10,title="Song",artist="Band"', "Band - Song"),
        ('#EXTINF:10,comment="id-1-2"', None),
    ],
)
def test_extinf_title(line: str, title: str | None) -> None:
    """Plain text counts as a title only when it reads `Artist - Title`."""
    assert extinf_title(line) == title


def test_parse_playlist() -> None:
    """The segments come with their duration and the target duration."""
    playlist = parse_playlist(_text("jpbg_media.m3u8"), "https://a.example/x/y.m3u8")
    assert playlist.target_duration == 12
    assert [round(s.duration, 1) for s in playlist.segments] == [8.3, 8.3, 11.9]
    assert playlist.segments[0].url.startswith("https://streamcache.jpbgdigital.com/")


@pytest.mark.parametrize(
    ("value", "target"),
    [("12", 12), ("0", 6), ("-4", 6), ("nan", 6), ("inf", 6), ("9999", 60), ("x", 6)],
)
def test_target_duration_is_clamped(value: str, target: float) -> None:
    """A target duration that is not a sane number gives the default, a huge one the cap."""
    text = f"#EXTM3U\n#EXT-X-TARGETDURATION:{value}\n#EXTINF:4,\na.aac\n"
    assert parse_playlist(text, BASE).target_duration == target


def test_master_gives_the_variant_the_server_plays() -> None:
    """The highest bandwidth wins, `#EXT-X-MEDIA` is never followed, a media playlist gives None."""
    assert media_playlist_url(_text("vrt_master.m3u8"), BASE) == (
        "https://hz60.streamabc.net/hls/token/vrt-stubrudetijdloze-aac-128-9669846.m3u8"
    )
    assert media_playlist_url(_text("revma_media.m3u8"), BASE) is None
    master = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nlow.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=192000\nhigh.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=96000\nmid.m3u8\n"
    )
    assert media_playlist_url(master, BASE) == "https://stream.example/live/high.m3u8"


def test_relative_uri_follows_the_final_address() -> None:
    """A relative variant is joined to the address after the redirects."""
    final = "https://cdn.example/manifest/a/b/master.m3u8"
    assert media_playlist_url(_text("nelonen_master.m3u8"), final) == (
        "https://cdn.example/manifest/0000000000000000000000000000000000000000/"
        "aud-stream-suomipop/00000000-0000-0000-0000-000000000000/0.m3u8"
    )
    triton = parse_playlist(_text("triton_tml_media.m3u8"), "https://t.example/a/b/c.m3u8")
    assert triton.segments[0].url == "https://t.example/a/b/1.aac"


def _segments(*durations: float) -> list[Segment]:
    return [Segment(f"s{i}", d, "") for i, d in enumerate(durations)]


def test_read_point() -> None:
    """The segment that holds the point behind the edge, as the server counts segments."""
    vrt = _segments(4, 4, 4)
    assert read_point(vrt, 0) is vrt[-1]
    jpbg = _segments(12, 12, 12)
    assert read_point(jpbg, 24) is jpbg[1]
    # exactly on an edge, and just past it
    assert read_point(jpbg, 12) is jpbg[2]
    assert read_point(jpbg, 12.5) is jpbg[1]
    # further back than the playlist reaches: the oldest
    assert read_point(jpbg, 99) is jpbg[0]
    assert read_point([], 0) is None


def test_behind_seconds() -> None:
    """The server starts `start_seconds` behind the edge and reads 12 s ahead of real time."""
    assert behind_seconds(12, 4) == 0
    assert behind_seconds(36, 12) == 24
    # no start known: three segments
    assert behind_seconds(None, 12) == 24
    assert behind_seconds(None, 4) == 0
