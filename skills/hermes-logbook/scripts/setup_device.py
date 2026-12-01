#!/usr/bin/env python3
"""Set up (or change, check, or remove) hermes-logbook on this device.

    python setup_device.py --device-name PC --archive-folder "~/HermesLogbook"
    python setup_device.py --status
    python setup_device.py --remove

What setup does, and nothing more:
  1. writes the settings file <Hermes home>/hermes-logbook/settings.json
  2. creates this device's folder inside the archive folder
  3. adds a schedule that runs archive.py every 30 minutes by default (Task
     Scheduler on Windows, a LaunchAgent on macOS, a systemd user timer on Linux)
     and starts the first run in the background. The schedule's name is the same
     for every Hermes home of this user, so setup and --remove only replace or
     remove a schedule whose command line names this Hermes home.

Nothing here is sent anywhere, and no Hermes settings or credentials are read or changed.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape, unescape

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # keep the skill folder free of __pycache__
sys.path.insert(0, str(HERE))
import archive  # noqa: E402
import logbook_common as C  # noqa: E402
import logbook_kanban as K  # noqa: E402
import logbook_ocr  # noqa: E402

TASK_NAME = "Hermes Logbook"            # Windows Task Scheduler
LAUNCHD_LABEL = "local.hermes-logbook"  # macOS LaunchAgent
SYSTEMD_UNIT = "hermes-logbook"         # Linux systemd user units


def say(msg: str = "") -> None:
    print(msg, flush=True)


def ask(prompt: str, default: str = "") -> str | None:
    """The answer typed, default for an empty one, or None when no one can answer (no terminal, end of input)."""
    if not sys.stdin.isatty():
        return None
    try:
        got = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:  # Windows counts NUL as a terminal, so isatty() does not catch "no one can type"
        say()
        return None
    return got or default


def python_for_schedule() -> str:
    exe = Path(sys.executable)
    if C.IS_WINDOWS and exe.name.lower() == "python.exe" and exe.with_name("pythonw.exe").is_file():
        return str(exe.with_name("pythonw.exe"))  # no console window every 30 minutes
    return str(exe)


def archive_command(root: Path) -> list:
    return [python_for_schedule(), str(HERE / "archive.py"), "--hermes-home", str(root), "--quiet"]


def _norm(p) -> str:
    p = os.path.normcase(os.path.realpath(os.path.expanduser(str(p))))
    return p.lower() if C.IS_MAC else p  # macOS volumes are case-insensitive by default


def same_path(a, b) -> bool:
    return _norm(a) == _norm(b)


def inside(path, folder) -> bool:
    """True when path is folder or inside it, in any upper or lower case on Windows and macOS."""
    a, b = _norm(path), _norm(folder)
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # on different drives
        return False


def archive_folder_problem(folder: Path, root: Path) -> str | None:
    """Why folder cannot be the archive folder, or None. The user shares the whole folder with other devices."""
    home = Path.home().resolve()
    example = home / "HermesLogbook"
    if same_path(folder, home) or folder.parent == folder:
        return f"Please choose a dedicated folder (for example {example}), not your home folder or a drive root."
    if inside(folder, root):
        return f"The archive folder must be outside the Hermes folder. For example: {example}"
    for held, what in ((root, "the Hermes folder"), (home, "your home folder")):
        if inside(held, folder):
            return (f"The archive folder {folder} holds {what} {Path(os.path.realpath(str(held)))}, and the whole "
                    "archive folder is shared with your other devices. Choose a folder of its own for the logbook, "
                    f"for example {example}")
    for p in (folder, *folder.parents):
        if os.path.lexists(str(p)):
            try:
                is_dir = p.is_dir()
            except OSError as e:  # Python 3.9 raises when a folder on the way cannot be opened
                return (f"Setup changed nothing: could not look at {p} ({e.strerror or type(e).__name__}) while "
                        "checking the archive folder. Check that this user may open it, or choose another folder "
                        "with --archive-folder.")
            if is_dir:
                break
            return (f"The archive folder cannot be made at {folder}: {p} is a file, not a folder. "
                    "Choose another --archive-folder.")
    for p in (folder, *folder.parents):
        # lexists() never raises: a marker it cannot see sits in a folder setup cannot write to either.
        if os.path.lexists(str(p / C.MARKER)):
            # Deleting an old device folder, as setup's own notice suggests, would delete a logbook inside it.
            where = "is a device folder" if p == folder else f"is inside the device folder {p}"
            return (f"The archive folder {folder} {where} (it has a {C.MARKER}). A device folder holds one device's "
                    f"pages, so a logbook cannot go inside it. Give the logbook folder that holds it ({p.parent}) or "
                    "a folder outside it with --archive-folder.")
    return None


def hermes_home_problem(given: str | None) -> str | None:
    """Why setup must not use the Hermes folder named by --hermes-home, HERMES_HOME or the default, or None.

    Only a missing folder (a mistyped path) is refused: an empty one may be the home of a Hermes that has not
    run yet.
    """
    raw = given or os.environ.get("HERMES_HOME")
    source = ("given with --hermes-home" if given else "from the HERMES_HOME variable" if raw
              else "Hermes's default folder")
    path = Path(os.path.abspath(Path(raw).expanduser())) if raw else C.hermes_root(None)
    try:
        if path.is_dir():
            return None
    except OSError as e:  # Python 3.9 raises when a folder above it cannot be opened
        return (f"Setup changed nothing: could not look at the Hermes folder {path} ({e.strerror or type(e).__name__})."
                " Check that this user may open it, or give the folder Hermes uses with --hermes-home.")
    return (f"Setup changed nothing: there is no Hermes folder at {path} ({source}). Check the path, or give the "
            "folder Hermes uses with --hermes-home.")


def writable_problem(folder: Path) -> str | None:
    """Why this user cannot write in folder, found by making and removing a small temporary file, or None.

    Only a file that cannot be made counts: one that cannot be removed again is left behind.
    """
    try:
        fd, probe = tempfile.mkstemp(prefix=".tmp-", dir=str(folder))
    except OSError as e:
        return (f"Could not write in the archive folder {folder} ({e.strerror or type(e).__name__}). Choose a folder "
                "this user may write to with --archive-folder.")
    try:
        os.close(fd)
    finally:
        for _ in range(3):  # a virus scanner or sync tool may hold the new file open for a moment
            try:
                os.unlink(probe)
                break
            except FileNotFoundError:
                break
            except OSError:
                time.sleep(0.2)
    return None


def schtasks(*args) -> list:
    return [C.windows_tool("schtasks.exe"), *args]


def windows_task_xml(cmd: list, minutes: int, start: str) -> str:
    args = " ".join(f'"{a}"' for a in cmd[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>hermes-logbook: read-only copies of Hermes chats and Kanban cards</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition><Interval>PT{minutes}M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(cmd[0])}</Command>
      <Arguments>{escape(args)}</Arguments>
      <WorkingDirectory>{escape(str(HERE))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _windows_install(cmd: list, minutes: int) -> None:
    xml = windows_task_xml(cmd, minutes, dt.datetime.now().replace(microsecond=0).isoformat())
    with tempfile.TemporaryDirectory(prefix="logbook-setup-") as td:
        f = Path(td) / "task.xml"
        f.write_text(xml, encoding="utf-16")
        r = C.run_hidden(schtasks("/Create", "/TN", TASK_NAME, "/XML", str(f), "/F"), timeout=60)
    if r.returncode != 0:
        raise SystemExit(f"Could not create the scheduled task: {(r.stderr or r.stdout).strip()}")
    C.run_hidden(schtasks("/Run", "/TN", TASK_NAME), timeout=60)
    say(f"Scheduled: Task Scheduler task \"{TASK_NAME}\" (every {minutes} minutes). First run started.")


def _mac_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def mac_plist_data(cmd: list, minutes: int, app: Path) -> dict:
    return {"Label": LAUNCHD_LABEL, "ProgramArguments": cmd, "StartInterval": minutes * 60, "RunAtLoad": True,
            "ProcessType": "Background", "LowPriorityIO": True, "Nice": 10,
            "StandardOutPath": str(app / "launchd.log"), "StandardErrorPath": str(app / "launchd.log")}


def _mac_install(cmd: list, minutes: int, app: Path) -> None:
    plist = _mac_plist()
    plist.parent.mkdir(parents=True, exist_ok=True)
    with open(plist, "wb") as f:
        plistlib.dump(mac_plist_data(cmd, minutes, app), f)
    domain = f"gui/{os.getuid()}"
    C.run_hidden(["launchctl", "bootout", domain, str(plist)], timeout=60)
    r = C.run_hidden(["launchctl", "bootstrap", domain, str(plist)], timeout=60)
    if r.returncode != 0:
        raise SystemExit(f"Could not load the LaunchAgent: {(r.stderr or r.stdout).strip()}")
    say(f"Scheduled: LaunchAgent {LAUNCHD_LABEL} (every {minutes} minutes). First run started.")


def _systemd_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def systemd_units(cmd: list, minutes: int) -> tuple:
    """(service text, timer text) for a systemd user timer."""
    def q(a: str) -> str:  # systemd expands % specifiers and $VARIABLES even inside quotes
        return '"' + a.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'
    service = ("[Unit]\nDescription=hermes-logbook: read-only copies of Hermes chats and Kanban cards\n\n"
               f"[Service]\nType=oneshot\nExecStart={' '.join(q(a) for a in cmd)}\nNice=10\nIOSchedulingClass=idle\n")
    timer = (f"[Unit]\nDescription=Run hermes-logbook every {minutes} minutes\n\n"
             f"[Timer]\nOnBootSec=5min\nOnUnitActiveSec={minutes}min\n\n[Install]\nWantedBy=timers.target\n")
    return service, timer


def _linux_install(cmd: list, minutes: int) -> None:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        _print_cron(cmd, minutes)
        return
    d = _systemd_dir()
    d.mkdir(parents=True, exist_ok=True)
    service, timer = systemd_units(cmd, minutes)
    (d / f"{SYSTEMD_UNIT}.service").write_text(service, encoding="utf-8")
    (d / f"{SYSTEMD_UNIT}.timer").write_text(timer, encoding="utf-8")
    C.run_hidden([systemctl, "--user", "daemon-reload"], timeout=60)
    r = C.run_hidden([systemctl, "--user", "enable", "--now", f"{SYSTEMD_UNIT}.timer"], timeout=60)
    if r.returncode != 0:
        say(f"systemd user timers are not available here ({(r.stderr or r.stdout).strip()[:120]}).")
        _print_cron(cmd, minutes)
        return
    C.run_hidden([systemctl, "--user", "start", f"{SYSTEMD_UNIT}.service", "--no-block"], timeout=60)
    say(f"Scheduled: systemd user timer {SYSTEMD_UNIT}.timer (every {minutes} minutes). First run started.")


def _print_cron(cmd: list, minutes: int) -> None:
    # cron turns an unescaped % into a new line, and the shell expands $ and ` inside double quotes.
    line = " ".join(shlex.quote(a) for a in cmd).replace("%", "\\%")
    say("Add this line yourself with `crontab -e` to run the archive automatically:")
    say(f"  */{minutes} * * * * {line}")


def install_schedule(root: Path, app: Path, minutes: int) -> None:
    cmd = archive_command(root)
    if C.IS_WINDOWS:
        _windows_install(cmd, minutes)
    elif C.IS_MAC:
        _mac_install(cmd, minutes, app)
    else:
        _linux_install(cmd, minutes)


def schedule_label() -> str:
    if C.IS_WINDOWS:
        return f'Task Scheduler task "{TASK_NAME}"'
    if C.IS_MAC:
        return f"LaunchAgent {LAUNCHD_LABEL}"
    return f"systemd user timer {SYSTEMD_UNIT}.timer"


def _home_argument(args) -> str | None:
    args = [str(x) for x in args]
    for flag, value in zip(args, args[1:]):
        if flag == "--hermes-home":
            return value
    return None


def _task_home(xml: str) -> str | None:
    m = re.search(r"<Arguments>(.*?)</Arguments>", xml, re.S)
    if not m:
        return None
    args = unescape(m.group(1), {"&quot;": '"', "&apos;": "'"})
    return _home_argument(a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', args))


def _decodings(data: bytes) -> list:
    """schtasks output decoded each plausible way: its pipe encoding is not documented and may be a code page."""
    wide = data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in data[:200]
    codecs = ("utf-16",) if wide else ("utf-8", "oem", "mbcs")
    found = []
    for codec in codecs:
        try:
            found.append(data.decode(codec))
        except (LookupError, UnicodeDecodeError):
            pass
    return found


def _task_listed(text: str) -> bool:
    """True when schtasks's task list (/FO CSV /NH) has the logbook's task. Task names are never translated."""
    want = "\\" + TASK_NAME.lower()
    return any(row and row[0].strip().lower() == want for row in csv.reader(io.StringIO(text)))


def _owner(root: Path, homes: list) -> tuple:
    homes = [h for h in homes if h]
    if not homes:
        return "unreadable", None
    if any(same_path(h, root) for h in homes):
        return "own", str(root)
    return "other", homes[0]


def schedule_owner(root: Path) -> tuple:
    """("none" | "own" | "other" | "unreadable", Hermes home or None) for the schedule under the fixed name.

    Every Hermes home of this user shares that name; the --hermes-home in its command line tells them apart.
    """
    if C.IS_WINDOWS:
        # schtasks reports a missing task in the system's language, so "not found" is read from the task list.
        try:
            listed = C.run_hidden(schtasks("/Query", "/FO", "CSV", "/NH"), timeout=60, text=False)
            texts = _decodings(listed.stdout or b"")
            if listed.returncode != 0 or not texts:
                return "unreadable", None
            if not any(_task_listed(x) for x in texts):
                return "none", None
            r = C.run_hidden(schtasks("/Query", "/TN", TASK_NAME, "/XML"), timeout=60, text=False)
        except (OSError, subprocess.SubprocessError, csv.Error):
            return "unreadable", None
        if r.returncode != 0:
            return "unreadable", None
        return _owner(root, [_task_home(x) for x in _decodings(r.stdout or b"")])
    if C.IS_MAC:
        plist = _mac_plist()
        if not plist.exists():
            return "none", None
        try:
            with open(plist, "rb") as f:
                args = plistlib.load(f).get("ProgramArguments")
        except Exception:  # noqa: BLE001 - a damaged or foreign plist counts as unreadable
            return "unreadable", None
        return _owner(root, [_home_argument(args)] if isinstance(args, list) else [])
    service = _systemd_dir() / f"{SYSTEMD_UNIT}.service"
    if not service.exists() and not service.with_suffix(".timer").exists():
        return "none", None
    try:
        m = re.search(r"^ExecStart=(.*)$", service.read_text(encoding="utf-8"), re.M)
    except (OSError, UnicodeDecodeError):
        return "unreadable", None
    quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(1)) if m else []
    # Undo the quoting of systemd_units().
    return _owner(root, [_home_argument(re.sub(r"\\(.)", r"\1", a).replace("%%", "%").replace("$$", "$")
                                        for a in quoted)])


def schedule_conflict(root: Path) -> str | None:
    """Why setup must not replace the existing schedule, or None."""
    if not C.IS_WINDOWS and not C.IS_MAC and not shutil.which("systemctl"):
        return None  # setup only prints a crontab line
    owner, home = schedule_owner(root)
    if owner == "other":
        return (f"The schedule ({schedule_label()}) runs the logbook for another Hermes home ({home}). Add "
                "--no-schedule here, or first stop the logbook for that home with setup_device.py --remove "
                f"--hermes-home \"{home}\" (this removes that home's schedule and logbook settings; its pages are "
                "kept).")
    if owner == "unreadable":
        return (f"The schedule ({schedule_label()}) could not be read, so it may belong to another Hermes home. "
                "Check it and remove it yourself if no Hermes home needs it, or add --no-schedule here.")
    return None


def remove_schedule(root: Path) -> None:
    owner, home = schedule_owner(root)
    if owner == "other":
        say(f"Left the schedule ({schedule_label()}) in place: it belongs to another Hermes home ({home}).")
        return
    if owner == "unreadable":
        say(f"Left the schedule ({schedule_label()}) in place: "
            "it could not be read, so it may belong to another Hermes home.")
        return
    if owner == "none":
        say(f"No schedule found ({schedule_label()})."
            + ("" if C.IS_WINDOWS or C.IS_MAC else
               " If you added a crontab line yourself, remove it with `crontab -e`."))
        return
    if C.IS_WINDOWS:
        r = C.run_hidden(schtasks("/Delete", "/TN", TASK_NAME, "/F"), timeout=60)
        say("Removed the scheduled task." if r.returncode == 0
            else f"Could not remove the scheduled task: {(r.stderr or r.stdout).strip()}")
    elif C.IS_MAC:
        plist = _mac_plist()
        C.run_hidden(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)], timeout=60)
        if plist.is_file():
            plist.unlink()
        say("Removed the LaunchAgent.")
    else:
        systemctl = shutil.which("systemctl")
        if systemctl:
            C.run_hidden([systemctl, "--user", "disable", "--now", f"{SYSTEMD_UNIT}.timer"], timeout=60)
        for ext in ("service", "timer"):
            f = _systemd_dir() / f"{SYSTEMD_UNIT}.{ext}"
            if f.is_file():
                f.unlink()
        if systemctl:
            C.run_hidden([systemctl, "--user", "daemon-reload"], timeout=60)
        say("Removed the systemd timer (if you added a crontab line yourself, remove it with `crontab -e`).")


def schedule_line(root: Path) -> str:
    """The schedule's state for --status, shown only when the schedule runs the logbook for this Hermes home."""
    owner, home = schedule_owner(root)
    if owner == "other":
        return f"none for this Hermes home (the schedule runs the logbook for {home})"
    if owner == "unreadable":
        return "could not read which Hermes home the schedule runs the logbook for"
    if owner == "none" and (C.IS_WINDOWS or C.IS_MAC or shutil.which("systemctl")):
        return "not scheduled"
    return schedule_status()  # without systemd it points to crontab


def schedule_status() -> str:
    try:
        return _schedule_status()
    except (OSError, subprocess.SubprocessError) as e:  # the scheduler is missing or did not answer in time
        return f"could not be read ({type(e).__name__})"


def _schedule_status() -> str:
    if C.IS_WINDOWS:
        r = C.run_hidden(schtasks("/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"), timeout=60)
        if r.returncode != 0:
            return "not scheduled"
        keep = ("Status:", "Next Run Time:", "Last Run Time:", "Last Result:")
        return "; ".join(" ".join(x.split()) for x in r.stdout.splitlines() if x.strip().startswith(keep))
    if C.IS_MAC:
        r = C.run_hidden(["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], timeout=60)
        if r.returncode != 0:
            return "not scheduled"
        keep = ("state =", "last exit code =", "run interval =")
        return "; ".join(x.strip() for x in r.stdout.splitlines() if x.strip().startswith(keep))
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return "systemd not available (check `crontab -l`)"
    r = C.run_hidden([systemctl, "--user", "is-active", f"{SYSTEMD_UNIT}.timer"], timeout=60)
    timer = f"timer {r.stdout.strip() or 'unknown'}"
    r = C.run_hidden([systemctl, "--user", "show", f"{SYSTEMD_UNIT}.service", "-p", "Result", "-p", "ExecMainStatus",
                      "-p", "ExecMainExitTimestamp"], timeout=60)
    shown = dict(x.split("=", 1) for x in r.stdout.splitlines() if "=" in x) if r.returncode == 0 else {}
    if "ExecMainStatus" not in shown:
        return timer
    finished = shown.get("ExecMainExitTimestamp", "").strip()
    if finished in ("", "n/a"):
        return f"{timer}; no run has finished yet"
    status, result = shown["ExecMainStatus"].strip(), shown.get("Result", "?").strip()
    return f"{timer}; last result: {status} ({result}) at {finished}"


# A wrong-typed value of one of these could delete kept pages or put more into the shared folder than the user
# chose, so setup stops instead of using the default: (flags that settle it, how to fix it).
NO_GUESS = {
    "keep_deleted_chats": (("keep_deleted",), "To keep the pages of chats and cards deleted in Hermes, run setup "
                           "again with --keep-deleted. To let them go, change it to \"keep_deleted_chats\": false in "
                           "that file and run setup again."),
    "include_screenshots": (("no_screenshots",), "To leave screenshots out, run setup again with --no-screenshots. "
                            "To copy them, change it to \"include_screenshots\": true in that file and run setup "
                            "again."),
    "kanban": (("kanban", "no_kanban"), "Run setup again with --kanban to archive Kanban boards, or with "
               "--no-kanban to leave them out."),
    "profiles": ((), 'Change it in that file, for example to "profiles": ["default"] or "profiles": "all", and run '
                 "setup again."),
    "exclude_sources": ((), 'Change it in that file, for example to "exclude_sources": ["cli"], or to [] to leave '
                        "out no source, and run setup again."),
}


def options_text(s: dict) -> str:
    return (f"screenshots={s['include_screenshots']} text-in-screenshots={s['ocr']} "
            f"system-prompt={s['include_system_prompt']} keep-deleted={s['keep_deleted_chats']} kanban={s['kanban']}")


def read_state(app: Path) -> dict:
    state = C.read_json(app / "state.json", {})
    return state if isinstance(state, dict) else {}


def last_device_folder(state: dict, folder) -> Path | None:
    """The device folder this device's last run wrote to, as its state names it, or None.

    None too when folder (the logbook folder setup was given, if any) is not the one that holds it.
    """
    out = state.get("archive")
    if not isinstance(out, str) or not os.path.isabs(out):
        return None
    out = Path(out)
    try:
        if C.validate_device_name(out.name) != out.name:
            return None
    except ValueError:
        return None
    return None if folder and not same_path(folder, out.parent) else out


def kept_deleted(state: dict, out: Path) -> int:
    """How many pages in the device folder out the last run kept for chats and cards deleted in Hermes.

    Taken from state.json; when it has no readable list of chats or of cards, from the device's own
    data files, read as a run without a state reads them. Any "deleted" value other than false counts.
    """
    data = out / "contents" / "data"
    chats = state.get("chats") if isinstance(state.get("chats"), dict) else archive.recover_chats(data, {})
    cards = state.get("cards") if isinstance(state.get("cards"), dict) else archive.recover_cards(data)[0]
    kept = 0
    for group, entries, folder in (("chats", chats, out / "contents"), ("cards", cards, out / "contents" / "cards")):
        for v in entries.values():
            if (isinstance(v, dict) and v.get("deleted", False) is not False
                    and archive.page_name_ok(group, v.get("file")) and (folder / v["file"]).is_file()):
                kept += 1
    return kept


def listed_pages(state: dict, out: Path) -> list:
    """The pages of the chats and cards state.json lists, as paths in the device folder out."""
    found = []
    for group, folder in (("chats", out / "contents"), ("cards", out / "contents" / "cards")):
        entries = state.get(group)
        for v in entries.values() if isinstance(entries, dict) else ():
            if isinstance(v, dict) and archive.page_name_ok(group, v.get("file")):
                found.append(folder / v["file"])
    return found


def folder_gone(state: dict, out: Path) -> bool:
    """True when this device archived into out before but none of the pages its state lists is there.

    A folder holding only the marker or an empty contents folder, as a sync tool leaves it while it
    restores, counts as gone: the kept pages could not be counted there.
    """
    if not archive.archived_here(out, state):
        return False
    pages = listed_pages(state, out)
    return not any(p.is_file() for p in pages) if pages else archive.missing_or_empty(out)


def raw_setting(path: Path, key: str):
    """A setting as the file holds it, None when the file or the key cannot be read."""
    try:
        return (C.read_json_dict(path) or {}).get(key)
    except ValueError:
        return None


def old_folder_message(old, logbook) -> str:
    return (f"This device no longer updates its old folder {old}. Devices that still use the logbook folder "
            f"{logbook} list it, and search still finds its chats. Delete that folder yourself once your other "
            "devices no longer need it; setup never deletes it.")


def last_folder_message(lacking: list, last, state_path, verb: str) -> str:
    """verb is "offers" before setup asks in a terminal, "takes" when no one could answer."""
    return (f"No {' and no '.join(lacking)} was given or could be read from the settings file, so setup {verb} "
            f"{'them' if len(lacking) > 1 else 'it'} from the device folder this device's last run wrote to: "
            f"{last} (named in {state_path}).")


def folder_not_found_message(folder) -> str:
    return (f"Setup changed nothing: the archive folder {folder} was not found (is the drive connected?). "
            "Connect the drive, or choose another folder with --archive-folder.")


def missing_message(lacking: list, flags: list) -> str:
    return (f"Setup changed nothing: no {' and no '.join(lacking)} was given or could be read from the settings "
            f"file. Run setup again with {' and '.join(flags)}, for example:")


def do_setup(a, root: Path, app: Path) -> int:
    path = app / "settings.json"
    s, problem, wrong = C.read_settings(path)
    unsettled = [k for k, (flags, _) in NO_GUESS.items() if k in wrong and not any(getattr(a, f) for f in flags)]
    for key in unsettled:
        say(f"Setup changed nothing: in the settings file {path}, {wrong[key]}, and setup will not guess it. "
            f"{NO_GUESS[key][1]}")
    if unsettled:
        return 2
    s = s or dict(C.DEFAULT_SETTINGS)
    stored = read_state(app)
    if not s["device_uid"] and isinstance(stored.get("device_uid"), str):
        # Settings lost or damaged: the runs keep this device's ID in their state too.
        s["device_uid"] = stored["device_uid"]
    id_lost = bool(problem) and not s["device_uid"]

    old_name, old_root = s["device_name"], s["archive_root"]
    name = a.device_name or s["device_name"]
    folder = a.archive_folder or s["archive_root"]
    lacking = [w for w, v in (("device name", name), ("archive folder", folder)) if not v]
    last = last_device_folder(stored, folder) if lacking else None
    if last and sys.stdin.isatty():
        say(last_folder_message(lacking, last, app / "state.json", "offers"))
    unanswered = []
    if not name:
        name = ask("Name for this device (for example Laptop, Desktop, Work laptop)", last.name if last else "")
        if name is None:
            unanswered.append("device name")
            name = last.name if last else ""
    if not folder:
        folder = ask("Archive folder (shared between your devices)", str(last.parent) if last else "")
        if folder is None:
            unanswered.append("archive folder")
            folder = str(last.parent) if last else ""
    if last and unanswered:
        say(last_folder_message(unanswered, last, app / "state.json", "takes"))
    missing = [(what, flag, example) for what, flag, example, value in (
        ("device name", "--device-name", "PC", name),
        ("archive folder", "--archive-folder", '"~/HermesLogbook"', folder)) if not value]
    if missing:
        say(missing_message([m[0] for m in missing], [m[1] for m in missing]))
        say(f"  python setup_device.py {' '.join(f'{m[1]} {m[2]}' for m in missing)}")
        return 2
    try:
        s["device_name"] = C.validate_device_name(name)
    except ValueError as e:
        say(str(e))
        return 2
    # abspath first: Python 3.9's resolve() leaves a relative path that does not exist relative on Windows.
    folder_path = Path(os.path.abspath(os.path.expanduser(folder))).resolve()
    refused = archive_folder_problem(folder_path, root)
    if refused:
        say(refused)
        return 2
    if C.IS_MAC and any(inside(folder_path, Path.home() / d) for d in ("Desktop", "Documents", "Downloads")):
        say("Note: macOS protects Desktop, Documents and Downloads. The background job may be blocked there.\n"
            "      A folder like ~/HermesLogbook avoids that.")
    s["archive_root"] = str(folder_path)
    s["device_uid"] = s.get("device_uid") or uuid.uuid4().hex
    s["interval_minutes"] = max(5, min(1440, a.interval or s.get("interval_minutes") or 30))
    for flag, key, value in ((a.include_system_prompt, "include_system_prompt", True),
                             (a.no_screenshots, "include_screenshots", False), (a.no_ocr, "ocr", False),
                             (a.keep_deleted, "keep_deleted_chats", True), (a.no_kanban, "kanban", False),
                             (a.kanban, "kanban", True)):
        if flag:
            s[key] = value
    asked = s["device_name"]
    out = C.device_folder(folder_path, asked)
    s["device_name"] = out.name  # as the runs do: a name that differs only in case is that folder
    try:
        # The run's own rule: a missing or damaged marker counts as this device's only when this device's state
        # proves it.
        verdict = archive.folder_claim(out, s, stored)
        readable = verdict not in ("link", "file")
        gone = readable and folder_gone(stored, out)
        kept = kept_deleted(stored, out) if readable and not gone else 0
    except OSError as e:
        say(f"Setup changed nothing: could not read the folder {out} ({e.strerror or type(e).__name__}). Check that "
            "this user may read it, then run setup again.")
        return 2
    take_over = verdict in ("other", "damaged", "unmarked")
    if verdict in ("link", "file", "foreign") or (verdict in ("damaged", "unmarked") and not a.take_over):
        say(archive.claim_message(verdict, out, s))
        return 2
    if verdict == "other" and not a.take_over and id_lost:
        say(f"This device's ID was lost with its damaged settings file, so the folder {out} now looks like "
            f"another device's. If this device used the name {s['device_name']!r} there before and no other "
            "device runs the logbook for it, run setup again with --take-over. Otherwise pick another name.")
        return 2
    if verdict == "other" and not a.take_over:
        say(f"Another device already uses the name {s['device_name']!r} in this archive folder. Pick another name. "
            "If this device replaces that device and the old one no longer runs the logbook for this name, "
            "run setup again with --take-over.")
        return 2
    if verdict == "other" and (archive.read_marker(out) or {}).get("tool") != "hermes-logbook":
        say(archive.foreign_folder_message(out))
        return 2
    if gone:
        # Kept pages there cannot be counted, and setup would make an empty folder in place of the share.
        say(f"Setup changed nothing: the folder {out} is missing or holds none of this device's pages, but this "
            "device archived into it before (is the drive or network share connected?). Run setup again once it "
            f"is back. If you emptied or deleted that folder on purpose, rename {app / 'state.json'} to "
            "state.json.old and run setup again.")
        return 2
    if kept and not a.keep_deleted and not isinstance(raw_setting(path, "keep_deleted_chats"), bool):
        # keep_deleted_chats would fall back to false, and the first run would delete these pages.
        say(f"Setup changed nothing: the settings file {path} does not say whether to keep the pages of chats and "
            f"cards deleted in Hermes, and this device's last run kept {kept} such page(s). The next run would "
            "delete them. To keep them, run setup again with --keep-deleted. To let them go, add "
            '"keep_deleted_chats": false to that file (write {"keep_deleted_chats": false} if it holds nothing '
            "readable) and run setup again.")
        return 2
    try:
        s["hermes_command"] = C.find_hermes(root, s.get("hermes_command"))
    except FileNotFoundError as e:
        say(str(e))
        return 2
    s["python"] = python_for_schedule()
    if not a.no_schedule:
        conflict = schedule_conflict(root)
        if conflict:
            say(conflict)
            return 2

    try:
        folder_path.mkdir(parents=True, exist_ok=True)  # only now: a refused setup writes nothing
    except FileNotFoundError:  # on Windows also a drive letter that is not there
        say(folder_not_found_message(folder_path))
        return 2
    except OSError as e:
        say(f"Could not create the archive folder {folder_path} ({e.strerror or type(e).__name__}). Choose a "
            "folder this user may write to with --archive-folder.")
        return 2
    refused = writable_problem(folder_path)
    if refused:
        say(refused)
        return 2
    if problem:
        say(f"The settings file {path} is damaged ({problem}); setup writes it again.")
    app.mkdir(parents=True, exist_ok=True)
    if take_over:
        # The old device's next run sees the new uid in the marker and stops before writing anything.
        archive.write_marker(out, s)
        say(f"Took over the name {s['device_name']!r} in this archive folder from the device that used it before.")
    if out.name != asked:
        say(f"The folder {out} is already there, and this computer treats {asked!r} as the same name, so this "
            f"device keeps the name {out.name!r}. To change only upper and lower case, rename that folder first.")
    C.save_settings(app / "settings.json", s)
    say(f"Settings saved: {app / 'settings.json'}")
    say(f"This device:    {s['device_name']}")
    say(f"Archive folder: {folder_path}")
    say(f"Your pages:     {out / 'INDEX.html'}")
    old = C.device_folder(Path(old_root), old_name) if old_name and old_root else None
    if old and not same_path(old, out) and (archive.read_marker(old) or {}).get("device_uid") == s["device_uid"]:
        say(old_folder_message(old, Path(old_root)))
    engine = logbook_ocr.available()
    say(f"Screenshot text: {engine or 'no OCR engine found (screenshots are still shown)'}"
        if s["include_screenshots"] and s["ocr"] else "Screenshot text: off")
    say("Kanban cards:   on" if s["kanban"] else "Kanban cards:   off (card pages are removed on the next run)")
    if problem:  # values setup could not read went back to their defaults: show what it wrote
        say(f"Options:        {options_text(s)}")
        say(f"Profiles:       {s['profiles'] if s['profiles'] == 'all' else ', '.join(s['profiles'])}; "
            f"sources left out: {', '.join(s['exclude_sources']) or 'none'}")
    if a.no_schedule:
        say(f"No schedule added. Refresh by hand with: python \"{HERE / 'archive.py'}\"")
    else:
        install_schedule(root, app, s["interval_minutes"])
    say("The first run can take a few minutes if you have many chats.")
    return 0


def board_counts(state: dict) -> str:
    """'default 12 cards, ops 4 cards (1 deleted in Hermes)' from the last run's state."""
    state = state if isinstance(state, dict) else {}
    cards = state.get("cards") if isinstance(state.get("cards"), dict) else {}
    boards = state.get("boards") if isinstance(state.get("boards"), dict) else {}
    counts = {slug: [0, 0] for slug in boards}
    for key, entry in cards.items():
        n = counts.setdefault(str(key).split("/", 1)[0], [0, 0])
        n[1 if isinstance(entry, dict) and entry.get("deleted") else 0] += 1
    if not counts:
        return "none archived yet"
    parts = []
    for slug in sorted(counts, key=lambda x: (x != "default", x)):
        live, gone = counts[slug]
        parts.append(f"{slug} {live} card{'' if live == 1 else 's'}" + (f" ({gone} deleted in Hermes)" if gone else ""))
    return ", ".join(parts)


def do_status(root: Path, app: Path) -> int:
    s, problem, _ = C.read_settings(app / "settings.json")
    if s is None:
        say("Not set up on this device yet.")
        return 1
    if problem:  # the schedule may still run, so its state and the log matter here too
        say(C.settings_damaged_message(app / "settings.json", problem))
        say(f"Schedule:       {schedule_line(root)}")
        show_log(app)
        return 1
    say(f"Device name:    {s['device_name']}")
    say(f"Archive folder: {s['archive_root']}")
    say(f"Your pages:     {Path(s['archive_root']) / s['device_name'] / 'INDEX.html'}")
    say(f"Schedule:       {schedule_line(root)}")
    say(f"Options:        {options_text(s)}")
    if s["kanban"]:
        say(f"Kanban boards:  {board_counts(read_state(app))}")
        say(f"Card redaction: {K.redaction_status(root)}")
    show_log(app)
    return 0


def show_log(app: Path) -> None:
    log = app / "archive.log"
    if log.is_file():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
        say("Last log lines:")
        for x in lines:
            say(f"  {x}")


def do_remove(root: Path, app: Path) -> int:
    remove_schedule(root)
    s = C.read_settings(app / "settings.json")[0] or {}
    for f in ("settings.json", "state.json", "ocr-cache.json", "archive.lock"):
        p = app / f
        if p.is_file():
            p.unlink()
    say(f"Removed the settings for this device from {app} (the log file is kept).")
    if s.get("archive_root"):
        say(f"Your archived pages were NOT deleted: {Path(s['archive_root']) / s.get('device_name', '')}")
        say("Delete that folder yourself if you no longer want them.")
    return 0


def minutes(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        n = 0
    if not 5 <= n <= 1440:
        raise argparse.ArgumentTypeError(f"must be a whole number of minutes from 5 to 1440, not {text!r}")
    return n


def not_blank(flag: str):
    """An argparse type that refuses a value that is empty or only spaces, which would keep the saved one."""
    def check(text: str) -> str:
        if not text.strip():
            raise argparse.ArgumentTypeError(f"must not be empty or only spaces; leave {flag} out to keep the one "
                                             "saved before")
        return text
    return check


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Set up hermes-logbook on this device.")
    kanban = ap.add_mutually_exclusive_group()
    options = [
        ap.add_argument("--device-name", type=not_blank("--device-name"),
                        help="short name for this device, e.g. Laptop, Desktop or Work laptop"),
        ap.add_argument("--archive-folder", type=not_blank("--archive-folder"),
                        help="folder shared between your devices"),
        ap.add_argument("--interval", type=minutes, help="minutes between runs, 5 to 1440 (default 30)"),
        ap.add_argument("--no-schedule", action="store_true", help="do not add a schedule (refresh by hand)"),
        ap.add_argument("--include-system-prompt", action="store_true",
                        help="also show the system prompt at the top of each page (off by default)"),
        ap.add_argument("--no-screenshots", action="store_true", help="do not copy attached screenshots"),
        ap.add_argument("--no-ocr", action="store_true", help="do not read text from screenshots"),
        ap.add_argument("--keep-deleted", action="store_true",
                        help="keep pages of chats and cards you delete in Hermes"),
        kanban.add_argument("--no-kanban", action="store_true", help="do not archive Kanban boards (on by default)"),
        kanban.add_argument("--kanban", action="store_true", help="archive Kanban boards again after --no-kanban"),
        ap.add_argument("--take-over", action="store_true",
                        help="this device replaces the device that used this name before, for example after "
                             "reinstalling or on a new computer (if the old device may still be running the "
                             "logbook, wait for its current run to finish first)"),
    ]
    actions = ap.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="show the current setup")
    actions.add_argument("--remove", action="store_true",
                         help="remove the schedule (only if it runs for this Hermes home) and settings (keeps pages)")
    ap.add_argument("--hermes-home", help="Hermes home folder (default: auto-detect)")
    a = ap.parse_args(argv)
    if a.status or a.remove:
        given = [o.option_strings[0] for o in options if getattr(a, o.dest) not in (None, False)]
        if given:
            ap.error(f"{'--status' if a.status else '--remove'} cannot be combined with {', '.join(given)}")
    C.secure_umask()
    root = C.hermes_root(a.hermes_home)
    app = C.app_dir(root)
    if a.status:
        return do_status(root, app)
    if a.remove:
        return do_remove(root, app)
    refused = hermes_home_problem(a.hermes_home)
    if refused:
        say(refused)
        return 2
    return do_setup(a, root, app)


if __name__ == "__main__":
    sys.exit(main())
