"""Finding a film or series by what it is about, and titles like this one, from one read-only file.

catalogue.bin is made by scripts/build_catalogue.py from open sources (see there) and holds no descriptions: per title
its card (id, name, year, genres), a word vector of 256 small numbers, its 24 nearest titles, and which words occur in
it. The file is mapped, not loaded, so the pods share its pages and it costs next to no memory. No database, no
extension, no job and no model server. Titles newer than the file are found by name only (Cinemeta), as before.

A title is scored as in manga and anime (sphere_search.py, the same file there): BM25 over word stems plus nearness of
the mean word vectors (search_model.bin). One search reads every vector: 0.1 to 0.3 s of CPU, so the site caches it."""
import json
import math
import mmap
import struct
from bisect import bisect_left
from pathlib import Path

import sphere_search

FILE = Path(__file__).resolve().parent / "catalogue.bin"
MAGIC = b"WSC1"
SCALE = 400.0           # a unit vector's numbers times this fit a signed byte
MEANING_WEIGHT = 1.0
KNOWN_WEIGHT = 0.2      # a well-known title before an obscure one that fits as well
FLOOR = 0.6             # below this share of the best score it is noise
LIKE = 24


def vector(text):
    dense = sphere_search.model().dense(text)
    return dense and [max(-127, min(127, round(v * SCALE))) for v in dense]


def words(text):
    return sphere_search.stems(text)


class Catalogue:
    def __init__(self, path=FILE):
        with open(path, "rb") as f:
            self.map = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        if self.map[:4] != MAGIC:
            raise ValueError(f"{path} is not a catalogue")
        size = struct.unpack_from("<I", self.map, 4)[0]
        head = json.loads(self.map[8:8 + size])
        self.count, self.dims, self.about, at = head["count"], head["dims"], head["about"], head["at"]
        if max(start + length for start, length in at.values()) > len(self.map):
            raise ValueError(f"{path} is cut short")
        view = memoryview(self.map)
        part = lambda name, code: view[at[name][0]:at[name][0] + at[name][1]].cast(code)  # noqa: E731
        self.cards, self.card_at = part("cards", "B"), part("card_at", "I")
        self.ids, self.id_rows = part("ids", "I"), part("id_rows", "H")
        self.vectors, self.near = part("vectors", "b"), part("near", "H")
        self.known = part("known", "B")   # how well known, 0 to 200
        self.terms, self.term_at = part("terms", "I"), part("term_at", "I")
        self.post_rows, self.post_weights = part("post_rows", "H"), part("post_weights", "B")
        want = {"card_at": self.count + 1, "ids": self.count, "id_rows": self.count, "vectors": self.count * self.dims,
                "near": self.count * LIKE, "known": self.count, "term_at": len(self.terms) + 1,
                "post_weights": len(self.post_rows)}
        if wrong := [name for name, length in want.items() if len(getattr(self, name)) != length]:
            raise ValueError(f"{path}: {', '.join(wrong)} of the wrong length")

    def card(self, row):
        mid, kind, name, year, genres = json.loads(bytes(self.cards[self.card_at[row]:self.card_at[row + 1]]))
        return {"id": mid, "type": ("movie", "series")[kind], "name": name, "year": year, "genres": genres,
                "poster": f"https://images.metahub.space/poster/medium/{mid}/img"}

    def row(self, mid):
        n = int(mid[2:])
        i = bisect_left(self.ids, n)
        return self.id_rows[i] if i < len(self.ids) and self.ids[i] == n else None

    def like(self, mid, count=LIKE):
        """Cards of the titles nearest to this one; None when it is not in the catalogue."""
        row = self.row(mid)
        return None if row is None else [self.card(r) for r in self.near[row * LIKE:row * LIKE + count]]

    def scores(self, text, by_words=True):
        """[score per row] for the words typed (by_words=False: by meaning alone), or None when they say nothing."""
        q = vector(text)
        if q is None:
            return None
        dims, vectors = self.dims, self.vectors
        near = [math.sumprod(q, vectors[i:i + dims]) for i in range(0, self.count * dims, dims)]
        out = [MEANING_WEIGHT * n / SCALE ** 2 + KNOWN_WEIGHT * k / 100 for n, k in zip(near, self.known)]
        if not by_words:
            return out
        word = [0.0] * self.count
        for term in {sphere_search._term(w) for w in words(text)}:
            i = bisect_left(self.terms, term)
            if i == len(self.terms) or self.terms[i] != term:
                continue
            a, b = self.term_at[i], self.term_at[i + 1]
            rare = math.log(1 + (self.count - (b - a) + 0.5) / (b - a + 0.5)) / 100
            for r, w in zip(self.post_rows[a:b], self.post_weights[a:b]):
                word[r] += rare * w
        if top := max(word):
            out = [o + w / top for o, w in zip(out, word)]
        return out

    def find(self, text, count=20, by_words=True):
        """Cards of the titles that fit the words or their meaning, best first."""
        scores = self.scores(text, by_words)
        if not scores:
            return []
        best = sorted(range(self.count), key=scores.__getitem__, reverse=True)[:count]
        return [self.card(r) for r in best if scores[r] >= FLOOR * scores[best[0]]]
