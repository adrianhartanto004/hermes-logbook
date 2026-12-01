"""setup_device.py without touching real schedules (schedule commands are replaced in these tests)."""
from __future__ import annotations

import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import FakeHermes, bread_chat, desktop_attachment_chat, make_png, no_hermes_on_path

import logbook_common as C
import setup_device as S

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
SCHEDULERS = ("schtasks", "launchctl", "systemctl")


def program(cmd) -> str:
    """The program a command line starts, without folder or .exe, for a Windows or a POSIX path on any system."""
    return re.split(r"[\\/]", str(cmd[0]))[-1].lower().replace(".exe", "")


def no_real_scheduler(real):
    """run_hidden that fails the test instead of reaching this computer's real schedules."""
    def run(cmd, *args, **kwargs):
        if program(cmd) in SCHEDULERS:
            raise AssertionError(f"a test tried to run {cmd[0]}")
        return real(cmd, *args, **kwargs)
    return run


class FakeSchedulers:
    """Stands in for schtasks, launchctl and systemctl. Keeps the Windows task's XML in memory.

    failing holds the schtasks queries that fail ("list" for the task list, "xml" for the task itself), listing
    replaces the task list's bytes, replies holds the output of systemctl subcommands, and error is raised by
    every call instead of running it.
    """

    def __init__(self):
        self.calls = []
        self.programs = []
        self.task = None
        self.failing = set()
        self.listing = None
        self.replies = {"is-active": "active\n"}
        self.error = None

    def __call__(self, cmd, timeout=300, **kwargs):
        name = program(cmd)
        if name not in SCHEDULERS:
            raise AssertionError(f"unexpected command {cmd[0]}")
        self.calls.append([name, *cmd[1:]])
        self.programs.append(str(cmd[0]))
        if self.error is not None:
            raise self.error
        binary = kwargs.get("text") is False
        empty = b"" if binary else ""
        if name == "schtasks" and cmd[1] == "/Query":
            kind = "list" if "/TN" not in cmd else "xml" if "/XML" in cmd else "status"
            if kind in self.failing:
                return subprocess.CompletedProcess(cmd, 1, empty, empty)
            if kind == "list" and self.listing is not None:
                return subprocess.CompletedProcess(cmd, 0, self.listing, empty)
            if kind == "list":
                rows = '"\\Microsoft\\Some other task","N/A","Ready"\r\n'
                rows += '"\\Hermes Logbook","N/A","Ready"\r\n' if self.task is not None else ""
                return subprocess.CompletedProcess(cmd, 0, rows.encode("cp850") if binary else rows, empty)
            if self.task is None:
                return subprocess.CompletedProcess(cmd, 1, empty, empty)
            return subprocess.CompletedProcess(cmd, 0, self.task if kind == "xml" else empty, empty)
        if name == "systemctl" and len(cmd) > 2 and cmd[2] in self.replies:
            return subprocess.CompletedProcess(cmd, 0, self.replies[cmd[2]], empty)
        if name == "schtasks" and cmd[1] == "/Create":
            self.task = Path(cmd[cmd.index("/XML") + 1]).read_bytes()
        if name == "schtasks" and cmd[1] == "/Delete":
            self.task = None
        return subprocess.CompletedProcess(cmd, 0, empty, empty)


class ScheduleFiles(unittest.TestCase):
    cmd = ["D:/Tools & Co/pythonw.exe", "E:/My Skills/archive.py", "--hermes-home", "E:/hermes home", "--quiet"]

    def test_windows_task_xml(self):
        xml = S.windows_task_xml(self.cmd, 30, "2026-01-01T12:00:00")
        root = ET.fromstring(xml.encode("utf-16"))  # XML this test just generated (trusted), so stdlib is fine
        self.assertEqual(root.find(".//t:Exec/t:Command", NS).text, self.cmd[0])
        self.assertEqual(root.find(".//t:Exec/t:Arguments", NS).text,
                         '"E:/My Skills/archive.py" "--hermes-home" "E:/hermes home" "--quiet"')
        self.assertEqual(root.find(".//t:Repetition/t:Interval", NS).text, "PT30M")
        self.assertEqual(root.find(".//t:Principal/t:RunLevel", NS).text, "LeastPrivilege")

    def test_mac_plist(self):
        data = S.mac_plist_data(self.cmd, 15, Path("/tmp/app"))
        again = plistlib.loads(plistlib.dumps(data))
        self.assertEqual(again["ProgramArguments"], self.cmd)
        self.assertEqual(again["StartInterval"], 900)
        self.assertEqual(again["Label"], S.LAUNCHD_LABEL)

    def test_systemd_units(self):
        service, timer = S.systemd_units(["/opt/my tools/python3", "/x/archive.py", "--quiet", "100%", "/h/$HOME"], 30)
        self.assertIn('ExecStart="/opt/my tools/python3" "/x/archive.py" "--quiet" "100%%" "/h/$$HOME"', service)
        self.assertIn("OnUnitActiveSec=30min", timer)

    def test_crontab_line(self):
        out = io.StringIO()
        with redirect_stdout(out):
            S._print_cron(["/opt/100% tools/python3", "/x/archive.py", "--hermes-home", "/h/$HOME/it's", "--quiet"], 30)
        # cron turns an unescaped % into a new line; single quotes keep $ and spaces from the shell.
        self.assertEqual(out.getvalue().splitlines()[1],
                         "  */30 * * * * '/opt/100\\% tools/python3' /x/archive.py --hermes-home "
                         "'/h/$HOME/it'\"'\"'s' --quiet")


class Setup(unittest.TestCase):
    def setUp(self):
        self.h = FakeHermes()
        self.h.settings(device="Old")  # gives setup a working (fake) hermes command
        self.calls = []
        self._saved = (S.install_schedule, S.remove_schedule, S.schedule_status, S.schedule_owner, S.schedule_conflict,
                       C.run_hidden)
        S.install_schedule = lambda *a: self.calls.append("install")
        S.remove_schedule = lambda *a: self.calls.append("remove")
        S.schedule_status = lambda: "test"
        S.schedule_owner = lambda root: ("own", str(root))
        S.schedule_conflict = lambda root: None
        C.run_hidden = no_real_scheduler(C.run_hidden)

    def tearDown(self):
        (S.install_schedule, S.remove_schedule, S.schedule_status, S.schedule_owner, S.schedule_conflict,
         C.run_hidden) = self._saved
        self.h.close()

    def marker(self, name="Laptop") -> Path:
        return self.h.archive / name / S.archive.MARKER

    def settings(self) -> dict:
        return json.loads((self.h.root / "hermes-logbook" / "settings.json").read_text("utf-8"))

    def setup(self, *args) -> tuple:
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                code = S.main(["--hermes-home", str(self.h.root), *args])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_setup_and_rerun_keep_identity(self):
        folder = self.h.archive.parent / "shared"
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(folder))
        self.assertEqual(code, 0, out)
        first = self.settings()
        self.assertEqual(first["device_name"], "Laptop")
        self.assertEqual(Path(first["archive_root"]), folder.resolve())
        self.assertEqual(self.calls, ["install"])
        code, _ = self.setup("--no-screenshots", "--no-schedule")
        self.assertEqual(code, 0)
        second = self.settings()
        self.assertEqual(second["device_uid"], first["device_uid"])
        self.assertEqual(second["device_name"], "Laptop")
        self.assertFalse(second["include_screenshots"])
        self.assertEqual(self.calls, ["install"], "--no-schedule must not add a schedule")

    def test_rejects_bad_input(self):
        code, _ = self.setup("--device-name", "../evil", "--archive-folder", str(self.h.archive))
        self.assertEqual(code, 2)
        code, _ = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.root / "inside"))
        self.assertNotEqual(code, 0)
        code, _ = self.setup("--device-name", "Laptop", "--archive-folder", str(Path.home()))
        self.assertNotEqual(code, 0)

    def setup_err(self, *args) -> tuple:
        """(exit code, stdout, stderr), for the errors argparse prints."""
        err = io.StringIO()
        with redirect_stderr(err):
            code, out = self.setup(*args)
        return code, out, err.getvalue()

    def test_archive_folder_holding_the_hermes_or_home_folder(self):
        base = self.h.root.parent.resolve()
        home = base / "users" / "me"
        before = self.settings_path().read_bytes()
        for folder, held in ((base, f"the Hermes folder {self.h.root.resolve()}"),
                             (base / "users", f"your home folder {home}")):
            with self.subTest(folder=folder), mock.patch.object(S.Path, "home", return_value=home):
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(folder), "--no-schedule")
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), f"The archive folder {folder} holds {held}, and the whole archive folder "
                                              "is shared with your other devices. Choose a folder of its own for the "
                                              f"logbook, for example {home / 'HermesLogbook'}")
                self.assertEqual(self.settings_path().read_bytes(), before, "a refused setup changes nothing")
        if C.IS_WINDOWS or C.IS_MAC:
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(base).swapcase(),
                                   "--no-schedule")
            self.assertEqual(code, 2, "compared in any case: " + out)

    def test_archive_folder_next_to_or_inside_the_home_folder_is_allowed(self):
        base = self.h.root.parent.resolve()
        home = base / "users" / "me"
        # Names that only start like the Hermes or home folder, and a folder inside the home folder.
        for folder in (base / "hermes-home-logbook", base / "users" / "me-logbook", home / "SharedLogbook"):
            with self.subTest(folder=folder), mock.patch.object(S.Path, "home", return_value=home):
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(folder), "--no-schedule")
                self.assertEqual(code, 0, out)
                self.assertEqual(Path(self.settings()["archive_root"]), folder)

    def test_dot_inside_a_profile_home_is_the_hermes_home(self):
        profile = self.h.root / "profiles" / "work"
        profile.mkdir(parents=True)
        cwd = os.getcwd()
        os.chdir(profile)
        try:
            code, out = self.setup("--hermes-home", ".", "--device-name", "Laptop", "--archive-folder",
                                   str(self.h.archive), "--no-schedule")
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settings()["device_name"], "Laptop", "saved in <Hermes home>/hermes-logbook")
        self.assertFalse((profile / "hermes-logbook").exists())
        self.assertEqual(self.h.run(), 0, "the run finds the same settings")

    def test_probe_file_that_cannot_be_removed_at_once(self):
        folder = self.h.archive.parent.resolve() / "scanned"
        folder.mkdir()
        real = os.unlink
        for failures, left in ((1, 0), (99, 1)):  # a scanner that lets go after a moment, or one that does not
            with self.subTest(failures=failures):
                calls = []

                def unlink(path, *args, **kwargs):
                    if Path(path).parent == folder and len(calls) < failures:
                        calls.append(path)
                        raise PermissionError(13, "The process cannot access the file")
                    return real(path, *args, **kwargs)
                with mock.patch.object(os, "unlink", unlink), mock.patch.object(time, "sleep"):
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(folder),
                                           "--no-schedule")
                self.assertEqual(code, 0, out)
                probes = [p for p in folder.iterdir() if p.name.startswith(".tmp-")]
                self.assertEqual(len(probes), left)
                for p in probes:
                    p.unlink()

    def test_archive_folder_that_is_a_file_or_not_writable(self):
        base = self.h.archive.parent.resolve()
        note = base / "notes.txt"
        note.write_text("not a folder", encoding="utf-8")
        before = self.settings_path().read_bytes()
        for folder in (note, note / "logbook"):
            with self.subTest(folder=folder):
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(folder), "--no-schedule")
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), f"The archive folder cannot be made at {folder}: {note} is a file, not "
                                              "a folder. Choose another --archive-folder.")
                self.assertEqual(self.settings_path().read_bytes(), before)
        locked = base / "locked"
        locked.mkdir()
        real = S.tempfile.mkstemp

        def mkstemp(*args, **kwargs):
            if Path(kwargs.get("dir") or "") == locked:
                raise PermissionError(13, "Permission denied")
            return real(*args, **kwargs)
        with mock.patch.object(S.tempfile, "mkstemp", mkstemp):
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(locked), "--no-schedule")
        self.assertEqual(code, 2)
        self.assertEqual(out.strip(), f"Could not write in the archive folder {locked} (Permission denied). Choose a "
                                      "folder this user may write to with --archive-folder.")
        self.assertEqual(self.settings_path().read_bytes(), before)
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(locked), "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertEqual(list(locked.iterdir()), [], "the test file is removed again")

    def test_interval_outside_the_allowed_range(self):
        before = self.settings_path().read_bytes()
        for value in ("0", "-1", "4", "1441", "99999", "x", "1.5"):
            with self.subTest(interval=value):
                code, out, err = self.setup_err("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                                "--no-schedule", "--interval", value)
                self.assertEqual(code, 2)
                self.assertIn(f"argument --interval: must be a whole number of minutes from 5 to 1440, not {value!r}",
                              err)
                self.assertEqual(self.settings_path().read_bytes(), before)
        for value in (5, 1440):
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                   "--no-schedule", "--interval", str(value))
            self.assertEqual(code, 0, out)
            self.assertEqual(self.settings()["interval_minutes"], value)

    def test_empty_name_or_folder(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        before = self.settings_path().read_bytes()
        for flag, value in (("--device-name", ""), ("--device-name", "   "), ("--archive-folder", ""),
                            ("--archive-folder", " \t")):
            with self.subTest(flag=flag, value=value):
                code, out, err = self.setup_err(flag, value, "--no-schedule")
                self.assertEqual(code, 2)
                self.assertIn(f"argument {flag}: must not be empty or only spaces; leave {flag} out to keep the "
                              "one saved before", err)
                self.assertEqual(self.settings_path().read_bytes(), before)

    def test_status_and_remove_take_no_setup_options(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        before = self.settings_path().read_bytes()
        for args, wanted in ((("--status", "--remove"), "argument --remove: not allowed with argument --status"),
                             (("--remove", "--status"), "argument --status: not allowed with argument --remove"),
                             (("--status", "--device-name", "PC"), "--status cannot be combined with --device-name"),
                             (("--remove", "--no-schedule", "--keep-deleted"),
                              "--remove cannot be combined with --no-schedule, --keep-deleted")):
            with self.subTest(args=args):
                code, out, err = self.setup_err(*args)
                self.assertEqual(code, 2)
                self.assertIn(wanted, err)
                self.assertEqual(out, "")
                self.assertEqual(self.calls, [], "nothing removed")
                self.assertEqual(self.settings_path().read_bytes(), before)

    def old_folder_message(self, folder: Path) -> str:
        return (f"This device no longer updates its old folder {folder}. Devices that still use the logbook folder "
                f"{folder.parent} list it, and search still finds its chats. Delete that folder yourself once your "
                "other devices no longer need it; setup never deletes it.")

    def test_new_name_and_archive_folder_together_point_to_the_old_folder(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertEqual(self.h.run(), 0)
        moved = self.h.archive.parent.resolve() / "moved"
        code, out = self.setup("--device-name", "Desktop", "--archive-folder", str(moved), "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertIn(self.old_folder_message(self.h.archive.resolve() / "Laptop"), out)
        self.assertIn(f"Your pages:     {moved / 'Desktop' / 'INDEX.html'}", out)

    def test_new_name_or_archive_folder_points_to_the_old_folder(self):
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertNotIn("no longer updates", out)
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        archive = self.h.archive.resolve()
        code, out = self.setup("--device-name", "Desktop", "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertIn(self.old_folder_message(archive / "Laptop"), out)
        self.assertTrue((archive / "Laptop" / "INDEX.html").is_file(), "never deleted")
        self.assertEqual(self.h.run(), 0)
        code, out = self.setup("--no-ocr", "--no-schedule")
        self.assertNotIn("no longer updates", out, "nothing changed this time")
        moved = archive.parent / "moved"
        code, out = self.setup("--archive-folder", str(moved), "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertIn(self.old_folder_message(archive / "Desktop"), out)
        self.assertEqual(sorted(p.name for p in archive.iterdir()), ["Desktop", "Laptop"])

    def test_a_new_name_whose_old_folder_is_another_devices_says_nothing(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.write_marker(tool="hermes-logbook", format=1, device="Laptop", device_uid="someone-else")
        code, out = self.setup("--device-name", "Desktop", "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertNotIn("no longer updates", out)

    def test_name_changed_only_in_case_keeps_the_folders_spelling(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        if not (self.h.archive / "LAPTOP").is_dir():
            self.skipTest("this file system tells upper and lower case apart")
        code, out = self.setup("--device-name", "LAPTOP", "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertIn(" is already there, and this computer treats 'LAPTOP' as the same name, so this device keeps "
                      "the name 'Laptop'. To change only upper and lower case, rename that folder first.", out)
        self.assertIn("This device:    Laptop", out)
        self.assertEqual(self.settings()["device_name"], "Laptop")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual([p.name for p in self.h.archive.iterdir()], ["Laptop"])
        self.assertIn('"devices":["Laptop"]', (self.h.archive / "Laptop" / "INDEX.html").read_text("utf-8"))

    def test_kanban_on_by_default_and_switchable(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertTrue(self.settings()["kanban"])
        code, out = self.setup("--no-kanban", "--no-schedule")
        self.assertEqual(code, 0)
        self.assertFalse(self.settings()["kanban"])
        self.assertIn("Kanban cards:   off", out)
        code, out = self.setup("--status")
        self.assertIn("kanban=False", out)
        self.assertNotIn("Kanban boards:", out)
        self.setup("--kanban", "--no-schedule")
        self.assertTrue(self.settings()["kanban"])
        with redirect_stderr(io.StringIO()):
            code, _ = self.setup("--kanban", "--no-kanban")
        self.assertEqual(code, 2, "the two flags cannot be combined")

    def test_status_shows_cards_per_board(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        state = {"cards": {"default/t_1": {"file": "a"}, "default/t_2": {"file": "b", "deleted": True},
                           "ops/t_3": {"file": "c"}}, "boards": {"default": {}, "ops": {}, "empty": {}}}
        (self.h.root / "hermes-logbook" / "state.json").write_text(json.dumps(state), encoding="utf-8")
        code, out = self.setup("--status")
        self.assertEqual(code, 0)
        self.assertIn("Kanban boards:  default 1 card (1 deleted in Hermes), empty 0 cards, ops 1 card", out)

    def test_status_shows_card_redaction(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        saved = S.K.redaction_status
        S.K.redaction_status = lambda root: f"own only ({root.name})"  # the real check is in test_redaction_child
        try:
            code, out = self.setup("--status")
        finally:
            S.K.redaction_status = saved
        self.assertEqual(code, 0)
        self.assertIn("Card redaction: own only (hermes-home)", out)

    def write_marker(self, **info) -> bytes:
        self.marker().parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(info, indent=2).encode("utf-8")
        self.marker().write_bytes(data)
        return data

    def test_name_taken_by_another_device(self):
        before = self.write_marker(tool="hermes-logbook", format=1, device="Laptop", device_uid="someone-else")
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
        self.assertEqual(code, 2)
        self.assertIn("Another device already uses the name 'Laptop' in this archive folder. Pick another name. "
                      "If this device replaces that device and the old one no longer runs the logbook for this "
                      "name, run setup again with --take-over.", out)
        self.assertEqual(self.marker().read_bytes(), before)
        self.assertEqual(self.settings()["device_name"], "Old", "a refused setup changes nothing")
        self.assertEqual(self.calls, [])

    def test_take_over_rewrites_the_marker(self):
        self.write_marker(tool="hermes-logbook", format=1, device="Laptop", device_uid="old-computer")
        other = self.h.archive / "Desktop" / S.archive.MARKER
        other.parent.mkdir()
        other.write_text(json.dumps({"tool": "hermes-logbook", "device_uid": "desktop"}), encoding="utf-8")
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--take-over")
        self.assertEqual(code, 0, out)
        self.assertIn("Took over the name 'Laptop' in this archive folder from the device that used it before.", out)
        self.assertEqual(json.loads(self.marker().read_text("utf-8")),
                         {"tool": "hermes-logbook", "format": 1, "device": "Laptop",
                          "device_uid": self.settings()["device_uid"]})
        self.assertEqual(json.loads(other.read_text("utf-8"))["device_uid"], "desktop", "other devices untouched")
        self.assertEqual(self.calls, ["install"])
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(list((self.h.archive / "Laptop" / "contents").glob("*.html"))), 1)

    def test_take_over_is_a_no_op_on_own_folder(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertEqual(self.h.run(), 0)
        before = (self.marker().read_bytes(), self.marker().stat().st_mtime_ns)
        code, out = self.setup("--take-over", "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Took over", out)
        self.assertEqual((self.marker().read_bytes(), self.marker().stat().st_mtime_ns), before)

    def test_folder_not_made_by_the_logbook_is_refused_as_the_run_refuses_it(self):
        foreign = self.h.archive / "Laptop" / "notes.txt"
        foreign.parent.mkdir()
        foreign.write_text("not made by the logbook", encoding="utf-8")
        before = self.settings_path().read_bytes()
        for extra in ((), ("--take-over",)):
            with self.subTest(extra=extra):
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), *extra)
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), S.archive.foreign_folder_message(self.h.archive.resolve() / "Laptop"))
                self.assertEqual(self.settings_path().read_bytes(), before, "a refused setup changes nothing")
                self.assertEqual(self.calls, [])
                self.assertEqual(sorted(p.name for p in foreign.parent.iterdir()), ["notes.txt"])
        self.h.settings(device="Laptop")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 1)
        log = (self.h.root / "hermes-logbook" / "archive.log").read_text("utf-8")
        self.assertIn(f"stopped: {S.archive.foreign_folder_message(self.h.archive / 'Laptop')}", log,
                      "the run stops with the same words")

    def test_take_over_needs_a_hermes_logbook_marker(self):
        before = self.write_marker(device_uid="someone-else")
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                               "--take-over", "--no-schedule")
        self.assertEqual(code, 2)
        self.assertIn("already exists and was not made by hermes-logbook. "
                      "Choose another device name, or another archive folder.", out)
        self.assertEqual(self.marker().read_bytes(), before)

    def test_damaged_marker_is_not_accepted(self):
        folder = self.h.archive.resolve() / "Laptop"
        (folder / "contents").mkdir(parents=True)
        for damage in (b"", b'{"tool": "hermes-logbook", "dev', b"{}", b"[]"):
            with self.subTest(damage=damage):
                self.marker().write_bytes(damage)
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
                self.assertEqual(code, 2)
                self.assertIn(f"The folder {folder} has a damaged .hermes-logbook.json, so it is not clear which "
                              "device it belongs to. If this device owns the name 'Laptop' and no other device "
                              "runs the logbook for it, run setup_device.py --take-over. Otherwise give this "
                              "device a different name with setup_device.py --device-name.", out)
                self.assertEqual(self.marker().read_bytes(), damage)
                self.assertEqual(self.settings()["device_name"], "Old", "a refused setup changes nothing")
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--take-over")
        self.assertEqual(code, 0, out)
        self.assertIn("Took over the name 'Laptop' in this archive folder from the device that used it before.", out)
        self.assertEqual(json.loads(self.marker().read_text("utf-8"))["device_uid"], self.settings()["device_uid"])

    def test_own_damaged_marker_is_accepted(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        good = self.marker().read_bytes()
        self.marker().write_bytes(b"{}")
        code, out = self.setup("--no-ocr", "--no-schedule")
        self.assertEqual(code, 0, "this device's state proves the folder is its own")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.marker().read_bytes(), good)

    def test_device_folder_that_is_a_file(self):
        (self.h.archive / "Laptop").write_text("not a folder", encoding="utf-8")
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
        self.assertEqual(code, 2)
        self.assertIn("is a file, not a folder.", out)
        self.assertEqual(self.settings()["device_name"], "Old")

    def test_refused_when_the_schedule_is_another_homes(self):
        S.schedule_conflict = lambda root: "conflict message"
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
        self.assertEqual(code, 2)
        self.assertIn("conflict message", out)
        self.assertEqual(self.settings()["device_name"], "Old", "a refused setup changes nothing")
        self.assertEqual(self.calls, [])
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertEqual(code, 0, "--no-schedule leaves the schedule alone, so nothing to refuse")

    def settings_path(self) -> Path:
        return self.h.root / "hermes-logbook" / "settings.json"

    def fake_hermes(self):
        """Setup's Hermes lookup, kept on the fake command once damaged settings have lost it."""
        return mock.patch.object(C, "find_hermes", return_value=[sys.executable, str(self.h.root / "fake_hermes.py")])

    def test_damaged_settings_are_reported_and_repaired(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        uid = self.settings()["device_uid"]
        path = self.settings_path()
        for damage, why in ((b"", "not valid JSON"), (b"{not json", "not valid JSON"),
                            (b"{}", 'no "device_name"; no "device_uid"; no "archive_root"')):
            with self.subTest(damage=damage):
                path.write_bytes(damage)
                code, out = self.setup("--status")
                self.assertEqual(code, 1)
                self.assertIn(f"The settings file {path} is damaged ({why}). Run scripts/setup_device.py again to "
                              "repair it.", out)
                self.assertNotIn("Not set up on this device yet.", out)
                self.assertIn("Schedule:       test", out, "the schedule may still run")
                self.assertIn("Last log lines:", out)
                with self.fake_hermes():
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                           "--no-schedule")
                self.assertEqual(code, 0, out)
                self.assertIn(f"The settings file {path} is damaged ({why}); setup writes it again.", out)
                # Every option went back to its default, so setup shows them.
                self.assertIn("\nOptions:        screenshots=True text-in-screenshots=True system-prompt=False "
                              "keep-deleted=False kanban=True\nProfiles:       all; sources left out: none\n", out)
                self.assertEqual(self.settings()["device_uid"], uid, "this device's ID is taken from its state")
                self.assertEqual(self.h.run(), 0)

    def test_damaged_settings_without_state_point_to_take_over(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        self.settings_path().write_bytes(b"{}")
        (self.h.root / "hermes-logbook" / "state.json").unlink()
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
            self.assertEqual(code, 2)
            self.assertIn(f"This device's ID was lost with its damaged settings file, so the folder "
                          f"{self.h.archive.resolve() / 'Laptop'} now looks like another device's. If this device used "
                          "the name 'Laptop' there before and no other device runs the logbook for it, run setup "
                          "again with --take-over. Otherwise pick another name.", out)
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                                   "--take-over")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.h.run(), 0)

    def test_settings_that_are_not_an_object(self):
        for damage in (b"null", b"[]", b'"x"'):
            with self.subTest(damage=damage):
                self.settings_path().write_bytes(damage)
                code, out = self.setup("--status")
                self.assertEqual(code, 1)
                self.assertIn("is damaged (not a JSON object)", out)
                with self.fake_hermes():
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                           "--no-schedule")
                self.assertEqual(code, 0, out)
                self.assertEqual(self.settings()["device_name"], "Laptop")
        self.settings_path().write_bytes(b"null")
        code, out = self.setup("--remove")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.settings_path().exists())

    def test_settings_of_the_wrong_type(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        good = self.settings()
        # Defaults that cannot delete pages or widen what is archived: repaired.
        for key, value, want in (("interval_minutes", "30", "a whole number"),
                                 ("device_name", 123, "a valid device name"),
                                 ("archive_root", None, "text that is not empty"),
                                 ("include_system_prompt", "false", "true or false"),
                                 ("ocr", "false", "true or false")):
            with self.subTest(key=key):
                self.settings_path().write_text(json.dumps(dict(good, **{key: value})), encoding="utf-8")
                code, out = self.setup("--status")
                self.assertEqual(code, 1)
                self.assertIn(f'is damaged ("{key}" must be {want}).', out)
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                       "--no-schedule")
                self.assertEqual(code, 0, out)
                default = {} if key in ("device_name", "archive_root") else {key: C.DEFAULT_SETTINGS[key]}
                self.assertEqual(self.settings(), dict(good, **default), "the wrong value is replaced by its default")
                self.assertIn(f"Options:        {S.options_text(self.settings())}\n", out, "setup shows what it wrote")
                code, out = self.setup("--status")
                self.assertEqual(code, 0, out)

    REFUSED = (
        ("keep_deleted_chats", "true", "true or false", ("--keep-deleted",), True,
         'To keep the pages of chats and cards deleted in Hermes, run setup again with --keep-deleted. To let them '
         'go, change it to "keep_deleted_chats": false in that file and run setup again.'),
        ("include_screenshots", "false", "true or false", ("--no-screenshots",), False,
         'To leave screenshots out, run setup again with --no-screenshots. To copy them, change it to '
         '"include_screenshots": true in that file and run setup again.'),
        ("kanban", "false", "true or false", ("--no-kanban",), False,
         "Run setup again with --kanban to archive Kanban boards, or with --no-kanban to leave them out."),
        ("profiles", "default", '"all" or a list of one or more profile names', (), None,
         'Change it in that file, for example to "profiles": ["default"] or "profiles": "all", and run setup again.'),
        ("profiles", [], '"all" or a list of one or more profile names', (), None,
         'Change it in that file, for example to "profiles": ["default"] or "profiles": "all", and run setup again.'),
        ("exclude_sources", "cli", "a list of names", (), None,
         'Change it in that file, for example to "exclude_sources": ["cli"], or to [] to leave out no source, and '
         "run setup again."))

    def test_wrong_typed_options_that_setup_will_not_guess(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        good = self.settings()
        path = self.settings_path()
        for key, value, want, flags, settled, fix in self.REFUSED:
            with self.subTest(key=key, value=value):
                damaged = json.dumps(dict(good, **{key: value})).encode()
                path.write_bytes(damaged)
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                       "--no-schedule")
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), f'Setup changed nothing: in the settings file {path}, "{key}" must be '
                                              f"{want}, and setup will not guess it. {fix}")
                self.assertEqual(path.read_bytes(), damaged, "the settings file is left as it is")
                if flags:  # the flag says what the user wants
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                           "--no-schedule", *flags)
                    self.assertEqual(code, 0, out)
                    self.assertEqual(self.settings(), dict(good, **{key: settled}))
                path.write_text(json.dumps(good), encoding="utf-8")

    def test_kept_pages_survive_a_wrong_typed_keep_deleted(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        self.h.add(bread_chat())
        self.h.add(bread_chat("test-chat-gone"))
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        self.assertEqual(self.h.run(), 0)
        pages = sorted((self.h.archive / "Laptop" / "contents").glob("*.html"))
        self.assertEqual(len(pages), 2, "the page of the chat deleted in Hermes is kept")
        self.settings_path().write_text(json.dumps(dict(self.settings(), keep_deleted_chats="true")), encoding="utf-8")
        code, out = self.setup("--no-schedule")
        self.assertEqual(code, 2, out)
        self.assertEqual(self.h.run(), 2, "runs stop too, so nothing is deleted")
        code, out = self.setup("--no-schedule", "--keep-deleted")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(sorted((self.h.archive / "Laptop" / "contents").glob("*.html")), pages)

    def kept_deleted_message(self, n: int) -> str:
        return (f"Setup changed nothing: the settings file {self.settings_path()} does not say whether to keep the "
                f"pages of chats and cards deleted in Hermes, and this device's last run kept {n} such page(s). "
                "The next run would delete them. To keep them, run setup again with --keep-deleted. To let them go, "
                'add "keep_deleted_chats": false to that file (write {"keep_deleted_chats": false} if it holds '
                "nothing readable) and run setup again.")

    def contents(self) -> list:
        folder = self.h.archive / "Laptop" / "contents"
        return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*.html"))

    def test_lost_keep_deleted_choice_is_not_guessed(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        self.h.add(bread_chat())
        self.h.add(bread_chat("test-chat-gone"))
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        self.assertEqual(self.h.run(), 0)
        pages, marker = self.contents(), self.marker().read_bytes()
        self.assertEqual(len(pages), 2, "the page of the chat deleted in Hermes is kept")
        for damage in (b"", b"{not json", b"null", b"[]", b"{}"):
            with self.subTest(damage=damage):
                self.settings_path().write_bytes(damage)
                with self.fake_hermes():  # without --no-schedule: the mocked scheduler records any schedule
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), self.kept_deleted_message(1))
                self.assertEqual(self.calls, [], "no schedule added, so no first run either")
                self.assertEqual(self.settings_path().read_bytes(), damage, "settings.json is left as it is")
                self.assertEqual((self.contents(), self.marker().read_bytes()), (pages, marker))
                with self.fake_hermes():
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                           "--no-schedule", "--keep-deleted")
                self.assertEqual(code, 0, out)
                self.assertTrue(self.settings()["keep_deleted_chats"])
                self.assertEqual(self.h.run(), 0)
                self.assertEqual(self.contents(), pages, "the kept page is still there after the next run")

    def copies(self) -> list:
        media = self.h.archive / "Laptop" / "contents" / "media"
        return sorted(p.name for p in media.glob("img-*"))

    def test_settings_and_state_both_lost(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        shot = self.h.root / "images" / "upload_gone.png"
        shot.parent.mkdir()
        shot.write_bytes(make_png(shade=3))
        self.h.add(bread_chat())
        self.h.add(desktop_attachment_chat([f"@image:{shot}"], sid="test-chat-gone"))
        board = self.h.board()
        board.card("t_0001", "Plan the garden")
        board.card("t_0002", "Water the garden")
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        board.delete("t_0002")
        shot.unlink()  # Hermes cleared its cache: the copy is the only one left
        self.assertEqual(self.h.run(), 0)
        pages, copies = self.contents(), self.copies()
        self.assertEqual((len(pages), len(copies)), (4, 1), "pages of the deleted chat and card, and the copy, kept")
        self.settings_path().write_bytes(b"{not json")
        (self.h.root / "hermes-logbook" / "state.json").unlink()
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
            self.assertEqual(code, 2)
            self.assertIn("This device's ID was lost with its damaged settings file", out)
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--take-over")
        self.assertEqual(code, 2)
        self.assertEqual(out.strip(), self.kept_deleted_message(2), "counted from catalog.js and boards.js")
        self.assertEqual(self.calls, [], "no schedule added, so no first run either")
        self.assertEqual(self.settings_path().read_bytes(), b"{not json")
        for _ in range(2):
            self.assertEqual(self.h.run(), 2, "the settings are still damaged, so runs change nothing")
        self.assertEqual((self.contents(), self.copies()), (pages, copies))
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                                   "--take-over", "--keep-deleted")
        self.assertEqual(code, 0, out)
        for _ in range(2):  # the run without a state, then the next one
            self.assertEqual(self.h.run(), 0)
            self.assertEqual((self.contents(), self.copies()), (pages, copies))

    def test_kept_deleted_values_in_the_state(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        self.h.add(bread_chat())
        self.h.add(bread_chat("test-chat-gone"))
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        self.assertEqual(self.h.run(), 0)
        state_file = self.h.root / "hermes-logbook" / "state.json"
        good = json.loads(state_file.read_text("utf-8"))
        gone = good["chats"]["default/test-chat-gone"]
        self.assertIs(gone["deleted"], True)
        page = self.h.archive / "Laptop" / "contents" / gone["file"]
        for value, kept in (("true", 1), (1, 1), (True, 0)):
            with self.subTest(value=value):
                state_file.write_text(json.dumps(good).replace('"deleted": true', f'"deleted": {json.dumps(value)}'),
                                      encoding="utf-8")
                if kept == 0:
                    page.unlink()  # its page is already gone: only its screenshot copy is left, and nothing shows it
                self.settings_path().write_bytes(b"{}")
                with self.fake_hermes():
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                           "--no-schedule")
                if kept:
                    self.assertEqual(code, 2)
                    self.assertEqual(out.strip(), self.kept_deleted_message(kept))
                    self.assertEqual(self.settings_path().read_bytes(), b"{}")
                else:
                    self.assertEqual(code, 0, out)

    def test_missing_settings_keep_the_device_id(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        uid = self.settings()["device_uid"]
        self.h.add(bread_chat())
        self.h.add(bread_chat("test-chat-gone"))
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        self.assertEqual(self.h.run(), 0)
        pages = self.contents()
        self.settings_path().unlink()
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
            self.assertEqual(code, 2)
            self.assertEqual(out.strip(), self.kept_deleted_message(1))
            self.assertFalse(self.settings_path().exists())
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                                   "--keep-deleted")
        self.assertEqual(code, 0, "the advised re-run works without --take-over: " + out)
        self.assertEqual(self.settings()["device_uid"], uid, "this device's ID is taken from its state")
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.contents(), pages)
        self.assertEqual(self.calls, [])

    def folder_gone_message(self, folder: Path) -> str:
        return (f"Setup changed nothing: the folder {folder} is missing or holds none of this device's pages, but "
                "this device archived into it before (is the drive or network share connected?). Run setup again "
                "once it is back. If you emptied or deleted that folder on purpose, rename "
                f"{self.h.root / 'hermes-logbook' / 'state.json'} to state.json.old and run setup again.")

    def kept_chat_with_copy(self) -> tuple:
        """A kept page of a chat deleted in Hermes whose screenshot copy is the only one left: (pages, copies)."""
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        shot = self.h.root / "images" / "upload_gone.png"
        shot.parent.mkdir()
        shot.write_bytes(make_png(shade=5))
        self.h.add(bread_chat())
        self.h.add(desktop_attachment_chat([f"@image:{shot}"], sid="test-chat-gone"))
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        shot.unlink()
        self.assertEqual(self.h.run(), 0)
        pages, copies = self.contents(), self.copies()
        self.assertEqual((len(pages), len(copies)), (2, 1))
        return pages, copies

    def test_device_folder_partly_restored(self):
        pages, copies = self.kept_chat_with_copy()
        folder = self.h.archive.resolve() / "Laptop"
        away = self.h.archive.parent / "away"
        for damage in (b"{not json", None):
            for left in ("marker only", "empty contents folder"):  # as a sync tool leaves it while it restores
                with self.subTest(settings=damage, left=left):
                    (folder / "contents").rename(away)
                    if left == "empty contents folder":
                        (folder / "contents").mkdir()
                    if damage is None:
                        self.settings_path().unlink()
                    else:
                        self.settings_path().write_bytes(damage)
                    before = sorted(p.relative_to(folder) for p in folder.rglob("*"))
                    with self.fake_hermes():
                        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
                    self.assertEqual(code, 2)
                    self.assertEqual(out.strip(), self.folder_gone_message(folder))
                    self.assertEqual(self.calls, [], "no schedule added, so no first run either")
                    self.assertEqual(sorted(p.relative_to(folder) for p in folder.rglob("*")), before)
                    self.assertEqual(self.settings_path().read_bytes() if damage else self.settings_path().exists(),
                                     damage or False, "settings.json is left as it is")
                    shutil.rmtree(folder / "contents", ignore_errors=True)
                    away.rename(folder / "contents")  # the sync tool brings the pages back
                    with self.fake_hermes():
                        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                               "--no-schedule", "--keep-deleted")
                    self.assertEqual(code, 0, out)
                    for _ in range(2):
                        self.assertEqual(self.h.run(), 0)
                        self.assertEqual((self.contents(), self.copies()), (pages, copies))

    @unittest.skipUnless(C.IS_WINDOWS, "only Windows paths ignore case")
    def test_logbook_folder_typed_in_another_case(self):
        pages, copies = self.kept_chat_with_copy()
        self.settings_path().write_bytes(b"{not json")
        typed = str(self.h.archive).upper()
        self.h.archive.rename(self.h.archive.parent / "away")
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", typed)
        self.assertEqual(code, 2)
        self.assertTrue(out.startswith("Setup changed nothing: the folder "), out)
        self.assertIn(" is missing or holds none of this device's pages, but this device archived into it before", out)
        self.assertFalse(self.h.archive.exists(), "no empty folder is made")
        self.assertEqual(self.settings_path().read_bytes(), b"{not json")
        (self.h.archive.parent / "away").rename(self.h.archive)
        self.assertEqual((self.contents(), self.copies()), (pages, copies))

    def test_device_folder_that_cannot_be_read(self):
        self.kept_chat_with_copy()
        folder = self.h.archive.resolve() / "Laptop"
        settings = self.settings_path().read_bytes()
        message = (f"Setup changed nothing: could not read the folder {folder} (Permission denied). Check that this "
                   "user may read it, then run setup again.")
        real_iterdir, real_is_file = Path.iterdir, Path.is_file

        def refused(real):
            def check(path, *args):
                if path == folder or folder in path.parents:
                    raise PermissionError(13, "Permission denied", str(path))
                return real(path, *args)
            return check
        marker = folder / S.archive.MARKER
        for what, real in (("listing", real_iterdir), ("reading a page", real_is_file)):
            with self.subTest(what=what):
                if what == "listing":
                    marker.rename(marker.with_name("away.json"))  # without it, setup lists the folder
                with mock.patch.object(Path, "iterdir" if what == "listing" else "is_file", refused(real)), \
                        self.fake_hermes():
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), message)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.settings_path().read_bytes(), settings)
                if what == "listing":
                    marker.with_name("away.json").rename(marker)

    def test_device_folder_removed_on_purpose(self):
        self.kept_chat_with_copy()
        self.settings_path().write_bytes(b"{not json")
        shutil.rmtree(self.h.archive / "Laptop")
        state = self.h.root / "hermes-logbook" / "state.json"
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                   "--no-schedule")
            self.assertEqual(code, 2)
            self.assertEqual(out.strip(), self.folder_gone_message(self.h.archive.resolve() / "Laptop"))
            old = state.read_bytes()
            state.rename(state.with_name("state.json.old"))  # the advised way out, which can be undone
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                   "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(len(self.contents()), 1, "the folder is filled again with the chat Hermes still has")
        self.assertTrue(state.is_file())
        self.assertEqual(state.with_name("state.json.old").read_bytes(), old, "the old state is kept as it was")

    def test_device_folder_out_of_reach(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        shot = self.h.root / "images" / "upload_gone.png"
        shot.parent.mkdir()
        shot.write_bytes(make_png(shade=4))
        self.h.add(bread_chat())
        self.h.add(desktop_attachment_chat([f"@image:{shot}"], sid="test-chat-gone"))
        self.assertEqual(self.h.run(), 0)
        self.h.remove("test-chat-gone")
        shot.unlink()
        self.assertEqual(self.h.run(), 0)
        pages, copies = self.contents(), self.copies()
        self.assertEqual((len(pages), len(copies)), (2, 1))
        folder = self.h.archive.resolve() / "Laptop"
        away = self.h.archive.parent / "away"
        message = self.folder_gone_message(folder)
        for damage in (b"{not json", None):  # damaged, or missing: then the ID comes from the state
            for gone in ("logbook folder", "device folder", "empty device folder"):  # as an unmounted share leaves it
                with self.subTest(settings=damage, gone=gone):
                    moved = self.h.archive if gone == "logbook folder" else folder
                    moved.rename(away)
                    if gone == "empty device folder":
                        folder.mkdir()
                    if damage is None:
                        self.settings_path().unlink()
                    else:
                        self.settings_path().write_bytes(damage)
                    with self.fake_hermes():
                        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive))
                    self.assertEqual(code, 2)
                    self.assertEqual(out.strip(), message)
                    self.assertEqual(self.calls, [], "no schedule added, so no first run either")
                    self.assertEqual(self.settings_path().read_bytes() if damage else self.settings_path().exists(),
                                     damage or False, "settings.json is left as it is")
                    self.assertEqual(self.h.archive.exists(), gone != "logbook folder", "no empty folder is made")
                    if gone == "empty device folder":
                        folder.rmdir()
                    away.rename(moved)  # the share is back
                    with self.fake_hermes():
                        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                               "--no-schedule", "--keep-deleted")
                    self.assertEqual(code, 0, out)
                    for _ in range(2):
                        self.assertEqual(self.h.run(), 0)
                        self.assertEqual((self.contents(), self.copies()), (pages, copies))

    def test_archive_folder_that_cannot_be_made(self):
        cases = [(str(self.h.archive.parent / "unplugged"), FileNotFoundError(2, "made-up: no such drive")),
                 (str(self.h.archive.parent / "locked"), PermissionError(13, "Permission denied"))]
        free = [c for c in "QRSTUVWXYZ" if not os.path.exists(f"{c}:/")] if C.IS_WINDOWS else []
        if free:
            cases.append((f"{free[0]}:/HermesLogbook", None))  # a drive letter that is not there
        before = self.settings_path().read_bytes()
        for folder, error in cases:
            with self.subTest(folder=folder):
                made_up = mock.patch.object(Path, "mkdir", side_effect=error) if error else nullcontext()
                with made_up, self.fake_hermes():
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", folder, "--no-schedule")
                self.assertEqual(code, 2)
                resolved = Path(folder).resolve()
                if isinstance(error, PermissionError):
                    self.assertEqual(out.strip(), f"Could not create the archive folder {resolved} (Permission "
                                                  "denied). Choose a folder this user may write to with "
                                                  "--archive-folder.")
                else:
                    self.assertEqual(out.strip(), S.folder_not_found_message(resolved))
                    self.assertTrue(out.startswith("Setup changed nothing: the archive folder "))
                self.assertEqual(self.settings_path().read_bytes(), before, "settings.json is left as it is")

    def test_lost_keep_deleted_choice_with_a_kept_card(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule",
                   "--keep-deleted")
        board = self.h.board()
        board.card("t_0001", "Plan the garden")
        board.card("t_0002", "Water the garden")
        self.assertEqual(self.h.run(), 0)
        board.delete("t_0002")
        self.assertEqual(self.h.run(), 0)
        pages = self.contents()
        self.assertEqual(len(pages), 2, "the page of the card deleted in Hermes is kept")
        self.settings_path().write_bytes(b"{}")
        code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertEqual(code, 2)
        self.assertEqual(out.strip(), self.kept_deleted_message(1))
        self.assertEqual(self.settings_path().read_bytes(), b"{}")
        with self.fake_hermes():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                   "--no-schedule", "--keep-deleted")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.h.run(), 0)
        self.assertEqual(self.contents(), pages)

    def test_damaged_settings_without_kept_pages_are_repaired_as_before(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        state = self.h.root / "hermes-logbook" / "state.json"
        for state_damage in (None, b"not json"):  # nothing deleted in it, or nothing readable in it
            with self.subTest(state_damage=state_damage):
                if state_damage is not None:
                    state.write_bytes(state_damage)
                self.settings_path().write_bytes(b"{}")
                with self.fake_hermes():
                    # Without a readable state the device's ID is lost too, so the folder needs --take-over.
                    code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive),
                                           "--no-schedule", *(("--take-over",) if state_damage else ()))
                self.assertEqual(code, 0, out)
                self.assertNotIn("does not say whether to keep", out)
                self.assertFalse(self.settings()["keep_deleted_chats"])

    def test_hermes_command_that_is_gone_is_looked_for_again(self):
        self.h.settings(device="Old", hermes_command=[str(self.h.root / "old-install" / "hermes.exe")])
        found = self.h.root / "bin" / ("hermes.exe" if C.IS_WINDOWS else "hermes")
        found.parent.mkdir()
        found.write_bytes(b"")
        with no_hermes_on_path():
            code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settings()["hermes_command"], [str(found)])

    def test_end_of_input_counts_as_no_answer(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True  # as Windows reports NUL

        def no_input(prompt=""):
            raise EOFError
        with mock.patch.object(S.sys, "stdin", Terminal()), mock.patch("builtins.input", no_input), \
                redirect_stdout(io.StringIO()):
            self.assertIsNone(S.ask("Name", "Laptop"), "no answer, not the default")
            self.assertIsNone(S.ask("Name"))
        path = self.settings_path()
        for damage, flags, example in (
                (b"{}", "--device-name and --archive-folder", '--device-name PC --archive-folder "~/HermesLogbook"'),
                (json.dumps(dict(self.settings(), device_name=5)).encode(), "--device-name", "--device-name PC")):
            with self.subTest(damage=damage):
                path.write_bytes(damage)
                with mock.patch.object(S.sys, "stdin", Terminal()), mock.patch("builtins.input", no_input):
                    code, out = self.setup("--no-schedule")
                self.assertEqual(code, 2)
                what = "device name and no archive folder" if " and " in flags else "device name"
                self.assertIn(f"Setup changed nothing: no {what} was given or could be read from the settings file. "
                              f"Run setup again with {flags}, for example:\n  python setup_device.py {example}\n", out)
                self.assertEqual(path.read_bytes(), damage, "nothing written")

    def test_setup_without_a_keyboard_and_damaged_settings_gives_a_message(self):
        self.settings_path().write_bytes(b"{}")
        home = self.h.root.parent / "home"
        home.mkdir()
        env = dict(os.environ, HERMES_HOME=str(self.h.root), HERMES_KANBAN_HOME=str(self.h.root), HOME=str(home),
                   USERPROFILE=str(home))
        r = subprocess.run([sys.executable, "-I", "-B", str(S.HERE / "setup_device.py"), "--hermes-home",
                            str(self.h.root), "--no-schedule"], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", env=env, cwd=str(home), timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("Setup changed nothing: no device name and no archive folder was given or could be read from "
                      "the settings file. Run setup again with --device-name and --archive-folder", r.stdout)
        self.assertEqual(self.settings_path().read_bytes(), b"{}")
        self.assertEqual(list(home.iterdir()), [])

    def test_damaged_settings_take_the_folder_from_this_devices_state(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        uid = self.settings()["device_uid"]
        out_folder = self.h.archive.resolve() / "Laptop"
        state = self.h.root / "hermes-logbook" / "state.json"
        for damage in (b"{}", json.dumps(dict(self.settings(), device_name=5)).encode()):
            with self.subTest(damage=damage):
                self.settings_path().write_bytes(damage)
                lacking = ("device name and no archive folder", "them") if damage == b"{}" else ("device name", "it")
                with self.fake_hermes(), mock.patch.object(S.sys, "stdin", io.StringIO()):
                    code, out = self.setup("--no-schedule")
                self.assertEqual(code, 0, out)
                self.assertIn(f"No {lacking[0]} was given or could be read from the settings file, so setup takes "
                              f"{lacking[1]} from the device folder this device's last run wrote to: {out_folder} "
                              f"(named in {state}).", out)
                self.assertNotIn("so setup offers", out, "no one could answer")
                self.assertEqual((self.settings()["device_name"], self.settings()["device_uid"]), ("Laptop", uid))
                self.assertEqual(Path(self.settings()["archive_root"]), self.h.archive.resolve())
                self.assertEqual(self.h.run(), 0)
        other = self.h.archive.parent / "other-logbook"
        self.settings_path().write_bytes(b"{}")
        with self.fake_hermes(), mock.patch.object(S.sys, "stdin", io.StringIO()):
            code, out = self.setup("--archive-folder", str(other), "--no-schedule")
        self.assertEqual(code, 2, "a name from another logbook folder is not offered: " + out)
        self.assertIn("Setup changed nothing: no device name was given", out)
        self.assertFalse(other.exists())

    def test_terminal_is_offered_the_folder_from_this_devices_state(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        lead = "No device name and no archive folder was given or could be read from the settings file, so setup "
        tail = (f" them from the device folder this device's last run wrote to: {self.h.archive.resolve() / 'Laptop'} "
                f"(named in {self.h.root / 'hermes-logbook' / 'state.json'}).")

        class Terminal(io.StringIO):
            def isatty(self):
                return True  # Windows reports NUL as one too

        def no_input(prompt=""):
            raise EOFError
        for answer, takes in ((lambda prompt="": "", False), (no_input, True)):
            with self.subTest(takes=takes):
                self.settings_path().write_bytes(b"{}")
                with self.fake_hermes(), mock.patch.object(S.sys, "stdin", Terminal()), \
                        mock.patch("builtins.input", answer):
                    code, out = self.setup("--no-schedule")
                self.assertEqual(code, 0, out)
                self.assertIn(lead + "offers" + tail, out)
                self.assertEqual(lead + "takes" + tail in out, takes, out)
                self.assertEqual(self.settings()["device_name"], "Laptop")
                self.assertEqual(Path(self.settings()["archive_root"]), self.h.archive.resolve())

    def test_hermes_folder_that_does_not_exist_is_refused(self):
        missing = self.h.root.parent / "hermes-hmoe"
        note = self.h.root.parent / "notes.txt"
        note.write_text("not a folder", encoding="utf-8")
        before = self.settings_path().read_bytes()
        for path in (missing, missing / "profiles" / "work", self.h.root / "profiles" / "wrok", note):
            with self.subTest(path=path):
                code, out = self.setup("--hermes-home", str(path), "--device-name", "Laptop", "--archive-folder",
                                       str(self.h.archive), "--no-schedule")
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), f"Setup changed nothing: there is no Hermes folder at {path} (given "
                                              "with --hermes-home). Check the path, or give the folder Hermes uses "
                                              "with --hermes-home.")
                self.assertFalse(missing.exists())
                self.assertFalse((self.h.root / "profiles").exists())
        self.assertEqual(self.settings_path().read_bytes(), before)
        args = ["--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule"]
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(missing)}), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(S.main(args), 2)
        self.assertIn(f"there is no Hermes folder at {missing} (from the HERMES_HOME variable).", out.getvalue())
        default = self.h.root.parent / "default-hermes"
        with mock.patch.dict(os.environ), mock.patch.object(C, "hermes_root", lambda override=None: default), \
                redirect_stdout(io.StringIO()) as out:
            os.environ.pop("HERMES_HOME", None)
            self.assertEqual(S.main(args), 2)
        self.assertIn(f"there is no Hermes folder at {default} (Hermes's default folder).", out.getvalue())
        self.assertFalse(default.exists())

    def test_folder_this_user_cannot_open_is_refused(self):
        # Python 3.9's Path.is_dir() raises PermissionError when a folder above the path cannot be opened.
        real = Path.is_dir
        before = self.settings_path().read_bytes()
        new = self.h.archive / "new"
        for blocked, message in (
                (self.h.root, f"Setup changed nothing: could not look at the Hermes folder {self.h.root} (Permission "
                              "denied). Check that this user may open it, or give the folder Hermes uses with "
                              "--hermes-home."),
                (self.h.archive, f"Setup changed nothing: could not look at {self.h.archive.resolve()} (Permission "
                                 "denied) while checking the archive folder. Check that this user may open it, or "
                                 "choose another folder with --archive-folder.")):
            def is_dir(path, blocked=blocked):
                if S.same_path(path, blocked):
                    raise PermissionError(13, "Permission denied", str(path))
                return real(path)
            with self.subTest(blocked=blocked.name), mock.patch.object(S.Path, "is_dir", is_dir):
                code, out = self.setup("--device-name", "Laptop", "--archive-folder", str(new), "--no-schedule")
                self.assertEqual(code, 2, out)
                self.assertEqual(out.strip(), message)
                self.assertNotIn("Traceback", out)
                self.assertEqual(self.settings_path().read_bytes(), before, "nothing written")
                self.assertFalse(new.exists())
                self.assertEqual(self.calls, [])

    def test_empty_hermes_folder_is_allowed(self):
        fresh = self.h.root.parent / "fresh-hermes"
        fresh.mkdir()
        with self.fake_hermes():
            code, out = self.setup("--hermes-home", str(fresh), "--device-name", "Laptop", "--archive-folder",
                                   str(self.h.archive.parent / "fresh-logbook"), "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertTrue((fresh / "hermes-logbook" / "settings.json").is_file())

    def test_logbook_folder_inside_a_device_folder_is_refused(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        self.h.add(bread_chat())
        self.assertEqual(self.h.run(), 0)
        other = self.h.archive.resolve() / "Desktop"
        other.mkdir()
        (other / S.archive.MARKER).write_text(json.dumps({"tool": "hermes-logbook", "device_uid": "1" * 32}),
                                              encoding="utf-8")
        own = self.h.archive.resolve() / "Laptop"
        before = self.settings_path().read_bytes()
        for folder, where, device in ((own / "new-logbook", f"is inside the device folder {own}", own),
                                      (own / "contents" / "x", f"is inside the device folder {own}", own),
                                      (other, "is a device folder", other),
                                      (other / "logbook", f"is inside the device folder {other}", other)):
            with self.subTest(folder=folder):
                code, out = self.setup("--archive-folder", str(folder), "--no-schedule")
                self.assertEqual(code, 2)
                self.assertEqual(out.strip(), f"The archive folder {folder} {where} (it has a .hermes-logbook.json). "
                                              "A device folder holds one device's pages, so a logbook cannot go "
                                              f"inside it. Give the logbook folder that holds it ({device.parent}) or "
                                              "a folder outside it with --archive-folder.")
                self.assertEqual(self.settings_path().read_bytes(), before)
                self.assertFalse((own / "new-logbook").exists())
        sibling = self.h.archive.resolve().parent / "new-logbook"
        code, out = self.setup("--archive-folder", str(sibling), "--no-schedule")
        self.assertEqual(code, 0, out)
        self.assertIn(self.old_folder_message(own), out)
        self.assertEqual(Path(self.settings()["archive_root"]), sibling)

    def test_status_and_remove(self):
        self.setup("--device-name", "Laptop", "--archive-folder", str(self.h.archive), "--no-schedule")
        code, out = self.setup("--status")
        self.assertEqual(code, 0)
        self.assertIn("Laptop", out)
        page = self.h.archive / "Laptop" / "keep-me.txt"
        page.parent.mkdir(parents=True)
        page.write_text("pages are never deleted by --remove")
        code, out = self.setup("--remove")
        self.assertEqual(code, 0)
        self.assertIn("remove", self.calls)
        self.assertFalse((self.h.root / "hermes-logbook" / "settings.json").exists())
        self.assertTrue(page.exists())


class ScheduleScoping(unittest.TestCase):
    """--remove and setup only remove or replace the schedule of their own Hermes home.

    Each test runs once per scheduler, with the platform switched and every scheduler command faked.
    """
    KINDS = ("windows", "mac", "linux")

    def setUp(self):
        self.h = FakeHermes()
        self.h.settings(device="Old")
        self.base = self.h.root.parent
        self.other = self.base / "other-hermes-home"

    def tearDown(self):
        self.h.close()

    @contextmanager
    def platform(self, kind):
        self.fake = FakeSchedulers()
        which = shutil.which
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(C, "IS_WINDOWS", kind == "windows"))
            stack.enter_context(mock.patch.object(C, "IS_MAC", kind == "mac"))
            stack.enter_context(mock.patch.object(C, "run_hidden", self.fake))
            stack.enter_context(mock.patch.object(S, "_mac_plist", lambda: self.base / "agents" / "x.plist"))
            stack.enter_context(mock.patch.object(S, "_systemd_dir", lambda: self.base / "systemd"))
            stack.enter_context(mock.patch.object(S.os, "getuid", lambda: 501, create=True))
            stack.enter_context(mock.patch.object(
                S.shutil, "which", lambda n, *a, **k: "/usr/bin/systemctl" if n == "systemctl" else which(n, *a, **k)))
            yield

    def make_schedule(self, kind, home=None) -> None:
        """A schedule as setup makes it for *home*; without a home, one whose command cannot be read."""
        cmd = S.archive_command(Path(home)) if home else ["/bin/true"]
        if kind == "windows":
            self.fake.task = S.windows_task_xml(cmd, 30, "2026-01-01T12:00:00").encode("utf-16")
        elif kind == "mac":
            S._mac_plist().parent.mkdir(parents=True, exist_ok=True)
            S._mac_plist().write_bytes(plistlib.dumps(S.mac_plist_data(cmd, 30, self.base)) if home else b"\0 damaged")
        else:
            service, timer = S.systemd_units(cmd, 30)
            S._systemd_dir().mkdir(parents=True, exist_ok=True)
            (S._systemd_dir() / "hermes-logbook.service").write_text(service, encoding="utf-8")
            (S._systemd_dir() / "hermes-logbook.timer").write_text(timer, encoding="utf-8")

    def schedule(self, kind):
        """The schedule's stored form (None when there is none), to compare before and after."""
        if kind == "windows":
            return self.fake.task
        if kind == "mac":
            return S._mac_plist().read_bytes() if S._mac_plist().is_file() else None
        units = [S._systemd_dir() / f"hermes-logbook.{ext}" for ext in ("service", "timer")]
        return b"".join(f.read_bytes() for f in units) if units[0].is_file() else None

    def main(self, *args) -> tuple:
        out = io.StringIO()
        with redirect_stdout(out):
            code = S.main(["--hermes-home", str(self.h.root), *args])
        return code, out.getvalue()

    def setup(self) -> tuple:
        return self.main("--device-name", "Laptop", "--archive-folder", str(self.h.archive))

    def settings_file(self) -> Path:
        return self.h.root / "hermes-logbook" / "settings.json"

    def changers(self) -> list:
        """Scheduler calls that change something (queries left out)."""
        return [c for c in self.fake.calls if not (c[0] == "schtasks" and c[1] == "/Query")]

    def test_remove_own_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.h.settings(device="Old")
                self.make_schedule(kind, self.h.root)
                code, out = self.main("--remove")
                self.assertEqual(code, 0, out)
                self.assertIsNone(self.schedule(kind), out)
                self.assertTrue(self.changers(), "the schedule was removed with its scheduler")
                self.assertFalse(self.settings_file().exists())

    def test_remove_leaves_another_homes_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.h.settings(device="Old")
                self.make_schedule(kind, self.other)
                before = self.schedule(kind)
                code, out = self.main("--remove")
                self.assertEqual(code, 0, out)
                self.assertIn(f"Left the schedule ({S.schedule_label()}) in place: "
                              f"it belongs to another Hermes home ({self.other}).", out)
                self.assertEqual(self.schedule(kind), before)
                self.assertEqual(self.changers(), [])
                self.assertFalse(self.settings_file().exists(), "this home's settings are still removed")

    def test_remove_leaves_an_unreadable_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.h.settings(device="Old")
                self.make_schedule(kind)
                before = self.schedule(kind)
                code, out = self.main("--remove")
                self.assertEqual(code, 0, out)
                self.assertIn(f"Left the schedule ({S.schedule_label()}) in place: "
                              "it could not be read, so it may belong to another Hermes home.", out)
                self.assertEqual(self.schedule(kind), before)
                self.assertEqual(self.changers(), [])

    def test_remove_without_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.h.settings(device="Old")
                code, out = self.main("--remove")
                self.assertEqual(code, 0, out)
                self.assertIn(f"No schedule found ({S.schedule_label()}).", out)
                self.assertEqual(self.changers(), [])

    def test_setup_replaces_own_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                with redirect_stdout(io.StringIO()):
                    S.install_schedule(self.h.root, self.base, 60)  # differs from the 30 minutes setup writes
                before = self.schedule(kind)
                code, out = self.setup()
                self.assertEqual(code, 0, out)
                self.assertIn("Scheduled:", out)
                self.assertNotEqual(self.schedule(kind), before)
                self.assertEqual(S.schedule_owner(self.h.root), ("own", str(self.h.root)))

    def test_setup_refuses_another_homes_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.make_schedule(kind, self.other)
                before = self.schedule(kind)
                code, out = self.setup()
                self.assertEqual(code, 2)
                self.assertIn(f"The schedule ({S.schedule_label()}) runs the logbook for another Hermes home "
                              f"({self.other}). Add --no-schedule here, or first stop the logbook for that home with "
                              f"setup_device.py --remove --hermes-home \"{self.other}\" (this removes that home's "
                              "schedule and logbook settings; its pages are kept).", out)
                self.assertEqual(self.schedule(kind), before)
                self.assertEqual(self.changers(), [])
                self.assertEqual(json.loads(self.settings_file().read_text("utf-8"))["device_name"], "Old")

    def test_setup_refuses_an_unreadable_schedule(self):
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.make_schedule(kind)
                before = self.schedule(kind)
                code, out = self.setup()
                self.assertEqual(code, 2)
                self.assertIn(f"The schedule ({S.schedule_label()}) could not be read, so it may belong to another "
                              "Hermes home. Check it and remove it yourself if no Hermes home needs it, "
                              "or add --no-schedule here.", out)
                self.assertEqual(self.schedule(kind), before)
                self.assertEqual(self.changers(), [])

    def test_windows_task_that_cannot_be_read_is_left_alone(self):
        for failing, task in (("xml", True), ("list", False)):  # a task that exists, or an unreadable task list
            with self.subTest(failing=failing), self.platform("windows"):
                self.h.settings(device="Old")
                if task:
                    self.make_schedule("windows", self.other)
                self.fake.failing = {failing}
                before = self.schedule("windows")
                code, out = self.setup()
                self.assertEqual(code, 2)
                self.assertIn(f"The schedule ({S.schedule_label()}) could not be read, so it may belong to another "
                              "Hermes home.", out)
                code, out = self.main("--remove")
                self.assertEqual(code, 0, out)
                self.assertIn(f"Left the schedule ({S.schedule_label()}) in place: it could not be read", out)
                self.assertEqual(self.schedule("windows"), before)
                self.assertEqual(self.changers(), [])

    def test_windows_task_list_that_cannot_be_decoded(self):
        with self.platform("windows"):
            self.fake.listing = b"\xff\xfe\x00"  # UTF-16 with half a character
            self.assertEqual(S.schedule_owner(self.h.root), ("unreadable", None))
            code, out = self.setup()
            self.assertEqual(code, 2)
            self.assertIn("could not be read, so it may belong to another Hermes home", out)
            self.assertEqual(self.changers(), [])

    def test_status_when_the_scheduler_cannot_be_started(self):
        for kind in self.KINDS:
            for error in (FileNotFoundError(2, "No such file"), subprocess.TimeoutExpired("x", 60)):
                with self.subTest(kind=kind, error=type(error).__name__), self.platform(kind):
                    self.h.settings(device="Old")
                    self.make_schedule(kind, self.h.root)
                    self.fake.error = error
                    self.assertEqual(S.schedule_status(), f"could not be read ({type(error).__name__})")
                    with mock.patch.object(S.K, "redaction_status", lambda root: "test"):
                        code, out = self.main("--status")
                    self.assertEqual(code, 0, out)
                    # Windows asks schtasks whose task it is, so there the owner cannot be read either.
                    self.assertIn("Schedule:       " + ("could not read which Hermes home the schedule runs the "
                                                       "logbook for" if kind == "windows" else
                                                       f"could not be read ({type(error).__name__})"), out)

    def status_queries(self) -> list:
        """Scheduler calls that read the schedule's state (not its owner)."""
        return [c for c in self.fake.calls if "/V" in c or c[1:2] == ["print"] or c[2:3] in (["is-active"], ["show"])]

    def test_status_shows_only_this_homes_schedule(self):
        for kind in self.KINDS:
            for damaged in (False, True):
                for owner in ("own", "other", "unreadable", "none"):
                    with self.subTest(kind=kind, damaged=damaged, owner=owner), self.platform(kind):
                        for f in (S._mac_plist(), S._systemd_dir() / "hermes-logbook.service",
                                  S._systemd_dir() / "hermes-logbook.timer"):
                            f.unlink(missing_ok=True)
                        self.h.settings(device="Old")
                        if damaged:
                            self.settings_file().write_bytes(b"{}")
                        if owner != "none":
                            self.make_schedule(kind, {"own": self.h.root, "other": self.other}.get(owner))
                        with mock.patch.object(S.K, "redaction_status", lambda root: "test"):
                            code, out = self.main("--status")
                        self.assertEqual(code, 1 if damaged else 0, out)
                        line = re.search(r"^Schedule:       (.*)$", out, re.M).group(1)
                        if owner == "own":
                            self.assertTrue(self.status_queries(), "the schedule's own state is shown")
                            continue
                        self.assertEqual(line, {
                            "other": f"none for this Hermes home (the schedule runs the logbook for {self.other})",
                            "unreadable": "could not read which Hermes home the schedule runs the logbook for",
                            "none": "not scheduled"}[owner])
                        self.assertEqual(self.status_queries(), [], "another home's schedule state is not shown")
                        self.assertEqual(self.changers(), [])

    def test_status_without_systemd_points_to_crontab(self):
        with self.platform("linux"), mock.patch.object(S.shutil, "which", lambda n, *a, **k: None), \
                mock.patch.object(S.K, "redaction_status", lambda root: "test"):
            code, out = self.main("--status")
        self.assertEqual(code, 0, out)
        self.assertIn("Schedule:       systemd not available (check `crontab -l`)", out)

    def test_windows_tools_are_started_by_their_full_path(self):
        with self.platform("windows"):
            code, out = self.setup()
            self.assertEqual(code, 0, out)
            S.schedule_status()
            self.assertEqual(self.main("--remove")[0], 0)
            self.assertIn(["schtasks", "/Delete", "/TN", S.TASK_NAME, "/F"], self.fake.calls)
            self.assertEqual(set(self.fake.programs), {C.windows_tool("schtasks.exe")})
            self.assertTrue(C.windows_tool("schtasks.exe").endswith(os.path.join("System32", "schtasks.exe")))

    def test_relative_hermes_home_is_made_absolute(self):
        cwd = os.getcwd()
        for kind in self.KINDS:
            with self.subTest(kind), self.platform(kind):
                self.h.settings(device="Old")
                os.chdir(self.base)
                try:
                    code, out = self.main("--hermes-home", self.h.root.name, "--device-name", "Laptop",
                                          "--archive-folder", str(self.h.archive))
                finally:
                    os.chdir(cwd)
                self.assertEqual(code, 0, out)
                self.assertEqual(S.schedule_owner(self.h.root)[0], "own", "found again from another folder")
                self.assertEqual(self.main("--remove")[0], 0)
                self.assertIsNone(self.schedule(kind))

    def test_systemd_unit_with_dollar_and_percent_is_read_back(self):
        home = self.base / "a$HOME b%c"
        with self.platform("linux"):
            self.make_schedule("linux", home)
            self.assertEqual(S.schedule_owner(home), ("own", str(home)))
            self.assertEqual(S.schedule_owner(self.h.root)[0], "other")

    def test_linux_status_shows_the_last_result(self):
        with self.platform("linux"):
            self.fake.replies["show"] = ("Result=exit-code\nExecMainStatus=3\n"
                                         "ExecMainExitTimestamp=Thu 2026-11-26 10:00:00 UTC\n")
            self.assertEqual(S.schedule_status(),
                             "timer active; last result: 3 (exit-code) at Thu 2026-11-26 10:00:00 UTC")
            self.assertIn(["systemctl", "--user", "show", "hermes-logbook.service", "-p", "Result", "-p",
                           "ExecMainStatus", "-p", "ExecMainExitTimestamp"], self.fake.calls)
            self.fake.replies["show"] = "Result=success\nExecMainStatus=0\nExecMainExitTimestamp=\n"
            self.assertEqual(S.schedule_status(), "timer active; no run has finished yet")
            del self.fake.replies["show"]  # an old systemd that cannot show these
            self.assertEqual(S.schedule_status(), "timer active")

    def test_windows_task_read_in_any_encoding(self):
        with self.platform("windows"):
            xml = S.windows_task_xml(S.archive_command(self.h.root), 30, "2026-01-01T12:00:00")
            for data in (xml.encode("utf-16"), xml.encode("utf-16-le"), xml.encode("utf-8")):
                self.fake.task = data
                self.assertEqual(S.schedule_owner(self.h.root)[0], "own")

    def test_same_path(self):
        self.assertTrue(S.same_path(self.h.root, self.h.root / "x" / ".."))
        with mock.patch.object(C, "IS_MAC", True):
            self.assertTrue(S.same_path(self.h.root, str(self.h.root).upper()))
        self.assertFalse(S.same_path(self.h.root, self.other))


if __name__ == "__main__":
    unittest.main()
