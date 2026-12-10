<img src="web/icon.svg" width="64" height="64" alt="">

# west.spherein.space

A movie and TV show aggregator for a phone or TV browser, the western sibling of
[anime](https://anime.spherein.space) and [manga](https://manga.spherein.space). Works the same way:
one small Python server (cryptography for the sign-in check, psycopg for PostgreSQL), the shared warm look, behind the
sphere-auth gateway.

```
browser ─► (Cloudflare ─► cloudflared ─► sphere-auth gateway) ─► WestViewer :8870 (k3s, 2 pods)
                                                              ├ Cinemeta (Stremio's public metadata: catalogs, search, episodes)
                                                              ├ TVmaze public schedule (what aired today)
                                                              ├ ppv.st stream list (live sports, 24/7 channels) + ESPN scoreboard (scores)
                                                              └ PostgreSQL, database west (your list and history, shared by every device)
browser ─► embed players (VidLink, VidSrc, 2Embed, VidFast, …) in an iframe, by IMDb or TMDB id
```

## What it does

- **Home**: a rotating hero of popular films, **Continue watching** (resume a film or episode, or the
  next unwatched aired episode, with an "N new" badge for episodes from the last week), **New on TV**
  (episodes of well-known shows that aired today and yesterday on US TV and streaming, from TVmaze),
  then popular, new and top rated movies and series.
- **Browse**: movies or series; popular, top rated or new (by year); filtered by genre; endless scroll.
- **Search**: movies and series by title (cast names on a title page search too).
- **/movie/&lt;imdb id&gt;**, **/series/&lt;imdb id&gt;?s=N**: backdrop, logo, details, cast, trailer
  (YouTube), My list, Mark watched; for a series every season and episode with air dates, a watched tick
  per episode (marking one can mark every earlier one too), and the main button set to Resume / Watch
  the next episode / All caught up. More like this from the same genre.
- **Player** (`/watch/movie/<id>`, `/watch/series/<id>/<season>/<episode>?t=seconds&p=<server>`):
  the chosen embed player full screen, a **server switcher** (green/red dot = whether it answered from
  this PC lately), Mark watched, Next episode. Players that report their position (VidLink, VidFast,
  Videasy: `postMessage` events) keep your place and count past 90% (or the end) as watched, and offer
  the next episode with a 10-second countdown. The last server you picked is remembered on that device.
- **Sports** (`/sports`, `/sports/watch/<event id>?f=<feed>`): live games and 24/7 channels from
  ppv.st's public list (`api.ppv.st/api/streams`, cached 60 s): what's on now, then upcoming games by day,
  filtered by sport, refreshed every 30 s. Live scores come from ESPN's public scoreboard
  (`site.api.espn.com`, cached 25 s), matched by the two team names and start time for NFL, NBA, NHL,
  MLB, college football and basketball, MLS and the big European leagues. The player embeds ppv.st's
  feed (with its alternative feeds in the Feeds menu), and the score in the top bar updates every 30 s.
  Home shows a "Live sports" row when something is on. The ppv.st player opens an ad tab on the first
  click or two before it plays. Tested 2026-12-07: NFL Network played at 1080p inside the page.
  **Feed quality.** The video goes from ppv.st's CDN straight to the viewer, never through this server or
  the tunnel. Each "HD" feed is one quality only (1080p60, about 10 Mbit/s, 6 MB every 5 s, with just 20 s
  of playlist), so a device that falls behind cannot step down: it stalls and skips ahead. Its "SD" twin is
  540p60 at about 1.5 Mbit/s. The feed quality last picked is kept per device (`sportsQ`), and a device
  with 1 GB of memory or less starts on SD. Measured on a Fire TV Stick (AFTSSS, 1 GB): an HD segment took
  5 to 6.5 s to fetch and unpack, the buffer sat at 0 to 3 s and playback stalled and skipped; SD held 9 to
  18 s with no stall. In the TV app a watchdog reads the player's clock: an HD feed that stood still for 10 s
  within two minutes (or stalled three times in five) is swapped for its SD twin, a player frozen for 20 s
  is loaded again, and the server log gets a line a minute (`[tv] play ev=… q=hd|sd played=… stalled=… low=…`).
- **Calendar**: episodes of the series on your list or in your history, two weeks back to six ahead.
- **My list** (`/library?s=list|history`).
- **TV mode**: the shared `web/tv.js` (a copy of AnimeViewer's master). A cross-origin player can't be
  driven by tv.js once it has focus; the TV browser's own Back still leaves it.
- **Fire TV app** (`firetv/`, built with `sh firetv/build.sh`, served at `/tv.apk`): the site in a
  full-screen WebView, with remote controls for the players. The embed players are other sites, start
  muted and ignore a remote, so the app injects a script into every frame (androidx.webkit
  `addDocumentStartJavaScript`, jar in `firetv/libs/`). That script unmutes the video, takes
  `{westtvCmd}` messages (play, pause, seek) and reports `{westtv:"status"}` each second. The page
  (`tvControls` in `index.html`) draws a bar with the title, progress and time, and takes the remote's
  keys from the app (`prompt("westtvkeys:1")`, then `westTV.key()`). The keys: OK pauses and plays (or
  clicks the player when nothing is playing yet), ◀ ▶ skip 10 s (30 s when held), ⏪ ⏩ skip 30 s,
  Menu opens Servers/Feeds, and Back exits. Volume goes to the Fire TV. Progress and resume work for every
  server this way, not just the ones that post events. The app adds `WestTV/2` to its user agent only
  when injection works; the server log notes each app build as it connects (`[tv] app connected: …`).
  Since 1.3 play and pause go through the player's own API where it has one (JW Player, the sports feeds):
  `play()` on its bare video element left it polling the playlist and never fetching a segment, so a game
  started with OK never played. Games now start by themselves. 1.3 also reports the picture size, seconds
  buffered and dropped frames, and with ADB debugging on, the WebView can be inspected
  (`adb forward tcp:9556 localabstract:webview_devtools_remote_<pid>`, pid from `/proc/net/unix`).
  Streams can't be played by Android's own player instead. VidLink serves DASH, and the sports
  playlists refuse requests that don't come from the browser that loaded them (tested 2026-12-07).

## Players

The embed players live in `DEFAULT_PROVIDERS` in `server.py`. They change domains and break often, so
`%LOCALAPPDATA%\WestViewer\providers.json` replaces the list without touching code (re-read on change):

```json
{ "providers": [
  { "id": "vidlink", "name": "VidLink", "needs": "tmdb", "events": true,
    "movie": "https://vidlink.pro/movie/{tmdb}?primaryColor={color}&startAt={t}",
    "tv": "https://vidlink.pro/tv/{tmdb}/{s}/{e}?primaryColor={color}&startAt={t}" },
  { "id": "old", "name": "Old one", "movie": "https://…", "tv": "https://…", "off": true }
] }
```

Placeholders: `{imdb}` `{tmdb}` `{s}` `{e}` `{t}` (seconds to start at; `startAt=0`/`progress=0` is
dropped) `{color}`; an unknown placeholder becomes empty, the same rule in the page and in the server's check.
Both templates must be https. Every 3 hours the server loads each player for a
well-known film and logs `[players] id:ok …`; that only orders the list and colours the dot (the
viewer's own network loads the player, and some names don't resolve on this PC but do elsewhere).

Tested from this PC on 2026-12-07: **VidLink** plays and reports progress; **VidSrc** (vidsrc.to →
vidsrc.sh) plays; 2Embed loads slowly; VidFast, VidSrc.cc and MultiEmbed refused the connection here and
Videasy's name didn't resolve here (they may work on another network); VidSrc.su found no servers.

**Pop-ups:** the embed players carry ads, and they get no Referer. Sandboxing them (no pop-ups, no taking the
page somewhere else) is **off by default**, because most players detect the sandbox and refuse to play. Turn it
on per browser with "Block pop-ups and redirects" in the server or feed menu; with it on, one player (or one feed
site) can be let out on its own ("Let ... play without it", kept in that browser). In `providers.json`,
`"sandbox": true` keeps a player that is known to play sandboxed in the sandbox always (even with the switch
off), and `"sandbox": false` keeps one out of it always; either way its menu then shows no switch.
`"referrer": "origin"` (or `strict-origin`, `strict-origin-when-cross-origin`) sends a Referer to a player that
insists on it. With the sandbox off, an unsandboxed player can open pop-ups and, after a click, send the whole
tab elsewhere, so a content blocker in the browser (uBlock Origin, or a DNS blocker) is the practical defence.
The Fire TV app only ever shows west, the spherein.space sign-in and GitHub.

A player's "ended" message only marks an episode watched (and starts the next one) within 3 minutes of
the end or past 90%; an ad or a broken stream saying "ended" earlier is ignored.

## Running

| | |
| --- | --- |
| Public | https://west.spherein.space behind the sphere-auth gateway (`enforce`); the site also checks the gateway's v2 `X-Sphere-Auth` assertion itself, pinned to its own hostname, and only the owner's GitHub ids pass (sphere-auth's `allowedGithubIds`; NewsMap's `ADMIN_GITHUB_IDS` only when that config can't be read). Guest links and People are refused (the site has no guest mode) |
| Service | the k3s cluster since 2026-12-09: Deployment `sphere/west`, 2 replicas, built and applied by `scripts/apply-west.sh` in `sphere-server/k8s` (manifest `apps/west/west.yaml`). The Windows task **SphereWest** (`scripts/install.ps1`) is the disabled rollback copy (`cutover-west.ps1 -Rollback`) |
| Tunnel | the shared script in auth-spherein-space: `npm run tunnel-add -- west.spherein.space` (or `node scripts/tunnel-add.mjs remove west.spherein.space`) |
| Status | the site's own entry in `sphere.config.json` (`health`, status group `media`); Nova checks `/healthz` through the gateway |

Logs: `sk -n sphere logs -l app=west --tail 200` (the TV's `[tv] play` lines too). Deploy a change: commit, then
`bash scripts/apply-west.sh` inside the sphere distro (rolling, no gap). On Windows (rollback copy), restart with
`~/.claude/sphere-restart.ps1 -Task SphereWest -Port 8870`, never by killing it and running the task at once.

Python 3.10+ with `pip install -r requirements.txt` (every package pinned by hash; the image installs it with
`--require-hashes`):

```
python server.py                            # http://127.0.0.1:8870, for https://west.spherein.space
python server.py --port 8871 --no-checks    # a test copy (with SPHERE_PG=off and WESTVIEWER_DATA=<empty folder>
                                            #   it keeps its list in JSON files there instead of PostgreSQL)
python server.py --import-legacy <dir>      # one-time import of list.json / progress.json into PostgreSQL
```

- Requests from loopback with `Host: 127.0.0.1:<port>` (or `localhost:<port>`), none of the headers Cloudflare or
  the gateway add (`Cf-*`, `X-Forwarded-*`, `X-Sphere-Auth`) and no sign of coming from another site's page
  (`Origin`, `Sec-Fetch-Site`) count as the owner on this PC. Changes made that way (POST) also need
  `X-West-Token` with the token from `local-token.txt` in the data folder (owner-only; in the pod the secret
  `west-local-token`, reached through `sk -n sphere port-forward svc/west 8870`). A GET/HEAD with a body, any
  chunked request, or a `Content-Length` that is not plain digits is refused with 400 and the connection closed.
- Data: list and progress in PostgreSQL (`list_items`, `progress`, one row per title; each save reads and locks
  only its own row). `%LOCALAPPDATA%\WestViewer\` (or `WESTVIEWER_DATA`) keeps `providers.json`, `local-token.txt`
  and, on Windows, `server.log` (rotated past 2 MB); the old `*.before-postgres.json` files are kept there.
- A save made while Cinemeta is down still goes through, with the title name and pictures stored before (or the
  bare id until the next save). Calendar and Continue watching wait at most 15 s and 10 s for title lookups (the
  late ones come from the copy kept from before), on their own thread pool, so search and sports never queue
  behind them; scores wait at most 6 s.
- At most 128 connections are served at once; past that a new one gets a bare 503.
- The Fire TV app's signing key (`firetv-sign.keystore`) and its password (`firetv-sign.pass`) are in that folder
  too, never in the repository; `firetv/build.sh` signs with them and restricts both to the current account on
  every build. The app does not allow Android backups of its data (sign-in cookie).
- The app page's CSP allows its inline script by hash (worked out from `index.html` on every change) and frames
  from any https origin (the players and YouTube). Nothing is relayed through the server: posters and backdrops
  load from metahub / TVmaze directly.
