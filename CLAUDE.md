# west-spherein-space

west.spherein.space: movies, TV and live sports for a phone or TV browser, plus a Fire TV app (`firetv/`). One
Python file (`server.py`, standard library HTTP server) and one page (`web/index.html`). Port 8870. Served from
k3s (Deployment, 2 replicas) behind the spherein.space gateway; the list, watched state and progress are in
PostgreSQL. This repo is PUBLIC. Machine-specific facts (paths, secrets, tasks) are in the owner's private notes
(SPHERE.md), never here.

## Checks

- Server tests: `"$LOCALAPPDATA/Programs/Python/Python313/python.exe" -m unittest discover -s tests` (Python is not on
  PATH). `SPHERE_TEST_DATABASE_URL=<throwaway db>` adds the test of the two progress tables, which it empties.
- Page tests in a headless browser with a fake player (phone and TV): `node --test tests/page.test.mjs`. Run them after
  any change to the player, the outbox or the title page.
- The pre-push hook (`.githooks/pre-push`) byte-compiles every tracked `.py` file and runs the server tests:
  `sh .githooks/pre-push`. Enable once per clone: `git config privacy-guard.localhooks .githooks`.
  `SPHERE_CHECKS=off git push` skips it.
- Trying a change: a copy on a spare port with no database, an empty data folder and no start-up checks:
  `SPHERE_PG=off WESTVIEWER_DATA=./data "$LOCALAPPDATA/Programs/Python/Python313/python.exe" server.py --port 8871 --no-checks`.
  Never start anything on 8870 and never point a test copy at the live database.

## Deploy and roll back (pointers only)

- Deploy: `scripts/apply-west.sh` in the k8s kit (`sphere-server/k8s`), run inside the cluster's WSL distro.
- Roll back to the Windows copy: `scripts/cutover-west.ps1 -Rollback` in the same kit (`scripts/install.ps1` here
  registers the Windows fallback task).
- `/healthz` includes the database, the blank-page check and `build`.
- Unhandled errors and 500s are recorded in the table `sphere_errors` (`ERRORS` in `server.py`; a new `/api` path goes
  in `ERROR_ROUTES`). Test: `SPHERE_TEST_DATABASE_URL=<throwaway db> python scripts/test_errors.py`.

## Never

- Never edit `sphere_auth.py`, `sphere_errors.py`, `sphere_kit.py` or `web/tv.js`: they are generated from the gateway repo's
  `clients/` and checked for drift. Change them there and sync.
- `sphere_pg.py` is the same file in manga, west and anime: change one, copy it to the other two. Use
  `KV.change_one` for a one-key save; `KV.change` locks the whole table.
- `sphere_search.py` and `search_model.bin` are the same files in manga, anime and west: change one, copy it to the other
  two. Search by story uses only TVmaze, Wikipedia and Wikidata: TMDB's terms forbid derived data and machine learning,
  IMDb's any online film database. Keep the attribution line on the search page. After changing `discover.py`,
  `build_catalogue.py` or the word model, make `catalogue.bin` again and read the `--check` figures.
- `web/party.js` (watch party) is the same file in anime: change one, copy it to the other, and run `tests/browser/party.py` there. The rest of
  the party is in anime's repo.
- `requirements.txt` is hash-pinned (the image installs with `--require-hashes`); take new hashes from PyPI (see
  its header) instead of loosening a pin.
- Loopback POSTs need the `X-West-Token` local token; a browser tab on this PC can read but not change. Keep
  refusing "this PC" when `Origin` is foreign or `Sec-Fetch-Site` is not same-origin/none.
- Guests (amr `guest`) browse and watch only: Continue watching, Calendar and My list answer empty, `state` is blank,
  list/seen/hide POSTs are 403, progress POSTs are accepted and dropped. Check `amr` on every new route.
- Blank-page check: inline scripts are allowed by CSP hash, computed the way browsers do (CRLF turned into LF).
  Never hash raw bytes; images built from a Windows tree carry CRLF. Keep `'report-sample'` and
  `report-uri /csp-report`.
- `/tv.apk` stays behind sign-in. No signing keys, keystores or passwords in the repo (history was rewritten once to
  remove one).
- Progress: the rules are `docs/progress.md`, the examples `tests/progress-vectors.json` (shared with anime and manga),
  the code `watch_state.py`. Change an example first. Write progress only through `WatchStore.change`: it also writes the
  old table `progress`, which is the way back to the version before.
- The server picked for a title is `server` in its `watch` document, written only by `set_server`; it is West's own, so it
  stays out of `watch_state.py`. localStorage `provider` is the device's server for other titles, never set by a pick.
- No second login: identity comes only from the gateway's v2 assertion (`expectHost` pinned).
- No personal data, machine paths, secret file locations or tokens anywhere in the repo (a privacy guard checks every
  commit, and this repo is public).

## Bugs and regressions
- Before fixing a bug, write a test that fails because of it, then fix it and watch the test pass. Keep the test.
- For a production incident, reproduce it locally from the live state (a copy of the data, never the live store) before changing code, and call it fixed only when that same reproduction is clean.
