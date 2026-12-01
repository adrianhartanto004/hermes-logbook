"""Shared helpers for hermes-logbook. Standard library only, Python 3.9+.

Safety rules this package follows (see SECURITY.md):
- No network connections, ever.
- Reads Hermes's chat databases read-only and calls `hermes sessions export --redact`.
- Reads Kanban board databases read-only (never copies them) and masks card text before writing it.
- Never opens credential or settings files of Hermes (.env, auth.json, config.yaml).
- Writes only inside the chosen archive folder and its own folder <Hermes home>/hermes-logbook/,
  apart from the background job setup creates and temporary files.
- Deletes only pages and screenshot copies it created itself, and never writes or deletes
  through a symbolic link or junction in its own device folder.
- Copies attached screenshots only when they are real image files stored inside
  Hermes's own attachment caches (so a path typed into a chat can never make it
  copy some other file), or decodes them from the chat's own inline image data
  (PNG, JPEG, GIF and WebP only; image links are never fetched).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

VERSION = "0.1.0"
APP_DIR_NAME = "hermes-logbook"
IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# Windows: start helper processes without a console window and at below-normal priority.
_WIN_FLAGS = 0x08000000 | 0x00004000

DEFAULT_SETTINGS = {
    "settings_version": 1,
    "device_name": "",
    "device_uid": "",
    "archive_root": "",
    "interval_minutes": 30,
    "include_system_prompt": False,
    "include_screenshots": True,
    "ocr": True,
    "ocr_languages": "eng",
    "keep_deleted_chats": False,
    "kanban": True,
    "profiles": "all",
    "exclude_sources": [],
    "hermes_command": None,
    "python": None,
}

_DEVICE_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 _.-]{0,38}[A-Za-z0-9])?")
_LOGBOOK_NAMES = {"contents", "data", "media"}
# Windows opens these devices also with an extension ("NUL.txt") or spaces before it ("COM1 .x"). Its superscript
# forms (COM¹, LPT³) cannot pass _DEVICE_RE, which allows ASCII only.
WINDOWS_DEVICES = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(10)}
# A device folder's own file, naming the device that writes into the folder.
MARKER = ".hermes-logbook.json"

# A chat page's file name, as archive.page_names makes it; also the only chat page name search.py takes
# from another device's data files.
PAGE_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|undated)-[a-z0-9][a-z0-9-]*\.html\Z")

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_IMAGE_BYTES = 25 * 1024 * 1024
# Folders (inside each Hermes profile home) where Hermes itself stores attached images.
MEDIA_CACHE_DIRS = ("cache", "image_cache", "images")


class SettingsMissing(Exception):
    pass


class SettingsDamaged(Exception):
    pass


# Settings a run cannot do without; any other missing setting takes its default.
REQUIRED_SETTINGS = ("device_name", "device_uid", "archive_root")
BOOL_SETTINGS = ("include_system_prompt", "include_screenshots", "ocr", "keep_deleted_chats", "kanban")


def hermes_root(override: str | None = None) -> Path:
    """Hermes home of the default profile. A profile home (<root>/profiles/<name>) maps to its root.

    The path is made absolute first, so "." inside a profile home maps to its root too, and a
    schedule that runs in another folder finds the same home.
    """
    raw = override or os.environ.get("HERMES_HOME")
    if raw:
        p = Path(os.path.abspath(Path(raw).expanduser()))
        return p.parent.parent if p.parent.name == "profiles" else p
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "hermes"
    return Path.home() / ".hermes"


def profile_homes(root: Path) -> list:
    """[(profile_name, home_dir)] for every profile that has a chat database."""
    found = []
    if (root / "state.db").is_file():
        found.append(("default", root))
    pdir = root / "profiles"
    if pdir.is_dir():
        for p in sorted(pdir.iterdir(), key=lambda x: x.name.lower()):
            if p.is_dir() and (p / "state.db").is_file():
                found.append((p.name, p))
    return found


def app_dir(root: Path) -> Path:
    return root / APP_DIR_NAME


def settings_file(root: Path) -> Path:
    return app_dir(root) / "settings.json"


def within(path: Path, parent: Path) -> bool:
    """True when *path* is *parent* or inside it (case-insensitive on Windows)."""
    try:
        a = os.path.normcase(os.path.realpath(str(path)))
        b = os.path.normcase(os.path.realpath(str(parent)))
        return os.path.commonpath([a, b]) == b
    except (ValueError, OSError):
        return False


def device_folder(archive_root: Path, name: str) -> Path:
    """archive_root / name, spelled as the folder on disk when that one differs from name only in case.

    On Windows and macOS the name LAPTOP opens the folder Laptop. Other devices list the folder by its
    name on disk, so the device's pages, data and lists use that name too.
    """
    out = archive_root / name
    try:
        names = os.listdir(archive_root)
        if name in names or not os.path.lexists(str(out)):
            return out
        for n in names:
            if (n.lower() == name.lower() and _DEVICE_RE.fullmatch(n)
                    and os.path.samestat(os.lstat(archive_root / n), os.lstat(out))):
                return archive_root / n
    except OSError:
        pass
    return out


def device_folders(archive_root: Path) -> list:
    """The device folders in a logbook folder, sorted by name: every folder with a contents folder or a marker.

    A folder whose chat list has not arrived yet (a sync that has not finished) is listed too, so it
    shows as not available instead of being left out.
    """
    try:
        folders = list(archive_root.iterdir())
    except OSError:
        return []
    found = []
    for p in folders:
        try:
            if p.is_dir() and ((p / "contents").is_dir() or os.path.lexists(str(p / MARKER))):
                found.append(p)
        except OSError:  # one folder this user may not read
            pass
    return sorted(found, key=lambda p: (p.name.lower(), p.name))


def _texts(value) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def setting_problem(key: str, value) -> str:
    """Why value cannot be used for this setting, or "" when it can.

    Types are strict: the string "false" is not false, and "cli" is not a list of sources.
    """
    if key in BOOL_SETTINGS:
        ok, want = isinstance(value, bool), "true or false"
    elif key == "interval_minutes":
        ok, want = isinstance(value, int) and not isinstance(value, bool), "a whole number"
    elif key == "device_name":
        try:
            ok = isinstance(value, str) and bool(validate_device_name(value))
        except ValueError:
            ok = False
        want = "a valid device name"
    elif key in ("device_uid", "archive_root"):
        ok, want = isinstance(value, str) and bool(value.strip()), "text that is not empty"
    elif key == "ocr_languages":
        ok, want = isinstance(value, str), "text"
    elif key == "profiles":
        ok, want = value == "all" or _texts(value) and bool(value), '"all" or a list of one or more profile names'
    elif key == "exclude_sources":
        ok, want = _texts(value), "a list of names"
    elif key == "hermes_command":
        ok = value is None or (isinstance(value, str) or _texts(value)) and bool(value)
        want = "null, a command or a list of words"
    elif key == "python":
        ok, want = value is None or isinstance(value, str), "null or text"
    else:
        return ""
    return "" if ok else f'"{key}" must be {want}'


def read_settings(path: Path) -> tuple:
    """(settings, problem, wrong) from a settings file: setup repairs what runs refuse.

    settings is None when there is no file. Otherwise it holds every usable value and the default for
    each missing or unusable one, problem says what is wrong ("" when nothing is), and wrong maps each
    setting that is there but unusable to why.
    """
    try:
        data = read_json_dict(path)
    except ValueError as e:
        return dict(DEFAULT_SETTINGS), str(e), {}
    if data is None:
        return None, "", {}
    s, problems, wrong = dict(DEFAULT_SETTINGS), [], {}
    for key in DEFAULT_SETTINGS:
        if key not in data:
            if key in REQUIRED_SETTINGS:
                problems.append(f'no "{key}"')
            continue
        why = setting_problem(key, data[key])
        if why:
            problems.append(why)
            wrong[key] = why
        else:
            s[key] = data[key]
    s["device_name"] = s["device_name"].strip()
    return s, "; ".join(problems), wrong


def settings_damaged_message(path: Path, problem: str) -> str:
    return f"The settings file {path} is damaged ({problem}). Run scripts/setup_device.py again to repair it."


def load_settings(root: Path, path: str | None = None) -> dict:
    """This device's settings, every value of its expected type (SettingsMissing or SettingsDamaged if not)."""
    p = Path(path) if path else settings_file(root)
    s, problem, _ = read_settings(p)
    if s is None:
        raise SettingsMissing(f"This device is not set up yet (no {p}). Run scripts/setup_device.py first.")
    if problem:
        raise SettingsDamaged(settings_damaged_message(p, problem))
    return s


def save_settings(path: Path, settings: dict) -> None:
    clean = {k: settings.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
    atomic_write_text(path, json.dumps(clean, indent=2, ensure_ascii=False) + "\n")


def validate_device_name(name: str) -> str:
    name = (name or "").strip()
    if (not _DEVICE_RE.fullmatch(name) or name.lower() in _LOGBOOK_NAMES
            or name.split(".", 1)[0].rstrip(" ").lower() in WINDOWS_DEVICES):
        raise ValueError(
            "Device name must be 1-40 characters: letters, numbers, spaces, '-', '_' or '.', "
            "starting and ending with a letter or number (for example: Laptop, Desktop, Work laptop).")
    return name


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write via a temporary file + rename, so readers (browser, sync tools) never see half a file.

    The folder must exist: a folder that went away (an unplugged drive) is never made again here.
    The bytes reach the disk before the rename, so a power cut leaves the old file or the new one.
    """
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_folder(path.parent)


def _fsync_folder(folder: Path) -> None:
    """Make a rename in folder durable. Windows cannot open a folder for this, and some file systems refuse."""
    if IS_WINDOWS:
        return
    try:
        fd = os.open(str(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_if_changed(path: Path, text: str) -> bool:
    """Atomic write that skips files whose bytes would not change, so sync tools see no churn."""
    data = text.encode("utf-8")
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    atomic_write_bytes(path, data)
    return True


def replace_with_retry(src, dst, attempts: int = 10) -> None:
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:  # Windows: file briefly open in a browser/sync tool
            if i == attempts - 1:
                raise
            time.sleep(0.3)


# IO_REPARSE_TAG_SYMLINK and IO_REPARSE_TAG_MOUNT_POINT (a junction); the stat module has them on Windows only.
_LINK_REPARSE_TAGS = (0xA000000C, 0xA0000003)


def is_link(path) -> bool:
    """True for a symbolic link or a Windows junction (os.path.islink is False for a junction).

    Other Windows reparse points, such as OneDrive's online-only files and folders, are not links.
    """
    try:
        st = os.lstat(str(path))
    except (OSError, ValueError):
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


# Deeper JSON is treated as unreadable. How deep json.loads gets depends on the machine's stack size,
# and json.dumps(indent=...) output grows with the square of the depth.
JSON_DEPTH_LIMIT = 100


def json_depth(obj, limit: int = JSON_DEPTH_LIMIT) -> int:
    """How many lists and objects deep obj nests (0 for a plain value), or limit + 1 as soon as it is deeper.

    Walks with its own stack, so data that json.loads read on a large stack cannot overflow it.
    """
    deepest, stack = 0, [(obj, 1)]
    while stack:
        o, d = stack.pop()
        if isinstance(o, dict):
            o = o.values()
        elif not isinstance(o, list):
            continue
        if d > limit:
            return d
        deepest = max(deepest, d)
        stack.extend((x, d + 1) for x in o if isinstance(x, (list, dict)))
    return deepest


def loads_json(text):
    """json.loads, but data nested deeper than JSON_DEPTH_LIMIT raises ValueError as text that is not JSON does."""
    try:
        data = json.loads(text)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None
    if json_depth(data) > JSON_DEPTH_LIMIT:
        raise ValueError("JSON nested too deeply")
    return data


def read_json(path: Path, default):
    try:
        return loads_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def read_json_dict(path: Path):
    """The JSON object in path, or None when there is no file.

    ValueError, with the reason as its message, when the file cannot be read, is not JSON, or holds
    another JSON value (a list, a string, null).
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ValueError(f"could not be read: {e.strerror or type(e).__name__}") from None
    try:
        data = loads_json(raw.decode("utf-8-sig"))  # a BOM, as some editors save, is fine
    except ValueError:
        raise ValueError("not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


class DatabaseUnreadable(sqlite3.OperationalError):
    pass


class ReadOnlyConnection(sqlite3.Connection):
    immutable = False  # True when opened with immutable=1, which skips locking and the -wal file


# A database with none of these next to it holds all its committed rows in the main file.
DB_SIDE_FILES = ("-wal", "-shm", "-journal")


def db_uri(path: Path, query: str) -> str:
    # SQLite wants file:///C:/x for drive paths and file:////server/share/x for UNC paths.
    p = os.path.abspath(str(path)).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file://" + urllib.parse.quote(p, safe="/:") + "?" + query


def db_side_files(db: Path) -> list:
    return [db.name + s for s in DB_SIDE_FILES if os.path.lexists(str(db) + s)]


def _connect_ro(db: Path, immutable: bool, timeout: float, kwargs: dict) -> ReadOnlyConnection:
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    con = sqlite3.connect(db_uri(db, query), uri=True, timeout=timeout, factory=ReadOnlyConnection, **kwargs)
    try:
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()  # SQLite opens the -wal and -shm only here
    except BaseException:
        con.close()
        raise
    con.immutable = immutable
    return con


def open_db_readonly(db: Path, timeout: float = 30, **kwargs) -> ReadOnlyConnection:
    """Open a Hermes SQLite database for reading without ever writing to it.

    No file is created next to it, except the -shm file SQLite itself may make when Hermes left a
    -wal file behind: mode=ro then reads through that -wal file, and needs a -shm file for it.

    A closed WAL database is opened with immutable=1 at once: mode=ro fails there on macOS and
    Linux (it cannot create the -shm file) and leaves an empty -wal and a -shm behind on Windows.
    While another program has it open, mode=ro is used. When that fails and side files are still
    present, the database is not read at all: immutable=1 would skip rows saved only in the -wal.
    """
    db = Path(db)
    if not db_side_files(db):
        return _connect_ro(db, True, timeout, kwargs)
    try:
        return _connect_ro(db, False, timeout, kwargs)
    except sqlite3.OperationalError as e:
        left = db_side_files(db)
        if not left:  # the other program closed the database in the meantime
            return _connect_ro(db, True, timeout, kwargs)
        raise DatabaseUnreadable(f"{db} could not be opened read-only ({e}); not read without "
                                 f"{' and '.join(left)}, which may hold saved changes") from e


def secure_umask() -> None:
    """POSIX: files we create are readable by this user only."""
    if not IS_WINDOWS:
        os.umask(0o077)


def lower_priority() -> None:
    """POSIX: be nice to games and foreground apps (child processes inherit this)."""
    if not IS_WINDOWS:
        try:
            os.nice(10)
        except OSError:
            pass


@contextmanager
def run_lock(path: Path):
    """Non-blocking exclusive lock. Yields True when acquired, False when another run holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    acquired = False
    try:
        try:
            if IS_WINDOWS:
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if IS_WINDOWS:
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


class Log:
    """Tiny append-only log in <Hermes home>/hermes-logbook/archive.log. Never logs chat content."""

    def __init__(self, folder: Path, quiet: bool = False):
        self.path = Path(folder) / "archive.log"
        self.quiet = quiet

    def __call__(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > 512 * 1024:
                replace_with_retry(self.path, self.path.with_suffix(".log.1"))
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        if not self.quiet:
            try:
                try:
                    print(line)
                except UnicodeEncodeError:  # a console or pipe in a code page such as cp1252
                    enc = getattr(sys.stdout, "encoding", None) or "ascii"
                    print(line.encode(enc, "replace").decode(enc))
            except (OSError, ValueError):  # stdout closed, or a pipe whose reader went away
                pass


def run_hidden(cmd: list, timeout: int = 300, **kwargs) -> subprocess.CompletedProcess:
    """Run a helper program quietly (no console window on Windows, below-normal priority).

    Output is UTF-8 text unless the caller passes text=False to get bytes. On a timeout (or any
    other exception) the program and the programs it started are killed before the exception goes
    on: a launcher such as hermes.exe starts a child that holds the output pipes open, and
    subprocess.run would wait for that child. On Windows, a program still running after its
    launcher already exited cannot be found that way and may stay alive.
    """
    if IS_WINDOWS:
        kwargs.setdefault("creationflags", _WIN_FLAGS)
    else:
        kwargs.setdefault("start_new_session", True)  # its own process group, for _kill_tree
    if kwargs.setdefault("text", True):
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
    data = kwargs.pop("input", None)
    if data is not None:
        kwargs["stdin"] = subprocess.PIPE
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except BaseException:
        _kill_tree(proc)
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def windows_tool(*parts: str) -> str:
    """Full path of a program in Windows's System32 folder (a bare name is looked for in the current folder first)."""
    windows = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    return str(Path(windows, "System32", *parts))


def _kill_tree(proc: subprocess.Popen) -> None:
    if IS_WINDOWS:
        try:
            subprocess.run([windows_tool("taskkill.exe"), "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_WIN_FLAGS, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
        # Closes the pipes once the killed processes let go of them; bounded, in case one outlived the kill.
        proc.communicate(timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def find_hermes(root: Path, configured=None) -> list:
    """Command (as a list) that runs the Hermes CLI.

    The configured command while its program exists; otherwise (for example after Hermes moved) it
    is looked for again as on first setup.
    """
    if configured:
        cmd = [str(x) for x in configured] if isinstance(configured, list) else [str(configured)]
        if shutil.which(cmd[0]):
            return cmd
    exe = shutil.which("hermes")
    if exe:
        return [exe]
    name = "hermes.exe" if IS_WINDOWS else "hermes"
    scripts = "Scripts" if IS_WINDOWS else "bin"
    candidates = [
        root / "bin" / name,
        root / "hermes-agent" / ".hermes" / "bin" / name,
        root / "hermes-agent" / "venv" / scripts / name,
        root / "hermes-agent" / ".venv" / scripts / name,
        Path.home() / ".local" / "bin" / "hermes",
        Path("/opt/homebrew/bin/hermes"),
        Path("/usr/local/bin/hermes"),
    ]
    for c in candidates:
        if c.is_file():
            return [str(c)]
    raise FileNotFoundError("Could not find the Hermes command. Set \"hermes_command\" in the settings file.")


# Defense in depth: Hermes's own --redact already cleans chat messages. These patterns run
# again over everything the archive writes (titles, system prompt if enabled, screenshot text).
SECRET_PATTERNS = [
    re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-|or-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}"),
    re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    # SendGrid: Hermes shortens only the part before the second dot and leaves the secret part after it.
    re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_-]{3,}(?:\.\.\.[A-Za-z0-9_-]{4})?\.[A-Za-z0-9_-]{16,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
]
BEARER = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/-]{20,}=*")
# No word boundary: names such as db_password or dbPassword count too. Hermes skips lowercase names
# when the same text contains a web link.
_KEY_VALUE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|client[_-]?secret|secret|password|passwd)"
    r"(['\"]?\s*[:=]\s*)(['\"]?)([^\s'\"]{8,})")
# Hermes shortens long secrets instead of hiding them: --redact keeps the first 6 and last 4
# characters (sk-pro...a1b2), its status and error lines the first 4 or 8 and the last 4.
_SHORT_AFTER_NAME = re.compile(
    r"(?i)((?:key|token|secret|pass|pw|credential|auth|bearer)[A-Za-z0-9_-]{0,40}\\*['\"]?\s*[:=]\s*\\*['\"]?"
    r"|\b(?:bearer|basic|token)\s+|://)"
    r"[^\s'\"`<>\\]{4,8}\.\.\.[^\s'\"`<>\\]{4}(?=[\s'\"`<>\\,;)\]}&@.!?]|$)")
_SHORT = re.compile(r"(?:(?<![A-Za-z0-9_+=\\-])|(?<=\\[nrt]))"  # also right after an escaped \n, \r or \t
                    r"([A-Za-z0-9_+/=.-]{4,8})\.\.\.([A-Za-z0-9_+/=-]{4})(?![A-Za-z0-9_+/=-])")
# Key prefixes whose shortened form could pass for ordinary text.
_SECRET_HEAD = re.compile(r"sk[-_]|github|AKIA|ASIA|SG\.|gl[a-z]+-|glagen|glsoat|glffct|retain")
_WORD = re.compile(r"[a-z]+|[A-Z]+|[A-Z][a-z]+|[0-9]+")
REDACTED = "[REDACTED]"


def _shortened(m) -> str:
    head, tail = m.group(1), m.group(2)
    if not _SECRET_HEAD.match(head) and (
            "." in head or "/" in head or not re.search(r"[A-Za-z0-9]", head + tail)
            or (_WORD.fullmatch(head) and _WORD.fullmatch(tail))):
        return m.group(0)  # ordinary text such as "origin...HEAD", "v1.2.3...v1.3" or "2020...2024"
    return REDACTED


def mask_secrets(text: str) -> str:
    if not text or not isinstance(text, str):
        return text
    for pat in SECRET_PATTERNS:
        text = pat.sub(REDACTED, text)
    if "..." in text:
        text = _SHORT_AFTER_NAME.sub(lambda m: m.group(1) + REDACTED, text)
        text = _SHORT.sub(_shortened, text)
    text = BEARER.sub(lambda m: m.group(1) + REDACTED, text)
    return _KEY_VALUE.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + REDACTED, text)


def mask_tree(obj):
    if isinstance(obj, str):
        return mask_secrets(obj)
    if isinstance(obj, list):
        return [mask_tree(x) for x in obj]
    if isinstance(obj, dict):
        return {k: mask_tree(v) for k, v in obj.items()}
    return obj


_PNG = bytes([0x89, 0x50, 0x4E, 0x47])
_JPG = bytes([0xFF, 0xD8, 0xFF])


def looks_like_image(head: bytes) -> bool:
    return (head.startswith(_PNG) or head.startswith(_JPG) or head[:4] == b"GIF8"
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP") or head[:2] == b"BM")


def media_roots(root: Path) -> list:
    roots = []
    for _, home in profile_homes(root) or [("default", root)]:
        roots += [home / d for d in MEDIA_CACHE_DIRS]
    return roots


def safe_media_source(raw: str, roots: list):
    """Real path of an attached screenshot, or None when it is not safe to copy."""
    try:
        p = Path((raw or "").strip())
        if not p.is_absolute():
            return None
        real = Path(os.path.realpath(str(p)))
        if real.suffix.lower() not in IMAGE_EXTENSIONS or not real.is_file():
            return None
        if not any(within(real, r) for r in roots):
            return None
        if real.stat().st_size > MAX_IMAGE_BYTES:
            return None
        with open(real, "rb") as f:
            if not looks_like_image(f.read(16)):
                return None
        return real
    except (OSError, ValueError):
        return None


def media_name(path: Path) -> str:
    """Stable name from the image's content (no original file names leak into the archive)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    ext = path.suffix.lower()
    return f"img-{h.hexdigest()[:20]}{'.jpg' if ext == '.jpeg' else ext}"


_DATA_URL = re.compile(r"data:image/(?:png|jpeg|gif|webp);base64,([A-Za-z0-9+/]*={0,2})", re.I)


def _data_ext(head: bytes) -> str:
    if head.startswith(_PNG):
        return ".png"
    if head.startswith(_JPG):
        return ".jpg"
    if head[:4] == b"GIF8":
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return ""


def image_from_data_url(url) -> tuple:
    """(image bytes, media file name) from an inline data:image/... URL, or None when it is not safe to keep.

    Only PNG, JPEG, GIF and WebP; the size is checked before decoding and again after.
    """
    m = _DATA_URL.fullmatch(url.strip()) if isinstance(url, str) else None
    if not m or (m.end(1) - m.start(1)) // 4 * 3 > MAX_IMAGE_BYTES:
        return None
    try:
        data = base64.b64decode(m.group(1), validate=True)
    except (binascii.Error, ValueError):
        return None
    ext = _data_ext(data[:16])
    if not data or len(data) > MAX_IMAGE_BYTES or not ext:
        return None
    return data, f"img-{hashlib.sha256(data).hexdigest()[:20]}{ext}"


_VP8_START = bytes([0x9D, 0x01, 0x2A])
_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _le(b: bytes) -> int:
    return int.from_bytes(b, "little")


def _header_size(h: bytes):
    if h.startswith(_PNG) and h[12:16] == b"IHDR":
        return int.from_bytes(h[16:20], "big"), int.from_bytes(h[20:24], "big")
    if h[:4] == b"GIF8":
        return _le(h[6:8]), _le(h[8:10])
    if h[:2] == b"BM":
        if _le(h[14:18]) == 12:
            return _le(h[18:20]), _le(h[20:22])
        return abs(int.from_bytes(h[18:22], "little", signed=True)), abs(int.from_bytes(h[22:26], "little", signed=True))
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        kind = h[12:16]
        if kind == b"VP8X":
            return 1 + _le(h[24:27]), 1 + _le(h[27:30])
        if kind == b"VP8L" and h[20:21] == bytes([0x2F]):
            bits = _le(h[21:25])
            return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        if kind == b"VP8 " and h[23:26] == _VP8_START:
            return _le(h[26:28]) & 0x3FFF, _le(h[28:30]) & 0x3FFF
    return None


def _jpeg_size(f):
    f.seek(2)
    for _ in range(10000):
        b = f.read(1)
        while b and b[0] != 0xFF:
            b = f.read(1)
        while b and b[0] == 0xFF:
            b = f.read(1)
        if not b or b[0] in (0xD9, 0xDA):  # end of image, or image data before any size
            return None
        if b[0] == 0x01 or 0xD0 <= b[0] <= 0xD8:  # markers without a length
            continue
        seg = f.read(2)
        if len(seg) < 2 or int.from_bytes(seg, "big") < 2:
            return None
        if b[0] in _JPEG_SOF:
            d = f.read(5)
            return (int.from_bytes(d[3:5], "big"), int.from_bytes(d[1:3], "big")) if len(d) == 5 else None
        f.seek(int.from_bytes(seg, "big") - 2, 1)
    return None


def image_size(path):
    """(width, height) read from the image file's header, or None when it cannot be read.

    Pages use it to reserve each screenshot's space, so the page does not jump while images load.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            size = _jpeg_size(f) if head.startswith(_JPG) else _header_size(head)
    except (OSError, ValueError):
        return None
    if size and 0 < size[0] <= 100000 and 0 < size[1] <= 100000:
        return size
    return None
