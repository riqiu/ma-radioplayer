"""
Show the song that is heard, not the song the feed lists.

The feed lists a song when the station's playout starts it; the listener hears it 20 to 60
seconds later, depending on the stream and the buffers of the server and the player. This
module decides which song to show, from three paths:

1. The server hands over the title in the stream at the moment the listener hears it (a
   flip). When such a title names a song of the feed, the station is proven: that song is
   shown from the flip on, with a progress bar that starts at the flip. A song the feed lists
   up to a minute after the flip still matches; the first title of a stream, heard from the
   middle of a song, names it up to a minute after its end. The proof is kept per station
   (``Proof``). On a proven station only the stream decides:
   a song the feed lists but the stream never names is not shown, and a title the feed does
   not list yet is shown as text. When the feed gives (nearly) every song the same length,
   that length is a placeholder: there is no progress bar and the song stays until the next
   title.
2. A stream of HLS always takes the clock: the song of the feed that was playing some seconds
   ago is shown, from the start the server's player has behind the live edge. Its stream titles
   (the provider reads them) never name a song here, as they run too far behind to be trusted;
   they only serve the feed-down fallback.
3. Anything else shows nothing of the feed's songs (the station shows) until a flip names a
   song, which makes it path 1. A station whose titles never can (``Proof``) is shown by the
   clock: the song of the feed that was playing 20 seconds ago. It may then show a song the
   feed lists but the station never airs.

Only path 1 knows when the song starts, so only path 1 has a progress bar. The decision is
the pure function ``shown_item``; ``Session`` holds what it needs per stream.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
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
# a flip names a song that started up to this long after it: any more is a title the station
# sent long after the song began
MAX_FLIP_AGE_SECONDS: Final[int] = 150
# a flip names a song the feed lists up to this long after the flip: a stream ahead of the feed
MAX_FEED_LAG_SECONDS: Final[int] = 60
# a flip that names no song yet waits this long for the feed to list it
FLIP_KEEP_SECONDS: Final[int] = 180
# a shown song stays after its end by this much, so the next flip decides when it goes
HOLD_EXTRA_SECONDS: Final[int] = 10
# a song or text shown from a flip, when the lengths of the feed are placeholders, stays this long
HOLD_CAP_SECONDS: Final[int] = 720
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
# a new stream of a station that played this recently goes on with what was shown (a speaker move)
CARRY_SECONDS: Final[int] = 60
# the states of the proof of a station
PROVEN: Final = "proven"
UNPROVABLE: Final = "unprovable"
UNKNOWN: Final = "unknown"
# how long the provider remembers a proof
PROOF_CACHE_SECONDS: Final[int] = 604800
# a station is unprovable when its titles name no artist: this many different ones, over this
# long, while the feed moved past this many songs it timed
UNPROVABLE_TITLES: Final[int] = 3
UNPROVABLE_SPAN_SECONDS: Final[int] = 240
UNPROVABLE_SONGS: Final[int] = 2
# or when no flip proved it in this long, and this many song flips named nothing
UNPROVABLE_WAIT_SECONDS: Final[int] = 360
UNPROVABLE_UNMATCHED: Final[int] = 2
# the flips that named nothing are this far apart: two adverts of one break are one
UNPROVABLE_APART_SECONDS: Final[int] = 120
# a song flip that was never judged (the feed never moved on) is forgotten after this
PENDING_SECONDS: Final[int] = 900
# a song flip that named nothing is judged this long after it: the feed may list the song late
FLIP_JUDGED_SECONDS: Final[int] = MAX_FEED_LAG_SECONDS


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
    # the time of the last flip that named a song; later flips are weighed again
    flip_time: float = 0.0
    # the last song a flip named, kept while its text is shown
    last_item: Item | None = None


@dataclass
class Session:
    """What the provider keeps for one playing stream until it starts over."""

    timeline: dict[float, Item] = field(default_factory=dict)
    flips: list[Flip] = field(default_factory=list)
    held: Held | None = None
    busy: bool = False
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
    # the segment whose head was read last
    hls_last_segment: str | None = None
    # the segment whose title was handed over last
    hls_handed: str | None = None
    # when the provider last showed something for this stream
    seen: float = 0.0

    def carry(self, before: Session | None, now: float) -> Session:
        """
        Go on from the last stream of the same station, as after a speaker move.

        Shortly after, the song shown stays, until the stream names the next: the title of the
        song that plays on is often lost when the new stream starts.

        :param before: The last session of the station, if any.
        :param now: The current time, in seconds since the epoch.
        """
        if before is not None and now - before.seen <= CARRY_SECONDS:
            self.held, self.timeline = before.held, dict(before.timeline)
        return self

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

    def observe(
        self,
        data: dict[str, Any],
        elapsed: float,
        now: float,
        mono: float,
        *,
        record: bool = True,
    ) -> str | None:
        """
        Record a flip when the server hands over a new title, before anything else runs.

        :param data: The data of the stream details.
        :param elapsed: The seconds the listener has heard, as the server gives them.
        :param now: The time of this callback, in seconds since the epoch.
        :param mono: The monotonic clock, as the server dates the titles it read.
        :param record: False for an HLS stream: no title is taken as a flip.
        :return: What was made of a new title (to compare the titles with the flips), else None.
        """
        kind = None
        title = data.get(STREAMDETAILS_INBAND_TITLE_KEY)
        title = title if isinstance(title, str) and title else None
        if title != self.last_inband and title is not None:
            # the first title of a stream, also one the server held from before it
            first = self.last_inband is None or elapsed < TUNE_IN_SECONDS
            # the server removes a title from its list before it calls the provider, so a
            # real flip was in the list of the call before; a title it applied after the
            # wait for a position that never came is no flip of a song
            read = self.snapshot.get(title)
            heard = read is not None and mono - read < INBAND_TITLE_MAX_LEAD_SECONDS - 5
            if record and (first or heard):
                self.flips.append(Flip(title, now, first))
            kind = "flip, first" if first else "flip" if heard else "no flip, never heard"
            if not record:
                kind = "no flip (HLS)"
        if title is not None:
            self.last_inband = title
        self.snapshot = {
            entry[2]: entry[1] for entry in data.get(STREAMDETAILS_PENDING_INBAND_TITLES_KEY) or []
        }
        self.last_elapsed = elapsed
        del self.flips[:-10]
        return kind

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
    """
    Return the song a flip names: the latest that started shortly before it, or just after.

    The first title of a stream is heard from the middle of a song, so it names a song up to a
    minute after its end instead of up to 150 seconds after its start.
    """
    ends = _ends(timeline, helpers.placeholder_lengths(timeline)) if flip.first else {}
    found = [
        item
        for item in timeline
        if (
            flip.time <= ends[item] + TUNE_IN_RELEASE_SECONDS
            if flip.first
            else flip.time - item.start <= MAX_FLIP_AGE_SECONDS
        )
        and flip.time - item.start >= -MAX_FEED_LAG_SECONDS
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
    clock: bool = True,
    station: str = "",
) -> Held | None:
    """
    Return what to show now, or None when the feed's own non-song item or the station should.

    A song named by a flip is shown from the flip until its end plus a margin, and only a
    different song named by a later flip, or the end of the margin, replaces it. Nothing ever
    steps back to an earlier song than the one shown. Without a flip, on a station that is
    not proven, the song that played ``delay`` seconds ago is shown, without a progress bar,
    unless the station may not use the clock: then nothing is.

    On a proven station the stream's title decides: a song flip that names neither the shown
    song nor an earlier song of the feed ends the hold, and its title shows as text until the
    feed lists the song. When the hold ends, nothing is shown, so the feed's own item or the
    station shows: the feed also lists songs that never air, and the stream is the proof.

    When the feed gives (nearly) every song the same length, the length is a placeholder: no
    progress bar, and a song stays until the stream says otherwise, up to ``HOLD_CAP_SECONDS``.

    :param timeline: The timed songs of the feed.
    :param flips: The titles heard, oldest first.
    :param held: What was shown the last time.
    :param now: The current time, in seconds since the epoch.
    :param delay: How far behind the feed the stream is, for a song without a flip.
    :param proven: Whether a flip named a song of this station before.
    :param clock: Whether a station that is not proven may show the song of the clock.
    :param station: The name of the station, whose name in a title is no artist.
    """
    songs = list(timeline)
    placeholder = helpers.placeholder_lengths(songs)
    held = _flip_held(songs, flips, held, placeholder=placeholder)
    if (
        held
        and held.icy
        and held.item
        and now <= held.until
        and not _replaced(songs, flips, held, held.item, station)
    ):
        return held
    if proven:
        # the flips are forgotten after FLIP_KEEP_SECONDS, a text stays up to the cap
        if text := _text_held(songs, flips, held, now, station):
            return text
        return held if held and held.icy and held.text and now <= held.until else None
    return _clock_held(songs, held, now - delay, placeholder=placeholder) if clock else None


def _song_flip(flip: Flip, station: str) -> bool:
    """Return whether a flip is a title with an artist: no first title, station name or ad marker."""
    shown = None if flip.first else helpers.split_stream_title(flip.title, station)
    return shown is not None and shown.artist is not None


def _replaced(
    songs: list[Item], flips: Sequence[Flip], held: Held, shown: Item, station: str
) -> bool:
    """
    Return whether a newer song flip ends the hold of a song.

    The flip must name neither the shown song nor an earlier song of the feed (a stale title).
    """
    return any(
        flip.time > held.flip_time
        and _song_flip(flip, station)
        and not names_item(shown, flip.title)
        and not any(i.start < shown.start and names_item(i, flip.title) for i in songs)
        for flip in flips
    )


def _steps_back(held: Held | None, item: Item) -> bool:
    """
    Return whether showing a song would go back, or show a song twice after its hold.

    A song of the clock only gives way to one that ended before it started: a jingle that
    plays inside a song is not an earlier song.
    """
    shown = (held.item or held.last_item) if held else None
    if not (held and shown):
        return False
    if not held.icy:
        return item.stop <= shown.start
    return item.start < shown.start or item == shown


def _flip_held(
    songs: list[Item], flips: Sequence[Flip], held: Held | None, *, placeholder: bool
) -> Held | None:
    """Return the song shown after the flips: the latest song they name, or what was shown."""
    for flip in flips:
        if held and flip.time <= held.flip_time:
            continue
        item = _match(songs, flip)
        # a heard song overrides the clock, which is a guess, but never goes back on another heard
        if item is None or (held and held.icy and _steps_back(held, item)):
            continue
        if placeholder:
            until = flip.time + HOLD_CAP_SECONDS
        else:
            until = flip.time + item.duration
            if flip.first:
                # heard from the middle, the song ends sooner than a whole song after the flip
                until = min(until, item.stop + TUNE_IN_RELEASE_SECONDS)
            until += HOLD_EXTRA_SECONDS
        # the first title of a stream is not the start of its song, and a placeholder length
        # is no length: no progress bar
        heard = None if flip.first or placeholder else flip.time
        held = Held(item, heard, until, icy=True, flip_time=flip.time, last_item=item)
    return held


def _text_held(
    songs: list[Item], flips: Sequence[Flip], held: Held | None, now: float, station: str
) -> Held | None:
    """Return the newest song flip no song names, as text; None when there is none to show."""
    last = (held.item or held.last_item) if held else None
    floor = held.flip_time if held else 0.0
    for flip in reversed(flips):
        if flip.time <= floor or now - flip.time >= HOLD_CAP_SECONDS:
            break
        if not _song_flip(flip, station) or _match(songs, flip):
            continue
        # the song before again, after a title that named none, is no new song; nor is an
        # earlier song of the feed sent again (a stale title)
        if last and (
            names_item(last, flip.title)
            or any(i.start < last.start and names_item(i, flip.title) for i in songs)
        ):
            continue
        until = flip.time + HOLD_CAP_SECONDS
        return Held(None, None, until, icy=True, text=flip.title, flip_time=floor, last_item=last)
    return None


def _ends(songs: Sequence[Item], placeholder: bool) -> dict[Item, float]:  # noqa: FBT001
    """Return when each song ends: by the feed, or where the next listed starts for placeholders."""
    # a placeholder length is no end: a song ends when the next one listed starts
    # (the newest, with no next one, at twice the length: past a song of the placeholder
    # length, a guess for the short placeholders some stations send)
    common = Counter(item.duration for item in songs).most_common(1)[0][0] if songs else 0
    return {
        item: min((s.start for s in songs if s.start > item.start), default=item.start + 2 * common)
        if placeholder
        else item.stop
        for item in songs
    }


def _clock_held(
    songs: list[Item], held: Held | None, behind: float, *, placeholder: bool
) -> Held | None:
    """Return the song that played at a time, without a bar; the one shown while it still plays."""
    ends = _ends(songs, placeholder)
    covering = [item for item in songs if item.start <= behind < ends[item]]
    if not covering:
        return None
    item = max(covering, key=lambda item: item.start)
    # a song that plays inside the one shown (a jingle) does not replace it; one that
    # starts before the shown song ends and runs on does
    if (
        held
        and not held.icy
        and held.item
        and held.item in covering
        and ends[item] <= ends[held.item]
    ):
        return held
    if _steps_back(held, item):
        return None if held and held.icy else held
    # the flips are weighed again on every call, so the time of the last matched one stays
    return Held(item, None, ends[item], flip_time=held.flip_time if held else 0.0)


@dataclass
class Proof:
    """
    What is known of a station: whether its titles name the songs of its feed.

    ``proven``: a flip named a song of the feed, so the stream decides there. ``unprovable``: the
    titles can't, so the clock shows. ``unknown``: not yet; nothing of the feed's songs shows.
    A station is unprovable when its titles name no artist (three different ones over four
    minutes) while the feed moved past two songs it timed; the provider remembers that and any
    proof. Without the two songs, or when two song flips named nothing in six minutes while the
    feed answered, it holds for this run only. Any later match proves the station. All counters
    are per station and per run of the server, whichever streams of it play.
    """

    state: str = UNKNOWN
    # the state is to be remembered now
    dirty: bool = False
    # whether the remembered state is unprovable
    cached: bool = False
    began: float | None = None
    matched_at: float = 0.0
    # the flips up to this time are counted
    counted: float = 0.0
    # song flips waiting to be judged, by title and time (to 5 s): streams of one station
    # that heard the same title collapse into one
    pending: dict[tuple[str, int], Flip] = field(default_factory=dict)
    last_unmatched: float = -UNPROVABLE_APART_SECONDS
    titles: set[str] = field(default_factory=set)
    titles_from: float = 0.0
    titles_to: float = 0.0
    with_artist: bool = False
    passed: set[float] = field(default_factory=set)
    unmatched: int = 0

    def load(self, state: Any) -> None:
        """Take a state the provider remembered."""
        if state in (PROVEN, UNPROVABLE):
            self.state = state
            self.cached = state == UNPROVABLE

    def update(
        self,
        flips: Sequence[Flip],
        songs: Iterable[Item],
        held: Held | None,
        now: float,
        station: str,
    ) -> None:
        """
        Weigh what the stream and the feed said so far.

        :param flips: The titles heard, oldest first.
        :param songs: The timed songs of the feed.
        :param held: What is shown now.
        :param now: The current time, in seconds since the epoch.
        :param station: The name of the station.
        """
        timeline = sorted(songs, key=lambda item: item.start)
        if self.began is None:
            self.began = now
        if held and held.icy and held.item and held.flip_time != self.matched_at:
            self.matched_at = held.flip_time
            self.state, self.dirty, self.cached = PROVEN, True, False
        if self.state == PROVEN:
            return
        self.passed.update(i.start for i in timeline[:-1] if i.start > self.began)
        for flip in flips:
            if flip.time > self.counted:
                self._count(flip, station)
        self.counted = max([self.counted, *(f.time for f in flips)])
        self._judge(timeline, now)
        if self.state == UNKNOWN and (
            now - self.began >= UNPROVABLE_WAIT_SECONDS and self.unmatched >= UNPROVABLE_UNMATCHED
        ):
            self.state = UNPROVABLE
        if (
            not self.with_artist
            and len(self.titles) >= UNPROVABLE_TITLES
            and self.titles_to - self.titles_from >= UNPROVABLE_SPAN_SECONDS
        ):
            self.state = UNPROVABLE
            if len(self.passed) >= UNPROVABLE_SONGS and not self.cached:
                self.dirty = self.cached = True

    def _judge(self, timeline: list[Item], now: float) -> None:
        """Count the song flips that named nothing, each once, when the feed had time and moved on."""
        for key, flip in sorted(self.pending.items(), key=lambda e: e[1].time):
            if now - flip.time > PENDING_SECONDS:
                del self.pending[key]
            elif now >= flip.time + FLIP_JUDGED_SECONDS and any(
                i.start > flip.time for i in timeline
            ):
                del self.pending[key]
                if (
                    _match(timeline, flip) is None
                    and flip.time - self.last_unmatched >= UNPROVABLE_APART_SECONDS
                ):
                    self.unmatched += 1
                    self.last_unmatched = flip.time

    def _count(self, flip: Flip, station: str) -> None:
        """Count a title: with an artist, or one of the different ones without."""
        shown = helpers.split_stream_title(flip.title, station)
        # an id such as 17537 - 15706 has no artist either
        if shown is not None and shown.artist and any(c.isalpha() for c in shown.artist):
            self.with_artist = True
            if not flip.first and _song_flip(flip, station):
                self.pending[_key(flip.title), int(flip.time // 5)] = flip
            return
        if not self.titles:
            self.titles_from = flip.time
        self.titles.add(_key(flip.title))
        self.titles_to = flip.time


def metadata_of(held: Held, now: float, station: str = "") -> StreamMetadata | None:
    """
    Return the stream metadata of what is shown.

    :param held: What to show.
    :param now: The current time, in seconds since the epoch.
    :param station: The name of the station, never the artist of a title of the stream.
    """
    if held.item is None:
        return helpers.split_stream_title(held.text or "", station)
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
    Return whether a stream is HLS: it follows the feed with a fixed delay, not its titles.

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
