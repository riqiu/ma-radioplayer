"""
Read the title of an HLS radio stream from its playlists.

No I/O here: the provider fetches the text, this module picks the playlist, the segment ffmpeg
reads now and the title that segment's `#EXTINF` line carries.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urljoin

from music_assistant.controllers.streams import constants
from music_assistant.helpers.audio import parse_extinf_metadata
from music_assistant.helpers.util import clean_stream_title

# the server starts ffmpeg this far ahead of real time, and at least this many segments behind
HLS_INPUT_BURST: Final[int] = getattr(constants, "HLS_RADIO_INPUT_BURST", 12)
HLS_MIN_START_SEGMENTS: Final[int] = getattr(constants, "HLS_RADIO_MIN_START_SEGMENTS", 3)
# the pace when a playlist has not said its target duration yet
DEFAULT_TARGET_SECONDS: Final[float] = 6.0
# a longer target duration is a mistake of the playlist
MAX_TARGET_SECONDS: Final[float] = 60.0

_ATTRIBUTE = re.compile(r'\w+="')
_BANDWIDTH = re.compile(r"BANDWIDTH=(\d+)")


@dataclass(frozen=True)
class Segment:
    """A segment of a media playlist."""

    url: str
    duration: float
    extinf: str


@dataclass(frozen=True)
class Playlist:
    """A media playlist: its segments, oldest first, and the longest a segment may last."""

    segments: list[Segment]
    target_duration: float


def media_playlist_url(master_text: str, base_url: str) -> str | None:
    """
    Return the media playlist the server plays, or None when the text is one itself.

    The server takes the variant with the highest bandwidth and never follows `#EXT-X-MEDIA`.

    :param master_text: The text of the playlist the station address gives.
    :param base_url: The address that text came from, after redirects.
    """
    if "#EXTINF" in master_text:
        return None
    best: tuple[int, str] | None = None
    bandwidth: int | None = None
    for raw in master_text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            found = _BANDWIDTH.search(line)
            bandwidth = int(found.group(1)) if found else 0
        elif line and not line.startswith("#") and bandwidth is not None:
            if best is None or bandwidth > best[0]:
                best = (bandwidth, line)
            bandwidth = None
    return urljoin(base_url, best[1]) if best else None


def parse_playlist(media_text: str, base_url: str) -> Playlist:
    """
    Return the segments of a media playlist.

    :param media_text: The text of the media playlist.
    :param base_url: The address it came from, after redirects, that relative segments follow.
    """
    segments: list[Segment] = []
    target = DEFAULT_TARGET_SECONDS
    pending: tuple[float, str] | None = None
    for raw in media_text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                value = float(line.partition(":")[2])
            except ValueError:
                continue
            if math.isfinite(value) and value > 0:
                target = min(value, MAX_TARGET_SECONDS)
        elif line.startswith("#EXTINF:"):
            try:
                pending = (float(line[8:].partition(",")[0]), line)
            except ValueError:
                pending = None
        elif line and not line.startswith("#") and pending is not None:
            segments.append(Segment(urljoin(base_url, line), pending[0], pending[1]))
            pending = None
    return Playlist(segments, target)


def behind_seconds(start_seconds: float | None, target_duration: float) -> float:
    """
    Return how far behind the live edge ffmpeg reads.

    :param start_seconds: Where the server started behind the edge, None when it did not say.
    :param target_duration: The target duration of the playlist.
    """
    start = HLS_MIN_START_SEGMENTS * target_duration if start_seconds is None else start_seconds
    return max(start - HLS_INPUT_BURST, 0)


def read_point(segments: list[Segment], behind: float) -> Segment | None:
    """
    Return the segment that holds the point `behind` seconds before the live edge.

    :param segments: The segments of the playlist, oldest first.
    :param behind: The seconds behind the edge; 0 gives the newest segment.
    """
    covered = 0.0
    for count, segment in enumerate(reversed(segments), start=1):
        covered += segment.duration
        if covered >= behind:
            return segments[-count]
    return segments[0] if segments else None


def extinf_title(line: str) -> str | None:
    """
    Return the title an `#EXTINF` line names, as the server reads it.

    Plain text counts only as `Artist - Title`: `no desc` and programme text name no song.

    :param line: The `#EXTINF:<duration>,<text>` line.
    """
    metadata = parse_extinf_metadata(line)
    title = metadata.get("title")
    if not title:
        return None
    if _ATTRIBUTE.search(line):
        artist = metadata.get("artist")
        return f"{artist} - {title}" if artist else title
    return title if " - " in title else None


def segment_title(segment: Segment) -> str | None:
    """
    Return the cleaned title of a segment, None when it names no song.

    :param segment: The segment the server reads now.
    """
    title = extinf_title(segment.extinf)
    return clean_stream_title(title) or None if title else None
