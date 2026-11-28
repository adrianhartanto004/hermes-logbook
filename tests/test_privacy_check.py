"""The pre-publish privacy check must catch personal data (test values are built at run time)."""
from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import FAKE_GITHUB_TOKEN, REPO

sys.path.insert(0, str(REPO / "tools"))
import privacy_check as P  # noqa: E402


def findings(text, deny=None):
    rep = P.Report()
    P.check_text("x.md", text, deny or [], rep)
    return rep.items


class PrivacyCheck(unittest.TestCase):
    def test_catches_personal_data(self):
        samples = {
            "email address": "write to " + "jane.doe" + "@" + "mailbox.test",
            "IPv4 address": "server at " + ".".join(["10", "1", "2", "3"]),
            "Windows user folder": "C:" + "\\Users\\" + "jdoe" + "\\Documents",
            "macOS user folder": "/Users" + "/jdoe/Desktop",
            "Linux home folder": "/home" + "/jdoe/notes",
            "Syncthing device ID": "-".join(["ABCDEF2"] * 8),
            "Hermes chat ID": "local-" + "0123456789abcdef" * 2,
            "looks like a key or token": "token " + FAKE_GITHUB_TOKEN,
        }
        for why, text in samples.items():
            with self.subTest(why=why):
                self.assertTrue(any(why in f for f in findings(text)), findings(text))

    def test_allows_harmless_text(self):
        for text in ("Open http://127.0.0.1:8384 locally", "Mail someone@example.com",
                     "C:" + "\\Users\\" + "you" + "\\HermesLogbook", "Python 3.9 or 3.13", "/Users/you/x"):
            with self.subTest(text=text):
                self.assertEqual(findings(text), [])

    def test_denylist_words(self):
        deny = [re.compile(re.escape("zebra" + "fish"), re.I)]
        self.assertTrue(findings("my " + "ZebraFish" + " notes", deny))
        self.assertFalse(findings("my zebra notes", deny))

    def test_unexpected_files(self):
        rep = P.Report()
        P.check_file("notes/private.txt", b"hello", [], rep)
        P.check_file("skills/hermes-logbook/scripts/x.py", b"print(1)", [], rep)
        self.assertEqual(len(rep.items), 1)
        self.assertIn("notes/private.txt", rep.items[0])


NOREPLY = "noreply@github.com"


def run_history(author_email, *extra, committer_email=None):
    """Run `--history` on a throwaway repo with one commit; return (exit code, output).

    Hermetic: GIT_* variables are dropped, and signing, hooks and templates are switched off, so the
    machine's git config cannot break the commit.
    """
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as no_hooks:
        repo = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL=author_email, GIT_COMMITTER_NAME="Dev",
                   GIT_COMMITTER_EMAIL=committer_email or author_email)
        flags = ["-c", "commit.gpgsign=false", "-c", f"core.hooksPath={no_hooks}", "-c", "init.templateDir="]
        (repo / "README.md").write_text("hello", encoding="utf-8")
        for cmd in (["init", "-q"], ["add", "README.md"], ["commit", "-q", "-m", "first"]):
            subprocess.run(["git", *flags, *cmd], cwd=repo, env=env, check=True, capture_output=True)
        out = io.StringIO()
        with mock.patch.object(P, "REPO", repo), mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out):
            code = P.main(["--history", *extra])
        return code, out.getvalue()


class HistoryEmails(unittest.TestCase):
    def test_other_email_fails_without_option(self):
        code, out = run_history("dev@example.org")
        self.assertEqual(code, 1)
        self.assertIn("author/committer email", out)

    def test_allowed_email_passes(self):
        self.assertEqual(run_history("dev@example.org", "--allow-email", "dev@example.org")[0], 0)

    def test_allowed_email_is_case_insensitive(self):
        self.assertEqual(run_history("Dev@Example.ORG", "--allow-email", "dEV@example.org")[0], 0)

    def test_different_email_still_fails(self):
        code, out = run_history("other@example.org", "--allow-email", "dev@example.org")
        self.assertEqual(code, 1)
        self.assertIn("other@example.org", out)

    def test_allow_email_is_exact_not_a_substring(self):
        self.assertEqual(run_history("xdev@example.org", "--allow-email", "dev@example.org")[0], 1)

    def test_committer_email_is_checked(self):
        allow = ("--allow-email", "dev@example.org")
        code, out = run_history("dev@example.org", *allow, committer_email="ci@example.org")
        self.assertEqual(code, 1)
        self.assertIn("ci@example.org", out)
        self.assertEqual(run_history("dev@example.org", *allow, "--allow-email", "ci@example.org",
                                     committer_email="ci@example.org")[0], 0)

    def test_author_email_is_checked(self):
        allow = ("--allow-email", "ci@example.org")
        code, out = run_history("dev@example.org", *allow, committer_email="ci@example.org")
        self.assertEqual(code, 1)
        self.assertIn("dev@example.org", out)
        self.assertEqual(run_history("dev@example.org", *allow, "--allow-email", "dev@example.org",
                                     committer_email="ci@example.org")[0], 0)

    def test_padded_allow_email_is_trimmed(self):
        self.assertEqual(run_history("dev@example.org", "--allow-email", " dev@example.org ")[0], 0)

    def test_empty_allow_email_allows_nothing(self):
        self.assertEqual(run_history("dev@example.org", "--allow-email", "")[0], 1)
        self.assertEqual(run_history("dev@example.org", "--allow-email", "  ")[0], 1)

    def test_noreply_passes_without_option(self):
        self.assertEqual(run_history(NOREPLY)[0], 0)


if __name__ == "__main__":
    unittest.main()
