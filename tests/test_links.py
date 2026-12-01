"""Bot chats, Kanban cards and the chats that started them: links.js, the pages and INDEX.html's chat list."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import (FAKE_OPENAI_KEY, KANBAN_SCHEMA, PNG_1X1, T0, FakeBoard, FakeHermes, data_files, hand_made_data_js, msg,
                     run_index_script)

import logbook_links as LN
import logbook_render as R

ORIGIN, HELPER, LATER = "20260101_120000_aa0001", "20260101_120200_aa0002", "20260101_150000_aa0003"
BOT1, BOT2, BOT3 = "20260101_120140_bb0001", "20260101_120910_bb0002", "20260101_122150_bb0003"
CARD, CHILD, MADE, ALONE = "t_1a2b3c4d", "t_2b3c4d5e", "t_3c4d5e6f", "t_4d5e6f70"
NODE = shutil.which("node")


def chat(sid, title, source, t0, text="Working on it."):
    return {"id": sid, "title": title, "source": source, "model": "test-model", "started_at": T0 + t0,
            "last_activity_at": T0 + t0 + 30, "messages": [msg("user", text, t0), msg("assistant", "Done.", t0 + 30)]}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LinkCase(unittest.TestCase):
    """A chat that started a card (which has two rounds, a child card and a card a bot made while working on
    it), a helper chat, and a card made on the board with one round of its own."""

    def setUp(self):
        self.h = FakeHermes()

    def tearDown(self):
        self.h.close()

    def scene(self, notify=True, metadata=None):
        h = self.h
        h.add(chat(ORIGIN, "Plan the weather app", "desktop", 0))
        h.add(chat(HELPER, "Look up chart libraries", "subagent", 120), parent_session_id=ORIGIN)
        h.add(chat(BOT1, "Build the chart", "kanban", 100), profile="coder")
        h.add(chat(BOT2, "Build the chart #2", "kanban", 550), profile="coder")
        h.add(chat(BOT3, "Tidy the backlog", "kanban", 1310), profile="reviewer")
        b = h.board()
        b.card(CARD, "Build the chart", status="running", t=60, created_by="default")
        b.card(CHILD, "Write chart tests", t=70, created_by="default")
        b.card(MADE, "Fix the chart colours", status="ready", t=200, created_by="coder")
        b.card(ALONE, "Tidy the backlog", status="blocked", t=1000, created_by="dashboard")
        b.link(CARD, CHILD)
        if notify:
            b.notify(CARD, ORIGIN, t=60)
        b.run(CARD, "coder", "completed", "First try.", start=90, end=400,
              metadata={"worker_session_id": BOT1} if metadata is None else metadata)
        b.run(CARD, "coder", None, None, start=500, status="running")  # no metadata: found by its start time
        b.run(ALONE, "reviewer", None, None, start=1300, status="running", metadata={"worker_session_id": BOT3})
        return b

    def run_ok(self, *extra):
        self.assertEqual(self.h.run(*extra), 0, self.log())

    def log(self) -> str:
        p = self.h.root / "hermes-logbook" / "archive.log"
        return p.read_text("utf-8") if p.is_file() else ""

    def device(self) -> Path:
        return self.h.archive / "TestBox"

    def links(self) -> dict:
        return R.parse_data_js((self.device() / "contents" / "data" / "links.js").read_text("utf-8"))["cards"]

    def catalog(self) -> dict:
        data = R.parse_data_js((self.device() / "contents" / "data" / "catalog.js").read_text("utf-8"))
        return {c["k"]: c for c in data["chats"]}

    def chat_page(self, key) -> Path:
        return self.device() / "contents" / self.catalog()[key]["f"]

    def card_page(self, tid) -> Path:
        return next((self.device() / "contents" / "cards").rglob(f"{tid}-*.html"))

    def section(self, page: Path):
        return R.page_data_from_html(page.read_text("utf-8")).get("links")


class Rules(LinkCase):
    def test_bot_chats_cards_and_the_chat_that_started_them(self):
        self.scene()
        self.h.settings()
        self.run_ok()
        links = self.links()
        card, child, made, alone = (links[f"default/{t}"] for t in (CARD, CHILD, MADE, ALONE))
        self.assertEqual(card["chats"], [f"coder/{BOT1}", f"coder/{BOT2}"], "metadata first, then the start time")
        self.assertEqual((card["origin"], card["parent"], card["by"], card["st"], card["t"]),
                         (f"default/{ORIGIN}", "", "default", "running", "Build the chart"))
        self.assertEqual(card["f"], self.card_page(CARD).relative_to(self.device() / "contents" / "cards").as_posix())
        self.assertEqual((child["origin"], child["parent"]), (f"default/{ORIGIN}", f"default/{CARD}"),
                         "a child card takes the chat of its parent")
        self.assertEqual((made["origin"], made["parent"], made["by"]), (f"default/{ORIGIN}", f"default/{CARD}", "coder"),
                         "a card a bot made while working on a card was made from that card")
        self.assertEqual((alone["origin"], alone["chats"], alone["by"]), ("", [f"reviewer/{BOT3}"], "dashboard"))
        self.assertEqual(set(card), {"t", "st", "f", "origin", "parent", "chats", "by"})

    def test_metadata_wins_over_the_start_time(self):
        b = self.scene()
        # BOT2 started 50 s after the second run, but the first run's metadata names it.
        b.sql("update task_runs set metadata = ? where started_at = ?", (json.dumps({"worker_session_id": BOT2}),
                                                                         int(T0 + 90)))
        b.card("t_5e6f7081", "Another card", t=40)
        b.run("t_5e6f7081", "coder", None, None, start=540, metadata={"worker_session_id": BOT1})
        self.h.settings()
        self.run_ok()
        links = self.links()
        self.assertEqual(links[f"default/{CARD}"]["chats"], [f"coder/{BOT2}"])
        self.assertEqual(links["default/t_5e6f7081"]["chats"], [f"coder/{BOT1}"])

    def test_start_time_fallback_window_and_profile(self):
        h = self.h
        h.add(chat(ORIGIN, "Plan", "desktop", 0))
        for sid, t0 in (("b-early", 1000), ("b-late", 1301), ("b-close", 2040), ("b-before", 2990),
                        ("b-edge", 5300), ("b-over", 6300.5)):
            h.add(chat(sid, "Round " + sid, "kanban", t0), profile="coder")
        h.add(chat("w-other", "Other profile", "kanban", 1010), profile="writer")
        b = h.board()
        for tid, start in (("t_00000001", 1000), ("t_00000002", 1990), ("t_00000003", 2030), ("t_00000004", 3000),
                           ("t_00000005", 5000), ("t_00000006", 6000)):
            b.card(tid, "Card " + tid, t=start - 10)
            b.run(tid, "coder", None, None, start=start)
        h.settings()
        self.run_ok()
        links = self.links()
        linked = sum((c["chats"] for c in links.values()), [])
        self.assertEqual(links["default/t_00000001"]["chats"], ["coder/b-early"], "0 seconds after counts")
        self.assertEqual(links["default/t_00000005"]["chats"], ["coder/b-edge"], "exactly 300 seconds counts")
        self.assertNotIn("coder/b-over", linked, "300.5 seconds is too late")
        self.assertNotIn("coder/b-late", linked, "301 seconds is too late")
        self.assertEqual(links["default/t_00000003"]["chats"], ["coder/b-close"], "the closest run")
        self.assertEqual(links["default/t_00000004"]["chats"], [], "a chat that started before the run")
        self.assertNotIn("writer/w-other", linked, "another profile's run")

    def test_rounds_in_start_order(self):
        h = self.h
        for sid, t0 in (("z-first", 100), ("a-second", 400), ("m-third", 700)):
            h.add(chat(sid, "Round", "kanban", t0), profile="coder")
        b = h.board()
        b.card("t_a1b2c3d4", "Three rounds", t=50)
        for sid, start in (("m-third", 690), ("z-first", 90), ("a-second", 390)):
            b.run("t_a1b2c3d4", "coder", None, None, start=start, end=start + 60,
                  metadata=None if sid == "z-first" else {"worker_session_id": sid})
        h.settings()
        self.run_ok()
        order = ["coder/z-first", "coder/a-second", "coder/m-third"]
        self.assertEqual(self.links()["default/t_a1b2c3d4"]["chats"], order,
                         "by start, not by run, chat ID or how each round was found")
        rounds = self.section(self.card_page("t_a1b2c3d4"))["rounds"]
        self.assertEqual([(r["label"], r["f"]) for r in rounds],
                         [(f"coder {n}", self.catalog()[k]["f"]) for n, k in enumerate(order, 1)])

    def test_origin_from_the_message_that_names_the_card(self):
        self.scene(notify=False)
        h = self.h
        h.add(chat(LATER, "Status of my cards", "cli", 3000))
        h.add(chat("bot-in-default", "Bot round in the default profile", "kanban", 50))
        h.add(chat("one-off", "One-off run", "oneshot", 55))
        h.messages("bot-in-default", [("assistant", f"Working on {CARD}", 50)])
        h.messages("one-off", [("assistant", f"Saw {CARD}", 55)])
        h.messages(ORIGIN, [("user", "Make a card for the chart", 30), ("tool", f'{{"task_id": "{CARD}"}}', 65)])
        h.messages(LATER, [("user", f"How is {CARD} going? And {CHILD}?", 3000)])
        h.settings()
        self.run_ok()
        links = self.links()
        self.assertEqual(links[f"default/{CARD}"]["origin"], f"default/{ORIGIN}",
                         "the first chat naming it, not a bot chat or a one-off run")
        self.assertEqual(links[f"default/{CHILD}"]["origin"], f"default/{ORIGIN}",
                         "named only long after it was made: it takes its parent's chat")

    def test_no_origin_outside_the_window_or_without_timestamps(self):
        self.scene(notify=False)
        self.h.messages(ORIGIN, [("tool", f"Created {CARD}", 60 + 601)])
        self.h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["origin"], "")

    def test_origin_exactly_at_the_window_edge(self):
        self.scene(notify=False)
        self.h.messages(ORIGIN, [("tool", f"Created {CARD}", 60 + 600)])
        self.h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["origin"], f"default/{ORIGIN}", "600 seconds counts")

    def test_the_first_of_two_chats_in_the_window_wins(self):
        self.scene(notify=False)
        h = self.h
        h.add(chat("20260101_120040_aa0004", "Second chat", "cli", 40))
        h.messages("20260101_120040_aa0004", [("user", f"What about {CARD}?", 62)])
        h.messages(ORIGIN, [("tool", f"Created {CARD}", 64)])
        h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["origin"], "default/20260101_120040_aa0004",
                         "the earlier message, whichever chat it is in")

    def test_cards_made_on_the_board_or_by_a_bot_are_not_looked_for(self):
        b = self.scene(notify=False)
        b.card("t_8192a3b4", "Made by the writer bot", t=2000, created_by="writer")
        b.card("t_92a3b4c5", "Made by Hermes", t=2100, created_by="default")
        self.h.messages(ORIGIN, [("assistant", f"About {ALONE}", 1005), ("assistant", "About t_8192a3b4", 2005),
                                 ("assistant", "About t_92a3b4c5", 2105)])
        self.h.settings()
        self.run_ok()
        links = self.links()
        self.assertEqual(links[f"default/{ALONE}"]["origin"], "", "made on the board")
        self.assertEqual(links["default/t_8192a3b4"]["origin"], "", "made by a bot")
        self.assertEqual(links["default/t_92a3b4c5"]["origin"], f"default/{ORIGIN}", "made by Hermes")

    def test_card_id_must_stand_alone(self):
        self.assertEqual(LN.CARD_ID_RE.findall(f"{CARD}, ({CHILD}) x{MADE} {ALONE}0 t_12345678"),
                         [CARD, CHILD, "t_12345678"])

    def test_a_helper_chat_counts_as_its_parent(self):
        b = self.scene(notify=False)
        b.notify(CARD, HELPER, t=60)
        self.h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["origin"], f"default/{ORIGIN}")

    def test_a_gateway_subscription_is_not_a_chat(self):
        b = self.scene(notify=False)
        b.notify(CARD, "123456789", t=60, platform="telegram")
        b.notify(CARD, ORIGIN, t=61)
        self.h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["origin"], f"default/{ORIGIN}", "the first that is a chat")

    def test_two_overlapping_runs_make_no_parent(self):
        b = self.scene()
        b.card("t_6f708192", "Overlapping card", t=10)
        b.run("t_6f708192", "coder", None, None, start=150, end=250)
        self.h.settings()
        self.run_ok()
        made = self.links()[f"default/{MADE}"]
        self.assertEqual((made["parent"], made["origin"]), ("", ""), "made during two coder runs: unknown")


def rows(**tasks) -> dict:
    return {"tasks": {t: {"by": by, "by_raw": by, "c": c} for t, (by, c) in tasks.items()},
            "runs": [], "links": [], "notify": []}


def tile_cards(*ids) -> dict:
    return {f"b/{i}": {"file": f"b/{i}-x.html", "tile": {"t": i, "st": "todo", "c": 0}} for i in ids}


class BuildDirectly(unittest.TestCase):
    def test_parent_cycles_end(self):
        board = rows(t_a=("", 0), t_b=("", 0), t_c=("", 0))
        board["links"] = [("t_a", "t_b"), ("t_b", "t_a"), ("t_b", "t_c"), ("t_c", "t_c")]
        links = LN.build({"b": board}, tile_cards("t_a", "t_b", "t_c"), [], {})
        self.assertEqual({k: (v["origin"], v["parent"]) for k, v in links["cards"].items()},
                         {"b/t_a": ("", "b/t_b"), "b/t_b": ("", "b/t_a"), "b/t_c": ("", "b/t_b")})

    def test_nearest_ancestor_wins(self):
        chats = [{"k": "default/near", "src": "cli", "t": "Near", "f": "x.html"},
                 {"k": "default/far", "src": "cli", "t": "Far", "f": "y.html"}]
        board = rows(t_a=("", 0), t_b=("", 0), t_c=("", 0))
        board["links"] = [("t_a", "t_b"), ("t_b", "t_c")]
        board["notify"] = [("t_a", "far"), ("t_b", "near")]
        links = LN.build({"b": board}, tile_cards("t_a", "t_b", "t_c"), chats, {})
        self.assertEqual(links["cards"]["b/t_c"]["origin"], "default/near")
        self.assertEqual(links["own"]["b/t_c"], "")

    def test_kept_cards_take_their_last_links_checked_again(self):
        chats = [{"k": "default/o", "src": "cli"}, {"k": "coder/r1", "src": "kanban"}, {"k": "coder/r2", "src": "kanban"},
                 {"k": "default/plain", "src": "cli"}]
        prev = {"b/t_gone": {"origin": "default/o", "chats": ["coder/r1", "coder/r1", "default/plain", 5, "x/y"],
                             "parent": "b/missing", "by": ["not text"]},
                "b/t_bad": "not an object"}
        links = LN.build({}, tile_cards("t_gone", "t_bad"), chats, {}, None, prev)
        self.assertEqual(links["cards"]["b/t_gone"], {"origin": "default/o", "parent": "", "chats": ["coder/r1"],
                                                      "by": "", "t": "t_gone", "st": "todo", "f": "b/t_gone-x.html"})
        self.assertNotIn("b/t_bad", links["cards"])

    def test_a_kept_card_keeps_its_own_chat_from_its_state_entry(self):
        chats = [{"k": "default/own", "src": "cli"}, {"k": "default/inherited", "src": "cli"}]
        cards = tile_cards("t_parent", "t_child", "t_gone_chat", "t_old_entry")
        cards["b/t_child"]["own"] = "default/own"
        cards["b/t_gone_chat"]["own"] = "default/deleted-chat"
        prev = {k: {"origin": "default/inherited", "parent": "b/t_parent", "chats": []} for k in cards}
        links = LN.build({}, cards, chats, {}, None, prev)
        self.assertEqual(links["own"]["b/t_child"], "default/own", "not dropped because the card has a parent")
        self.assertEqual(links["own"]["b/t_gone_chat"], "", "a chat no longer listed")
        self.assertEqual(links["own"]["b/t_old_entry"], "", "no saved own: a card with a parent took its chat")

    def test_windows_merge_where_they_overlap(self):
        self.assertEqual(LN.windows([5000, 0, 1000, 1500]), [(-600, 2100), (4400, 5600)])
        self.assertEqual(LN.windows([0, 1200]), [(-600, 1800)], "windows that touch are read once")
        self.assertEqual(LN.windows([]), [])

    def test_mentions_read_in_batches_of_windows(self):
        times = {f"t_{i:08x}": [T0 + i * 5000] for i in range(2 * LN.WINDOWS_PER_QUERY + 3)}
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            con = sqlite3.connect(db)
            con.execute("create table sessions (id text, source text, parent_session_id text)")
            con.execute("create table messages (session_id text, content text, timestamp real)")
            con.executemany("insert into sessions values (?, ?, NULL)", [("chat", "cli"), ("early", "cli"),
                                                                         ("bot", "kanban")])
            for tid, (c,) in times.items():
                con.execute("insert into messages values ('chat', ?, ?)", (f"Created {tid}", c + 600))
                con.execute("insert into messages values ('early', ?, ?)", (f"Planned {tid}", c - 601))
                con.execute("insert into messages values ('bot', ?, ?)", (f"Working on {tid}", c))
            con.commit()
            con.close()
            found = LN.read_mentions(db, times, LN.read_sessions(db))
        self.assertEqual(found, {tid: (c + 600, "chat") for tid, (c,) in times.items()})

    def test_damaged_metadata(self):
        import logbook_kanban as K
        for meta in ("{not json", "[1, 2]", '"text"', '{"worker_session_id": 5}', '{"worker_session_id": " "}',
                     "[" * 100000, None, b"\xff\xfe"):
            with self.subTest(meta=str(meta)[:20]):
                self.assertIsNone(K.worker_session(meta))
        self.assertEqual(K.worker_session('{"worker_session_id": "s1", "x": 1}'), "s1")


class OlderAndDamaged(LinkCase):
    def test_older_hermes_without_the_link_tables_and_columns(self):
        h = self.h
        old = KANBAN_SCHEMA.replace("created_by TEXT, ", "").replace("metadata TEXT, ", "")
        old = old[:old.index("CREATE TABLE kanban_notify_subs")]
        b = h.board(schema=old)
        b.sql("insert into tasks (id, title, status, created_at) values (?, ?, ?, ?)", (CARD, "Build the chart",
                                                                                      "running", int(T0 + 60)))
        b.sql("insert into task_runs (task_id, profile, status, started_at) values (?, ?, ?, ?)",
              (CARD, "coder", "running", int(T0 + 90)))
        h.add(chat(ORIGIN, "Plan the weather app", "desktop", 0))
        h.add(chat(BOT1, "Build the chart", "kanban", 100), profile="coder")
        h.messages(ORIGIN, [("tool", f"Created {CARD}", 61)])
        h.settings()
        self.run_ok()
        card = self.links()[f"default/{CARD}"]
        self.assertEqual((card["origin"], card["chats"], card["by"]), (f"default/{ORIGIN}", [f"coder/{BOT1}"], ""))
        self.assertNotIn("created_by", self.log(), "link columns are never reported as missing")
        self.assertNotIn("kanban_notify_subs", self.log())

    def test_no_messages_table_or_timestamp_column(self):
        self.scene(notify=False)
        con = sqlite3.connect(self.h.root / "state.db")
        con.execute("create table messages (id integer primary key, session_id text, content text)")
        con.execute("insert into messages (session_id, content) values (?, ?)", (ORIGIN, f"Created {CARD}"))
        con.commit()
        con.close()
        self.h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["origin"], "")

    def test_damaged_metadata_in_a_run(self):
        self.scene(metadata="{not json")
        self.h.settings()
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["chats"], [f"coder/{BOT1}", f"coder/{BOT2}"],
                         "found by start time instead")

    def test_deleted_card(self):
        b = self.scene()
        self.h.settings()
        self.run_ok()
        b.delete(CARD)
        b.sql("delete from task_runs where task_id = ?", (CARD,))  # Hermes deletes a card's runs with it
        self.run_ok()
        self.assertNotIn(f"default/{CARD}", self.links())
        self.assertFalse({f"coder/{BOT1}", f"coder/{BOT2}"} & set(self.catalog()), "its bot chats went with it")
        self.assertEqual(self.links()[f"default/{CHILD}"]["origin"], "", "its child lost the chat it came from")

    def test_deleted_card_kept(self):
        b = self.scene()
        uid = json.loads(self.h.settings(keep_deleted_chats=True).read_text("utf-8"))["device_uid"]
        self.run_ok()
        b.delete(CARD)  # runs left behind count too
        self.h.settings(keep_deleted_chats=True, device_uid=uid)
        self.run_ok()
        card = self.links()[f"default/{CARD}"]
        self.assertEqual((card["origin"], card["chats"]), (f"default/{ORIGIN}", [f"coder/{BOT1}", f"coder/{BOT2}"]))
        b.sql("delete from task_runs where task_id = ?", (CARD,))
        self.run_ok()
        self.assertEqual(self.links()[f"default/{CARD}"]["chats"], [f"coder/{BOT1}", f"coder/{BOT2}"],
                         "kept from the last links.js")

    def test_unreadable_board_keeps_its_links(self):
        b = self.scene()
        self.h.settings()
        self.run_ok()
        before = self.links()
        b.db.write_bytes(b"not a database" * 100)
        self.assertEqual(self.h.run(), 3)
        self.assertEqual(self.links(), before)
        self.assertEqual(self.section(self.chat_page(f"coder/{BOT1}"))["bot"]["label"], "coder 1")

    def test_own_chat_and_parent_card_survive_an_unreadable_board(self):
        b = self.scene()
        self.h.add(chat(LATER, "Tests for the chart", "cli", 65))
        b.notify(CHILD, LATER, t=70)
        self.h.settings()
        self.run_ok()
        page = self.card_page(CHILD)
        self.assertEqual((self.section(page)["from"]["t"], self.links()[f"default/{CHILD}"]["parent"]),
                         ("Tests for the chart", f"default/{CARD}"))
        state = json.loads((self.h.root / "hermes-logbook" / "state.json").read_text("utf-8"))
        self.assertEqual(state["cards"][f"default/{CHILD}"]["own"], f"default/{LATER}")
        before = sha(page)
        b.db.write_bytes(b"not a database" * 100)
        self.assertEqual(self.h.run(), 3)
        self.assertEqual(sha(page), before, "still started from its own chat, so not written again")

    def test_excluded_profile_and_source(self):
        for extra in ({"profiles": ["default"]}, {"exclude_sources": ["kanban"]}):
            with self.subTest(**extra):
                self.tearDown()
                self.setUp()
                self.scene()
                self.h.settings(**extra)
                self.run_ok()
                self.assertEqual(self.links()[f"default/{CARD}"]["chats"], [])
                self.assertNotIn(f"coder/{BOT1}", self.catalog())

    def test_default_profile_not_archived(self):
        self.scene()
        self.h.settings(profiles=["coder", "reviewer"])
        self.run_ok()
        card = self.links()[f"default/{CARD}"]
        self.assertEqual((card["origin"], card["chats"]), ("", [f"coder/{BOT1}", f"coder/{BOT2}"]))

    def test_kanban_off(self):
        self.scene()
        uid = json.loads(self.h.settings().read_text("utf-8"))["device_uid"]
        self.run_ok()
        self.assertIn("cards", self.section(self.chat_page(f"default/{ORIGIN}")))
        self.h.settings(kanban=False, device_uid=uid)
        self.run_ok()
        self.assertFalse((self.device() / "contents" / "data" / "links.js").exists())
        self.assertEqual(self.section(self.chat_page(f"default/{ORIGIN}")),
                         {"helpers": [{"t": "Look up chart libraries", "f": self.catalog()[f"default/{HELPER}"]["f"]}]},
                         "helper chats stay, cards go")
        self.assertIsNone(self.section(self.chat_page(f"coder/{BOT1}")))

    def test_databases_are_only_read(self):
        b = self.scene(notify=False)
        add_orphans(self.h, b)
        self.h.messages(ORIGIN, [("tool", f"Created {CARD}", 61)])
        named = self.h.board("ops", name="Ops")
        archived = FakeBoard(self.h.root / "kanban" / "boards" / "_archived" / "old-1767300000" / "kanban.db")
        dbs = [b.db, named.db, archived.db, self.h.root / "state.db", self.h.root / "profiles" / "coder" / "state.db",
               self.h.root / "profiles" / "researcher" / "state.db"]
        before = [sha(p) for p in dbs]
        self.h.settings()
        self.run_ok()
        self.run_ok()
        self.assertNotIn("researcher/r-old", self.catalog(), "the second run read the boards for removals")
        self.assertEqual([sha(p) for p in dbs], before)
        self.assertEqual(sorted(p.name for p in self.h.root.glob("*.db*")), ["kanban.db", "state.db"])
        for db in dbs[1:3]:
            self.assertEqual(sorted(p.name for p in db.parent.iterdir() if p.name.startswith("kanban.db")),
                             ["kanban.db"], "nothing made next to a board")


def add_orphans(h, b):
    """Bot chats whose card is gone, and some that only look like it. Their bot profile has no runs."""
    for sid, title, t0 in (("r-old", "Old research", 1000), ("r-kept", "Kept research", 2000),
                           ("r-kept-2", "Kept research #2", 2100), ("r-cut", "Write the long report a…", 3000)):
        h.add(chat(sid, title, "kanban", t0), profile="researcher")
    h.add(chat("x-cli", "Lonely notes", "cli", 3100))
    b.card("t_d1e2f3a4", "Old research", t=1360, created_by="dashboard")  # made after its namesake chat began
    b.card("t_e2f3a4b5", "Kept research", t=1500, created_by="dashboard")
    b.card("t_f3a4b5c6", "Write the long report about the forecast", t=2500, created_by="dashboard")
    # Runs that name their chat, before and after all of them, so the title rule judges every one.
    b.run(CHILD, "writer", "completed", None, start=950, end=960, metadata={"worker_session_id": "w-elsewhere"})
    b.run(CHILD, "writer", "completed", None, start=3500, end=3510, metadata={"worker_session_id": "w-later"})


class DeletedCards(LinkCase):
    """Hermes deletes a card with its runs but keeps its bot chats; without --keep-deleted they go too."""

    def search_keys(self) -> set:
        return set(R.parse_data_js((self.device() / "contents" / "data" / "search.js").read_text("utf-8")))

    def test_base_titles(self):
        self.assertEqual(LN.base_title("Build the chart #12"), ("Build the chart", False))
        self.assertEqual(LN.base_title("Write the long re… #2"), ("Write the long re", True))
        self.assertEqual(LN.base_title("  Plain   title "), ("Plain title", False))

    def test_the_rule_on_its_own(self):
        census = {"slugs": {"b"}, "tasks": {"b/t_1": {"title": "Later card", "c": T0 + 100},
                                            "b/t_2": {"title": "Earlier card", "c": T0},
                                            "b/t_3": {"title": "Same moment", "c": T0 + 50}},
                  "runs": [("b/t_2", {"profile": "coder", "start": T0 + 500, "end": T0 + 520, "ws": "linked"})],
                  "first": T0, "last": T0 + 1000}
        sessions = [{"key": f"coder/{sid}", "id": sid, "title": title, "source": src, "started_at": T0 + t}
                    for sid, title, src, t in (("later", "Later card", "kanban", 50),
                                               ("earlier", "Earlier card", "kanban", 50),
                                               ("same", "Same moment", "kanban", 50),
                                               ("linked", "Some other title", "kanban", 510),
                                               ("remembered", "Earlier card #2", "kanban", 60),
                                               ("cli", "Nothing like it", "cli", 50),
                                               ("untitled", "", "kanban", 50))]
        prev = {"b/t_gone": {"rounds": ["coder/remembered", "coder/not-a-chat", "coder/linked"]},
                "other/t_x": {"rounds": ["coder/cli"]}}
        self.assertEqual(LN.deleted_card_rounds(census, sessions, prev), {"coder/later", "coder/remembered"})

    def test_an_older_bot_chat_counts_by_title_and_time(self):
        add_orphans(self.h, self.scene())
        self.h.settings()
        self.run_ok()
        self.assertIn("researcher/r-old", self.catalog(), "the first run has no state yet, so it removes nothing")
        page = self.chat_page("researcher/r-old")
        self.run_ok()
        cat = self.catalog()
        self.assertNotIn("researcher/r-old", cat, "its only card of that title was made after it started")
        self.assertFalse(page.exists())
        self.assertNotIn("researcher/r-old", self.search_keys())
        for key in ("researcher/r-kept", "researcher/r-kept-2", "researcher/r-cut", "default/x-cli"):
            self.assertIn(key, cat)
        self.assertIn(LN.REMOVED.format(1), self.log())
        self.run_ok()
        self.assertEqual(self.log().count(LN.REMOVED.format(1)), 1, "said once, not on every run")

    def test_rounds_of_a_card_deleted_now_go_with_it(self):
        b = self.scene()
        b.card("t_c1d2e3f4", "Build the chart", t=10, created_by="dashboard")  # so the title rule alone keeps them
        shot = self.h.root / "profiles" / "coder" / "images" / "shot.png"
        shot.parent.mkdir(parents=True)
        shot.write_bytes(PNG_1X1)
        self.h.add(chat(BOT1, "Build the chart", "kanban", 100, text=f"Look\n\n[Image attached at: {shot}]"),
                   profile="coder")
        self.h.settings()
        self.run_ok()
        self.run_ok()
        state = json.loads((self.h.root / "hermes-logbook" / "state.json").read_text("utf-8"))
        self.assertEqual(state["cards"][f"default/{CARD}"]["rounds"], [f"coder/{BOT1}", f"coder/{BOT2}"])
        pages = [self.chat_page(f"coder/{BOT1}"), self.chat_page(f"coder/{BOT2}")]
        media = self.device() / "contents" / "media"
        self.assertEqual(len(list(media.glob("img-*"))), 1)
        b.delete(CARD)
        b.sql("delete from task_runs where task_id = ?", (CARD,))  # Hermes deletes both with the card
        b.sql("delete from kanban_notify_subs where task_id = ?", (CARD,))
        self.run_ok()
        self.assertFalse(any(p.exists() for p in pages))
        self.assertEqual(list(media.glob("img-*")), [], "their screenshot copies go the usual way")
        self.assertFalse({f"coder/{BOT1}", f"coder/{BOT2}"} & (set(self.catalog()) | self.search_keys()))
        last = self.log().splitlines()[-1]
        self.assertIn(LN.REMOVED.format(2), self.log())
        self.assertIn(" removed=4 ", last, "two pages, one copy and the card's page")
        self.run_ok()
        self.assertFalse({f"coder/{BOT1}", f"coder/{BOT2}"} & set(self.catalog()),
                         "they stay gone, though the card's state entry is gone and a card with their title is not")
        self.assertFalse(any(p.exists() for p in pages))
        state = self.h.root / "hermes-logbook" / "state.json"
        self.assertEqual(json.loads(state.read_text("utf-8"))["removed_rounds"], [f"coder/{BOT1}", f"coder/{BOT2}"])
        self.h.remove(BOT1, profile="coder")
        self.run_ok()
        self.assertEqual(json.loads(state.read_text("utf-8"))["removed_rounds"], [f"coder/{BOT2}"],
                         "forgotten once Hermes no longer has the chat")

    def test_nothing_is_removed_when_unsure(self):
        def corrupt_board(h):
            (h.root / "kanban.db").write_bytes(b"not a database" * 100)

        def damage_state(h):
            (h.root / "hermes-logbook" / "state.json").write_text("not json", encoding="utf-8")

        def damage_a_chat_entry(h):
            p = h.root / "hermes-logbook" / "state.json"
            data = json.loads(p.read_text("utf-8"))
            data["chats"][f"default/{ORIGIN}"]["file"] = "../elsewhere.html"
            p.write_text(json.dumps(data), encoding="utf-8")

        def damage_a_card_entry(h):
            p = h.root / "hermes-logbook" / "state.json"
            data = json.loads(p.read_text("utf-8"))
            data["cards"][f"default/{CARD}"]["file"] = "../elsewhere.html"
            p.write_text(json.dumps(data), encoding="utf-8")

        def corrupt_a_named_board(h):
            h.board("ops", name="Ops").db.write_bytes(b"not a database" * 100)
        cases = {"unreadable board": (corrupt_board, {}), "unreadable named board": (corrupt_a_named_board, {}),
                 "Kanban off": (None, {"kanban": False}), "unreadable state.json": (damage_state, {}),
                 "damaged chat entry": (damage_a_chat_entry, {}), "damaged card entry": (damage_a_card_entry, {}),
                 "keep_deleted on": (None, {"keep_deleted_chats": True})}
        for name, (act, extra) in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                add_orphans(self.h, self.scene())
                uid = json.loads(self.h.settings().read_text("utf-8"))["device_uid"]
                self.run_ok()
                if act:
                    act(self.h)
                self.h.settings(device_uid=uid, **extra)
                self.h.run()
                self.assertIn("researcher/r-old", self.catalog())
                self.assertNotIn("removed with their cards", self.log())

    def test_nothing_is_removed_when_a_board_lacks_what_it_needs(self):
        notify = KANBAN_SCHEMA.index("CREATE TABLE kanban_notify_subs")
        broken = (KANBAN_SCHEMA[:notify] + "CREATE TABLE gone_table (x); CREATE VIEW kanban_notify_subs AS "
                  "SELECT x AS task_id, x AS chat_id, x AS created_at FROM gone_table; DROP TABLE gone_table;")
        cases = {"no metadata column on runs": KANBAN_SCHEMA.replace("metadata TEXT, ", ""),
                 "no end column on runs": KANBAN_SCHEMA.replace("ended_at INTEGER,", ""),
                 "no subscriptions table": KANBAN_SCHEMA[:notify], "subscriptions unreadable": broken,
                 "all there": KANBAN_SCHEMA}
        for name, schema in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                add_orphans(self.h, self.scene())
                self.h.board("ops", name="Ops", schema=schema)
                self.h.settings()
                self.run_ok()
                self.run_ok()
                self.assertEqual("researcher/r-old" in self.catalog(), name != "all there")

    def test_nothing_is_removed_when_no_run_names_its_chat(self):
        for name in ("empty board", "runs without a chat"):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                h = self.h
                h.add(chat(ORIGIN, "Plan the weather app", "desktop", 0))
                h.add(chat("r-old", "Old research", "kanban", 1000), profile="researcher")
                h.add(chat("r-other", "Other research", "kanban", 1100), profile="researcher")
                b = h.board()
                if name == "runs without a chat":
                    b.card("t_d1e2f3a4", "Old research", t=1360)
                    b.run("t_d1e2f3a4", "coder", "done", None, start=900, end=950)
                    b.run("t_d1e2f3a4", "coder", "done", None, start=1400, end=1450)
                h.settings()
                self.run_ok()
                self.run_ok()
                self.assertTrue({"researcher/r-old", "researcher/r-other"} <= set(self.catalog()))
                self.assertIn(" removed=0 ", self.log().splitlines()[-1])

    def test_nothing_is_removed_while_hermes_keeps_its_boards_elsewhere(self):
        elsewhere = {"HERMES_KANBAN_HOME elsewhere": lambda h: {"HERMES_KANBAN_HOME": str(h.root.parent / "boards")},
                     "HERMES_KANBAN_DB elsewhere": lambda h: {"HERMES_KANBAN_DB": str(h.root.parent / "other.db")},
                     "HERMES_KANBAN_DB on a board read here": lambda h: {"HERMES_KANBAN_DB": str(h.root / "kanban.db")}}
        for name, env in elsewhere.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                add_orphans(self.h, self.scene())
                self.h.settings()
                self.run_ok()
                self.assertEqual(self.h.run(env=env(self.h)), 0)
                self.assertEqual("researcher/r-old" in self.catalog(), "elsewhere" in name)

    def test_the_title_rule_only_judges_chats_within_the_runs_that_name_theirs(self):
        add_orphans(self.h, self.scene())
        self.h.add(chat("r-llm-title", "Kanban task t_1a2b3c4d", "kanban", 50), profile="researcher")
        self.h.add(chat("r-late", "Late orphan", "kanban", 9000), profile="researcher")
        self.h.settings()
        self.run_ok()
        self.run_ok()
        cat = self.catalog()
        self.assertIn("researcher/r-llm-title", cat, "older than every run that names its chat")
        self.assertIn("researcher/r-late", cat, "newer than every run that names its chat")
        self.assertNotIn("researcher/r-old", cat, "inside: judged by its title")

    def test_archived_boards_still_hold_their_cards(self):
        for layout in ("moved, marker left", "moved, no marker"):
            with self.subTest(layout):
                self.tearDown()
                self.setUp()
                add_orphans(self.h, self.scene())
                ops = self.h.board("ops", name="Ops")
                ops.card("t_0a0b0c0d", "Ops work", t=1100, created_by="dashboard")
                self.h.add(chat("ops-round", "Ops round", "kanban", 1210), profile="opsbot")
                ops.run("t_0a0b0c0d", "opsbot", "completed", None, start=1200, end=1300,
                        metadata={"worker_session_id": "ops-round"})
                self.h.settings()
                self.run_ok()
                self.run_ok()
                boards = self.h.root / "kanban" / "boards"
                (boards / "_archived").mkdir()
                (boards / "ops").rename(boards / "_archived" / "ops-1767300000")
                if layout == "moved, marker left":
                    (boards / "ops").mkdir()
                    (boards / "ops" / "board.json").write_text(json.dumps({"name": "Ops", "archived": True}),
                                                               encoding="utf-8")
                self.h.add(chat("r-new", "New orphan", "kanban", 1250), profile="researcher")
                self.run_ok()
                cat = self.catalog()
                self.assertIn("opsbot/ops-round", cat, "its card is on the archived board")
                self.assertNotIn("researcher/r-new", cat, "and the rule still runs")

    def test_remembered_rounds_go_only_when_their_board_was_read(self):
        b = self.scene()
        add_orphans(self.h, b)
        b.card("t_1b2c3d4e", "Ops round", t=1000, created_by="dashboard")  # so the title rule alone keeps it
        ops = self.h.board("ops", name="Ops")
        ops.card("t_0a0b0c0d", "Ops work", t=1100, created_by="dashboard")
        self.h.add(chat("ops-round", "Ops round", "kanban", 1210), profile="opsbot")
        ops.run("t_0a0b0c0d", "opsbot", "completed", None, start=1200, end=1300,
                metadata={"worker_session_id": "ops-round"})
        self.h.settings()
        self.run_ok()
        self.run_ok()
        shutil.rmtree(self.h.root / "kanban" / "boards" / "ops")
        self.run_ok()
        self.assertIn("opsbot/ops-round", self.catalog(), "its board is gone, not read: nothing to tell from")

    def test_a_card_made_at_an_unknown_time_keeps_its_namesakes(self):
        b = self.scene()
        add_orphans(self.h, b)
        b.card("t_2c3d4e5f", "Mystery", t=0, created_by="dashboard")
        b.sql("update tasks set created_at = 'soon' where id = 't_2c3d4e5f'")
        self.h.add(chat("r-mystery", "Mystery", "kanban", 1500), profile="researcher")
        self.h.settings()
        self.run_ok()
        self.run_ok()
        self.assertIn("researcher/r-mystery", self.catalog())

    def live_card(self):
        """A card whose first round names its chat (coder, 100-200 s), and a later run that names its chat on
        another card (reviewer, 5000 s), so the title rule judges chats in between."""
        h = self.h
        h.add(chat(ORIGIN, "Plan the weather app", "desktop", 0))
        b = h.board()
        b.card("t_0000000a", "Write the parser", t=10, created_by="default")
        h.add(chat("c-first", "Write the parser", "kanban", 110), profile="coder")
        b.run("t_0000000a", "coder", "completed", None, start=100, end=200, metadata={"worker_session_id": "c-first"})
        b.card("t_0000000b", "Review the docs", t=20, created_by="default")
        b.run("t_0000000b", "reviewer", "completed", None, start=5000, end=5100, metadata={"worker_session_id": "r-x"})
        return b

    def run_twice(self):
        self.h.settings()
        self.run_ok()
        self.run_ok()
        return self.catalog()

    def test_a_continuation_of_a_live_cards_chat_stays(self):
        b = self.live_card()
        self.h.add(chat("c-cont", "Write the parser", "kanban", 1000), profile="coder", parent_session_id="c-first")
        self.h.add(chat("c-cont-2", "Write the parser", "kanban", 2000), profile="coder", parent_session_id="c-cont")
        b.update("t_0000000a", title="Parser, renamed")  # so the title rule alone would remove them
        cat = self.run_twice()
        self.assertIn("coder/c-cont", cat, "it continues a chat linked to a live card")
        self.assertIn("coder/c-cont-2", cat, "through a chain of continuations")
        self.assertIn(" removed=0 ", self.log().splitlines()[-1])

    def test_a_loop_of_parents_ends(self):
        self.live_card()
        self.h.add(chat("loop-a", "Lost round", "kanban", 1500), profile="coder", parent_session_id="loop-b")
        self.h.add(chat("loop-b", "Lost round", "kanban", 1600), profile="coder", parent_session_id="loop-a")
        cat = self.run_twice()
        self.assertFalse({"coder/loop-a", "coder/loop-b"} & set(cat), "judged by their title as usual")

    def test_chats_of_runs_that_name_none_stay(self):
        b = self.live_card()
        b.card("t_0000000c", "Fix the crash", t=300, created_by="default")
        b.run("t_0000000c", "coder", "crashed", None, start=400, end=900)  # Hermes names no chat for a crash
        self.h.add(chat("c-crash", "Fix the crash", "kanban", 800), profile="coder")  # 400 s after the claim
        self.h.add(chat("c-id", "Kanban task t_0000000c", "kanban", 3000), profile="coder")
        b.update("t_0000000c", title="Crash fixed another way")
        cat = self.run_twice()
        self.assertIn("coder/c-crash", cat, "it started while a run of its profile was open")
        self.assertIn("coder/c-id", cat, "its title names a card on the board")
        self.assertIn(" removed=0 ", self.log().splitlines()[-1])

    def test_a_chat_during_a_run_still_open_stays(self):
        b = self.live_card()
        b.card("t_0000000d", "Long job", t=2400, created_by="default")
        b.run("t_0000000d", "coder", None, None, start=2500, status="running")
        b.run("t_0000000d", None, "crashed", None, start=3900, end=4100)
        self.h.add(chat("c-long", "Something else", "kanban", 3000), profile="coder")
        self.h.add(chat("w-other", "Another bot's round", "kanban", 3000), profile="writer")
        self.h.add(chat("w-late", "Another late round", "kanban", 4000), profile="writer")
        cat = self.run_twice()
        self.assertIn("coder/c-long", cat, "the run has not ended")
        self.assertNotIn("writer/w-other", cat, "a run of another profile does not cover it")
        self.assertIn("writer/w-late", cat, "a run without a profile could be any bot's")

    def test_a_title_naming_a_card_on_the_boards_keeps_the_chat(self):
        self.live_card()
        self.h.add(chat("c-named", "Kanban task t_0000000b", "kanban", 3000), profile="coder")
        self.h.add(chat("c-unknown", "Kanban task t_0000000f", "kanban", 3100), profile="coder")
        cat = self.run_twice()
        self.assertIn("coder/c-named", cat)
        self.assertNotIn("coder/c-unknown", cat, "no card with that ID is on a board")

    def test_state_from_the_previous_version_loads(self):
        add_orphans(self.h, self.scene())
        self.h.settings()
        self.run_ok()
        state = self.h.root / "hermes-logbook" / "state.json"
        for value in (None, "not a list", [5, None, "default/x"]):
            with self.subTest(value=value):
                data = json.loads(state.read_text("utf-8"))
                data.pop("removed_rounds", None)
                if value is not None:
                    data["removed_rounds"] = value
                state.write_text(json.dumps(data), encoding="utf-8")
                self.run_ok()
                self.assertEqual(json.loads(state.read_text("utf-8"))["removed_rounds"], ["researcher/r-old"])

    def test_with_keep_deleted_they_stay(self):
        b = self.scene()
        add_orphans(self.h, b)
        uid = json.loads(self.h.settings(keep_deleted_chats=True).read_text("utf-8"))["device_uid"]
        self.run_ok()
        self.run_ok()
        b.delete(CARD)
        b.sql("delete from task_runs where task_id = ?", (CARD,))
        self.h.settings(keep_deleted_chats=True, device_uid=uid)
        self.run_ok()
        section = self.section(self.card_page(CARD))
        self.assertEqual((section.get("deleted"), [r["label"] for r in section["rounds"]]),
                         (True, ["coder 1", "coder 2"]), "the kept card page keeps its rounds, marked deleted")
        self.assertIn(f"coder/{BOT1}", self.catalog())
        gone = R.parse_data_js((self.device() / "contents" / "data" / "links.js").read_text("utf-8"))["gone"]
        self.assertEqual(gone, ["researcher/r-old"], "an older one stays as a title row, marked")
        self.assertNotIn("deleted", self.section(self.card_page(CHILD)), "only the deleted card is marked")
        boxes = {c["t"]: c for c in self.section(self.chat_page(f"default/{ORIGIN}"))["cards"]}
        self.assertEqual({t: c.get("del") for t, c in boxes.items()}, {"Build the chart": True},
                         "its box in the chat that started it is marked too")
        self.assertIs(self.links()[f"default/{CARD}"].get("del"), True)


class Pages(LinkCase):
    def test_sections_on_each_page(self):
        self.scene()
        self.h.settings()
        self.run_ok()
        cat = self.catalog()
        f = {k: c["f"] for k, c in cat.items()}
        card_f = {t: self.links()[f"default/{t}"]["f"] for t in (CARD, CHILD, MADE, ALONE)}
        origin = self.section(self.chat_page(f"default/{ORIGIN}"))
        self.assertEqual([c["t"] for c in origin["cards"]], ["Build the chart", "Write chart tests",
                                                             "Fix the chart colours"], "oldest card first")
        self.assertEqual(list(self.links()), [f"default/{t}" for t in (CARD, CHILD, MADE, ALONE)],
                         "links.js in the same order, which INDEX.html keeps")
        self.assertEqual([(r["label"], r["f"]) for r in origin["cards"][0]["rounds"]],
                         [("coder 1", f[f"coder/{BOT1}"]), ("coder 2", f[f"coder/{BOT2}"])])
        self.assertEqual(origin["cards"][0]["rounds"][0]["ts"], R.local_time(T0 + 100), "start time, not message count")
        self.assertEqual(origin["helpers"], [{"t": "Look up chart libraries", "f": f[f"default/{HELPER}"]}])
        self.assertEqual(self.section(self.chat_page(f"coder/{BOT2}")),
                         {"bot": {"label": "coder 2", "card": {"t": "Build the chart", "f": card_f[CARD]},
                                  "from": {"t": "Plan the weather app", "f": f[f"default/{ORIGIN}"]}, "by": "default"}})
        self.assertEqual(self.section(self.chat_page(f"reviewer/{BOT3}"))["bot"]["from"], None)
        card = self.section(self.card_page(CARD))
        self.assertEqual((card["from"], card["parent"], [r["label"] for r in card["rounds"]]),
                         ({"t": "Plan the weather app", "f": f[f"default/{ORIGIN}"]}, None, ["coder 1", "coder 2"]))
        child = self.section(self.card_page(CHILD))
        self.assertEqual((child["from"], child["parent"], child["rounds"]),
                         (None, {"t": "Build the chart", "f": card_f[CARD]}, []))
        alone = self.section(self.card_page(ALONE))
        self.assertEqual((alone["from"], alone["parent"], alone["by"]), (None, None, "dashboard"))
        self.assertIsNone(self.section(self.chat_page(f"default/{HELPER}")))

    def test_helpers_of_helpers_are_listed_under_the_top_chat(self):
        self.scene()
        self.h.add(chat("20260101_120300_aa0005", "Read the uPlot docs", "subagent", 180), parent_session_id=HELPER)
        self.h.settings()
        self.run_ok()
        f = {k: c["f"] for k, c in self.catalog().items()}
        self.assertEqual(self.section(self.chat_page(f"default/{ORIGIN}"))["helpers"],
                         [{"t": "Look up chart libraries", "f": f[f"default/{HELPER}"]},
                          {"t": "Read the uPlot docs", "f": f["default/" + "20260101_120300_aa0005"]}])
        self.assertIsNone(self.section(self.chat_page(f"default/{HELPER}")), "as INDEX.html folds them")

    def test_pages_are_written_again_only_when_their_links_change(self):
        b = self.scene()
        self.h.settings()
        self.run_ok()
        pages = sorted((self.device() / "contents").rglob("*.html"))

        def stamps():
            return {p.name: p.stat().st_mtime_ns for p in pages}
        first = stamps()
        self.run_ok()
        self.assertEqual(stamps(), first, "nothing changed: nothing written")
        self.run_ok("--full")
        cards = [p.name for p in pages if "cards" in p.parts]
        self.assertEqual({k: first[k] for k in cards}, {k: v for k, v in stamps().items() if k in cards},
                         "a rebuilt card page gets the same bytes")
        before = stamps()
        b.update(CARD, status="done")
        self.run_ok()
        changed = {k for k, v in stamps().items() if v != before[k]}
        self.assertEqual(changed, {self.chat_page(f"default/{ORIGIN}").name, self.card_page(CARD).name},
                         "the status shows on the card and in the chat that started it, not on its bot chats")
        self.assertEqual(self.section(self.chat_page(f"default/{ORIGIN}"))["cards"][0]["st"], "done")

    def test_a_new_round_reaches_the_pages(self):
        b = self.scene()
        self.h.settings()
        self.run_ok()
        bot1 = sha(self.chat_page(f"coder/{BOT1}"))
        self.h.add(chat("20260101_124000_bb0004", "Build the chart #3", "kanban", 2400), profile="coder")
        b.run(CARD, "coder", None, None, start=2390, metadata={"worker_session_id": "20260101_124000_bb0004"})
        self.run_ok()
        self.assertEqual([r["label"] for r in self.section(self.card_page(CARD))["rounds"]],
                         ["coder 1", "coder 2", "coder 3"])
        self.assertEqual(len(self.section(self.chat_page(f"default/{ORIGIN}"))["cards"][0]["rounds"]), 3)
        self.assertEqual(sha(self.chat_page(f"coder/{BOT1}")), bot1)

    def test_links_js_holds_no_message_text_and_masked_titles(self):
        b = self.scene()
        b.card("t_7081a2b3", f"Rotate {FAKE_OPENAI_KEY} today", t=5)
        self.h.settings()
        self.run_ok()
        text = (self.device() / "contents" / "data" / "links.js").read_text("utf-8")
        self.assertNotIn(FAKE_OPENAI_KEY, text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn("Working on it", text)
        self.assertNotIn("Done.", text)
        self.assertEqual(R.parse_data_js(text)["device"], "TestBox")

    def test_lost_state_writes_each_section_again(self):
        self.scene()
        self.h.settings()
        self.run_ok()
        state = self.h.root / "hermes-logbook" / "state.json"
        data = json.loads(state.read_text("utf-8"))
        for v in data["chats"].values():
            v["lk"] = 5  # damaged
        state.write_text(json.dumps(data), encoding="utf-8")
        self.run_ok()
        self.assertEqual(self.section(self.chat_page(f"coder/{BOT1}"))["bot"]["label"], "coder 1")
        self.assertTrue(all(isinstance(v.get("lk"), str) for v in json.loads(state.read_text("utf-8"))["chats"].values()))


# A chat or card page's script in node with the elements it uses; prints what it put into #main.
PAGE_HARNESS = r"""
const vm=require('vm');
const [script,data]=JSON.parse(require('fs').readFileSync(0,'utf8'));
const els={};
const el=id=>els[id]||(els[id]={id,innerHTML:'',textContent:'',href:'',getAttribute:()=>'INDEX.html'});
el('data').textContent=data;
const ctx={document:{getElementById:el,title:'',querySelectorAll:()=>[],querySelector:()=>({offsetHeight:0}),
  documentElement:{style:{}}},getComputedStyle:()=>({position:'static'}),addEventListener(){},location:{hash:''}};
vm.createContext(ctx);
vm.runInContext(script,ctx);
console.log(JSON.stringify({main:el('main').innerHTML,heading:el('t').textContent}));
"""


def run_page_script(page: str) -> dict:
    script = re.search(r"<script>(.*?)</script></body>", page, re.S).group(1)
    data = re.search(r'<script id="data" type="application/json">(.*?)</script>', page, re.S).group(1)
    r = subprocess.run([NODE, "-e", PAGE_HARNESS], input=json.dumps([script, data]), capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


CHAT = {"title": "A chat", "device": "Box", "profile": "default", "id": "x", "source": "cli", "model": "m",
        "started": "", "last": "", "system": "", "turns": [], "generator": "test"}
CARD_DATA = {"kind": "card", "id": "t_1", "title": "A card", "board": "B", "boardSlug": "b", "device": "Box",
             "status": "todo", "assignee": "", "created": "", "completed": "", "parents": [], "children": [],
             "body": "", "result": "", "comments": [], "runs": [], "events": [], "generator": "test"}
EVIL = '"><img src=x onerror=alert(1)>'


@unittest.skipUnless(NODE, "node is not installed")
class PageScripts(unittest.TestCase):
    def test_origin_chat_section(self):
        links = {"cards": [{"t": "Build <b>it</b>", "f": "default/t_1-build.html", "st": "running",
                            "rounds": [{"label": "coder 1", "f": "2026-01-01-build-bb0001.html", "ts": "then"},
                                       {"label": "coder 2", "f": "2026-01-01-build-2-bb0002.html", "ts": ""}]},
                           {"t": "Odd", "f": "../../x.html", "st": EVIL, "rounds": []}],
                 "helpers": [{"t": "Helper", "f": "2026-01-01-helper-aa0002.html"}]}
        main = run_page_script(R.render_page(dict(CHAT, links=links)))["main"]
        self.assertIn('<details class="kw"><summary>Work started from this chat: 2 cards, 2 bot chats '
                      '\u00b7 1 helper chat</summary>', main)
        self.assertIn('<a href="cards/default/t_1-build.html">Build &lt;b&gt;it&lt;/b&gt;</a>'
                      '<span class="badge s-running">Running</span> <span class="mut">2 bot chats</span>', main)
        self.assertIn('<a href="2026-01-01-build-bb0001.html" title="then">coder 1</a>', main)
        self.assertIn('<div class="cg-h">Odd<span class="badge">&quot;&gt;&lt;img', main, "no link, no status class")
        self.assertIn('no bot chats yet', main)
        self.assertIn('<a href="2026-01-01-helper-aa0002.html">Helper</a>', main)
        self.assertNotIn("<img", main)

    def test_a_kept_deleted_cards_box(self):
        links = {"cards": [{"t": "Gone", "f": "default/t_1-gone.html", "st": "done", "rounds": [], "del": True},
                           {"t": "Here", "f": "default/t_2-here.html", "st": "done", "rounds": [], "del": "yes"}]}
        main = run_page_script(R.render_page(dict(CHAT, links=links)))["main"]
        self.assertIn('>Gone</a><span class="badge s-done">Done</span><span class="badge">deleted in Hermes</span>', main)
        self.assertIn('>Here</a><span class="badge s-done">Done</span> <span class="mut">', main, "only a real true marks it")

    def test_bot_chat_line(self):
        sec = {"bot": {"label": "coder 3", "card": {"t": "Build", "f": "default/t_1-build.html"},
                       "from": {"t": "Plan", "f": "2026-01-01-plan-aa0001.html"}, "by": "default"}}
        main = run_page_script(R.render_page(dict(CHAT, links=sec)))["main"]
        self.assertIn('<p class="kwline">Bot chat <b>coder 3</b> for the card <a href="cards/default/t_1-build.html">'
                      'Build</a>, started from the chat <a href="2026-01-01-plan-aa0001.html">Plan</a>.</p>', main)
        for by, text in (("dashboard", "(made on the board, so it is listed in the Boards tab)."),
                         ("coder", "(made by the coder bot, so it is listed in the Boards tab)."),
                         ("", "(so it is listed in the Boards tab)."), (EVIL, "made by the &quot;&gt;&lt;img")):
            sec = {"bot": {"label": "coder 1", "card": {"t": "Build", "f": "default/t_1-build.html"}, "from": None,
                           "by": by}}
            with self.subTest(by=by):
                self.assertIn(text, run_page_script(R.render_page(dict(CHAT, links=sec)))["main"])

    def test_card_page_lines(self):
        rounds = [{"label": "coder 1", "f": "2026-01-01-build-bb0001.html", "ts": "t"}]
        cases = [({"from": {"t": "Plan", "f": "2026-01-01-plan-aa0001.html"}, "parent": None, "by": "", "rounds": rounds},
                  'Started from the chat <a href="../../2026-01-01-plan-aa0001.html">Plan</a>. Bot chats for this card '
                  '(1): <span class="rounds"><a href="../../2026-01-01-build-bb0001.html" title="t">coder 1</a></span>'),
                 ({"from": None, "parent": {"t": "Parent", "f": "default/t_0-parent.html"}, "by": "coder", "rounds": []},
                  'Made from the card <a href="../default/t_0-parent.html">Parent</a>. No bot chats yet.'),
                 ({"from": None, "parent": None, "by": "dashboard", "rounds": []},
                  "No chat started this card (made on the board). No bot chats yet."),
                 ({"from": None, "parent": None, "by": "default", "rounds": []},
                  "No chat started this card (made by Hermes)."),
                 ({"from": None, "parent": None, "by": "reviewer", "rounds": []},
                  "No chat started this card (made by the reviewer bot)."),
                 ({"from": {"t": "x", "f": "../../../etc.html"}, "rounds": "no"}, "Started from the chat x.")]
        for sec, text in cases:
            with self.subTest(text=text[:30]):
                shown = run_page_script(R.render_card_page(dict(CARD_DATA, links=sec)))
                self.assertIn(text, shown["main"])
                self.assertEqual(shown["heading"], "A card", "the page script ran to the end")

    def test_pages_without_a_section_are_as_before(self):
        self.assertNotIn('class="kw', run_page_script(R.render_page(CHAT))["main"])
        self.assertNotIn('class="kw', run_page_script(R.render_card_page(CARD_DATA))["main"])


def index_files(device: Path, kinds=("catalog", "search", "boards", "cardsearch", "links")) -> dict:
    return {f"contents/data/{k}.js": (device / "contents" / "data" / f"{k}.js").read_text("utf-8")
            for k in kinds if (device / "contents" / "data" / f"{k}.js").is_file()}


def visible_rows(out: str) -> list:
    """Titles of the chat list's own rows (not the folded ones), in order."""
    body = out.split("<tbody", 1)[1]
    found = []
    for row in re.findall(r'<tr role="row"( class="cardrow")?>(.*?)</tr>', body, re.S):
        title = re.search(r'class="ttl">(?:<a [^>]*>)?([^<]*)', row[1]).group(1)
        found.append(title)
    return found


@unittest.skipUnless(NODE, "node is not installed")
class ChatList(LinkCase):
    def files(self):
        self.scene().card("t_b0c1d2e3", "Unlinked round", t=0, created_by="dashboard")  # so its rounds stay
        h = self.h
        h.add(chat("20260101_160000_cc0001", "Summarise the forecast", "oneshot", 4 * 3600))
        h.add(chat("20260101_170000_cc0002", "Summarise the forecast", "oneshot", 5 * 3600))
        h.add(chat("20260101_180000_dd0001", "Unlinked round", "kanban", 6 * 3600), profile="coder")
        h.add(chat("20260101_181000_dd0002", "Unlinked round #2", "kanban", 6 * 3600 + 600), profile="coder")
        h.add(chat(LATER, "Something else", "cli", 3 * 3600))
        h.settings()
        self.run_ok()
        return index_files(self.device())

    def test_grouped_list_flat_list_filter_boards_and_search(self):
        files = self.files()
        steps = ["0", "$('flat').checked=true;render()", "$('flat').checked=false;$('q').value='colours';render()",
                 "$('q').value='';view='boards';render()", "view='chats';$('s').value='working';render()"]
        grouped, flat, filtered, boards, found = run_index_script((self.device() / "INDEX.html").read_text("utf-8"),
                                                                  files, steps)
        out = grouped["out"]
        self.assertEqual(visible_rows(out), ["Unlinked round", "Something else", "Plan the weather app"],
                         "no row for the one-off bot runs")
        self.assertIn('<p class="mut" role="status">3 rows. 2 bot chats and 1 helper chat are folded under the chat '
                      'they came from. 1 bot chat of cards no chat started is in the <a href="#boards">Boards tab</a>, '
                      'on their card. 2 one-off bot runs are hidden: tick Show every bot chat as its own row, or '
                      'search, to see them.</p>', out)
        self.assertIn('aria-expanded="false" aria-controls="fx-1" data-n="1">3 cards \u00b7 2 bot chats \u00b7 '
                      '1 helper chat</button>', out)
        self.assertIn('<tr role="row" class="sub" id="fx-1" hidden>', out)
        self.assertIn('<span class="badge s-ready">Ready</span> <span class="mut">no bot chats yet</span>', out)
        self.assertRegex(out, r'<a href="contents/[^"]+" title="2026-01-01 \d\d:\d\d \u00b7 2 messages">coder 1</a>')
        self.assertIn('Unlinked round<span class="badge">Kanban card</span><button type="button" class="fold" '
                      'aria-expanded="false" aria-controls="fx-0" data-n="0">2 bot chats</button>', out)
        cat = self.catalog()
        older, newer = (cat[f"coder/20260101_{sid}"]["f"] for sid in ("180000_dd0001", "181000_dd0002"))
        self.assertRegex(out, f'<a href="contents/{re.escape(older)}" title="[^"]*">coder 1</a>'
                              f'<a href="contents/{re.escape(newer)}" title="[^"]*">coder 2</a>',
                         "an unlinked card title's rounds in time order")
        fold = re.search(r'<tr role="row" class="sub" id="fx-1" hidden>(.*?)</tr>', out, re.S).group(1)
        self.assertEqual(re.findall(r'<div class="cg-h"><a href="[^"]*">([^<]*)</a>', fold),
                         ["Build the chart", "Write chart tests", "Fix the chart colours"],
                         "oldest card first, as on the chat page")
        self.assertNotIn("One-off bot runs", out)
        self.assertNotIn("Summarise the forecast", out)
        self.assertIn('>Look up chart libraries</a>', out, "helper chats are listed by title")
        self.assertNotIn("Tidy the backlog", out, "a card no chat started stays in the Boards tab")
        self.assertIn('All devices (10)', grouped["chips"], "device counts as before")

        self.assertEqual(len(visible_rows(flat["out"])), 10)
        self.assertEqual(visible_rows(flat["out"]).count("Summarise the forecast"), 2, "one-off runs are listed")
        self.assertIn("Every chat is listed as its own row.", flat["out"])
        self.assertIn("continued from: Plan the weather app", flat["out"])
        self.assertNotIn('class="fold"', flat["out"])

        self.assertEqual(visible_rows(filtered["out"]), ["Plan the weather app"], "a card title inside matches")
        self.assertIn('<tr role="row" class="sub" id="fx-0">', filtered["out"], "and opens the fold")
        self.assertIn("Fix the chart colours", filtered["out"])
        self.assertNotIn("Write chart tests", filtered["out"], "only the matching cards")

        self.assertIn("unassigned &middot; created 2026-01-01 &middot; 2 bot chats &middot; from chat: Plan the "
                      "weather app</span>", boards["out"])
        self.assertIn("&middot; 1 bot chat</span>", boards["out"])

        res = found["out"]
        self.assertIn('<span class="badge">card: Build the chart \u00b7 from: Plan the weather app</span>', res)
        self.assertIn('<span class="badge">card: Tidy the backlog \u00b7 in Boards</span>', res)
        self.assertIn('<span class="badge">helper chat of: Plan the weather app</span>', res)
        self.assertEqual(res.count('<span class="badge">one-off bot run</span>'), 2, "and found by search")
        self.assertIn('<span class="badge">card: Unlinked round</span>', res)

    def test_cards_keep_the_page_order_whatever_was_active_last(self):
        b = self.scene()
        self.h.add(chat("20260101_132300_bb0005", "Write chart tests", "kanban", 5000), profile="coder")
        b.run(CHILD, "coder", None, None, start=4990, metadata={"worker_session_id": "20260101_132300_bb0005"})
        self.h.settings()
        self.run_ok()
        [shot] = run_index_script((self.device() / "INDEX.html").read_text("utf-8"), index_files(self.device()))
        listed = re.findall(r'<div class="cg-h"><a href="[^"]*">([^<]*)</a>', shot["out"])
        page = [c["t"] for c in self.section(self.chat_page(f"default/{ORIGIN}"))["cards"]]
        self.assertEqual(listed, ["Build the chart", "Write chart tests", "Fix the chart colours"])
        self.assertEqual(page, listed)

    def test_kept_bot_chats_of_deleted_cards_get_a_badge(self):
        b = self.scene()
        add_orphans(self.h, b)
        self.h.settings(keep_deleted_chats=True)
        self.run_ok()
        self.run_ok()
        [shot] = run_index_script((self.device() / "INDEX.html").read_text("utf-8"), index_files(self.device()))
        self.assertIn('Old research<span class="badge">card deleted in Hermes</span>', shot["out"])
        self.assertIn('Kept research<span class="badge">Kanban card</span>', shot["out"])
        self.assertIn('Write the long report a<span class="badge">Kanban card</span>', shot["out"],
                      "a title cut short with … is grouped without it")

    def test_a_device_with_only_one_off_runs(self):
        one = {"k": "default/one", "f": "2026-01-01-one-x.html", "t": "Quick question", "l": 100, "n": 2,
               "src": "oneshot", "p": "default"}
        files = data_files("Laptop", "Laptop", catalog=R.data_js("catalog", "Laptop", {"chats": [one]}))
        shown, typed = run_index_script(R.render_index("Laptop", ["Laptop"]), files, ["0", "$('q').value='x';render()"])
        self.assertIn("No chats to list. 1 one-off bot run is hidden:", shown["out"])
        self.assertIn("No chats match this filter. 1 one-off bot run is hidden:", typed["out"])

    def test_a_kept_deleted_card_is_marked_in_its_chats_fold(self):
        b = self.scene()
        self.h.settings(keep_deleted_chats=True)
        self.run_ok()
        b.delete(CARD)
        self.run_ok()
        [shot] = run_index_script((self.device() / "INDEX.html").read_text("utf-8"), index_files(self.device()))
        self.assertIn('>Build the chart</a><span class="badge s-running">Running</span>'
                      '<span class="badge">deleted in Hermes</span>', shot["out"])
        self.assertNotIn('>Write chart tests</a><span class="badge s-todo">Todo</span><span class="badge">deleted',
                         shot["out"])

    def test_a_helper_of_a_helper_folds_under_the_top_chat(self):
        self.scene()
        self.h.add(chat("20260101_120300_aa0005", "Read the uPlot docs", "subagent", 180), parent_session_id=HELPER)
        self.h.settings()
        self.run_ok()
        [shot] = run_index_script((self.device() / "INDEX.html").read_text("utf-8"), index_files(self.device()))
        self.assertEqual(visible_rows(shot["out"]), ["Plan the weather app"])
        self.assertIn("3 cards · 2 bot chats · 2 helper chats</button>", shot["out"])
        self.assertIn(">Read the uPlot docs</a>", shot["out"])

    def test_without_links_bot_chats_are_grouped_by_title(self):
        files = self.files()
        del files["contents/data/links.js"]
        [shot] = run_index_script((self.device() / "INDEX.html").read_text("utf-8"), files)
        rows_ = visible_rows(shot["out"])
        self.assertIn("Build the chart", rows_)
        self.assertIn("Tidy the backlog", rows_)
        self.assertEqual(rows_.count("Build the chart"), 1, "the #2 round joins its title")
        self.assertIn("1 helper chat is folded under the chat they came from.", shot["out"])

    def test_hostile_links_file_from_another_device(self):
        own = {"k": "default/own", "f": "2026-01-01-own-x.html", "t": "Own chat", "l": 900, "n": 2, "src": "cli",
               "p": "default"}
        theirs = [dict(own, k="default/plan", f="2026-01-01-plan-x.html", t="Their plan", l=800),
                  dict(own, k="default/plain", f="2026-01-01-plain-x.html", t="Plain chat", l=700),
                  dict(own, k="coder/r1", f="2026-01-01-r1-x.html", t="Round", l=600, src="kanban", p="coder"),
                  dict(own, k="coder/r2", f="2026-01-01-r2-x.html", t="Round #2", l=500, src="kanban", p="coder"),
                  dict(own, k="default/kid", f="2026-01-01-kid-x.html", t="Kid", l=400, src="subagent",
                       par="default/plan")]
        evil = {
            "__proto__": {"t": "polluted"},
            "b/t_1": {"t": "<script>alert(1)</script>", "st": EVIL, "f": "../../../../etc.html",
                      "origin": "default/plan", "chats": ["coder/r1", "default/plain", "default/own", 5, None]},
            "b/t_2": {"t": "Steals", "st": "todo", "f": "b/t_2-x.html", "origin": "coder/r2", "chats": ["coder/r1",
                                                                                                        "coder/r2"]},
            "b/t_3": {"t": "Under a helper", "origin": "default/kid", "chats": []},
            "b/t_4": None, "b/t_5": [1], "b/t_6": {"t": 5, "chats": "coder/r1", "origin": ["x"]},
        }
        files = {**data_files("Laptop", "Laptop", catalog=R.data_js("catalog", "Laptop", {"chats": [own]})),
                 **data_files("Desktop", "Laptop", catalog=R.data_js("catalog", "Desktop", {"chats": theirs}),
                              links=hand_made_data_js("links", "Desktop", R._json_for_html({"cards": evil})))}
        steps = ["0", "$('q').value='script';render()", "$('q').value='';view='boards';bdev='Desktop';render()"]
        shot, filtered, _ = run_index_script(R.render_index("Laptop", ["Laptop", "Desktop"]), files, steps)
        out = shot["out"]
        self.assertEqual(visible_rows(out), ["Own chat", "Their plan", "Plain chat"],
                         "a non-bot chat and another device's chat are never claimed")
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;<span class="badge">&quot;&gt;&lt;img', out)
        self.assertNotIn("<img", out)
        self.assertNotIn("<script>", out)
        self.assertNotIn("etc.html", out, "a card page outside the CARD_FILE rule gets no link")
        self.assertIn("1 card \u00b7 1 bot chat \u00b7 1 helper chat", out)
        self.assertIn("1 bot chat of cards no chat started is in", out, "the second round went to the Boards tab")
        self.assertNotIn("polluted", out)
        self.assertNotIn("Under a helper", out)
        self.assertEqual(visible_rows(filtered["out"]), ["Their plan"])


if __name__ == "__main__":
    unittest.main()
