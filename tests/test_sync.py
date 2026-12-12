"""Tests of the decision which song to show, with real answers of the feed."""

import json
from pathlib import Path
from typing import Any

import pytest
from music_assistant_models.enums import StreamType
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.controllers.streams.constants import STREAMDETAILS_INBAND_TITLE_KEY
from radioplayer import helpers, sync
from radioplayer.helpers import Item, timed_items
from radioplayer.sync import Flip, Held, Session, names_item, shown_item

FEEDS = Path(__file__).parent / "feeds"
# De Tijdloze: Madcon from 1796764217 to 1796764431, Tubeway Army up to 1796764746
MADCON = 1796764217
TUBEWAY = 1796764431
IN_TUBEWAY = "TUBEWAY ARMY - Are 'friends' electric?"
IN_MADCON = "MADCON - Beggin"


def _feed(name: str) -> dict[str, Any]:
    """Return a real answer of the feed."""
    answer = json.loads((FEEDS / f"{name}.json").read_text(encoding="utf-8"))
    assert isinstance(answer, dict)
    return answer


@pytest.fixture
def songs() -> list[Item]:
    """Return the timed songs of the Tijdloze answer."""
    return timed_items(_feed("tijdloze"))


def _meta(held: Held, now: float) -> StreamMetadata:
    """Return the metadata of what is shown."""
    shown = sync.metadata_of(held, now)
    assert shown is not None
    return shown


def _item(title: str, artist: str = "ARTIST", start: float = 0, stop: float = 200) -> Item:
    return Item(start, stop, title, artist, None)


def test_timed_items(songs: list[Item]) -> None:
    """The songs come oldest first, each once; a now without times or song adds none."""
    starts = [item.start for item in songs]
    assert starts == sorted(set(starts))
    assert (songs[-1].title, songs[-1].duration) == ("Are 'friends' electric?", 315)
    beat = timed_items(_feed("beat"))
    # the answer has a station item as now, and a jingle that overlaps the next song
    assert beat[-1].title == "Beat XMAS Sounders"
    assert timed_items(None) == []
    assert timed_items({"results": {"now": {"song": True, "name": "No times"}}}) == []


@pytest.mark.parametrize(
    ("item", "text", "named"),
    [
        (_item("Beggin", "MADCON"), "MADCON - Beggin", True),
        # the order and the other words do not matter
        (_item("Beggin", "MADCON"), "Beggin (Madcon) [Radio Edit]", True),
        (
            _item("Peace On Earth", "BING CROSBY and DAVID BOWIE"),
            "Bing Crosby & David Bowie - Peace On Earth",
            True,
        ),
        (_item("Zou ik", "BRÉEL"), "breel - zou ik", True),
        # accents on either side, and punctuation
        (
            _item("Who am I (what's my name)?", "SNOOP DOGGY DOGG"),
            "Snoop Doggy Dogg - Who am I whats my name",
            True,
        ),
        # an advert, an id and a station name name no song
        (_item("Beggin", "MADCON"), "Advert - Go to the shop now", False),
        (_item("Beggin", "MADCON"), "17537 - 15706", False),
        (_item("Beggin", "MADCON"), "De Tijdloze", False),
        # the artist is needed too
        (_item("Beggin", "MADCON"), "Frankie Valli - Beggin", False),
        # a short title is found in more texts than it names
        (_item("Go", "MADCON"), "Another - Go", False),
        (_item("Go", "MADCON"), "Madcon - Go", True),
        (_item("Go", ""), "Madcon - Go", False),
        (_item("Beggin", ""), "Madcon - Beggin", True),
    ],
)
def test_names_item(item: Item, text: str, named: bool) -> None:  # noqa: FBT001
    """A title of the stream names a song when both its title and its artist are in it."""
    assert names_item(item, text) is named


def test_flip_shows_the_heard_song(songs: list[Item]) -> None:
    """A flip that names the song shows it with a bar that starts at the flip."""
    flip = Flip(IN_TUBEWAY, TUBEWAY + 40)
    held = shown_item(songs, [flip], None, TUBEWAY + 45, 20)
    assert held is not None
    assert held.item == songs[-1]
    assert (held.heard, held.icy) == (TUBEWAY + 40, True)
    shown = _meta(held, TUBEWAY + 45)
    assert shown.artist == "TUBEWAY ARMY"
    assert (shown.duration, shown.elapsed_time) == (315, 5)
    assert shown.elapsed_time_last_updated == TUBEWAY + 45
    # the cover of the feed is shown
    assert shown.image_url is not None
    assert "/coverArt/" in shown.image_url
    # a song waits for its end and a margin, then the feed's own item or the station shows
    held = shown_item(songs, [flip], held, TUBEWAY + 40 + 315 + 5, 20)
    assert held is not None
    assert held.icy
    assert shown_item(songs, [flip], held, TUBEWAY + 40 + 315 + 11, 20) is None


def test_tune_in_has_no_bar(songs: list[Item]) -> None:
    """The first title of a stream is the song playing, not its start: no bar until a real flip."""
    first = Flip(IN_MADCON, MADCON + 100, first=True)
    held = shown_item(songs, [first], None, MADCON + 101, 20)
    assert held is not None
    assert (held.item, held.heard) == (songs[-2], None)
    shown = _meta(held, MADCON + 101)
    assert (shown.title, shown.duration, shown.elapsed_time) == ("Beggin", None, None)
    # the next song's flip is a boundary: a bar from it
    held = shown_item(songs, [first, Flip(IN_TUBEWAY, TUBEWAY + 8)], held, TUBEWAY + 9, 20)
    assert held is not None
    assert (held.item, held.heard) == (songs[-1], TUBEWAY + 8)


def test_flip_rules(songs: list[Item]) -> None:
    """A flip names a song only when it came 3 to 150 s after its start."""
    # a flip outside the bounds names nothing: only the clock shows a song
    for at in (2, 151):
        held = shown_item(songs, [Flip(IN_TUBEWAY, TUBEWAY + at)], None, TUBEWAY + at + 1, 20)
        assert held is not None
        assert not held.icy
    # two songs named by the title: the latest that started before the flip
    twice = [
        *songs,
        Item(TUBEWAY + 100, TUBEWAY + 400, "Are 'friends' electric?", "TUBEWAY ARMY", None),
    ]
    held = shown_item(twice, [Flip(IN_TUBEWAY, TUBEWAY + 120)], None, TUBEWAY + 121, 20)
    assert held is not None
    assert held.item == twice[-1]


def test_rotation_keeps_the_bar(songs: list[Item]) -> None:
    """The stream names the song, the station, the song again: the bar does not restart."""
    flips = [
        Flip(IN_TUBEWAY, TUBEWAY + 40),
        Flip("De Tijdloze", TUBEWAY + 60),
        Flip(IN_TUBEWAY, TUBEWAY + 80),
    ]
    held = shown_item(songs, flips[:1], None, TUBEWAY + 41, 20)
    # (the time of the call, the flips heard by then): the song, the station, the song again
    for at, heard in ((61, 2), (81, 3), (90, 3)):
        held = shown_item(songs, flips[:heard], held, TUBEWAY + at, 20)
        assert held is not None
        assert held.heard == TUBEWAY + 40
    # the station's name is no song and never shown while the song is held
    assert held is not None
    assert held.text is None
    # an earlier song named late does not step back
    stale = [*flips, Flip(IN_MADCON, TUBEWAY + 95)]
    assert shown_item(songs, stale, held, TUBEWAY + 96, 20) == held


def test_late_listing_keeps_the_flip_time() -> None:
    """A flip before the feed lists the song names it later, with the time of the flip."""
    flip = Flip("Haddaway - What is love", 1796762977 + 40)
    assert shown_item([], [flip], None, 1796762977 + 55, 20) is None
    listed = [i for i in timed_items(_feed("beat")) if i.title == "What is love"]
    held = shown_item(listed, [flip], None, 1796762977 + 60, 20)
    assert held is not None
    assert held.heard == flip.time


def test_unproven_station_follows_the_clock(songs: list[Item]) -> None:
    """Without a flip the song that played 20 s ago is shown, without a bar, never earlier."""
    held = shown_item(songs, [], None, TUBEWAY + 10, 20)
    assert held is not None
    assert (held.item, held.heard, held.icy) == (songs[-2], None, False)
    assert _meta(held, TUBEWAY + 10).elapsed_time is None
    held = shown_item(songs, [], held, TUBEWAY + 21, 20)
    assert held is not None
    assert held.item == songs[-1]
    # the feed then lists less (a feed that is behind): nothing steps back
    assert shown_item(songs[:-1], [], held, TUBEWAY + 30, 20) is None
    # a clock that runs back (a jitter of the delay) keeps the song shown
    assert shown_item(songs, [], held, TUBEWAY + 10, 20) == held
    # between songs nothing is shown: the station or the feed's own item
    assert shown_item(songs, [], None, TUBEWAY + 315 + 20, 20) is None


def test_clock_path_becomes_flip_path(songs: list[Item]) -> None:
    """The moment a flip names the song, the clock's song is replaced with its bar."""
    held = shown_item(songs, [], None, TUBEWAY + 30, 20)
    assert held is not None
    assert held.icy is False
    flip = Flip(IN_TUBEWAY, TUBEWAY + 35)
    held = shown_item(songs, [flip], held, TUBEWAY + 36, 20)
    assert held is not None
    assert (held.item, held.heard, held.icy) == (songs[-1], TUBEWAY + 35, True)


def test_hls_delay() -> None:
    """A stream of HLS is as far behind as the server starts behind the edge, plus the edge."""

    def delay(data: dict[str, Any] | None, path: str = "https://x.example/a.mp3") -> float:
        kind = StreamType.HLS if path.endswith("#hls") else StreamType.HTTP
        details: Any = type("Details", (), {"data": data, "path": path, "stream_type": kind})()
        return sync.delay_of(details)

    assert delay({}) == sync.DEFAULT_DELAY_SECONDS
    assert delay({"hls_start_seconds": None}) == 23 + sync.HLS_EDGE_SECONDS
    assert delay({"hls_start_seconds": 30}) == 30 + sync.HLS_EDGE_SECONDS
    assert delay({"hls_start_seconds": 0}) == sync.HLS_EDGE_SECONDS
    assert delay({}, "https://x.example/live.m3u8?a=b") == 23 + sync.HLS_EDGE_SECONDS
    assert delay({}, "https://x.example/live#hls") == 23 + sync.HLS_EDGE_SECONDS
    # shown at now minus that, still without a bar
    songs = timed_items(_feed("tijdloze"))
    held = shown_item(songs, [], None, TUBEWAY + 40, 23 + sync.HLS_EDGE_SECONDS)
    assert held is not None
    assert (held.item, held.heard) == (songs[-2], None)


def test_text_of_a_title_on_a_proven_station(songs: list[Item]) -> None:
    """On a station whose titles name songs, a title that names none is shown as it is."""
    flip = Flip(IN_TUBEWAY, TUBEWAY + 40)
    held = shown_item(songs, [flip], None, TUBEWAY + 41, 20)
    other = Flip("Some Artist - Not Listed Yet", TUBEWAY + 330)
    after = shown_item(songs, [flip, other], held, TUBEWAY + 370, 20, proven=True)
    assert after is not None
    assert (after.item, after.text) == (None, "Some Artist - Not Listed Yet")
    shown = _meta(after, TUBEWAY + 370)
    assert (shown.artist, shown.title, shown.image_url) == ("Some Artist", "Not Listed Yet", None)
    # an unproven station keeps what the clock shows
    assert shown_item(songs, [flip, other], held, TUBEWAY + 370, 20) is None


def _data(*titles: tuple[float, float, str], now: str | None = None) -> dict[str, Any]:
    """Return stream data with waiting titles and the title that is applied."""
    data: dict[str, Any] = {sync.PENDING_TITLES_KEY: list(titles)}
    if now is not None:
        data[STREAMDETAILS_INBAND_TITLE_KEY] = now
    return data


def test_observe_flips() -> None:
    """A flip counts when its title waited in the server's list and was not a timeout."""
    session = Session()
    # the first title of a stream is the tune-in, whatever the list said
    session.observe(_data(now="A - One"), 0, 1000, 500)
    assert session.flips == [Flip("A - One", 1000, first=True)]
    # a title waits in the list, then plays
    session.observe(_data((30, 510, "B - Two")), 2, 1002, 502)
    session.observe(_data(now="B - Two"), 30, 1030, 530)
    assert session.flips[-1] == Flip("B - Two", 1030)
    # a title the list never held: not a flip
    session.observe(_data(now="C - Three"), 31, 1031, 531)
    assert len(session.flips) == 2
    # a title that was applied after the wait for its position: not a flip
    session.observe(_data((90, 532, "D - Four")), 32, 1032, 532)
    session.observe(_data(now="D - Four"), 33, 1033, 532 + sync.MAX_TITLE_LEAD_SECONDS - 4)
    assert len(session.flips) == 2
    # the same title again is no flip
    session.observe(_data((40, 600, "D - Four")), 34, 1034, 601)
    session.observe(_data(now="D - Four"), 40, 1040, 610)
    assert len(session.flips) == 2


def test_add_feed_keeps_the_timeline_and_forgets_old_flips() -> None:
    """The timeline keeps the last ten songs; a flip that named nothing is forgotten after 180 s."""
    session = Session()
    session.flips = [Flip("x", 0), Flip("y", 500)]
    session.add_feed(_feed("beat"), 600)
    assert [f.title for f in session.flips] == ["y"]
    assert len(session.timeline) <= sync.TIMELINE_SIZE
    assert max(session.timeline) == 1796764282
    session.add_feed({"results": {}}, 600)
    assert len(session.timeline) <= sync.TIMELINE_SIZE


def test_station_item_of_the_feed() -> None:
    """A feed whose now is a station item shows it when no song is shown, never a song twice."""
    shown = helpers.parse_now_playing(_feed("beat"), 1796764300, songs=False)
    assert shown is not None
    assert (shown.title, shown.artist) == ("Beat", None)
    # a feed whose now is a song shows nothing of it when songs are left out
    assert helpers.parse_now_playing(_feed("tijdloze"), TUBEWAY + 5, songs=False) is None


def test_names_item_artist_word() -> None:
    """The word of the artist that must be in the text is a telling one, not a stopword."""
    beat = _item("Xmas Sounders", "THE BEAT XMAS")
    assert names_item(beat, "Beat - Xmas Sounders")
    assert not names_item(beat, "The Pogues - Xmas Sounders")
    weeknd = _item("Blinding Lights", "The Weeknd")
    assert names_item(weeknd, "Weeknd - Blinding Lights")
    assert not names_item(weeknd, "The Pogues - Blinding Lights")
    # an artist of short words only needs the longest
    assert names_item(_item("Sunshine", "DJ MC"), "Dj mc - Sunshine")
    assert not names_item(_item("Sunshine", "DJ MC"), "Other - Sunshine")


def test_tune_in_is_released_near_the_end() -> None:
    """A song heard from its middle is held to the feed's end plus a minute, not a whole song."""
    song = Item(1000, 1360, "Long Song", "ART", None)
    flip = Flip("ART - Long Song", 1120, first=True)
    held = shown_item([song], [flip], None, 1121, 20)
    assert held is not None
    assert held.until == 1360 + sync.TUNE_IN_RELEASE_SECONDS + sync.HOLD_EXTRA_SECONDS
    # the next title names nothing: the song is released then, not at flip + duration
    assert shown_item([song], [flip], held, 1431, 20) is None
    # a real flip keeps the whole song
    real = shown_item([song], [Flip("ART - Long Song", 1010)], None, 1011, 20)
    assert real is not None
    assert real.until == 1010 + 360 + sync.HOLD_EXTRA_SECONDS


def test_tune_in_on_an_old_song() -> None:
    """A first title that names a song that started over 150 s ago names nothing."""
    song = Item(1000, 1400, "Long Song", "ART", None)
    flip = Flip("ART - Long Song", 1200, first=True)
    held = shown_item([song], [flip], None, 1201, 20)
    assert held is not None
    assert not held.icy


def test_jingle_inside_a_song() -> None:
    """A jingle the feed lists inside a song does not replace the song, or end it."""
    song = Item(1000, 1200, "Song", "ARTIST", None)
    jingle = Item(1100, 1115, "Beat XMAS Sounders", "THE BEAT XMAS", None)
    held = shown_item([song], [], None, 1090 + 20, 20)
    assert held is not None
    for behind in (1105, 1120, 1150):
        again = shown_item([song, jingle], [], held, behind + 20, 20)
        assert again == held
    # the jingle of the recorded answer overlaps the start of the next song the same way
    beat = timed_items(_feed("beat"))
    first = shown_item(beat, [], None, 1796762780 + 20, 20)
    assert first is not None
    assert first.item is not None
    assert first.item.title == "Bass Persuades"


def test_restarted_ignores_jitter() -> None:
    """The position jitters by a second and drops on a pause; only a start over resets."""
    session = Session(last_elapsed=100)
    assert not session.restarted(99)
    assert not session.restarted(92)
    assert session.restarted(60)
    assert Session(last_elapsed=12).restarted(1)
    assert not Session(last_elapsed=4).restarted(1)


def test_replay_keeps_the_old_title_out_of_the_flips() -> None:
    """The server keeps the title across a new buffer: it is no flip, and the next is a tune-in."""
    data = {STREAMDETAILS_INBAND_TITLE_KEY: "OLD - Song of before"}
    session = Session.start(data)
    session.observe(data, 0, 1000, 500)
    assert session.flips == []
    # the first title of the new buffer arrives in the first seconds: no bar
    new = _data(now="NOORDKAAP - Beggin")
    session.observe(new, 5, 1005, 505)
    assert session.flips == [Flip("NOORDKAAP - Beggin", 1005, first=True)]
    # after that a title needs the list
    session.observe(_data(now="X - Y"), 40, 1040, 540)
    assert len(session.flips) == 1


def test_hls_records_no_flips() -> None:
    """A stream that gets no bar never takes a title for a flip."""
    session = Session()
    session.observe(_data(now="A - One"), 0, 1000, 500, record=False)
    session.observe(_data((30, 510, "B - Two")), 2, 1002, 502, record=False)
    session.observe(_data(now="B - Two"), 30, 1030, 530, record=False)
    assert session.flips == []
    assert session.last_inband == "B - Two"


def test_hls_flip_bar_follows_the_segment_length() -> None:
    """A flip takes the bar of its stream; HLS flips of long segments get none."""
    session = Session()
    session.observe(_data(now="A - One"), 0, 1000, 500, bar=False)
    session.observe(_data((30, 510, "MADCON - Beggin")), 2, 1002, 502, bar=False)
    session.observe(_data(now="MADCON - Beggin"), 30, 1030, 530, bar=False)
    assert [(f.title, f.first, f.bar) for f in session.flips] == [
        ("A - One", True, False),
        ("MADCON - Beggin", False, False),
    ]
    two = Item(1000, 1230, "Beggin", "MADCON", None)
    held = shown_item([two], session.flips[1:], None, 1031, 20)
    assert held is not None
    assert (held.item, held.heard, held.icy) == (two, None, True)
    # the same flip on a stream with a bar starts it at the flip
    held = shown_item([two], [Flip("MADCON - Beggin", 1030)], None, 1031, 20)
    assert held is not None
    assert held.heard == 1030
    # the tune-in cap is unchanged by the bar
    first = Flip("MADCON - Beggin", 1100, first=True, bar=False)
    first_held = shown_item([two], [first], None, 1101, 20)
    assert first_held is not None
    assert first_held.heard is None
    assert first_held.until == two.stop + sync.TUNE_IN_RELEASE_SECONDS + sync.HOLD_EXTRA_SECONDS


def test_overlapping_songs_switch_on_time() -> None:
    """A song that starts before the shown one ends, and runs on, is shown from its start."""
    beat = timed_items(_feed("beat"))
    run = next(i for i in beat if i.title == "We run the night")
    housewife = next(i for i in beat if i.title == "Housewife")
    assert housewife.start < run.stop
    held = shown_item(beat, [], None, run.start + 100 + 20, 20)
    assert held is not None
    assert held.item == run
    at = housewife.start + 1
    switched = shown_item(beat, [], held, at + 20, 20)
    assert switched is not None
    assert switched.item == housewife


def test_heard_song_overrides_the_clock() -> None:
    """The clock is a guess: a flip naming the song before the one it shows wins."""
    first = Item(1000, 1100, "First", "ART", None)
    second = Item(1100, 1300, "Second", "ART", None)
    held = shown_item([first, second], [], None, 1130, 20)
    assert held is not None
    assert held.item == second
    flip = Flip("ART - First", 1131, first=True)
    heard = shown_item([first, second], [flip], held, 1132, 20)
    assert heard is not None
    assert (heard.item, heard.icy) == (first, True)


def test_first_accepted_title_is_the_tune_in() -> None:
    """The first title taken as a flip has no bar, also when it comes late."""
    session = Session.start({STREAMDETAILS_INBAND_TITLE_KEY: "OLD - Before"})
    session.observe(_data((60, 500, "NEW - One")), 20, 1020, 520)
    session.observe(_data(now="NEW - One"), 60, 1060, 560)
    session.observe(_data((100, 561, "NEW - Two")), 61, 1061, 561)
    session.observe(_data(now="NEW - Two"), 100, 1100, 600)
    assert [f.first for f in session.flips] == [True, False]


def test_old_flip_does_not_return_after_the_hold() -> None:
    """On a proven station, a song the clock chose after a hold is not replaced by an old flip."""
    s1 = Item(1000, 1200, "Song One", "ART", None)
    s2 = Item(1200, 1500, "Song Two", "ART", None)
    jingle = Item(1300, 1315, "Jingle", "STATION", None)
    flip = Flip("ART - Song One", 1010)
    held = shown_item([s1], [flip], None, 1011, 20, proven=True)
    # the hold ends at 1210; the clock then shows song two, while the old flip is still kept
    timeline = [s1, s2, jingle]
    held = shown_item(timeline, [flip], held, 1230, 20, proven=True)
    assert held is not None
    assert (held.item, held.icy) == (s2, False)
    for now in (1325, 1340):
        assert shown_item(timeline, [flip], held, now, 20, proven=True) == held


AD_NOW = 1_000_000.0


def _ad_flip(start: str, seconds: float, time: float = AD_NOW) -> Flip:
    title = sync.ad_title(start, seconds)
    return Flip(title, time, ad_seconds=sync.ad_of(title))


def test_ad_title() -> None:
    """The sentinel carries the start and the rounded seconds; other titles are no ads."""
    assert sync.AD_TITLE_PREFIX == "\u2063radioplayer-ad:"
    title = sync.ad_title("1797081408.95:x", 14.5)
    assert sync.ad_of(title) == 14.0
    assert sync.ad_of(sync.ad_title("1", 0)) == 0.0
    assert sync.ad_of(sync.AD_TITLE_PREFIX + "garbage") == 0.0
    assert sync.ad_of("Band - Song") is None
    assert sync.ad_of(None) is None


def test_ad_shown_on_an_unproven_station() -> None:
    """An ad shows from its flip for its length plus a margin, without sentinel text or artist."""
    ad = StreamMetadata(title="Reclame", image_url="logo")
    flips = [_ad_flip("1", 30)]
    held = shown_item([], flips, None, AD_NOW + 5, 20)
    assert held is not None
    assert (held.ad, held.item, held.flip_time, held.prev) == (True, None, AD_NOW, None)
    assert sync.metadata_of(held, AD_NOW + 5, ad) is ad
    assert shown_item([], flips, held, AD_NOW + 39, 20) is not None
    assert shown_item([], flips, held, AD_NOW + 41, 20) is None
    # an ad of unknown length holds TEXT_SECONDS plus the margin
    unknown = [_ad_flip("2", 0)]
    assert shown_item([], unknown, None, AD_NOW + 69, 20) is not None
    assert shown_item([], unknown, None, AD_NOW + 71, 20) is None
    # an ad never proves a station
    assert not (held.icy and held.item is not None)


def test_ad_ends_only_on_a_song() -> None:
    """A station title inside the window keeps the ad; a title that names a song ends it."""
    song = _item("Song", "Band", AD_NOW + 10, AD_NOW + 300)
    station = Flip("Beach Radio", AD_NOW + 3)
    flips = [_ad_flip("1", 60), station]
    held = shown_item([song], flips, None, AD_NOW + 8, 20, proven=True)
    assert held is not None
    assert held.ad
    named = Flip("Band - Song", AD_NOW + 20)
    after = shown_item([song], [*flips, named], held, AD_NOW + 21, 20, proven=True)
    assert after is not None
    assert after.item == song
    assert not after.ad
    assert after.heard == AD_NOW + 20


def test_equal_ads_in_a_row_are_two_flips() -> None:
    """Two ads of one length with other starts are two titles: the screen lasts both."""
    session = Session()
    first, second = sync.ad_title("100", 15), sync.ad_title("116", 15)
    assert first != second
    session.observe(_data(now="Band - Song"), 0, AD_NOW - 50, 500)
    session.observe(_data((15, 510, first)), 2, AD_NOW - 2, 502)
    session.observe(_data(now=first), 15, AD_NOW, 515)
    session.observe(_data((15, 520, second)), 16, AD_NOW + 1, 516)
    session.observe(_data(now=second), 31, AD_NOW + 16, 531)
    assert [f.ad_seconds for f in session.flips] == [None, 15.0, 15.0]
    held = shown_item([], session.flips[:2], None, AD_NOW + 10, 20)
    assert held is not None
    assert held.flip_time == AD_NOW
    # the first ad ended at +25; the second keeps the screen
    later = shown_item([], session.flips, held, AD_NOW + 30, 20)
    assert later is not None
    assert later.ad
    assert later.flip_time == AD_NOW + 16
    assert shown_item([], session.flips, later, AD_NOW + 42, 20) is None


def test_after_an_ad_the_song_from_before_is_not_shown_again(songs: list[Item]) -> None:
    """A song hold running when an ad starts gives way to the ad, and stays gone after it."""
    flip = Flip(IN_TUBEWAY, TUBEWAY + 40)
    song = shown_item(songs, [flip], None, TUBEWAY + 41, 20)
    assert song is not None
    assert song.item is not None
    ad = _ad_flip("1", 20, TUBEWAY + 100)
    flips = [flip, ad]
    held = shown_item(songs, flips, song, TUBEWAY + 105, 20, proven=True)
    assert held is not None
    assert held.ad
    assert held.prev == song.item
    # a second ad takes over and keeps what was before the first
    flips.append(_ad_flip("2", 20, TUBEWAY + 115))
    again = shown_item(songs, flips, held, TUBEWAY + 120, 20, proven=True)
    assert again is not None
    assert again.ad
    assert again.prev == song.item
    # expired: no sentinel text, no song from before the ad, never a bar
    over = shown_item(songs, flips, again, TUBEWAY + 150, 20, proven=True)
    assert over is None
    # the provider keeps the ad as held while nothing is returned
    assert shown_item(songs, flips, again, TUBEWAY + 151, 20, proven=True) is None


def test_ad_without_a_song_before_it_goes_back_to_the_clock(songs: list[Item]) -> None:
    """With nothing shown before the ad, the clock shows the song that plays after it."""
    ad = _ad_flip("1", 20, TUBEWAY + 100)
    held = shown_item(songs, [ad], None, TUBEWAY + 105, 20)
    assert held is not None
    assert held.ad
    assert held.prev is None
    after = shown_item(songs, [ad], held, TUBEWAY + 135, 20)
    assert after is not None
    assert after.item is not None
    assert not after.icy


def test_an_older_ad_does_not_come_back() -> None:
    """Once the newest ad is over, an older ad of unknown length is not shown again."""
    flips = [_ad_flip("1", 0), _ad_flip("2", 15, AD_NOW + 40)]
    assert shown_item([], flips, None, AD_NOW + 50, 20) is not None
    assert shown_item([], flips, None, AD_NOW + 66, 20) is None


def test_text_from_before_an_ad_does_not_come_back(songs: list[Item]) -> None:
    """On a proven station a text title before an ad is not shown again after it."""
    text = Flip("Some Artist - Not Listed", TUBEWAY + 100)
    shown = shown_item(songs, [text], None, TUBEWAY + 101, 20, proven=True)
    assert shown is not None
    assert shown.text
    flips = [text, _ad_flip("1", 10, TUBEWAY + 110)]
    ad = shown_item(songs, flips, shown, TUBEWAY + 112, 20, proven=True)
    assert ad is not None
    assert ad.ad
    after = shown_item(songs, flips, ad, TUBEWAY + 125, 20, proven=True)
    assert after is None or not after.text
