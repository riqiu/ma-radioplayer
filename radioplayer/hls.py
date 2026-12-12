"""
Read the title of an HLS radio stream from its playlists.

No I/O here: the provider fetches the text, this module picks the playlist, the segment ffmpeg
reads now and the title that segment's ID3 tag or `#EXTINF` line carries.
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
_COMMENT = re.compile(r'comment="([^"]*)"')
# the ids of the ads of the jpbg streams
_AD_IDS = ("COMinsert", "VASTAdButler")
# a Triton `TLEN` above this (15 minutes, in ms) is no length: Tomorrowland sends a unix timestamp
_MAX_AD_MS = 900_000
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


def _id3_text(frame: bytes) -> str:
    """Return the text of a frame body: an encoding byte, then the text."""
    codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(frame[0], "latin-1")
    return frame[1:].decode(codec, errors="replace").replace("\ufeff", "")


def _syncsafe(raw: bytes) -> int:
    """Return a size of 7 bits per byte."""
    size = 0
    for byte in raw:
        size = (size << 7) | (byte & 0x7F)
    return size


def _id3_frames(tag: bytes) -> dict[str, str] | None:
    """
    Return the frames the title needs from an ID3v2.3/2.4 tag: TIT2, TPE1 and TXXX cue_type.

    A tag longer than the bytes given is read as far as it goes; None when there is no tag.
    """
    if len(tag) < 10 or tag[:3] != b"ID3" or tag[3] not in (3, 4):
        return None
    version = tag[3]
    end = min(len(tag), 10 + _syncsafe(tag[6:10]))
    pos = 10
    if tag[5] & 0x40:  # an extended header comes first
        pos += _syncsafe(tag[10:14]) if version == 4 else int.from_bytes(tag[10:14]) + 4
    frames: dict[str, str] = {}
    while pos + 10 <= end and tag[pos] != 0:
        name = tag[pos : pos + 4].decode("latin-1")
        raw = tag[pos + 4 : pos + 8]
        length = _syncsafe(raw) if version == 4 else int.from_bytes(raw)
        body = tag[pos + 10 : pos + 10 + length]
        if version == 4 and tag[pos + 9] & 0x01:  # a data length indicator comes first
            body = body[4:]
        pos += 10 + length
        if len(body) < 2 or name not in ("TIT2", "TPE1", "TXXX", "TLEN"):
            continue
        text = _id3_text(body)
        if name != "TXXX":
            frames[name] = text.split("\x00")[0].strip()
        else:
            key, _, value = text.partition("\x00")
            if key in ("cue_type", "cue_time_start"):
                frames[key] = value.strip("\x00").strip()
    return frames


def _section(payload: bytes) -> bytes:
    """Return the table section of a TS packet with a table start."""
    return payload[1 + payload[0] :]


def _pmt_pid(section: bytes) -> int | None:
    """Return the PID of the first program's PMT in a PAT section."""
    for i in range(8, len(section) - 7, 4):
        if int.from_bytes(section[i : i + 2]):
            return int.from_bytes(section[i + 2 : i + 4]) & 0x1FFF
    return None


def _es_pid(section: bytes) -> int | None:
    """Return the PID of the first stream of type 0x15 (metadata in PES) in a PMT section."""
    end = min(len(section), 3 + (int.from_bytes(section[1:3]) & 0x0FFF) - 4)
    i = 12 + (int.from_bytes(section[10:12]) & 0x0FFF)
    while i + 5 <= end:
        if section[i] == 0x15:
            return int.from_bytes(section[i + 1 : i + 3]) & 0x1FFF
        i += 5 + (int.from_bytes(section[i + 3 : i + 5]) & 0x0FFF)
    return None


def _ts_id3(head: bytes) -> bytes:  # noqa: C901 - one pass over the packets
    """Return the ID3 tag in an MPEG-TS head: PAT, PMT, then the PES of the stream type 0x15 PID."""
    pmt_pid = es_pid = None
    pes = bytearray()
    for start in range(0, len(head) - 187, 188):
        packet = head[start : start + 188]
        offset = 5 + packet[4] if packet[3] & 0x20 else 4
        if packet[0] != 0x47:
            break
        if not packet[3] & 0x10 or offset >= 188:
            continue
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        payload = packet[offset:]
        unit_start = bool(packet[1] & 0x40)
        if pid == 0 and unit_start and pmt_pid is None:
            pmt_pid = _pmt_pid(_section(payload))
        elif pid == pmt_pid and unit_start and es_pid is None:
            es_pid = _es_pid(_section(payload))
        elif pid == es_pid and es_pid is not None:
            if unit_start and pes:
                break  # the next PES: the first one is whole
            if unit_start:
                if payload[:3] != b"\x00\x00\x01" or len(payload) < 9:
                    break
                payload = payload[9 + payload[8] :]
            elif not pes:
                continue
            pes += payload
    return bytes(pes)


def id3_title(head: bytes) -> str | None:
    """
    Return the title an ID3 tag at the start of a segment names, None when it names none.

    The tag sits at byte 0 of packed audio, or in the PES of an MPEG-TS stream type 0x15 PID.
    A tag of an ad (`TXXX cue_type` = `ad`) names none.

    :param head: The first bytes of the segment.
    """
    return _frames_title(_head_frames(head))


def _head_frames(head: bytes) -> dict[str, str] | None:
    """Return the frames of the tag in a segment head."""
    return _id3_frames(_ts_id3(head) if head[:1] == b"\x47" else head)


def _frames_title(frames: dict[str, str] | None) -> str | None:
    """Return the title of the frames of a tag."""
    if not frames or frames.get("cue_type") == "ad":
        return None
    title = frames.get("TIT2")
    if not title:
        return None
    artist = frames.get("TPE1")
    if not artist or artist.casefold() == title.casefold():
        return title
    return f"{artist} - {title}"


def ad_marker(head: bytes | None, extinf_line: str) -> tuple[str, float] | None:
    """
    Return the start and length in seconds of the ad a segment marks, None when it is no ad.

    A Triton tag (`TXXX cue_type` = `ad`) gives the start in `cue_time_start` and the length in
    `TLEN`; a jpbg `#EXTINF` has `comment="<id>-<unix start>-<seconds>"` with an ad id. A length
    that is unknown is 0.0; an ad without a start is left out, as the address would restart it.

    :param head: The first bytes of the segment, None when they were not read.
    :param extinf_line: The `#EXTINF` line of the segment.
    """
    frames = _head_frames(head) if head else None
    if frames and frames.get("cue_type") == "ad":
        start = frames.get("cue_time_start")
        if not start:
            return None
        try:
            millis = int(frames.get("TLEN", ""))
        except ValueError:
            millis = 0
        return start, millis / 1000 if 0 < millis <= _MAX_AD_MS else 0.0
    found = _COMMENT.search(extinf_line)
    parts = found.group(1).rsplit("-", 2) if found else []
    if len(parts) != 3 or not parts[0].startswith(_AD_IDS) or not parts[1]:
        return None
    try:
        seconds = float(parts[2])
    except ValueError:
        return None
    return parts[1], seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def segment_title(segment: Segment, head: bytes | None = None) -> str | None:
    """
    Return the cleaned title of a segment, None when it names no song.

    The ID3 tag wins over the `#EXTINF` line; a segment whose tag marks an ad names none.

    :param segment: The segment the server reads now.
    :param head: The first bytes of the segment, None when they were not read.
    """
    frames = _head_frames(head) if head else None
    if frames and frames.get("cue_type") == "ad":
        return None
    title = _frames_title(frames) or extinf_title(segment.extinf)
    return clean_stream_title(title) or None if title else None
