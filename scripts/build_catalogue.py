"""Builds catalogue.bin (see discover.py) from what scripts/fetch_catalogue.py fetched. Needs numpy; the site does not.

    python scripts/build_catalogue.py <folder>          writes catalogue.bin
    python scripts/build_catalogue.py <folder> --check  also says where tests/discover-queries.json finds its titles

Sources and licences: TVmaze (CC BY-SA 4.0), Wikipedia (CC BY-SA 4.0), Wikidata (CC0). The file holds names, years,
genres and numbers worked out from the descriptions, not the descriptions. Names and genres of series are TVmaze's, so
the file as a whole is under CC BY-SA 4.0; the site names the sources where it shows these results."""
import json
import re
import struct
import sys
import time
from collections import Counter, defaultdict
from html import unescape
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import discover  # noqa: E402
import sphere_search  # noqa: E402

SERIES = 8000     # most followed ones
SKIP_TYPES = {"News", "Sports", "Award Show", "Talk Show", "Game Show", "Variety", "Panel Show"}
ADULT = re.compile(r"porn|adult|erotic|hentai", re.I)
FILM_GENRES = {"science fiction": "Sci-Fi", "comedy": "Comedy", "drama": "Drama", "horror": "Horror", "action": "Action", "thriller": "Thriller",
               "romance": "Romance", "romantic": "Romance", "crime": "Crime", "fantasy": "Fantasy", "adventure": "Adventure", "war": "War",
               "western": "Western", "animated": "Animation", "animation": "Animation", "documentary": "Documentary", "mystery": "Mystery",
               "musical": "Musical", "family": "Family", "children": "Family", "biographical": "Biography", "history": "History",
               "historical": "History", "superhero": "Superhero", "sport": "Sport", "sports": "Sport", "martial": "Martial arts"}


def lines(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(row) for row in f if row.endswith("\n")]


def titles(folder):
    out = []
    for f in lines(folder / "films.jsonl"):
        if not (f["plot"] or f["intro"]) or ADULT.search(" ".join(f["genres"])):
            continue
        genres = list(dict.fromkeys(FILM_GENRES[w] for g in f["genres"] for w in g.lower().replace("film", "").split() if w in FILM_GENRES))
        name = re.sub(r" \((?:[^()]*\bfilm|\d{4})\)$", "", f["page"])
        out.append({"id": f["id"], "kind": 0, "name": name, "year": str(f["year"]), "genres": genres[:4], "rank": f["langs"] / 40,
                    "tags": f["genres"], "plot": f["plot"] or f["intro"], "intro": f["intro"]})
    shows = [s for s in lines(folder / "series.jsonl") if s["type"] not in SKIP_TYPES and "Adult" not in s["genres"]]
    for s in sorted(shows, key=lambda s: -(s["weight"] or 0))[:SERIES]:
        text = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s["summary"]))).strip()
        genres = [{"Science-Fiction": "Sci-Fi"}.get(g, g) for g in s["genres"]]
        out.append({"id": s["id"], "kind": 1, "name": s["name"], "year": (s["premiered"] or "")[:4], "genres": genres[:4],
                    "rank": (s["weight"] or 0) / 100, "tags": s["genres"], "plot": text, "intro": ""})
    once = {}
    for t in sorted(out, key=lambda t: -t["rank"]):
        once.setdefault(t["id"], t)
    return list(once.values())[:65000]


def pack(sections, head):
    """MAGIC, header length, header; every section on a multiple of 8 bytes."""
    at, size = {}, 4096
    for name, data in sections.items():
        at[name] = [size, len(data)]
        size += len(data) + -len(data) % 8
    raw = json.dumps({**head, "at": at}).encode()
    assert len(raw) <= 4088
    out = bytearray(discover.MAGIC + struct.pack("<I", len(raw)) + raw).ljust(4096, b"\0")
    for name, data in sections.items():
        out += data + b"\0" * (-len(data) % 8)
    return bytes(out)


def build(items):
    kept, vectors, postings = [], [], defaultdict(list)
    for t in items:
        v = discover.vector(f"{', '.join(t['tags'])}. {t['plot'][:1500]}")
        if v is None:
            continue
        row = len(kept)
        kept.append(t)
        vectors.append(v)
        counts = Counter(sphere_search._term(w) for w in discover.words(
            f"{t['name']} {t['name']} {' '.join(t['tags'])} {t['intro'][:600]} {t['plot'][:2000]}"))
        longer = 0.3 + 0.9 * sum(counts.values()) / 200   # BM25 with k1 1.2, b 0.75, a typical length of 200 words
        for term, n in counts.items():
            postings[term].append((row, max(1, round(100 * n * 2.2 / (n + longer)))))
    m = np.array(vectors, dtype=np.float32)
    unit = m / np.linalg.norm(m, axis=1, keepdims=True)
    unit -= unit.mean(axis=0)   # what every description has in common says nothing about likeness
    unit /= np.linalg.norm(unit, axis=1, keepdims=True)
    genres = sorted({g for t in kept for g in t["genres"]})
    g = np.array([[x in t["genres"] for x in genres] for t in kept], dtype=np.float32)
    g /= np.maximum(np.linalg.norm(g, axis=1, keepdims=True), 1)
    rank = np.minimum(np.array([t["rank"] for t in kept], dtype=np.float32), 1.5)
    kinds = np.array([t["kind"] for t in kept])
    near = np.zeros((len(kept), discover.LIKE), dtype="<u2")
    for a in range(0, len(kept), 500):
        s = unit[a:a + 500] @ unit.T + 0.15 * (g[a:a + 500] @ g.T) + 0.08 * rank + 0.05 * (kinds[a:a + 500, None] == kinds)
        s[np.arange(len(s)), np.arange(a, a + len(s))] = -9
        near[a:a + 500] = np.argsort(-s, axis=1)[:, :discover.LIKE]
    cards = [json.dumps([t["id"], t["kind"], t["name"][:200], t["year"], t["genres"]], ensure_ascii=False, separators=(",", ":")).encode() for t in kept]
    ids = sorted((int(t["id"][2:]), row) for row, t in enumerate(kept))
    terms = sorted(postings)
    flat = [p for t in terms for p in postings[t]]
    u = lambda code, values: np.array(values, dtype=code).tobytes()  # noqa: E731
    return kept, pack({
        "cards": b"".join(cards), "card_at": u("<u4", np.cumsum([0] + [len(c) for c in cards])),
        "ids": u("<u4", [n for n, _ in ids]), "id_rows": u("<u2", [r for _, r in ids]),
        "vectors": u("i1", vectors), "near": near.tobytes(), "known": u("u1", np.round(rank * 100)),
        "terms": u("<u4", terms), "term_at": u("<u4", np.cumsum([0] + [len(postings[t]) for t in terms])),
        "post_rows": u("<u2", [r for r, _ in flat]), "post_weights": u("u1", [w for _, w in flat]),
    }, {"count": len(kept), "dims": len(vectors[0]), "model": sphere_search.MODEL, "about": {
        "built": time.strftime("%Y-%m-%d"), "films": sum(t["kind"] == 0 for t in kept), "series": sum(t["kind"] == 1 for t in kept),
        "sources": "TVmaze and Wikipedia (CC BY-SA 4.0), Wikidata (CC0)"}})


def check(path):
    cat = discover.Catalogue(path)
    names = [cat.card(r)["name"] for r in range(cat.count)]
    for group, queries in json.loads((ROOT / "tests" / "discover-queries.json").read_text("utf-8")).items():
        if group == "about":
            continue
        first, ten = 0, 0
        for q, want in queries:
            scores = cat.scores(q)
            order = sorted(range(cat.count), key=scores.__getitem__, reverse=True)
            place = next((n for n, r in enumerate(order, 1) if names[r].lower() == want.lower()), None)
            first, ten = first + (place == 1), ten + bool(place and place <= 10)
            print(f"{place or 'missing':>8}  {q} -> {want}" + ("" if place == 1 else f"   [{', '.join(names[r] for r in order[:3])}]"))
        print(f"{group}: first {first}, in the first ten {ten} of {len(queries)}")


if __name__ == "__main__":
    kept, data = build(titles(Path(sys.argv[1])))
    discover.FILE.write_bytes(data)
    print(f"{len(kept)} titles, {len(data) / 1e6:.1f} MB")
    if "--check" in sys.argv:
        check(discover.FILE)
