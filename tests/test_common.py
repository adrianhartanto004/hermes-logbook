"""Secret masking, device names, which screenshot files may be copied, and read-only database access."""
from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import (FAKE_GITHUB_TOKEN, FAKE_OPENAI_KEY, PNG_1X1, close_wal_database, data_url, folder_link,
                     json_reads_deep, make_png, nested_list, no_hermes_on_path)

import logbook_common as C


class Masking(unittest.TestCase):
    def test_known_formats(self):
        for secret in (FAKE_OPENAI_KEY, FAKE_GITHUB_TOKEN, "AKIA" + "Q" * 16, "AIza" + "x" * 33,
                       "xoxb-" + "1" * 12, "1234567890:AA" + "b" * 33):
            out = C.mask_secrets(f"before {secret} after")
            self.assertNotIn(secret, out)
            self.assertIn("[REDACTED]", out)

    def test_key_value_and_bearer(self):
        pw = "hunter2" + "-correct-horse"
        self.assertNotIn(pw, C.mask_secrets(f"password = {pw}"))
        self.assertNotIn(pw, C.mask_secrets(f'"api_key": "{pw}"'))
        tok = "Q" * 30
        self.assertNotIn(tok, C.mask_secrets(f"Authorization: Bearer {tok}"))

    def test_private_key_block(self):
        block = "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----"
        self.assertEqual(C.mask_secrets(block), "[REDACTED]")

    def test_keys_shortened_by_hermes(self):
        def short(head, tail):  # assembled at run time so the repo holds no key-like text
            return head + "..." + tail
        for text in (
            f"my key is {short('sk-' + 'pro', 'a1b2')}.",
            f"Using OpenRouter: {short('sk-' + 'or-v1', 'Zx9q')}",
            f"OPENAI_API_KEY: {short('sk-' + 'p', '7890')}",
            f"jwt {short('eyJ' + 'hbG', 'Xy_9')}",
            f"pat {short('git' + 'hub', 'abcd')}",
            f"aws {short('AKIA' + 'IO', 'MPLE')}",
            f"sendgrid {short('SG.' + 'abc', 'wxyz')}",
            f"DB_PASSWORD={short('Summer', 'Days')}",
            '"clientSecret": "' + short("Qw3!rt", "Zx9#") + '"',
            f"Authorization: Bearer {short('abcdef', 'wxyz')}",
            f"X-Api-Key: {short('Abcd12', 'wxyz')}",
            "https://" + short("abcd12", "9xyz") + "@example.com/repo.git",
            "line one\\n" + short("sk-" + "pro", "a1b2") + "\\n",
            f"token {short('q1w2e3', 'r4t5')}",
        ):
            out = C.mask_secrets(text)
            self.assertIn("[REDACTED]", out, text)
            self.assertNotIn("...", out, text)

    def test_gaps_left_by_hermes(self):
        secret_part = "Q1w2" * 11
        for text in ("SG" + "." + "abc" + "..." + "wxyz" + "." + secret_part,
                     "SG" + "." + "Ab1" * 7 + "." + secret_part):
            self.assertNotIn(secret_part, C.mask_secrets(f"sendgrid {text} done"))
        pw = "hunter2" + "-correct-horse"
        for text in (f"db_password={pw} (see https://example.com)", f"dbPassword: {pw}"):
            self.assertNotIn(pw, C.mask_secrets(text))

    def test_ordinary_dots_untouched(self):
        for text in ("wait...what", "Thanks...that works", "git diff origin...HEAD", "git log master...HEAD",
                     "see v1.2.3...v1.3 for changes", "fn(...args)", "[...items]", "{...props}", "Loading...",
                     "for i in 0...9", "from 2020...2024", "Hmm... okay", "Note: wait...what", "src/...main",
                     "a1b2c3d...e4f5a6b", "----...----"):
            self.assertEqual(C.mask_secrets(text), text)

    def test_normal_text_untouched(self):
        text = "The password field is empty. Use a token bucket. Ask Ken."
        self.assertEqual(C.mask_secrets(text), text)


class DeviceNames(unittest.TestCase):
    def test_valid(self):
        for name in ("PC", "Macbook", "Work laptop", "linux-box_2", "a"):
            self.assertEqual(C.validate_device_name(f"  {name} "), name)

    def test_invalid(self):
        for name in ("", "../x", "a/b", "a\\b", "con", "contents", ".hidden", "x" * 41, "trailing-"):
            with self.assertRaises(ValueError, msg=name):
                C.validate_device_name(name)

    def test_windows_device_names_are_reserved_with_any_extension(self):
        for name in ("COM0", "lpt0", "LPT9", "CON.txt", "nul.tar.gz", "Com1 .home", "PRN.my laptop", "aux.2",
                     "COM¹", "LPT³"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                C.validate_device_name(name)
        for name in ("COM10", "LPT10", "Console", "contents.old", "data2", "my.con", "nullbox"):
            with self.subTest(name=name):
                self.assertEqual(C.validate_device_name(name), name)


class MediaSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "home"
        (self.root / "cache" / "documents").mkdir(parents=True)
        (self.root / "state.db").write_bytes(b"")
        self.outside = base / "outside"
        self.outside.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_real_images_inside_hermes_cache(self):
        good = self.root / "cache" / "documents" / "shot.png"
        good.write_bytes(PNG_1X1)
        fake = self.root / "cache" / "documents" / "notes.png"
        fake.write_bytes(b"not really an image")
        elsewhere = self.outside / "photo.png"
        elsewhere.write_bytes(PNG_1X1)
        text = self.root / "cache" / "documents" / "secrets.txt"
        text.write_text("x")
        roots = C.media_roots(self.root)
        self.assertEqual(C.safe_media_source(str(good), roots), Path(os.path.realpath(good)))
        self.assertIsNone(C.safe_media_source(str(fake), roots))
        self.assertIsNone(C.safe_media_source(str(elsewhere), roots))
        self.assertIsNone(C.safe_media_source(str(text), roots))
        self.assertIsNone(C.safe_media_source("relative/shot.png", roots))
        sneaky = self.root / "cache" / ".." / ".." / "outside" / "photo.png"
        self.assertIsNone(C.safe_media_source(str(sneaky), roots))

    def test_desktop_images_folder(self):
        images = self.root / "images"
        images.mkdir()
        good = images / "upload_ab12c_3d.png"
        good.write_bytes(PNG_1X1)
        big = images / "huge.png"
        big.write_bytes(PNG_1X1)
        roots = C.media_roots(self.root)
        self.assertEqual(C.safe_media_source(str(good), roots), Path(os.path.realpath(good)))
        with mock.patch.object(C, "MAX_IMAGE_BYTES", len(PNG_1X1) - 1):
            self.assertIsNone(C.safe_media_source(str(big), roots))
        lookalike = self.root / "images-old" / "a.png"
        lookalike.parent.mkdir()
        lookalike.write_bytes(PNG_1X1)
        self.assertIsNone(C.safe_media_source(str(lookalike), roots))
        elsewhere = self.outside / "photo.png"
        elsewhere.write_bytes(PNG_1X1)
        link = images / "link.png"
        try:
            os.symlink(elsewhere, link)
        except (OSError, NotImplementedError):
            self.skipTest("this account cannot create symbolic links")
        self.assertIsNone(C.safe_media_source(str(link), roots), "a link out of the folder is not followed")

    def test_media_name_is_content_based(self):
        a = self.outside / "a.PNG"
        a.write_bytes(PNG_1X1)
        b = self.outside / "b.png"
        b.write_bytes(PNG_1X1)
        self.assertEqual(C.media_name(a), C.media_name(b))
        self.assertRegex(C.media_name(a), r"^img-[0-9a-f]{20}\.png$")


class InlineImages(unittest.TestCase):
    def test_png_data_url_decoded_with_content_name(self):
        png = make_png(shade=10)
        data, name = C.image_from_data_url(data_url(png))
        self.assertEqual(data, png)
        self.assertEqual(name, f"img-{hashlib.sha256(png).hexdigest()[:20]}.png")
        self.assertEqual(C.image_from_data_url(data_url(png, "IMAGE/PNG"))[0], png)

    def test_name_follows_the_bytes_not_the_label(self):
        jpeg = bytes.fromhex("ffd8ffe0") + b"\0" * 12
        self.assertTrue(C.image_from_data_url(data_url(jpeg, "image/png"))[1].endswith(".jpg"))

    def test_refused(self):
        png = make_png()
        too_big = data_url(png)
        cases = {
            "bad base64": data_url(png)[:-3] + "!!=",
            "cut short": data_url(png)[:-1],
            "svg": data_url(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"),
            "not an image type": data_url(png, "text/plain"),
            "image type, other bytes": data_url(b"hello there, not a picture"),
            "bitmap": data_url(b"BM" + b"\0" * 30, "image/png"),
            "web link": "https://example.com/picture.png",
            "not text": None,
        }
        for name, url in cases.items():
            with self.subTest(name):
                self.assertIsNone(C.image_from_data_url(url))
        with mock.patch.object(C, "MAX_IMAGE_BYTES", len(png) - 1):
            self.assertIsNone(C.image_from_data_url(too_big), "too big after decoding")
        with mock.patch.object(C, "MAX_IMAGE_BYTES", 10), mock.patch.object(C.base64, "b64decode") as decode:
            self.assertIsNone(C.image_from_data_url(too_big))
            decode.assert_not_called()


class ImageSizes(unittest.TestCase):
    """Made-up image headers: only the bytes image_size reads, padded to a plausible length."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def size_of(self, data: bytes, name="x.bin"):
        p = Path(self.tmp.name) / name
        p.write_bytes(data + bytes(64))
        return C.image_size(p)

    def test_png_gif_bmp(self):
        self.assertEqual(self.size_of(PNG_1X1), (1, 1))
        png = bytes.fromhex("89504e470d0a1a0a0000000d49484452") + (800).to_bytes(4, "big") + (600).to_bytes(4, "big")
        self.assertEqual(self.size_of(png), (800, 600))
        gif = b"GIF89a" + (640).to_bytes(2, "little") + (480).to_bytes(2, "little")
        self.assertEqual(self.size_of(gif), (640, 480))
        bmp = b"BM" + bytes(12) + (40).to_bytes(4, "little") + (300).to_bytes(4, "little") + (-200).to_bytes(
            4, "little", signed=True)
        self.assertEqual(self.size_of(bmp), (300, 200), "top-down bitmaps store a negative height")
        old_bmp = b"BM" + bytes(12) + (12).to_bytes(4, "little") + (30).to_bytes(2, "little") + (20).to_bytes(2, "little")
        self.assertEqual(self.size_of(old_bmp), (30, 20))

    def test_jpeg(self):
        jpeg = bytes.fromhex("ffd8ffe000104a46494600010100000100010000"
                             "ffc0001108025803200301110002110103110100")
        self.assertEqual(self.size_of(jpeg), (800, 600))
        self.assertIsNone(self.size_of(bytes.fromhex("ffd8ffd9")), "no size before the end of the image")

    def test_webp(self):
        def riff(kind: bytes, body: bytes) -> bytes:
            return b"RIFF" + (100).to_bytes(4, "little") + b"WEBP" + kind + (len(body)).to_bytes(4, "little") + body
        vp8x = riff(b"VP8X", bytes(4) + (1023).to_bytes(3, "little") + (767).to_bytes(3, "little"))
        self.assertEqual(self.size_of(vp8x), (1024, 768))
        bits = (400 - 1) | ((300 - 1) << 14)
        vp8l = riff(b"VP8L", bytes([0x2F]) + bits.to_bytes(4, "little"))
        self.assertEqual(self.size_of(vp8l), (400, 300))
        vp8 = riff(b"VP8 ", bytes(3) + bytes([0x9D, 0x01, 0x2A]) + (320).to_bytes(2, "little") + (240).to_bytes(2, "little"))
        self.assertEqual(self.size_of(vp8), (320, 240))

    def test_not_an_image(self):
        self.assertIsNone(self.size_of(b"just some text"))
        self.assertIsNone(self.size_of(b"GIF89a"[:4]), "zero size is no size")
        self.assertIsNone(C.image_size(Path(self.tmp.name) / "missing.png"))


class Paths(unittest.TestCase):
    def test_profile_home_maps_to_root(self):
        self.assertEqual(C.hermes_root("/x/hermes/profiles/work"), Path(os.path.abspath("/x/hermes")))
        self.assertEqual(C.hermes_root("/x/hermes"), Path(os.path.abspath("/x/hermes")))

    def test_relative_profile_home_maps_to_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "hermes"
            (root / "profiles" / "work").mkdir(parents=True)
            cwd = os.getcwd()
            os.chdir(root / "profiles" / "work")
            try:
                found = C.hermes_root(".")
                with mock.patch.dict(os.environ, {"HERMES_HOME": "."}):
                    from_env = C.hermes_root()
            finally:
                os.chdir(cwd)
        self.assertEqual((found, from_env), (root, root))

    def test_windows_tools_without_systemroot(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("SYSTEMROOT", None)
            os.environ["WINDIR"] = r"D:\Win"
            self.assertEqual(C.windows_tool("schtasks.exe"), str(Path(r"D:\Win") / "System32" / "schtasks.exe"))
            os.environ.pop("WINDIR")
            self.assertEqual(C.windows_tool("schtasks.exe"), str(Path(r"C:\Windows") / "System32" / "schtasks.exe"))


REAL_CONNECT = sqlite3.connect


class AtomicWrites(unittest.TestCase):
    def test_bytes_reach_the_disk_before_the_rename(self):
        calls, real_replace = [], os.replace

        def replace(a, b):
            calls.append("replace")
            real_replace(a, b)
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(C.os, "fsync", side_effect=lambda fd: calls.append("fsync")), \
                mock.patch.object(C.os, "replace", side_effect=replace):
            C.atomic_write_bytes(Path(td) / "state.json", b"{}")
            self.assertEqual((Path(td) / "state.json").read_bytes(), b"{}")
        # Then the folder, so the rename itself survives a power cut (Windows cannot open a folder for this).
        self.assertEqual(calls, ["fsync", "replace"] + ([] if C.IS_WINDOWS else ["fsync"]))

    def test_missing_folder_is_not_made(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                C.atomic_write_text(Path(td) / "unplugged" / "INDEX.html", "x")
            self.assertEqual(list(Path(td).iterdir()), [])


class JsonDepth(unittest.TestCase):
    def test_depth_of_plain_and_nested_values(self):
        self.assertEqual(C.json_depth("text"), 0)
        self.assertEqual(C.json_depth([]), 1)
        self.assertEqual(C.json_depth({"a": [1, {"b": []}], "c": "x"}), 4)
        self.assertEqual(C.json_depth(nested_list(C.JSON_DEPTH_LIMIT)), C.JSON_DEPTH_LIMIT)

    def test_stops_one_past_the_limit(self):
        self.assertEqual(C.json_depth(nested_list(C.JSON_DEPTH_LIMIT + 1)), C.JSON_DEPTH_LIMIT + 1)
        start = time.monotonic()
        self.assertEqual(C.json_depth(nested_list(100000)), C.JSON_DEPTH_LIMIT + 1)
        self.assertEqual(C.json_depth(nested_list(5), limit=3), 4)
        self.assertLess(time.monotonic() - start, 5)

    def test_wide_shallow_data(self):
        wide = {f"k{i}": [i, {"v": str(i)}] for i in range(100000)}
        self.assertEqual(C.json_depth(wide), 3)
        self.assertEqual(C.loads_json(json.dumps(wide)), wide)

    def test_loads_json_rejects_data_nested_past_the_limit(self):
        at_limit = "[" * C.JSON_DEPTH_LIMIT + "]" * C.JSON_DEPTH_LIMIT
        self.assertEqual(C.loads_json(at_limit), nested_list(C.JSON_DEPTH_LIMIT))
        with self.assertRaisesRegex(ValueError, "nested too deeply"):
            C.loads_json("[" + at_limit + "]")
        deep = "[" * 100000 + "]" * 100000
        with json_reads_deep(deep, 100000), self.assertRaisesRegex(ValueError, "nested too deeply"):
            C.loads_json(deep)  # read, as on a large stack
        with mock.patch.object(json, "loads", side_effect=RecursionError), \
                self.assertRaisesRegex(ValueError, "nested too deeply"):
            C.loads_json(deep)  # too deep for the stack

    def test_too_deep_files_read_as_damaged(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            p.write_text('{"a": ' + "[" * 200 + "]" * 200 + "}", encoding="utf-8")
            self.assertEqual(C.read_json(p, "default"), "default")
            with self.assertRaisesRegex(ValueError, "not valid JSON"):
                C.read_json_dict(p)


class Links(unittest.TestCase):
    def lstat(self, tag):
        return mock.patch.object(C.os, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755,
                                                                             st_reparse_tag=tag))

    def test_windows_junctions_and_symbolic_links(self):
        for tag in (0xA0000003, 0xA000000C):  # IO_REPARSE_TAG_MOUNT_POINT (junction), IO_REPARSE_TAG_SYMLINK
            with self.lstat(tag):
                self.assertTrue(C.is_link(r"C:\Users\you\HermesLogbook\PC\contents\media"))

    def test_other_reparse_points_are_folders(self):
        for tag in (0x9000701A, 0):  # a OneDrive online-only folder; no reparse point
            with self.lstat(tag):
                self.assertFalse(C.is_link(r"C:\Users\you\OneDrive\HermesLogbook\PC"))

    def test_real_folder_without_windows_stat_names(self):
        # The stat module of Linux and macOS has no IO_REPARSE_TAG_* names.
        with tempfile.TemporaryDirectory() as td, mock.patch.object(C, "stat", SimpleNamespace(S_ISLNK=stat.S_ISLNK)):
            self.assertFalse(C.is_link(td))
            self.assertFalse(C.is_link(Path(td) / "missing"))

    def test_real_links(self):
        for kind in ("symlink", "junction"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                folder, link = Path(td) / "folder", Path(td) / "link"
                folder.mkdir()
                folder_link(link, folder, (kind,))
                self.assertTrue(C.is_link(link))
                self.assertFalse(C.is_link(folder))
                self.assertFalse(C.is_link(Path(td) / "missing"))
                os.unlink(link)


class ReadOnlyOpen(unittest.TestCase):
    """open_db_readonly on a WAL database like Hermes's state.db and kanban.db."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="logbook-test-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "state.db"
        con = sqlite3.connect(self.db)
        con.execute("pragma journal_mode=wal")
        con.execute("create table sessions (id text)")
        con.execute("insert into sessions values ('test-chat-1')")
        con.commit()
        close_wal_database(con, self.db)
        self.uris = []

    def files(self) -> list:
        return sorted(p.name for p in self.dir.iterdir())

    def sha(self) -> str:
        return hashlib.sha256(self.db.read_bytes()).hexdigest()

    def hold_open(self):
        """Another program with the database open and a saved row that is only in the -wal file."""
        con = sqlite3.connect(self.db)
        con.execute("insert into sessions values ('test-chat-2')")
        con.commit()
        self.addCleanup(con.close)
        self.assertIn("state.db-wal", self.files())
        return con

    def read(self) -> tuple:
        con = C.open_db_readonly(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("insert into sessions values ('x')")
            return con.immutable, [r[0] for r in con.execute("select id from sessions order by id")]
        finally:
            con.close()

    def failing_connect(self, on_ro=None):
        """sqlite3.connect that fails for mode=ro (as on macOS) after calling on_ro, and records every URI."""
        def connect(database, *args, **kwargs):
            self.uris.append(database)
            if "immutable=1" not in database:
                if on_ro:
                    on_ro()
                raise sqlite3.OperationalError("unable to open database file")
            return REAL_CONNECT(database, *args, **kwargs)
        return mock.patch.object(sqlite3, "connect", side_effect=connect)

    def test_closed_wal_database_is_read_without_side_files(self):
        self.assertEqual(self.files(), ["state.db"], "closed cleanly: no -wal or -shm left")
        before = self.sha()
        immutable, rows = self.read()
        self.assertEqual(rows, ["test-chat-1"])
        # Plain mode=ro fails here on macOS and Linux, and leaves a -wal and a -shm behind on Windows.
        self.assertTrue(immutable)
        self.assertEqual(self.files(), ["state.db"])
        self.assertEqual(self.sha(), before)

    def test_open_database_is_read_with_mode_ro(self):
        self.hold_open()
        before = self.sha()
        immutable, rows = self.read()
        self.assertFalse(immutable)
        self.assertEqual(rows, ["test-chat-1", "test-chat-2"], "rows saved only in the -wal are read")
        self.assertEqual(self.sha(), before)

    def test_falls_back_when_the_database_closes_while_opening(self):
        holder = self.hold_open()
        with self.failing_connect(on_ro=lambda: close_wal_database(holder, self.db)):
            immutable, rows = self.read()
        self.assertTrue(immutable)
        self.assertEqual(rows, ["test-chat-1", "test-chat-2"])
        self.assertEqual(["immutable=1" in u for u in self.uris], [False, True])
        self.assertEqual(self.files(), ["state.db"])

    def test_wal_present_and_mode_ro_fails_is_a_clear_error(self):
        self.hold_open()
        with self.failing_connect(), self.assertRaises(C.DatabaseUnreadable) as caught:
            C.open_db_readonly(self.db)
        self.assertIsInstance(caught.exception, sqlite3.OperationalError, "callers that catch sqlite3 errors see it")
        self.assertIn("state.db-wal", str(caught.exception))
        self.assertIn("unable to open database file", str(caught.exception))
        self.assertEqual(len(self.uris), 1)
        self.assertNotIn("immutable=1", self.uris[0])


# Like hermes.exe: a launcher that starts the real program, which inherits the output pipes, and waits for it.
LAUNCHER = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
with open(sys.argv[1], "w") as f:
    f.write(str(child.pid))
child.wait()
"""


def process_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        k32.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return k32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ProcessTree(unittest.TestCase):
    def test_timeout_kills_the_child_of_a_launcher(self):
        with tempfile.TemporaryDirectory() as td:
            launcher, pid_file = Path(td) / "launcher.py", Path(td) / "child.pid"
            launcher.write_text(LAUNCHER, encoding="utf-8")
            start = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                C.run_hidden([sys.executable, "-I", "-B", str(launcher), str(pid_file)], timeout=3)
            self.assertLess(time.monotonic() - start, 15, "the timeout fires while the child holds the pipes")
            pid = int(pid_file.read_text(encoding="utf-8"))
            # On Windows os.kill ends the process; elsewhere SIGKILL. Only for a child this test failed to stop.
            self.addCleanup(lambda: process_alive(pid) and os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM)))
            deadline = time.monotonic() + 10
            while process_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(process_alive(pid), "the launcher's child is killed too")


class FindHermes(unittest.TestCase):
    def test_configured_command_that_is_gone_is_looked_for_again(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            found = root / "bin" / ("hermes.exe" if C.IS_WINDOWS else "hermes")
            found.parent.mkdir()
            found.write_bytes(b"")
            with no_hermes_on_path():
                configured = [sys.executable, "-m", "hermes"]
                self.assertEqual(C.find_hermes(root, configured), configured)
                self.assertEqual(C.find_hermes(root, [str(root / "gone" / "hermes.exe")]), [str(found)])
                self.assertEqual(C.find_hermes(root, str(root / "gone" / "hermes")), [str(found)])


class LogLines(unittest.TestCase):
    def test_line_the_console_cannot_show_still_reaches_the_file(self):
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)
        with tempfile.TemporaryDirectory() as td, redirect_stdout(console):
            log = C.Log(Path(td))
            log("export failed ❌ �")
            self.assertTrue(log.path.read_text("utf-8").endswith(" export failed ❌ �\n"))
        self.assertTrue(raw.getvalue().decode("cp1252").rstrip().endswith(" export failed ? ?"))

    def test_closed_console_or_broken_pipe_does_not_stop_the_caller(self):
        class Gone(io.StringIO):
            def write(self, s):
                raise BrokenPipeError(32, "Broken pipe")
        closed = io.StringIO()
        closed.close()
        for console in (Gone(), closed):
            with self.subTest(console=type(console).__name__), tempfile.TemporaryDirectory() as td, \
                    redirect_stdout(console):
                log = C.Log(Path(td))
                log("a line")
                self.assertTrue(log.path.read_text("utf-8").endswith(" a line\n"), "written to the file first")


if __name__ == "__main__":
    unittest.main()
