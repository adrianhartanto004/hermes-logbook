"""INDEX.html's script with data files from other device folders: renamed or copied folders, damaged entries."""
from __future__ import annotations

import re
import shutil
import unittest

from helpers import data_files, hand_made_data_js, run_index_script

import logbook_render as R


def chat(key, title, last, page=None):
    return {"k": key, "f": page or f"2026-01-01-{key.split('/')[-1]}-x.html", "t": title, "l": last, "n": 2,
            "src": "cli", "p": "default"}


def catalog(key, chats):
    return R.data_js("catalog", key, {"device": key, "updated": "2026-01-01 12:00 UTC+0000", "chats": chats})


def device(folder, self_device, key=None, chats=(), search=None, boards=None, cards=None) -> dict:
    """One device folder's four data files; key is the device name written inside them (the folder's by default)."""
    key = key or folder
    return data_files(folder, self_device, catalog=catalog(key, list(chats)),
                      search=R.data_js("search", key, search or {}),
                      boards=R.data_js("boards", key, boards or {"device": key, "boards": []}),
                      cardsearch=R.data_js("cardsearch", key, cards or {}))


def table(out: str) -> dict:
    """{chat title: (device cell, link)} from the chat list."""
    rows = re.findall(r'<a href="([^"]*)">([^<]*)</a>.*?data-l="Device">([^<]*)</td>', out)
    return {title: (dev, href) for href, title, dev in rows}


def chip(name, n) -> str:
    return f'data-d="{name}">{name} ({n})</button>'


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DataByFolder(unittest.TestCase):
    def test_a_renamed_or_copied_folder_never_replaces_another_devices_list(self):
        files = {**device("Laptop", "Laptop", chats=[chat("default/a", "Own chat", 300)]),
                 **device("Desktop", "Laptop", chats=[chat("default/b", "Desktop chat", 200)]),
                 # A restored backup and a sync tool's conflict copy still name the device they came from.
                 **device("Desktop-old", "Laptop", key="Desktop", chats=[chat("default/c", "Stale copy", 100)]),
                 **device("Laptop-conflict", "Laptop", key="Laptop", chats=[chat("default/d", "Own copy", 50)])}
        folders = ["Laptop", "Desktop", "Desktop-old", "Laptop-conflict"]
        [shot] = run_index_script(R.render_index("Laptop", folders), files)
        self.assertEqual(table(shot["out"]), {
            "Own chat": ("Laptop", "contents/2026-01-01-a-x.html"),
            "Desktop chat": ("Desktop", "../Desktop/contents/2026-01-01-b-x.html"),
            "Stale copy": ("Desktop-old", "../Desktop-old/contents/2026-01-01-c-x.html"),
            "Own copy": ("Laptop-conflict", "../Laptop-conflict/contents/2026-01-01-d-x.html")})
        for name in folders:
            self.assertIn(chip(name, 1), shot["chips"])
        self.assertEqual(shot["warn"], "")

    def test_a_name_changed_only_in_case_is_still_found(self):
        # The folder keeps its old case on Windows and macOS while the files say LAPTOP.
        files = {**device("Desktop", "Desktop", chats=[chat("default/a", "Desktop chat", 300)]),
                 **device("Laptop", "Desktop", key="LAPTOP", chats=[chat("default/b", "Laptop chat", 200)])}
        [shot] = run_index_script(R.render_index("Desktop", ["Desktop", "Laptop"]), files)
        self.assertIn(chip("Laptop", 1), shot["chips"])
        self.assertEqual(table(shot["out"])["Laptop chat"][0], "Laptop")
        self.assertEqual(shot["warn"], "", "not 'Not available'")

    def test_an_entry_cannot_claim_another_device(self):
        odd = dict(chat("default/b", "Claims another device", 200), dev="Laptop")
        files = {**device("Laptop", "Laptop"), **device("Desktop", "Laptop", chats=[odd])}
        [shot] = run_index_script(R.render_index("Laptop", ["Laptop", "Desktop"]), files)
        self.assertEqual(table(shot["out"])["Claims another device"][0], "Desktop")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Times(unittest.TestCase):
    def test_a_time_beyond_what_a_date_can_hold_shows_nothing(self):
        tile = {"t": "Big card", "st": "todo", "c": 1e308, "f": "ops/t_1-big-card.html"}
        files = device("Laptop", "Laptop", chats=[chat("default/a", "Huge time", 1e308)],
                       boards={"device": "Laptop", "boards": [{"slug": "ops", "name": "Ops", "cards": [tile]}]},
                       cards={"ops/t_1": dict(tile, b="Ops")})
        steps = ["0", "$('s').value='big';render()", "$('s').value='';view='boards';render()"]
        listed, found, boards = run_index_script(R.render_index("Laptop", ["Laptop"]), files, steps)
        self.assertIn('data-l="Last active"></td>', listed["out"])
        self.assertIn("1 matching card", found["out"])
        self.assertIn('<span class="tt">Big card</span>', boards["out"])
        for shot in (listed, found, boards):
            self.assertNotIn("NaN", shot["out"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DamagedEntries(unittest.TestCase):
    """One wrong-typed entry from another device must not stop the page for everyone."""

    def files(self) -> dict:
        kayak = chat("default/kayak", "Kayak trip", 200)
        tile = {"t": "Kayak card", "st": "todo", "c": "soon", "f": "ops/t_1-kayak-card.html"}
        return {
            **device("Laptop", "Laptop", chats=[chat("default/own", "Own chat", 300)],
                     search={"default/own": {"f": "x", "t": "Own chat", "rows": [[0, "own words", "", ""]]}}),
            **data_files("Desktop", "Laptop",
                         catalog=hand_made_data_js("catalog", "Desktop", R._json_for_html({
                             "device": "Desktop", "updated": "u", "chats": [
                                 None, 5, "x", kayak, {"k": "default/n", "f": 123, "t": "Page name not text"},
                                 dict(chat("default/l", "Odd time", 1), l="yesterday")]})),
                         search=hand_made_data_js("search", "Desktop", R._json_for_html({
                             "default/kayak": {"f": kayak["f"], "t": "Kayak trip",
                                               "rows": [None, "kayak", {"a": 1}, [0, "kayak paddle", 5, None]]},
                             "default/l": None})),
                         boards=hand_made_data_js("boards", "Desktop", R._json_for_html({
                             "device": "Desktop", "boards": [
                                 None, 5, {"slug": "ops", "name": "Ops", "cols": "todo", "cards": [None, 7, tile]},
                                 {"slug": "two", "name": "Two", "cards": {"a": 1}}, {"name": "No slug"}]})),
                         cardsearch=hand_made_data_js("cardsearch", "Desktop", R._json_for_html({
                             "ops/t_0": None, "ops/t_1": dict(tile, b="Ops", body="paddle")}))),
        }

    def test_list_search_and_boards_skip_damaged_entries(self):
        steps = ["0", "$('s').value='kayak';render()",
                 "$('s').value='';view='boards';bdev='Desktop';bslug='';render()"]
        listed, found, boards = run_index_script(R.render_index("Laptop", ["Laptop", "Desktop"]), self.files(), steps)
        self.assertEqual(set(table(listed["out"])), {"Own chat", "Kayak trip", "Odd time"})
        self.assertIn(chip("Desktop", 2), listed["chips"])
        self.assertIn("1 matching prompt &middot; 1 matching card", found["out"])
        self.assertIn("<mark>kayak</mark> paddle", found["out"])
        self.assertIn(">Kayak card</a>", found["out"])
        self.assertEqual(re.findall(r'<option value="([^"]*)"', boards["bb"]), ["ops", "two"])
        self.assertIn('<span class="tt">Kayak card</span>', boards["out"])

    def test_whole_files_of_the_wrong_type(self):
        files = {**device("Laptop", "Laptop", chats=[chat("default/own", "Own chat", 300)],
                          search={"default/own": {"f": "x", "t": "Own chat", "rows": [[0, "own words", "", ""]]}}),
                 **data_files("Desktop", "Laptop", **{k: hand_made_data_js(k, "Desktop", body) for k, body in (
                     ("catalog", "[1,2,3]"), ("search", "null"), ("boards", '"x"'), ("cardsearch", "[null]"))})}
        steps = ["0", "$('s').value='own';render()", "$('s').value='';view='boards';render()"]
        listed, found, boards = run_index_script(R.render_index("Laptop", ["Laptop", "Desktop"]), files, steps)
        self.assertEqual(set(table(listed["out"])), {"Own chat"})
        self.assertEqual(listed["warn"], "Not available (not synced yet, never archived, or damaged): Desktop")
        self.assertIn("1 matching prompt", found["out"])
        self.assertIn("No Kanban boards archived yet.", boards["out"])


if __name__ == "__main__":
    unittest.main()
