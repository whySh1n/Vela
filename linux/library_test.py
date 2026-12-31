"""The library file: damaged, odd, or hostile contents must not cost you your stations."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "vela"))

import library


def station(index=1, **extra):
    return {"id": f"s{index}", "name": f"Station {index}", "streamUrl": "https://example.com/live", **extra}


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.config = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"XDG_CONFIG_HOME": self.config.name})
        self.env.start()
        self.file = Path(library.path())

    def tearDown(self):
        self.env.stop()
        self.config.cleanup()

    def test_a_damaged_file_is_kept_when_vela_saves_again(self):
        damaged = '{"favorites": [{"id": "a"},}'
        self.file.write_text(damaged)
        library.save(library.load())
        kept = list(self.file.parent.glob("library.json.damaged-*"))
        self.assertEqual([item.read_text() for item in kept], [damaged])
        self.assertEqual(library.load()["favorites"], [])

    def test_a_missing_file_is_not_damage(self):
        self.assertEqual(library.load(), library.empty())
        self.assertEqual(list(self.file.parent.iterdir()), [])

    def test_wrong_types_and_infinity_do_not_stop_vela_opening(self):
        for text in (
            '{"favorites": 5, "custom": {"a": 1}, "volume": 1e999}',
            '{"favorites": [7, null], "volume": NaN, "route": {"balance": NaN}}',
            '{"route": {"balance": Infinity}}',
        ):
            with self.subTest(text=text):
                self.file.write_text(text)
                loaded = library.load()
                self.assertEqual((loaded["favorites"], loaded["custom"], loaded["volume"]), ([], [], 82))
                self.assertEqual(loaded["route"]["balance"], 0.0)

    def test_two_full_lists_of_long_names_survive(self):
        rows = [station(i, name="Ж" * 120, tags="Ж" * 180, country="Ж" * 60) for i in range(200)]
        library.save({"favorites": rows, "custom": rows, "volume": 50})
        loaded = library.load()
        self.assertEqual((len(loaded["favorites"]), len(loaded["custom"])), (200, 200))
        self.assertLess(self.file.stat().st_size, library.MAX_BYTES)

    def test_control_characters_are_not_stored(self):
        library.save({"favorites": [station(name="A\x00\x1b[31m\x9b\ud800\u202eB")]})
        self.assertEqual(library.load()["favorites"][0]["name"], "A  [31m  B")

    def test_the_file_is_private(self):
        library.save(library.empty())
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.file.read_text())["volume"], 82)


if __name__ == "__main__":
    unittest.main()
