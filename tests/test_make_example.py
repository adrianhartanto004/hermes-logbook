"""tools/make_example.py: a made-up logbook that is the same on every run and holds nothing personal."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from helpers import REPO

import logbook_kanban as K
import logbook_render as R

sys.path.insert(0, str(REPO / "tools"))
import make_example as M  # noqa: E402
import privacy_check as P  # noqa: E402

TOOL = REPO / "tools" / "make_example.py"


def make(out: Path, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(out)], capture_output=True, text=True,
                          timeout=300, env=dict(os.environ, **env))


def files(out: Path) -> dict:
    return {p.relative_to(out).as_posix(): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}


class MakeExample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="logbook-example-test-")
        cls.base = Path(cls.tmp.name)
        cls.out = cls.base / "first"
        # The second build runs in another time zone: the output must not depend on the machine's.
        for out, env in ((cls.out, {}), (cls.base / "second" / "nested", {"TZ": "PST8"})):
            r = make(out, **env)
            assert r.returncode == 0, r.stdout + r.stderr

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def pages(self, device: str) -> list:
        return [R.page_data_from_html(p.read_text("utf-8")) for p in (self.out / device / "contents").glob("*.html")]

    def test_two_runs_give_identical_bytes(self):
        first = files(self.out)
        self.assertGreater(len(first), 20)
        self.assertEqual(first, files(self.base / "second" / "nested"))

    def test_refuses_a_folder_it_did_not_make(self):
        mine = self.base / "mine"
        mine.mkdir()
        (mine / "notes.txt").write_text("keep me", encoding="utf-8")
        r = make(mine)
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not empty and was not made by make_example.py", r.stderr)
        self.assertEqual(sorted(p.name for p in mine.iterdir()), ["notes.txt"])
        a_file = self.base / "a-file"
        a_file.write_text("x", encoding="utf-8")
        self.assertIn("is not a folder", M.prepare(a_file))
        empty = self.base / "empty"
        empty.mkdir()
        self.assertIsNone(M.prepare(empty))

    def test_rebuilds_its_own_folder(self):
        again = self.base / "again"
        self.assertEqual(make(again).returncode, 0)
        (again / "Laptop" / "left-over.txt").write_text("old", encoding="utf-8")
        r = make(again)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(files(again), files(self.out))

    def leftover_folder(self, name: str) -> Path:
        """A folder with the marker and what an earlier, interrupted build left behind."""
        folder = self.base / name
        (folder / "Laptop" / "contents" / "old").mkdir(parents=True)
        (folder / "Laptop" / "contents" / "old" / "page.html").write_text("old", encoding="utf-8")
        (folder / "stray.txt").write_text("old", encoding="utf-8")
        (folder / M.MARKER).write_bytes(M.MARKER_TEXT)
        return folder

    def test_marker_and_leftovers_are_rebuilt(self):
        folder = self.leftover_folder("leftovers")
        self.assertIsNone(M.prepare(folder))
        self.assertEqual([p.name for p in folder.iterdir()], [M.MARKER])

    def test_failed_delete_is_refused_and_keeps_the_marker(self):
        folder = self.leftover_folder("locked")
        locked = folder / "Laptop"
        err = io.StringIO()
        with mock.patch.object(M.shutil, "rmtree", side_effect=PermissionError(13, "Access is denied", str(locked))),                 mock.patch.object(M, "force_utc", return_value=None), redirect_stderr(err):
            self.assertEqual(M.main([str(folder)]), 2)
        self.assertIn(f"could not remove or write {locked} (Access is denied)", err.getvalue())
        self.assertTrue((folder / M.MARKER).is_file())
        self.assertIsNone(M.prepare(folder), "the next run still rebuilds the folder")
        self.assertEqual([p.name for p in folder.iterdir()], [M.MARKER])

    def test_output_passes_the_privacy_content_rules(self):
        rep = P.Report()
        for rel, data in files(self.out).items():
            P.check_text(f"{rel} (name)", rel, [], rep)
            if rel.endswith(".png"):
                self.assertTrue(data.startswith(b"\x89PNG"), rel)
            else:
                P.check_text(rel, data.decode("utf-8"), [], rep)
        self.assertEqual(rep.items, [])
        everything = b"".join(files(self.out).values())
        self.assertNotIn(M.FAKE_KEY.encode(), everything)
        self.assertNotIn(b"logbook-example-", everything, "no path of the fake Hermes home or the output folder")

    def test_screenshot_chat(self):
        [chat] = [d for d in self.pages("Laptop") if d["title"] == "What is this error dialog?"]
        self.assertTrue(chat["turns"][0]["user"]["text"].startswith("My weather dashboard"), "no @image: line")
        [image] = chat["turns"][0]["user"]["images"]
        self.assertEqual((image["w"], image["h"]), (320, 200), "a real picture, not the 1x1 test PNG")
        self.assertTrue((self.out / "Laptop" / "contents" / image["src"]).is_file())

    def test_key_hidden_chat(self):
        [chat] = [d for d in self.pages("Desktop") if d["title"] == "Keep the weather API key out of the code"]
        self.assertIn('WEATHER_KEY = "[REDACTED]"', chat["turns"][0]["user"]["text"])

    def test_every_board_status_and_link(self):
        statuses = set()
        for device in M.DEVICES:
            [board] = R.parse_data_js((self.out / device / "contents" / "data" / "boards.js").read_text("utf-8"))["boards"]
            statuses |= {t["st"] for t in board["cards"]}
            folder = self.out / device / "contents" / "cards" / board["dir"]
            for t in board["cards"]:
                card = R.page_data_from_html((self.out / device / "contents" / "cards" / t["f"]).read_text("utf-8"))
                for link in card["parents"] + card["children"]:
                    self.assertTrue((folder / link["f"]).is_file(), link)
        self.assertEqual(statuses, set(K.STATUSES) | {K.ARCHIVED})

    def test_bot_chats_are_linked_to_their_cards(self):
        data = self.out / "Laptop" / "contents" / "data"
        cards = R.parse_data_js((data / "links.js").read_text("utf-8"))["cards"]
        chats = {c["k"]: c for c in R.parse_data_js((data / "catalog.js").read_text("utf-8"))["chats"]}
        plan = "default/20260302_085500_5d2c7e"
        chart, alerts = cards["weather-dashboard/t_5c1e01"], cards["weather-dashboard/t_5c1e04"]
        self.assertEqual(len(chart["chats"]), 2, "one round by its run's metadata, one by its start time")
        self.assertEqual({cards[f"weather-dashboard/t_5c1e0{i}"]["origin"] for i in (1, 2, 3)}, {plan},
                         "the chart card and the two cards made from it")
        self.assertEqual((alerts["origin"], alerts["by"], len(alerts["chats"])), ("", "dashboard", 1), "made on the board")
        sources = {c["src"] for c in chats.values()}
        self.assertTrue({"kanban", "subagent", "oneshot"} <= sources)
        [helper] = [c for c in chats.values() if c["src"] == "subagent"]
        self.assertEqual(chats[helper["par"]]["t"], "Draw a 7-day temperature chart")
        desktop = R.parse_data_js((self.out / "Desktop" / "contents" / "data" / "links.js").read_text("utf-8"))
        self.assertEqual(desktop["cards"]["weather-api/t_9d4b04"]["origin"], "default/20260310_103000_d13b58")

    def test_times_are_fixed_and_utc(self):
        card = R.page_data_from_html((self.out / "Laptop" / "contents" / "cards" / "weather-dashboard" /
                                      "t_5c1e01-build-the-7-day-forecast-chart.html").read_text("utf-8"))
        self.assertEqual(card["created"], "2026-03-02 09:00:00 UTC+0000")
        self.assertNotIn("tz", card, "each time carries its own offset")
        catalog = R.parse_data_js((self.out / "Laptop" / "contents" / "data" / "catalog.js").read_text("utf-8"))
        self.assertEqual(catalog["updated"], M.UPDATED)
        self.assertIn('"devices":["Laptop","Desktop"]', (self.out / "Laptop" / "INDEX.html").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
