"""Hermes's redaction for card text: in this Python, in the Python Hermes ships with, or not at all."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path
from unittest import mock

from helpers import FAKE_GITHUB_TOKEN, FAKE_OPENAI_KEY, SCRIPTS, FakeHermes, bread_chat

import logbook_common as C
import logbook_kanban as K
import logbook_render as R

HERMES_ONLY = "HERMESONLY" + "-zq7" * 4  # only the made-up Hermes redaction knows this one
SECRETS = (FAKE_OPENAI_KEY, FAKE_GITHUB_TOKEN)
CHILD_FAILED = "Hermes's redaction failed in Hermes's own Python"

# A made-up agent/redact.py. Like on macOS and Linux, the Python running the logbook cannot import it;
# only Hermes's Python can (the child runs with -I). Every import adds a line to `started`.
FAKE_REDACT = """
import os, sys, time
if not sys.flags.isolated:
    raise ImportError("made-up Hermes: only its own Python loads this")
with open({started!r}, "a") as f:
    f.write("child\\n")
MODE = {mode!r}
if MODE == "import":
    raise ImportError("made-up import failure")


def redact_sensitive_text(text, *, force=False):
    if MODE == "crash":
        raise RuntimeError("made-up failure")
    if MODE == "hang":
        time.sleep(60)
    if MODE in ("count", "json"):
        os.write(1, b'["only one"]' if MODE == "count" else b"not json")
        os._exit(0)
    if MODE == "noise":
        sys.stderr.write("\\nlogbook-child: import failed: not a type name\\n")
        sys.stderr.flush()
        os._exit(5)
    if MODE == "none":
        return None
    return text.replace("HERMESONLY", "[hermes-redacted]") if force else text
"""

# hermes_redactor() in a fresh interpreter without site-packages (so no installed Hermes interferes) and
# not isolated (so the made-up Hermes source refuses to load in-process, as it would on macOS).
DISCOVER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import logbook_kanban as K
root = Path(sys.argv[2])
r = K.hermes_redactor(root)
ok = r.prefetch(["a HERMESONLY b"]) if isinstance(r, K.ChildRedactor) else True
print(type(r).__name__, ok, r("a HERMESONLY b") if r and ok else "", sep="|")
print(K.redaction_status(root))
"""


def interpreter_path(folder: Path) -> Path:
    return folder / "python.exe" if C.IS_WINDOWS else folder / "bin" / "python3"


def fake_hermes_python(root: Path, folder: str) -> Path:
    """<root>/tools/<folder>/ laid out like the Python Hermes ships, starting this test's own Python."""
    d = root / "tools" / folder
    if C.IS_WINDOWS:
        # A venv's python.exe starts the interpreter named in the pyvenv.cfg next to it, and passes
        # arguments through untouched (a .bat file would mangle the child's -c code).
        venv.create(d, with_pip=False)
        shutil.copy2(d / "Scripts" / "python.exe", d / "python.exe")
        return d / "python.exe"
    exe = interpreter_path(d)
    exe.parent.mkdir(parents=True)
    exe.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    exe.chmod(0o755)
    return exe


def fake_hermes_source(root: Path, mode: str = "ok") -> Path:
    """<root>/hermes-agent with the made-up redaction; returns the file that counts child starts."""
    pkg = root / "hermes-agent" / "agent"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    started = root / "child-starts.txt"
    (pkg / "redact.py").write_text(FAKE_REDACT.format(started=str(started), mode=mode), encoding="utf-8")
    return started


class HermesPythonChoice(unittest.TestCase):
    """hermes_python() picks the newest version by number, and only a folder that has the interpreter."""

    def pick(self, folders, empty=()) -> str:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in folders:
                exe = interpreter_path(root / "tools" / name)
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"")
            for name in empty:
                (root / "tools" / name).mkdir(parents=True)
            found = K.hermes_python(root)
            return found.relative_to(root / "tools").parts[0] if found else ""

    def test_newest_by_number(self):
        self.assertEqual(self.pick(["python-3.9.18-x", "python-3.14.4-x"]), "python-3.14.4-x")
        self.assertEqual(self.pick(["python-3.9.1-x", "python-3.10.0-x"]), "python-3.10.0-x")
        self.assertEqual(self.pick(["python-3.14.9+20260101-win32-x64", "python-3.14.9+20261021-win32-x64",
                                    "python-3.14.10+20250101-win32-x64"]), "python-3.14.10+20250101-win32-x64")
        self.assertEqual(self.pick(["python-3.14.9+20260101-win32-x64", "python-3.14.9+20261021-win32-x64"]),
                         "python-3.14.9+20261021-win32-x64")

    def test_skips_folders_without_an_interpreter_and_other_tools(self):
        self.assertEqual(self.pick(["python-3.13.1-x", "node-26.12.1-x", "pythonic-9.9-x"],
                                   empty=["python-3.15.0-x"]), "python-3.13.1-x")
        self.assertEqual(self.pick([], empty=["python-3.15.0-x"]), "")
        self.assertEqual(self.pick([]), "")

    def test_skips_a_folder_it_may_not_read(self):
        saved = Path.is_file

        def is_file(path):
            if "python-3.15.0-x" in path.parts:  # what Python 3.9 does for a folder without read access
                raise PermissionError(13, "made-up: permission denied")
            return saved(path)
        Path.is_file = is_file
        try:
            self.assertEqual(self.pick(["python-3.15.0-x", "python-3.13.1-x"]), "python-3.13.1-x")
        finally:
            Path.is_file = saved


class ChildEnvironment(unittest.TestCase):
    def test_child_gets_what_windows_needs_and_no_keys(self):
        seen = {}

        def run(cmd, timeout, input, env):
            seen.update(env)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": "text"}), "")
        # Without SystemDrive, Windows makes a "%SystemDrive%" folder in the current folder.
        made_up = {"SYSTEMDRIVE": "C:", "SYSTEMROOT": "C:\\Windows", "OPENAI_API_KEY": FAKE_OPENAI_KEY}
        with mock.patch.dict(os.environ, made_up), mock.patch.object(C, "run_hidden", run):
            self.assertTrue(K.ChildRedactor(Path("python"), Path("hermes-home")).prefetch(["text"]))
        self.assertEqual((seen["SYSTEMDRIVE"], seen["SYSTEMROOT"]), ("C:", "C:\\Windows"))
        self.assertNotIn("OPENAI_API_KEY", seen)

    def test_output_too_deep_to_read_is_unexpected_output(self):
        def run(cmd, timeout, input, env):
            return subprocess.CompletedProcess(cmd, 0, "[" * 100000 + "]" * 100000, "")
        child = K.ChildRedactor(Path("python"), Path("hermes-home"))
        with mock.patch.object(C, "run_hidden", run), mock.patch.object(json, "loads", side_effect=RecursionError):
            self.assertFalse(child.prefetch(["text"]))
        self.assertIn("unexpected output", child.error)


class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def discover(self) -> list:
        r = subprocess.run([sys.executable, "-E", "-s", "-S", "-B", "-c", DISCOVER, str(SCRIPTS), str(self.root)],
                           capture_output=True, text=True, timeout=120, cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().splitlines()

    def test_child_in_newest_hermes_python(self):
        started = fake_hermes_source(self.root)
        fake_hermes_python(self.root, "python-3.10.2-test")
        broken = interpreter_path(self.root / "tools" / "python-3.9.18-test")  # would fail if it were picked
        broken.parent.mkdir(parents=True)
        broken.write_text("not a program", encoding="utf-8")
        found, status = self.discover()
        self.assertEqual(found, "ChildRedactor|True|a [hermes-redacted] b")
        self.assertEqual(status, "Hermes's + own (run in Hermes's Python python-3.10.2-test)")
        self.assertEqual(started.read_text("utf-8").count("child"), 2, "one child for the run, one for --status")

    def test_in_process_wins_when_this_python_can_load_it(self):
        pkg = self.root / "hermes-agent" / "agent"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "redact.py").write_text("def redact_sensitive_text(text, *, force=False):\n"
                                       "    return text.replace('HERMESONLY', '[in-process]') if force else text\n",
                                       encoding="utf-8")
        fake_hermes_python(self.root, "python-3.14.0-test")
        found, status = self.discover()
        self.assertEqual(found, "function|True|a [in-process] b")
        self.assertEqual(status, "Hermes's + own")

    def test_no_hermes_python(self):
        fake_hermes_source(self.root)
        self.assertEqual(self.discover(), ["NoneType|True|", "own only (Hermes's redaction was not found)"])

    def test_status_uses_its_short_timeout(self):
        fake_hermes_source(self.root, "hang")
        fake_hermes_python(self.root, "python-3.14.0-test")
        code = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import logbook_kanban as K;"
                " K.STATUS_TIMEOUT = 2; print(K.redaction_status(Path(sys.argv[2])))")
        r = subprocess.run([sys.executable, "-E", "-s", "-S", "-B", "-c", code, str(SCRIPTS), str(self.root)],
                           capture_output=True, text=True, timeout=60, cwd=str(self.root))
        self.assertEqual(r.stdout.strip(), "own only (Hermes's Python python-3.14.0-test failed: timed out after 2 s)",
                         r.stderr)

    def test_status_names_a_failing_child(self):
        fake_hermes_source(self.root, "crash")
        fake_hermes_python(self.root, "python-3.14.0-test")
        found, status = self.discover()
        self.assertEqual(found, "ChildRedactor|False|")
        self.assertEqual(status, "own only (Hermes's Python python-3.14.0-test failed: redaction failed: RuntimeError)")


class ChildRuns(unittest.TestCase):
    """Whole archive runs with Hermes's redaction in a child process (the discovery is tested above)."""

    def setUp(self):
        self.h = FakeHermes()
        self.h.add(bread_chat())
        b = self.h.board()
        b.card("t_c1", f"Rotate {FAKE_OPENAI_KEY}", body=f"{HERMES_ONLY} and {FAKE_GITHUB_TOKEN}")
        b.comment("t_c1", "bot", f"use {FAKE_OPENAI_KEY}")
        self.h.board("ops", name="Ops").card("t_c2", "Second board", body=HERMES_ONLY)
        self.h.settings()
        self.python = fake_hermes_python(self.h.root, "python-3.14.0-test")

    def tearDown(self):
        self.h.close()

    def run_with(self, mode: str, timeout: float = K.CHILD_TIMEOUT) -> Path:
        started = fake_hermes_source(self.h.root, mode)
        self.h.redactor = K.ChildRedactor(self.python, self.h.root, timeout=timeout)
        self.assertEqual(self.h.run(), 0)
        return started

    def written(self) -> str:
        files = [p for p in self.h.archive.rglob("*") if p.is_file()]
        files.append(self.h.root / "hermes-logbook" / "state.json")
        return "\n".join(p.read_text("utf-8", errors="replace") + p.name for p in files)

    def state(self) -> dict:
        return json.loads((self.h.root / "hermes-logbook" / "state.json").read_text("utf-8"))

    def log(self) -> str:
        return (self.h.root / "hermes-logbook" / "archive.log").read_text("utf-8")

    def test_one_child_redacts_every_board(self):
        started = self.run_with("ok")
        self.assertEqual(started.read_text("utf-8").count("child"), 1, "one child per run, not per board or text")
        out = self.written()
        for s in SECRETS + (HERMES_ONLY,):
            self.assertNotIn(s, out)
        page = next(self.h.archive.rglob("t_c1-*.html")).read_text("utf-8")
        self.assertIn("[hermes-redacted]", page, "Hermes's redaction ran")
        self.assertIn("[REDACTED]", page, "the logbook's own check ran too")
        self.assertIn("[hermes-redacted]", next(self.h.archive.rglob("t_c2-*.html")).read_text("utf-8"))
        self.assertIn("[hermes-redacted]", next(self.h.archive.rglob("cardsearch.js")).read_text("utf-8"))
        self.assertIs(self.state()["hermes_redaction"], True)
        self.assertNotIn(CHILD_FAILED, self.log())

    def test_failing_child_falls_back_to_the_own_check(self):
        for mode, reason, timeout in (
                ("import", "import failed: ImportError", K.CHILD_TIMEOUT),
                ("crash", "redaction failed: RuntimeError", K.CHILD_TIMEOUT),
                ("hang", "timed out after 2 s", 2),
                ("count", "unexpected output (not a redacted text for each of", K.CHILD_TIMEOUT),
                ("json", "unexpected output (not a redacted text for each of", K.CHILD_TIMEOUT),
                ("none", "unexpected output (not a redacted text for each of", K.CHILD_TIMEOUT),
                ("noise", "exit code 5)", K.CHILD_TIMEOUT)):
            with self.subTest(mode):
                shutil.rmtree(self.h.archive / "TestBox", ignore_errors=True)
                (self.h.root / "hermes-logbook" / "state.json").unlink(missing_ok=True)
                (self.h.root / "hermes-logbook" / "archive.log").unlink(missing_ok=True)
                self.run_with(mode, timeout)
                log = self.log()
                self.assertEqual(log.count(CHILD_FAILED), 1, log)
                self.assertIn(f"({reason}", log)
                out = self.written()
                for s in SECRETS:
                    self.assertNotIn(s, out, "the logbook's own check still ran")
                self.assertNotIn("[hermes-redacted]", out)
                self.assertEqual(len(list(self.h.archive.rglob("t_c*.html"))), 2, "cards are still archived")
                self.assertIs(self.state()["hermes_redaction"], False)

    def renders(self, mode: str) -> int:
        """Card pages built (written or not) in one run."""
        saved, count = K.R.render_card_page, []
        K.R.render_card_page = lambda data: count.append(1) or saved(data)
        try:
            self.run_with(mode)
        finally:
            K.R.render_card_page = saved
        return len(count)

    def test_failing_child_rebuilds_nothing_until_it_works(self):
        self.assertEqual(self.renders("crash"), 2)
        self.assertEqual(self.renders("crash"), 0, "a child that keeps failing does not rebuild every run")
        self.assertEqual(self.renders("ok"), 2, "the first run it works rebuilds every card")
        self.assertEqual(self.renders("ok"), 0)

    def test_cards_rebuilt_once_the_child_works(self):
        self.run_with("crash")
        self.assertNotIn("[hermes-redacted]", next(self.h.archive.rglob("t_c2-*.html")).read_text("utf-8"))
        self.run_with("ok")
        self.assertIn("[hermes-redacted]", next(self.h.archive.rglob("t_c2-*.html")).read_text("utf-8"))
        self.assertIs(self.state()["hermes_redaction"], True)


class SameOnBothPaths(unittest.TestCase):
    """Text built after the first mask (page names, summaries) gets Hermes's redaction on the child path too."""

    # Full-width letters: only the dashed page name turns them into the ASCII key.
    TITLE = "Rotate " + "".join(chr(ord(c) + 0xFEE0) for c in "HERMESONLY")
    BODY = "see `HERMES`ONLY now"  # only the Markdown-free summary joins the key up

    def archive(self, child: bool) -> dict:
        h = FakeHermes()
        try:
            h.add(bread_chat())
            h.board().card("t_r1", self.TITLE, body=self.BODY)
            h.settings()
            if child:
                fake_hermes_source(h.root)
                h.redactor = K.ChildRedactor(fake_hermes_python(h.root, "python-3.14.0-test"), h.root)
            else:
                h.redactor = lambda s: s.replace("HERMESONLY", "[hermes-redacted]")  # the same made-up rule
            self.assertEqual(h.run(), 0)
            data = h.archive / "TestBox" / "contents" / "data"
            pages = sorted(h.archive.rglob("t_r1-*.html"))
            return {"names": [p.name for p in pages],
                    "pages": [R.page_data_from_html(p.read_text("utf-8")) for p in pages],
                    "boards": R.parse_data_js((data / "boards.js").read_text("utf-8")),
                    "search": R.parse_data_js((data / "cardsearch.js").read_text("utf-8"))}
        finally:
            h.close()

    def test_page_name_board_and_search_data(self):
        child, in_process = self.archive(child=True), self.archive(child=False)
        self.assertEqual(len(child["names"]), 1)
        self.assertNotIn("hermesonly", child["names"][0])
        self.assertIn("hermes-redacted", child["names"][0])
        for kind in ("boards", "search"):
            self.assertNotIn("HERMESONLY", json.dumps(child[kind]), kind)
        self.assertEqual(child, in_process)


class InProcessFailure(unittest.TestCase):
    """When Hermes's redaction (in this Python) raises, nothing from that card or board is written."""

    def setUp(self):
        self.h = FakeHermes()
        self.h.add(bread_chat())
        self.h.settings()

    def tearDown(self):
        self.h.close()

    def raise_on(self, word):
        def redact(s):
            if word in s:
                raise ValueError("made-up failure")
            return s
        return redact

    def test_card_that_fails_is_not_written(self):
        b = self.h.board()
        b.card("t_f1", "Fine card", body="plain")
        b.card("t_f2", "Breaks", body=f"BOOM {FAKE_OPENAI_KEY}")
        self.h.redactor = self.raise_on("BOOM")
        self.assertEqual(self.h.run(), 3, "exit code 3: some cards failed")
        self.assertEqual([p.name for p in self.h.archive.rglob("t_f*.html")], ["t_f1-fine-card.html"])
        self.assertIn("card default/t_f2: could not be masked (ValueError)",
                      (self.h.root / "hermes-logbook" / "archive.log").read_text("utf-8"))
        self.assertNotIn("BOOM", "".join(p.read_text("utf-8") for p in self.h.archive.rglob("*") if p.is_file()))

    def test_board_that_fails_is_not_written(self):
        self.h.board("ops", name="BOOM board").card("t_f3", "Card", body="plain")
        self.h.redactor = self.raise_on("BOOM")
        self.assertEqual(self.h.run(), 3, "exit code 3: some cards failed")
        self.assertEqual(list(self.h.archive.rglob("t_f3*.html")), [])
        self.assertIn("board ops: could not be masked (ValueError)",
                      (self.h.root / "hermes-logbook" / "archive.log").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
