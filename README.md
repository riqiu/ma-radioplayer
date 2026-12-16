# Radioplayer for Music Assistant

A [Music Assistant](https://music-assistant.io) community provider for radio stations that
show what really plays. It finds the stations of [Radioplayer](https://radioplayer.org) by
search, plays them from the streams Radioplayer itself lists, and asks the public Radioplayer
feed for the artist, the title and the cover of the song on air. It checks the feed against the
station's own stream, so a song the feed lists but the station never airs is not shown.

Most radio streams carry a title of their own, but many stations leave the last song in it
during the adverts, the news and the talk, or only send the station name. Radioplayer is the
listings service that many European broadcasters use for their own apps, so its feed follows
the programme.

## What you see

- **During a song:** the artist, the title and the cover from Radioplayer. When the feed only
  has the station logo for that song, Music Assistant looks for a cover itself, as it does for
  other radio stations.
- **In step with what you hear** (Music Assistant 2.11 or later): the feed lists a song when
  the station starts it, but the stream reaches you 20 seconds to a minute later. The song
  changes when the stream's own title says it has started. Once a station's stream titles have
  named a song of the feed, only the stream decides what shows: a song the feed lists but the
  station never airs is not shown, and a title the feed does not list yet shows as text (artist
  and title, no cover) until the feed lists it. The player then also shows how far the song is
  and how long it lasts.
- **Until the stream confirms the feed:** a station shows its name and logo, not a song of the
  feed that may not be on air. The first stream title that names a song of the feed confirms
  it, usually right after the start and at the latest at the next song. The provider remembers
  this for 7 days, also across restarts, and a station moved to another speaker keeps the song
  it shows. A station whose stream titles never name a song is covered under Limits.
- **HLS stations** follow the feed with a fixed delay, without a progress bar; their stream
  titles show only when the feed has nothing (below).
- **No progress bar when the feed's lengths are placeholders:** some stations give every song
  the same length (180 or 200 seconds, whatever plays). The song then shows without a bar and
  stays until the stream names the next one (12 minutes at most) on a station whose stream
  titles name songs; on other stations it ends when the feed lists the next song, or after twice
  the placeholder length.
- **Progress on Music Assistant 2.10:** the song changes when the feed lists it, and the
  player shows how far it is from the start and end the feed gives.
- **Between songs** (adverts, news, talk): the name of the programme or the station, with its
  logo, and no artist.
- **When the feed can't be reached or has nothing on the station** (no song, programme or
  history): the title the stream carries, as for any other radio station, until the feed names
  something again. On an HLS station that is the title in its segments (an ID3 tag) or its
  playlist (`#EXTINF`, as `Artist - Title`, or `title=` and `artist=`); some stations rotate the
  song with their own name there. A title whose artist is the station's name, or two or more
  words of it, such as `Studio Brussel - Het Land van Ooit`, is shown whole, without an artist.
  A feed that can't be reached for a moment changes nothing: its last answer stands for up to
  3 minutes more, until the song it names ends.

## Recently played

Under **Browse > Radioplayer > Recently played**, each station of the settings or of the
library has a folder with the songs it played last, newest first: the artist, the title and
the cover, as far back as the feed goes (about half an hour to an hour). The provider can't
play a single song from the radio, so a song opens the tracks that your other music providers
find for its artist and title, ready to play, followed by the station itself. A song without
an artist in the feed opens the station only. The tracks found are kept for a few minutes and
shared by all users of the server, so on a server with several users one may see tracks
found for another.

## All stations

Under **Browse > Radioplayer > All stations**, every country Radioplayer serves has a
folder: the countries picked in the settings first, then the others by name. Inside a
country the stations are listed by first letter (names that start with a digit or a symbol
are under **#**), and play or can be added to the library like a station found by search.
A country with stations in several languages, such as Belgium (Dutch, French), Finland
(Finnish, Swedish) or Switzerland, has a folder per language first, the most used language
on top. The lists are the live stations of each country in Radioplayer's web player
([play.radioplayer.org](https://play.radioplayer.org)), fetched when the country is first
opened, and are kept for a day; a station without a stream is left out, as it can't play.
A letter with more than 150 stations opens into folders by the first characters of the
name, longer until no folder has more than 150 stations; a folder that would have a single
child skips ahead to where the names differ (for instance the Radio... stations of Germany
under **R**).

## Install

Install the provider from the
[community catalog](https://github.com/music-assistant/community-catalog) in the settings of
your Music Assistant server, then add it under **Settings > Providers**.

## Find stations

Pick one or more **Countries** in the settings of the provider. Until you pick, it is the
country of your server, from its time zone (`Europe/Brussels` gives Belgium) or else the
language setting of Music Assistant (`en_GB` gives the United Kingdom), when Radioplayer runs
there; otherwise none is picked, and the search answers with one entry that says to pick a
country. The
search of Music Assistant then finds the Radioplayer stations of those countries under
**Radio**; add the ones you want to your library. Radioplayer gives the search on these
countries: Austria, Belgium, Canada, Denmark, Finland, France, Germany, Italy, Luxembourg,
Norway, Spain, Switzerland and the United Kingdom.

A station found by search plays the stream with the highest bit rate that Radioplayer
lists for it, asked again at every start. Radioplayer sometimes lists streams that are gone
beside ones that work, so when a station has several the provider opens each in turn, reads
only the answer's headers, and plays the first that answers. The address is used as given,
with the parameters by which the station counts its listeners.

## Own stations

Optional: the setting **Own stations** is for a station the search doesn't find, such as one
in another country, or one that should play another stream. One station per line, in the form

```text
name | stream URL | Radioplayer id
```

with an optional logo URL at the end:

```text
Willy | https://example.com/willy.mp3 | 056/5067
Studio Brussel | https://example.com/stubru.aac | 056/5001 | https://example.com/stubru.png
```

- **name:** the name to show in Music Assistant.
- **stream URL:** the audio stream of the station, as you would add it as a radio station.
  The provider doesn't look streams up, so use the one you already play.
- **Radioplayer id:** the country code, a slash and the id of the station on Radioplayer (see
  below).
- **logo URL** (optional): the picture of the station in the library.

These stations appear in the library under **Radio**. A line that can't be read is skipped
and named in the log of the server. Two lines with the same Radioplayer id are not allowed, as
the id is the identity of the station in Music Assistant: changing it makes a new station,
and favourites or presets of the old one stop working. A station found by search has the same
id, so a line for it replaces the station's name, stream and logo while favourites and presets
keep working.

### Find the Radioplayer id

The country code is the
[ISO 3166-1 numeric code](https://en.wikipedia.org/wiki/ISO_3166-1_numeric) of the country,
with three digits: `056` for Belgium, `826` for the United Kingdom, `276` for Germany, and so
on. Radioplayer runs in a number of European countries only.

The station id is in the search of the feed. Open, for a station named Willy in Belgium:

```text
https://core-search.radioplayer.cloud/056/qp/v4/search?query=willy
```

and take the `rpId` of the station in the answer, here `5067`, which gives `056/5067`. The
answer also has the `imageUrl` of the logo, which you can use as the logo URL.

To check an id, open the feed of what plays now; it should name the station:

```text
https://core-search.radioplayer.cloud/056/qp/v4/events?rpId=5067
```

## How it works

While a station plays, Music Assistant asks the provider every few seconds what plays. The
provider asks the feed of that station at most as often as the feed says it may (its
`pollNext`, kept between 10 seconds and 5 minutes) and shares the answer between all players
on that station. After a failed request it waits a minute before it asks again. When
Radioplayer answers that it gets too many requests (429), the provider asks it nothing at all
until the wait it names is over, at least a minute; stations found through the search can't
be started in that time, as their stream is looked up at Radioplayer. It sends no
account, key or personal data: only the id of the station, or the text searched for.

A search asks each picked country once and keeps the answer for a day. Opening a song under
Recently played searches your music providers for it, as the search of Music Assistant does.
Starting a station found by search asks Radioplayer's live stations for its streams. A
station they no longer list, such as one added to the library earlier, is looked up in
Radioplayer's older station directory instead.

The provider tells Music Assistant to keep the title of the stream aside instead of showing
it. The provider uses that title to tell when a song starts and whether the feed's song is
really on air, and shows it itself while the feed has nothing. Which stations their stream has
confirmed is kept in the cache of Music Assistant, on the server.

## Limits

- Only stations on Radioplayer, in a country where it runs, show what plays from the feed.
- The feed, the search, the live stations and the station directory are the public,
  unofficial API of the Radioplayer web player. They need no key, but have no documentation
  or promise of stability; this project is not affiliated with Radioplayer and may break when they change.
  If the feed changes, the stations still play and show the title of the stream; if the
  live stations change, only own stations play.
- On HLS stations and stations whose stream titles name no songs, the feed and the audio are
  not in exact sync: a new song can show some seconds early or late.
- A station whose stream titles never name a song (an id or an advert marker only) can't be
  checked against the air. Once the provider has seen enough of the stream to know this, a few
  minutes the first time and remembered for 7 days, it shows the song the feed listed 20 seconds
  ago, which may be one the station never plays, and no progress bar when the feed's lengths
  are placeholders.
- Recently played lists what the feed lists, including songs a station never aired.
- Not included, on purpose: browsing by genre (Radioplayer's categories don't follow the
  country), podcasts (Radioplayer's are catch-up audio that expires within days, and the big
  ones have providers of their own, such as BBC Sounds and ARD Audiothek) and recommended
  stations (the same list for everyone in a country).

## Development

The repository follows the
[community provider template](https://github.com/music-assistant/community-provider-template).
With [uv](https://docs.astral.sh/uv/) and Python 3.14:

```shell
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy radioplayer tests
```

The parsing of the settings and of the Radioplayer answers is in `radioplayer/helpers.py`, apart from the
server, with its tests in `tests/test_helpers.py`.

## Licence

[Apache License 2.0](LICENSE). Radioplayer is a trademark of its owners; this project is not
made or endorsed by them.
