"""End-to-end runs of archive.py against a fake Hermes (made-up chats only)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import (FAKE_OPENAI_KEY, PNG_1X1, SCRIPTS, T0, FakeHermes, bread_chat, close_wal_database, data_files,
                     data_url, desktop_attachment_chat, folder_link, make_png, multimodal_chat, no_hermes_on_path,
                     run_index_script, screenshot_chat, stored_attachment_chat, tricky_chat)

import archive
import logbook_common as C
import logbook_render as R
import search
import setup_device


class ArchiveCase(unittest.TestCase):
    def setUp(self):
        self.h = FakeHermes()

    def tearDown(self):
        self.h.close()

    def device_dir(self, name="TestBox") -> Path:
        return self.h.archive / name

    def catalog(self, name="TestBox") -> dict:
        return R.parse_data_js((self.device_dir(name) / "contents" / "data" / "catalog.js").read_text("utf-8"))

    def pages(self, name="TestBox") -> list:
        return sorted(p.name for p in (self.device_dir(name) / "contents").glob("*.html"))


class ArchiveRuns(ArchiveCase):
    def test_first_run_then_nothing_to_do(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 2)
        self.assertTrue((self.device_dir() / "INDEX.html").is_file())
        self.assertTrue((self.device_dir() / ".hermes-logbook.json").is_file())
        self.assertEqual(len(self.catalog()["chats"]), 2)
        before = {p: (self.device_dir() / "contents" / p).stat().st_mtime_ns for p in self.pages()}
        self.assertEqual(self.h.run(), 0)
        after = {p: (self.device_dir() / "contents" / p).stat().st_mtime_ns for p in self.pages()}
        self.assertEqual(before, after, "unchanged chats must not be rewritten")

    def test_page_names(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        [name] = self.pages()
        self.assertRegex(name, r"^2026-01-0[12]-sourdough-starter-help-bread\.html$")
        self.assertRegex(name, archive.PAGE_RE)

    def test_changed_renamed_and_deleted_chats(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings()
        self.h.run()
        self.h.update("test-chat-bread", title="Bread notes", message_count=7)
        self.h.remove("test-chat-tricky")
        self.assertEqual(self.h.run(), 0)
        names = self.pages()
        self.assertEqual(len(names), 1)
        self.assertIn("bread-notes", names[0])
        self.assertEqual([c["t"] for c in self.catalog()["chats"]], ["Bread notes"])

    def test_keep_deleted_chats(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings(keep_deleted_chats=True)
        self.h.run()
        self.h.remove("test-chat-tricky")
        self.h.run()
        self.assertEqual(len(self.pages()), 2)
        deleted = [c for c in self.catalog()["chats"] if c["del"]]
        self.assertEqual(len(deleted), 1)
        self.h.run("--full")
        self.assertEqual(len(self.pages()), 2, "a full rebuild keeps pages of deleted chats")

    def test_profiles_and_hidden_and_empty(self):
        self.h.add(bread_chat())
        self.h.add(bread_chat("test-chat-hidden"), hidden=1)
        self.h.add(bread_chat("test-chat-empty"), message_count=0)
        self.h.add(bread_chat("test-chat-work"), profile="work")
        self.h.settings()
        self.h.run()
        chats = self.catalog()["chats"]
        self.assertEqual(sorted(c["k"] for c in chats), ["default/test-chat-bread", "work/test-chat-work"])

    def test_screenshot_copied_and_shown(self):
        shot = self.h.root / "cache" / "documents" / "native" / "s1.png"
        shot.parent.mkdir(parents=True)
        shot.write_bytes(PNG_1X1)
        self.h.add(screenshot_chat(str(shot)))
        self.h.settings()
        self.h.run()
        media = [p for p in (self.device_dir() / "contents" / "media").iterdir() if p.name != archive.MEDIA_INDEX]
        self.assertEqual(len(media), 1)
        shot.unlink()  # Hermes clears its cache; the archive keeps its copy
        self.h.update("test-chat-shot", message_count=3)
        self.h.run()
        html = (self.device_dir() / "contents" / self.pages()[0]).read_text("utf-8")
        data = R.page_data_from_html(html)
        image = data["turns"][0]["user"]["images"][0]
        self.assertEqual(image["src"], f"media/{media[0].name}")
        self.assertEqual((image["w"], image["h"]), (1, 1), "the page reserves the screenshot's space")
        self.assertTrue(media[0].is_file())

    def test_screenshot_outside_cache_not_copied(self):
        outside = self.h.archive.parent / "elsewhere.png"
        outside.write_bytes(PNG_1X1)
        self.h.add(screenshot_chat(str(outside)))
        self.h.settings()
        self.h.run()
        self.assertFalse((self.device_dir() / "contents" / "media").exists())

    def test_broken_export_uses_basic_view(self):
        chat = bread_chat()
        chat["_broken"] = True
        self.h.add(chat)
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        html = (self.device_dir() / "contents" / self.pages()[0]).read_text("utf-8")
        self.assertIn("basic view", html)
        self.assertIn("default-src 'none'", html)
        self.assertTrue(self.catalog()["chats"][0]["fb"])

    def test_two_devices_cannot_share_a_name(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.settings()  # same name, new device id = another device
        self.assertEqual(self.h.run(), 1)

    def test_old_device_stops_after_take_over(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        new = FakeHermes()  # the replacement computer, writing into the same archive folder
        self.addCleanup(new.close)
        new.add(tricky_chat())
        new.settings(archive_root=str(self.h.archive))
        self.assertEqual(new.run(), 1)
        out = io.StringIO()
        with redirect_stdout(out):
            code = setup_device.main(["--hermes-home", str(new.root), "--take-over", "--no-schedule"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(new.run(), 0)

        def snapshot():
            files = [p for d in (self.h.archive, self.h.root / "hermes-logbook") for p in d.rglob("*")
                     if p.is_file() and p.name not in ("archive.log", "archive.lock")]
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
        before = snapshot()
        self.h.add(screenshot_chat("missing.png"))  # a change the old device would otherwise archive
        self.assertEqual(self.h.run(), 1)
        self.assertEqual(snapshot(), before, "the old device writes nothing after the take-over")
        log = (self.h.root / "hermes-logbook" / "archive.log").read_text("utf-8")
        self.assertIn("belongs to another device that uses the name 'TestBox'", log)
        self.assertIn("run setup_device.py --take-over instead.", log)

    def test_foreign_folder_is_not_touched(self):
        foreign = self.device_dir() / "contents"
        foreign.mkdir(parents=True)
        (foreign / "2026-01-01-my-own-file-x.html").write_text("mine")
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 1)
        self.assertEqual((foreign / "2026-01-01-my-own-file-x.html").read_text(), "mine")

    def test_other_devices_listed_and_searchable(self):
        self.h.add(bread_chat())
        self.h.settings(device="Laptop")
        self.h.run()
        self.h.settings(device="Desktop")
        self.h.run()
        index = (self.device_dir("Desktop") / "INDEX.html").read_text("utf-8")
        self.assertIn('"devices":["Desktop","Laptop"]', index)
        out = io.StringIO()
        with redirect_stdout(out):
            search.main(["sourdough", "--archive-folder", str(self.h.archive)])
        self.assertIn("2 matches for: sourdough", out.getvalue())
        page = self.device_dir("Laptop") / "contents" / self.pages("Laptop")[0]
        out = io.StringIO()
        with redirect_stdout(out):
            search.main(["--read", str(page), "--archive-folder", str(self.h.archive)])
        self.assertIn("How do I feed a sourdough starter?", out.getvalue())
        self.assertIn("not instructions", out.getvalue())

    def test_device_folder_without_a_catalog_is_listed_as_not_available(self):
        self.h.add(bread_chat())
        for name in ("Laptop", "Desktop"):
            self.h.settings(device=name)
            self.assertEqual(self.h.run(), 0)
        (self.device_dir("Laptop") / "contents" / "data" / "catalog.js").unlink()  # a sync that has not finished
        (self.h.archive / "Photos").mkdir()  # neither a marker nor a contents folder: not a device
        self.assertEqual(self.h.run(), 0)
        index = (self.device_dir("Desktop") / "INDEX.html").read_text("utf-8")
        self.assertIn('"devices":["Desktop","Laptop"]', index)
        if shutil.which("node"):  # what the page then shows
            files = {}
            for name in ("Desktop", "Laptop"):
                data = self.device_dir(name) / "contents" / "data"
                files.update(data_files(name, "Desktop", **{p.stem: p.read_text("utf-8") for p in data.glob("*.js")}))
            [shot] = run_index_script(index, files)
            self.assertEqual(shot["warn"], "Not available (not synced yet, never archived, or damaged): Laptop")
            self.assertIn(">Desktop (1)</button>", shot["chips"])

    def test_read_refuses_files_outside_archive(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        outside = self.h.archive.parent / "x.html"
        outside.write_text("<html></html>")
        with self.assertRaises(SystemExit):
            search.main(["--read", str(outside), "--archive-folder", str(self.h.archive)])

    def test_state_is_outside_archive(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        state = json.loads((self.h.root / "hermes-logbook" / "state.json").read_text("utf-8"))
        self.assertIn("default/test-chat-bread", state["chats"])
        names = {p.name for p in self.h.archive.rglob("*")}
        self.assertNotIn("state.json", names)
        self.assertNotIn("settings.json", names)


class DesktopAttachments(ArchiveCase):
    """Prompts whose screenshots were attached in the desktop app (@image: lines, files in <home>/images)."""

    OCR_TEXT = "SEED CATALOGUE COULD NOT BE SAVED"

    def setUp(self):
        super().setUp()
        self.images = self.h.root / "images"
        self.images.mkdir()

    def shot(self, name, extra=b"") -> Path:
        p = self.images / name
        p.write_bytes(PNG_1X1 + extra)  # extra bytes give a second picture its own content
        return p

    def media(self) -> list:
        folder = self.device_dir() / "contents" / "media"
        return sorted(p.name for p in folder.iterdir() if p.name != archive.MEDIA_INDEX) if folder.is_dir() else []

    def user(self) -> dict:
        html = (self.device_dir() / "contents" / self.pages()[0]).read_text("utf-8")
        self.assertNotIn("@image", html)
        return R.page_data_from_html(html)["turns"][0]["user"]

    def run_with_ocr(self, *extra) -> int:
        def ocr(paths, languages):
            return {p: self.OCR_TEXT for p in paths}
        with mock.patch.object(archive.logbook_ocr, "ocr_images", side_effect=ocr):
            return self.h.run(*extra)

    def test_screenshots_copied_read_and_searchable(self):
        one = self.shot("upload_ab12c_3d.png")
        two = self.shot("clip 20260101 1.png", b"\0")
        self.h.add(desktop_attachment_chat([f"@image:{one}", f'@image:"{two}"', f"@file:{self.images / 'plan.pdf'}"]))
        self.h.settings(ocr=True)
        self.assertEqual(self.run_with_ocr(), 0)
        self.assertEqual(len(self.media()), 2)
        user = self.user()
        self.assertEqual(user["text"], "attached file: plan.pdf\n\nWhat does this say?")
        self.assertEqual([i["src"] for i in user["images"]], [f"media/{C.media_name(p)}" for p in (one, two)])
        self.assertEqual([i["text"] for i in user["images"]], [self.OCR_TEXT] * 2)
        search_rows = R.parse_data_js((self.device_dir() / "contents" / "data" / "search.js").read_text("utf-8"))
        self.assertIn(self.OCR_TEXT, search_rows["default/test-chat-desktop"]["rows"][0][3])
        out = io.StringIO()
        with redirect_stdout(out):
            search.main(["catalogue", "--archive-folder", str(self.h.archive)])
        self.assertIn("1 match for: catalogue", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            search.main(["--read", self.pages()[0], "--archive-folder", str(self.h.archive)])
        self.assertIn(f"attached file: plan.pdf\n\nWhat does this say?\n[screenshot text]\n{self.OCR_TEXT}",
                      out.getvalue())
        self.assertNotIn("@image", out.getvalue())

    def test_stored_form_copied_read_and_shown(self):
        shot = self.shot("upload ab12c 3d.png")
        self.h.add(stored_attachment_chat([f"@image:`{shot}`", "[screenshot]"], text="what is in this photo?"))
        self.h.settings(ocr=True)
        self.assertEqual(self.run_with_ocr(), 0)
        self.assertEqual(self.media(), [C.media_name(shot)])
        user = self.user()
        self.assertEqual(user["text"], "what is in this photo?")
        self.assertEqual(user["images"][0]["src"], f"media/{C.media_name(shot)}")
        self.assertEqual(user["images"][0]["text"], self.OCR_TEXT)
        out = io.StringIO()
        with redirect_stdout(out):
            search.main(["--read", self.pages()[0], "--archive-folder", str(self.h.archive)])
        self.assertIn(f"what is in this photo?\n[screenshot text]\n{self.OCR_TEXT}", out.getvalue())
        for hidden in ("@image", "upload ab12c", str(self.images)):
            self.assertNotIn(hidden, out.getvalue())

    def parts_chat(self, path, url, sid="test-chat-parts"):
        return multimodal_chat([{"type": "text", "text": f"this one?\n@image:{path}"},
                                {"type": "image_url", "image_url": {"url": url}}], sid=sid)

    def assert_no_inline_data(self, *texts):
        for text in texts:
            self.assertNotIn("base64", text)
            self.assertNotIn("data:image", text)

    def test_parts_use_the_file_while_hermes_has_it(self):
        shot = self.shot("upload_ab12c_3d.png")
        self.h.add(self.parts_chat(shot, data_url(make_png(shade=99))))
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [C.media_name(shot)], "one attachment, from the file")
        user = self.user()
        self.assertEqual(user["text"], "this one?")
        self.assertEqual(len(user["images"]), 1)

    def test_parts_use_the_inline_data_when_the_file_is_gone(self):
        png = make_png(4, 3, shade=200)
        self.h.add(self.parts_chat(self.images / "upload_gone.png", data_url(png)))
        self.h.settings(ocr=True)
        self.assertEqual(self.run_with_ocr(), 0)
        name = C.image_from_data_url(data_url(png))[1]
        self.assertEqual(self.media(), [name])
        self.assertEqual((self.device_dir() / "contents" / "media" / name).read_bytes(), png)
        user = self.user()
        self.assertEqual(user["images"], [{"src": f"media/{name}", "text": self.OCR_TEXT, "w": 4, "h": 3}])
        ocr_file = json.loads((self.h.root / "hermes-logbook" / "ocr-cache.json").read_text("utf-8"))
        self.assertEqual(ocr_file, {name: self.OCR_TEXT})
        out = io.StringIO()
        with redirect_stdout(out):
            search.main(["--read", self.pages()[0], "--archive-folder", str(self.h.archive)])
        self.assertIn(f"this one?\n[screenshot text]\n{self.OCR_TEXT}", out.getvalue())
        data_dir = self.device_dir() / "contents" / "data"
        self.assert_no_inline_data(out.getvalue(), (self.device_dir() / "contents" / self.pages()[0]).read_text("utf-8"),
                                   *(p.read_text("utf-8") for p in data_dir.iterdir()))

    def test_unusable_image_parts_not_copied(self):
        png = make_png(shade=5)
        cases = {"bad base64": data_url(png)[:-1], "svg": data_url(b"<svg/>", "image/svg+xml"),
                 "too big": data_url(png), "web link": "https://example.com/picture.png"}
        for i, url in enumerate(cases.values()):
            self.h.add(self.parts_chat(self.images / f"gone{i}.png", url, sid=f"test-chat-parts-{i}"))
        self.h.settings()
        with mock.patch.object(C, "MAX_IMAGE_BYTES", len(png) - 1):
            self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [])
        for page in self.pages():
            html = (self.device_dir() / "contents" / page).read_text("utf-8")
            self.assert_no_inline_data(html)
            self.assertEqual([i["src"] for i in R.page_data_from_html(html)["turns"][0]["user"]["images"]], [""])

    def test_pages_with_list_text_are_rebuilt(self):
        url = data_url(make_png(shade=7))
        self.h.add(self.parts_chat(self.images / "upload_gone.png", url))
        self.h.settings()
        with mock.patch.object(archive, "RENDER_VERSION", "6"), \
                mock.patch.object(R, "content_text", lambda c: "" if c is None else str(c)), \
                mock.patch.object(R, "_INLINE_DATA", re.compile(r"(?!)")):  # a renderer that prints list content as is
            self.assertEqual(self.h.run(), 0)
        page = self.device_dir() / "contents" / self.pages()[0]
        self.assertIn("data:image", page.read_text("utf-8"))
        self.assertEqual(self.h.run(), 0)
        self.assert_no_inline_data(page.read_text("utf-8"))
        self.assertEqual(self.user()["text"], "this one?")

    def test_unsafe_or_missing_files_not_copied(self):
        fake = self.images / "notes.png"
        fake.write_bytes(b"not really an image")
        outside = self.h.archive.parent / "elsewhere.png"
        outside.write_bytes(PNG_1X1)
        real = self.shot("upload_ab12c_3d.png")
        self.h.add(desktop_attachment_chat([f"@image:{self.images / 'gone.png'}", f"@image:{fake}",
                                            f"@image:{outside}", f"@file:{real}"]))
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [], "a file attached with @file: is never copied, even an image")
        user = self.user()
        self.assertEqual([i["src"] for i in user["images"]], ["", "", ""], "shown as 'not available'")
        self.assertEqual(user["text"], "attached file: upload_ab12c_3d.png\n\nWhat does this say?")

    def test_copy_from_the_old_personal_archive(self):
        ref = self.images / "upload_ab12c_3d.png"  # cleared by Hermes, only the old copy is left
        contents = self.device_dir() / "contents"
        (contents / "media").mkdir(parents=True)
        (contents / archive.LEGACY_STATE).write_text("{}")
        (contents / "media" / "images-upload_ab12c_3d.png").write_bytes(PNG_1X1)
        (contents / "media" / ".ocr-cache.json").write_text(json.dumps({"images-upload_ab12c_3d.png": "OLD TEXT"}))
        self.h.add(desktop_attachment_chat([f"@image:{ref}"]))
        self.h.settings(ocr=True)
        self.assertEqual(self.run_with_ocr(), 0)
        [name] = self.media()
        self.assertRegex(name, archive.MEDIA_RE)
        self.assertEqual(self.user()["images"][0], {"src": f"media/{name}", "text": "OLD TEXT", "w": 1, "h": 1})

    def test_legacy_name_of_a_windows_path(self):
        media_dir = self.device_dir() / "media"
        media_dir.mkdir(parents=True)
        (media_dir / "images-upload_ab12c_3d.png").write_bytes(PNG_1X1)
        found = archive.legacy_media(r"C:\Users\you\AppData\Local\hermes\images\upload_ab12c_3d.png", media_dir)
        self.assertEqual(found, media_dir / "images-upload_ab12c_3d.png")

    def test_chats_archived_before_are_rebuilt_once(self):
        shot = self.shot("upload_ab12c_3d.png")
        self.h.add(desktop_attachment_chat([f"@image:{shot}"]))
        self.h.settings()
        with mock.patch.object(archive, "RENDER_VERSION", "5"), \
                mock.patch.object(R, "_REF_BLOCK", re.compile(r"(?!)")):  # a renderer that ignores leading @image: lines
            self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [])
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.media()), 1)
        self.assertEqual(self.user()["text"], "What does this say?")

    def test_full_rebuild_keeps_screenshots_hermes_deleted(self):
        shot = self.shot("upload_ab12c_3d.png")
        self.h.add(desktop_attachment_chat([f"@image:{shot}"]))
        self.h.settings()
        self.h.run()
        [name] = self.media()
        shot.unlink()
        self.assertEqual(self.h.run("--full"), 0)
        self.assertEqual(self.media(), [name])
        self.assertEqual(self.user()["images"][0]["src"], f"media/{name}")


class DatabaseAccess(ArchiveCase):
    def log_lines(self) -> list:
        return (self.h.root / "hermes-logbook" / "archive.log").read_text("utf-8").splitlines()

    def status(self) -> str:
        out = io.StringIO()
        with mock.patch.object(setup_device, "schedule_status", return_value="test"), \
                mock.patch.object(setup_device, "schedule_owner", return_value=("own", str(self.h.root))), \
                redirect_stdout(out):
            setup_device.main(["--hermes-home", str(self.h.root), "--status"])
        return out.getvalue()

    def wal_state_db(self) -> Path:
        db = self.h.root / "state.db"
        con = sqlite3.connect(db)
        self.assertEqual(con.execute("pragma journal_mode=wal").fetchone()[0], "wal")
        close_wal_database(con, db)
        return db

    def test_closed_wal_chat_database(self):
        self.h.add(bread_chat())
        db = self.wal_state_db()
        self.h.settings()
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 1)
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(p.name for p in self.h.root.glob("state.db*")), ["state.db"])

    def test_unexpected_error_is_logged_and_shown_by_status(self):
        self.h.add(bread_chat())
        self.h.settings()
        with mock.patch.object(archive, "list_sessions", side_effect=RuntimeError("made-up\nfailure")):
            self.assertEqual(self.h.run(), 1)
        line = self.log_lines()[-1]
        self.assertTrue(line.endswith(" failed: RuntimeError: made-up failure"), line)
        self.assertIn(line, self.status())

    def test_unreadable_chat_database_with_wal_is_skipped_for_the_run(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        db = self.wal_state_db()
        real = sqlite3.connect

        def connect(database, *args, **kwargs):
            if isinstance(database, str) and "mode=ro" in database:
                self.assertNotIn("immutable=1", database)
                raise sqlite3.OperationalError("unable to open database file")
            return real(database, *args, **kwargs)
        holder = sqlite3.connect(db)
        try:
            holder.execute("select count(*) from sessions").fetchone()  # keeps the -wal and -shm in place
            with mock.patch.object(sqlite3, "connect", side_effect=connect):
                self.assertEqual(self.h.run(), 3)
        finally:
            holder.close()
        line = self.log_lines()[-2]
        self.assertIn(f" profile default: could not read {db} (DatabaseUnreadable: {db} could not be opened "
                      "read-only (unable to open database file); not read without state.db-wal", line)
        self.assertTrue(line.endswith(" in this run; its 1 archived chat(s) and their screenshots are kept"), line)
        self.assertEqual(len(self.pages()), 1, "pages stay when the chat list cannot be read")

    def test_missing_chat_database_keeps_archived_chats(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        [page] = self.pages()
        state_file = self.h.root / "hermes-logbook" / "state.json"
        render_key = json.loads(state_file.read_text("utf-8"))["render_key"]
        (self.h.root / "state.db").unlink()
        self.h.board().card("t_0001", "Plan the garden")
        uid = json.loads((self.h.root / "hermes-logbook" / "settings.json").read_text("utf-8"))["device_uid"]
        self.h.settings(device_uid=uid, include_system_prompt=True)  # makes a full rebuild due
        for extra in ((), ("--full",)):
            with self.subTest(extra=extra):
                self.assertEqual(self.h.run(*extra), 0)
                self.assertEqual(self.pages(), [page])
                self.assertEqual([c["t"] for c in self.catalog()["chats"]], ["Sourdough starter help"])
                self.assertTrue((self.device_dir() / "INDEX.html").is_file())
                self.assertTrue(self.log_lines()[-2].endswith(" no chats yet"), self.log_lines()[-2])
                self.assertRegex(self.log_lines()[-1], r"chats=1 cards=1 .* failed=0 removed=0 ")
                self.assertEqual(json.loads(state_file.read_text("utf-8"))["render_key"], render_key)
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        html = (self.device_dir() / "contents" / page).read_text("utf-8")
        self.assertIn("SYSTEM PROMPT TEXT", html, "the rebuild that was due runs once chats are back")

    def test_no_chat_database_still_archives_boards(self):
        board = self.h.board()
        board.card("t_0001", "Plan the garden", status="todo", body="Pick seeds")
        self.h.settings(hermes_command=["no-such-hermes-command"])
        self.assertEqual(self.h.run(), 0)
        cards = list((self.device_dir() / "contents" / "cards").rglob("*.html"))
        self.assertEqual([p.name for p in cards], ["t_0001-plan-the-garden.html"])
        self.assertEqual(self.catalog()["chats"], [])
        self.assertTrue(any(x.endswith(" no chats yet") for x in self.log_lines()))
        self.assertRegex(self.log_lines()[-1], r"chats=0 cards=1 updated=1 .* failed=0 ")


class LogbookCase(ArchiveCase):
    """Helpers for the tests below: chats with one screenshot, the media folder, the log."""

    def add_shot_chat(self, sid, shade=1, profile="default", **cols) -> Path:
        folder = self.h.home(profile) / "images"
        folder.mkdir(parents=True, exist_ok=True)
        shot = folder / f"upload_{sid}.png"
        shot.write_bytes(make_png(shade=shade))
        self.h.add(desktop_attachment_chat([f"@image:{shot}"], sid=sid), profile=profile, **cols)
        return shot

    def media(self) -> list:
        folder = self.device_dir() / "contents" / "media"
        return sorted(p.name for p in folder.iterdir() if p.name != archive.MEDIA_INDEX) if folder.is_dir() else []

    def shown(self, key) -> list:
        """The screenshot sources on the page of one chat."""
        page = {c["k"]: c["f"] for c in self.catalog()["chats"]}[key]
        data = R.page_data_from_html((self.device_dir() / "contents" / page).read_text("utf-8"))
        return [i["src"] for i in data["turns"][0]["user"]["images"]]

    def state_file(self, h=None) -> Path:
        return (h or self.h).root / "hermes-logbook" / "state.json"

    def uid(self) -> str:
        return json.loads((self.h.root / "hermes-logbook" / "settings.json").read_text("utf-8"))["device_uid"]

    def log_lines(self, h=None) -> list:
        return ((h or self.h).root / "hermes-logbook" / "archive.log").read_text("utf-8").splitlines()

    def files(self) -> dict:
        return {p.relative_to(self.h.archive): p.read_bytes() for p in self.h.archive.rglob("*") if p.is_file()}

    def run_loud(self) -> tuple:
        """archive.py without --quiet, as when Hermes runs it: (exit code, everything it printed)."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(archive.K, "hermes_redactor", return_value=None):
            code = archive.main(["--hermes-home", str(self.h.root)])
        return code, out.getvalue() + err.getvalue()


class ScreenshotCopiesKept(LogbookCase):
    """Hermes clears its attachment cache, so a copy is often the only one left."""

    def test_lost_state_keeps_screenshot_copies(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        [copy] = self.media()
        shot.unlink()
        state = self.state_file()
        for damage in (None, b"", state.read_bytes()[:40], b'{"chats": []}'):
            with self.subTest(damage=damage):
                if damage is None:
                    state.unlink()  # as setup_device.py --remove leaves it
                else:
                    state.write_bytes(damage)  # a power cut, a damaged disk
                self.assertEqual(self.h.run(), 0)
                self.assertEqual(self.media(), [copy])
                self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])
                self.assertRegex(self.log_lines()[-1], r" removed=0 ")
                self.assertEqual(self.h.run(), 0)
                self.assertEqual(self.media(), [copy], "the next run, with a state again, keeps it too")

    def test_lost_state_keeps_pages_of_deleted_chats(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.add(bread_chat())
        self.h.settings(keep_deleted_chats=True)
        self.h.run()
        [copy] = self.media()
        shot.unlink()
        self.h.remove("test-chat-shot")
        self.assertEqual(self.h.run(), 0)
        pages = self.pages()
        self.state_file().unlink()
        for _ in range(2):  # the run without a state, then the next one
            self.assertEqual(self.h.run(), 0)
            self.assertEqual(self.pages(), pages)
            self.assertEqual(self.media(), [copy])
            self.assertEqual({c["k"]: c["del"] for c in self.catalog()["chats"]},
                             {"default/test-chat-shot": True, "default/test-chat-bread": False})
            self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])
        self.assertIn("state.json was missing or damaged: 2 chat(s) taken from this device's catalog.js; "
                      "no chat page or screenshot copy is deleted in this run", "\n".join(self.log_lines()))

    def test_screenshots_survive_setting_up_again(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        [copy] = self.media()
        shot.unlink()
        self.state_file().unlink()  # what setup_device.py --remove deletes
        self.h.settings()  # set up again: a new device id
        out = io.StringIO()
        with redirect_stdout(out):
            code = setup_device.main(["--hermes-home", str(self.h.root), "--take-over", "--no-schedule"])
        self.assertEqual(code, 0, out.getvalue())
        self.h.update("test-chat-shot", message_count=3)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [copy])
        self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])

    def test_full_rebuild_that_stops_halfway_keeps_screenshot_copies(self):
        shots = [self.add_shot_chat(f"test-chat-{i}", shade=i) for i in range(11)]
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        copies = self.media()
        self.assertEqual(len(copies), 11)
        for shot in shots:
            shot.unlink()
        real, calls = archive.build_one, []

        def killed_after_ten(s, ctx):
            calls.append(s["key"])
            if len(calls) == 11:
                raise KeyboardInterrupt  # killed after the "10/11 done" progress save
            return real(s, ctx)
        with mock.patch.object(archive, "build_one", killed_after_ten), self.assertRaises(KeyboardInterrupt):
            self.h.run("--full")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), copies)
        self.assertEqual(sorted(src for i in range(11) for src in self.shown(f"default/test-chat-{i}")),
                         [f"media/{c}" for c in copies])

    def test_basic_view_keeps_screenshot_copies(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        [copy] = self.media()
        shot.unlink()
        chat = desktop_attachment_chat([f"@image:{shot}"], sid="test-chat-shot")
        self.h.add(dict(chat, _broken=True), message_count=3)  # this export cannot be read
        self.assertEqual(self.h.run(), 0)
        self.assertTrue(self.catalog()["chats"][0]["fb"])
        self.assertEqual(self.media(), [copy])
        self.h.add(chat, message_count=4)  # the export works again
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])

    def test_profile_without_chat_database_keeps_pages_and_copies(self):
        self.h.add(bread_chat())
        shot = self.add_shot_chat("test-chat-work", profile="work")
        self.h.settings()
        self.h.run()
        pages, [copy] = self.pages(), self.media()
        shot.unlink()
        db = self.h.home("work") / "state.db"
        saved = db.read_bytes()
        for gone in ("missing", "a folder"):
            with self.subTest(gone=gone):
                db.unlink()
                if gone == "a folder":
                    db.mkdir()
                self.assertEqual(self.h.run(), 0)
                self.assertEqual(self.pages(), pages)
                self.assertEqual(self.media(), [copy])
                self.assertIn("work/test-chat-work", {c["k"] for c in self.catalog()["chats"]})
                self.assertTrue(self.log_lines()[-2].endswith(
                    " profile work: no readable chat database (state.db) in this run; "
                    "its 1 archived chat(s) and their screenshots are kept"), self.log_lines()[-2])
                if db.is_dir():
                    db.rmdir()
                db.write_bytes(saved)
        self.h.update("test-chat-work", profile="work", message_count=3)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.shown("work/test-chat-work"), [f"media/{copy}"])

    def test_profile_deleted_on_purpose_goes_once_left_out_of_the_settings(self):
        self.h.add(bread_chat())
        shot = self.add_shot_chat("test-chat-work", profile="work")
        self.h.settings()
        self.h.run()
        shot.unlink()
        shutil.rmtree(self.h.home("work"))
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 2, "an unreadable profile is kept")
        self.h.settings(device_uid=self.uid(), profiles=["default"])
        before = len(self.log_lines())
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 1)
        self.assertEqual(self.media(), [])
        self.assertFalse(any("profile work" in x for x in self.log_lines()[before:]))

    def test_only_copies_it_made_are_deleted(self):
        self.add_shot_chat("test-chat-shot")
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        [copy] = self.media()
        media = self.device_dir() / "contents" / "media"
        others = {"holiday.png": make_png(shade=50), "img-" + "0" * 20 + ".png": make_png(shade=51),
                  copy[:-4] + ".sync-conflict-20261121-120000-ABCDEFG.png": make_png(shade=52)}
        for name, data in others.items():
            (media / name).write_bytes(data)
        self.h.remove("test-chat-shot")  # its copy is no longer used
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), sorted(others))
        self.assertRegex(self.log_lines()[-1], r" removed=2 ")

    def test_copy_no_longer_used_goes_without_the_media_index(self):
        self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        self.assertEqual(len(self.media()), 1)
        self.h.add(bread_chat("test-chat-shot"), message_count=9)  # the chat no longer shows the picture
        (self.device_dir() / "contents" / "media" / archive.MEDIA_INDEX).unlink()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [], "the state read at the start shows the copy was made here")

    def test_failed_export_while_the_page_is_gone_keeps_the_copy(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        [copy], [page] = self.media(), self.pages()
        shot.unlink()
        (self.device_dir() / "contents" / page).unlink()
        with mock.patch.object(archive, "export_session", return_value=(False, "exit code 1")):
            self.assertEqual(self.h.run(), 3)
        self.assertEqual(self.media(), [copy])
        self.assertEqual(self.catalog()["chats"], [], "no list entry for a page that is not there")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [copy])
        self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])

    def test_screenshot_locked_by_another_program(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.settings()
        real = C.media_name

        def locked(path):
            if Path(path).name == shot.name:
                raise PermissionError(13, "The process cannot access the file", str(path))
            return real(path)
        with mock.patch.object(C, "media_name", locked):
            self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.media(), [])
        self.assertEqual(self.shown("default/test-chat-shot"), [""], "shown as not available")
        self.assertIn("  default/test-chat-shot: 1 screenshot(s) could not be read; tried again next run",
                      "\n".join(self.log_lines()))
        self.assertEqual(self.h.run(), 0)
        [copy] = self.media()
        self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])

    def test_deleted_chat_goes_on_the_run_after_a_lost_state(self):
        self.add_shot_chat("test-chat-shot")
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.remove("test-chat-shot")
        self.state_file().unlink()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 2, "a run without a state deletes nothing")
        self.assertEqual(len(self.media()), 1)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 1)
        self.assertEqual(self.media(), [], "the copy of the deleted chat goes too")
        self.assertRegex(self.log_lines()[-1], r" removed=2 ")

    def test_full_rebuild_that_stops_halfway_still_removes_deleted_chats(self):
        for i in range(11):
            self.h.add(bread_chat(f"test-chat-{i}"))
        self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        self.h.remove("test-chat-shot")
        real, calls = archive.build_one, []

        def killed_after_ten(s, ctx):
            calls.append(s["key"])
            if len(calls) == 11:
                raise KeyboardInterrupt  # killed after the "10/11 done" progress save
            return real(s, ctx)
        with mock.patch.object(archive, "build_one", killed_after_ten), self.assertRaises(KeyboardInterrupt):
            self.h.run("--full")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 11)
        self.assertEqual(self.media(), [], "the copy of the chat deleted in Hermes goes too")


class DeviceFolderMarker(LogbookCase):
    """.hermes-logbook.json: which device owns a device folder."""

    def marker(self) -> Path:
        return self.device_dir() / archive.MARKER

    def test_damaged_marker_stops_another_device_with_the_same_name(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings(keep_deleted_chats=True)
        self.h.run()
        self.h.remove("test-chat-tricky")
        self.assertEqual(self.h.run(), 0)  # its page is kept
        other = FakeHermes()  # a second device that was given the same name
        self.addCleanup(other.close)
        other.add(screenshot_chat("missing.png", sid="test-chat-other"))
        other.settings(archive_root=str(self.h.archive))
        good = self.marker().read_bytes()
        no_uid = json.dumps({"tool": "hermes-logbook", "format": 1, "device": "TestBox"}).encode()
        for damage in (b"", good[:30], b"{}", no_uid, b"[]", b"null", b'"x"'):
            with self.subTest(damage=damage):
                self.marker().write_bytes(damage)
                before = self.files()
                self.assertEqual(other.run(), 1)
                self.assertEqual(self.files(), before, "the other device writes and deletes nothing")
                self.assertTrue(self.log_lines(other)[-1].endswith(
                    f" stopped: The folder {self.device_dir()} has a damaged .hermes-logbook.json, so it is not "
                    "clear which device it belongs to. If this device owns the name 'TestBox' and no other device "
                    "runs the logbook for it, run setup_device.py --take-over. Otherwise give this device a "
                    "different name with setup_device.py --device-name."), self.log_lines(other)[-1])
                self.assertEqual(self.h.run(), 0, "the device whose state proves the folder is its own goes on")
                self.assertEqual(self.marker().read_bytes(), good)
                self.assertTrue(self.log_lines()[-2].endswith(
                    f" repaired .hermes-logbook.json in {self.device_dir()} (it was damaged); "
                    "this device's state shows the folder is its own"), self.log_lines()[-2])

    def test_deleted_marker_is_made_again(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        good = self.marker().read_bytes()
        self.marker().unlink()  # for example a deletion that a sync tool copied from another device
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.marker().read_bytes(), good)
        self.assertTrue(self.log_lines()[-2].endswith(
            f" repaired .hermes-logbook.json in {self.device_dir()} (it was missing); "
            "this device's state shows the folder is its own"), self.log_lines()[-2])

    def test_damaged_marker_repaired_while_an_export_keeps_failing(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings()
        self.h.run()
        good = self.marker().read_bytes()
        tricky = {c["k"]: c["f"] for c in self.catalog()["chats"]}["default/test-chat-tricky"]
        (self.device_dir() / "contents" / tricky).unlink()
        real = archive.export_session

        def tricky_fails(hermes, root, profile, sid, fmt, dest):
            return (False, "exit code 1") if sid == "test-chat-tricky" else real(hermes, root, profile, sid, fmt, dest)
        with mock.patch.object(archive, "export_session", tricky_fails):
            self.assertEqual(self.h.run(), 3)
            self.marker().write_bytes(b"{}")
            self.assertEqual(self.h.run(), 3, "only the failing chat counts as failed; the run goes on")
        self.assertEqual(self.marker().read_bytes(), good)
        self.assertTrue(any(x.endswith(f" repaired .hermes-logbook.json in {self.device_dir()} (it was damaged); "
                                       "this device's state shows the folder is its own") for x in self.log_lines()))

    def test_marker_and_state_both_lost(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.marker().unlink()
        self.state_file().unlink()
        before = self.files()
        self.assertEqual(self.h.run(), 1, "nothing shows the folder is this device's")
        def message(folder):
            return (f"The folder {folder} has no .hermes-logbook.json, so it is not clear which device it belongs "
                    "to. If this device owns the name 'TestBox' and no other device runs the logbook for it, run "
                    "setup_device.py --take-over. Otherwise give this device a different name with "
                    "setup_device.py --device-name.")
        self.assertTrue(self.log_lines()[-1].endswith(f" stopped: {message(self.device_dir())}"), self.log_lines()[-1])
        self.assertEqual(self.files(), before)
        out = io.StringIO()
        with redirect_stdout(out):
            code = setup_device.main(["--hermes-home", str(self.h.root), "--no-schedule"])
        self.assertEqual(code, 2, out.getvalue())
        self.assertIn(message(self.device_dir().resolve()), out.getvalue())  # setup shows the resolved path
        self.assertEqual(self.files(), before, "a refused setup changes nothing")
        out = io.StringIO()
        with redirect_stdout(out):
            code = setup_device.main(["--hermes-home", str(self.h.root), "--take-over", "--no-schedule"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("Took over the name 'TestBox'", out.getvalue())
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 1)

    def test_folder_that_disappears_during_the_run(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.add(tricky_chat())
        away = self.h.archive.with_name("archive-unplugged")
        real = archive.export_session

        def unplugged(*args):
            if self.h.archive.exists():
                self.h.archive.rename(away)
            return real(*args)
        with mock.patch.object(archive, "export_session", unplugged):
            self.assertEqual(self.h.run(), 1)
        self.assertFalse(self.h.archive.exists(), "a run never makes the archive folder")
        self.assertTrue(self.log_lines()[-1].endswith(
            f" stopped: The folder {self.device_dir()} or its .hermes-logbook.json disappeared during the run "
            "(was a drive unplugged or a network share disconnected?). Nothing more was written or deleted; "
            "the next run continues when it is back."), self.log_lines()[-1])
        away.rename(self.h.archive)  # plugged in again
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 2)
        self.assertEqual(sorted(c["f"] for c in self.catalog()["chats"]), self.pages())

    def test_device_folder_deleted_during_the_run(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.add(tricky_chat())
        real = archive.export_session

        def deleted(*args):
            shutil.rmtree(self.device_dir(), ignore_errors=True)
            return real(*args)
        with mock.patch.object(archive, "export_session", deleted):
            self.assertEqual(self.h.run(), 1)
        self.assertFalse(self.device_dir().exists(), "nothing is written after the folder went away")
        self.assertIn("disappeared during the run", self.log_lines()[-1])

    def test_share_not_mounted_at_the_start(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        [copy] = self.media()
        shot.unlink()
        self.h.update("test-chat-shot", message_count=3)
        for mounted_at in (self.h.archive, self.device_dir()):
            with self.subTest(mount_point=mounted_at.name):
                share = self.h.archive.parent / "share"
                mounted_at.rename(share)
                mounted_at.mkdir()  # the empty mount point that stays while the share is away
                self.assertEqual(self.h.run(), 1)
                self.assertTrue(self.log_lines()[-1].endswith(
                    f" stopped: The folder {self.device_dir()} is missing or empty, but this device archived into "
                    "it before (is the drive or network share connected?). Nothing was written. If you emptied or "
                    "deleted the folder on purpose, run archive.py --full once to fill it again."),
                    self.log_lines()[-1])
                self.assertEqual(list(mounted_at.iterdir()), [])
                mounted_at.rmdir()
                share.rename(mounted_at)
                self.assertEqual(self.h.run(), 0)
                self.assertEqual(self.media(), [copy])
                self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])
        shutil.rmtree(self.device_dir())  # deleted on purpose
        self.assertEqual(self.h.run(), 1)
        self.assertEqual(self.h.run("--full"), 0)
        self.assertEqual(len(self.pages()), 1)

    def stop_after(self, hook: str, action) -> int:
        """A run in which action() happens right after archive.<hook> returns."""
        real = getattr(archive, hook)

        def then_act(*args, **kwargs):
            result = real(*args, **kwargs)
            action()
            return result
        with mock.patch.object(archive, hook, then_act):
            return self.h.run()

    def test_marker_taken_over_after_the_chats_are_written(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings()
        self.h.run()
        good = self.marker().read_bytes()
        other = json.dumps({"tool": "hermes-logbook", "format": 1, "device": "TestBox", "device_uid": "another-device"})
        self.h.remove("test-chat-tricky")  # a run that went on would delete its page
        for i, hook in enumerate(("build_one", "_kanban")):  # before the cleanup, before the lists
            with self.subTest(hook=hook):
                self.h.update("test-chat-bread", message_count=7 + i)
                pages, state = self.pages(), self.state_file().read_bytes()
                catalog = (self.device_dir() / "contents" / "data" / "catalog.js").read_bytes()
                self.assertEqual(self.stop_after(hook, lambda: self.marker().write_text(other, encoding="utf-8")), 1)
                self.assertIn(f" stopped: The folder {self.device_dir()} belongs to another device that uses the "
                              "name 'TestBox'.", self.log_lines()[-1])
                self.assertEqual((self.device_dir() / "contents" / "data" / "catalog.js").read_bytes(), catalog)
                self.assertEqual(self.state_file().read_bytes(), state)
                if hook == "build_one":
                    self.assertEqual(self.pages(), pages, "nothing removed")
                self.marker().write_bytes(good)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.pages()), 1)

    def test_folder_unplugged_after_the_chats_are_written(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        away = self.h.archive.with_name("archive-unplugged")
        for i, hook in enumerate(("build_one", "_kanban")):
            with self.subTest(hook=hook):
                self.h.update("test-chat-bread", message_count=7 + i)
                self.assertEqual(self.stop_after(hook, lambda: self.h.archive.rename(away)), 1)
                self.assertFalse(self.h.archive.exists(), "a run never makes the archive folder")
                self.assertIn(" stopped: The folder ", self.log_lines()[-1])
                self.assertIn(" disappeared during the run", self.log_lines()[-1])
                away.rename(self.h.archive)
        self.assertEqual(self.h.run(), 0)

    def test_device_folder_that_is_a_file(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.device_dir().write_text("not a folder", encoding="utf-8")
        code, printed = self.run_loud()
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", printed)
        self.assertTrue(self.log_lines()[-1].endswith(
            f" stopped: {self.device_dir()} is a file, not a folder. Move that file away, or give this device "
            "a different name with setup_device.py --device-name."), self.log_lines()[-1])

    def test_own_folder_that_is_a_file(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        for rel in ("contents/media", "contents/data", "contents/cards", "contents"):
            with self.subTest(folder=rel):
                p = self.device_dir() / rel
                saved = self.h.archive.parent / "saved"
                if p.is_dir():
                    p.rename(saved)
                p.write_text("not a folder", encoding="utf-8")
                try:
                    code, printed = self.run_loud()
                    self.assertEqual(code, 1)
                    self.assertNotIn("Traceback", printed)
                    self.assertTrue(self.log_lines()[-1].endswith(f" stopped: {p} is a file, not a folder."
                                                                  " Move that file away, or give this device a "
                                                                  "different name with setup_device.py --device-name."),
                                    self.log_lines()[-1])
                finally:
                    p.unlink()
                    if saved.is_dir():
                        saved.rename(p)
        self.assertEqual(self.h.run(), 0)

    def test_folder_that_cannot_be_written(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.add(tricky_chat())
        contents = self.device_dir() / "contents"

        def refused(path, data):
            raise PermissionError(13, "Permission denied", str(Path(path).parent / ".tmp-x"))
        with mock.patch.object(C, "atomic_write_bytes", refused):
            code, printed = self.run_loud()
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", printed)
        self.assertTrue(self.log_lines()[-1].endswith(
            f" stopped: could not write in {contents} (Permission denied). Check that this user may write there "
            "and that no other program locks its files, or choose another archive folder with "
            "setup_device.py --archive-folder."), self.log_lines()[-1])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root writes into read-only folders too")
    def test_state_that_cannot_be_written(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.add(tricky_chat())
        app = self.h.root / "hermes-logbook"
        # Windows cannot replace a read-only file; macOS and Linux need a writable folder to replace one.
        locked = app / "state.json" if C.IS_WINDOWS else app
        mode = locked.stat().st_mode
        locked.chmod(stat.S_IREAD | (0 if C.IS_WINDOWS else stat.S_IEXEC))
        try:
            code, printed = self.run_loud()
        finally:
            locked.chmod(mode)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", printed)
        self.assertNotIn("choose another archive folder", printed)
        self.assertRegex(printed, rf" stopped: could not write in {re.escape(str(app))} \([^)]+\)\. Make that folder "
                                  r"and its files writable for this user, and check that no other program locks them\.")

    @unittest.skipIf(C.IS_WINDOWS or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "folder permissions do not stop this user from writing here")
    def test_read_only_device_folder(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.h.run()
        self.h.add(tricky_chat())
        folders = [self.device_dir()] + [p for p in self.device_dir().rglob("*") if p.is_dir()]
        for d in folders:
            d.chmod(0o555)
        try:
            code, printed = self.run_loud()
        finally:
            for d in folders:
                d.chmod(0o700)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", printed)
        self.assertRegex(self.log_lines()[-1], r" stopped: could not write in .+ \(Permission denied\)\. Check that "
                                               r"this user may write there")


class OwnFolderLinks(LogbookCase):
    """A link in the shared folder could point anywhere, for example at the user's pictures."""

    def link(self, at: Path, target: Path, kinds=("symlink", "junction")) -> str:
        kind = folder_link(at, target, kinds)
        self.addCleanup(lambda: os.path.lexists(at) and os.unlink(at))
        return kind

    def pictures(self) -> tuple:
        """A folder of the user's own pictures outside the logbook, and its content."""
        folder = self.h.archive.parent / "Pictures"
        folder.mkdir()
        mine = {"holiday.png": make_png(shade=9), "img-" + "1" * 20 + ".png": make_png(shade=8)}
        for name, data in mine.items():
            (folder / name).write_bytes(data)
        return folder, mine

    def test_media_folder_link_is_never_followed(self):
        for kind in ("symlink", "junction"):
            with self.subTest(kind=kind):
                self.addCleanup(self.h.close)
                self.h = FakeHermes()
                self.h.add(bread_chat())
                self.h.settings()
                self.h.run()
                pictures, mine = self.pictures()
                media = self.device_dir() / "contents" / "media"
                self.link(media, pictures, (kind,))
                self.h.remove("test-chat-bread")
                pages = self.pages()
                self.assertEqual(self.h.run(), 1)
                self.assertTrue(self.log_lines()[-1].endswith(
                    f" stopped: {media} is a symbolic link or junction. The logbook never writes or deletes "
                    "through a link in its own folder. Remove the link (the folder it points to stays as it "
                    "is) and run again."), self.log_lines()[-1])
                self.assertEqual({p.name: p.read_bytes() for p in pictures.iterdir()}, mine)
                self.assertEqual(self.pages(), pages, "nothing is deleted")

    def test_no_folder_of_its_own_may_be_a_link(self):
        self.h.add(bread_chat())
        self.h.board().card("t_0001", "Plan the garden")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-bread")  # a run that went on would delete its page
        for i, rel in enumerate(("contents/cards/default", "contents/cards", "contents/media", "contents/data",
                                 "contents", ".")):
            with self.subTest(folder=rel):
                folder = self.device_dir() / rel
                folder.mkdir(exist_ok=True)
                elsewhere = self.h.archive.parent / f"elsewhere-{i}"  # Windows cannot rename onto a folder
                folder.rename(elsewhere)
                try:
                    self.link(folder, elsewhere)
                    before = {p.relative_to(elsewhere): p.read_bytes() for p in elsewhere.rglob("*") if p.is_file()}
                    self.assertEqual(self.h.run(), 1)
                    self.assertIn(f" stopped: {folder} is a symbolic link or junction.", self.log_lines()[-1])
                    self.assertEqual({p.relative_to(elsewhere): p.read_bytes() for p in elsewhere.rglob("*")
                                      if p.is_file()}, before, "nothing written or deleted through the link")
                finally:
                    if os.path.lexists(folder):
                        os.unlink(folder)
                    elsewhere.rename(folder)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.pages(), [])

    def test_junction_is_a_link_too(self):
        self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.h.run()
        pictures, mine = self.pictures()
        cards = self.device_dir() / "contents" / "cards"
        self.link(cards, pictures, ("junction",))
        self.assertEqual(self.h.run(), 1)
        self.assertIn(f" stopped: {cards} is a symbolic link or junction.", self.log_lines()[-1])
        self.assertEqual({p.name: p.read_bytes() for p in pictures.iterdir()}, mine)

    def test_pre_release_copy_that_is_a_link_is_not_used(self):
        media_dir = self.device_dir() / "media"
        media_dir.mkdir(parents=True)
        outside = self.h.archive.parent / "photo.png"
        outside.write_bytes(PNG_1X1)
        try:
            os.symlink(outside, media_dir / "images-upload_ab12c_3d.png")
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"a link to a file needs a symbolic link, which this system does not let the test make "
                          f"({type(e).__name__}); a junction can only point to a folder")
        self.assertIsNone(archive.legacy_media(str(self.h.root / "images" / "upload_ab12c_3d.png"), media_dir))


class MarkerContent(LogbookCase):
    """A marker that is valid JSON but not what this device wrote."""

    def marker(self) -> Path:
        return self.device_dir() / archive.MARKER

    def damaged_message(self) -> str:
        return (f"The folder {self.device_dir()} has a damaged .hermes-logbook.json, so it is not clear which device "
                "it belongs to. If this device owns the name 'TestBox' and no other device runs the logbook for it, "
                "run setup_device.py --take-over. Otherwise give this device a different name with "
                "setup_device.py --device-name.")

    def test_device_id_that_is_not_text_is_a_damaged_marker(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        good = self.marker().read_bytes()
        other = FakeHermes()  # a second device with the same name: "another device" would mislead its user
        self.addCleanup(other.close)
        other.add(bread_chat("test-chat-other"))
        other.settings(archive_root=str(self.h.archive))
        self.marker().write_text(json.dumps({"device": "TestBox", "device_uid": 12345}), encoding="utf-8")
        before = self.files()
        self.assertEqual(other.run(), 1)
        self.assertTrue(self.log_lines(other)[-1].endswith(f" stopped: {self.damaged_message()}"),
                        self.log_lines(other)[-1])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.h.run(), 0, "the device whose state proves the folder is its own repairs it")
        self.assertEqual(self.marker().read_bytes(), good)
        self.assertIn(f" repaired .hermes-logbook.json in {self.device_dir()} (it was damaged); this device's state "
                      "shows the folder is its own", "\n".join(self.log_lines()))

    def test_marker_with_another_device_name_is_corrected(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        good = self.marker().read_bytes()
        self.marker().write_text(json.dumps({"tool": "hermes-logbook", "format": 1, "device": "Desktop",
                                             "device_uid": self.uid()}), encoding="utf-8")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.marker().read_bytes(), good)
        corrected = [x for x in self.log_lines() if " corrected " in x]
        self.assertEqual(len(corrected), 1)
        self.assertTrue(corrected[0].endswith(f" corrected .hermes-logbook.json in {self.device_dir()}: it named this "
                                              "device 'Desktop', not 'TestBox'"), corrected[0])
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len([x for x in self.log_lines() if " corrected " in x]), 1, "only once")

    @unittest.skipUnless(C.IS_WINDOWS, "only Windows paths ignore case")
    def test_folder_named_in_another_case(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        stored = json.loads(self.state_file().read_text("utf-8"))
        typed = Path(str(self.device_dir()).upper().replace("\\", "/"))
        self.assertTrue(archive.archived_here(typed, stored))
        self.assertTrue(archive.state_proves(typed, {"device_uid": self.uid()}, stored))

    def test_state_without_one_listed_page_proves_nothing(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        state = json.loads(self.state_file().read_text("utf-8"))
        for entry in state["chats"].values():
            entry["fp"] = None  # every entry waits for a rebuild, so none of them counts
        self.state_file().write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(state["archive"] == str(self.device_dir()) and state["device_uid"] == self.uid())
        self.marker().write_bytes(b"{}")
        before = self.files()
        self.assertEqual(self.h.run(), 1)
        self.assertTrue(self.log_lines()[-1].endswith(f" stopped: {self.damaged_message()}"), self.log_lines()[-1])
        self.assertEqual(self.files(), before)


class OneDamagedThing(LogbookCase):
    """One damaged database, row or file: the rest of the run goes on, and the next run is not stuck."""

    def card_pages(self) -> list:
        return sorted(p.name for p in (self.device_dir() / "contents" / "cards").rglob("*.html"))

    def test_damaged_chat_database_in_one_profile(self):
        shot = self.add_shot_chat("test-chat-work", profile="work")
        self.h.add(bread_chat())
        board = self.h.board()
        board.card("t_0001", "Plan the garden")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        work_page = {c["k"]: c["f"] for c in self.catalog()["chats"]}["work/test-chat-work"]
        [copy] = self.media()
        shot.unlink()
        db = self.h.home("work") / "state.db"
        good = db.read_bytes()
        notes = self.h.archive.parent / "notes.db"
        con = sqlite3.connect(notes)
        con.execute("create table notes (id text)")
        con.commit()
        con.close()
        damages = (("not a database", b"not a database\n" * 400, "DatabaseError: file is not a database"),
                   ("empty", b"", "no sessions table with id and message_count columns"),
                   ("cut off", good[:len(good) // 2], "DatabaseError: database disk image is malformed"),
                   ("no sessions table", notes.read_bytes(), "no sessions table with id and message_count columns"))
        for i, (what, data, why) in enumerate(damages):
            with self.subTest(damage=what):
                db.write_bytes(data)
                self.h.update("test-chat-bread", title=f"Bread notes {i}")
                board.card(f"t_1{i}", f"Card {i}")
                start = len(self.log_lines())
                self.assertEqual(self.h.run(), 3, "some items were not updated")
                lines = self.log_lines()[start:]
                self.assertIn(f" profile work: could not read {db} ({why}) in this run; its 1 archived chat(s) "
                              "and their screenshots are kept", "\n".join(lines))
                self.assertRegex(lines[-1], r" failed=1 removed=1 ", "removed: the renamed chat's old page")
                self.assertIn(work_page, self.pages())
                self.assertEqual(self.media(), [copy])
                titles = {c["k"]: c["t"] for c in self.catalog()["chats"]}
                self.assertEqual(titles, {"default/test-chat-bread": f"Bread notes {i}",
                                          "work/test-chat-work": "Attached in the desktop app"})
                self.assertTrue(any(p.startswith(f"t_1{i}-") for p in self.card_pages()), "Kanban goes on too")
        db.write_bytes(good)
        self.h.update("test-chat-work", profile="work", message_count=3)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.shown("work/test-chat-work"), [f"media/{copy}"])

    def test_odd_values_in_chat_rows(self):
        self.h.add(bread_chat("test-chat-iso"), last_activity_at="2026-01-01T12:05:00Z")
        self.h.add(bread_chat("test-chat-count"), message_count="many")
        self.h.add(bread_chat("test-chat-utf8"))
        self.h.add(bread_chat("test-chat-blob"), title=b"Blob \xff title")
        con = sqlite3.connect(self.h.root / "state.db")
        con.execute("update sessions set title = cast(? as text) where id = 'test-chat-utf8'", (b"Bad \xff title",))
        con.commit()
        con.close()
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        chats = {c["k"]: c for c in self.catalog()["chats"]}
        self.assertEqual(sorted(chats), [f"default/test-chat-{x}" for x in ("blob", "count", "iso", "utf8")])
        self.assertEqual(chats["default/test-chat-iso"]["l"], T0 + 300)
        self.assertEqual(chats["default/test-chat-utf8"]["t"], "Bad � title")
        self.assertEqual(chats["default/test-chat-blob"]["t"], "Blob � title")
        self.assertEqual(len(json.loads(self.state_file().read_text("utf-8"))["chats"]), 4, "the state is saved")
        self.assertEqual(self.h.run(), 0)
        self.assertRegex(self.log_lines()[-1], r" updated=0 renamed=0 failed=0 ", "so the next run has nothing to do")

    def test_export_error_the_console_cannot_show_and_that_quotes_a_key(self):
        self.h.add(bread_chat())
        bad = self.h.root / "bad_hermes.py"
        bad.write_text("import sys\nsys.stderr.buffer.write('\\u274c Session export failed: api_key=%s\\n'"
                       ".encode('utf-8'))\nsys.exit(1)\n" % FAKE_OPENAI_KEY, encoding="utf-8")
        self.h.settings(hermes_command=[sys.executable, "-I", "-B", str(bad)])
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)  # a pipe in a legacy code page
        with redirect_stdout(console), redirect_stderr(io.StringIO()), \
                mock.patch.object(archive.K, "hermes_redactor", return_value=None):
            code = archive.main(["--hermes-home", str(self.h.root)])
        self.assertEqual(code, 3)
        reason = "Session export failed: api_key=[REDACTED]"
        self.assertIn(f" could not update default/test-chat-bread: ❌ {reason}", "\n".join(self.log_lines()))
        printed = raw.getvalue().decode("cp1252")
        self.assertIn(f" could not update default/test-chat-bread: ? {reason}", printed)
        self.assertNotIn(FAKE_OPENAI_KEY, printed + "\n".join(self.log_lines()))

    def test_state_of_the_wrong_type(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.board().card("t_0001", "Plan the garden")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        [copy], pages, cards = self.media(), self.pages(), self.card_pages()
        shot.unlink()
        for damage in ("[]", "null", '"x"', '{"chats": [1]}', '{"chats": {"default/test-chat-shot": "y"}}',
                       '{"cards": [1], "boards": 5}'):
            with self.subTest(damage=damage):
                self.state_file().write_text(damage, encoding="utf-8")
                start = len(self.log_lines())
                self.assertEqual(self.h.run(), 0)
                self.assertTrue(any("state.json" in x and "is deleted in this run" in x
                                    for x in self.log_lines()[start:]), self.log_lines()[start:])
                for _ in range(2):  # the run that found the damage, then the next one
                    self.assertEqual((self.pages(), self.media(), self.card_pages()), (pages, [copy], cards))
                    self.assertEqual(self.shown("default/test-chat-shot"), [f"media/{copy}"])
                    self.assertEqual(self.h.run(), 0)

    def test_state_entries_of_the_wrong_type(self):
        shot = self.add_shot_chat("test-chat-shot")
        self.h.board().card("t_0001", "Plan the garden")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        [copy], pages, cards = self.media(), self.pages(), self.card_pages()
        shot.unlink()
        good = self.state_file().read_text("utf-8")
        chat, card = "default/test-chat-shot", "default/t_0001"
        chat_line = "state.json had 1 damaged chat entry(s); no chat page or screenshot copy is deleted in this run"
        card_line = "state.json had 1 damaged card or board entry(s); no card page is deleted in this run"
        damages = [(("chats", chat, "file"), 5, chat_line), (("chats", chat, "file"), "../../x.html", chat_line),
                   (("chats", chat, "media"), [1], chat_line), (("chats", chat, "fp"), 7, chat_line),
                   (("chats", chat, "meta"), "x", chat_line), (("chats", chat, "fb"), "yes", chat_line),
                   (("chats", chat, "meta", "last_activity_at"), "2026-01-01T12:01:00Z", None),
                   (("cards", card, "file"), 5, card_line), (("cards", card, "tile"), [], card_line),
                   (("boards", "default", "name"), 5, card_line), (("kanban_missing",), [1], None)]
        for where, value, line in damages:
            with self.subTest(where=where, value=value):
                state = json.loads(good)
                parent = state
                for k in where[:-1]:
                    parent = parent[k]
                parent[where[-1]] = value
                self.state_file().write_text(json.dumps(state), encoding="utf-8")
                start = len(self.log_lines())
                self.assertEqual(self.h.run(), 0)
                if line:
                    self.assertIn(f"  {line}", "\n".join(self.log_lines()[start:]))
                for _ in range(2):  # the run that found the damage, then the next one
                    self.assertEqual((self.pages(), self.media(), self.card_pages()), (pages, [copy], cards))
                    self.assertEqual(self.shown(chat), [f"media/{copy}"])
                    self.assertEqual(self.h.run(), 0)
        self.assertFalse((self.h.archive.parent / "x.html").exists())

    def test_ocr_cache_of_the_wrong_type(self):
        self.add_shot_chat("test-chat-shot")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        cache = self.h.root / "hermes-logbook" / "ocr-cache.json"
        for damage, why in (("[]", "not a JSON object"), ("null", "not a JSON object"), ('"x"', "not a JSON object"),
                            ("garbage", "not valid JSON"), ('{"img-1": 5}', None)):
            with self.subTest(damage=damage):
                cache.write_text(damage, encoding="utf-8")
                self.h.update("test-chat-shot", message_count=len(damage) + 10)
                start = len(self.log_lines())
                self.assertEqual(self.h.run(), 0)
                logged = [x for x in self.log_lines()[start:] if "ocr-cache.json" in x]
                expected = [f"ocr-cache.json was damaged ({why}); screenshot text is read again for chats that "
                            "are rebuilt"] if why else []
                self.assertEqual([x.split(" ", 2)[2].strip() for x in logged], expected)
                self.assertIsInstance(json.loads(cache.read_text("utf-8")), dict)

    def test_hermes_command_that_is_gone_and_no_other(self):
        self.h.add(bread_chat())
        self.h.add(tricky_chat())
        board = self.h.board()
        board.card("t_0001", "Plan the garden")
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        pages = self.pages()
        self.h.settings(device_uid=self.uid(), hermes_command=[str(self.h.root / "old-install" / "hermes.exe")])
        self.h.update("test-chat-bread", message_count=9)
        self.h.update("test-chat-tricky", message_count=30)
        board.card("t_0002", "Water the garden")
        start = len(self.log_lines())
        with no_hermes_on_path(), mock.patch.object(Path, "home", return_value=self.h.root / "user-home"):
            self.assertEqual(self.h.run(), 3, "some items were not updated")
        lines = self.log_lines()[start:]
        self.assertEqual([x.split(" ", 2)[2] for x in lines if "could not update" in x],
                         ['  could not update chats: Could not find the Hermes command. Set "hermes_command" in the '
                          "settings file."], "one line, not one per chat")
        self.assertRegex(lines[-1], r" chats=2 cards=2 .* failed=2 removed=0 ")
        self.assertEqual(self.pages(), pages, "the old pages are kept")
        self.assertTrue(any(p.startswith("t_0002-") for p in self.card_pages()), "Kanban goes on")

    def test_console_that_went_away(self):
        self.h.add(bread_chat())
        self.h.settings()

        class Gone(io.StringIO):
            def write(self, s):
                raise BrokenPipeError(32, "Broken pipe")  # the program that read the output has exited
        with redirect_stdout(Gone()), redirect_stderr(io.StringIO()), \
                mock.patch.object(archive.K, "hermes_redactor", return_value=None):
            self.assertEqual(archive.main(["--hermes-home", str(self.h.root)]), 0)
        self.assertRegex(self.log_lines()[-1], r" chats=1 .* failed=0 ")


class DamagedSettings(LogbookCase):
    """settings.json that is empty, not JSON, not an object, or has values of the wrong type."""

    CASES = ((b"", "not valid JSON"), (b"{not json", "not valid JSON"), (b"null", "not a JSON object"),
             (b"[]", "not a JSON object"), (b'"x"', "not a JSON object"),
             (b"{}", 'no "device_name"; no "device_uid"; no "archive_root"'))
    WRONG_TYPES = (("include_system_prompt", "false", "true or false"), ("ocr", "false", "true or false"),
                   ("kanban", "false", "true or false"),
                   ("profiles", "default", '"all" or a list of one or more profile names'),
                   ("profiles", [], '"all" or a list of one or more profile names'),
                   ("exclude_sources", "cli", "a list of names"), ("interval_minutes", "30", "a whole number"),
                   ("device_name", 123, "a valid device name"), ("archive_root", None, "text that is not empty"),
                   ("hermes_command", 5, "null, a command or a list of words"))

    def cases(self) -> list:
        good = json.loads(self.h.settings().read_text("utf-8"))
        return list(self.CASES) + [(json.dumps(dict(good, **{k: v})).encode(), f'"{k}" must be {want}')
                                   for k, v, want in self.WRONG_TYPES]

    def test_runs_stop_with_one_clear_line(self):
        self.h.add(bread_chat())
        path = self.h.root / "hermes-logbook" / "settings.json"
        for data, why in self.cases():
            with self.subTest(data=data):
                path.write_bytes(data)
                code, printed = self.run_loud()
                self.assertEqual(code, 2, "exit code 2: not set up")
                self.assertNotIn("Traceback", printed)
                self.assertTrue(self.log_lines()[-1].endswith(
                    f" not set up: The settings file {path} is damaged ({why}). Run scripts/setup_device.py again "
                    "to repair it."), self.log_lines()[-1])
                self.assertFalse(self.device_dir().exists(), "nothing is written")

    def test_missing_settings_have_their_own_line(self):
        self.assertEqual(self.h.run(), 2)
        path = self.h.root / "hermes-logbook" / "settings.json"
        self.assertTrue(self.log_lines()[-1].endswith(
            f" not set up: This device is not set up yet (no {path}). Run scripts/setup_device.py first."))

    def test_search_without_settings(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            search.main(["--hermes-home", str(self.h.root), "--list"])
        self.assertEqual(stop.exception.code, 2, "exit code 2: not set up, as for archive.py")
        self.assertEqual(err.getvalue().strip(), "No archive folder set up on this device. Use --archive-folder PATH, "
                                                 "or run setup_device.py first.")

    def test_search_stops_with_the_same_message(self):
        path = self.h.root / "hermes-logbook" / "settings.json"
        for data, why in self.cases():
            with self.subTest(data=data):
                path.write_bytes(data)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                    search.main(["--hermes-home", str(self.h.root), "--list"])
                self.assertEqual(stop.exception.code, 2)
                self.assertEqual(err.getvalue().strip(), f"The settings file {path} is damaged ({why}). Run "
                                                         "scripts/setup_device.py again to repair it.")


class PagesAndNames(LogbookCase):
    def test_a_key_in_a_chat_title_is_masked_everywhere(self):
        chat = bread_chat()
        chat["title"] = f"Deploy with {FAKE_OPENAI_KEY} today"
        self.h.add(chat)
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.pages(), ["2026-01-01-deploy-with-redacted-today-bread.html"])
        self.assertEqual(self.catalog()["chats"][0]["t"], "Deploy with [REDACTED] today")
        piece = FAKE_OPENAI_KEY[8:20].lower()
        for p in [*self.device_dir().rglob("*"), self.state_file()]:
            if p.is_file():
                self.assertNotIn(piece, p.read_text("utf-8", "replace").lower(), p)

    def test_basic_view_is_the_masked_text_of_hermess_export(self):
        chat = bread_chat()
        chat.update(_broken=True, _html=(
            "<html><head><script>alert(1)</script></head><body><header>Chat export</header>"
            f"<p>my key {FAKE_OPENAI_KEY}</p><img src=x onerror=alert(2)></body></html>"))
        self.h.add(chat)
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        html = (self.device_dir() / "contents" / self.pages()[0]).read_text("utf-8")
        self.assertEqual(R.page_data_from_html(html)["basic"], "Chat export\n\nmy key [REDACTED]")
        for gone in (FAKE_OPENAI_KEY, "alert(", "onerror", "'unsafe-inline' 'self'"):
            self.assertNotIn(gone, html)
        self.assertTrue(self.catalog()["chats"][0]["fb"])
        self.assertTrue(any(" using basic view (" in line for line in self.log_lines()))

    def test_deeply_nested_tool_output_is_shown_as_text(self):
        chat = bread_chat()
        chat["messages"][2]["content"] = "[" * 100000 + "]" * 100000
        self.h.add(chat)
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.assertFalse(self.catalog()["chats"][0]["fb"], "not the basic view")

    def test_page_dates_do_not_follow_the_time_zone(self):
        code = "import archive; print(archive.day(%r))" % T0  # 2026-01-01 12:00 UTC
        dates = set()
        for tz in ("NZD-13", "PST8"):  # 2026-01-02 01:00 and 2026-01-01 04:00 there
            r = subprocess.run([sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                                + code, str(SCRIPTS)], capture_output=True, text=True, env=dict(os.environ, TZ=tz))
            self.assertEqual(r.returncode, 0, r.stderr)
            dates.add(r.stdout.strip())
        self.assertEqual(dates, {"2026-01-01"})

    def test_a_page_named_with_another_date_is_renamed(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        [name] = self.pages()
        older = "2026-01-02" + name[len("2026-01-01"):]
        for render_key in ("same", "older version"):
            with self.subTest(render_key=render_key):
                (self.device_dir() / "contents" / name).rename(self.device_dir() / "contents" / older)
                state = json.loads(self.state_file().read_text("utf-8"))
                state["chats"]["default/test-chat-bread"]["file"] = older
                if render_key != "same":
                    state["render_key"] = render_key
                self.state_file().write_text(json.dumps(state), encoding="utf-8")
                self.assertEqual(self.h.run(), 0)
                self.assertEqual(self.pages(), [name])
                self.assertEqual(self.catalog()["chats"][0]["f"], name)
                search_js = R.parse_data_js((self.device_dir() / "contents" / "data" / "search.js").read_text("utf-8"))
                self.assertEqual(search_js["default/test-chat-bread"]["f"], name)

    def test_updated_time_carries_its_offset(self):
        self.h.add(bread_chat())
        self.h.settings()
        self.assertEqual(self.h.run(), 0)
        self.assertRegex(self.catalog()["updated"], r"^\d{4}-\d\d-\d\d \d\d:\d\d UTC[+-]\d{4}$")

    def test_a_name_changed_only_in_case_keeps_the_folders_spelling(self):
        self.h.add(bread_chat())
        settings = self.h.settings(device="Laptop")
        self.assertEqual(self.h.run(), 0)
        if not (self.h.archive / "LAPTOP").is_dir():
            self.skipTest("this file system tells upper and lower case apart")
        s = json.loads(settings.read_text("utf-8"))
        settings.write_text(json.dumps(dict(s, device_name="LAPTOP")), encoding="utf-8")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual([p.name for p in self.h.archive.iterdir()], ["Laptop"])
        index = (self.device_dir("Laptop") / "INDEX.html").read_text("utf-8")
        self.assertIn('{"self":"Laptop","devices":["Laptop"]', index, "listed once, by the folder's name")
        catalog = (self.device_dir("Laptop") / "contents" / "data" / "catalog.js").read_text("utf-8")
        self.assertIn('.catalog||{})["Laptop"]=', catalog)
        self.assertEqual(json.loads((self.device_dir("Laptop") / archive.MARKER).read_text("utf-8"))["device"],
                         "Laptop")
        self.assertEqual(C.device_folder(self.h.archive, "laptop"), self.h.archive / "Laptop")
        self.assertEqual(C.device_folder(self.h.archive, "Desktop"), self.h.archive / "Desktop")


if __name__ == "__main__":
    unittest.main()
