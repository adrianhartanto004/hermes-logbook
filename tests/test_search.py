"""search.py on a shared folder where another device's files are damaged, foreign or ambiguous."""
from __future__ import annotations

import io
import json
import re
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import FakeHermes, bread_chat, folder_link, hand_made_data_js

import logbook_render as R
import search

NOT_AVAILABLE = "Not available (not synced yet, never archived, or damaged): Desktop"


class SearchCase(unittest.TestCase):
    """Two devices, Laptop and Desktop, that archived the same chat and card (so their page names match)."""

    @classmethod
    def setUpClass(cls):
        cls.h = FakeHermes()
        cls.h.add(bread_chat())
        cls.h.board().card("t_0001", "Kayak trip plan", body="Pack the paddles.")
        for name in ("Laptop", "Desktop"):
            cls.h.settings(device=name)
            assert cls.h.run() == 0
        cls.pristine = cls.h.archive

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="logbook-search-")
        self.archive = Path(self.tmp.name) / "archive"
        shutil.copytree(self.pristine, self.archive)

    def tearDown(self):
        self.tmp.cleanup()

    def data(self, kind: str, device="Desktop") -> Path:
        return self.archive / device / "contents" / "data" / f"{kind}.js"

    def put(self, kind: str, body: str, device="Desktop") -> None:
        self.data(kind, device).write_text(hand_made_data_js(kind, device, body), encoding="utf-8")

    def page(self, device="Laptop") -> Path:
        [page] = (self.archive / device / "contents").glob("*.html")
        return page

    def search(self, *args) -> tuple:
        """(exit code, or the message search.py stops with; stdout; stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = search.main([*args, "--archive-folder", str(self.archive)])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()


class DamagedDataFromAnotherDevice(SearchCase):
    def assert_laptop_still_works(self, warning: str) -> None:
        for args in (["--list"], ["sourdough"], ["kayak"], ["--list", "--device", "Desktop"]):
            with self.subTest(args=args):
                code, out, err = self.search(*args)
                self.assertEqual(code, 0, err)
                if "--device" not in args:
                    self.assertIn("[Laptop]", out)
                self.assertEqual(err.strip().splitlines(), [warning], "one line, on stderr")

    def test_a_catalog_of_the_wrong_type_leaves_out_that_device_with_one_line(self):
        for body in ("[1,2,3]", "null", '"hello"', '{"device":"Desktop","chats":"abc"}',
                     '{"device":"Desktop","chats":{"a":1}}'):
            with self.subTest(catalog=body):
                self.put("catalog", body)
                self.assert_laptop_still_works(NOT_AVAILABLE)

    def test_damaged_catalog_files_are_named(self):
        text = self.data("catalog").read_text("utf-8")
        for damaged in ("", text[:len(text) // 2], "not ) javascript {"):
            with self.subTest(damaged=damaged[:20]):
                self.data("catalog").write_text(damaged, encoding="utf-8")
                self.assert_laptop_still_works(NOT_AVAILABLE)
                code, out, err = self.search("--list", "--device", "Desktop", "--kind", "chats")
                self.assertEqual((code, out.strip()), (0, "No archived chats found."))

    def test_a_device_folder_without_a_catalog_is_named(self):
        desktop = self.archive / "Desktop"
        (self.archive / "Photos").mkdir()  # neither a marker nor a contents folder: not a device
        (self.archive / "Photos" / "beach.jpg").write_bytes(b"not a device")
        marker = (desktop / ".hermes-logbook.json").read_bytes()
        self.data("catalog").unlink()  # as a sync that has not finished leaves it
        self.assert_laptop_still_works(NOT_AVAILABLE)
        code, out, err = self.search("--list", "--device", "Desktop")
        self.assertEqual((code, err.strip()), (0, NOT_AVAILABLE))
        self.assertIn("[Desktop]  card", out, "its cards are still listed")
        (desktop / ".hermes-logbook.json").unlink()
        self.assert_laptop_still_works(NOT_AVAILABLE)
        shutil.rmtree(desktop / "contents")
        (desktop / ".hermes-logbook.json").write_bytes(marker)
        code, out, err = self.search("--list", "--device", "Desktop")
        self.assertEqual((code, out.strip(), err.strip()), (0, "No archived chats or cards found.", NOT_AVAILABLE))

    def test_a_byte_order_mark_or_windows_line_ends_are_read(self):
        text = self.data("catalog").read_text("utf-8")
        for changed in (chr(0xFEFF) + text, text.replace("\n", "\r\n")):
            self.data("catalog").write_bytes(changed.encode("utf-8"))
            code, out, err = self.search("--list", "--device", "Desktop", "--kind", "chats")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("[Desktop]  Sourdough starter help", out)

    def test_wrong_typed_entries_are_left_out(self):
        good = R.parse_data_js(self.data("catalog").read_text("utf-8"))["chats"][0]
        for bad in ("null", "5", json.dumps(dict(good, f=123)), json.dumps(dict(good, k=["a"])),
                    json.dumps(dict(good, f="../../../outside.html")), json.dumps(dict(good, f="Z:x.html")),
                    json.dumps(dict(good, f="Z:" + good["f"])), json.dumps(dict(good, f=good["f"] + chr(10)))):
            with self.subTest(entry=bad):
                self.put("catalog", '{"device":"Desktop","chats":[%s,%s]}' % (bad, json.dumps(good)))
                self.assert_laptop_still_works("Left out 1 damaged entry from the data of Desktop "
                                               "(a sync problem, or another logbook version).")
                self.assertIn("[Desktop]", self.search("sourdough")[1], "the good entry is still found")

    def test_odd_times_sort_as_oldest(self):
        good = R.parse_data_js(self.data("catalog").read_text("utf-8"))["chats"][0]
        for when in ('"yesterday"', "null", "true", "1e999", '[1]'):
            with self.subTest(l=when):
                self.put("catalog", '{"device":"Desktop","chats":[%s]}' % json.dumps(dict(good, l=0))
                         .replace('"l": 0', f'"l": {when}'))
                code, out, err = self.search("--list", "--kind", "chats")
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(re.findall(r"  \[(\w+)\]  ", out), ["Laptop", "Desktop"], "the odd time sorts last")

    def test_damaged_search_rows_and_cards(self):
        key = R.parse_data_js(self.data("catalog").read_text("utf-8"))["chats"][0]["k"]
        self.put("search", json.dumps({key: {"f": "x", "t": "t", "rows": [None, {"a": 1}, [0, "sourdough", 5, None]]},
                                       "default/other": None}))
        self.put("cardsearch", json.dumps({"default/t_0": None, "default/t_1": {
            "t": "Kayak trip plan", "c": "soon", "b": "Default", "st": "todo", "f": "default/t_0001-kayak-trip-plan.html"}}))
        self.assert_laptop_still_works("Left out 4 damaged entries from the data of Desktop "
                                       "(a sync problem, or another logbook version).")
        self.assertIn("[Desktop]  Sourdough starter help", self.search("sourdough")[1])
        self.assertIn("[Desktop]  card", self.search("kayak")[1])

    def test_an_unreadable_device_gets_one_line(self):
        self.put("catalog", "[1]")
        self.put("search", json.dumps({"default/x": None}))
        self.put("cardsearch", json.dumps({"default/t_0": None}))
        self.assert_laptop_still_works(NOT_AVAILABLE)

    def test_missing_search_data_is_named(self):
        self.put("search", "[1]")
        code, out, err = self.search("sourdough")
        self.assertEqual((code, err.strip()), (0, "Search data could not be loaded for: Desktop."))
        self.assertIn("1 match for: sourdough", out)

    def test_control_characters_are_not_printed(self):
        good = R.parse_data_js(self.data("catalog").read_text("utf-8"))["chats"][0]
        title = "Red \x1b[31mtitle\x1b]0;owned\x07 \x9b2J\r end\ttab"
        self.put("catalog", json.dumps({"device": "Desktop", "chats": [dict(good, t=title)]}))
        code, out, err = self.search("--list", "--device", "Desktop")
        self.assertEqual(code, 0)
        self.assertIn("Red [31mtitle]0;owned 2J end\ttab", out)
        for c in ("\x1b", "\x07", "\x9b", "\r"):
            self.assertNotIn(c, out)


class ReadPages(SearchCase):
    def write_page(self, data: str, name="2026-01-01-bad-zzzzzz.html") -> str:
        (self.archive / "Desktop" / "contents" / name).write_text(
            f'<html><body><script id="data" type="application/json">{data}</script></body></html>', encoding="utf-8")
        return name

    def test_wrong_typed_page_data_is_not_read(self):
        for data in ("[1,2]", '"x"', '{"title":"t","turns":[null]}', '{"title":"t","turns":"abc"}',
                     '{"title":"t","turns":[{"user":"hi"}]}', '{"title":"t","turns":[{"segs":[{"items":5}]}]}',
                     '{"kind":"card","title":"t","comments":"abc"}', '{"kind":"card","title":"t","parents":[1,2]}',
                     '{"title":"t","turns":[{"user":{"text":"hi"},"segs":[{"k":"work","items":[{"k":["call"],"text":"x"}]}]}]}',
                     '{"title":"t","turns":[{"segs":[{"k":"work","items":[{"k":{"a":1}}]}]}]}',
                     '{"title":"t","turns":[{"after":[{"k":["steer"],"items":[]}]}]}', "[" * 50000):
            for work in ([], ["--with-work"]):
                with self.subTest(data=data[:60], work=work):
                    name = self.write_page(data)
                    code, out, err = self.search("--read", name, *work)
                    self.assertEqual(code, 0)
                    self.assertIn(f"{name} could not be read as text (its data is damaged or from another "
                                  "logbook version); open it in a browser.", out)
                    self.assertIn("card" if '"card"' in data else "chat", out.splitlines()[0])

    def test_same_file_name_on_two_devices(self):
        name = self.page().name
        real_glob = Path.glob
        for order in ("file system", "reversed"):
            # ext4 does not list folders alphabetically as NTFS does; the message must not depend on it.
            def glob(path, pattern, order=order):
                found = list(real_glob(path, pattern))
                return iter(found[::-1] if order == "reversed" else found)
            with self.subTest(order=order), mock.patch.object(Path, "glob", glob):
                code, out, err = self.search("--read", name)
            self.assertEqual(code, f"The name {name} matches 2 pages in the archive. Give the full path of one of "
                                   f"them, or add --device NAME:\n    {self.archive / 'Desktop' / 'contents' / name}\n"
                                   f"    {self.archive / 'Laptop' / 'contents' / name}")
        code, out, err = self.search("--read", name, "--device", "desktop")
        self.assertEqual(code, 0)
        self.assertIn("Device: Desktop", out)

    def test_a_file_name_is_not_read_through_a_link_out_of_the_archive(self):
        outside = Path(self.tmp.name) / "outside"
        (self.archive / "Desktop").rename(outside)
        folder_link(self.archive / "Desktop", outside)
        (outside / "contents" / "private-notes.html").write_text("<html>outside</html>", encoding="utf-8")
        refused = "That page is not inside the archive folder."
        self.assertEqual(self.search("--read", str(self.archive / "Desktop" / "contents" / "private-notes.html"))[0],
                         refused)
        self.assertEqual(self.search("--read", "private-notes.html")[0], refused)
        self.assertEqual(self.search("--read", self.page().name)[0], 0, "only the page inside the archive counts")

    def test_page_made_before_each_time_carried_its_offset(self):
        name = self.write_page('{"kind":"card","title":"t","created":"2026-01-01 13:00:00","tz":"UTC+0100",'
                               '"comments":[]}')
        self.assertIn("Created: 2026-01-01 13:00:00   Completed: not completed   (UTC+0100)",
                      self.search("--read", name)[1])


class Arguments(SearchCase):
    def test_blank_words_are_refused(self):
        for words in ([""], [" "], ["", "  "]):
            with self.subTest(words=words):
                code, out, err = self.search(*words)
                self.assertEqual(code, 2)
                self.assertIn("error: the search words are blank. Give one or more words to search for, or use "
                              "--list for the newest chats and cards", err)

    def test_limit_must_be_a_positive_whole_number(self):
        for value in ("-1", "0", "x", "1.5"):
            with self.subTest(limit=value):
                code, out, err = self.search("--list", "--limit", value)
                self.assertEqual(code, 2)
                self.assertIn(f"argument --limit: must be a positive whole number, not {value!r}", err)
        code, out, err = self.search("sourdough", "--limit", "1")
        self.assertIn("2 matches for: sourdough (showing 1)", out)
        self.assertEqual(out.count("    page: "), 1)


if __name__ == "__main__":
    unittest.main()
