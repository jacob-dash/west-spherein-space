"""Fetches the texts that search by meaning is built from (scripts/build_catalogue.py), into a folder outside the repo:

    python scripts/fetch_catalogue.py <folder>

Series: TVmaze's show index (CC BY-SA 4.0, https://www.tvmaze.com/api). Films: Wikidata (CC0) for which films there are,
their IMDb ids and genres, and Wikipedia (CC BY-SA 4.0) for what they are about. No key or account. One request at a
time with a rest between them, a pause when a source asks for one, and every answer kept: run again, it goes on where
it was, and only asks for what is missing. The first run takes an hour or two. No text goes into the repo or the site,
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
            wait = max(wait, int(e.headers.get("Retry-After") or 0) if (e.headers.get("Retry-After") or "").isdigit() else 0)
        except OSError:
            pass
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
    found, year = {}, time.gmtime().tm_year
    for first, last, langs in [(1890, 1959, 15), (1960, 1979, 15), (1980, 1989, 15), (1990, 1999, 15), (2000, 2004, 15), (2005, 2009, 15),
                               (2010, 2014, 15), (2015, 2018, 14), (2019, year - 3, 12), (year - 2, year, 6)]:
        # The dates first: the other way round the query service runs out of time.
        for r in sparql(f"""SELECT ?f ?imdb ?n ?a (MIN(YEAR(?d)) AS ?y) WHERE {{
              VALUES ?t {{ {FILM_TYPES} }} ?f wdt:P31 ?t; wdt:P345 ?imdb; wikibase:sitelinks ?n; wdt:P577 ?d.
              FILTER(?n >= {langs} && YEAR(?d) >= {first} && YEAR(?d) <= {last})
              ?a schema:about ?f; schema:isPartOf <https://en.wikipedia.org/>. }} GROUP BY ?f ?imdb ?n ?a"""):
            if IMDB.fullmatch(r["imdb"]):
                old = found.get(r["imdb"])
                found[r["imdb"]] = {"id": r["imdb"], "page": unquote(r["a"].rsplit("/", 1)[1]).replace("_", " "), "langs": int(r["n"]),
                                    "year": min(int(r["y"]), old["year"] if old else 9999), "genres": [], "item": r["f"].rsplit("/", 1)[1]}
        print(f"films to {last}: {len(found)}", flush=True)
    items = {f["item"]: f for f in found.values()}   # genres apart: with them the queries above run out of time too
    keys = sorted(items)
    for n in range(0, len(keys), 300):
        for r in sparql(f"""SELECT ?f ?g WHERE {{ VALUES ?f {{ {' '.join('wd:' + k for k in keys[n:n + 300])} }}
              ?f wdt:P136/rdfs:label ?g. FILTER(LANG(?g) = "en") }}"""):
            items[r["f"].rsplit("/", 1)[1]]["genres"].append(r["g"])
    out.write_text(json.dumps(list(found.values()), ensure_ascii=False), "utf-8")
    return list(found.values())


def about(text):
    """The introduction and the part of an article that says what happens."""
    parts = re.split(r"^== ([^=].*?) ==$", text, flags=re.M)
    plot = next((parts[i + 1] for i in range(1, len(parts) - 1, 2) if ABOUT.search(parts[i])), "")
    clean = lambda t: re.sub(r"\s+", " ", re.sub(r"^=+.*?=+$", " ", t, flags=re.M)).strip()  # noqa: E731
    return {"intro": clean(parts[0])[:1500], "plot": clean(plot)[:6000]}


def texts(folder, wanted):
    out, have = folder / "films.jsonl", set()
    if out.exists():
        with open(out, encoding="utf-8") as f:
            have = {json.loads(row)["id"] for row in f if row.endswith("\n")}
    with open(out, "a", encoding="utf-8") as f:
        for n, film in enumerate(x for x in sorted(wanted, key=lambda x: -x["langs"]) if x["id"] not in have):
            body = get("https://en.wikipedia.org/w/api.php?" + urlencode({
                "action": "query", "format": "json", "formatversion": 2, "prop": "extracts", "explaintext": 1, "redirects": 1,
                "maxlag": 5, "titles": film["page"]}))
            pages = json.loads(body).get("query", {}).get("pages") or [{}]
            f.write(json.dumps({**film, **about(pages[0].get("extract") or "")}, ensure_ascii=False) + "\n")
            f.flush()
            if n % 500 == 0:
                print(f"films: {len(have) + n} of {len(wanted)}", flush=True)


if __name__ == "__main__":
    where = Path(sys.argv[1])
    where.mkdir(parents=True, exist_ok=True)
    series(where)
    texts(where, films(where))
    print("done", flush=True)
