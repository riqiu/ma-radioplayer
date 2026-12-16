"""
Replays of recorded stations through the decision which song to show.

A recording (``tests/recordings``) holds the feed answers and the stream titles of a station as
they came. The replay feeds them to ``Session``, ``Proof`` and ``shown_item`` like the provider
does and grades what would be shown every 5 s against the title the stream carries then.
"""

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from radioplayer import helpers, sync
from radioplayer.sync import Flip, Proof, Session, shown_item

RECORDINGS = Path(__file__).parent / "recordings"
TICK = 5
# the first title of a stream names the song playing, and the feed lists it at most a minute
# after (``MAX_FEED_LAG_SECONDS``): the recordings are proven within one tick of that
PROOF_LIMIT_SECONDS = sync.MAX_FEED_LAG_SECONDS


@dataclass
class Result:
    """What a replay found."""

    station: str = ""
    # seconds with a song or text shown that the stream does not name
    wrong: float = 0
    # seconds before the proof, with nothing shown while the stream names a song
    blank: float = 0
    # seconds from the first call to the proof, None when never proven
    proof_after: float | None = None
    # seconds from the first call to the moment the station became unprovable, and its last state
    unprovable_after: float | None = None
    final: str = sync.UNKNOWN
    shown: Counter[str] = field(default_factory=Counter)
    wrongs: list[tuple[float, str, str]] = field(default_factory=list)


def _key(text: Any) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", folded.casefold())


def replay(  # noqa: C901, PLR0912, PLR0915 - one loop that mirrors the provider
    path: Path,
    *,
    move: str | None = None,
    at: Callable[[list[Flip]], float] | None = None,
) -> Result:
    """
    Replay a recording.

    :param path: The recording.
    :param move: None for a plain play; ``speaker`` for a new stream that carries the held song
        and has lost the title of the song that plays on; ``restart`` for a new run of Music
        Assistant that remembers the proof but nothing else.
    :param at: Gives the time of the move from the titles of the recording.
    """
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    result = Result(station=next(r["name"] for r in rows if r["kind"] == "station"))
    station = result.station
    titles = [r for r in rows if r["kind"] == "icy" and r["title"].strip()]
    flips: list[Flip] = []
    for i, r in enumerate(titles):
        # the provider sees one title per call: two that came at once are a second apart
        flips.append(
            Flip(r["title"], max(r["t"], flips[-1].time + 1 if flips else 0), first=i == 0)
        )
    events = sorted(
        [(r["t"], 1, r) for r in rows if r["kind"] == "feed"] + [(f.time, 0, f) for f in flips],
        key=lambda e: (e[0], e[1]),
    )
    move_time = at(flips) if move and at else None
    session, proof = Session(), Proof()
    answers: list[dict[str, Any]] = []
    t, end, i = events[0][0], rows[-1]["t"], 0
    start = t
    while t <= end:
        if move_time is not None and t >= move_time:
            move_time = None
            if move == "speaker":
                # the title of the song that plays on is lost; the later ones arrive
                session = Session().carry(session, t)
            else:
                # the proof is remembered; the stream names the song playing (unless the title
                # is lost, as on a move), the feed answers
                session, proof = Session(), Proof(state=sync.PROVEN)
                playing = [f for f in flips if f.time <= t][-1]
                if move == "restart":
                    session.flips.append(Flip(playing.title, t + 1, first=True))
                session.add_feed(answers[-1], t)
        while i < len(events) and events[i][0] <= t:
            _, kind, row = events[i]
            if kind:
                prev = [{**p, "song": True} for p in row.get("prev", []) if p.get("startTime")]
                answers.append({"results": {"now": row["now"], "previous": prev}})
                session.add_feed(answers[-1], t)
            else:
                session.flips.append(row)
            i += 1
        held = shown_item(
            session.timeline.values(),
            session.flips,
            session.held,
            t,
            sync.DEFAULT_DELAY_SECONDS,
            proven=proof.state == sync.PROVEN,
            clock=proof.state == sync.UNPROVABLE,
            station=station,
        )
        proof.update(session.flips, session.timeline.values(), held, t, station)
        session.seen = t
        if held:
            session.held = held
        if proof.state == sync.PROVEN and result.proof_after is None:
            result.proof_after = t - start
        truth = next((f.title for f in reversed(flips) if f.time <= t), "")
        # an id such as 287815 - 404954 names no song
        names_song = (m := helpers.split_stream_title(truth, station)) is not None and any(
            c.isalpha() for c in m.artist or ""
        )
        if proof.state == sync.UNPROVABLE and result.unprovable_after is None:
            result.unprovable_after = t - start
        if held and held.item is not None:
            bad = names_song and not sync.names_item(held.item, truth)
            result.shown[held.item.title] += TICK
        elif held:
            bad = names_song and _key(held.text) != _key(truth)
        else:
            bad = False
            if names_song and proof.state != sync.PROVEN:
                result.blank += TICK
        if bad:
            result.wrong += TICK
            result.wrongs.append((t - start, str(held and (held.item or held.text)), truth))
        t += TICK
    result.final = proof.state
    return result


def _middle(flips: list[Flip]) -> float:
    """Return a time in the middle of the second song of a recording."""
    return (flips[1].time + flips[2].time) / 2


# a recording is one line more here; the file is in tests/recordings
RECORDING_NAMES = ["bruce", "fmgold", "planet_rock"]


@pytest.mark.parametrize("name", RECORDING_NAMES)
def test_replay_plain_play(name: str) -> None:
    """The song shown is the one the stream names, from the proof on, and nothing before."""
    result = replay(RECORDINGS / f"{name}.jsonl")
    assert result.wrong == 0, result.wrongs
    assert result.proof_after is not None
    assert result.proof_after <= PROOF_LIMIT_SECONDS


@pytest.mark.parametrize("name", RECORDING_NAMES)
def test_replay_speaker_move(name: str) -> None:
    """A new stream that lost the title of the song playing keeps that song, never a wrong one."""
    result = replay(RECORDINGS / f"{name}.jsonl", move="speaker", at=_middle)
    assert result.wrong == 0, result.wrongs
    assert result.proof_after is not None


@pytest.mark.parametrize("move", ["restart", "restart_lost_title"])
@pytest.mark.parametrize("name", RECORDING_NAMES)
def test_replay_restart_of_the_server(name: str, move: str) -> None:
    """After a restart the proof is remembered: no queued song shows before the stream names one."""
    result = replay(RECORDINGS / f"{name}.jsonl", move=move, at=_middle)
    assert result.wrong == 0, result.wrongs


# stations whose titles are ids (287815 - 404954): never proven, the clock after a few minutes
UNPROVABLE_NAMES = ["nrj_hits"]


@pytest.mark.parametrize("name", UNPROVABLE_NAMES)
def test_replay_station_with_numeric_titles(name: str) -> None:
    """Titles that are ids never name a song: nothing shows, then the clock; never a wrong song."""
    result = replay(RECORDINGS / f"{name}.jsonl")
    assert result.proof_after is None
    assert result.final == sync.UNPROVABLE
    assert result.unprovable_after is not None
    assert result.unprovable_after <= 2 * sync.UNPROVABLE_SPAN_SECONDS
    assert result.wrong == 0, result.wrongs
    # the clock shows songs after the way out
    assert result.shown
