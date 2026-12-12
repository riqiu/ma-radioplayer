"""Tests for reading the title of an HLS stream from its playlists."""

from pathlib import Path

import pytest

from radioplayer.hls import (
    Segment,
    ad_marker,
    behind_seconds,
    extinf_title,
    id3_title,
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


def _tag(*frames: tuple[str, bytes], version: int = 4) -> bytes:
    """Build an ID3 tag; frames are (id, body)."""
    body = b""
    for name, data in frames:
        size = len(data)
        if version == 4:
            raw = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
        else:
            raw = size.to_bytes(4)
        body += name.encode() + raw + b"\x00\x00" + data
    n = len(body)
    syncsafe = bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])
    return b"ID3" + bytes([version, 0, 0]) + syncsafe + body


def _text_frame(name: str, text: str, enc: int = 3) -> tuple[str, bytes]:
    codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}[enc]
    return name, bytes([enc]) + text.encode(codec)


def _ts(payload: bytes, split: int | None = None) -> bytes:
    """Build MPEG-TS: PAT, PMT (stream type 0x15 on PID 0x101), the PES with the payload."""

    def packet(pid: int, body: bytes, *, start: bool) -> bytes:
        flags = (0x40 if start else 0) | (pid >> 8)
        if pid < 0x101 or len(body) == 184:
            return bytes([0x47, flags, pid & 0xFF, 0x10]) + body + b"\xff" * (184 - len(body))
        # a short payload is padded by the adaptation field, as a muxer does
        stuffing = 183 - len(body)
        field = bytes([stuffing]) + (b"\x00" + b"\xff" * (stuffing - 1) if stuffing else b"")
        return bytes([0x47, flags, pid & 0xFF, 0x30]) + field + body

    pat = b"\x00\x00\xb0\x0d\x00\x01\xc1\x00\x00\x00\x01\xe1\x00\x00\x00\x00\x00"
    pmt = (
        b"\x00\x02\xb0\x12\x00\x01\xc1\x00\x00\xe1\x01\xf0\x00\x15\xe1\x01\xf0\x00\x00\x00\x00\x00"
    )
    pes = b"\x00\x00\x01\xbd" + len(payload).to_bytes(2) + b"\x80\x00\x00" + payload
    cut = split or 184
    parts = [pes[:cut]]
    rest = pes[cut:]
    parts += [rest[i : i + 184] for i in range(0, len(rest), 184)]
    out = packet(0, pat, start=True) + packet(0x100, pmt, start=True)
    for n, part in enumerate(parts):
        out += packet(0x101, part, start=n == 0)
    return out


def test_id3_fixtures() -> None:
    """Each captured head gives the title its tag names, or none."""
    assert id3_title((HLS / "vrt_segment.ts").read_bytes()) == "De Tijdloze"
    assert (
        id3_title((HLS / "triton_tml_tag.bin").read_bytes())
        == "MARTIN GARRIX - Live from Tomorrowland Thailand"
    )
    for name in (
        "triton_ser_tag.bin",
        "triton_ser_ad_tag.bin",
        "triton_tml_ad_tag.bin",
        "jpbg_tag.bin",
    ):
        assert id3_title((HLS / name).read_bytes()) is None, name


@pytest.mark.parametrize("version", [3, 4])
def test_id3_frame_sizes(version: int) -> None:
    """v2.3 sizes are plain, v2.4 sizes syncsafe: a frame over 127 bytes tells them apart."""
    long = "x" * 200
    tag = _tag(_text_frame("TIT2", long), _text_frame("TPE1", "Band"), version=version)
    assert id3_title(tag) == f"Band - {long}"


@pytest.mark.parametrize("enc", [0, 1, 2, 3])
def test_id3_encodings(enc: int) -> None:
    """Latin-1, UTF-16 with a BOM, UTF-16BE and UTF-8 all read."""
    text = "Beyoncé"
    tag = _tag(_text_frame("TIT2", "Halo", enc), _text_frame("TPE1", text, enc))
    assert id3_title(tag) == "Beyoncé - Halo"


def test_id3_data_length_indicator() -> None:
    """A v2.4 frame with the data length flag has 4 bytes before its text."""
    body = b"\x00\x00\x00\x05" + b"\x03Song"
    frame = b"TIT2" + bytes([0, 0, 0, len(body)]) + b"\x00\x01" + body
    tag = b"ID3\x04\x00\x00" + bytes([0, 0, 0, len(frame)]) + frame
    assert id3_title(tag) == "Song"


def test_id3_artist_and_empty_title() -> None:
    """An artist equal to the title, or none, gives the title alone; an empty title none."""
    assert id3_title(_tag(_text_frame("TIT2", "VRT MNM"), _text_frame("TPE1", "vrt mnm "))) == (
        "VRT MNM"
    )
    assert id3_title(_tag(_text_frame("TIT2", "Solo"), _text_frame("TPE1", ""))) == "Solo"
    assert id3_title(_tag(_text_frame("TIT2", ""), _text_frame("TPE1", "Band"))) is None
    assert id3_title(_tag(_text_frame("TPE1", "Band"))) is None
    assert id3_title(b"not a tag at all") is None
    assert id3_title(b"") is None


def test_id3_ad_tag_names_no_title() -> None:
    """A tag marked as an ad names no title, and the segment gives none from its `#EXTINF` either."""
    tag = _tag(
        _text_frame("TIT2", "Some - Ad"), ("TXXX", b"\x03cue_type\x00ad"), _text_frame("TPE1", "X")
    )
    assert id3_title(tag) is None
    segment = Segment("https://x/0.aac", 10, "#EXTINF:10,Artist - Title")
    assert segment_title(segment, tag) is None
    assert segment_title(segment, b"") == "Artist - Title"
    track = _tag(_text_frame("TIT2", "Song"), ("TXXX", b"\x03cue_type\x00track"))
    assert id3_title(track) == "Song"


def test_id3_tag_wins_over_extinf() -> None:
    """The tag of a segment is its title; the `#EXTINF` text only when there is none."""
    segment = Segment("https://x/0.aac", 10, "#EXTINF:10,Other - Words")
    assert segment_title(segment, _tag(_text_frame("TIT2", "Song"))) == "Song"
    assert segment_title(segment, _tag(_text_frame("TIT2", ""))) == "Other - Words"
    assert segment_title(segment, None) == "Other - Words"


def test_id3_in_ts_split_over_packets() -> None:
    """A tag in a PES that runs over two packets is read whole."""
    long = "x" * 200
    tag = _tag(_text_frame("TIT2", long), _text_frame("TPE1", "Band"))
    assert id3_title(_ts(tag)) == f"Band - {long}"
    assert id3_title(_ts(tag, split=60)) == f"Band - {long}"
    assert id3_title(_ts(b"")) is None


def test_id3_longer_than_the_head_does_not_raise() -> None:
    """A tag cut by the end of the head is read as far as it goes."""
    tag = _tag(_text_frame("TIT2", "Song"), ("APIC", b"\x00" * 5000), _text_frame("TPE1", "Band"))
    assert id3_title(tag[:100]) == "Song"
    assert id3_title(tag[:20]) is None
    for cut in range(0, len(tag), 7):
        id3_title(tag[:cut])
        id3_title(_ts(tag)[:cut])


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


def test_ad_markers_of_the_fixtures() -> None:
    """Triton tags and jpbg `#EXTINF` lines name an ad's start and length; songs name none."""
    assert ad_marker((HLS / "triton_ser_ad_tag.bin").read_bytes(), "") == ("1797081147093", 60.0)
    # Tomorrowland sends a timestamp as the length: unknown
    start, seconds = ad_marker((HLS / "triton_tml_ad_tag.bin").read_bytes(), "") or ("", -1)
    assert (start.isdigit(), seconds) == (True, 0.0)
    assert ad_marker((HLS / "triton_tml_tag.bin").read_bytes(), "") is None
    ads = [
        ad_marker(None, s.extinf)
        for s in parse_playlist(_text("jpbg_ad_media.m3u8"), BASE).segments
    ]
    assert ads == [None] * 4 + [("1797081408.9560547", 14.5)] * 2
    songs = [
        ad_marker(None, s.extinf) for s in parse_playlist(_text("jpbg_media.m3u8"), BASE).segments
    ]
    assert [a and (a[0], round(a[1], 1)) for a in songs] == [
        ("1797081236.0625017", 16.6),
        ("1797081236.0625017", 16.6),
        None,
    ]


def test_ad_marker_rules() -> None:
    """The ad wins over a title in the same segment; no start, or a sentinel-less tag, is no ad."""
    ad = _tag(
        _text_frame("TIT2", "Some Ad"),
        ("TXXX", b"\x03cue_type\x00ad"),
        ("TXXX", b"\x03cue_time_start\x001000"),
        ("TLEN", b"\x0030000"),
    )
    assert ad_marker(ad, "#EXTINF:10,Artist - Title") == ("1000", 30.0)
    assert ad_marker(_ts(ad), "") == ("1000", 30.0)
    for length, seconds in (("900000", 900.0), ("900001", 0.0), ("0", 0.0), ("x", 0.0)):
        tag = _tag(
            ("TXXX", b"\x03cue_type\x00ad"),
            ("TXXX", b"\x03cue_time_start\x001000"),
            ("TLEN", b"\x00" + length.encode()),
        )
        assert ad_marker(tag, "") == ("1000", seconds), length
    # a marker without a start is left out: the address would restart the window per segment
    assert ad_marker(_tag(("TXXX", b"\x03cue_type\x00ad")), "#EXTINF:10,") is None
    comment = '#EXTINF:8,comment="VASTAdButler825334-1797081236.06-16.5"'
    assert ad_marker(b"", comment) == ("1797081236.06", 16.5)
    # an id that is no ad, and a malformed field
    assert ad_marker(None, '#EXTINF:8,comment="MR30829-1797081236.06-16.5"') is None
    assert ad_marker(None, '#EXTINF:8,comment="COMinsert1-x-y"') is None
    assert ad_marker(None, '#EXTINF:8,comment="COMinsert1"') is None
