"""Tests of the parsing of the settings and of the feed, with answers shaped like the real ones."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from music_assistant_models.streamdetails import StreamMetadata

from radioplayer import helpers
from radioplayer.helpers import (
    DEFAULT_POLL_SECONDS,
    MAX_POLL_SECONDS,
    MIN_POLL_SECONDS,
    STALE_AFTER_SECONDS,
    copy_song_times,
    default_countries,
    feed_is_empty,
    parse_history,
    parse_item_id,
    parse_json,
    parse_now_playing,
    parse_search,
    parse_service,
    parse_services,
    parse_station,
    parse_stations,
    poll_seconds,
    service_languages,
    song_times_changed,
    split_stream_title,
    station_prefix,
)
from tests import live

COVER = "https://assets.radioplayer.org/coverArt/96cd3aeaeb3c9b62f0c016f9cfa6c58d.jpg"
LOGO = "https://assets.radioplayer.org/056/0565067/600/600/l45bvtox.png"
START, STOP = 1795353896, 1795354103


def _events(now: dict[str, Any] | None, poll_next: Any = 6000) -> dict[str, Any]:
    """Return an answer of the feed with the given current item."""
    results: dict[str, Any] = {"previous": []}
    if now is not None:
        results["now"] = now
    return {"results": results, "total": 1, "pollNext": poll_next}


def test_feed_is_empty() -> None:
    """Only an answer without a song, programme or history names nothing."""
    blank = {"type": "", "rpId": "", "serviceName": "", "name": "", "artistName": ""}
    station = {
        "type": "SI",
        "rpId": "5010",
        "serviceName": "De Tijdloze",
        "name": "",
        "artistName": "",
    }
    # an unknown id: every field empty; a station the feed lacks data on: only the station
    assert feed_is_empty(_events(blank))
    assert feed_is_empty(_events(station))
    assert feed_is_empty({"results": {"now": station, "previous": [], "next": []}})
    assert feed_is_empty(_events(None))
    assert feed_is_empty({})
    # a programme, a song, or songs before it: the feed has something to show
    assert not feed_is_empty(_events({**station, "type": "PI", "name": "Ochtendshow"}))
    assert not feed_is_empty(_events(_song()))
    assert not feed_is_empty({"results": {"now": station, "previous": [_song()]}})


def _song(image: str = COVER) -> dict[str, Any]:
    """Return a song as the feed lists it."""
    return {
        "rpId": "5067",
        "name": "Arme Joe",
        "artistName": "NOORDKAAP",
        "serviceName": "Willy",
        "imageUrl": image,
        "startTime": str(START),
        "stopTime": str(STOP),
        "type": "PE_E",
        "song": True,
    }


# what the feed says between songs: the station, its logo and no song
BETWEEN_SONGS = {
    "type": "SI",
    "rpId": "5067",
    "serviceName": "Willy",
    "name": "",
    "artistName": "",
    "serviceDescription": "Music Matters",
    "startTime": "",
    "stopTime": "",
    "imageUrl": LOGO,
}


def test_song_with_cover() -> None:
    """A song shows its artist, title and cover."""
    metadata = parse_now_playing(_events(_song()), START + 10)
    assert metadata is not None
    assert (metadata.artist, metadata.title, metadata.image_url) == ("NOORDKAAP", "Arme Joe", COVER)


def test_song_with_only_the_logo() -> None:
    """A song whose picture is the station logo has no image, so the server finds a cover."""
    metadata = parse_now_playing(_events(_song(image=LOGO)), START + 10)
    assert metadata is not None
    assert metadata.title == "Arme Joe"
    assert metadata.image_url is None


def test_between_songs() -> None:
    """Between songs the station shows with its logo and no artist, whatever the stream says."""
    metadata = parse_now_playing(_events(BETWEEN_SONGS), START)
    assert metadata is not None
    assert (metadata.title, metadata.artist, metadata.image_url) == ("Willy", None, LOGO)


def test_ended_song() -> None:
    """A song the feed still lists well after its end shows nothing rather than a stale title."""
    assert parse_now_playing(_events(_song()), STOP + STALE_AFTER_SECONDS) is not None
    assert parse_now_playing(_events(_song()), STOP + STALE_AFTER_SECONDS + 1) is None


def test_feed_without_now() -> None:
    """An answer without a current item, or a broken one, says nothing."""
    assert parse_now_playing(_events(None), START) is None
    assert parse_now_playing({"results": []}, START) is None
    assert parse_now_playing({}, START) is None
    assert parse_now_playing(_events({**_song(), "stopTime": "soon"}), START) is not None


def test_history() -> None:
    """The songs before the current one come newest first, each once, without the breaks."""
    first = {**_song(), "startTime": "1", "name": "Old Song", "artistName": ""}
    events = _events(_song())
    events["results"]["previous"] = [first, BETWEEN_SONGS, _song(LOGO), _song(LOGO), "broken"]
    assert parse_history(events) == [
        (str(START), "NOORDKAAP", "Arme Joe", LOGO),
        ("1", None, "Old Song", COVER),
    ]
    # a song without a start time gets a key of its own, the same at every answer
    no_start = {**_song(), "startTime": "", "name": "No Start"}
    events["results"]["previous"] = [no_start]
    key = parse_history(events)[0][0]
    assert key.startswith("x")
    assert parse_history(events)[0][0] == key
    assert parse_history(_events(None)) == []
    assert parse_history(None) == []


def test_poll_seconds() -> None:
    """The pause the feed asks for, in milliseconds, is kept within bounds."""
    assert poll_seconds(_events(None, 15000)) == 15
    assert poll_seconds(_events(None, 6000)) == MIN_POLL_SECONDS
    assert poll_seconds(_events(None, 10**9)) == MAX_POLL_SECONDS
    assert poll_seconds(_events(None, "6000")) == DEFAULT_POLL_SECONDS
    assert poll_seconds(_events(None, poll_next=True)) == DEFAULT_POLL_SECONDS


def test_parse_stations() -> None:
    """Good lines become stations; each bad line is skipped with its reason."""
    stations, errors = parse_stations(
        [
            "Willy | https://stream.example/willy.mp3 | 056/5067",
            " Studio Brussel|https://stream.example/stubru.aac|056/5001| https://img.example/stubru.png ",
            "",
            "No id | https://stream.example/x.mp3",
            "Bad URL | ftp://stream.example/x.mp3 | 056/1",
            "Bad id | https://stream.example/x.mp3 | 5067",
            "Twice | https://stream.example/y.mp3 | 056/5067",
            "Bad logo | https://stream.example/z.mp3 | 056/2 | logo.png",
        ]
    )
    assert list(stations) == ["056-5067", "056-5001"]
    willy, stubru = stations.values()
    assert (willy.name, willy.country, willy.rp_id, willy.logo_url) == (
        "Willy",
        "056",
        "5067",
        None,
    )
    assert stubru.name == "Studio Brussel"
    assert stubru.stream_url == "https://stream.example/stubru.aac"
    assert stubru.logo_url == "https://img.example/stubru.png"
    assert len(errors) == 5


def test_split_stream_title() -> None:
    """The title in the stream splits into artist and title when it can."""
    metadata = split_stream_title("NOORDKAAP - Arme Joe")
    assert metadata is not None
    assert (metadata.artist, metadata.title) == ("NOORDKAAP", "Arme Joe")
    plain = split_stream_title("Willy - ")
    assert plain is not None
    assert (plain.artist, plain.title) == (None, "Willy -")
    assert split_stream_title("  ") is None


def test_split_stream_title_station() -> None:
    """A title whose artist is the station names a programme: it stays whole, without an artist."""
    for title, station in (
        ("Studio Brussel - Het Land van Ooit", "VRT Studio Brussel"),
        ("RADIO 2 - De Madammen", "Radio 2 Vlaams-Brabant"),
        ("Willy - Willy's Wereld", "Willy"),
    ):
        metadata = split_stream_title(title, station)
        assert metadata is not None
        assert (metadata.artist, metadata.title) == (None, title)
    # an artist that only starts like the station, or one word of a longer name, is a song
    for title, station in (
        ("Willy DeVille - Spanish Stroll", "Willy"),
        ("MAGIC! - Rude", "Magic Radio"),
        ("fun. - We Are Young", "Fun Radio"),
        ("Radio - Song", "Radio 2 Vlaams-Brabant"),
    ):
        song = split_stream_title(title, station)
        assert song is not None
        assert song.artist == title.split(" - ")[0]
    assert split_stream_title("Studio Brussel - X", "") is not None


# an answer of the search, as JSONP: two groups, the same station in both, and a programme
SEARCH_JSONP = (
    'callback({"responseStatus":"SUCCESS","total":3,"results":{'
    '"1":{"groupID":"DPG","results":{'
    '"1":{"type":"SI","rpId":"5067","serviceName":"Willy","name":"Willy",'
    '"imageUrl":"https://assets.radioplayer.org/056/0565067/600/600/a.png"},'
    '"2":{"type":"OD","rpId":"5067","name":"Willy Class X podcast"}}},'
    '"2":{"groupID":"Other","results":{'
    '"1":{"type":"SI","rpId":"5067","serviceName":"Willy","name":"Willy"},'
    '"2":{"type":"SI","rpId":5010,"serviceName":"","name":"De Tijdloze"},'
    '"3":{"type":"SI","rpId":"x","serviceName":"Broken"}}}}})'
)
SERVICE = {
    "serviceName": "Willy",
    "deleted": False,
    "imageUrl": "https://assets.radioplayer.org/056/0565067/86/48/l45bvtoe.png",
    "streams": [
        {"url": "", "format": "aac"},
        {"url": "https://streams.example/willy/aac?source=radioplayer", "format": "aac"},
        {"url": "https://streams.example/willy/mp3?source=radioplayer", "format": "mp3"},
        {"url": "https://streams.example/willy/aac?source=radioplayer", "format": "aac"},
    ],
}


def test_item_id() -> None:
    """A station id is the country code and the Radioplayer id, with a dash."""
    assert parse_item_id("056-5067") == ("056", "5067")
    assert parse_item_id("56-5067") is None
    assert parse_item_id("056/5067") is None


def test_json_and_jsonp() -> None:
    """Answers come as plain JSON or wrapped in a callback."""
    assert parse_json(' {"a": 1} ') == {"a": 1}
    assert parse_json('callback({"a": [1]});') == {"a": [1]}
    for broken in ("", "callback", "<html>"):
        with pytest.raises(ValueError):  # noqa: PT011 - any parse error will do
            parse_json(broken)


def test_search() -> None:
    """The search gives each station once, without programmes or broken entries."""
    hits = parse_search(parse_json(SEARCH_JSONP), "056")
    assert hits == [
        ("056-5067", "Willy", "https://assets.radioplayer.org/056/0565067/600/600/a.png"),
        ("056-5010", "De Tijdloze", None),
    ]
    assert parse_search({"results": []}, "056") == []
    assert parse_search(None, "056") == []


def test_services() -> None:
    """The live stations are grouped by first letter, without broken or silent entries."""
    answer = [
        live(
            "5067",
            "Willy",
            description="Hits\nall day",
            multimedia=[
                {"url": "https://logo.example/small.png", "width": 288, "height": 162},
                {"url": "https://logo.example/w.png", "width": 600, "height": 600},
                {"url": "", "width": 900, "height": 900},
            ],
        ),
        live("5010", "De Tijdloze", description=""),
        live("138", "10 FM"),
        live("9", "  Écho "),
        live("5067", "Willy again"),
        live("x", "No id"),
        live("6", "Østerlig"),
        live("7", ""),
        live(8, "Acht"),
        live("11", "Silent", liveStreams=[]),
        live("12", "Broken stream", liveStreams=[{"audioStreams": [{"streamSource": {}}]}]),
        "junk",
    ]
    assert parse_services(answer, "056") == {
        "A": [("056-8", "Acht", None, None)],
        "D": [("056-5010", "De Tijdloze", None, None)],
        "E": [("056-9", "Écho", None, None)],
        "W": [("056-5067", "Willy", "https://logo.example/w.png", "Hits all day")],
        "Ø": [("056-6", "Østerlig", None, None)],
        "#": [("056-138", "10 FM", None, None)],
    }
    assert parse_services(None, "056") == {}
    assert parse_services({"error": "busy"}, "056") == {}
    assert station_prefix("Radio 1") == "RA"
    assert station_prefix("Écho") == "EC"
    assert station_prefix("A/B") == "A_"
    assert station_prefix("X") == "X"
    assert service_languages(answer) == []


def test_service_languages() -> None:
    """The languages of the listed stations, most used first; none when one lacks it."""
    answer = [
        live("1", "Un", "fr"),
        live("2", "Twee", "NL"),
        # the language its links and logos give most
        live(
            "3",
            "Drie",
            "nl",
            multimedia=[
                {"url": "https://logo.example/3.png", "language": "nl"},
                {"url": "https://logo.example/3-wide.png", "language": "nl"},
            ],
            links=[{"language": "fr"}],
        ),
        # not listed, so not counted: a duplicate, no id, no name, no stream
        live("1", "Un again", "de"),
        live("x", "No id", "de"),
        live("9", "", "de"),
        live("10", "Silent", "de", liveStreams=[]),
        "junk",
    ]
    assert service_languages(answer) == ["nl", "fr"]
    assert parse_services(answer, "056", "nl") == {
        "D": [("056-3", "Drie", "https://logo.example/3.png", None)],
        "T": [("056-2", "Twee", None, None)],
    }
    assert parse_services(answer, "056", "de") == {}
    assert service_languages([live("1", "X")]) == []
    assert service_languages(None) == []
    # a value that is no language code (it would split the path) counts as none
    for odd in ("fr-be", "fr/be", "#", "f"):
        assert service_languages([*answer, live("4", "Vier", odd)]) == []


def test_station() -> None:
    """A live station gives its name, largest logo and streams, the highest bit rate first."""

    def stream(url: str, rate: Any) -> dict[str, Any]:
        return {"streamSource": {"url": url}, "bitRate": {"target": rate}}

    streams = [
        {"audioStreams": [stream("https://s.example/64.aac", 64000), stream("", 320000)]},
        {"audioStreams": [stream("https://s.example/128.mp3", 128000), "junk"]},
        {"audioStreams": [stream("https://s.example/hls.m3u8", None)]},
        {"audioStreams": [stream("https://s.example/128.mp3", 128000)]},
        {"audioStreams": [stream("https://s.example/64-car.aac", 64000)]},
        "junk",
    ]
    logo = {"url": "https://logo.example/n.png", "width": 600, "height": 600}
    answer = [
        live("1", "Other"),
        live("134", "Radio Nova", liveStreams=streams, multimedia=[logo]),
    ]
    assert parse_station(answer, "134") == (
        "Radio Nova",
        "https://logo.example/n.png",
        [
            "https://s.example/128.mp3",
            "https://s.example/64.aac",
            "https://s.example/64-car.aac",
            "https://s.example/hls.m3u8",
        ],
    )
    assert parse_station(answer, "1") == ("Other", None, ["https://streams.example/1.mp3"])
    assert parse_station([live("2", "Silent", liveStreams=[])], "2") == ("Silent", None, [])
    assert parse_station(answer, "999") is None
    assert parse_station([live("3", "")], "3") is None
    assert parse_station([], "1") is None
    assert parse_station(None, "1") is None


def test_service() -> None:
    """The old directory gives the name, the logo and the streams as they are, each once."""
    assert parse_service(SERVICE) == (
        "Willy",
        SERVICE["imageUrl"],
        [
            "https://streams.example/willy/aac?source=radioplayer",
            "https://streams.example/willy/mp3?source=radioplayer",
        ],
    )
    assert parse_service({**SERVICE, "streams": []}) == ("Willy", SERVICE["imageUrl"], [])
    assert parse_service({**SERVICE, "deleted": True}) is None
    assert parse_service({"message": "Forbidden"}) is None
    assert parse_service(None) is None


@pytest.mark.parametrize(
    ("timezone", "locale", "countries"),
    [
        # Music Assistant has no nl_BE: a Belgian server has nl_NL or fr_FR
        ("Europe/Brussels", "nl_NL", ["056"]),
        ("Europe/Brussels", "fr_FR", ["056"]),
        ("Europe/Vienna", "de_DE", ["040"]),
        ("America/Toronto", "en_US", ["124"]),
        # a container without a time zone: the language decides
        ("UTC", "en_GB", ["826"]),
        ("UTC", "fr_FR", ["250"]),
        ("UTC", "nl_NL", []),
        ("Asia/Tokyo", "en_US", []),
        ("UTC", "en", []),
    ],
)
def test_default_countries(timezone: str, locale: str, countries: list[str]) -> None:
    """The default country is the one of the server, when Radioplayer runs there."""
    assert default_countries(timezone, locale) == countries


def test_song_times() -> None:
    """A song with a start and a stop time carries its length and how far it is."""
    metadata = parse_now_playing(_events(_song()), START + 10.4)
    assert metadata is not None
    assert metadata.duration == STOP - START
    assert metadata.elapsed_time == 10
    # whole seconds, the rest sits in the time of the update
    assert metadata.elapsed_time_last_updated == pytest.approx(START + 10)


def test_song_times_clamped() -> None:
    """Before the start the song is at 0, and in the grace after the stop at its end."""
    early = parse_now_playing(_events(_song()), START - 5)
    late = parse_now_playing(_events(_song()), STOP + 10)
    assert early is not None
    assert late is not None
    # never 0: servers 2.7 and 2.8 take that for no time
    assert early.elapsed_time == 1
    assert early.elapsed_time_last_updated == START - 5 + 1
    assert late.elapsed_time == late.duration == STOP - START


def test_song_held_after_stop() -> None:
    """The song stays, with its times, until the grace after its stop is over."""
    held = parse_now_playing(_events(_song()), STOP + STALE_AFTER_SECONDS)
    assert held is not None
    assert (held.title, held.elapsed_time) == ("Arme Joe", STOP - START)
    assert parse_now_playing(_events(_song()), STOP + STALE_AFTER_SECONDS + 1) is None


@pytest.mark.parametrize(
    "times",
    [
        {"startTime": ""},
        {"stopTime": ""},
        {"stopTime": str(START)},
        {"stopTime": str(START - 1)},
        {"startTime": "nan"},
        {"stopTime": "inf"},
    ],
)
def test_song_without_usable_times(times: dict[str, str]) -> None:
    """A feed without times, or with a stop before the start, shows no progress."""
    metadata = parse_now_playing(_events({**_song(), **times}), START + 10)
    assert metadata is not None
    assert metadata.title == "Arme Joe"
    assert (metadata.duration, metadata.elapsed_time, metadata.elapsed_time_last_updated) == (
        None,
        None,
        None,
    )


def test_old_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """Models of Music Assistant 2.6 (only a duration) get exactly what version 0.5.2 sent."""

    @dataclass
    class OldStreamMetadata:
        """StreamMetadata of music_assistant_models 1.1.47."""

        title: str
        artist: str | None = None
        album: str | None = None
        image_url: str | None = None
        duration: int | None = None
        uri: str | None = None

    monkeypatch.setattr(helpers, "StreamMetadata", OldStreamMetadata)
    monkeypatch.setattr(helpers, "HAS_SONG_TIMES", helpers.has_song_times(OldStreamMetadata))
    song = parse_now_playing(_events({**_song(), "serviceDescription": "Slogan"}), START + 10)
    between = parse_now_playing(_events(BETWEEN_SONGS), START)
    assert song is not None
    assert between is not None
    assert vars(song) == vars(
        OldStreamMetadata(title="Arme Joe", artist="NOORDKAAP", image_url=COVER)
    )
    assert vars(between) == vars(OldStreamMetadata(title="Willy", image_url=LOGO))
    shown = OldStreamMetadata(title="x")
    copy_song_times(song, shown)  # type: ignore[arg-type]
    assert shown == OldStreamMetadata(title="x")


def _timed(now: float, start: float = START) -> StreamMetadata:
    """Return the song as parsed at a time, with the start given."""
    metadata = parse_now_playing(
        _events({**_song(), "startTime": str(start), "stopTime": str(start + STOP - START)}), now
    )
    assert metadata is not None
    return metadata


def test_song_times_changed() -> None:
    """Times are rewritten for a song played again and for a first set, never for a held song."""
    shown = _timed(START + 10)
    # the same song a tick later, and held after its end: nothing to rewrite
    assert not song_times_changed(shown, _timed(START + 15))
    assert not song_times_changed(_timed(STOP), _timed(STOP + 5))
    # the song again with a new start, while the old one is held
    assert song_times_changed(_timed(STOP), _timed(STOP + 8, STOP + 5))
    # shown without times, new with
    assert song_times_changed(StreamMetadata(title="Arme Joe"), shown)
    # new without times
    assert not song_times_changed(shown, StreamMetadata(title="Arme Joe"))


def test_song_times_ahead_of_the_start() -> None:
    """A feed ahead of the start of the song does not rewrite the times on every update."""
    assert not song_times_changed(_timed(START - 10), _timed(START - 5))


def _recorded(name: str) -> list[helpers.Item]:
    """Return the timed songs of a recorded feed: the answers in order, as the provider reads them."""
    path = Path(__file__).parent / "feeds" / f"{name}.json"
    answers = json.loads(path.read_text(encoding="utf-8"))["feed"]
    return helpers.timed_items({"results": {"previous": [a["now"] for a in answers]}})


def test_placeholder_lengths() -> None:
    """Nearly every song of one length is a placeholder; real lengths and few songs are not."""
    assert helpers.placeholder_lengths(_recorded("bruce_1215"))
    assert helpers.placeholder_lengths(_recorded("fmgold_1215"))
    nostalgie = [helpers.Item(n * 240, n * 240 + 240, f"T{n}", "A", None) for n in range(5)]
    assert helpers.placeholder_lengths(nostalgie)
    for name in ("tijdloze", "beat"):
        answer = json.loads((Path(__file__).parent / "feeds" / f"{name}.json").read_text("utf-8"))
        assert not helpers.placeholder_lengths(helpers.timed_items(answer))
    varied = [helpers.Item(0, 200 + n * 7, f"T{n}", "A", None) for n in range(5)]
    assert not helpers.placeholder_lengths(varied)
    assert not helpers.placeholder_lengths(nostalgie[:2])


def test_control_characters_are_no_title() -> None:
    """An advert marker of one control character is no song; line breaks stay."""
    assert helpers._text("\u0004") == ""  # noqa: SLF001
    assert helpers._text(" a\nb\u0085 ") == "a\nb"  # noqa: SLF001
    ad = {
        "song": True,
        "name": "\u0004",
        "artistName": "Uw reclame",
        "startTime": "1",
        "stopTime": "181",
    }
    assert helpers.timed_item(ad) is None
