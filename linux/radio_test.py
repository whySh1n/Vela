"""What the directory sends is untrusted, and a broken reply must not end a search."""

from __future__ import annotations

import http.client
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "vela"))

import radio

GOOD = b'[{"stationuuid":"a","name":"One","url":"https://example.com/live","bitrate":1e999}]'


class RadioTest(unittest.TestCase):
    def test_a_cut_off_reply_moves_on_to_the_next_server(self):
        class Cut(io.BytesIO):
            def read(self, *_args):
                raise http.client.IncompleteRead(b"")

        with patch.object(radio.urllib.request, "urlopen", side_effect=[Cut(), http.client.BadStatusLine("x"), io.BytesIO(GOOD)]):
            rows = radio.search("one")
        self.assertEqual([(row["name"], row["bitrate"]) for row in rows], [("One", 0)])

    def test_every_server_failing_is_one_plain_error(self):
        with patch.object(radio.urllib.request, "urlopen", side_effect=http.client.BadStatusLine("x")):
            with self.assertRaises(RuntimeError):
                radio.search("one")

    def test_names_lose_control_and_direction_characters(self):
        row = radio.slim({"stationuuid": "a", "name": "A\x00\x9b2J\u202eB", "url": "https://example.com/live"})
        self.assertEqual(row["name"], "A  2JB")


if __name__ == "__main__":
    unittest.main()
