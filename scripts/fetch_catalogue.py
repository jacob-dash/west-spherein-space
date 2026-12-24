"""Fetches the texts that search by meaning is built from (scripts/build_catalogue.py), into a folder outside the repo:

    python scripts/fetch_catalogue.py <folder>

Series: TVmaze's show index (CC BY-SA 4.0, https://www.tvmaze.com/api). Films: Wikidata (CC0) for which films there are,
their IMDb ids and genres, and Wikipedia (CC BY-SA 4.0) for what they are about. No key or account. One request at a
time with a rest between them, a pause when a source asks for one, and every answer kept: run again, it goes on where
it was, and only asks for what is missing. The first run takes about an hour. No text goes into the repo or the site,
only what build_catalogue.py works out of it."""
import csv
import gzip
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urlencode

UA = "WestCatalogue/1.0 (non-commercial catalogue build; serial requests)"
FILM_TYPES = "wd:Q11424 wd:Q202866 wd:Q29168811 wd:Q93204 wd:Q506240 wd:Q20650540"   # film, animated, documentary, TV, anime
ABOUT = re.compile(r"plot|synopsis|premise|summary|story|content|overview|subject", re.I)
IMDB = re.compile(r"tt\d{1,10}")


def get(url, accept="application/json", rest=0.1):
    wait = 5
    while True:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=120) as r:
                body = r.read()
                body = gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body
            if b'"maxlag"' not in body[:300]:
                time.sleep(rest)
                return body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            print(f"HTTP {e.code}: again in {wait} s", flush=True)
            wait = max(wait, int(e.headers.get("Retry-After") or 0) if (e.headers.get("Retry-After") or "").isdigit() else 0)
        except OSError as e:
            print(f"{type(e).__name__}: again in {wait} s", flush=True)
        if wait > 1000:
            raise SystemExit(f"giving up on {url[:120]}")
        time.sleep(wait)
        wait *= 2


def series(folder):
    out, page = folder / "series.jsonl", 0
    if out.exists():
        return
    with open(folder / "series.part", "w", encoding="utf-8") as f:
        while (body := get(f"https://api.tvmaze.com/shows?page={page}", rest=0.6)) is not None:
            for s in json.loads(body):
                imdb = (s.get("externals") or {}).get("imdb") or ""
                if IMDB.fullmatch(imdb) and s.get("summary"):
                    f.write(json.dumps({k: s.get(k) for k in ("name", "type", "language", "genres", "premiered", "weight", "summary")}
                                       | {"id": imdb}, ensure_ascii=False) + "\n")
            page += 1
            if page % 50 == 0:
                print(f"series: page {page}", flush=True)
    (folder / "series.part").replace(out)


def sparql(query):
    body = get("https://query.wikidata.org/sparql?" + urlencode({"query": query}), "text/csv", rest=2)
    return list(csv.DictReader(io.StringIO(body.decode("utf-8"))))


def films(folder):
    """Films that many languages have an article on (fewer for the last years, whose articles are still coming)."""
    out = folder / "films.json"
    if out.exists():
        return json.loads(out.read_text("utf-8"))
    found, now = {}, time.gmtime().tm_year
    # A year at a time, by the service's index of dates: wider questions run out of time there.
    for year in [1900, *range(1920, now + 1)]:
        langs, end = 15 if year < now - 8 else 12 if year < now - 2 else 6, 1920 if year == 1900 else year + 1
        for r in sparql(f"""SELECT DISTINCT ?f ?imdb ?n ?a WHERE {{
              ?f wdt:P577 ?d. hint:Prior hint:rangeSafe true.
              FILTER(?d >= "{year}-01-01T00:00:00Z"^^xsd:dateTime && ?d < "{end}-01-01T00:00:00Z"^^xsd:dateTime)
              ?f wikibase:sitelinks ?n. FILTER(?n >= {langs}) ?f wdt:P345 ?imdb. VALUES ?t {{ {FILM_TYPES} }} ?f wdt:P31 ?t.
              ?a schema:about ?f; schema:isPartOf <https://en.wikipedia.org/>. }}"""):
            if IMDB.fullmatch(r["imdb"]):   # years come in order, so a film keeps its first one
                found.setdefault(r["imdb"], {"id": r["imdb"], "page": unquote(r["a"].rsplit("/", 1)[1]).replace("_", " "), "langs": int(r["n"]),
                                             "year": year, "genres": [], "item": r["f"].rsplit("/", 1)[1]})
        if year % 10 == 0:
            print(f"films to {year}: {len(found)}", flush=True)
    items = {f["item"]: f for f in found.values()}   # genres apart: with them the queries above run out of time too
    keys = sorted(items)
    for n in range(0, len(keys), 300):
        for r in sparql(f"""SELECT ?f ?g WHERE {{ VALUES ?f {{ {' '.join('wd:' + k for k in keys[n:n + 300])} }}
              ?f wdt:P136/rdfs:label ?g. FILTER(LANG(?g) = "en") }}"""):
            items[r["f"].rsplit("/", 1)[1]]["genres"].append(r["g"])
    out.write_text(json.dumps(list(found.values()), ensure_ascii=False), "utf-8")
    return list(found.values())


def plain(text):
    """Wikitext as plain text: good enough for words."""
    text = re.sub(r"<!--.*?-->|<ref[^>/]*/>|<ref.*?</ref>|<(?:gallery|math|timeline).*?</(?:gallery|math|timeline)>", " ", text, flags=re.S | re.I)
    for _ in range(8):   # innermost first
        text, n = re.subn(r"\{\{[^{}]*\}\}|\{\|[^{}]*?\|\}", " ", text)
        if not n:
            break
    text = re.sub(r"\[\[(?:File|Image|Category):[^\[\]]*(?:\[\[[^\[\]]*\]\][^\[\]]*)*\]\]", " ", text, flags=re.I)
    text = re.sub(r"\[\[(?:[^\[\]|]*\|)?([^\[\]|]*)\]\]", r"\1", text)
    text = re.sub(r"\[https?://\S+ ?([^\]]*)\]|<[^>]+>|'{2,}", lambda m: m.group(1) or " ", text)
    return unescape(re.sub(r"\s+", " ", re.sub(r"^=+.*?=+\s*$", " ", text, flags=re.M))).strip()


def about(text):
    """The introduction and the part of an article that says what happens."""
    parts = re.split(r"^==([^=].*?)==\s*$", text, flags=re.M)
    plot = next((parts[i + 1] for i in range(1, len(parts) - 1, 2) if ABOUT.search(parts[i])), "")
    return {"intro": plain(parts[0])[:1500], "plot": plain(plot)[:6000]}


def texts(folder, wanted):
    """50 articles a request, as the API asks for, and at the pace it allows without an account (10 a minute)."""
    out, have = folder / "films.jsonl", set()
    if out.exists():
        with open(out, encoding="utf-8") as f:
            have = {json.loads(row)["id"] for row in f if row.endswith("\n")}
    left = [x for x in sorted(wanted, key=lambda x: -x["langs"]) if x["id"] not in have]
    with open(out, "a", encoding="utf-8") as f:
        while left:
            some, got = {x["page"]: x for x in left[:50]}, {}
            data = json.loads(get("https://en.wikipedia.org/w/api.php?" + urlencode({
                "action": "query", "format": "json", "formatversion": 2, "prop": "revisions", "rvprop": "content", "rvslots": "main",
                "redirects": 1, "maxlag": 5, "titles": "|".join(some)}), rest=6.5))
            query = data.get("query", {})
            names = {r["to"]: r["from"] for key in ("normalized", "redirects") for r in query.get(key) or []}
            for page in query.get("pages") or []:
                name = page["title"]
                while name not in some and name in names:
                    name = names[name]
                if name in some and (page.get("revisions") or page.get("missing")):
                    got[name] = page["revisions"][0]["slots"]["main"].get("content", "") if page.get("revisions") else ""
            if not got:   # nothing to be had for these names
                got = dict.fromkeys(some, "")
            for name, text in got.items():   # a long answer is cut short: the rest is asked for again
                f.write(json.dumps({**some[name], **about(text)}, ensure_ascii=False) + "\n")
            f.flush()
            done = {some[name]["id"] for name in got}
            left = [x for x in left if x["id"] not in done]
            if len(left) % 1000 < 50:
                print(f"films: {len(left)} left", flush=True)


if __name__ == "__main__":
    where = Path(sys.argv[1])
    where.mkdir(parents=True, exist_ok=True)
    series(where)
    texts(where, films(where))
    print("done", flush=True)
