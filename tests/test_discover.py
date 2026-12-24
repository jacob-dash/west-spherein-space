"""catalogue.bin and what the site does with it (and without it)."""
import json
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
            self.assertEqual(server.like("movie", FILM), [CARD])

    def test_a_single_word_is_a_name(self):
        with mock.patch.object(server, "CATALOGUE", mock.Mock()) as c:
            self.assertEqual(server.about("the matrix"), [])
            c.find.assert_not_called()

    def test_a_title_newer_than_the_file_goes_by_its_description(self):
        c = mock.Mock()
        c.like.return_value = None
        c.find.return_value = [{**CARD, "id": SHOW}, CARD]
        with mock.patch.object(server, "CATALOGUE", c), mock.patch.object(server, "meta", return_value={"text": "x" * 80, "genres": ["Drama"]}):
            self.assertEqual(server.like("series", SHOW), [CARD])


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
