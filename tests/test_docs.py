"""Messages the docs quote word for word, and commands they tell the user to paste."""
from __future__ import annotations

import inspect
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import REPO, data_files, run_index_script

import logbook_kanban as K
import logbook_links as LN
import logbook_render as R
import setup_device as S

SKILL = REPO / "skills" / "hermes-logbook"


def denied(self):
    raise PermissionError(13, "Permission denied", str(self))


def words(path) -> str:
    """The file's text with line breaks and indents as single spaces, as wrapped Markdown reads."""
    return " ".join(path.read_text("utf-8").split())


class QuotedMessages(unittest.TestCase):
    def test_old_folder_notice(self):
        message = S.old_folder_message("...", "...")
        for doc in (SKILL / "references" / "troubleshooting.md", SKILL / "SKILL.md"):
            with self.subTest(doc=doc.name):
                self.assertIn(f"`{message}`", words(doc))

    def test_status_schedule_lines(self):
        for owner in ("other", "unreadable", "none"):
            with self.subTest(owner=owner), mock.patch.object(S, "schedule_owner", lambda root: (owner, "...")), \
                    mock.patch.object(S.C, "IS_WINDOWS", True):
                line = " ".join(f"Schedule:       {S.schedule_line(Path('x'))}".split())
                for doc in (SKILL / "references" / "troubleshooting.md", SKILL / "SKILL.md"):
                    self.assertIn(f"`{line}`", words(doc), doc.name)

    def test_setup_refusals(self):
        x = str(Path(os.path.abspath("x")))
        with mock.patch.object(S.Path, "is_dir", lambda self: False):
            home = S.hermes_home_problem("x").replace(x, "...")
        with mock.patch.object(S.Path, "is_dir", denied):
            home_denied = S.hermes_home_problem("x").replace(x, "...").replace("Permission denied", "...")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            logbook, hermes = tmp / "logbook", tmp / "hermes"
            (logbook / "PC").mkdir(parents=True)
            (logbook / "PC" / S.C.MARKER).write_bytes(b"{}")
            folder = logbook / "PC" / "new"
            with mock.patch.object(S.Path, "home", lambda: tmp / "home"):
                inside = S.archive_folder_problem(folder, hermes)
                with mock.patch.object(S.Path, "is_dir", denied):
                    folder_denied = S.archive_folder_problem(folder, hermes)
            for path in (folder, logbook / "PC", logbook):  # longest first: each holds the next
                inside = inside.replace(str(path), "...")
                folder_denied = folder_denied.replace(str(path), "...").replace("Permission denied", "...")
        cases = [home, home_denied, inside, folder_denied,
                 S.missing_message(["device name", "archive folder"], ["--device-name", "--archive-folder"]),
                 S.last_folder_message(["device name", "archive folder"], "...", ".../state.json", "takes"),
                 S.last_folder_message(["device name", "archive folder"], "...", ".../state.json", "offers"),
                 S.folder_not_found_message("...")]
        for message in cases:
            for doc in (SKILL / "references" / "troubleshooting.md", SKILL / "SKILL.md"):
                with self.subTest(message=message[:40], doc=doc.name):
                    self.assertIn(f"`{message}", words(doc))

    def test_readme_quotes_the_missing_drive_refusal(self):
        start = S.folder_not_found_message("...").split(" (")[0]
        self.assertIn(f"`{start}`", words(REPO / "README.md"))


class BotChatWords(unittest.TestCase):
    """The docs name the chat list's controls and the links log line as the code writes them."""

    def test_links_log_line(self):
        line = LN.NOT_UPDATED.format("TYPE")
        self.assertIn(f"`{line}`", words(SKILL / "references" / "troubleshooting.md"))

    def test_removed_bot_chats_log_line(self):
        line = LN.REMOVED.format("N")
        for doc in (SKILL / "references" / "troubleshooting.md", SKILL / "SKILL.md"):
            with self.subTest(doc=doc.name):
                self.assertIn(f"`{line}`", words(doc))

    def test_runs_that_remove_nothing_are_named(self):
        """Every doc that explains the removal names the board locations the code checks before it removes."""
        census = inspect.getsource(K.census)
        names = ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "_archived")
        for name in names:
            self.assertIn(name, census)
        for doc in (REPO / "README.md", REPO / "CHANGELOG.md", SKILL / "SKILL.md",
                    SKILL / "references" / "troubleshooting.md", SKILL / "references" / "privacy.md"):
            with self.subTest(doc=doc.name):
                text = words(doc)
                for name in names:
                    self.assertIn(name, text)

    def test_list_controls(self):
        index = R.render_index("Laptop", ["Laptop"])
        sources = {"Show every bot chat as its own row": index, "Kanban card": index,
                   "card deleted in Hermes": index, "Work started from this chat": R._PAGE_JS,
                   "deleted in Hermes": R._CARD_JS}
        for label, page in sources.items():
            self.assertIn(label, page)
            self.assertIn(label, words(REPO / "README.md"), label)
        self.assertIn("Show every bot chat as its own row", words(SKILL / "SKILL.md"))
        self.assertIn("Show every bot chat as its own row", words(SKILL / "references" / "troubleshooting.md"))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_fold_button_reads_as_in_the_readme(self):
        def chat(key, src, **extra):
            return dict({"k": key, "f": f"2026-01-01-{key.split('/')[1]}-x.html", "t": key, "l": 100, "n": 2,
                         "src": src, "p": key.split("/")[0]}, **extra)
        chats = [chat("default/plan", "desktop"), chat("default/helper", "subagent", par="default/plan")]
        chats += [chat(f"coder/r{i}", "kanban") for i in range(4)]
        cards = {"b/t_1": {"t": "One", "origin": "default/plan", "chats": ["coder/r0", "coder/r1"]},
                 "b/t_2": {"t": "Two", "origin": "default/plan", "chats": ["coder/r2"]},
                 "b/t_3": {"t": "Three", "origin": "default/plan", "chats": ["coder/r3"]}}
        index = R.render_index("Laptop", ["Laptop"])
        [shot] = run_index_script(index, data_files("Laptop", "Laptop", catalog=R.data_js("catalog", "Laptop", {
            "chats": chats}), links=R.data_js("links", "Laptop", {"cards": cards})))
        label = re.search(r'class="fold"[^>]*>([^<]*)</button>', shot["out"]).group(1)
        self.assertIn('.fold::before{content:"\\25B8"', index, "the arrow before the button's words")
        self.assertIn(f"`▸ {label}`", words(REPO / "README.md"))


class PastedCommands(unittest.TestCase):
    def test_logbook_folder_is_quoted(self):
        text = (SKILL / "references" / "privacy.md").read_text("utf-8")
        commands = re.findall(r"^(?:find|Get-ChildItem) .*$", text, re.M)
        self.assertEqual(len(commands), 2, "one command for Windows, one for macOS and Linux")
        for command in commands:
            with self.subTest(command=command[:40]):
                self.assertRegex(command, r'^(?:find|Get-ChildItem -LiteralPath) "\$HOME[/\\]HermesLogbook" ')
        self.assertIn("keep the quotes", text)

    def test_setups_leftover_test_file_is_named(self):
        # setup_device.writable_problem leaves its test file behind when it cannot remove it.
        self.assertIn("or an empty test file that setup could not remove", words(SKILL / "references" / "privacy.md"))


class SkillFiles(unittest.TestCase):
    def test_skill_files_contain_no_3_levels_up_relative_paths(self):
        pattern = re.compile(r"\.\./\.\./\.\.")
        found = [p.relative_to(SKILL).as_posix() for p in sorted(SKILL.rglob("*"))
                 if p.is_file() and pattern.search(p.read_bytes().decode("utf-8", errors="replace"))]
        self.assertEqual(found, [], f"three levels up ({pattern.pattern}) in: {', '.join(found)}")


if __name__ == "__main__":
    unittest.main()
