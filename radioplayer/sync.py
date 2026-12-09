"""
Show the song that is heard, not the song the feed lists.

The feed lists a song when the station's playout starts it; the listener hears it 20 to 60
seconds later, depending on the stream and the buffers of the server and the player. This
module decides which song to show, from three paths:

1. The server hands over the title in the stream at the moment the listener hears it (a
   flip). When such a title names a song of the feed, the station is proven: that song is
   shown from the flip on, with a progress bar that starts at the flip.
2. A stream of HLS has no titles to wait for: the song of the feed that was playing some
   seconds ago is shown, from the start the server's player has behind the live edge.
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

from music_assistant.controllers.streams import constants
from music_assistant.controllers.streams.constants import STREAMDETAILS_INBAND_TITLE_KEY

try:
    from music_assistant.controllers.streams.inband_titles import (
        INBAND_TITLE_MAX_LEAD_SECONDS,
        STREAMDETAILS_PENDING_INBAND_TITLES_KEY,
    )

    HAS_HEARD_TITLES = True
except ImportError:
    # older servers hand over the title of the stream when it is read, not when it is heard
    HAS_HEARD_TITLES = False
    STREAMDETAILS_PENDING_INBAND_TITLES_KEY = "pending_inband_stream_titles"
    INBAND_TITLE_MAX_LEAD_SECONDS = 60
# the key the server keeps the HLS start in; older servers have no such stream to ask
HLS_START_KEY = getattr(constants, "HLS_START_KEY", "hls_start_seconds")
PENDING_TITLES_KEY = STREAMDETAILS_PENDING_INBAND_TITLES_KEY
MAX_TITLE_LEAD_SECONDS = INBAND_TITLE_MAX_LEAD_SECONDS

# how far behind the feed a stream is when nothing better is known
DEFAULT_DELAY_SECONDS: Final[int] = 20
# where the server starts behind the live edge of an HLS stream when it does not say
HLS_START_SECONDS: Final[int] = 23
# the live edge of an HLS stream is itself behind the feed; measured on the VRT streams
HLS_EDGE_SECONDS: Final[int] = 24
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
# the songs of the feed kept per stream
TIMELINE_SIZE: Final[int] = 10


@dataclass(frozen=True)
class Flip:
    """The moment the listener heard a new title in the stream."""

    title: str
    time: float
    # the first title of a stream is the song that was playing when it opened, not a start
    first: bool = False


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


@dataclass
class Session:
    """What the provider keeps for one playing stream until it starts over."""

    timeline: dict[float, Item] = field(default_factory=dict)
    flips: list[Flip] = field(default_factory=list)
    held: Held | None = None
    proven: bool = False
    busy: bool = False
    last_inband: str | None = None
    last_elapsed: float = 0.0
    # titles waiting in the server, with the time they were read (monotonic)
    snapshot: dict[str, float] = field(default_factory=dict)
    # what the last callback made from the feed, to see whether it changed
    last_metadata: StreamMetadata | None = None

    def observe(self, data: dict[str, Any], elapsed: float, now: float, mono: float) -> None:
        """
        Record a flip when the server hands over a new title, before anything else runs.

        :param data: The data of the stream details.
        :param elapsed: The seconds the listener has heard, as the server gives them.
        :param now: The time of this callback, in seconds since the epoch.
        :param mono: The monotonic clock, as the server dates the titles it read.
        """
        title = data.get(STREAMDETAILS_INBAND_TITLE_KEY)
        title = title if isinstance(title, str) and title else None
        if title != self.last_inband and title is not None:
            first = self.last_inband is None
            # the server removes a title from its list before it calls the provider, so a
            # real flip was in the list of the call before; a title it applied after the
            # wait for a position that never came is no flip of a song
            read = self.snapshot.get(title)
            if first or (read is not None and mono - read < INBAND_TITLE_MAX_LEAD_SECONDS - 5):
                self.flips.append(Flip(title, now, first))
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


def names_item(item: Item, text: str) -> bool:
    """
    Return whether the title of a stream names a song of the feed.

    The title of the song and the first word of its artist must both be in the text, in any
    order, so ``Artist - Title``, ``Title (Artist)`` and ``Artist & Guest - Title`` all
    name it; a title of under four characters needs the artist, which a song without one
    never has.

    :param item: The song of the feed.
    :param text: The title the stream carries.
    """
    haystack, title = _key(text), _key(item.title)
    words = item.artist.split()
    artist = _key(words[0]) if words else ""
    if not title or title not in haystack:
        return False
    if artist:
        return artist in haystack
    return len(title) >= MIN_TITLE_LENGTH


def _match(timeline: Sequence[Item], flip: Flip) -> Item | None:
    """Return the song a flip names: the latest that started shortly before it."""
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
    Nothing ever steps back to an earlier song than the one shown.

    :param timeline: The timed songs of the feed.
    :param flips: The titles heard, oldest first.
    :param held: What was shown the last time.
    :param now: The current time, in seconds since the epoch.
    :param delay: How far behind the feed the stream is, for a song without a flip.
    :param proven: Whether a flip named a song of this stream before.
    """
    songs = list(timeline)
    held = _flip_held(songs, flips, held)
    if held and held.icy and now <= held.until:
        return held
    if proven and (text := _text_held(songs, flips, held, now)):
        return text
    return _clock_held(songs, held, now - delay)


def _steps_back(held: Held | None, item: Item) -> bool:
    """Return whether showing a song would go back to one shown, or show it twice after its hold."""
    return bool(
        held and held.item and (item.start < held.item.start or (held.icy and item == held.item))
    )


def _flip_held(songs: list[Item], flips: Sequence[Flip], held: Held | None) -> Held | None:
    """Return the song shown after the flips: the latest song they name, or what was shown."""
    for flip in flips:
        item = _match(songs, flip)
        if item is None or _steps_back(held, item):
            continue
        until = flip.time + item.duration + HOLD_EXTRA_SECONDS
        # the first title of a stream is not the start of its song: no progress bar
        heard = None if flip.first else flip.time
        held = Held(item, heard, until, icy=True, flip_time=flip.time)
    return held


def _text_held(
    songs: list[Item], flips: Sequence[Flip], held: Held | None, now: float
) -> Held | None:
    """Return the newest title that names no song, as text; None when there is none to show."""
    fresh = [f for f in flips if f.time > (held.flip_time if held else 0) and not f.first]
    if not fresh or now - fresh[-1].time >= TEXT_SECONDS or _match(songs, fresh[-1]):
        return None
    until = fresh[-1].time + TEXT_SECONDS
    return Held(None, None, until, icy=True, text=fresh[-1].title, flip_time=fresh[-1].time)


def _clock_held(songs: list[Item], held: Held | None, behind: float) -> Held | None:
    """Return the song that played at a time, without a bar; the one shown while it still plays."""
    covering = [item for item in songs if item.start <= behind < item.stop]
    if not covering:
        return None
    item = max(covering, key=lambda item: item.start)
    if _steps_back(held, item):
        return None
    return held if held and held.item == item else Held(item, None, item.stop)


def metadata_of(held: Held, now: float) -> StreamMetadata | None:
    """
    Return the stream metadata of what is shown.

    :param held: What to show.
    :param now: The current time, in seconds since the epoch.
    """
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


def delay_of(streamdetails: StreamDetails) -> float:
    """
    Return how far a stream is behind the feed when no flip tells.

    :param streamdetails: The stream details of the playing station.
    """
    data = streamdetails.data or {}
    if HLS_START_KEY in data or ".m3u8" in str(streamdetails.path).lower():
        return (data.get(HLS_START_KEY) or HLS_START_SECONDS) + HLS_EDGE_SECONDS
    return DEFAULT_DELAY_SECONDS
