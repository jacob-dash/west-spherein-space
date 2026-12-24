"""catalogue.bin and what the site does with it (and without it)."""
import json
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from test_server import FILM, SHOW, Case, server

import discover

CARD = {"id": "tt0000009", "type": "movie", "name": "Like It", "year": "2001", "genres": [], "poster": ""}


class Site(Case):
    def test_without_the_file_the_genre_list_stands_in(self):
        with mock.patch.object(server, "CATALOGUE", None), mock.patch.object(server, "catalog", return_value=[CARD, {**CARD, "id": FILM}]):
            self.assertEqual(server.about("a man lives the same day"), [])
            self.assertEqual(server.like("movie", FILM), {"items": [CARD], "open": False})

    def test_a_single_word_is_a_name(self):
        with mock.patch.object(server, "CATALOGUE", mock.Mock()) as c:
            self.assertEqual(server.about("the matrix"), [])
            c.find.assert_not_called()

    def test_a_title_newer_than_the_file_goes_by_its_description(self):
        c = mock.Mock()
        c.like.return_value = None
        c.find.return_value = [{**CARD, "id": SHOW}, CARD]
        with mock.patch.object(server, "CATALOGUE", c), mock.patch.object(server, "meta", return_value={"text": "x" * 80, "genres": ["Drama"]}):
            self.assertEqual(server.like("series", SHOW), {"items": [CARD], "open": True})

    def test_likeness_that_fails_falls_back_to_the_genre_list(self):
        for broken in ({"like.side_effect": IndexError("damaged")}, {"like.return_value": None, "find.return_value": []}):
            server.cache = server.TTLCache()
            with mock.patch.object(server, "CATALOGUE", mock.Mock(**broken)), \
                    mock.patch.object(server, "meta", return_value={"text": "x" * 80, "genres": ["Drama"]}), \
                    mock.patch.object(server, "catalog", return_value=[CARD]):
                self.assertEqual(server.like("movie", FILM), {"items": [CARD], "open": False})

    def test_numbers_alone_are_no_story(self):
        with mock.patch.object(server, "CATALOGUE", mock.Mock()) as c:
            self.assertEqual(server.about("0 1"), [])
            c.find.assert_not_called()

    def test_a_crowd_of_searches_is_turned_away(self):
        """A few wait their turn; the rest hear at once that it is busy, instead of holding a connection each."""
        go, c = threading.Event(), mock.Mock()
        c.find.side_effect = lambda *_a: go.wait(20) and [CARD]
        answers = []

        def ask(n):
            try:
                answers.append(len(server.about(f"a lonely robot number{n} dreams")))
            except server.Problem as e:
                answers.append(e.status)
        with mock.patch.object(server, "CATALOGUE", c):
            crowd = [threading.Thread(target=ask, args=(n,)) for n in range(20)]
            for t in crowd:
                t.start()
            for t in crowd:
                t.join(0.2)
            busy = list(answers)
            go.set()
            for t in crowd:
                t.join(20)
            self.assertEqual(busy, [503] * (20 - server.SCANS))
            self.assertEqual(sorted(answers), [1] * server.SCANS + [503] * (20 - server.SCANS))
            self.assertEqual(server.about("a lonely robot dreams again"), [CARD])   # and there is room again


class Damaged(unittest.TestCase):
    """A file that is not whole is refused at start: the site then runs without it."""

    def test_refused(self):
        whole = discover.FILE.read_bytes()
        size = struct.unpack_from("<I", whole, 4)[0]
        head = json.loads(whole[8:8 + size])
        wrong = json.dumps({**head, "count": head["count"] + 1}).encode()
        cases = {"empty": b"", "five bytes": whole[:5], "half": whole[:len(whole) // 2], "a little short": whole[:-1000],
                 "head only": whole[:8 + size], "no head": whole[:4] + struct.pack("<I", 4) + b"[1] ",
                 "count": whole[:4] + struct.pack("<I", len(wrong)) + wrong + whole[8 + size:]}
        for name, data in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                path = Path(folder) / "c.bin"
                path.write_bytes(data)
                with mock.patch.object(server.discover, "Catalogue", lambda real=discover.Catalogue: real(path)):
                    self.assertIsNone(server._catalogue())


@unittest.skipUnless(discover.FILE.exists(), "no catalogue.bin")
class File(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cat = discover.Catalogue()

    def test_every_title_is_found_by_its_id_and_has_neighbours(self):
        for row in range(0, self.cat.count, 97):
            card = self.cat.card(row)
            self.assertEqual(self.cat.row(card["id"]), row)
            near = [c["id"] for c in self.cat.like(card["id"])]
            self.assertEqual(len(set(near) - {card["id"]}), discover.LIKE)
        self.assertIsNone(self.cat.like("tt9999999"))

    def test_descriptions_find_their_titles(self):
        """Well below what scripts/build_catalogue.py --check measured, so that only a broken file fails."""
        queries = [x for group in ("tune", "held") for x in json.loads((Path(__file__).parent / "discover-queries.json").read_text("utf-8"))[group]]
        found = sum(any(c["name"].lower() == want.lower() for c in self.cat.find(q, 10)) for q, want in queries)
        self.assertGreaterEqual(found, len(queries) // 2)


if __name__ == "__main__":
    unittest.main()
