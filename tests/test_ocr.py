"""Which OCR program logbook_ocr starts. No real OCR runs here: the program start is replaced."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from helpers import PNG_1X1

import logbook_common as C
import logbook_ocr


class WindowsPowerShell(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="logbook-ocr-test-")
        base = Path(self.tmp.name)
        self.planted = base / "cwd"
        self.planted.mkdir()
        for name in ("powershell.exe", "powershell"):  # what a bare-name lookup would find in the current folder
            fake = self.planted / name
            fake.write_bytes(b"not powershell")
            fake.chmod(0o755)
        self.windows = base / "Windows"
        self.real = self.windows / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        self.image = base / "shot.png"
        self.image.write_bytes(PNG_1X1)
        self.started = []
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())  # cleanups run last-in first, so this one leaves the folder first
        os.chdir(self.planted)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(C, "IS_WINDOWS", True))
        stack.enter_context(mock.patch.object(C, "IS_MAC", False))
        stack.enter_context(mock.patch.dict(os.environ, {
            "SYSTEMROOT": str(self.windows), "PATH": str(self.planted) + os.pathsep + os.environ.get("PATH", "")}))
        stack.enter_context(mock.patch.object(C, "run_hidden", self.run_hidden))

    def run_hidden(self, cmd, *args, **kwargs):
        self.started.append([str(x) for x in cmd])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_powershell_is_started_from_system32(self):
        self.real.parent.mkdir(parents=True)
        self.real.write_bytes(b"stands in for powershell.exe")
        self.assertEqual(logbook_ocr.available(), "Windows OCR")
        self.assertEqual(logbook_ocr.ocr_images([self.image]), {})
        self.assertEqual([c[0] for c in self.started], [str(self.real)])

    def test_without_system32_powershell_there_is_no_ocr(self):
        self.assertEqual(logbook_ocr.available(), "")
        self.assertEqual(logbook_ocr._windows([str(self.image)]), {})
        self.assertEqual(logbook_ocr.ocr_images([self.image]), {})
        self.assertEqual(self.started, [], "the powershell.exe in the current folder is never started")


if __name__ == "__main__":
    unittest.main()
