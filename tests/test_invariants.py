"""A property test of the decision which song to show, over random feeds and random titles."""

import random

import pytest

from radioplayer import helpers, sync
from radioplayer.helpers import Item
from radioplayer.sync import Flip, Held, names_item, shown_item

CASES = 2000
NOT_SONGS = ["AD 3", "STOP ADBREAK 2", "12345 - 6789", "Radio X", "Uw reclame in dit blok", ""]


def _songs(rng: random.Random) -> list[Item]:
    """Return songs of a feed: all of one length (placeholders) or of any length, some overlapping."""
    placeholder = rng.random() < 0.3
    songs, start = [], 1000.0
    for n in range(rng.randint(1, 8)):
        length = 180 if placeholder else rng.randint(30, 420)
        songs.append(Item(start, start + length, f"Song {n}", f"Artist {n % 3}", None))
        start += max(length + rng.randint(-20, 60), 1)
    return songs


def _flips(rng: random.Random, songs: list[Item]) -> list[Flip]:
    """Return titles heard: some name a song of the feed, in any order, the rest name none."""
    flips = []
    for _ in range(rng.randint(0, 6)):
        when = rng.uniform(940, songs[-1].stop + 120)
        if rng.random() < 0.7:
            song = rng.choice(songs)
            title = rng.choice([f"{song.artist} - {song.title}", f"{song.title} - {song.artist}"])
        else:
            title = rng.choice(NOT_SONGS)
        flips.append(Flip(title, when))
    flips.sort(key=lambda f: f.time)
    if flips and rng.random() < 0.5:
        flips[0] = Flip(flips[0].title, flips[0].time, first=True)
    return flips


def _plausible(held: Held, flips: list[Flip], songs: list[Item]) -> bool:
    """Return whether a flip names the song of a hold, within the window of its kind."""
    item = held.item
    assert item is not None
    placeholder = helpers.placeholder_lengths(songs)
    end = sync._ends(songs, placeholder)[item]  # noqa: SLF001
    for flip in flips:
        if flip.time != held.flip_time or not names_item(item, flip.title):
            continue
        late = end + sync.TUNE_IN_RELEASE_SECONDS if flip.first else item.start + 150
        if item.start - sync.MAX_FEED_LAG_SECONDS <= flip.time <= late:
            return True
    return False


@pytest.mark.parametrize("proven", [False, True])
def test_a_song_is_shown_only_when_a_flip_named_it(proven: bool) -> None:  # noqa: FBT001
    """
    On a station that is unknown or proven (no clock), a song is shown only as a flip named it.

    Over random feeds (placeholder lengths, overlaps, songs the stream never names) and random
    titles, at every call: what is shown is nothing or a hold from a flip (never the clock's
    song); a hold of a song has a flip of exactly its time whose title names the song, no earlier
    than 60 s before it starts and no later than 150 s after it starts (a first title:
    than a minute after its end), judged on the feed as it was when the song was taken; a text
    hold shows the title of a flip.
    """
    rng = random.Random(20261216)  # noqa: S311 - a fixed seed, no secret
    for case in range(CASES):
        songs = _songs(rng)
        flips = _flips(rng, songs)
        held: Held | None = None
        taken: tuple[float, object] | None = None
        for now in range(940, int(songs[-1].stop) + 400, 10):
            # the feed lists a song up to 40 s after it starts
            listed = [s for s in songs if s.start + (s.start % 40) <= now]
            known = [f for f in flips if f.time <= now]
            held = shown_item(listed, known, held, now, 20, proven=proven, clock=False) or held
            if held is None:
                continue
            assert held.icy, (case, now, held)
            if held.item is not None:
                if taken != (held.flip_time, held.item):
                    taken = (held.flip_time, held.item)
                    assert _plausible(held, known, listed), (case, now, held, known, listed)
                    newest = [f for f in known if f.time <= held.flip_time][-1]
                    assert names_item(held.item, newest.title), (case, now, held, newest)
            elif now <= held.until:
                assert held.text in {f.title for f in known}, (case, now, held)
