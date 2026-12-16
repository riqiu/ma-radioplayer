"""Tests of the provider, loaded by a real server."""

import asyncio
import gc
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from music_assistant_models.enums import MediaType, ProviderTier, StreamType
from music_assistant_models.errors import (
    MediaNotFoundError,
    ProviderUnavailableError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import BrowseFolder, Radio
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.controllers.streams.constants import (
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from radioplayer import STREAM_METADATA_UPDATE_INTERVAL, SYNC_METADATA_UPDATE_INTERVAL
from radioplayer.sync import Proof
from tests import DOMAIN, live

STATIONS = [
    "Willy | https://stream.example/willy.mp3 | 056/5067",
    "Studio Brussel | https://stream.example/stubru.aac | 056/5001 | https://img.example/s.png",
]
COVER = "https://assets.radioplayer.org/coverArt/96cd3aeaeb3c9b62f0c016f9cfa6c58d.jpg"
BIG = "https://assets.radioplayer.org/056/0565067/600/600/a.png"
SMALL = "https://assets.radioplayer.org/056/0565010/86/48/b.png"


async def _provider(mass: MusicAssistant, countries: list[str] | None = None) -> MusicProvider:
    """Add the provider and give it the test stations; no country, so no search goes out."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    instance_id = step.result["instance_id"]
    values: dict[str, Any] = {"stations": STATIONS, "countries": countries or []}
    config = await mass.config.save_provider_config(DOMAIN, values, instance_id)
    # the server reloads a provider a second after its settings change; do it now
    await mass.load_provider_config(config)
    provider = mass.get_provider(instance_id)
    assert isinstance(provider, MusicProvider)
    return provider


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_stations(mass: MusicAssistant) -> None:
    """The stations of the settings are in the library, found by search and streamed."""
    provider = await _provider(mass)
    radios = [radio async for radio in provider.get_library_radios()]
    assert [radio.name for radio in radios] == ["Willy", "Studio Brussel"]
    assert radios[1].image is not None

    result = await provider.search("brussel", [MediaType.RADIO])
    assert [radio.name for radio in result.radio] == ["Studio Brussel"]
    radio = result.radio[0]
    assert isinstance(radio, Radio)

    # no country picked and no station found: one entry says how to find stations
    hints = (await provider.search("nothing", [MediaType.RADIO])).radio
    assert [hint.name for hint in hints] == [
        "Pick one or more countries in the Radioplayer settings"
    ]
    assert isinstance(hints[0], Radio)
    assert not any(mapping.available for mapping in hints[0].provider_mappings)
    with pytest.raises(MediaNotFoundError, match="Pick one or more countries"):
        await provider.get_stream_details(hints[0].item_id, MediaType.RADIO)

    details = await provider.get_stream_details(radio.item_id, MediaType.RADIO)
    assert details.stream_type == StreamType.HTTP
    assert details.path == "https://stream.example/stubru.aac"
    assert details.data[STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY] is True
    assert details.stream_metadata_update_callback is not None


async def test_now_playing(mass: MusicAssistant) -> None:
    """What plays comes from the feed, and from the stream only while the feed fails."""
    provider = await _provider(mass)
    details = await provider.get_stream_details("056-5067", MediaType.RADIO)
    callback = details.stream_metadata_update_callback
    assert callback is not None
    answers: list[dict[str, Any] | None] = [
        {
            "results": {
                "now": {
                    "name": "Arme Joe",
                    "artistName": "NOORDKAAP",
                    "song": True,
                    "imageUrl": COVER,
                    "stopTime": "",
                }
            },
            "pollNext": 6000,
        },
        None,
    ]

    async def events(*_ids: str) -> dict[str, Any] | None:
        return answers.pop(0)

    looked_up: list[str] = []

    async def artwork(streamdetails: Any) -> None:
        looked_up.append(streamdetails.stream_metadata.title)

    # no network in tests: the feed and the server's cover search are stand-ins
    provider._events = events  # type: ignore[attr-defined]  # noqa: SLF001
    mass.metadata.update_radio_stream_artwork = artwork  # type: ignore[method-assign]

    # the stream still names the song before: the feed decides
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Old Artist - Old Song"
    await callback(details, 0)
    assert details.stream_metadata is not None
    assert (details.stream_metadata.artist, details.stream_metadata.title) == (
        "NOORDKAAP",
        "Arme Joe",
    )
    assert details.stream_metadata.image_url == COVER

    # the feed fails: the stream's own title is shown
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Next Artist - Next Song"
    await callback(details, 5)
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Next Song"
    # a song without a cover from the feed asks the server for one, once
    assert looked_up == ["Next Song"]


async def test_recently_played(mass: MusicAssistant) -> None:
    """Browse has the stations and a folder per station with the songs it played last."""
    provider = await _provider(mass)
    feed = {
        "results": {
            "previous": [
                {"name": "Old Song", "artistName": "OLD", "song": True, "startTime": "1"},
                {"name": "Arme Joe", "artistName": "NOORDKAAP", "song": True, "imageUrl": COVER},
            ]
        }
    }
    asked: list[tuple[str, ...]] = []

    async def events(*ids: str) -> dict[str, Any]:
        asked.append(ids)
        return feed

    # no network in tests: the feed is a stand-in
    provider._events = events  # type: ignore[attr-defined]  # noqa: SLF001

    root = await provider.browse(f"{provider.instance_id}://")
    # no country picked: All stations still lists every country
    names = [item.name for item in root]
    assert names == ["Willy", "Studio Brussel", "Recently played", "All stations"]
    recent = root[-2]
    assert isinstance(recent, BrowseFolder)

    stations = await provider.browse(recent.path)
    assert [item.name for item in stations] == ["Willy", "Studio Brussel"]
    willy = stations[0]
    assert isinstance(willy, BrowseFolder)
    assert willy.path == f"{provider.instance_id}://recent/056-5067"

    songs = await provider.browse(willy.path)
    assert [song.name for song in songs] == ["NOORDKAAP - Arme Joe", "OLD - Old Song"]
    assert all(isinstance(song, BrowseFolder) and not song.is_playable for song in songs)
    assert songs[0].image is not None
    assert songs[0].image.path == COVER
    assert songs[1].item_id == "056-5067-1"
    assert asked == [("056", "5067")]
    assert await provider.browse(f"{provider.instance_id}://recent/bad") == []

    searched: list[tuple[str, list[MediaType], int]] = []

    async def search(query: str, media_types: list[MediaType], limit: int) -> Any:
        searched.append((query, media_types, limit))
        return SimpleNamespace(tracks=["the track"])

    # no music providers in tests: the server's search is a stand-in
    mass.music.search = search  # type: ignore[assignment,method-assign]

    newest, oldest = [song for song in songs if isinstance(song, BrowseFolder)]
    # a song opens what the music providers find for it, then the station
    assert oldest.path == f"{willy.path}/1"
    found = await provider.browse(oldest.path)
    assert searched == [("OLD Old Song", [MediaType.TRACK], 5)]
    assert found[0] == "the track"
    assert isinstance(found[1], Radio)
    assert found[1].item_id == "056-5067"
    # a song without a start time opens as well, and never the list it is in
    assert newest.path.rsplit("/", 1)[1].startswith("x")
    found = await provider.browse(newest.path)
    assert searched[-1] == ("NOORDKAAP Arme Joe", [MediaType.TRACK], 5)
    assert found[0] == "the track"
    # a song gone from the feed still offers the station
    gone = await provider.browse(f"{willy.path}/999")
    assert [item.name for item in gone] == ["Willy"]
    assert len(searched) == 2


def _folders(items: Iterable[Any]) -> list[BrowseFolder]:
    """Return the folders of a browsed level."""
    return [item for item in items if isinstance(item, BrowseFolder)]


async def test_all_stations(mass: MusicAssistant) -> None:
    """All stations lists every country, the picked one first, then the letters of a country."""
    services = [
        live("5067", "Willy", description="Hits", multimedia=[{"url": BIG}]),
        live("5010", "De Tijdloze"),
        live("138", "10 FM"),
    ]

    async def fetch(_url: str, _params: dict[str, str] | None = None) -> Any:
        return services

    one = await _provider(mass, ["056"])
    one._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    root = await one.browse(f"{one.instance_id}://")
    assert root[-1].name == "All stations"
    countries = _folders(await one.browse(_folders(root)[-1].path))
    assert [c.name for c in countries[:3]] == ["Belgium", "Austria", "Canada"]
    assert len(countries) == 13
    base = f"{one.instance_id}://all/056"
    letters = _folders(await one.browse(countries[0].path))
    assert [item.name for item in letters] == ["D", "W", "#"]
    assert [item.path for item in letters][-1] == f"{base}/other"
    stations = await one.browse(letters[1].path)
    assert [(s.item_id, s.name) for s in stations] == [("056-5067", "Willy")]
    assert isinstance(stations[0], Radio)
    # Willy is in the settings: it keeps its own logo (none), not the directory's
    assert stations[0].image is None
    assert stations[0].metadata.description == "Hits"
    assert [item.item_id for item in letters] == ["056/D", "056/W", "056/other"]
    other = await one.browse(letters[-1].path)
    assert [s.item_id for s in other] == ["056-138"]
    assert await one.browse(f"{base}/Q") == []
    # a lowercase letter works; a country unknown, or a second level of a calm letter, does not
    assert [s.item_id for s in await one.browse(f"{base}/w")] == ["056-5067"]
    assert await one.browse(f"{one.instance_id}://all/999") == []
    assert await one.browse(f"{one.instance_id}://all/W") == []
    assert await one.browse(f"{base}/W/WI") == []
    # a country that is not picked lists its stations as well
    assert [s.item_id for s in await one.browse(f"{one.instance_id}://all/276/w")] == ["276-5067"]


async def test_all_stations_languages(mass: MusicAssistant) -> None:
    """A country with stations in several languages has a folder per language, most used first."""
    services = [
        live("5067", "Willy", "nl"),
        live("5010", "De Tijdloze", "nl"),
        live("6000", "Bel RTL", "fr"),
        live("7000", "Radio Xyz", "xx"),
    ]

    async def fetch(_url: str, _params: dict[str, str] | None = None) -> Any:
        return services

    provider = await _provider(mass, ["056"])
    provider._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    base = f"{provider.instance_id}://all/056"
    languages = _folders(await provider.browse(base))
    assert [(f.item_id, f.name) for f in languages] == [
        ("056/nl", "Dutch"),
        ("056/fr", "French"),
        ("056/xx", "xx"),
    ]
    letters = _folders(await provider.browse(languages[0].path))
    assert [(f.item_id, f.name) for f in letters] == [("056/nl/D", "D"), ("056/nl/W", "W")]
    assert [s.item_id for s in await provider.browse(letters[1].path)] == ["056-5067"]
    assert [s.item_id for s in await provider.browse(f"{base}/fr/b")] == ["056-6000"]
    # a letter of another language, or a language the country lacks, is empty
    assert await provider.browse(f"{base}/fr/W") == []
    assert await provider.browse(f"{base}/de") == []
    assert await provider.browse(f"{base}/W") == []


async def test_all_stations_crowded(mass: MusicAssistant) -> None:
    """A folder with more than 150 stations splits by longer prefixes until none is crowded."""
    crowded = [live(str(1000 + n), f"Radio {n}") for n in range(1500)]
    crowded += [live("1", "Rádio X"), live("2", "Øst")]
    few = [live(str(5000 + n), f"Test {n}") for n in range(150)]

    async def fetch(_url: str, _params: dict[str, str] | None = None) -> Any:
        return crowded + few

    provider = await _provider(mass, ["056", "276"])
    provider._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    base = f"{provider.instance_id}://all/056"
    letters = _folders(await provider.browse(base))
    assert [item.name for item in letters] == ["R", "T", "Ø"]
    assert letters[0].item_id == "056/R"
    # Radio... has one child at RA, RAD, ...: the folders start where the names differ
    second = _folders(await provider.browse(letters[0].path))
    assert [item.name for item in second] == [f"RADIO_{c}" for c in "0123456789X"]
    assert second[0].path == f"{base}/R/RADIO_0"

    sizes: list[int] = []
    depths: list[int] = []

    async def walk(path: str, depth: int) -> None:
        items = await provider.browse(path)
        for folder in _folders(items):
            await walk(folder.path, depth + 1)
        if radios := [item for item in items if not isinstance(item, BrowseFolder)]:
            sizes.append(len(radios))
            depths.append(depth)

    await walk(letters[0].path, 1)
    assert sum(sizes) == 1501
    assert max(sizes) <= 150
    assert max(depths) == 3
    # 150 stations stay flat, and a folder that does not exist is empty
    assert len(await provider.browse(letters[1].path)) == 150
    assert await provider.browse(f"{base}/R/ZZ") == []


async def test_all_stations_crowded_language(mass: MusicAssistant) -> None:
    """Under a language folder a crowded letter splits the same way."""
    crowded = [live(str(1000 + n), f"Radio {n}", "nl") for n in range(1500)]
    few = [live(str(5000 + n), f"Test {n}", "fr") for n in range(150)]

    async def fetch(_url: str, _params: dict[str, str] | None = None) -> Any:
        return crowded + few

    provider = await _provider(mass, ["056"])
    provider._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    base = f"{provider.instance_id}://all/056"
    assert [f.item_id for f in _folders(await provider.browse(base))] == ["056/nl", "056/fr"]
    second = _folders(await provider.browse(f"{base}/nl/R"))
    assert second[0].path == f"{base}/nl/R/RADIO_0"
    assert second[0].item_id == "056/nl/R/RADIO_0"

    async def count(path: str) -> int:
        items = await provider.browse(path)
        radios = [item for item in items if not isinstance(item, BrowseFolder)]
        assert len(radios) <= 150
        return len(radios) + sum([await count(f.path) for f in _folders(items)])

    # every Radio station of Dutch is reached once, the French ones stay apart
    assert await count(f"{base}/nl/R") == 1500
    assert len(await provider.browse(f"{base}/fr/T")) == 150


async def test_all_stations_unreachable(mass: MusicAssistant) -> None:
    """When the directory can't be reached the folder is empty and the root still works."""

    async def fetch(_url: str, _params: dict[str, str] | None = None) -> Any:
        raise ProviderUnavailableError("down")

    provider = await _provider(mass, ["056"])
    provider._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    assert await provider.browse(f"{provider.instance_id}://all/056") == []
    assert len(await provider.browse(f"{provider.instance_id}://")) == 4

    # an error that came with a 200 is no list, and is not kept
    junks: list[Any] = [{"error": "busy"}, {}, [], ["x"], "x", None]
    for junk in junks:

        async def answer(_url: str, _params: dict[str, str] | None = None, junk: Any = junk) -> Any:
            return junk

        provider._fetch = answer  # type: ignore[attr-defined]  # noqa: SLF001
        assert await provider._live_stations("056") is None  # type: ignore[attr-defined]  # noqa: SLF001


async def test_all_stations_countries(mass: MusicAssistant) -> None:
    """The picked countries come first, in the order of the settings, then the rest by name."""

    async def fetch(_url: str, _params: dict[str, str] | None = None) -> Any:
        return [live("5010", "De Tijdloze")]

    several = await _provider(mass, ["276", "056"])
    several._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    countries = _folders(await several.browse(f"{several.instance_id}://all"))
    assert [(c.item_id, c.name) for c in countries[:3]] == [
        ("276", "Germany"),
        ("056", "Belgium"),
        ("040", "Austria"),
    ]
    assert countries[-1].name == "United Kingdom"
    letters = _folders(await several.browse(countries[0].path))
    assert letters[0].path == f"{several.instance_id}://all/276/D"
    stations = await several.browse(letters[0].path)
    assert [s.item_id for s in stations] == ["276-5010"]
    assert await several.browse(f"{several.instance_id}://all/999") == []


async def test_default_country(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """The countries default to the one of the server: its time zone, else its language."""
    provider = await _provider(mass)

    async def default() -> Any:
        entries = await provider.get_config_entries()
        return next(e for e in entries if e.key == "countries").default_value

    # a Belgian browser: Music Assistant keeps nl_NL, the time zone still says Belgium
    mass.metadata.set_preferred_language("nl-BE")
    monkeypatch.setenv("TZ", "Europe/Brussels")
    assert await default() == ["056"]
    monkeypatch.setenv("TZ", "UTC")
    assert await default() == []
    mass.metadata.set_preferred_language("en-GB")
    assert await default() == ["826"]


async def test_radioplayer_stations(mass: MusicAssistant) -> None:
    """Search finds Radioplayer's stations, which play the stream its live stations list."""
    provider = await _provider(mass, ["056"])
    search = {
        "results": {
            "1": {
                "results": {
                    "1": {"type": "SI", "rpId": "5067", "serviceName": "Willy", "imageUrl": BIG},
                    "2": {"type": "SI", "rpId": "5010", "serviceName": "De Tijdloze"},
                }
            }
        }
    }
    station = live("5010", "De Tijdloze", multimedia=[{"url": BIG}])
    # a station the live stations lack is still in the old directory
    service = {
        "serviceName": "Mökkiradio",
        "imageUrl": SMALL,
        "streams": [{"url": "https://streams.example/mokki.mp3?rp_source=1"}],
    }
    posted: list[Any] = []

    async def fetch(url: str, _params: dict[str, str] | None = None, body: Any = None) -> Any:
        if "/search" in url:
            return search
        if url.endswith("/api/live-stations"):
            posted.append(body)
            return [station] if body == {"requestMap": {"056": ["5010"]}} else []
        return service if url.endswith("/be/public/service/226") else None

    # no network in tests: the answers of Radioplayer are stand-ins
    provider._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001

    result = await provider.search("w", [MediaType.RADIO], limit=10)
    # Willy is in the settings: it keeps its own entry and is not doubled
    assert [radio.item_id for radio in result.radio] == ["056-5067", "056-5010"]
    assert result.radio[0].image is None

    radio = await provider.get_radio("056-5010")
    assert radio.name == "De Tijdloze"
    assert radio.image is not None
    assert radio.image.path == BIG

    details = await provider.get_stream_details("056-5010", MediaType.RADIO)
    assert details.path == "https://streams.example/5010.mp3"
    assert details.stream_metadata_update_callback is not None
    assert posted[-1] == {"requestMap": {"056": ["5010"]}}

    radio = await provider.get_radio("056-226")
    assert (radio.name, radio.image.path if radio.image else None) == ("Mökkiradio", SMALL)
    details = await provider.get_stream_details("056-226", MediaType.RADIO)
    assert details.path == "https://streams.example/mokki.mp3?rp_source=1"

    with pytest.raises(MediaNotFoundError):
        await provider.get_radio("056-1")
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("999-1", MediaType.RADIO)
    station["liveStreams"] = []
    with pytest.raises(UnplayableMediaError):
        await provider.get_stream_details("056-5010", MediaType.RADIO)

    async def unreachable(_url: str, _params: dict[str, str] | None = None, **_: Any) -> Any:
        raise ProviderUnavailableError("down")

    # Radioplayer down: the station is not called gone, and a search still answers
    provider._fetch = unreachable  # type: ignore[attr-defined]  # noqa: SLF001
    with pytest.raises(ProviderUnavailableError):
        await provider.get_radio("056-5010")
    result = await provider.search("other", [MediaType.RADIO])
    assert result.radio == []


async def test_working_stream(mass: MusicAssistant, aiohttp_server: Any) -> None:
    """Of several streams the first that answers plays; a single one is not checked."""
    asked: list[str] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        asked.append(request.path)
        if request.path.startswith("/gone"):
            raise web.HTTPNotFound
        return web.Response(body=b"audio", content_type="audio/mpeg")

    app = web.Application()
    app.router.add_get("/{name}", handle)
    server = await aiohttp_server(app)
    provider = await _provider(mass, ["246"])
    pick = provider._working_stream  # type: ignore[attr-defined]  # noqa: SLF001

    gone, works = str(server.make_url("/gone.aac")), str(server.make_url("/works.mp3"))
    assert await pick([gone, works, str(server.make_url("/later.mp3"))]) == works
    assert asked == ["/gone.aac", "/works.mp3"]
    asked.clear()
    assert await pick([gone]) == gone
    assert asked == []
    # none answers: the first is played, and the server reports why it fails
    assert await pick([gone, str(server.make_url("/gone2"))]) == gone


async def test_rate_limit(mass: MusicAssistant, aiohttp_server: Any) -> None:
    """A 429 is a hiccup, never a station that is gone, and nothing is asked until the wait ends."""
    asked: list[str] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        asked.append(request.path)
        if request.path == "/busy":
            return web.Response(status=429, headers={"Retry-After": "300"})
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/{name}", handle)
    server = await aiohttp_server(app)
    provider = await _provider(mass)
    fetch = provider._fetch  # type: ignore[attr-defined]  # noqa: SLF001
    assert await fetch(str(server.make_url("/gone"))) is None
    with pytest.raises(ProviderUnavailableError):
        await fetch(str(server.make_url("/busy")))
    wait = provider._wait_until - time.monotonic()  # type: ignore[attr-defined]  # noqa: SLF001
    assert 250 < wait <= 300
    with pytest.raises(ProviderUnavailableError):
        await fetch(str(server.make_url("/gone")))
    assert asked == ["/gone", "/busy"]


async def test_feed_hiccup_keeps_the_last_answer(mass: MusicAssistant) -> None:
    """A failed feed keeps its last answer a while, so the song does not flip to the stream title."""
    provider = await _provider(mass)
    ended = _feed(int(time.time()) - 400)
    answers: list[Any] = [ended, "down", "down", ended, None]

    async def fetch(_url: str, _params: dict[str, str] | None = None, **_: Any) -> Any:
        if (answer := answers.pop(0)) == "down":
            raise ProviderUnavailableError("down")
        return answer

    provider._fetch = fetch  # type: ignore[attr-defined]  # noqa: SLF001
    events = provider._events  # type: ignore[attr-defined]  # noqa: SLF001
    feeds = provider._feeds  # type: ignore[attr-defined]  # noqa: SLF001
    kept = provider._kept  # type: ignore[attr-defined]  # noqa: SLF001
    first = await events("056", "5067")
    assert first is not None
    _due, _answer, keep_until = feeds["056-5067"]
    feeds["056-5067"] = (0.0, first, keep_until)
    assert await events("056", "5067") is first
    assert "056-5067" in kept

    # its song ended while the feed fails: the stream title shows, not nothing
    async def artwork(_streamdetails: Any) -> None:
        return None

    mass.metadata.update_radio_stream_artwork = artwork  # type: ignore[method-assign,assignment]
    details = await provider.get_stream_details("056-5067", MediaType.RADIO)
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "NOORDKAAP - Ik hou van u"
    feeds["056-5067"] = (time.monotonic() + 60, first, keep_until)
    await provider._update_stream_metadata(details, 5)  # type: ignore[attr-defined]  # noqa: SLF001
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Ik hou van u"

    # kept too long: the stream title takes over
    feeds["056-5067"] = (0.0, first, 0.0)
    assert await events("056", "5067") is None
    # an answer clears it, and a refusal (4xx) is never kept
    feeds["056-5067"] = (0.0, None, 0.0)
    assert await events("056", "5067") is ended
    assert "056-5067" not in kept
    _due, _answer, keep_until = feeds["056-5067"]
    feeds["056-5067"] = (0.0, ended, keep_until)
    assert await events("056", "5067") is None


def _feed(start: int, title: str = "Arme Joe", cover: str | None = COVER) -> dict[str, Any]:
    """Return an answer of the feed with a song of 200 seconds."""
    return {
        "results": {
            "now": {
                "name": title,
                "artistName": "NOORDKAAP",
                "song": True,
                "imageUrl": cover or "",
                "startTime": str(start),
                "stopTime": str(start + 200),
            }
        },
        "pollNext": 6000,
    }


async def _times_setup(
    mass: MusicAssistant,
    feeds: list[dict[str, Any] | None],
    monkeypatch: pytest.MonkeyPatch,
    *,
    old_models: bool = False,
    heard_titles: bool = False,
) -> Any:
    """Return stream details, their callback and the lookups, with a feed that answers in turn."""
    provider = await _provider(mass)
    metadata_class: Any = StreamMetadata
    # the server loads the provider under its own module name
    loaded_sync = sys.modules[f"{type(provider).__module__}.sync"]
    # the server of the tests may lack the titles of a heard song: a stand-in says it has them
    monkeypatch.setattr(loaded_sync, "HAS_HEARD_TITLES", heard_titles)
    if old_models:

        @dataclass
        class OldStreamMetadata:
            """StreamMetadata of music_assistant_models 1.1.47."""

            title: str
            artist: str | None = None
            album: str | None = None
            image_url: str | None = None
            duration: int | None = None
            uri: str | None = None

        metadata_class = OldStreamMetadata
        loaded = sys.modules[f"{type(provider).__module__}.helpers"]
        monkeypatch.setattr(loaded, "StreamMetadata", OldStreamMetadata)
        monkeypatch.setattr(loaded, "HAS_SONG_TIMES", loaded.has_song_times(OldStreamMetadata))
    details = await provider.get_stream_details("056-5067", MediaType.RADIO)
    lookups: list[str] = []

    async def events(*_ids: str) -> dict[str, Any] | None:
        return feeds.pop(0)

    async def artwork(streamdetails: Any) -> None:
        lookups.append(streamdetails.stream_metadata.title)
        if streamdetails.stream_metadata.title != "Arme Joe":
            return
        # like the server: a new metadata without times, with a corrected title
        streamdetails.stream_metadata = metadata_class(
            title="Arme Joe (fixed)", artist="NOORDKAAP", image_url="https://img.example/c.jpg"
        )

    provider._events = events  # type: ignore[attr-defined]  # noqa: SLF001
    mass.metadata.update_radio_stream_artwork = artwork  # type: ignore[method-assign]
    return details, details.stream_metadata_update_callback, lookups


async def test_song_times_in_provider(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Times are set once at a new song and left alone while it stays; no feed: no times."""
    clock = [1000.0]
    monkeypatch.setattr("radioplayer.time.time", lambda: clock[0])
    details, callback, _ = await _times_setup(
        mass,
        [
            _feed(1000),
            _feed(1000),
            _feed(1100, "Other"),
            _feed(1100, "Other"),
            _feed(1150, "Other"),
            None,
        ],
        monkeypatch,
    )
    await callback(details, 0)
    first = details.stream_metadata
    assert first is not None
    assert (first.duration, first.elapsed_time, first.elapsed_time_last_updated) == (200, 1, 1001.0)

    # the same song later: nothing is rewritten
    clock[0] = 1005.0
    await callback(details, 5)
    assert details.stream_metadata is first
    assert (first.elapsed_time, first.elapsed_time_last_updated) == (1, 1001.0)

    # a new song starts with its own position
    clock[0] = 1101.0
    await callback(details, 6)
    assert details.stream_metadata is not first
    assert details.stream_metadata.elapsed_time == 1

    # the same song with the same start: untouched; with a new start: new times
    shown = details.stream_metadata
    clock[0] = 1105.0
    await callback(details, 7)
    assert (shown.elapsed_time, shown.elapsed_time_last_updated) == (1, 1101.0)
    clock[0] = 1160.0
    await callback(details, 8)
    assert details.stream_metadata is shown
    assert (shown.elapsed_time, shown.elapsed_time_last_updated) == (10, 1160.0)

    # the feed is down: the stream's title, no times
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Other - Song"
    await callback(details, 7)
    assert details.stream_metadata.title == "Song"
    assert details.stream_metadata.duration is None


async def test_song_times_after_cover_search(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cover search rebuilds the metadata; the times come back and its title is kept."""
    monkeypatch.setattr("radioplayer.time.time", lambda: 1010.0)
    details, callback, lookups = await _times_setup(mass, [_feed(1000, cover=None)], monkeypatch)
    await callback(details, 0)
    assert lookups == ["Arme Joe"]
    shown = details.stream_metadata
    assert shown.title == "Arme Joe (fixed)"
    assert (shown.duration, shown.elapsed_time) == (200, 10)


async def test_old_models_provider(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the models of Music Assistant 2.6 the provider sets what 0.5.2 set, data untouched."""
    monkeypatch.setattr("radioplayer.time.time", lambda: 1010.0)
    details, callback, lookups = await _times_setup(
        mass, [_feed(1000), _feed(1100), _feed(1100, cover=None)], monkeypatch, old_models=True
    )
    before = dict(details.data)
    await callback(details, 0)
    first = details.stream_metadata
    assert type(first).__name__ == "OldStreamMetadata"
    assert vars(first) == {
        "title": "Arme Joe",
        "artist": "NOORDKAAP",
        "album": None,
        "image_url": COVER,
        "duration": None,
        "uri": None,
    }
    # a new start time with the same song changes nothing
    await callback(details, 5)
    assert details.stream_metadata is first
    # the cover search path does not fail on the old class either
    details.stream_metadata = None
    await callback(details, 10)
    assert lookups == ["Arme Joe"]
    assert details.data == before


async def test_cover_search_does_not_repeat(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cover search corrects the title; the next ticks still see the same song."""
    monkeypatch.setattr("radioplayer.time.time", lambda: 1010.0)
    details, callback, lookups = await _times_setup(
        mass, [_feed(1000, cover=None)] * 3, monkeypatch
    )
    for elapsed in (0, 5, 10):
        await callback(details, elapsed)
    assert lookups == ["Arme Joe"]
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Arme Joe (fixed)"


@pytest.mark.parametrize(
    "kwargs", [{"old_models": True, "heard_titles": True}, {"heard_titles": False}]
)
async def test_heard_song_needs_server_and_models(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, bool]
) -> None:
    """Without the heard titles, or with old models, the provider is the one before."""
    details, callback, _ = await _times_setup(mass, [_feed(1000)], monkeypatch, **kwargs)
    assert details.stream_metadata_update_interval == STREAM_METADATA_UPDATE_INTERVAL
    before = dict(details.data)
    monkeypatch.setattr("radioplayer.time.time", lambda: 1010.0)
    await callback(details, 0)
    # no state in the data, and the song of the feed at once
    assert details.data == before
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Arme Joe"


async def test_heard_song_interval(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server with the heard titles asks the provider more often."""
    details, _callback, _ = await _times_setup(mass, [], monkeypatch, heard_titles=True)
    assert details.stream_metadata_update_interval == SYNC_METADATA_UPDATE_INTERVAL


def _bar_start(shown: StreamMetadata) -> float:
    """Return when the progress bar of what is shown started."""
    assert shown.elapsed_time is not None
    assert shown.elapsed_time_last_updated is not None
    return shown.elapsed_time_last_updated - shown.elapsed_time


def _song(start: int, title: str, artist: str, stop: int) -> dict[str, Any]:
    return {
        "name": title,
        "artistName": artist,
        "song": True,
        "imageUrl": COVER,
        "startTime": str(start),
        "stopTime": str(stop),
    }


async def test_heard_song_follows_the_stream(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The song shown changes when the listener hears the title, not when the feed lists it."""
    clock = [1010.0]
    monkeypatch.setattr("radioplayer.time.time", lambda: clock[0])
    one = _song(790, "Old Song", "OLD", 1000)
    two = _song(1000, "Arme Joe", "NOORDKAAP", 1200)
    three = _song(1200, "Next Song", "NEXT", 1400)
    before: dict[str, Any] = {"results": {"previous": [one], "now": two}, "pollNext": 6000}
    after: dict[str, Any] = {"results": {"previous": [one, two], "now": three}, "pollNext": 6000}
    feeds: list[dict[str, Any] | None] = [before, before, after, after, after, None, after]
    details, callback, _ = await _times_setup(mass, feeds, monkeypatch, heard_titles=True)
    assert details.data is not None
    data = details.data

    async def tick(at: float, elapsed: int) -> StreamMetadata | None:
        clock[0] = at
        await callback(details, elapsed)
        return cast("StreamMetadata | None", details.stream_metadata)

    # tuning in: nothing proves the station yet, so no song of the feed shows
    assert await tick(1010.0, 0) is None
    # the stream's first title is the song that plays: no bar yet
    data[STREAMDETAILS_INBAND_TITLE_KEY] = "NOORDKAAP - Arme Joe"
    shown = await tick(1015.0, 5)
    assert shown is not None
    assert (shown.title, shown.elapsed_time) == ("Arme Joe", None)
    # the feed lists the next song; the stream still plays this one
    data["pending_inband_stream_titles"] = [(240, time.monotonic(), "NEXT - Next Song")]
    shown = await tick(1210.0, 200)
    assert shown is not None
    assert shown.title == "Arme Joe"
    # the listener hears it: the song changes, with a bar from now
    del data["pending_inband_stream_titles"][:]
    data[STREAMDETAILS_INBAND_TITLE_KEY] = "NEXT - Next Song"
    shown = await tick(1230.0, 220)
    assert shown is not None
    assert (shown.title, shown.duration, shown.elapsed_time) == ("Next Song", 200, 1)
    shown = await tick(1240.0, 230)
    assert shown is not None
    # the bar is not rewritten while it runs: it still counts from the moment it was heard
    assert (shown.title, _bar_start(shown)) == ("Next Song", 1230)
    # the feed fails: the stream's own title; when it returns the song is the same
    shown = await tick(1242.0, 232)
    assert shown is not None
    assert (shown.title, shown.artist) == ("Next Song", "NEXT")
    shown = await tick(1244.0, 234)
    assert shown is not None
    assert (shown.title, _bar_start(shown)) == ("Next Song", 1230)
    # the position jitters by a second: the song, its bar and what was proven stay
    provider: Any = callback.__self__
    session = provider._sessions[id(details)]  # noqa: SLF001
    feeds.append(after)
    shown = await tick(1245.0, 233)
    assert shown is not None
    assert provider._sessions[id(details)] is session  # noqa: SLF001
    assert (shown.title, _bar_start(shown)) == ("Next Song", 1230)
    # a real start over begins a session again
    feeds.append(after)
    await tick(1250.0, 2)
    assert provider._sessions[id(details)] is not session  # noqa: SLF001


async def test_start_over_while_the_feed_is_down(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started over with the feed down and no stream title yet: the song of the play before goes."""
    # the song the feed listed 20 s ago is shown
    monkeypatch.setattr("radioplayer.time.time", lambda: 1050.0)
    details, callback, _ = await _times_setup(
        mass, [_feed(1000), None], monkeypatch, heard_titles=True
    )
    _set_proof(callback, "unprovable")
    await callback(details, 50)
    assert details.stream_metadata is not None
    await callback(details, 0)
    assert details.stream_metadata is None


async def test_call_from_before_a_restart_shows_nothing(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call still waiting for the feed when the stream starts over leaves the new session alone."""
    monkeypatch.setattr("radioplayer.time.time", lambda: 1050.0)
    details, callback, _ = await _times_setup(mass, [_feed(1000)], monkeypatch, heard_titles=True)
    provider: Any = callback.__self__
    await callback(details, 50)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow_events(*_ids: str) -> dict[str, Any] | None:
        waiting.set()
        await release.wait()
        return _feed(1000)

    provider._events = slow_events  # noqa: SLF001
    first = asyncio.create_task(callback(details, 60))
    await waiting.wait()
    # the stream starts over meanwhile, with nothing shown yet
    provider._session(details, 0)  # noqa: SLF001
    details.stream_metadata = None
    release.set()
    await first
    assert details.stream_metadata is None


async def test_station_without_flips_has_no_bar(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream whose titles never name a song shows the feed's song 20 s late, without a bar."""
    clock = [1030.0]
    monkeypatch.setattr("radioplayer.time.time", lambda: clock[0])
    feed: dict[str, Any] = {
        "results": {"previous": [_song(800, "Old Song", "OLD", 1000)], "now": _feed_song()},
        "pollNext": 6000,
    }
    details, callback, _ = await _times_setup(
        mass, [feed, None, feed, feed], monkeypatch, heard_titles=True
    )
    _set_proof(callback, "unprovable")
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "Some Station"
    await callback(details, 30)
    shown = details.stream_metadata
    assert shown is not None
    assert (shown.title, shown.duration, shown.elapsed_time) == ("Arme Joe", None, None)
    # the feed fails and returns: nothing steps back to the song before
    for at in (1032.0, 1034.0):
        clock[0] = at
        await callback(details, int(at - 1000))
    assert details.stream_metadata is not None
    assert details.stream_metadata.title == "Arme Joe"
    # the sessions go with the stream details
    provider: Any = callback.__self__
    assert len(provider._sessions) == 1  # noqa: SLF001
    del details, callback
    gc.collect()
    assert provider._sessions == {}  # noqa: SLF001


def _set_proof(callback: Any, state: str) -> Any:
    """Give the station of a callback a known proof, as if it came from the cache."""
    proof = Proof(state=state)
    callback.__self__._proofs["056-5067"] = proof  # noqa: SLF001
    return proof


def _feed_song() -> dict[str, Any]:
    return _song(1000, "Arme Joe", "NOORDKAAP", 1200)


async def test_hls_station_has_no_bar(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server hands over titles of an HLS stream too, but they never give it a bar."""
    clock = [1100.0]
    monkeypatch.setattr("radioplayer.time.time", lambda: clock[0])
    feed: dict[str, Any] = {"results": {"now": _feed_song()}, "pollNext": 6000}
    details, callback, _ = await _times_setup(mass, [feed] * 3, monkeypatch, heard_titles=True)
    details.path = "https://stream.example/live.m3u8"
    data = details.data
    data[STREAMDETAILS_INBAND_TITLE_KEY] = "Some - Thing"
    await callback(details, 20)
    data["pending_inband_stream_titles"] = [(50, time.monotonic(), "NOORDKAAP - Arme Joe")]
    await callback(details, 30)
    del data["pending_inband_stream_titles"][:]
    data[STREAMDETAILS_INBAND_TITLE_KEY] = "NOORDKAAP - Arme Joe"
    clock[0] = 1110.0
    await callback(details, 40)
    shown = details.stream_metadata
    assert shown is not None
    assert (shown.title, shown.duration, shown.elapsed_time) == ("Arme Joe", None, None)


async def test_flip_during_a_cover_search(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that comes while the cover is searched is skipped, but its flip keeps its time."""
    clock = [1030.0]
    monkeypatch.setattr("radioplayer.time.time", lambda: clock[0])
    feed: dict[str, Any] = {
        "results": {"now": _song(1000, "Arme Joe", "NOORDKAAP", 1200) | {"imageUrl": ""}},
        "pollNext": 6000,
    }
    details, callback, _ = await _times_setup(mass, [feed, feed], monkeypatch, heard_titles=True)
    data = details.data
    _set_proof(callback, "unprovable")
    data[STREAMDETAILS_INBAND_TITLE_KEY] = "OLD - Song before"
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow_search(_streamdetails: Any) -> None:
        waiting.set()
        await release.wait()

    mass.metadata.update_radio_stream_artwork = slow_search  # type: ignore[method-assign,assignment]
    data["pending_inband_stream_titles"] = [(30, time.monotonic(), "NOORDKAAP - Arme Joe")]
    first = asyncio.create_task(callback(details, 30))
    await waiting.wait()
    # the title is heard while the search runs: this call only records the flip, at its time
    del data["pending_inband_stream_titles"][:]
    data[STREAMDETAILS_INBAND_TITLE_KEY] = "NOORDKAAP - Arme Joe"
    clock[0] = 1040.0
    await callback(details, 40)
    provider: Any = callback.__self__
    session = provider._sessions[id(details)]  # noqa: SLF001
    assert [(f.title, f.time) for f in session.flips][-1] == ("NOORDKAAP - Arme Joe", 1040.0)
    release.set()
    await first
    clock[0] = 1050.0
    await callback(details, 50)
    shown = details.stream_metadata
    assert shown is not None
    assert (shown.title, shown.elapsed_time) == ("Arme Joe", 10)


async def test_title_set_at_the_first_call_is_the_tune_in(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new stream whose opening title is applied already proves the station, without a bar."""
    monkeypatch.setattr("radioplayer.time.time", lambda: 1030.0)
    feed: dict[str, Any] = {"results": {"now": _feed_song()}, "pollNext": 6000}
    details, callback, _ = await _times_setup(mass, [feed], monkeypatch, heard_titles=True)
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "NOORDKAAP - Arme Joe"
    await callback(details, 30)
    provider: Any = callback.__self__
    session = provider._sessions[id(details)]  # noqa: SLF001
    assert [f.first for f in session.flips] == [True]
    assert provider._proofs[details.item_id].state == "proven"  # noqa: SLF001
    assert details.stream_metadata is not None
    assert (details.stream_metadata.title, details.stream_metadata.elapsed_time) == (
        "Arme Joe",
        None,
    )


MASTER = "https://hls.example/live/master.m3u8"
MEDIA = "https://hls.example/live/media.m3u8"


def _media(title: str, *, target: int = 10) -> str:
    """Return a media playlist whose segments all carry a title."""
    lines = [f"#EXTM3U\n#EXT-X-TARGETDURATION:{target}"]
    name = title.replace(" ", "_")
    lines += [f'#EXTINF:{target},title="{title}",artist="Band"\n{name}-{n}.aac' for n in range(3)]
    return "\n".join(lines)


class _Heads:
    """Stand-in for the segment head reads: the bytes each address answers (none by default)."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {}
        self.reads: list[str] = []

    async def __call__(self, url: str) -> bytes:
        self.reads.append(url)
        answer = self.answers.get(url, b"")
        if isinstance(answer, Exception):
            raise answer
        return cast("bytes", answer)


class _Playlists:
    """Stand-in for the HTTP reads of the provider: what each address answers."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {
            MASTER: f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n{MEDIA}\n",
            MEDIA: _media("Song One"),
        }
        self.reads: list[str] = []

    async def __call__(self, url: str) -> tuple[str, str]:
        self.reads.append(url)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        return answer, url


async def _hls_setup(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, Any, _Playlists, list[str]]:
    """Return the provider, stream details, session getter, playlists and handed-over titles."""
    provider: Any = await _provider(mass)
    loaded_sync = sys.modules[f"{type(provider).__module__}.sync"]
    handed: list[str] = []
    monkeypatch.setattr(loaded_sync, "record_inband_title", lambda _d, title: handed.append(title))
    details = await provider.get_stream_details("056-5067", MediaType.RADIO)
    details.path = MASTER
    playlists = _Playlists()
    provider._get_text = playlists  # noqa: SLF001
    provider.heads = provider._get_head = _Heads()  # noqa: SLF001

    async def events(*_ids: str) -> dict[str, Any] | None:
        return None

    provider._events = events  # noqa: SLF001
    return provider, details, lambda: provider._sessions[id(details)], playlists, handed  # noqa: SLF001


def _segments_of(titles: list[str], target: int) -> str:
    """Return a media playlist whose segments carry one title each, oldest first."""
    lines = [f"#EXTM3U\n#EXT-X-TARGETDURATION:{target}"]
    lines += [
        f'#EXTINF:{target},title="{t}",artist="Band"\n{t}-{n}.aac' for n, t in enumerate(titles)
    ]
    return "\n".join(lines)


def _due(session: Any) -> None:
    session.hls_next_fetch = 0.0


async def test_hls_title_shown_when_the_feed_is_down(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The title in the playlist of an HLS stream is what shows while the feed is down."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    # the server of the tests has no heard titles: the title is read, so it is the stream's
    monkeypatch.setattr(
        sys.modules[f"{type(provider).__module__}.sync"], "record_inband_title", None
    )
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert details.data[STREAMDETAILS_INBAND_TITLE_KEY] == "Band - Song One"
    assert details.stream_metadata is not None
    assert (details.stream_metadata.artist, details.stream_metadata.title) == ("Band", "Song One")
    assert playlists.reads == [MASTER, MEDIA]
    assert handed == []
    assert session().hls_media_url == MEDIA


async def test_stream_title_shown_when_the_feed_names_nothing(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A feed that answers with only the station, or nothing, falls back to the stream title."""
    provider, details, _, _, _ = await _hls_setup(mass, monkeypatch)
    monkeypatch.setattr(
        sys.modules[f"{type(provider).__module__}.sync"], "record_inband_title", None
    )

    async def empty(*_ids: str) -> dict[str, Any] | None:
        now = {"type": "SI", "serviceName": "Willy", "name": "", "artistName": ""}
        return {"results": {"previous": [], "now": now, "next": []}, "pollNext": 6000}

    provider._events = empty  # noqa: SLF001
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert details.stream_metadata is not None
    assert (details.stream_metadata.artist, details.stream_metadata.title) == ("Band", "Song One")


async def test_hls_title_handed_over_once_per_title(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One playlist per target duration, one hand-over per new title."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    # the next callback comes before the next segment: no read
    await update(details, 2)
    assert playlists.reads == [MASTER, MEDIA]
    _due(session())
    await update(details, 10)
    assert playlists.reads == [MASTER, MEDIA, MEDIA]
    assert handed == ["Band - Song One"]
    playlists.answers[MEDIA] = _media("Song Two")
    _due(session())
    await update(details, 20)
    assert handed == ["Band - Song One", "Band - Song Two"]


async def test_hls_token_expired_resolves_again(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 403 on the media playlist reads the station address again next time."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    playlists.answers[MEDIA] = aiohttp.ClientResponseError(
        cast("Any", None), (), status=403, message="expired"
    )
    _due(session())
    await update(details, 10)
    assert session().hls_media_url is None
    assert session().hls_errors == 1
    playlists.answers[MEDIA] = _media("Song Two")
    _due(session())
    await update(details, 20)
    assert session().hls_errors == 0
    assert handed[-1] == "Band - Song Two"
    assert playlists.reads[-2:] == [MASTER, MEDIA]


async def test_hls_errors_never_break_the_callback(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing read only logs; the third failure in a row waits a minute."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    playlists.answers[MASTER] = TimeoutError()
    for position in (0, 10, 20):
        if position:
            _due(session())
        await update(details, position)
    assert session().hls_errors == 3
    assert session().hls_next_fetch > time.monotonic() + 30
    assert handed == []
    assert details.stream_metadata is None


async def test_hls_path_change_clears_the_reader(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new stream address (the server's restart) starts the reader over."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    assert session().hls_media_url == MEDIA
    other = "https://other.example/master.m3u8"
    playlists.answers[other] = _media("Other Song")
    details.path = other
    await update(details, 5)
    assert session().hls_source == other
    assert handed == ["Band - Song One", "Band - Other Song"]


async def test_non_hls_stream_reads_no_playlist(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an HLS stream is read."""
    provider, details, _, playlists, _ = await _hls_setup(mass, monkeypatch)
    details.path = "https://streams.example/056-5067.mp3"
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert playlists.reads == []


async def test_hls_pace_follows_the_target_duration(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One playlist is read per target duration, whatever the playlist says it is now."""
    provider, details, _, playlists, _ = await _hls_setup(mass, monkeypatch)
    clock = [1000.0]
    module = sys.modules[type(provider).__module__]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    assert len(playlists.reads) == 2
    for now in (1002.0, 1009.9):
        clock[0] = now
        await update(details, 1)
    assert len(playlists.reads) == 2
    clock[0] = 1010.0
    playlists.answers[MEDIA] = _media("Song Two", target=4)
    await update(details, 2)
    assert len(playlists.reads) == 3
    clock[0] = 1013.9
    await update(details, 3)
    assert len(playlists.reads) == 3
    clock[0] = 1014.0
    await update(details, 4)
    assert len(playlists.reads) == 4


@pytest.mark.parametrize(("start", "title"), [(36, "Middle"), (None, "Middle"), (12, "Newest")])
async def test_hls_reads_where_the_server_reads(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, start: int | None, title: str
) -> None:
    """The title is the one of the segment the server's start puts ffmpeg on."""
    provider, details, _, playlists, handed = await _hls_setup(mass, monkeypatch)
    playlists.answers[MEDIA] = _segments_of(["Oldest", "Middle", "Newest"], 12)
    loaded_sync = sys.modules[f"{type(provider).__module__}.sync"]
    if start is not None:
        details.data[loaded_sync.HLS_START_KEY] = start
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert handed == [f"Band - {title}"]


async def test_hls_hand_over_failure_is_swallowed(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that refuses the title does not break the callback or count as a failed read."""
    provider, details, session, _, _ = await _hls_setup(mass, monkeypatch)

    def refuse(_details: Any, _title: str) -> None:
        raise RuntimeError

    monkeypatch.setattr(
        sys.modules[f"{type(provider).__module__}.sync"], "record_inband_title", refuse
    )
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert session().hls_errors == 0


async def test_hls_state_cleared_when_the_stream_is_not_hls(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream address that stops being HLS drops what the reader knew."""
    provider, details, session, _, _ = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    assert session().hls_media_url == MEDIA
    details.path = "https://streams.example/056-5067.mp3"
    await update(details, 5)
    assert (session().hls_source, session().hls_media_url, session().hls_title) == (None,) * 3


async def test_hls_rate_limit_waits(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 or 503 waits at least the feed retry time, longer when the service asks."""
    provider, details, session, playlists, _ = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    module = sys.modules[type(provider).__module__]
    for status, headers, least in (
        (429, {"Retry-After": "300"}, 299),
        (503, {}, 59),
        # a broken header never stops reading for good nor turns the pace off
        (429, {"Retry-After": "inf"}, 59),
        (429, {"Retry-After": "nan"}, 59),
        (429, {"Retry-After": "999999"}, 3599),
    ):
        playlists.answers[MEDIA] = aiohttp.ClientResponseError(
            cast("Any", None), (), status=status, headers=cast("Any", headers)
        )
        _due(session())
        await update(details, 10)
        assert session().hls_next_fetch >= time.monotonic() + least
        assert session().hls_next_fetch <= time.monotonic() + 3601
    assert module.FEED_RETRY_SECONDS == 60


async def test_hls_result_of_a_stream_that_started_over_is_dropped(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that returns after the stream address changed writes nothing and hands nothing."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    handed.clear()
    other = "https://other.example/master.m3u8"

    async def slow(url: str) -> tuple[str, str]:
        # the server restarts the stream while the playlist is read
        session().clear_hls(other)
        return _media("Late"), url

    provider._get_text = slow  # noqa: SLF001
    _due(session())
    await update(details, 10)
    assert handed == []
    assert session().hls_media_url is None
    assert playlists.reads == [MASTER, MEDIA]


async def test_get_text_follows_redirects_and_reports_status(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, aiohttp_server: Any
) -> None:
    """The final address after a redirect is the base; a 403 clears the media playlist."""
    state = {"open": True}

    async def master(_request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound("/x/m.m3u8")

    async def master_two(_request: web.Request) -> web.StreamResponse:
        return web.Response(text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmedia.m3u8\n")

    async def media(_request: web.Request) -> web.StreamResponse:
        if not state["open"]:
            raise web.HTTPForbidden
        return web.Response(text=_media("Served"))

    app = web.Application()
    app.router.add_get("/master.m3u8", master)
    app.router.add_get("/x/m.m3u8", master_two)
    app.router.add_get("/x/media.m3u8", media)
    server = await aiohttp_server(app)
    provider, details, session, _, handed = await _hls_setup(mass, monkeypatch)
    del provider._get_text  # noqa: SLF001  # the real one reads from the test server
    details.path = str(server.make_url("/master.m3u8"))
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    assert session().hls_media_url == str(server.make_url("/x/media.m3u8"))
    assert handed == ["Band - Served"]
    state["open"] = False
    _due(session())
    await update(details, 10)
    assert session().hls_media_url is None
    assert session().hls_errors == 1


def _id3(*frames: tuple[str, bytes]) -> bytes:
    """Return an ID3v2.3 tag of text frames (UTF-8) and raw frames."""
    body = b"".join(n.encode() + len(d).to_bytes(4) + b"\x00\x00" + d for n, d in frames)
    size = len(body)
    syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    return b"ID3\x03\x00\x00" + syncsafe + body


async def test_hls_segment_head_read_once_per_segment(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head is read when the read point moves to a new segment; its tag beats the playlist."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    heads = provider.heads
    playlists.answers[MEDIA] = _segments_of(["Old", "New"], 4)
    heads.answers["https://hls.example/live/Old-0.aac"] = _id3(("TIT2", b"\x03Tagged"))
    heads.answers["https://hls.example/live/New-1.aac"] = _id3(("TIT2", b"\x03Newer"))
    details.data[sync_module(provider).HLS_START_KEY] = 12
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    # behind 0: the newest segment
    assert heads.reads == ["https://hls.example/live/New-1.aac"]
    assert handed == ["Newer"]
    for _ in range(3):
        _due(session())
        await update(details, 5)
    assert len(heads.reads) == 1
    assert session().hls_last_segment == "https://hls.example/live/New-1.aac"
    # the playlist moves on
    playlists.answers[MEDIA] = _segments_of(["Old", "New", "Next"], 4)
    _due(session())
    await update(details, 10)
    assert len(heads.reads) == 2
    assert handed == ["Newer", "Band - Next"]


async def test_hls_ad_segment_gives_no_title(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segment whose tag marks an ad hands over nothing, whatever its playlist line says."""
    provider, details, session, playlists, handed = await _hls_setup(mass, monkeypatch)
    playlists.answers[MEDIA] = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,Some - Thing\nad.aac\n"
    provider.heads.answers["https://hls.example/live/ad.aac"] = _id3(
        ("TIT2", b"\x03AdEndbreak"), ("TXXX", b"\x03cue_type\x00ad")
    )
    details.data[sync_module(provider).HLS_START_KEY] = 12
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert handed == []
    assert session().hls_last_segment == "https://hls.example/live/ad.aac"


async def test_hls_failed_head_falls_back_to_the_playlist_and_retries(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segment that cannot be read still gives its playlist title, and is tried again."""
    provider, details, session, _, handed = await _hls_setup(mass, monkeypatch)
    provider.heads.answers["https://hls.example/live/Song_One-1.aac"] = OSError("down")
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert handed == ["Band - Song One"]
    assert session().hls_last_segment is None
    assert session().hls_errors == 0
    provider.heads.answers.clear()
    _due(session())
    await provider._update_stream_metadata(details, 10)  # noqa: SLF001
    assert len(provider.heads.reads) == 2
    assert session().hls_last_segment == "https://hls.example/live/Song_One-1.aac"
    assert handed == ["Band - Song One"]


def sync_module(provider: Any) -> Any:
    """Return the sync module of the loaded provider."""
    return sys.modules[f"{type(provider).__module__}.sync"]


async def _hls_heard(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, title: str, now: float
) -> tuple[Any, Any, Any]:
    """Return the setup of an HLS stream whose server just handed over a heard title."""
    provider, details, session, _, _ = await _hls_setup(mass, monkeypatch)
    sync_mod = sync_module(provider)
    monkeypatch.setattr(sync_mod, "HAS_HEARD_TITLES", True)
    monkeypatch.setattr("radioplayer.time.time", lambda: now)
    feed = {
        "results": {
            "previous": [_song(900, "Old Song", "OLD", 1060)],
            "now": _song(1060, "Arme Joe", "NOORDKAAP", 1250),
        },
        "pollNext": 6000,
    }

    async def events(*_ids: str) -> dict[str, Any] | None:
        return feed

    provider._events = events  # noqa: SLF001
    update = provider._update_stream_metadata  # noqa: SLF001
    await update(details, 0)
    session().hls_next_fetch = float("inf")
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = "A - One"
    await update(details, 1)
    details.data[sync_mod.PENDING_TITLES_KEY] = [(30, time.monotonic(), title)]
    await update(details, 20)
    details.data[STREAMDETAILS_INBAND_TITLE_KEY] = title
    details.data[sync_mod.PENDING_TITLES_KEY] = []
    await update(details, 30)
    return sync_mod, details, session


async def test_hls_heard_song_title_gives_no_flip(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A song title of an HLS stream is no flip: the clock shows the feed song, without a bar."""
    _, details, session = await _hls_heard(mass, monkeypatch, "NOORDKAAP - Arme Joe", 1100.0)
    assert session().flips == []
    shown = details.stream_metadata
    assert shown is not None
    assert (shown.title, shown.duration, shown.elapsed_time) == ("Old Song", None, None)


async def test_hls_head_rate_limit_backs_off(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 on a segment head waits like a failed playlist read, with no playlist fallback."""
    provider, details, session, _, handed = await _hls_setup(mass, monkeypatch)
    provider.heads.answers["https://hls.example/live/Song_One-1.aac"] = aiohttp.ClientResponseError(
        cast("Any", None), (), status=429, headers=cast("Any", {"Retry-After": "300"})
    )
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    assert handed == []
    assert session().hls_errors == 1
    assert session().hls_next_fetch >= time.monotonic() + 299


async def test_hls_segment_handed_over_once_after_a_failed_head(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retried head of a segment already handed over by its playlist title adds nothing."""
    provider, details, session, _, handed = await _hls_setup(mass, monkeypatch)
    url = "https://hls.example/live/Song_One-1.aac"
    provider.heads.answers[url] = OSError("down")
    await provider._update_stream_metadata(details, 0)  # noqa: SLF001
    provider.heads.answers[url] = _id3(("TIT2", b"\x03Other"))
    _due(session())
    await provider._update_stream_metadata(details, 10)  # noqa: SLF001
    assert handed == ["Band - Song One"]
    assert session().hls_last_segment == url


KEY = "radioplayer.proof.056-5067"
NAMED = "NOORDKAAP - Arme Joe"


def _heard(callback: Any, clock: list[float], monkeypatch: pytest.MonkeyPatch) -> Any:
    """Return a function that calls the callback of a stream at a time, with the title applied."""
    monkeypatch.setattr("radioplayer.time.time", lambda: clock[0])

    async def call(details: Any, at: float, elapsed: int, title: str | None = None) -> Any:
        clock[0] = at
        if title is not None:
            details.data[STREAMDETAILS_INBAND_TITLE_KEY] = title
        await callback(details, elapsed)
        return details.stream_metadata

    return call


async def test_proof_is_kept_a_week_and_found_again_after_a_restart(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proven station is remembered; after a restart no queued song shows before a title names one."""
    queued = _song(1200, "Next Song", "NEXT", 1400)
    feed: dict[str, Any] = {
        "results": {"previous": [_feed_song()], "now": queued},
        "pollNext": 6000,
    }
    feeds: list[dict[str, Any] | None] = [{"results": {"now": _feed_song()}, "pollNext": 6000}]
    details, callback, _ = await _times_setup(mass, feeds, monkeypatch, heard_titles=True)
    provider: Any = callback.__self__
    call = _heard(callback, [1030.0], monkeypatch)
    sets: list[tuple[Any, ...]] = []
    real_set = mass.cache.set

    async def spy(*args: Any, **kwargs: Any) -> None:
        sets.append((args, kwargs))
        await real_set(*args, **kwargs)

    monkeypatch.setattr(mass.cache, "set", spy)
    shown = await call(details, 1030.0, 30, NAMED)
    assert shown is not None
    assert shown.title == "Arme Joe"
    assert sets == [
        (
            (KEY, "proven"),
            {"expiration": 604800, "provider": provider.instance_id},
        )
    ]
    assert await mass.cache.get(KEY, provider=provider.instance_id) == "proven"
    # the server restarts: nothing is held, the proof is read from the cache once
    provider._proofs.clear()  # noqa: SLF001
    provider._sessions.clear()  # noqa: SLF001
    provider._last.clear()  # noqa: SLF001
    again = await provider.get_stream_details("056-5067", MediaType.RADIO)
    feeds.extend([feed] * 3)
    monkeypatch.setattr(mass.cache, "set", real_set)
    assert await call(again, 1215.0, 5) is None
    assert provider._proofs["056-5067"].state == "proven"  # noqa: SLF001
    assert await call(again, 1220.0, 10) is None


async def test_a_speaker_move_goes_on_with_the_song(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new stream of the station that plays on keeps the song shown, not the feed's queued one."""
    queued = _song(1200, "Next Song", "NEXT", 1400)
    feed: dict[str, Any] = {
        "results": {"previous": [_feed_song()], "now": queued},
        "pollNext": 6000,
    }
    feeds: list[dict[str, Any] | None] = [feed] * 6
    details, callback, _ = await _times_setup(mass, feeds, monkeypatch, heard_titles=True)
    provider: Any = callback.__self__
    call = _heard(callback, [1030.0], monkeypatch)
    shown = await call(details, 1030.0, 30, NAMED)
    assert shown is not None
    assert shown.title == "Arme Joe"
    await call(details, 1200.0, 200)
    moved = await provider.get_stream_details("056-5067", MediaType.RADIO)
    # the title of the song that plays on is lost on the new stream
    shown = await call(moved, 1215.0, 3)
    assert shown is not None
    assert shown.title == "Arme Joe"
    # a minute later nothing carries on: no queued song, nothing the stream did not name
    fresh = await provider.get_stream_details("056-5067", MediaType.RADIO)
    assert await call(fresh, 1400.0, 2) is None


async def test_two_streams_share_the_proof_of_a_station(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What one stream proves holds for the other, and the cache is asked once."""
    queued = _song(1200, "Next Song", "NEXT", 1400)
    feed: dict[str, Any] = {
        "results": {"previous": [_feed_song()], "now": queued},
        "pollNext": 6000,
    }
    details, callback, _ = await _times_setup(mass, [feed] * 6, monkeypatch, heard_titles=True)
    provider: Any = callback.__self__
    asked: list[str] = []
    real_get = mass.cache.get

    async def get(key: str, *args: Any, **kwargs: Any) -> Any:
        asked.append(key)
        return await real_get(key, *args, **kwargs)

    monkeypatch.setattr(mass.cache, "get", get)
    other = await provider.get_stream_details("056-5067", MediaType.RADIO)
    call = _heard(callback, [1030.0], monkeypatch)
    await call(details, 1030.0, 30, NAMED)
    # the other stream has its own session, no title yet, and the queued song is not shown
    assert provider._sessions[id(details)] is not None  # noqa: SLF001
    assert await call(other, 1215.0, 40) is None
    assert provider._sessions[id(other)] is not provider._sessions[id(details)]  # noqa: SLF001
    assert asked == [KEY]
    assert provider._proofs["056-5067"].state == "proven"  # noqa: SLF001


async def test_a_failing_cache_keeps_the_proof_in_memory_only(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading or writing the cache never breaks a call; a failed read is not tried again."""
    feed: dict[str, Any] = {"results": {"now": _feed_song()}, "pollNext": 6000}
    details, callback, _ = await _times_setup(mass, [feed] * 6, monkeypatch, heard_titles=True)
    provider: Any = callback.__self__
    calls: list[str] = []

    async def failing(*_args: Any, **_kwargs: Any) -> None:
        calls.append("x")
        raise RuntimeError("cache is gone")

    monkeypatch.setattr(mass.cache, "get", failing)
    monkeypatch.setattr(mass.cache, "set", failing)
    call = _heard(callback, [1030.0], monkeypatch)
    # unknown: no song of the feed
    assert await call(details, 1030.0, 20) is None
    assert provider._proofs["056-5067"].state == "unknown"  # noqa: SLF001
    assert await call(details, 1040.0, 30) is None
    assert calls == ["x"]
    # a flip proves the station, in memory
    shown = await call(details, 1050.0, 40, NAMED)
    assert shown is not None
    assert shown.title == "Arme Joe"
    assert provider._proofs["056-5067"].state == "proven"  # noqa: SLF001
    assert not provider._proofs["056-5067"].dirty  # noqa: SLF001
    assert calls == ["x", "x"]
