<p align="center">
  <img src="web/icon.svg" width="72" height="72" alt="">
</p>

<h1 align="center">west.spherein.space</h1>

<p align="center">
  A movie, TV and live sports site for a phone or TV browser, with a Fire TV app that drives the players from the remote.
</p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/storage-PostgreSQL-4169E1?logo=postgresql&logoColor=white">
  <img alt="Docker image" src="https://img.shields.io/badge/container-Docker-2496ED?logo=docker&logoColor=white">
  <img alt="Fire TV app" src="https://img.shields.io/badge/app-Fire%20TV%20%2F%20Android%20TV-FF9900?logo=android&logoColor=white">
</p>

WestViewer is one small Python server (standard library HTTP server, no framework) and one HTML page. It lists what
is out there from Cinemeta (Stremio's public metadata service), what aired today from TVmaze, and live games from a
public sports stream list with ESPN scores. Playback is embedded from public third-party players, looked up by IMDb or
TMDB id. Your list, what you watched and where you stopped are kept in PostgreSQL, so a phone and a TV share them.

It is built to run behind the sphere-auth gateway (an SSO reverse proxy that signs people in once and vouches for
them in a signed header), so it has no sign-in of its own. It is the movie and TV sibling of
[manga.spherein.space](https://github.com/jacob-dash/manga-spherein-space) and shares its look and structure.

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Finding by story](#finding-by-story)
- [Players](#players)
- [Live sports](#live-sports)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [API](#api)
- [Access model](#access-model)
- [Security notes](#security-notes)
- [Fire TV app](#fire-tv-app)
- [Development](#development)
- [Deployment](#deployment)
- [Project layout](#project-layout)
- [Troubleshooting](#troubleshooting)
- [Credits](#credits)

## Features

**Home**
- A rotating hero of popular films.
- **Continue watching**: resume a film or episode, or the next unwatched aired episode, with an "N new" badge for
  episodes that aired in the last 8 days.
- **New on TV**: episodes of well-known shows that aired today and yesterday on US TV and streaming (TVmaze).
- A **Live sports** row when something is on, then popular, new and top rated movies and series.

**Watch party**
- A button in the player makes a link; people who open it watch along without an account. See [Players](#players).

**Finding titles**
- **Browse**: movies or series; popular, top rated or new (by year); filtered by genre; endless scroll.
- **Search**: movies and series by title, and below them the ones whose story fits what was typed ("a man lives the
  same day over and over"). Cast names on a title page search too. See [Finding by story](#finding-by-story).
- **Title pages** (`/movie/<imdb id>`, `/series/<imdb id>?s=N`): backdrop, logo, details, cast, YouTube trailer,
  My list and Mark watched. For a series: every season and episode with air dates, a watched tick per episode
  (marking one can mark every earlier aired one too), and the main button set to Resume, Watch the next episode, or
  All caught up. **More like this**: the nearest by story and genre.

**Player** (`/watch/movie/<id>`, `/watch/series/<id>/<season>/<episode>?p=<server>`)
- The chosen embed player full screen, a **server switcher** (a green or red dot shows whether the server's own check
  reached that player lately), Mark watched and Next episode.
- It starts where you stopped, on whichever device that was; `?t=<seconds>` starts somewhere else once (`?t=0`, the
  **Start over** button). Reports are kept in the browser until the server has them, so a lost connection costs nothing.
  Watching something again works like the first time. The rules: [docs/progress.md](docs/progress.md).
- Players that report their position (VidLink, VidFast, Videasy, through `postMessage`) keep your place, count past
  90% as watched, and offer the next episode with a 10-second countdown. A player's "ended" message counts only
  within 3 minutes of the end or past 90%, so an ad or a broken stream saying "ended" early is ignored.
- The last server you picked is remembered on that device.

**More**
- **Sports** (`/sports`, `/sports/watch/<event id>?f=<feed>`): live games and 24/7 channels with live scores. See
  [Live sports](#live-sports).
- **Calendar**: episodes of the series on your list or in your history, from two weeks back to six weeks ahead.
- **My list** (`/library?s=list|history`): your list, and a history of everything started or watched.
- **TV mode** through the shared `web/tv.js` (on automatically in TV browsers; `?tv=1` / `?tv=0` forces it for one
  page load). A cross-origin player can't be driven by `tv.js` once it has focus; the TV browser's own Back still
  leaves it. The [Fire TV app](#fire-tv-app) removes that limit.
- A web app manifest, so the site can be added to a phone's home screen.

## How it works

```mermaid
flowchart LR
    B["Phone, TV browser<br/>or Fire TV app"] -->|HTTPS| G["SSO gateway<br/>(sphere-auth)"]
    G -->|"X-Sphere-Auth (v2, Ed25519)"| S["WestViewer<br/>server.py :8870"]
    S --> CM["Cinemeta<br/>catalogs, search, episodes"]
    S --> TM["TVmaze schedule"]
    S --> PPV["ppv.st stream list"]
    S --> ESPN["ESPN scoreboard"]
    S --> PG[("PostgreSQL<br/>list_items, watch")]
    B -. "iframe, by IMDb / TMDB id" .-> P["Embed players<br/>(VidLink, VidSrc, ...)"]
    B -. "posters, backdrops" .-> IMG["metahub / TVmaze images"]
```

- The server gathers metadata and keeps your list and progress. It never relays video or images: players, posters and
  backdrops load in the viewer's browser straight from their own hosts.
- Metadata answers are cached in memory (catalogs 6 hours, search 1 hour, series 3 hours, movies 24 hours, the TV
  schedule 1 hour, the sports list 60 seconds, scores 25 seconds). When a source fails, the last good answer is served
  for up to a day instead of an error.
- Calendar and Continue watching look up many titles at once on their own thread pool and wait at most 15 and 10
  seconds; late titles use the copy kept from before. Search, the TV schedule and sports never queue behind them, and
  scores wait at most 6 seconds.
- A save made while Cinemeta is down still goes through, with the title name and pictures stored before (or the bare
  id until the next save).

## Finding by story

`catalogue.bin` holds about 16,700 films and 8,000 series: names, years, genres, a small word vector each, which words
occur in each description, and each title's nearest ones. No descriptions. [`discover.py`](discover.py) maps it
read-only and reads it all per search (about 0.2 s, one at a time, kept for 6 hours): no model server, database
extension or job. Newer titles are found by name only until it is made again; their "More like this" goes by
Cinemeta's description. Without the file, search is by title and "More like this" is the genre's popular list.

Of 26 descriptions written beforehand and not used for tuning, 22 find their title in the first ten, 16 in first place (2026-12-24).

It is made by hand, once or twice a year (numpy is needed only here):

```sh
python scripts/fetch_catalogue.py <folder outside the repo>      # about an hour, at the pace the sources allow
python scripts/build_catalogue.py <folder> --check
```

Sources: [TVmaze](https://www.tvmaze.com) and [Wikipedia](https://en.wikipedia.org) (both
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)), [Wikidata](https://www.wikidata.org) (CC0).
`catalogue.bin` is under CC BY-SA 4.0. The word model `search_model.bin` is minishlab/potion-base-8M (MIT). Both are
credited, with the licence texts or links, in [`NOTICE.md`](NOTICE.md).

## Players

The embed players are listed in `DEFAULT_PROVIDERS` in [`server.py`](server.py): VidLink, VidSrc, 2Embed, VidFast,
Videasy, VidSrc.cc, VidSrc.su and MultiEmbed. They change domains and break often, so a `providers.json` file in the
data folder replaces the whole list without touching code (re-read when it changes):

```json
{ "providers": [
  { "id": "vidlink", "name": "VidLink", "needs": "tmdb", "events": true,
    "movie": "https://vidlink.pro/movie/{tmdb}?primaryColor={color}&startAt={t}",
    "tv": "https://vidlink.pro/tv/{tmdb}/{s}/{e}?primaryColor={color}&startAt={t}" },
  { "id": "old", "name": "Old one", "movie": "https://...", "tv": "https://...", "off": true }
] }
```

| Field | Meaning |
|---|---|
| `id` | 1 to 30 letters, digits, `_` or `-` |
| `name` | label in the server menu |
| `needs` | `imdb` (default) or `tmdb`: which id the templates use |
| `events` | `true` when the player posts its position to the page |
| `movie`, `tv` | URL templates; both must be `https` |
| `off` | `true` hides the player |
| `sandbox` | `true` always sandboxes this player, `false` never does; either way its menu shows no switch |
| `referrer` | `origin`, `strict-origin`, `strict-origin-when-cross-origin` or `no-referrer` (the default) |

Placeholders: `{imdb}` `{tmdb}` `{s}` `{e}` `{t}` (seconds to start at; `startAt=0` / `progress=0` is dropped) and
`{color}` (the accent colour, hex without `#`). An unknown placeholder becomes empty, by the same rule in the page and
in the server's check.

**Health checks.** Every 3 hours the server loads each player's movie URL for a well-known film and logs
`[players] id:ok ...`. That only orders the list and colours the dot: the viewer's own network loads the player, and
a name that doesn't resolve on the server's network may resolve elsewhere. `--no-checks` turns this off.

Tested from the author's network on 2026-12-07: VidLink plays and reports progress; VidSrc (vidsrc.to, which moves to
vidsrc.sh) plays; 2Embed loads slowly; VidFast, VidSrc.cc and MultiEmbed refused the connection and Videasy's name
didn't resolve there (they may work on another network); VidSrc.su found no servers.

**Pop-ups.** The embed players carry ads, and they get no Referer. Sandboxing them (no pop-ups, no taking the page
somewhere else) is **off by default**, because most players detect the sandbox and refuse to play. Turn it on per
browser with "Block pop-ups and redirects" in the server or feed menu; with it on, one player (or one feed site) can be
let out on its own ("Let ... play without it", kept in that browser).

> [!WARNING]
> With the sandbox off, a player can open pop-ups and, after a click, send the whole tab elsewhere. A content blocker
> in the browser (uBlock Origin, or a DNS blocker) is the practical defence. The Fire TV app only ever shows this
> site, the gateway's sign-in and GitHub.

### Watch party

`web/party.js` tells the watch host what this page plays; the party itself, its limits and the guests' page are in
[AnimeViewer](https://github.com/jacob-dash/anime-spherein-space#watch-party), whose server answers that host. Players are other sites in a frame and take
no commands, so guests are kept in step by closing the player on pause and opening it again at the owner's place. That needs
a player that reports its position (`"events": true`) and takes a start time (`{t}`):

| Player | Guests |
|---|---|
| VidLink | in step to a few seconds (tested) |
| VidFast, Videasy | made the same way, not tested: they did not answer when this was built |
| the others | not in step: they say nothing about where they are |
| live feeds | start, pause and change together; seconds apart |

## Live sports

- Live games and 24/7 channels come from ppv.st's public list (`api.ppv.st/api/streams`, cached 60 seconds): what's
  on now, then upcoming games by day, filtered by sport, refreshed every 30 seconds while the page is visible.
- Live scores come from ESPN's public scoreboard (`site.api.espn.com`, cached 25 seconds), matched by the two team
  names and the start time, for the NFL, NBA, WNBA, NHL, MLB, MLS, Liga MX, college football and basketball, and the
  big European leagues and cups. The score in the player's top bar updates every 30 seconds.
- The player embeds ppv.st's feed, with its alternative feeds in the Feeds menu. The ppv.st player opens an ad tab on
  the first click or two before it plays. Tested 2026-12-07: NFL Network played at 1080p inside the page.

**Feed quality.** The video goes from ppv.st's CDN straight to the viewer, never through this server. Each "HD" feed
is one quality only (1080p60, about 10 Mbit/s, 6 MB every 5 seconds, with only 20 seconds of playlist), so a device
that falls behind cannot step down: it stalls and skips ahead. Its "SD" twin is 540p60 at about 1.5 Mbit/s.

- The feed quality last picked is kept per device (`sportsQ` in local storage), and a device that reports 1 GB of
  memory or less starts on SD.
- Measured on a Fire TV Stick (model AFTSSS, 1 GB): an HD segment took 5 to 6.5 seconds to fetch and unpack, the buffer
  sat at 0 to 3 seconds and playback stalled and skipped; SD held 9 to 18 seconds of buffer with no stall.
- In the Fire TV app a watchdog reads the player's clock: an HD feed that stood still for 10 seconds within two minutes
  (or stalled three times in five) is swapped for its SD twin, and a player frozen for 20 seconds is loaded again. The
  app sends its numbers to `/api/tvstat`, which writes `[tv] play ev=... q=hd|sd played=... stalled=... low=...`
  lines to the server log (at most 40 in ten minutes).

## Requirements

- Python 3.10 or newer (the container image uses 3.13).
- The packages in [`requirements.txt`](requirements.txt), every one pinned by hash: `cryptography` (the gateway
  assertion check), `psycopg[binary]` and `psycopg-pool` (PostgreSQL).
- PostgreSQL for shared storage. Without one, the server can keep the list and progress in JSON files (see
  [Quick start](#quick-start)).
- The sphere-auth gateway in front, for access from other devices.
- For the Fire TV app only: the Android SDK and a JDK (see [Fire TV app](#fire-tv-app)).

## Quick start

```sh
pip install --require-hashes -r requirements.txt

# With PostgreSQL
DATABASE_URL=postgresql://west:secret@localhost:5432/west python server.py
# -> http://127.0.0.1:8870

# A test copy: no player checks, list and progress in JSON files in an empty folder
SPHERE_PG=off WESTVIEWER_DATA=./data python server.py --port 8871 --no-checks

# One-time import of old list.json / progress.json files into PostgreSQL
python server.py --import-legacy ./old-data
```

> [!NOTE]
> A browser on the same machine (`http://127.0.0.1:<port>`) is treated as the owner for reading, but every change
> (POST) also needs the `X-West-Token` header, which a browser tab doesn't send. So a local tab can browse and watch,
> while saving progress or your list fails with 403. See [Access model](#access-model).

### Command-line options

| Option | Default | Meaning |
|---|---|---|
| `--port N` | `8870` (`WESTVIEWER_PORT`) | port to listen on |
| `--bind ADDR` | `127.0.0.1` (`WESTVIEWER_BIND`) | address to listen on (`0.0.0.0` in a container) |
| `--hostname NAME` | `west.spherein.space` (`WESTVIEWER_HOSTNAME`) | the public name the site is served under; assertions must be issued for it |
| `--no-checks` | off | don't probe the players every 3 hours (for test copies) |
| `--import-legacy DIR` | | import `list.json` and `progress.json` from `DIR` into PostgreSQL (idempotent), then exit |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `WESTVIEWER_DATA` | `%LOCALAPPDATA%\WestViewer` on Windows, else `WestViewer/` in the repo | data folder: `providers.json`, `local-token.txt`, `server.log`, and the JSON files when no database is used |
| `WESTVIEWER_LOCAL_TOKEN_FILE` | `<data>/local-token.txt` | the token for `X-West-Token`. Made once (64 hex characters, readable only by the current account) when missing. If this variable names a file without a usable token, local changes are refused instead |
| `SPHERE_AUTH_PUBLIC_KEY_FILE` | a per-user file in the Windows local app data folder | the gateway's Ed25519 public key. Without a key file nobody is signed in |
| `SPHERE_AUTH_DIR` | a sibling `auth-spherein-space` folder | folder holding the gateway's `sphere.config.json`; only its `allowedGithubIds` list is read (re-read on change, no restart) |
| `WESTVIEWER_WATCH_HOST` | `watch.spherein.space` | the host of watch parties, which the page may talk to |
| `DATABASE_POOL_URL` | | PostgreSQL URL used for queries (a PgBouncer pooler in transaction mode works) |
| `DATABASE_URL` | | direct PostgreSQL URL, used for migrations; either URL alone is enough |
| `SPHERE_PG_ENV` | | an env file to read `DATABASE_POOL_URL` / `DATABASE_URL` from when they are not in the environment |
| `SPHERE_PG` | | `off` = no database; use JSON files in the data folder |
| `SPHERE_PG_POOL` | `4` | largest number of pooled connections |
| `SPHERE_LOG_STDOUT` | | set it to keep the log on stdout (containers). Otherwise, with no console attached, output goes to `<data>/server.log`, moved to `server.log.1` past 2 MB |

### Storage

PostgreSQL holds key / JSON-document tables, one row per title, created by the server's migrations at start
(under an advisory lock, recorded in `schema_migrations`):

| Table | Key | Value |
|---|---|---|
| `list_items` | IMDb id | type, name, poster, year, when it was added |
| `watch` | IMDb id | type, name, pictures, a place per episode, watched marks, what was played last ([docs/progress.md](docs/progress.md)) |
| `progress` | IMDb id | the same in the form used before December 2026, written along so that version can be put back |

Each save reads and locks only its own row, so saves of different titles never wait on each other. If the database
can't be reached, `/healthz` answers 503 and requests that need it answer 503. If the JSON files were already
imported (renamed `*.before-postgres.json`) and no database is configured, the server refuses to start empty.

## API

All answers are JSON unless noted. "Session" means a valid gateway assertion, or a request made on the machine itself
(see [Access model](#access-model)). Without a session, HTML requests get a 401 page that links to the gateway's
`/.sphere/login`, and others get `401 {"error": "Sign in first"}`.

<details>
<summary><b>Routes</b></summary>

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/healthz` | none | `{"ok": true}`, or 503 `{"ok": false, "error": "database unavailable"}` |
| GET | `/manifest.json`, `/icon.svg`, `/tv.js` | none | static files |
| GET | `/tv.apk` | none (at the app) | the Fire TV app (`firetv/WestTV.apk`) |
| GET | `/`, `/search`, `/browse`, `/calendar`, `/library`, `/sports`, `/sports/watch/<id>`, `/movie/<tt>`, `/series/<tt>`, `/watch/movie/<tt>`, `/watch/series/<tt>/<s>/<e>` | session | the app page (`web/index.html`) |
| GET | `/api/me` | session | `{local, guest}`; also logs each Fire TV app build the first time it connects |
| GET | `/api/catalog?type=&list=&genre=&skip=` | session | `type` = `movie` or `series`; `list` = `popular`, `top`, `new`; `genre` from `/api/genres` (a year for `new`); `skip` up to 2000 |
| GET | `/api/genres` | session | the genre lists for movies and series |
| GET | `/api/search?q=` | session | movies and series (2 to 100 characters) |
| GET | `/api/about?q=` | session | titles whose story fits the words (two or more) |
| GET | `/api/like?type=&id=` | session | up to 24 titles like this one |
| GET | `/api/meta?type=&id=[&refresh=1]` | session | one title with episodes, plus your `state` (blank for guests) |
| GET | `/api/airing` | session | episodes that aired today and yesterday |
| GET | `/api/sports[?scores=0]` | session | live and upcoming events with feeds and scores |
| GET | `/api/providers` | session | the player list with each one's last check |
| GET | `/api/continue` | owner | Continue watching (guests get an empty list) |
| GET | `/api/calendar` | owner | upcoming and recent episodes (guests get an empty list) |
| GET | `/api/library` | owner | `{list, history}` (guests get empty lists) |
| GET | `/api/tvstat?ev=&q=&played=&stalled=&stalls=&low=&size=&drop=&act=` | session | the Fire TV app's playback numbers, written to the log |
| POST | `/api/list` | owner | `{type, id, on}`: add to or remove from My list |
| POST | `/api/hide` | owner | `{type, id}`: hide a title from Continue watching |
| POST | `/api/progress` | owner | `{type, id, s, e, t, d, ended, age, sid, n}`: where playback is, or `{…, open: true}`: a player was opened; `age` is how many ms ago (guests: accepted and dropped) |
| POST | `/api/seen` | owner | `{type, id, s, e, on, upto, age}`: mark an episode or movie watched or not; `upto` also marks earlier aired episodes |

</details>

POST bodies are JSON, at most 4096 bytes; `id` must be an IMDb id (`tt` and digits). A POST whose `Origin` is not
this site's host is refused with 403.

## Access model

| Who | How they are recognised | What they can do |
|---|---|---|
| **Owner** | a v2 `X-Sphere-Auth` assertion for this site's hostname, signed by the gateway, whose account id is in `allowedGithubIds` | everything |
| **Guest** (guest link or named member at the gateway) | the same assertion with `"guest"` in `amr` | browse and watch. Continue watching, Calendar and My list answer empty, title `state` is blank, list / seen / hide POSTs are refused with 403, and progress POSTs are accepted and dropped. The page hides those parts |
| **This machine** | loopback peer, `Host: 127.0.0.1:<port>` or `localhost:<port>`, and none of the headers a tunnel or the gateway add (`Cf-Connecting-IP`, `Cf-Ray`, `Cf-Visitor`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Sphere-Auth`) | read everything; changes need `X-West-Token: <token>`. In a container, a `kubectl port-forward` arrives on the pod's loopback and counts the same way |
| Anyone else | | `/healthz` and the static files only |

A browser page on another site can't borrow the local route: a foreign `Origin`, or `Sec-Fetch-Site` other than
`same-origin` / `none`, makes the request not local.

## Security notes

- **Assertions** are checked with the vendored verifier [`sphere_auth.py`](sphere_auth.py): Ed25519 signature, the
  `host` pinned to `--hostname` (never the request's `Host`), and a short lifetime (the gateway issues each one for
  60 seconds; the verifier accepts at most 120). An assertion without `amr` is refused.
- **Hosts**: only the public hostname and `127.0.0.1:<port>` / `localhost:<port>` are answered; any other `Host` gets
  403 and the connection is closed.
- **Request framing**: a GET or HEAD with a body, any chunked request, two `Content-Length` headers, or a length that
  is not plain digits is refused with 400 and the connection closed.
- **Connections**: at most 128 are served at once; past that a new one gets a bare 503 and is closed.
- **Content Security Policy**: the app page's inline script is allowed by its SHA-256 hash, worked out from
  `index.html` whenever the file changes. Frames are allowed from any `https` origin (the players and YouTube). Other
  answers get a strict default CSP, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer` and
  `X-Robots-Tag: noindex, nofollow`.
- **Nothing is relayed** through the server: no video, no images. Source requests follow redirects only to `https` on
  the same host and read at most 8 MB per answer.
- **The Fire TV app** doesn't allow Android backups of its data (the sign-in cookie), and opens only this site, the
  gateway's sign-in and GitHub.

## Fire TV app

`firetv/` holds a small Android TV / Fire TV app (package `space.spherein.west.tv`, version 1.3.1, Android 5.1 and
newer): the site in a full-screen WebView, plus remote control of the embed players. The built `firetv/WestTV.apk` is
in the repo and the server offers it at `/tv.apk`.

### What it adds

- The whole screen, no browser bars or pointer, landscape, listed in the TV launcher.
- `SphereTV/1.0` in the user agent, so `tv.js` turns on the TV layout, and `WestTV/2` when player control works on
  that device. The server log notes each app build as it connects (`[tv] app connected: ...`).
- **Player control.** The embed players are other sites, start muted and ignore a remote. The app injects a script
  into every frame (androidx.webkit `addDocumentStartJavaScript`, jar in `firetv/libs/`). That script unmutes the
  video, takes `{westtvCmd}` messages (play, pause, seek) and reports `{westtv: "status"}` each second. The page
  (`tvControls` in `index.html`) draws a bar with the title, progress and time, and takes the remote's keys from the
  app (`prompt("westtvkeys:1")`, then `westTV.key()`). Only the site's own top page can talk to the app this way.
- Progress and resume work for every server this way, not only the ones that post events.
- Since 1.3, play and pause go through the player's own API where it has one (JW Player, the sports feeds): calling
  `play()` on its bare video element left it polling the playlist without fetching a segment. Games now start by
  themselves. 1.3 also reports the picture size, seconds buffered and dropped frames.

### Remote keys in the player

| Key | Action |
|---|---|
| OK | pause and play (or click the player when nothing is playing yet) |
| Left / Right | skip 10 seconds (30 seconds when held) |
| Rewind / Fast forward | skip 30 seconds |
| Menu | open Servers or Feeds |
| Back | leave the player |
| Volume | goes to the Fire TV |

Streams can't be handed to Android's own player instead: VidLink serves DASH, and the sports playlists refuse
requests that don't come from the browser that loaded them (tested 2026-12-07).

### Building

[`firetv/build.sh`](firetv/build.sh) builds the APK with the Android SDK tools alone, no Gradle (`aapt2`, `javac`
targeting Java 8 bytecode, `d8` with min API 22, `zipalign`). Run it from Git Bash on Windows:

```sh
sh firetv/build.sh
```

| Needs | Where the script looks |
|---|---|
| Android SDK with build-tools `34.0.0` and platform `android-34` | `ANDROID_SDK_ROOT`, else `%LOCALAPPDATA%\Android\Sdk` |
| A JDK | `JAVA_HOME` |

The site's address is fixed in [`MainActivity.java`](firetv/src/space/spherein/west/tv/MainActivity.java) (`HOME`
and `allowed()`); a fork serving another hostname changes both. Raise `versionCode` in
[`AndroidManifest.xml`](firetv/AndroidManifest.xml) for each release.

### Installing

[`firetv/install.cmd`](firetv/install.cmd) installs `WestTV.apk` over Wi-Fi with ADB, then turns ADB debugging off
again (anyone on the network could otherwise try to connect to the TV):

```bat
firetv\install.cmd <fire-tv-ip>        rem install, then ADB debugging off
firetv\install.cmd <fire-tv-ip> keep   rem install, leave ADB debugging on
```

On the Fire TV first: Settings > My Fire TV > Developer options > ADB debugging = On (no Developer options? Settings >
My Fire TV > About, press OK on the device name 7 times). The IP address is under Settings > My Fire TV > About >
Network. When the TV asks "Allow USB debugging?", choose "Always allow from this computer".

With ADB debugging on, the app's WebView can be inspected:
`adb forward tcp:9556 localabstract:webview_devtools_remote_<pid>` (the pid is in `/proc/net/unix` on the device),
then open `chrome://inspect`.

## Development

```sh
pip install --require-hashes -r requirements.txt
SPHERE_PG=off WESTVIEWER_DATA=./data python server.py --port 8871 --no-checks
```

- There is no build step for the site: edit `web/index.html` and reload. Files are served with a strong ETag and
  re-read when they change on disk; the CSP hash follows automatically.
- Tests: `python -m unittest discover -s tests` (no network or database; with `SPHERE_TEST_DATABASE_URL` naming a
  throwaway PostgreSQL also the two progress tables) and `node --test tests/page.test.mjs` (the page in a headless
  browser at phone and TV size, with a fake player; needs Node 22 and Playwright's headless shell or `CHROME=<path>`).
- A copy on a spare port with `SPHERE_PG=off`, an empty data folder and `--no-checks` is the safe way to try changes.
- `sphere_auth.py`, `sphere_kit.py` and `web/tv.js` are generated from a shared upstream copy (see the header line in
  each). Don't edit them here.
- If the whole process freezes for 10 seconds or more, every thread's stack is written to the log.

## Deployment

### Container

The [`Dockerfile`](Dockerfile) builds a small image from a digest-pinned `python:3.13-slim-trixie` base:

- installs `requirements.txt` with `--require-hashes --only-binary=:all:` (wheels only),
- copies only `server.py`, `sphere_auth.py`, `sphere_errors.py`, `sphere_kit.py`, `sphere_pg.py`, `sphere_search.py`, `watch_state.py`, `discover.py`, the two `.bin` files, `web/` and the built
  `firetv/WestTV.apk` (no local data),
- sets `SPHERE_LOG_STDOUT=1`, `WESTVIEWER_BIND=0.0.0.0`, `WESTVIEWER_DATA=/data`,
- runs as user `10001:10001` on port `8870`.

```sh
docker build -t west .
docker run --rm -p 8870:8870 \
  -e DATABASE_URL=postgresql://west:secret@db:5432/west \
  -e WESTVIEWER_HOSTNAME=west.example.com \
  -e SPHERE_AUTH_PUBLIC_KEY_FILE=/keys/gateway.pub \
  -e SPHERE_AUTH_DIR=/config \
  -v ./keys:/keys:ro -v ./config:/config:ro -v west-data:/data \
  west
```

A `sphere.config.json` that holds only `{"allowedGithubIds": [...]}` is enough for `SPHERE_AUTH_DIR`. Put a
`providers.json` in `/data` to change the player list.

### Kubernetes

The site runs as a Deployment with two replicas (all shared state is in PostgreSQL), behind the gateway, with rolling
updates. Points that matter:

| Concern | Setting |
|---|---|
| Health | `GET /healthz` (includes the database). There is no separate liveness route |
| Probe `Host` header | the server answers only its hostname or `127.0.0.1:<port>` / `localhost:<port>`, so HTTP probes must send one of them (for example `Host: 127.0.0.1:8870`) |
| Secrets | `DATABASE_URL`, the local token (`WESTVIEWER_LOCAL_TOKEN_FILE`) and the gateway's public key, mounted read-only |
| Logs | stdout; `[tv] play` lines from the Fire TV app appear there too |

### Windows

[`scripts/install.ps1`](scripts/install.ps1) registers a scheduled task that runs `server.py` with `pythonw` on
`127.0.0.1:8870`, at logon and every minute when it is not running, restarted a minute after a crash. It is a fallback
for the container deployment. Restart it through the task, not by killing the process and starting the task at once
(the task's "ignore new" rule can drop that start).

## Project layout

```
.
├── server.py          the whole server: routes, Cinemeta, TVmaze, sports, players, list and progress, access checks
├── discover.py        finding by story and "More like this", from catalogue.bin (made by scripts/)
├── sphere_search.py   words and vectors (same file in the manga and anime repos), with search_model.bin
├── watch_state.py     the rules for places, watched marks and watching again (docs/progress.md)
├── sphere_pg.py       PostgreSQL key/JSON store with migrations, pooling, health and the JSON fallback
├── sphere_auth.py     verifier for the gateway's X-Sphere-Auth assertion (generated, do not edit)
├── sphere_kit.py      shared helpers: atomic JSON writes, /healthz body (generated, do not edit)
├── web/
│   ├── index.html     the single-page app (HTML, CSS and script in one file)
│   ├── party.js       the owner's side of a watch party (same file in anime)
│   ├── tv.js          shared TV / remote-control support (generated, do not edit)
│   ├── manifest.json  web app manifest
│   └── icon.svg       site icon
├── firetv/
│   ├── src/.../MainActivity.java   the WebView app and the frame script
│   ├── AndroidManifest.xml         package, version, TV launcher entry
│   ├── res/                        icon, banner, app name and theme
│   ├── libs/                       androidx.webkit jar
│   ├── build.sh                    build without Gradle
│   ├── install.cmd                 install over ADB on a Fire TV
│   └── WestTV.apk                  the built app, served at /tv.apk
├── docs/progress.md   those rules in words
├── tests/             tests; progress-vectors.json holds the rules as examples
├── scripts/
│   └── install.ps1    Windows scheduled task (fallback copy)
├── requirements.txt   hash-pinned dependencies
└── Dockerfile         container image
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| A player shows nothing or an error | the player broke or moved domains; switch servers, or update `providers.json` |
| "Buffering" on a live game | the device can't keep up with the HD feed; pick SD. The video never passes through this server, so measure on the device |
| `/healthz` is 503 | PostgreSQL is down or the URL is wrong; the server retries on its own |
| "A change made on this PC needs the X-West-Token header" (403) | a local POST, including one from a browser tab on `127.0.0.1`, without the token |
| "Guests can browse and watch; lists and progress are the owner's." (403) | a guest tried to change the list or watched state |
| Every request is 403 `forbidden` | the `Host` header is not the configured hostname or `127.0.0.1:<port>` / `localhost:<port>` |
| Every request is 401 through the gateway | `--hostname` doesn't match the public name, the public key file is missing, or the account is not in `allowedGithubIds` |
| The Fire TV remote doesn't control the player | the user agent lacks `WestTV/2` (script injection is not supported by that device's WebView); check the `[tv] app connected` log line |

## Credits

- Cinemeta, [Stremio](https://www.stremio.com)'s public metadata service (`v3-cinemeta.strem.io`), for catalogs,
  search, details and episodes; posters from its metahub image host.
- [TVmaze](https://www.tvmaze.com/api) for the daily US TV and streaming schedule.
- [ESPN](https://www.espn.com)'s public scoreboard for live scores.
- [ppv.st](https://ppv.st) for the live sports and 24/7 stream list.
- Trailers from YouTube. TMDB ids come from Cinemeta's records; the TMDB API itself is not called.
- Playback by third-party embed players (VidLink, VidSrc, 2Embed, VidFast, Videasy and others).

This project hosts and relays no video; every stream loads in the viewer's browser from a third-party site. It is not
affiliated with any of the services above.

Issues and pull requests are welcome.
