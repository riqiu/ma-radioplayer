"""Tests of the decision which song to show, with real answers of the feed."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.enums import StreamType

from music_assistant.controllers.streams.constants import STREAMDETAILS_INBAND_TITLE_KEY
from radioplayer import helpers, sync
from radioplayer.helpers import Item, timed_items
from radioplayer.sync import Flip, Held, Proof, Session, names_item, shown_item

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamMetadata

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
    """A flip names a song from 60 s before the feed lists it to 150 s after its start."""
    # a flip outside the bounds names nothing: only the clock shows a song
    for at in (-61, 151):
        held = shown_item(songs, [Flip(IN_TUBEWAY, TUBEWAY + at)], None, TUBEWAY + at + 1, 20)
        assert held is not None
        assert not held.icy
    # a flip inside them names it, also one that came before the song was listed
    for at in (-60, 2, 150):
        held = shown_item(songs, [Flip(IN_TUBEWAY, TUBEWAY + at)], None, TUBEWAY + at + 1, 20)
        assert held is not None
        assert (held.item, held.icy) == (songs[-1], True)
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
    held = shown_item([], [flip], None, 1796762977 + 55, 20)
    assert held is None
    listed = [i for i in timed_items(_feed("beat")) if i.title == "What is love"]
    for now in (60, 70, 100):
        held = shown_item(listed, [flip], held, 1796762977 + now, 20)
        assert held is not None
        assert (held.item, held.heard) == (listed[0], flip.time)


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
    assert session.observe(_data(now="A - One"), 0, 1000, 500) == "flip, first"
    assert session.flips == [Flip("A - One", 1000, first=True)]
    # a title waits in the list, then plays
    session.observe(_data((30, 510, "B - Two")), 2, 1002, 502)
    assert session.observe(_data(now="B - Two"), 30, 1030, 530) == "flip"
    assert session.flips[-1] == Flip("B - Two", 1030)
    # a title the list never held: not a flip
    assert session.observe(_data(now="C - Three"), 31, 1031, 531) == "no flip, never heard"
    assert len(session.flips) == 2
    # a title that was applied after the wait for its position: not a flip
    session.observe(_data((90, 532, "D - Four")), 32, 1032, 532)
    session.observe(_data(now="D - Four"), 33, 1033, 532 + sync.MAX_TITLE_LEAD_SECONDS - 4)
    assert len(session.flips) == 2
    # the same title again is no flip
    session.observe(_data((40, 600, "D - Four")), 34, 1034, 601)
    assert session.observe(_data(now="D - Four"), 40, 1040, 610) is None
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


def _icy(held: Held | None) -> bool:
    """Return whether what is shown comes from a flip."""
    return held is not None and held.icy


def test_tune_in_names_a_song_until_a_minute_after_its_end() -> None:
    """A first title names a song heard from its middle, 200 s in; one flip later it must be 150 s."""
    song = Item(1000, 1400, "Long Song", "ART", None)
    held = shown_item([song], [Flip("ART - Long Song", 1200, first=True)], None, 1201, 20)
    assert held is not None
    assert (held.item, held.icy) == (song, True)
    # a title heard later than a minute after the end is a stale one
    late = Flip("ART - Long Song", 1400 + sync.TUNE_IN_RELEASE_SECONDS + 1, first=True)
    assert not _icy(shown_item([song], [late], None, late.time + 1, 20))
    # a flip that is no first title keeps the 150 s
    assert not _icy(shown_item([song], [Flip("ART - Long Song", 1200)], None, 1201, 20))
    # the song before is shown at most to its end plus 70 s (60 to be named, 10 of margin)
    one, two = Item(1000, 1200, "One", "ART", None), Item(1200, 1400, "Two", "ART", None)
    flip = Flip("ART - One", 1200 + sync.TUNE_IN_RELEASE_SECONDS, first=True)
    held = shown_item([one, two], [flip], None, flip.time + 1, 20)
    assert held is not None
    assert held.item == one
    assert held.until == 1200 + sync.TUNE_IN_RELEASE_SECONDS + sync.HOLD_EXTRA_SECONDS
    assert shown_item([one, two], [flip], held, 1200 + 71, 20, proven=True) is None


def test_tune_in_on_placeholder_lengths() -> None:
    """On placeholder lengths a song ends where the next starts: 300 s into 180 s is still it."""
    songs = [_song(f"Song {n}", "ART", 1000 + 180 * n, 1180 + 180 * n) for n in range(4)]
    flip = Flip("ART - Song 3", 1540 + 300, first=True)
    held = shown_item(songs, [flip], None, flip.time + 1, 20)
    assert held is not None
    assert (held.item, held.icy, held.heard) == (songs[3], True, None)
    # past twice the length of the newest and a minute, it is not named
    late = Flip("ART - Song 3", 1540 + 360 + 61, first=True)
    assert not _icy(shown_item(songs, [late], None, late.time + 1, 20))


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
    assert session.observe(_data(now="B - Two"), 30, 1030, 530, record=False) == "no flip (HLS)"
    assert session.flips == []
    assert session.last_inband == "B - Two"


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


def test_first_title_after_a_start_is_a_flip_when_it_comes_late() -> None:
    """The title the server held is no flip; a title that comes after the tune-in seconds is one."""
    session = Session.start({STREAMDETAILS_INBAND_TITLE_KEY: "OLD - Before"})
    session.observe(_data((60, 520, "NEW - One")), 20, 1020, 520)
    session.observe(_data(now="NEW - One"), 60, 1060, 560)
    session.observe(_data((100, 561, "NEW - Two")), 61, 1061, 561)
    session.observe(_data(now="NEW - Two"), 100, 1100, 600)
    assert [f.first for f in session.flips] == [False, False]


def test_old_flip_does_not_return_after_the_hold() -> None:
    """A song the clock chose after a hold is not replaced by an old flip; a proven station has no clock."""
    s1 = Item(1000, 1200, "Song One", "ART", None)
    s2 = Item(1200, 1500, "Song Two", "ART", None)
    jingle = Item(1300, 1315, "Jingle", "STATION", None)
    flip = Flip("ART - Song One", 1010)
    held = shown_item([s1], [flip], None, 1011, 20)
    # the hold ends at 1210; the clock then shows song two, while the old flip is still kept
    timeline = [s1, s2, jingle]
    # a proven station has no clock: the stream did not name song two, so it is not shown
    assert shown_item(timeline, [flip], held, 1230, 20, proven=True) is None
    held = shown_item(timeline, [flip], held, 1230, 20)
    assert held is not None
    assert (held.item, held.icy) == (s2, False)
    for now in (1325, 1340):
        assert shown_item(timeline, [flip], held, now, 20) == held


def _replay(
    first_at: float, shift: float = 5, end: float = 1797337260
) -> tuple[list[tuple[int, Held]], Proof]:
    """
    Replay the Bruce capture of 12-15: the feed answers and the stream titles as they came.

    The first title is the tune-in at ``first_at``; the others are heard ``shift`` seconds
    after the stream carried them. Returns what was shown each second and the proof.
    """
    recording = _feed("bruce_1215")
    answers = list(recording["feed"])
    titles = [Flip(i["title"], i["t"] + shift) for i in recording["icy"]]
    titles[0] = Flip(titles[0].title, first_at, first=True)
    session, proof, shown = Session(), Proof(), []
    for now in range(int(answers[0]["t"]), int(end)):
        while answers and answers[0]["t"] <= now:
            session.add_feed({"results": {"now": answers.pop(0)["now"]}}, now)
        while titles and titles[0].time <= now:
            session.flips.append(titles.pop(0))
        held = shown_item(
            session.timeline.values(),
            session.flips,
            session.held,
            now,
            20,
            proven=proof.state == sync.PROVEN,
            clock=proof.state == sync.UNPROVABLE,
            station="Bruce",
        )
        proof.update(session.flips, session.timeline.values(), held, now, "Bruce")
        if held:
            session.held = held
            shown.append((now, held))
    return shown, proof


def _title(held: Held) -> str:
    """Return the title that is shown, from the song or from the text."""
    if held.item:
        return held.item.title
    shown = sync.metadata_of(held, 0, "Bruce")
    assert shown is not None
    return str(shown.title)


# when the feed listed the songs the stream named, and the title of the one it never listed
LISTED = {
    "Dreamer (Gussies Song)": 1797336582,
    "Let's Spend The Night Together": 1797336784,
    "Ain't Talkin' 'Bout Love": 1797337005,
}


def _assert_item_or_text(shown: list[tuple[int, Held]], since: float) -> None:
    """Check that a listed song shows as the feed's song from the moment it is listed."""
    seen = set()
    for t, held in shown:
        title = _title(held)
        seen.add(title)
        if title in LISTED and t >= max(LISTED[title], since):
            assert held.item is not None, (t, title)
        if title == "Deutschland":
            assert held.item is None
    assert {*LISTED, "Deutschland"} <= seen or since > 1797336000


UNAIRED = {"Poison", "No Matter What", "Back In A Minute", "Stuck In The Middle With You"}


def test_bruce_replay_proven_start() -> None:
    """The stream decides: songs the feed lists but the station never aired are not shown."""
    shown, proof = _replay(first_at=1797336483)
    order: list[str] = []
    for _, held in shown:
        if not order or order[-1] != _title(held):
            order.append(_title(held))
    assert order == [
        "Better Days",
        "Dreamer (Gussies Song)",
        "Let's Spend The Night Together",
        "Ain't Talkin' 'Bout Love",
        "Deutschland",
    ]
    # the lengths are placeholders: no bar; Rammstein was never listed, so it is text only
    assert all(held.heard is None for _, held in shown)
    _assert_item_or_text(shown, 1797336000)
    assert proof.state == sync.PROVEN
    # Van Halen stays past its fake end (3 min after it started playing)
    flip = 1797336968.1 + 5
    assert any(_title(h) == "Ain't Talkin' 'Bout Love" for t, h in shown if t >= flip + 210)


def test_bruce_replay_unproven_start() -> None:
    """A station proven late shows no song of the feed before; once proven, never an unaired one."""
    shown, _ = _replay(first_at=1797336488)
    proven_at = next(t for t, h in shown if h.icy and h.item)
    assert not any(t < proven_at for t, _ in shown)
    assert not UNAIRED & {_title(h) for _, h in shown}
    _assert_item_or_text([(t, h) for t, h in shown if t >= proven_at], proven_at)


def _song(title: str, artist: str, start: float, stop: float) -> Item:
    return Item(start, stop, title, artist, None)


def test_speaker_move_goes_on_with_the_song() -> None:
    """A new stream of a proven station keeps its song, never the feed's, until a title names one."""
    one = _song("Song One", "ART", 1000, 1180)
    queued = _song("Never Aired", "BAD", 1180, 1360)
    two = _song("Song Two", "ART", 1240, 1420)
    before = Session(timeline={one.start: one})
    before.held = shown_item([one], [Flip("ART - Song One", 1010)], None, 1011, 20, proven=True)
    before.seen = 1100
    assert before.held is not None
    assert before.held.item == one
    # the move: the title of the song that plays on is lost on the new stream
    moved = Session().carry(before, 1110)
    moved.timeline[queued.start] = queued
    held = shown_item(moved.timeline.values(), [], moved.held, 1200, 20, proven=True)
    assert held is not None
    assert held.item == one
    # the first title of the new stream names the next song: it shows, the queued one never did
    moved.timeline[two.start] = two
    flips = [Flip("ART - Song Two", 1250, first=True)]
    held = shown_item(moved.timeline.values(), flips, held, 1251, 20, proven=True)
    assert held is not None
    assert held.item == two


def test_late_new_stream_carries_nothing() -> None:
    """A station played again later keeps no song and no timeline; the proof is the provider's."""
    queued = _song("Never Aired", "BAD", 2000, 2180)
    before = Session(seen=1100)
    before.held = Held(_song("Song One", "ART", 1000, 1180), 1000, 1800, icy=True)
    again = Session().carry(before, 2010)
    assert (again.held, again.timeline) == (None, {})
    assert shown_item([queued], [], None, 2050, 20, proven=True) is None
    assert Session().carry(None, 2010).held is None


def test_first_title_after_a_move_replaces_the_carried_hold() -> None:
    """The title the server held is no flip; the next one, heard late, is, and replaces the hold."""
    one = _song("Song One", "ART", 1000, 1200)
    two = _song("Song Two", "ART", 1200, 1400)
    before = Session(timeline={one.start: one}, seen=1100)
    before.held = shown_item([one], [Flip("ART - Song One", 1010)], None, 1011, 20, proven=True)
    moved = Session.start({STREAMDETAILS_INBAND_TITLE_KEY: "ART - Song One"}).carry(before, 1110)
    moved.timeline[two.start] = two
    moved.observe(_data((30, 500, "ART - Song Two")), 29, 1229, 529)
    moved.observe(_data(now="ART - Song Two"), 30, 1230, 530)
    assert [f.first for f in moved.flips] == [False]
    held = shown_item(moved.timeline.values(), moved.flips, moved.held, 1231, 20, proven=True)
    assert held is not None
    assert (held.item, held.heard) == (two, 1230)
    # a title the feed lists no song for shows as text
    moved.observe(_data((60, 531, "NEW - Unlisted")), 59, 1259, 531)
    moved.observe(_data(now="NEW - Unlisted"), 60, 1260, 532)
    held = shown_item(moved.timeline.values(), moved.flips, held, 1261, 20, proven=True)
    assert held is not None
    assert held.text == "NEW - Unlisted"


def test_stale_title_shows_no_text_after_the_hold() -> None:
    """A title of an earlier song sent again neither ends a hold nor shows as text after it."""
    one = _song("Song One", "ART", 1000, 1200)
    two = _song("Song Two", "ART", 1200, 1400)
    flips = [Flip("ART - Song Two", 1210)]
    held = shown_item([one, two], flips, None, 1211, 20, proven=True)
    assert held is not None
    assert held.item == two
    flips.append(Flip("ART - Song One", 1300))
    held = shown_item([one, two], flips, held, 1301, 20, proven=True)
    assert held is not None
    assert held.item == two
    # the hold of song two ends at 1420: nothing to show, not the stale title
    assert shown_item([one, two], flips, held, 1425, 20, proven=True) is None


def test_hold_ending_rule() -> None:
    """On a proven station a newer song flip ends the hold and shows as text until it is listed."""
    one = _song("Song One", "ART", 1000, 1200)
    flips = [Flip("ART - Song One", 1010)]
    held = shown_item([one], flips, None, 1011, 20, proven=True)
    assert held is not None
    assert held.item == one
    # (i) a newer song flip the feed does not list yet: its text
    flips.append(Flip("AD - Buy Now", 1100))
    held = shown_item([one], flips, held, 1101, 20, proven=True)
    assert held is not None
    assert (held.item, held.text, held.heard) == (None, "AD - Buy Now", None)
    # (ii) a newer one still: the newest text
    flips.append(Flip("OTHER - New Song", 1150))
    held = shown_item([one], flips, held, 1151, 20, proven=True)
    assert held is not None
    assert held.text == "OTHER - New Song"
    # (iii) the song before again, listed or not, is not held again as new
    for again in (1160, 1200):
        flips = [*flips[:2], Flip("ART - Song One", again)]
        held = shown_item([one], flips, held, again + 1, 20, proven=True)
        assert held is not None
        assert (held.item, held.text) == (None, "AD - Buy Now")
    # a re-flip inside the window names the song before: it is not held again either
    refl = [Flip("ART - Song One", 1010), Flip("AD - Buy Now", 1050)]
    held = shown_item([one], refl[:1], None, 1011, 20, proven=True)
    held = shown_item([one], refl, held, 1051, 20, proven=True)
    assert held is not None
    assert held.text == "AD - Buy Now"
    refl.append(Flip("ART - Song One", 1100))
    held = shown_item([one], refl, held, 1101, 20, proven=True)
    assert held is not None
    assert (held.item, held.text, held.last_item) == (None, "AD - Buy Now", one)
    # the station's name and an empty title are no song flips: the song stays
    other = shown_item([one], [flips[0], Flip("Bruce", 1100)], None, 1101, 20, proven=True)
    assert other is not None
    assert other.item == one


@pytest.mark.parametrize("shift", [0, 5, 15])
def test_stream_ahead_of_the_feed(shift: float) -> None:
    """A flip before the feed lists the song names it later, with a bar from the flip."""
    first = _song("Song A", "ART", 1000, 1200)
    second = _song("Song B", "ART", 1230, 1420)
    flip = Flip("ART - Song B", 1210 + shift)
    # meanwhile the clock shows the song before
    held = shown_item([first], [], None, 1219, 20)
    assert held is not None
    assert (held.item, held.icy) == (first, False)
    held = shown_item([first, second], [flip], held, 1235 + shift, 20)
    assert held is not None
    assert (held.item, held.heard, held.icy) == (second, flip.time, True)


def test_proven_station_skips_a_song_the_stream_never_named() -> None:
    """After the hold nothing is shown, not the song the feed lists next."""
    one = _song("Song One", "ART", 1000, 1200)
    two = _song("Song Two", "ART", 1200, 1400)
    flip = Flip("ART - Song One", 1010)
    held = shown_item([one, two], [flip], None, 1011, 20, proven=True)
    for now in (1225, 1250, 1300):
        assert shown_item([one, two], [flip], held, now, 20, proven=True) is None


def test_placeholder_lengths_have_no_bar() -> None:
    """A flip on a timeline of one length gives no bar and a hold up to the cap."""
    songs = [_song(f"Song {n}", "ART", 1000 + 180 * n, 1180 + 180 * n) for n in range(4)]
    flip = Flip("ART - Song 3", 1000 + 540 + 5)
    held = shown_item(songs, [flip], None, flip.time + 1, 20)
    assert held is not None
    assert (held.item, held.heard, held.until) == (
        songs[3],
        None,
        flip.time + sync.HOLD_CAP_SECONDS,
    )
    # the song is still shown after its fake end
    assert shown_item(songs, [flip], held, flip.time + 300, 20, proven=True) == held
    # the clock ends a song where the next one is listed, the newest at twice the length
    assert shown_item(songs, [], None, 1000 + 190, 20) is not None
    newest = shown_item(songs, [], None, 1540 + 350 + 20, 20)
    assert newest is not None
    assert newest.item == songs[3]
    assert shown_item(songs, [], newest, 1540 + 370 + 20, 20) is None


def test_text_stays_after_its_flip_is_forgotten() -> None:
    """The flips are dropped after 180 s; a text stays to the cap, or to a newer song flip."""
    raw = {"song": True, "name": "Song One", "artistName": "ART", "startTime": "1000"}
    feed = {"results": {"now": {**raw, "stopTime": "1200"}}}
    session = Session()
    session.flips = [Flip("ART - Song One", 1010)]
    for now in range(1011, 1401 + sync.HOLD_CAP_SECONDS + 30, 10):
        if now == 1101:
            session.flips.append(Flip("AD - Buy Now", 1100))
        if now == 1401:
            session.flips.append(Flip("OTHER - New Song", 1401))
        session.add_feed(feed, now)
        held = shown_item(
            session.timeline.values(), session.flips, session.held, now, 20, proven=True
        )
        if held:
            session.held = held
        shown = held.text if held else None
        if now < 1100:
            assert held is not None
            assert held.item is not None
        elif now < 1401:
            assert shown == "AD - Buy Now", now
        elif now <= 1401 + sync.HOLD_CAP_SECONDS:
            assert shown == "OTHER - New Song", now
        else:
            assert held is None, now
    assert session.flips == []  # the flips are long forgotten


def test_clock_keeps_the_flips_to_weigh_again() -> None:
    """A flip before an unaired entry the clock showed still names the real song listed later."""
    flip = Flip("ART - Real", 2000)
    ghost = _song("Ghost", "ART", 2005, 2195)
    real = _song("Real", "ART", 2020, 2200)
    held = shown_item([ghost], [flip], None, 2026, 20)
    assert held is not None
    assert (held.item, held.icy) == (ghost, False)
    held = shown_item([ghost, real], [flip], held, 2031, 20)
    assert held is not None
    assert (held.item, held.icy, held.heard) == (real, True, 2000)


def _run(  # noqa: PLR0913 - a driver of the proof, the inputs of one run
    proof: Proof,
    flips: list[Flip],
    songs: list[Item],
    to: int,
    *,
    station: str = "Radio X",
    keep: float = 1e9,
) -> Held | None:
    """Drive a proof every 10 s from 1000 like the provider: what is known by then, no flips lost."""
    held = None
    for now in range(1000, to + 1, 10):
        known = [f for f in flips if f.time <= now < f.time + keep]
        listed = [s for s in songs if s.start <= now]
        held = (
            shown_item(
                listed,
                known,
                held,
                now,
                20,
                proven=proof.state == sync.PROVEN,
                clock=proof.state == sync.UNPROVABLE,
                station=station,
            )
            or held
        )
        proof.update(known, listed, held, now, station)
    return held


def _queue(n: int = 6) -> list[Item]:
    """Return songs of 100 s the feed lists, none of which the stream names."""
    return [_song(f"Queued {k}", "ART", 1000 + 100 * k, 1100 + 100 * k) for k in range(n)]


def test_unknown_station_shows_no_song_of_the_feed(songs: list[Item]) -> None:
    """Until a flip names a song nothing of the feed shows, the song of the clock included."""
    assert shown_item(songs, [], None, TUBEWAY + 30, 20, clock=False) is None
    # a flip that names a song shows it
    held = shown_item(songs, [Flip(IN_TUBEWAY, TUBEWAY + 35)], None, TUBEWAY + 36, 20, clock=False)
    assert held is not None
    assert (held.item, held.icy) == (songs[-1], True)


def test_proof_comes_from_a_flip_that_names_a_song() -> None:
    """The first match proves the station, and is to be remembered each time a song is named."""
    proof, one = Proof(), _song("Song One", "ART", 1000, 1200)
    _run(proof, [Flip("ART - Song One", 1050)], [one], 1100)
    assert (proof.state, proof.dirty) == (sync.PROVEN, True)
    proof.dirty = False
    two = _song("Song Two", "ART", 1200, 1400)
    _run(proof, [Flip("ART - Song One", 1050), Flip("ART - Song Two", 1230)], [one, two], 1250)
    assert proof.dirty


def test_tune_in_and_one_advert_do_not_make_a_station_unprovable() -> None:
    """A song with an artist, even one the feed never lists, is a title that can name songs."""
    proof = Proof()
    flips = [
        Flip("ART - Unlisted", 1000, first=True),
        Flip("STOP ADBREAK 1", 1100),
        Flip("AD 2", 1200),
        Flip("AD 3", 1300),
    ]
    _run(proof, flips, _queue(), 1500)
    assert (proof.state, proof.dirty) == (sync.UNKNOWN, False)


def test_titles_without_an_artist_make_it_unprovable_and_are_remembered() -> None:
    """Three different ids over 4 minutes while the feed moved past two songs: the clock, kept."""
    proof = Proof()
    flips = [Flip("17537 - 15706", 1000, first=True), Flip("20001", 1130), Flip("30002", 1250)]
    _run(proof, flips, _queue(), 1200)
    # not yet 240 s
    assert proof.state == sync.UNKNOWN
    held = _run(proof, flips, _queue(), 1300)
    assert (proof.state, proof.dirty, proof.cached) == (sync.UNPROVABLE, True, True)
    # the clock shows the song of the feed from then on
    assert held is not None
    assert not held.icy


def test_programme_titles_without_two_timed_songs_are_not_remembered() -> None:
    """A feed with only a station item can't show it was passed: unprovable for this run only."""
    proof = Proof()
    flips = [Flip(f"Programme {n}", 1000 + 80 * n, first=n == 0) for n in range(5)]
    _run(proof, flips, [], 1400)
    assert (proof.state, proof.dirty, proof.cached) == (sync.UNPROVABLE, False, False)
    # the feed then moves past two songs: now it is worth remembering
    _run(proof, flips, _queue(), 1400)
    assert (proof.dirty, proof.cached) == (True, True)


def test_news_without_song_titles_is_not_unprovable() -> None:
    """Six minutes of one news title while the feed lists songs the stream never names."""
    proof = Proof()
    _run(proof, [Flip("Nieuws", 1000, first=True), Flip("Het nieuws", 1100)], _queue(), 1400)
    assert (proof.state, proof.dirty) == (sync.UNKNOWN, False)


def test_unmatched_song_flips_make_it_unprovable_for_this_run() -> None:
    """Two song flips that the feed, listing later songs, never named: after 6 minutes."""
    proof = Proof()
    flips = [Flip("A - Never Listed", 1100), Flip("B - Never Listed Either", 1250)]
    _run(proof, flips, _queue(), 1150)
    # a flip is judged a minute after it came
    assert proof.unmatched == 0
    _run(proof, flips, _queue(), 1320)
    assert proof.unmatched == 2
    assert proof.state == sync.UNKNOWN
    held = _run(proof, flips, _queue(), 1370)
    assert (proof.state, proof.dirty, proof.cached) == (sync.UNPROVABLE, False, False)
    assert held is not None
    # one flip alone is not enough
    lone = Proof()
    _run(lone, flips[:1], _queue(), 1400)
    assert lone.state == sync.UNKNOWN
    # a later match proves it, and the proof is remembered
    flips.append(Flip("ART - Queued 4", 1450))
    _run(proof, flips, _queue(), 1460)
    assert (proof.state, proof.dirty) == (sync.PROVEN, True)


def test_streams_of_a_station_do_not_count_a_flip_twice() -> None:
    """Two sessions alternate on one proof, each hearing the same title: it counts once."""
    proof = Proof()
    one, other = [Flip("A - Never Listed", 1100)], [Flip("A - Never Listed", 1101)]
    songs = _queue(8)
    for now in range(1000, 1700, 10):
        for flips in (one, other):
            known = [f for f in flips if f.time <= now]
            proof.update(known, [s for s in songs if s.start <= now], None, now, "Radio X")
    assert proof.unmatched == 1
    assert proof.state == sync.UNKNOWN


def test_a_long_song_flip_is_judged_after_the_session_forgot_it() -> None:
    """The session drops a flip after 180 s; a song of 5 minutes is still judged when the next is listed."""
    proof = Proof()
    songs = [_song("Long", "ART", 1000, 1400), _song("Next", "ART", 1400, 1600)]
    _run(proof, [Flip("A - Never Listed", 1100)], songs, 1390, keep=180)
    assert proof.unmatched == 0
    _run(proof, [Flip("A - Never Listed", 1100)], songs, 1410, keep=180)
    assert proof.unmatched == 1


def test_two_adverts_of_one_break_do_not_trip() -> None:
    """Adverts titled Brand - Slogan are song flips that name nothing, but a break is one."""
    proof = Proof()
    flips = [Flip("Brand - Slogan", 1100), Flip("Other - Slogan Two", 1180)]
    _run(proof, flips, _queue(8), 1500)
    assert proof.unmatched == 1
    assert proof.state == sync.UNKNOWN


def test_proof_is_loaded_from_what_was_remembered() -> None:
    """A remembered state is taken, anything else is unknown, and nothing is written back."""
    for stored, state in (
        (sync.PROVEN, sync.PROVEN),
        (sync.UNPROVABLE, sync.UNPROVABLE),
        (None, sync.UNKNOWN),
        ("x", sync.UNKNOWN),
    ):
        proof = Proof()
        proof.load(stored)
        assert (proof.state, proof.dirty) == (state, False)
