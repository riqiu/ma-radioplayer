"""
Show the song that is heard, not the song the feed lists.

The feed lists a song when the station's playout starts it; the listener hears it 20 to 60
seconds later, depending on the stream and the buffers of the server and the player. This
module decides which song to show, from three paths:

1. The server hands over the title in the stream at the moment the listener hears it (a
   flip). When such a title names a song of the feed, the station is proven: that song is
   shown from the flip on, with a progress bar that starts at the flip.
2. A stream of HLS without titles in its stream has none to wait for: the song of the feed
   that was playing some seconds ago is shown, from the start the server's player has behind
   the live edge. HLS with titles (the provider reads them) takes path 1; its bar only
   shows on short segments.
3. Anything else shows the song of the feed that was playing 20 seconds ago, and becomes
   path 1 as soon as a flip names a song.

Only path 1 knows when the song starts, so only path 1 has a progress bar. The decision is
the pure function ``shown_item``; ``Session`` holds what it needs per stream.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from . import helpers
from .helpers import Item, timed_items

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant_models.enums import StreamType

from music_assistant.controllers.streams import constants
from music_assistant.controllers.streams.constants import STREAMDETAILS_INBAND_TITLE_KEY

try:
    from music_assistant.controllers.streams.inband_titles import (
        INBAND_TITLE_MAX_LEAD_SECONDS,
        STREAMDETAILS_PENDING_INBAND_TITLES_KEY,
    )
    from music_assistant.controllers.streams.inband_titles import (
        record_inband_title as record_inband_title,  # noqa: PLC0414
    )

    HAS_HEARD_TITLES = True
except ImportError:
    # older servers hand over the title of the stream when it is read, not when it is heard
    HAS_HEARD_TITLES = False
    record_inband_title = None
    STREAMDETAILS_PENDING_INBAND_TITLES_KEY = "pending_inband_stream_titles"
    INBAND_TITLE_MAX_LEAD_SECONDS = 60
# the key the server keeps the HLS start in; servers without it have the same key name
# in their streams once they have heard titles, so the name is the fallback
HLS_START_KEY = getattr(constants, "STREAMDETAILS_HLS_START_SECONDS_KEY", "hls_start_seconds")
PENDING_TITLES_KEY = STREAMDETAILS_PENDING_INBAND_TITLES_KEY
MAX_TITLE_LEAD_SECONDS = INBAND_TITLE_MAX_LEAD_SECONDS

# how far behind the feed a stream is when nothing better is known
DEFAULT_DELAY_SECONDS: Final[int] = 20
# where the server starts behind the live edge of an HLS stream when it does not say
HLS_START_SECONDS: Final[int] = 23
# the live edge of an HLS stream is itself behind the feed; measured on the VRT streams
HLS_EDGE_SECONDS: Final[int] = 24
# a flip of an HLS stream gets a progress bar only when its segments last at most this long
HLS_BAR_MAX_TARGET: Final[int] = 6
# a flip names a song that started this long before it: any less is the feed running late
# on its own clock, any more is a title the station sent long after the song began
MIN_FLIP_AGE_SECONDS: Final[int] = 3
MAX_FLIP_AGE_SECONDS: Final[int] = 150
# a flip that names no song yet waits this long for the feed to list it
FLIP_KEEP_SECONDS: Final[int] = 180
# a shown song stays after its end by this much, so the next flip decides when it goes
HOLD_EXTRA_SECONDS: Final[int] = 10
# a title that names no song, on a proven station, is shown as text for this long
TEXT_SECONDS: Final[int] = 60
# a title this short is found in too many texts to name a song without its artist
MIN_TITLE_LENGTH: Final[int] = 4
# the title of a stream that was heard before the stream was this old is the tune-in
TUNE_IN_SECONDS: Final[int] = 10
# a stream whose position drops by more than this has started over (the position jitters)
RESTART_DROP_SECONDS: Final[int] = 10
# a song heard from the middle is released this long after the end the feed says
TUNE_IN_RELEASE_SECONDS: Final[int] = 60
# words that start an artist's name without telling it
STOPWORDS: Final[frozenset[str]] = frozenset(
    [
        "the",
        "de",
        "het",
        "la",
        "le",
        "les",
        "el",
        "los",
        "die",
        "der",
        "das",
        "dj",
        "mc",
        "lil",
        "a",
        "an",
    ]
)
# an artist word shorter than this names too little
MIN_ARTIST_WORD: Final[int] = 3
# the songs of the feed kept per stream
TIMELINE_SIZE: Final[int] = 10
# the title the provider hands over for an ad the stream marks: this, the start, a colon, the seconds;
# the character is INVISIBLE SEPARATOR, so it never names a song and is never shown
AD_TITLE_PREFIX: Final[str] = "\u2063radioplayer-ad:"


def ad_title(start: str, seconds: float) -> str:
    """Return the title that stands for an ad; the start keeps two ads of one length apart."""
    return f"{AD_TITLE_PREFIX}{start}:{round(seconds)}"


def ad_of(title: str | None) -> float | None:
    """Return the seconds an ad title lasts (0.0 when unknown), None when it is no ad title."""
    if not title or not title.startswith(AD_TITLE_PREFIX):
        return None
    try:
        return max(float(title.rpartition(":")[2]), 0.0)
    except ValueError:
        return 0.0


@dataclass(frozen=True)
class Flip:
    """The moment the listener heard a new title in the stream."""

    title: str
    time: float
    # the first title of a stream is the song that was playing when it opened, not a start
    first: bool = False
    # whether the song it names gets a progress bar: not on an HLS stream of long segments
    bar: bool = True
    # the seconds an ad lasts (0.0 when unknown); None for a title that is no ad
    ad_seconds: float | None = None


@dataclass(frozen=True)
class Held:
    """What is shown now: a song of the feed, or the text of a title that names none."""

    item: Item | None
    # when the song started according to the stream; None shows no progress bar
    heard: float | None
    until: float
    # shown because of a flip (path 1), not because of the clock
    icy: bool = False
    text: str | None = None
    flip_time: float = 0.0
    # an ad is shown; `prev` is the song shown before it, so it is not shown again after it
    ad: bool = False
    prev: Item | None = None


@dataclass
class Session:
    """What the provider keeps for one playing stream until it starts over."""

    timeline: dict[float, Item] = field(default_factory=dict)
    flips: list[Flip] = field(default_factory=list)
    held: Held | None = None
    proven: bool = False
    busy: bool = False
    # whether a title was taken as a flip yet
    opened: bool = False
    last_inband: str | None = None
    last_elapsed: float = 0.0
    # titles waiting in the server, with the time they were read (monotonic)
    snapshot: dict[str, float] = field(default_factory=dict)
    # what the last callback made from the feed, to see whether it changed
    last_metadata: StreamMetadata | None = None
    # the HLS title reader: the stream address its state belongs to, the media playlist, when the
    # next one is due (monotonic), failures in a row, the target duration and the last title read
    hls_source: str | None = None
    hls_media_url: str | None = None
    hls_next_fetch: float = 0.0
    hls_errors: int = 0
    hls_target: float | None = None
    hls_title: str | None = None
    # the segment whose head was read last, and whether a title was handed over this stream
    hls_last_segment: str | None = None
    hls_titles: bool = False
    # the segment whose title was handed over last
    hls_handed: str | None = None

    def clear_hls(self, source: str | None = None) -> None:
        """
        Forget what the HLS title reader knows, as the stream changed.

        :param source: The stream address the reader starts on.
        """
        self.hls_source = source
        self.hls_media_url = None
        self.hls_next_fetch = 0.0
        self.hls_errors = 0
        self.hls_target = None
        self.hls_title = None
        self.hls_last_segment = None
        self.hls_titles = False
        self.hls_handed = None

    @classmethod
    def start(cls, data: dict[str, Any] | None) -> Session:
        """
        Return the session of a stream that starts now.

        The title the server still holds is no flip: it is kept across a new buffer, so it
        is the song of the stream before.

        :param data: The data of the stream details.
        """
        title = (data or {}).get(STREAMDETAILS_INBAND_TITLE_KEY)
        return cls(last_inband=title if isinstance(title, str) and title else None)

    def restarted(self, elapsed: float) -> bool:
        """
        Return whether a position means the stream started over, not that it jittered or paused.

        :param elapsed: The seconds the listener has heard, as the server gives them.
        """
        return elapsed + RESTART_DROP_SECONDS < self.last_elapsed or (
            elapsed < TUNE_IN_SECONDS / 2 and self.last_elapsed >= RESTART_DROP_SECONDS
        )

    def observe(  # noqa: PLR0913 - the inputs of one title
        self,
        data: dict[str, Any],
        elapsed: float,
        now: float,
        mono: float,
        *,
        record: bool = True,
        bar: bool = True,
    ) -> None:
        """
        Record a flip when the server hands over a new title, before anything else runs.

        :param data: The data of the stream details.
        :param elapsed: The seconds the listener has heard, as the server gives them.
        :param now: The time of this callback, in seconds since the epoch.
        :param mono: The monotonic clock, as the server dates the titles it read.
        :param record: False for an HLS stream without titles: nothing is taken as a flip.
        :param bar: False for an HLS stream of long segments: its flips start no progress bar.
        """
        title = data.get(STREAMDETAILS_INBAND_TITLE_KEY)
        title = title if isinstance(title, str) and title else None
        if title != self.last_inband and title is not None:
            # the first title of a stream, also one the server held from before it
            first = self.last_inband is None or elapsed < TUNE_IN_SECONDS or not self.opened
            # the server removes a title from its list before it calls the provider, so a
            # real flip was in the list of the call before; a title it applied after the
            # wait for a position that never came is no flip of a song
            read = self.snapshot.get(title)
            heard = read is not None and mono - read < INBAND_TITLE_MAX_LEAD_SECONDS - 5
            if record and (first or heard):
                self.flips.append(Flip(title, now, first, bar, ad_of(title)))
                self.opened = True
        if title is not None:
            self.last_inband = title
        self.snapshot = {
            entry[2]: entry[1] for entry in data.get(STREAMDETAILS_PENDING_INBAND_TITLES_KEY) or []
        }
        self.last_elapsed = elapsed
        del self.flips[:-10]

    def add_feed(self, events: dict[str, Any], now: float) -> None:
        """
        Add the timed songs of a feed answer to the timeline and drop old flips.

        :param events: The answer of the events feed.
        :param now: The current time, in seconds since the epoch.
        """
        for item in timed_items(events):
            self.timeline[item.start] = item
        for start in sorted(self.timeline)[:-TIMELINE_SIZE]:
            del self.timeline[start]
        self.flips = [f for f in self.flips if now - f.time < FLIP_KEEP_SECONDS]


def _key(text: str) -> str:
    """Return a text as bare letters and digits, to compare a title with a title."""
    decomposed = unicodedata.normalize("NFKD", text).casefold()
    return "".join(c for c in decomposed if c.isalnum() and not unicodedata.combining(c))


def _artist_word(artist: str) -> str:
    """Return the word of an artist that names it: the first of 3 letters that is no stopword."""
    words = [word for word in map(_key, artist.split()) if word]
    named = [w for w in words if len(w) >= MIN_ARTIST_WORD and w not in STOPWORDS]
    return named[0] if named else max(words, key=len, default="")


def names_item(item: Item, text: str) -> bool:
    """
    Return whether the title of a stream names a song of the feed.

    The title of the song and the first telling word of its artist must both be in the text, in any
    order, so ``Artist - Title``, ``Title (Artist)`` and ``Artist & Guest - Title`` all
    name it; a title of under four characters needs the artist, which a song without one
    never has.

    :param item: The song of the feed.
    :param text: The title the stream carries.
    """
    haystack, title = _key(text), _key(item.title)
    artist = _artist_word(item.artist)
    if not title or title not in haystack:
        return False
    if artist:
        return artist in haystack
    return len(title) >= MIN_TITLE_LENGTH


def _match(timeline: Sequence[Item], flip: Flip) -> Item | None:
    """Return the song a flip names: the latest that started shortly before it; an ad names none."""
    if flip.ad_seconds is not None:
        return None
    found = [
        item
        for item in timeline
        if MIN_FLIP_AGE_SECONDS <= flip.time - item.start <= MAX_FLIP_AGE_SECONDS
        and names_item(item, flip.title)
    ]
    return max(found, key=lambda item: item.start, default=None)


def shown_item(  # noqa: PLR0913 - the inputs of one decision, none of them state to hide
    timeline: Iterable[Item],
    flips: Sequence[Flip],
    held: Held | None,
    now: float,
    delay: float,
    *,
    proven: bool = False,
) -> Held | None:
    """
    Return what to show now, or None when the feed's own non-song item or the station should.

    A song named by a flip is shown from the flip until its end plus a margin, and only a
    different song named by a later flip, or the end of the margin, replaces it. Without
    a flip the song that played ``delay`` seconds ago is shown, without a progress bar.
    Nothing ever steps back to an earlier song than the one shown. When the hold of a song
    ends, the clock shows the song that plays then, not the station: a deliberate choice, as a
    station that sends no title for a while still plays the song the feed lists.

    :param timeline: The timed songs of the feed.
    :param flips: The titles heard, oldest first.
    :param held: What was shown the last time.
    :param now: The current time, in seconds since the epoch.
    :param delay: How far behind the feed the stream is, for a song without a flip.
    :param proven: Whether a flip named a song of this stream before.
    """
    songs = list(timeline)
    if ad := _ad_held(songs, flips, held, now):
        return ad
    if held and held.ad:
        # the ad is over: go on from the song before it, which is never shown again
        held = Held(held.prev, None, 0.0, icy=True, flip_time=held.flip_time)
    held = _flip_held(songs, flips, held)
    if held and held.icy and now <= held.until:
        return held
    if proven and (text := _text_held(songs, flips, held, now)):
        return text
    return _clock_held(songs, held, now, now - delay)


def _ad_held(
    songs: list[Item], flips: Sequence[Flip], held: Held | None, now: float
) -> Held | None:
    """
    Return the ad that is heard now, None when there is none.

    An ad shows for its length plus a margin; a later title that names a song of the feed ends it.
    A station name or unknown title inside the window does not, nor does a title that is no ad.
    """
    # the newest ad only: once it is over, an older ad of unknown length does not come back
    ad = next((f for f in reversed(flips) if f.ad_seconds is not None), None)
    if ad is None or now >= ad.time + (ad.ad_seconds or TEXT_SECONDS) + HOLD_EXTRA_SECONDS:
        return None
    if any(f.time > ad.time and _match(songs, f) for f in flips):
        return None
    prev = held.prev if held and held.ad else (held.item if held else None)
    until = ad.time + (ad.ad_seconds or TEXT_SECONDS) + HOLD_EXTRA_SECONDS
    return Held(None, None, until, icy=True, ad=True, flip_time=ad.time, prev=prev)


def _steps_back(held: Held | None, item: Item) -> bool:
    """
    Return whether showing a song would go back, or show a song twice after its hold.

    A song of the clock only gives way to one that ended before it started: a jingle that
    plays inside a song is not an earlier song.
    """
    if not (held and held.item):
        return False
    if not held.icy:
        return item.stop <= held.item.start
    return item.start < held.item.start or item == held.item


def _flip_held(songs: list[Item], flips: Sequence[Flip], held: Held | None) -> Held | None:
    """Return the song shown after the flips: the latest song they name, or what was shown."""
    for flip in flips:
        if held and flip.time <= held.flip_time:
            continue
        item = _match(songs, flip)
        # a heard song overrides the clock, which is a guess, but never goes back on another heard
        if item is None or (held and held.icy and _steps_back(held, item)):
            continue
        until = flip.time + item.duration
        if flip.first:
            # heard from the middle, the song ends sooner than a whole song after the flip
            until = min(until, item.stop + TUNE_IN_RELEASE_SECONDS)
        until += HOLD_EXTRA_SECONDS
        # the first title of a stream is not the start of its song: no progress bar
        heard = None if flip.first or not flip.bar else flip.time
        held = Held(item, heard, until, icy=True, flip_time=flip.time)
    return held


def _text_held(
    songs: list[Item], flips: Sequence[Flip], held: Held | None, now: float
) -> Held | None:
    """Return the newest title that names no song, as text; None when there is none to show."""
    fresh = [
        f
        for f in flips
        if f.time > (held.flip_time if held else 0) and not f.first and f.ad_seconds is None
    ]
    if not fresh or now - fresh[-1].time >= TEXT_SECONDS or _match(songs, fresh[-1]):
        return None
    until = fresh[-1].time + TEXT_SECONDS
    return Held(None, None, until, icy=True, text=fresh[-1].title, flip_time=fresh[-1].time)


def _clock_held(songs: list[Item], held: Held | None, now: float, behind: float) -> Held | None:
    """Return the song that played at a time, without a bar; the one shown while it still plays."""
    covering = [item for item in songs if item.start <= behind < item.stop]
    if not covering:
        return None
    item = max(covering, key=lambda item: item.start)
    # a song that plays inside the one shown (a jingle) does not replace it; one that
    # starts before the shown song ends and runs on does
    if held and not held.icy and held.item in covering and item.stop <= held.item.stop:
        return held
    if _steps_back(held, item):
        return None if held and held.icy else held
    # made now: the flips before this moment were weighed when the clock chose it
    return Held(item, None, item.stop, flip_time=now)


def metadata_of(held: Held, now: float, ad: StreamMetadata | None = None) -> StreamMetadata | None:
    """
    Return the stream metadata of what is shown.

    :param held: What to show.
    :param now: The current time, in seconds since the epoch.
    :param ad: What an ad shows, made by the provider.
    """
    if held.ad:
        return ad
    if held.item is None:
        return helpers.split_stream_title(held.text or "")
    item = held.item
    progress = None
    if held.heard is not None:
        progress = (item.duration, min(max(now - held.heard, 0), item.duration))
    return helpers.song_metadata(item.title, item.artist, item.image, progress, now)


def enabled() -> bool:
    """Return whether the server and its models can show the heard song."""
    return HAS_HEARD_TITLES and helpers.HAS_SONG_TIMES


def is_hls(streamdetails: StreamDetails) -> bool:
    """
    Return whether a stream is HLS: without titles in its stream it has none to wait for.

    :param streamdetails: The stream details of the playing station.
    """
    return (
        HLS_START_KEY in (streamdetails.data or {})
        or streamdetails.stream_type == StreamType.HLS
        or ".m3u8" in str(streamdetails.path).lower()
    )


def delay_of(streamdetails: StreamDetails) -> float:
    """
    Return how far a stream is behind the feed when no flip tells.

    :param streamdetails: The stream details of the playing station.
    """
    if not is_hls(streamdetails):
        return DEFAULT_DELAY_SECONDS
    start = (streamdetails.data or {}).get(HLS_START_KEY)
    return (HLS_START_SECONDS if start is None else start) + HLS_EDGE_SECONDS
