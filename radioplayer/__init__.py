"""
Radioplayer for Music Assistant: radio stations that show what really plays.

The stations come from the Radioplayer search of the countries the user picks, played from
the streams in Radioplayer's own list of live stations, or from the stations the user lists,
each with its stream and its Radioplayer id. While a station plays, the provider asks the
public Radioplayer feed what plays now and shows its artist, title and cover. The title in
the stream itself is only used while the feed can't be reached, as many stations leave the
last song in it during adverts and talk.
"""

from __future__ import annotations

import asyncio
import math
import time
import weakref
from collections.abc import AsyncGenerator, Sequence
from typing import TYPE_CHECKING, Any, Final, cast

import aiohttp
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    ProviderMapping,
    Radio,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.cache import use_cache
from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.helpers.audio import HTTP_HEADERS
from music_assistant.helpers.datetime import host_timezone_name
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.models.music_provider import MusicProvider

from . import hls, sync
from .helpers import (
    COUNTRIES,
    LANGUAGES,
    Station,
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
    split_stations,
    split_stream_title,
    station_prefix,
    timed_item,
)
from .sync import (
    PROOF_CACHE_SECONDS,
    PROVEN,
    UNPROVABLE,
    Proof,
    Session,
    delay_of,
    enabled,
    is_hls,
    metadata_of,
    shown_item,
)

try:
    from music_assistant.helpers.aiohttp_client import encoded_request_url
except ImportError:

    def encoded_request_url(url: str) -> str:  # type: ignore[misc]
        """Return the address as it is, for servers without the helper."""
        return url


if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.LIBRARY_RADIOS,
}

CONF_COUNTRIES: Final[str] = "countries"
CONF_STATIONS: Final[str] = "stations"
RECENT_FOLDER: Final[str] = "recent"
ALL_FOLDER: Final[str] = "all"
# a folder of All stations with more stations opens into folders by longer name prefixes
CROWDED_LETTER: Final[int] = 150
# how many tracks a song of Recently played offers from the user's music providers
SONG_SEARCH_LIMIT: Final[int] = 5
# the search answer when no country is picked
HINT_ID: Final[str] = "pick-country"
HINT: Final[str] = "Pick one or more countries in the Radioplayer settings"
FEED_URL: Final[str] = "https://core-search.radioplayer.cloud/{country}/qp/v4/events"
SEARCH_URL: Final[str] = "https://core-search.radioplayer.cloud/{country}/qp/v4/search"
# the live stations of Radioplayer's web player: all of a country, or the ones asked for
LIVE_STATIONS_URL: Final[str] = "https://play.radioplayer.org/api/live-stations"
# the old station directory, only for a station the live stations lack: it misses many
# stations and lists streams that are gone
SERVICE_URL: Final[str] = "https://mapi.radioplayer.cloud/api/{directory}/public/service/{rp_id}"
REQUEST_TIMEOUT: Final[aiohttp.ClientTimeout] = aiohttp.ClientTimeout(total=10)
# how long a stream may take to answer when a station has several to pick from
STREAM_CHECK_TIMEOUT: Final[aiohttp.ClientTimeout] = aiohttp.ClientTimeout(total=5)
# the stations of a country change seldom; a failed search is not kept
SEARCH_CACHE_SECONDS: Final[int] = 24 * 3600
# how long to leave the feed of a station alone after it failed
FEED_RETRY_SECONDS: Final[int] = 60
# how long past its poll time the last answer of the feed still stands in for one that
# failed; its songs end by their own times, after that the title of the stream shows
FEED_KEEP_SECONDS: Final[int] = 180
# a playlist is never read further than this
MAX_PLAYLIST_BYTES: Final[int] = 512 * 1024
# the start of a segment that holds its ID3 tag; the rest of the segment is audio
SEGMENT_HEAD_BYTES: Final[int] = 16 * 1024
# how often the server asks the provider what plays; the feed itself is asked at most
# as often as it says (pollNext), whatever the number of players on the station
STREAM_METADATA_UPDATE_INTERVAL: Final[int] = 5
# a flip of the title is acted on at once, but the clock decides the song of a stream
# without titles, and a song starts to be shown within this many seconds of its time
SYNC_METADATA_UPDATE_INTERVAL: Final[int] = 2


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider for one settings entry."""
    return RadioplayerProvider(mass, manifest, config, SUPPORTED_FEATURES)


def _retry_after(err: aiohttp.ClientResponseError) -> float:
    """Return the seconds a service asks to wait, 0 when it says none."""
    try:
        seconds = float((err.headers.get("Retry-After") if err.headers else None) or 0)
    except ValueError:
        return 0.0
    return min(max(seconds, 0.0), 3600.0) if math.isfinite(seconds) else 0.0


class RadioplayerProvider(MusicProvider):
    """Radio stations from Radioplayer and the settings, with what plays from its feed."""

    _countries: list[str]
    _stations: dict[str, Station]
    _throttler: Throttler
    # per station: until when the last answer of the feed holds, that answer (None when the
    # feed failed), and until when it may stand in for one that failed
    _feeds: dict[str, tuple[float, dict[str, Any] | None, float]]
    _feed_locks: dict[str, asyncio.Lock]
    # the stations whose feed failed and whose last answer stands in
    _kept: set[str]
    # until when Radioplayer asked to be left alone (a 429): it limits the whole server
    _wait_until: float
    # the name of each station that played, to know it in the titles of its stream
    _names: dict[str, str]
    # per playing stream, by the id of its stream details, until these are gone
    _sessions: dict[int, Session]
    # the last session of each station, for a new stream of it to go on from
    _last: dict[str, Session]
    # what is known of the proof of each station that played, loaded from the cache once
    _proofs: dict[str, Proof]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the settings of the provider: the countries to search and own stations."""
        return (
            ConfigEntry(
                key=CONF_COUNTRIES,
                type=ConfigEntryType.STRING,
                multi_value=True,
                options=[
                    ConfigValueOption(title=title, value=code)
                    for code, (_directory, title) in COUNTRIES.items()
                ],
                # the country of the server, when Radioplayer runs there
                default_value=default_countries(host_timezone_name(), self.mass.metadata.locale),
                required=False,
            ),
            ConfigEntry(
                key=CONF_STATIONS,
                type=ConfigEntryType.STRING,
                multi_value=True,
                default_value=[],
                required=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Read the countries and the stations from the settings."""
        countries = cast("list[str]", self.config.get_value(CONF_COUNTRIES) or [])
        self._countries = [str(code) for code in countries if str(code) in COUNTRIES]
        if not self._countries:
            self.logger.info("No country picked: the search finds no Radioplayer stations")
        lines = cast("list[str]", self.config.get_value(CONF_STATIONS) or [])
        self._stations, errors = parse_stations([str(line) for line in lines])
        for error in errors:
            self.logger.warning("Skipped a station: %s", error)
        # one search asks each country of the settings
        self._throttler = Throttler(rate_limit=5, period=1)
        self._feeds = {}
        self._feed_locks = {}
        self._kept = set()
        self._wait_until = 0.0
        self._names = {}
        self._sessions = {}
        self._last = {}
        self._proofs = {}

    @property
    def max_concurrent_streams(self) -> None:
        """Allow any number of streams at once: each station has its own server."""
        return None

    async def get_library_radios(self) -> AsyncGenerator[Radio]:
        """Return the stations of the settings; stations found by search are added by the user."""
        for station in self._stations.values():
            yield self._radio(station.item_id, station.name, station.logo_url)

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """
        Return a station.

        :param prov_radio_id: The id of the station.
        """
        if station := self._stations.get(prov_radio_id):
            return self._radio(station.item_id, station.name, station.logo_url)
        details = await self._station(*_catalog_id(prov_radio_id))
        if details is None:
            raise MediaNotFoundError(f"Unknown station: {prov_radio_id}")
        name, logo_url, _streams = details
        return self._radio(prov_radio_id, name, logo_url)

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Return the stations of the settings and of Radioplayer that match the search query.

        :param search_query: The text to find in the station names.
        :param media_types: The media types to search for.
        :param limit: The maximum number of stations to return.
        """
        result = SearchResults()
        query = search_query.strip()
        if MediaType.RADIO not in media_types or not query:
            return result
        found = {
            station.item_id: (station.item_id, station.name, station.logo_url)
            for station in self._stations.values()
            if query.lower() in station.name.lower()
        }
        for country in self._countries:
            if len(found) >= limit:
                break
            answer = await self._search_country(country, query.lower())
            for hit in parse_search(answer, country):
                # a station of the settings keeps its own name, stream and logo
                if hit[0] not in self._stations:
                    found.setdefault(hit[0], hit)
        result.radio = [self._radio(*hit) for hit in list(found.values())[:limit]]
        if not self._countries and not found:
            # without a country the search finds nothing: say why, as a station not to play
            hint = self._radio(HINT_ID, HINT, None)
            for mapping in hint.provider_mappings:
                mapping.available = False
            result.radio = [hint]
        return result

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Return the stations of the settings and the songs the stations played last.

        The root has the stations of the settings, a folder Recently played, with a folder
        per station of the settings or the library, which lists its last songs from the feed,
        and a folder All stations: every country, by language and first letter.
        A song opens the tracks that the music providers find for it, and the station.

        :param path: The path to browse, such as ``radioplayer://recent/056-5067``.
        """
        prefix, _, rest = path.partition("://")
        parts = [part for part in rest.split("/") if part]
        recent = f"{prefix}://{RECENT_FOLDER}"
        if not parts:
            return [
                *(
                    self._radio(station.item_id, station.name, station.logo_url)
                    for station in self._stations.values()
                ),
                self._folder(RECENT_FOLDER, recent, "Recently played"),
                self._folder(ALL_FOLDER, f"{prefix}://{ALL_FOLDER}", "All stations"),
            ]
        if parts[0] == ALL_FOLDER:
            return await self._all_stations(f"{prefix}://{ALL_FOLDER}", parts[1:])
        if parts[0] != RECENT_FOLDER:
            return []
        if len(parts) == 1:
            return [
                BrowseFolder(
                    item_id=item_id,
                    provider=self.instance_id,
                    path=f"{recent}/{item_id}",
                    name=name,
                    image=image,
                )
                for item_id, (name, image) in (await self._known_stations()).items()
            ]
        if len(parts) == 2:
            return await self._recently_played(parts[1], f"{recent}/{parts[1]}")
        return await self._song(parts[1], parts[2])

    def _folder(self, item_id: str, path: str, name: str) -> BrowseFolder:
        """Return a folder of the browse tree."""
        return BrowseFolder(item_id=item_id, provider=self.instance_id, path=path, name=name)

    async def _all_stations(self, path: str, parts: list[str]) -> list[BrowseFolder | Radio]:
        """
        Return a level of All stations: the countries, the languages, then the letters.

        Every country is listed, those of the settings first; a country whose stations
        speak several languages has a folder per language before the letters.

        :param path: The path of All stations.
        :param parts: The rest of the path: the country, the language (when several), the letter.
        """

        def folder(rel: str, name: str) -> BrowseFolder:
            return self._folder(rel, f"{path}/{rel}", name)

        if not parts:
            others = sorted(set(COUNTRIES) - set(self._countries), key=lambda c: COUNTRIES[c][1])
            return [folder(c, COUNTRIES[c][1]) for c in [*self._countries, *others]]
        if parts[0] not in COUNTRIES:
            return []
        # rel is the path below All stations, and the id of the folder
        country, parts, rel = parts[0], parts[1:], f"{parts[0]}/"
        answer = await self._live_stations(country)
        language = None
        if len(languages := service_languages(answer)) > 1:
            if not parts:
                return [folder(f"{rel}{lang}", LANGUAGES.get(lang, lang)) for lang in languages]
            if parts[0] not in languages:
                return []
            language, parts, rel = parts[0], parts[1:], f"{rel}{parts[0]}/"
        return self._letters(path, rel, parts, parse_services(answer, country, language))

    def _letters(
        self,
        path: str,
        rel: str,
        parts: list[str],
        letters: dict[str, list[tuple[str, str, str | None, str | None]]],
    ) -> list[BrowseFolder | Radio]:
        """
        Return a level of a country (or language) of All stations: its letters, or a letter.

        :param path: The path of All stations.
        :param rel: The path of the country (and language) below it, ending in a slash.
        :param parts: The rest of the path: the letter, then the prefixes of a crowded letter.
        :param letters: The stations of the country (and language) by first letter.
        """

        def folder(rel: str, name: str) -> BrowseFolder:
            return self._folder(rel, f"{path}/{rel}", name)

        if not parts:
            # the folder of # is called other, as a # would end a path
            return [folder(f"{rel}{'other' if k == '#' else k}", k) for k in letters]
        letter = "#" if parts[0] == "other" else parts[0].upper()
        stations = letters.get(letter, [])
        if len(parts) > 1:
            # a folder below a letter only exists when the letter is crowded
            if len(stations) <= CROWDED_LETTER:
                return []
            prefix = parts[-1].upper()
            stations = [s for s in stations if station_prefix(s[1], len(prefix)) == prefix]
        if len(stations) > CROWDED_LETTER and (
            groups := split_stations(stations, len(parts[-1]) if len(parts) > 1 else 1)
        ):
            # a name that ends here (Radio 1 beside Radio 10) is a station, not a folder
            longest = max(map(len, groups))
            return [
                *(folder(f"{rel}{'/'.join(parts)}/{k}", k) for k in groups if len(k) == longest),
                *(self._hit(*s) for k, g in groups.items() if len(k) < longest for s in g),
            ]
        return [self._hit(*station) for station in stations]

    def _hit(self, item_id: str, name: str, logo: str | None, slogan: str | None) -> Radio:
        """Return the radio item of a listed station, as in the settings when it is there."""
        station = self._stations.get(item_id)
        if station:
            name, logo = station.name, station.logo_url
        return self._radio(item_id, name, logo, slogan)

    async def _known_stations(self) -> dict[str, tuple[str, MediaItemImage | None]]:
        """Return the name and logo of the stations of the settings and of the library."""
        stations = {
            s.item_id: (s.name, self._radio(s.item_id, s.name, s.logo_url).image)
            for s in self._stations.values()
        }
        async for radio in self.mass.music.radio.iter_library_items(provider=self.instance_id):
            for mapping in radio.provider_mappings:
                if mapping.provider_instance == self.instance_id:
                    stations.setdefault(mapping.item_id, (radio.name, radio.image))
        return stations

    async def _recently_played(self, item_id: str, path: str) -> list[BrowseFolder]:
        """
        Return the songs a station played last, newest first, from its feed.

        The songs are folders, not tracks: the provider can't play a single song, so a song
        opens what the music providers find for it.

        :param item_id: The id of the station.
        :param path: The path of the folder of the station.
        """
        ids = parse_item_id(item_id)
        events = await self._events(*ids) if ids else None
        return [
            BrowseFolder(
                # the start time keeps the id of a song the same while newer songs arrive
                item_id=f"{item_id}-{start}",
                provider=self.instance_id,
                path=f"{path}/{start}",
                name=f"{artist} - {title}" if artist else title,
                image=MediaItemImage(
                    type=ImageType.THUMB,
                    path=image,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
                if image
                else None,
            )
            for start, artist, title, image in parse_history(events)
        ]

    async def _song(self, item_id: str, start: str) -> list[MediaItemType | ItemMapping]:
        """
        Return the tracks that the music providers find for a song, then the station.

        The station comes last so a song always offers something to play, also when the
        search finds nothing or the song is gone from the feed.

        :param item_id: The id of the station.
        :param start: The key of the song in the feed: its start time, as a rule.
        """
        ids = parse_item_id(item_id)
        events = await self._events(*ids) if ids else None
        found: list[MediaItemType | ItemMapping] = []
        for song_start, artist, title, _image in parse_history(events):
            # a title alone finds too many other songs
            if song_start == start and artist:
                result = await self.mass.music.search(
                    f"{artist} {title}", [MediaType.TRACK], limit=SONG_SEARCH_LIMIT
                )
                found.extend(result.tracks)
                break
        stations = await self._known_stations()
        if item_id in stations:
            name, image = stations[item_id]
            found.append(self._radio(item_id, name, image.path if image else None))
        return found

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return the stream of a station, with what plays on it.

        :param item_id: The id of the station.
        :param media_type: The media type of the item; only radio is offered.
        """
        if media_type != MediaType.RADIO:
            raise UnplayableMediaError(f"Unsupported media type: {media_type}")
        if station := self._stations.get(item_id):
            path = station.stream_url
            self._names[item_id] = station.name
        else:
            # asked at every start: the stream addresses carry parameters that may change
            details = await self._station(*_catalog_id(item_id))
            if details is None or not details[2]:
                raise UnplayableMediaError(f"Radioplayer has no stream for station {item_id}")
            path = await self._working_stream(details[2])
            self._names[item_id] = details[0]
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
            media_type=MediaType.RADIO,
            stream_type=StreamType.HTTP,
            path=path,
            allow_seek=False,
            can_seek=False,
            duration=0,
            stream_metadata_update_callback=self._update_stream_metadata,
            stream_metadata_update_interval=(
                SYNC_METADATA_UPDATE_INTERVAL if enabled() else STREAM_METADATA_UPDATE_INTERVAL
            ),
            # the server then keeps the title of the stream aside instead of showing it
            data={STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True},
        )

    def _session(self, streamdetails: StreamDetails, elapsed_time: float) -> Session:
        """Return what is kept of a playing stream; a stream played again starts over."""
        key = id(streamdetails)
        session = self._sessions.get(key)
        if session is None:
            weakref.finalize(streamdetails, self._sessions.pop, key, None)
            session = Session()
        elif session.restarted(elapsed_time):
            session = Session.start(streamdetails.data)
        else:
            return session
        session.carry(self._last.get(streamdetails.item_id), time.time())
        self._sessions[key] = self._last[streamdetails.item_id] = session
        return session

    async def _update_stream_metadata(
        self, streamdetails: StreamDetails, elapsed_time: int
    ) -> None:
        """Show what plays on a station."""
        # first of all and before any wait: a title heard now is a flip of this moment
        now = time.time()
        ids = parse_item_id(streamdetails.item_id)
        if ids is None:
            return
        session = self._session(streamdetails, elapsed_time)
        session.seen = now
        heard = enabled()
        if heard:
            kind = session.observe(
                streamdetails.data or {},
                elapsed_time,
                now,
                time.monotonic(),
                record=not is_hls(streamdetails),
            )
            if kind:
                self.logger.debug("Title %r of %s: %s", session.last_inband, ids, kind)
            # a call that comes while the last still looks for a cover adds nothing
            if session.busy:
                return
            session.busy = True
        try:
            proof = await self._proof(streamdetails.item_id)
            await self._read_hls_title(streamdetails, session)
            events = await self._events(*ids)
            station = self._names.get(streamdetails.item_id, "")
            data = streamdetails.data or {}
            in_stream = str(data.get(STREAMDETAILS_INBAND_TITLE_KEY) or "")
            if events is None or feed_is_empty(events):
                # the feed can't be reached or names nothing: the title in the stream is all there is
                metadata = split_stream_title(in_stream, station)
            elif heard:
                metadata = _heard_song(streamdetails, session, proof, events, now, station)
                await self._remember(streamdetails.item_id, proof)
            else:
                metadata = parse_now_playing(events, now)
            if metadata is None and "-".join(ids) in self._kept:
                # the song of the last answer ended while the feed fails: the stream knows more
                metadata = split_stream_title(in_stream, station)
            await self._show(streamdetails, session, metadata)
        finally:
            session.busy = False

    async def _proof(self, item_id: str) -> Proof:
        """Return the proof of a station: remembered from an earlier run, asked once per run."""
        proof = self._proofs.get(item_id)
        if proof is None:
            # kept before the wait, so that a failure is not asked again
            proof = self._proofs[item_id] = Proof()
            try:
                key = f"radioplayer.proof.{item_id}"
                proof.load(await self.mass.cache.get(key, provider=self.instance_id))
            except Exception as err:  # noqa: BLE001
                self.logger.debug("Proof of %s not read: %r", item_id, err)
        return proof

    async def _remember(self, item_id: str, proof: Proof) -> None:
        """Keep a proof a week, or this run only when the cache fails."""
        if not proof.dirty:
            return
        proof.dirty = False
        try:
            await self.mass.cache.set(
                f"radioplayer.proof.{item_id}",
                proof.state,
                expiration=PROOF_CACHE_SECONDS,
                provider=self.instance_id,
            )
        except Exception as err:  # noqa: BLE001
            self.logger.debug("Proof of %s not kept: %r", item_id, err)

    async def _read_hls_title(self, streamdetails: StreamDetails, session: Session) -> None:
        """
        Hand the server the title of the HLS segment it reads now, where it has none to read.

        The server reads titles of HLS radio only for a stream without a provider callback.
        One media playlist is read per target duration; a failure only logs.
        """
        if not is_hls(streamdetails):
            session.clear_hls()
            return
        if session.hls_source != str(streamdetails.path):
            session.clear_hls(str(streamdetails.path))
        now = time.monotonic()
        if now < session.hls_next_fetch:
            return
        # before the await, so that a second call does not read it again
        session.hls_next_fetch = now + (session.hls_target or hls.DEFAULT_TARGET_SECONDS)
        source = session.hls_source
        try:
            title, media_url, target, segment_url, read_url = await self._hls_title(
                streamdetails, session
            )
        except Exception as err:  # noqa: BLE001
            # the stream started over while the playlist was read: this answer is not for it
            if session.hls_source == source:
                self._hls_failed(streamdetails, session, err, now)
            return
        if session.hls_source != source:
            return
        session.hls_errors = 0
        session.hls_media_url = media_url
        session.hls_target = target
        session.hls_last_segment = segment_url
        session.hls_next_fetch = now + target
        # a segment is handed over once: the retried head of one that fell back to its playlist
        # title may name another song, which must not follow the first
        if title is None or title == session.hls_title or read_url == session.hls_handed:
            return
        session.hls_title = title
        session.hls_handed = read_url
        try:
            self._hand_over(streamdetails, title)
        except Exception as err:  # noqa: BLE001
            self.logger.debug("HLS title of %s not handed over: %r", streamdetails.item_id, err)

    @staticmethod
    def _hand_over(streamdetails: StreamDetails, title: str) -> None:
        """Give the server a title read from the stream."""
        if sync.record_inband_title is not None:
            sync.record_inband_title(streamdetails, title)
            return
        # servers before heard titles take the title when it is read
        if streamdetails.data is None:
            streamdetails.data = {}
        streamdetails.data[STREAMDETAILS_INBAND_TITLE_KEY] = title

    def _hls_failed(
        self, streamdetails: StreamDetails, session: Session, err: Exception, now: float
    ) -> None:
        """Keep what a failed read of the playlist asks: a new address, or a wait."""
        session.hls_errors += 1
        wait = FEED_RETRY_SECONDS if session.hls_errors >= 3 else 0.0
        if isinstance(err, aiohttp.ClientResponseError):
            if err.status in (403, 404, 410):
                # the address carries a token that expired: resolve it again
                session.hls_media_url = None
            if err.status in (429, 503):
                wait = max(_retry_after(err), FEED_RETRY_SECONDS)
        if wait:
            session.hls_next_fetch = now + wait
        self.logger.debug("HLS title of %s not read: %r", streamdetails.item_id, err)

    async def _hls_title(
        self, streamdetails: StreamDetails, session: Session
    ) -> tuple[str | None, str, float, str | None, str | None]:
        """
        Return the title the server reads now, the media playlist, its target duration, the segment.

        The head of a segment is read once, when the read point moves to it.
        """
        media_url = session.hls_media_url
        text, url = await self._get_text(media_url or str(streamdetails.path))
        if media_url is None:
            if media := hls.media_playlist_url(text, url):
                media_url = media
                text, url = await self._get_text(media)
            else:
                media_url = url
        playlist = hls.parse_playlist(text, url)
        start = (streamdetails.data or {}).get(sync.HLS_START_KEY)
        behind = hls.behind_seconds(start, playlist.target_duration)
        segment = hls.read_point(playlist.segments, behind)
        last = session.hls_last_segment
        if segment is None or segment.url == last:
            return None, media_url, playlist.target_duration, last, None
        try:
            head: bytes | None = await self._get_head(segment.url)
        except Exception as err:
            if isinstance(err, aiohttp.ClientResponseError) and err.status in (429, 503):
                raise  # the back-off of a failed read applies
            # the playlist's own title still names a song; the head is retried next time
            self.logger.debug("HLS segment head of %s not read: %r", streamdetails.item_id, err)
            title = hls.segment_title(segment)
            return title, media_url, playlist.target_duration, last, segment.url
        title = hls.segment_title(segment, head)
        return title, media_url, playlist.target_duration, segment.url, segment.url

    async def _get_head(self, url: str) -> bytes:
        """Return the first 16 KiB of a segment; the rest is never read."""
        async with self.mass.http_session_no_ssl.get(
            encoded_request_url(url), headers=HTTP_HEADERS, timeout=aiohttp.ClientTimeout(total=5)
        ) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                body += chunk
                if len(body) >= SEGMENT_HEAD_BYTES:
                    break
            return bytes(body[:SEGMENT_HEAD_BYTES])

    async def _get_text(self, url: str) -> tuple[str, str]:
        """Return the text of a playlist (at most 512 KiB) and its address after redirects."""
        async with self.mass.http_session_no_ssl.get(
            encoded_request_url(url), headers=HTTP_HEADERS, timeout=aiohttp.ClientTimeout(total=5)
        ) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body += chunk
                if len(body) >= MAX_PLAYLIST_BYTES:
                    break
            raw = bytes(body[:MAX_PLAYLIST_BYTES])
            try:
                text = raw.decode(response.charset or "utf-8", errors="replace")
            except LookupError:  # a charset Python does not know
                text = raw.decode("utf-8", errors="replace")
            return text, str(response.real_url)

    async def _show(
        self, streamdetails: StreamDetails, session: Session, metadata: StreamMetadata | None
    ) -> None:
        """
        Show the metadata of a station unless it is what was made from the feed last time.

        The last one is compared, not the one shown: the cover search corrects its title.
        """
        # a call from before the stream started over shows nothing
        if self._sessions.get(id(streamdetails)) is not session:
            return
        current = streamdetails.stream_metadata
        # nothing made yet and nothing now: clear what a play before this one left
        made = session.last_metadata is not None or metadata is not None
        if current is not None and made and _same_item(session.last_metadata, metadata):
            # keep a cover the server found, unless the feed has one by now
            if current and metadata and metadata.image_url:
                current.image_url = metadata.image_url
            # the same song played again has other times
            if current and metadata and song_times_changed(current, metadata):
                copy_song_times(metadata, current)
            return
        self.logger.debug(
            "Shows %s: %s",
            streamdetails.item_id,
            (f"{metadata.artist} - {metadata.title}" if metadata.artist else metadata.title)
            if metadata
            else None,
        )
        session.last_metadata = metadata
        streamdetails.stream_metadata = metadata
        if metadata and metadata.artist and not metadata.image_url:
            await self.mass.metadata.update_radio_stream_artwork(streamdetails)
            # the cover search rebuilds the metadata without the times
            if (shown := streamdetails.stream_metadata) is not None:
                copy_song_times(metadata, shown)

    async def _events(self, country: str, rp_id: str) -> dict[str, Any] | None:
        """Return the last answer of the feed for a station, asking again once it is due."""
        key = f"{country}-{rp_id}"
        lock = self._feed_locks.setdefault(key, asyncio.Lock())
        async with lock:
            due, events, keep_until = self._feeds.get(key, (0.0, None, 0.0))
            if time.monotonic() < due:
                return events
            try:
                answer = await self._fetch(FEED_URL.format(country=country), {"rpId": rp_id})
            except ProviderUnavailableError:
                # a hiccup keeps the last answer a while, so a song does not flip to the stream title
                kept = events if time.monotonic() < keep_until else None
                self._feeds[key] = (time.monotonic() + FEED_RETRY_SECONDS, kept, keep_until)
                if kept is not None:
                    self._kept.add(key)
                return kept
            self._kept.discard(key)
            if not isinstance(answer, dict):
                self._feeds[key] = (time.monotonic() + FEED_RETRY_SECONDS, None, 0.0)
                return None
            due = time.monotonic() + poll_seconds(answer)
            self._feeds[key] = (due, answer, due + FEED_KEEP_SECONDS)
            return answer

    @use_cache(SEARCH_CACHE_SECONDS, cache_none=False)
    async def _search_country(self, country: str, query: str) -> Any:
        """Return the answer of the Radioplayer search in one country, or None when it fails."""
        try:
            answer = await self._fetch(SEARCH_URL.format(country=country), {"query": query})
        except ProviderUnavailableError:
            return None
        # only a real answer is kept for a day, never an error that came with a 200
        if isinstance(answer, dict) and isinstance(answer.get("results"), dict | list):
            return answer
        return None

    @use_cache(SEARCH_CACHE_SECONDS, cache_none=False)
    async def _live_stations(self, country: str) -> Any:
        """Return all live stations of a country, or None when it fails."""
        try:
            answer = await self._fetch(LIVE_STATIONS_URL, {"countryCode": country})
        except ProviderUnavailableError:
            return None
        # only a real list is kept for a day, never an error that came with a 200
        if isinstance(answer, list) and answer and all(isinstance(v, dict) for v in answer):
            return answer
        return None

    async def _station(self, country: str, rp_id: str) -> tuple[str, str | None, list[str]] | None:
        """
        Return the name, logo and streams of a station, or None when Radioplayer lacks it.

        The live stations come first; the old directory only for a station they lack, such as
        one added to the library before it left them.
        """
        answer = await self._fetch(LIVE_STATIONS_URL, body={"requestMap": {country: [rp_id]}})
        if details := parse_station(answer, rp_id):
            return details
        directory = COUNTRIES[country][0]
        return parse_service(
            await self._fetch(SERVICE_URL.format(directory=directory, rp_id=rp_id))
        )

    async def _working_stream(self, urls: list[str]) -> str:
        """
        Return the first stream that answers, or the first stream when none does.

        Radioplayer lists streams that are gone beside ones that work, such as those of some
        local stations of Bauer in Finland. Only the headers are read, then the connection is
        closed; a station with a single stream is not checked.

        :param urls: The streams of the station, best first.
        """
        if len(urls) > 1:
            for url in urls:
                try:
                    async with self.mass.http_session.get(
                        url, timeout=STREAM_CHECK_TIMEOUT
                    ) as response:
                        if response.status < 400:
                            return url
                        self.logger.debug("Stream %s answered %s", url, response.status)
                except (aiohttp.ClientError, TimeoutError) as err:
                    self.logger.debug("Stream %s can't be reached: %s", url, err)
        return urls[0]

    async def _fetch(self, url: str, params: dict[str, str] | None = None, body: Any = None) -> Any:
        """
        Return the content of a Radioplayer answer, or None when Radioplayer refuses it (4xx).

        Raise ProviderUnavailableError when Radioplayer can't be reached, answers nonsense, times
        out (408) or asks to wait (429), so a hiccup never reads as a station that is gone. After a
        429 nothing is asked until the wait it names, at least the feed retry time, is over.

        :param url: The address to ask.
        :param params: The query parameters.
        :param body: A JSON body to post; the request is a GET without one.
        """
        method = "GET" if body is None else "POST"
        if time.monotonic() < self._wait_until:
            raise ProviderUnavailableError("Radioplayer asked to wait")
        try:
            async with (
                self._throttler,
                self.mass.http_session.request(
                    method, url, params=params, json=body, timeout=REQUEST_TIMEOUT
                ) as response,
            ):
                if 400 <= response.status < 500 and response.status not in (408, 429):
                    self.logger.debug("Radioplayer refused %s: %s", url, response.status)
                    return None
                response.raise_for_status()
                return parse_json(await response.text())
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            if isinstance(err, aiohttp.ClientResponseError) and err.status == 429:
                wait = max(_retry_after(err), FEED_RETRY_SECONDS)
                self._wait_until = max(self._wait_until, time.monotonic() + wait)
                self.logger.info("Radioplayer asked to wait %d s", wait)
            self.logger.debug("Radioplayer request %s failed: %s", url, err)
            raise ProviderUnavailableError(f"Radioplayer can't be reached: {err}") from err

    def _radio(
        self, item_id: str, name: str, logo_url: str | None, description: str | None = None
    ) -> Radio:
        """Return the radio item of a station, with its slogan as description when it has one."""
        radio = Radio(
            item_id=item_id,
            provider=self.instance_id,
            name=name,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )
        radio.metadata.description = description
        if logo_url:
            radio.metadata.add_image(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=logo_url,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            )
        return radio


def _catalog_id(item_id: str) -> tuple[str, str]:
    """Return the country code and Radioplayer id of a station outside the settings."""
    if item_id == HINT_ID:
        raise MediaNotFoundError(HINT)
    ids = parse_item_id(item_id)
    if ids is None or ids[0] not in COUNTRIES:
        raise MediaNotFoundError(f"Unknown station: {item_id}")
    return ids


def _heard_song(  # noqa: PLR0913, PLR0917 - the inputs of one decision
    streamdetails: StreamDetails,
    session: Session,
    proof: Proof,
    events: dict[str, Any],
    now: float,
    station: str = "",
) -> StreamMetadata | None:
    """Return the metadata of the song that is heard now, when the feed is ahead of the stream."""
    session.add_feed(events, now)
    results = events.get("results")
    held = shown_item(
        session.timeline.values(),
        session.flips,
        session.held,
        now,
        delay_of(streamdetails),
        proven=proof.state == PROVEN,
        # only a station that can't be proven, or an HLS stream, may show what the clock says
        clock=proof.state == UNPROVABLE or is_hls(streamdetails),
        station=station,
    )
    proof.update(session.flips, session.timeline.values(), held, now, station)
    if held:
        session.held = held
        return metadata_of(held, now, station)
    # no song to show: the item of the feed that is no song, or else the station itself;
    # a song the feed lists without times can't be placed, so it is shown as before
    untimed = not isinstance(results, dict) or timed_item(results.get("now")) is None
    return parse_now_playing(events, now, songs=untimed)


def _same_item(current: StreamMetadata | None, new: StreamMetadata | None) -> bool:
    """Return whether two metadata name the same song or programme."""
    if current is None or new is None:
        return current is new
    return (current.title, current.artist) == (new.title, new.artist)
