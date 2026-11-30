#!/usr/bin/env python3
"""Make read-only HTML copies of this device's Hermes chats and Kanban cards.

Run by the schedule that scripts/setup_device.py creates (every 30 minutes by
default), or by hand to refresh now:

    python archive.py            # update what changed
    python archive.py --full     # rebuild every page

Output (only this device's own folder is ever written):

    <archive folder>/<device>/INDEX.html                 start here (shows all devices)
    <archive folder>/<device>/contents/<date>-<title>-<code>.html
    <archive folder>/<device>/contents/cards/<board>/<card id>-<title>.html
    <archive folder>/<device>/contents/media/            copied screenshots
    <archive folder>/<device>/contents/data/             list, board and search data for INDEX.html

Chats are exported with Hermes's own command, `hermes sessions export --redact`,
one chat at a time. The chat databases are only opened read-only, to see which
chats changed. Kanban boards are read read-only too (scripts/logbook_kanban.py).
Nothing is sent anywhere.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import traceback
import unicodedata
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # keep the skill folder free of __pycache__
sys.path.insert(0, str(HERE))
import logbook_common as C  # noqa: E402
import logbook_kanban as K  # noqa: E402
import logbook_links as LN  # noqa: E402
import logbook_ocr  # noqa: E402
import logbook_render as R  # noqa: E402

RENDER_VERSION = "12"  # bump to rebuild every page after a renderer change
MARKER = C.MARKER
# Next to the copies: which copy each chat's attachments use, so the links survive a lost state.json.
MEDIA_INDEX = ".hermes-logbook-media.json"
LEGACY_STATE = ".archive-state.json"  # left by the pre-release version; adopted and removed
PAGE_RE = C.PAGE_RE
MEDIA_RE = re.compile(r"^img-[0-9a-f]{20}\.(?:png|jpg|gif|webp|bmp)$")
REF_KEY_RE = re.compile(r"^[0-9a-f]{24}$")
SESSION_COLS = ("id", "title", "source", "started_at", "last_activity_at", "ended_at", "message_count",
                "transcript_revision", "hidden", "archived", "parent_session_id")
META_KEYS = ("title", "last_activity_at", "ended_at", "started_at", "message_count", "source", "profile",
             "parent_session_id", "archived")
KANBAN_STATE_KEYS = ("cards", "boards", "cards_key", "kanban_missing", "hermes_redaction", "removed_rounds")
# Only these environment variables are passed to the Hermes export command (no keys or tokens).
ENV_KEEP = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
            "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA",
            "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "PUBLIC", "ALLUSERSPROFILE",
            "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
            "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")


class ArchiveError(Exception):
    pass


def slugify(title) -> str:
    t = unicodedata.normalize("NFKD", str(title or "")).encode("ascii", "ignore").decode()
    t = re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")
    if len(t) > 80:
        t = t[:80].rsplit("-", 1)[0] or t[:80]
    return t or "untitled"


def short_id(sid: str) -> str:
    core = sid[6:] if sid.startswith("local-") else sid
    if re.fullmatch(r"[0-9a-fA-F]{16,}", core):
        return core[:8].lower()
    tail = re.sub(r"[^A-Za-z0-9]", "", re.split(r"[_\-]", core)[-1])
    return (tail or re.sub(r"[^A-Za-z0-9]", "", core) or "x")[:12].lower()


def day(ts) -> str:
    """The date in UTC, so a page keeps its file name when the computer's time zone changes."""
    try:
        return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return "undated"


def page_names(sessions: list, taken: set) -> dict:
    """key -> '<YYYY-MM-DD>-<title-slug>-<code>.html' (longer code when two chats share one)."""
    codes = {s["key"]: short_id(s["id"]) for s in sessions}
    clash = {c for c, n in Counter(codes.values()).items() if n > 1}
    names = {}
    for s in sessions:
        code = codes[s["key"]]
        if code in clash:
            code = re.sub(r"[^a-z0-9]+", "-", f"{s['profile']}-{s['id']}".lower()).strip("-")
        name = f"{day(s['started_at'])}-{slugify(s['title'])}-{code}.html"
        if name in taken:  # never reuse the file name of a kept deleted chat
            name = name[:-5] + "-2.html"
        names[s["key"]] = name
    return names


def _whole(value):
    """A stored count or flag as an int, or None when it is not a number."""
    if value is None or isinstance(value, int):
        return value
    try:
        return int(float(K.text(value)))
    except (ValueError, OverflowError):
        return None


def clean_session(s: dict) -> dict:
    """A chat's row, or its stored meta, with every value of the type the run uses (changed in place).

    Another program or a damaged database can leave ISO dates, counts as text or BLOBs. Times are read
    as logbook_kanban reads them, BLOBs are decoded, and what cannot be converted becomes None.
    """
    for c in ("id", "title", "source", "parent_session_id", "profile"):
        v = s.get(c)
        if v is not None and not isinstance(v, str):
            s[c] = v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
    for c in ("started_at", "last_activity_at", "ended_at"):
        if c in s:
            s[c] = K.epoch(s[c])
    for c in ("message_count", "hidden", "archived"):
        if c in s:
            s[c] = _whole(s[c])
    return s


def list_sessions(profile: str, home: Path, exclude_sources: set) -> list:
    """Chats in one profile's database (opened read-only), with odd values made usable (clean_session)."""
    con = C.open_db_readonly(home / "state.db", timeout=30)
    try:
        con.row_factory = sqlite3.Row
        con.text_factory = lambda b: b.decode("utf-8", "replace")  # text that is not valid UTF-8
        cols = {r[1] for r in con.execute("pragma table_info(sessions)")}
        if not {"id", "message_count"} <= cols:
            raise ArchiveError("no sessions table with id and message_count columns")
        sel = ", ".join(c if c in cols else f"NULL AS {c}" for c in SESSION_COLS)
        rows = [dict(r) for r in con.execute(f"SELECT {sel} FROM sessions")]  # noqa: S608 - fixed column names
    finally:
        con.close()
    out = []
    for r in rows:
        stored_count = r["message_count"]
        clean_session(r)
        r["title"] = C.mask_secrets(r["title"])  # it reaches the file name, the lists and the search data
        n = r["message_count"]
        # NULL or a count below 1 is an empty chat; a count that is not a number is not.
        if not r["id"] or r["hidden"] or stored_count is None or (n is not None and n <= 0):
            continue
        if (r["source"] or "") in exclude_sources:
            continue
        r["profile"] = profile
        r["key"] = f"{profile}/{r['id']}"
        out.append(r)
    return out


def fingerprint(s: dict) -> str:
    return "|".join(str(s.get(k)) for k in ("message_count", "last_activity_at", "ended_at", "transcript_revision",
                                            "title", "archived", "parent_session_id", "started_at"))


def child_env(root: Path) -> dict:
    env = {}
    for k in ENV_KEEP:
        v = os.environ.get(k)
        if v:
            env[k] = v
    env.update({"HERMES_HOME": str(root), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "NO_COLOR": "1"})
    return env


def export_session(hermes: list, root: Path, profile: str, sid: str, fmt: str, dest: Path) -> tuple:
    """Run `hermes -p <profile> sessions export --redact`. Returns (ok, short reason)."""
    cmd = hermes + ["-p", profile, "sessions", "export", str(dest), "--format", fmt, "--session-id", sid,
                    "--redact", "--yes"]
    try:
        r = C.run_hidden(cmd, timeout=900, env=child_env(root))
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__
    if r.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
        return True, ""
    text = (r.stdout or "") + (r.stderr or "")
    if "max_export_messages" in text:
        return False, "chat is larger than Hermes's sessions.max_export_messages limit"
    lines = [x for x in text.strip().splitlines() if x.strip()]
    # Masked before it is cut, as page text is: Hermes's error output may quote a key.
    return False, (C.mask_secrets(" ".join(lines[-1].split()))[:160] if lines else f"exit code {r.returncode}")


def read_marker(out: Path):
    """The marker in a device folder: None when there is none, {} when it is damaged (unreadable, not a
    JSON object, or without a device_uid that is text), else its content."""
    p = out / MARKER
    if not os.path.lexists(str(p)):
        return None
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return info if isinstance(info, dict) and isinstance(info.get("device_uid"), str) and info["device_uid"] else {}


def state_proves(out: Path, settings: dict, stored) -> bool:
    """True when this device's state.json shows that out is its own folder.

    It must name this folder and this device's id, and every chat and card page it lists must be
    there, so another device with the same name (whose state lists other pages, or none) never passes.
    Entries waiting for a rebuild ("fp" None) are left out: a failing export may have no page.
    """
    uid = settings["device_uid"]
    if (not uid or not isinstance(stored, dict) or not same_folder(stored.get("archive"), str(out))
            or stored.get("device_uid") != uid):
        return False
    files = []
    for group, folder in (("chats", out / "contents"), ("cards", out / "contents" / "cards")):
        entries = stored.get(group)
        for v in entries.values() if isinstance(entries, dict) else ():
            if isinstance(v, dict) and isinstance(v.get("file"), str) and v.get("fp") is not None:
                files.append(folder / v["file"])
    return bool(files) and all(f.is_file() for f in files)


def folder_claim(out: Path, settings: dict, stored) -> str:
    """How this device stands with its folder <archive>/<device>; archive.py and setup_device.py share it.

    "ours"; "new" (no folder, an empty one, or one of the pre-release version: claim it); "repair"
    (marker missing or damaged, but this device's state proves the folder is its own); "other"
    (another device's marker); "damaged" (damaged marker, not proven); "unmarked" (no marker, not
    proven, but the folder holds this name's logbook pages); "foreign" (no marker, other files);
    "link" or "file" (not a real folder). Only "other", "damaged" and "unmarked" allow --take-over.
    """
    if C.is_link(out):
        return "link"
    if not os.path.lexists(str(out)):
        return "new"
    if not out.is_dir():
        return "file"
    info = read_marker(out)
    if info:
        return "ours" if info["device_uid"] == settings["device_uid"] else "other"
    if info is None and (not any(out.iterdir()) or (out / "contents" / LEGACY_STATE).is_file()):
        return "new"
    if state_proves(out, settings, stored):
        return "repair"
    if info is not None:
        return "damaged"
    return "unmarked" if looks_like_logbook(out, settings["device_name"]) else "foreign"


def claim_message(verdict: str, out: Path, settings: dict) -> str:
    """Why the run stops for a folder_claim() verdict other than "ours", "new" or "repair"."""
    name = settings["device_name"]
    if verdict == "other":
        return (f"The folder {out} belongs to another device that uses the name {name!r}. "
                "Give this device a different name with setup_device.py --device-name. "
                "If this device replaces that device and the old one no longer runs the logbook for this name, "
                "run setup_device.py --take-over instead.")
    if verdict in ("damaged", "unmarked"):
        return unclear_owner_message(out, name, missing=verdict == "unmarked")
    if verdict == "link":
        return link_message(out)
    if verdict == "file":
        return file_message(out)
    return foreign_folder_message(out)


def claim_device_folder(out: Path, settings: dict, stored, log, full: bool = False) -> None:
    """Make sure <archive>/<device> is ours, so two devices never write into the same folder."""
    verdict = folder_claim(out, settings, stored)
    if verdict == "new" and not full and archived_here(out, stored) and missing_or_empty(out):
        # An unmounted share leaves an empty mount point (the logbook folder or the device folder itself):
        # pages made there would hide the real ones and later delete their copies.
        raise ArchiveError(missing_folder_message(out))
    if verdict == "new":
        out.mkdir(exist_ok=True)  # never with parents: a run does not make the archive folder
        write_marker(out, settings)
    elif verdict == "repair":
        why = "missing" if read_marker(out) is None else "damaged"
        write_marker(out, settings)
        log(f"repaired {MARKER} in {out} (it was {why}); this device's state shows the folder is its own")
    elif verdict != "ours":
        raise ArchiveError(claim_message(verdict, out, settings))
    elif read_marker(out).get("device") != settings["device_name"]:
        named = read_marker(out).get("device")
        write_marker(out, settings)
        log(f"corrected {MARKER} in {out}: it named this device {named!r}, not {settings['device_name']!r}")


def foreign_folder_message(out: Path) -> str:
    return (f"The folder {out} already exists and was not made by hermes-logbook. "
            "Choose another device name, or another archive folder.")


def unclear_owner_message(out: Path, name: str, missing: bool = False) -> str:
    what = f"has no {MARKER}" if missing else f"has a damaged {MARKER}"
    return (f"The folder {out} {what}, so it is not clear which device it belongs to. "
            f"If this device owns the name {name!r} and no other device runs the logbook for it, "
            "run setup_device.py --take-over. Otherwise give this device a different name with "
            "setup_device.py --device-name.")


def link_message(p: Path) -> str:
    return (f"{p} is a symbolic link or junction. The logbook never writes or deletes through a link in its "
            "own folder. Remove the link (the folder it points to stays as it is) and run again.")


def file_message(p: Path) -> str:
    return (f"{p} is a file, not a folder. Move that file away, or give this device a different name "
            "with setup_device.py --device-name.")


def same_folder(a, b) -> bool:
    """True when two folder paths given as text name the same folder, in any case on Windows."""
    return (isinstance(a, str) and isinstance(b, str)
            and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)))


def archived_here(out: Path, stored) -> bool:
    """True when this device's state lists chats or cards archived into out."""
    return (isinstance(stored, dict) and same_folder(stored.get("archive"), str(out))
            and any(isinstance(stored.get(g), dict) and stored[g] for g in ("chats", "cards")))


def missing_or_empty(out: Path) -> bool:
    return not os.path.lexists(str(out)) or not any(out.iterdir())


def missing_folder_message(out: Path) -> str:
    return (f"The folder {out} is missing or empty, but this device archived into it before (is the drive or "
            "network share connected?). Nothing was written. If you emptied or deleted the folder on purpose, run "
            "archive.py --full once to fill it again.")


def gone_message(out: Path) -> str:
    return (f"The folder {out} or its {MARKER} disappeared during the run (was a drive unplugged or a network "
            "share disconnected?). Nothing more was written or deleted; the next run continues when it is back.")


def permission_message(e: OSError, archive_root: Path) -> str:
    where = Path(e.filename).parent if e.filename else None
    reason = e.strerror or "permission denied"
    if where is not None and C.within(where, archive_root):
        return (f"could not write in {where} ({reason}). Check that this user may write there and that no other "
                "program locks its files, or choose another archive folder with setup_device.py --archive-folder.")
    return (f"could not write in {where or 'a folder it needs'} ({reason}). Make that folder and its files writable "
            "for this user, and check that no other program locks them.")


def looks_like_logbook(out: Path, device: str) -> bool:
    """True when out holds this device name's logbook pages (its catalog.js), even without a marker."""
    try:
        catalog = R.parse_data_js((out / "contents" / "data" / "catalog.js").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(catalog, dict) and str(catalog.get("device")).casefold() == device.casefold()


def check_own_folders(out: Path) -> None:
    """Stop when the device folder or a folder the run writes into or deletes from is a link or a file."""
    contents, cards = out / "contents", out / "contents" / "cards"
    folders = [out, contents, contents / "data", contents / "media", cards]
    boards = []
    if not C.is_link(out) and not C.is_link(contents) and cards.is_dir() and not C.is_link(cards):
        boards = sorted(cards.iterdir())
    for p in folders + boards:
        if C.is_link(p):
            raise ArchiveError(link_message(p))
    for p in folders:
        if os.path.lexists(str(p)) and not p.is_dir():
            raise ArchiveError(file_message(p))


def check_still_ours(archive_root: Path, out: Path, settings: dict) -> None:
    """Stop before the lists are written or anything is deleted when the folder went away during the run."""
    check_own_folders(out)
    info = read_marker(out) if archive_root.is_dir() and out.is_dir() else None
    if info and info["device_uid"] != settings["device_uid"]:
        raise ArchiveError(claim_message("other", out, settings))
    if not info:
        raise ArchiveError(gone_message(out))


def write_marker(out: Path, settings: dict) -> None:
    C.atomic_write_text(out / MARKER, json.dumps({"tool": "hermes-logbook", "format": 1,
                                                  "device": settings["device_name"],
                                                  "device_uid": settings["device_uid"]}, indent=2) + "\n")


def other_devices(archive_root: Path, me: str) -> list:
    return [p.name for p in C.device_folders(archive_root) if p.name != me]


def read_search(path: Path) -> dict:
    try:
        data = R.parse_data_js(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def legacy_media(ref: str, media_dir: Path):
    """A copy made by the pre-release version (named <8 chars of folder>-<file name>), if present.

    Hermes clears its attachment cache, so these copies may be the only ones left.
    """
    parts = re.split(r"[\\/]", ref.strip())
    parent = re.sub(r"[^A-Za-z0-9]", "", parts[-2] if len(parts) > 1 else "")[:8]
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", parts[-1]) or "image.png"
    p = media_dir / (f"{parent}-{base}" if parent else base)
    try:
        if (p.suffix.lower() in C.IMAGE_EXTENSIONS and p.is_file() and not C.is_link(p)
                and p.stat().st_size <= C.MAX_IMAGE_BYTES):
            with open(p, "rb") as f:
                if C.looks_like_image(f.read(16)):
                    return p
    except OSError:
        pass
    return None


def ref_key(ref: str, home: Path | None) -> str:
    """An attachment's key in the media index: a hash, so no file path reaches the shared folder.

    A path inside the Hermes home is hashed relative to it, so the key does not depend on where the
    home is (the example logbook is built in a temporary one). Media maps taken from the index
    (recover_chats) already have hashed keys and keep them.
    """
    if REF_KEY_RE.match(ref):
        return ref
    head = str(home).rstrip("/\\") if home else ""
    if head and ref.startswith(head) and ref[len(head):len(head) + 1] in ("/", "\\"):
        ref = ref[len(head) + 1:].replace("\\", "/")
    return hashlib.sha256(ref.encode("utf-8", "replace")).hexdigest()[:24]


def own_copy(media_dir: Path, name) -> bool:
    """True for a copy named the way this tool names them that is a real file, not a link."""
    p = media_dir / name if isinstance(name, str) and MEDIA_RE.match(name) else None
    return p is not None and p.is_file() and not C.is_link(p)


def media_names(entries) -> set:
    """Copy names in the "media" maps of these state entries (entries from any source, so values are checked)."""
    names = set()
    for v in entries:
        m = v.get("media")
        names.update(n for n in (m.values() if isinstance(m, dict) else ()) if isinstance(n, str))
    return names


def read_media_index(media_dir: Path) -> dict:
    """{chat key: {ref_key: copy name}} from the media index next to the copies ({} when unreadable)."""
    data = C.read_json(media_dir / MEDIA_INDEX, {})
    chats = data.get("chats") if isinstance(data, dict) else None
    if not isinstance(chats, dict):
        return {}
    return {k: {h: n for h, n in m.items() if isinstance(h, str) and isinstance(n, str) and MEDIA_RE.match(n)}
            for k, m in chats.items() if isinstance(k, str) and isinstance(m, dict)}


def write_media_index(media_dir: Path, state: dict, home: Path) -> None:
    chats = {}
    for k, v in state.items():
        m = v.get("media")
        if isinstance(m, dict) and m:
            chats[k] = {ref_key(r, home): n for r, n in m.items() if isinstance(r, str) and isinstance(n, str)}
    index = media_dir / MEDIA_INDEX
    if media_dir.is_dir() and (chats or os.path.lexists(str(index))):
        C.write_if_changed(index, json.dumps({"tool": "hermes-logbook", "format": 1, "chats": chats},
                                             indent=1, sort_keys=True) + "\n")


def _typed(value, kind, default=None):
    """value when it has this type (a bool is not a number here), else default."""
    return value if isinstance(value, kind) and not isinstance(value, bool) else default


def page_name_ok(group: str, name) -> bool:
    """True for a chat page name ("chats") or a card page name ("cards": "<board folder>/<page>") this tool makes.

    State entries are checked with it, so a damaged entry never points outside the device folder.
    """
    if not isinstance(name, str):
        return False
    if group == "chats":
        return bool(PAGE_RE.match(name))
    bdir, _, page = name.partition("/")
    return bool(K.BOARD_DIR_RE.match(bdir) and K.CARD_RE.match(page))


def chat_entry(v):
    """A chat's entry from state.json with every field checked, or None when it is damaged."""
    if not isinstance(v, dict) or not page_name_ok("chats", v.get("file")):
        return None
    media, meta = v.get("media", {}), v.get("meta", {})
    if (not isinstance(v.get("fp"), (str, type(None))) or not isinstance(meta, dict) or not isinstance(media, dict)
            or not all(isinstance(x, str) for x in (*media, *media.values()))
            or not all(isinstance(v.get(f, False), bool) for f in ("fb", "deleted"))):
        return None
    entry = dict(v, media=dict(media))
    if not isinstance(entry.get("lk", ""), str):
        del entry["lk"]  # unknown links section: the run writes the page's section again
    if "meta" in v:
        entry["meta"] = clean_session(dict(meta))
    return entry


def card_entry(v):
    """A card's entry from state.json (or rebuilt from the data files) with every field checked, or None."""
    if not isinstance(v, dict) or not page_name_ok("cards", v.get("file")):
        return None
    tile = v.get("tile")
    ok = (isinstance(v.get("fp"), (str, type(None))) and isinstance(tile, dict) and isinstance(tile.get("st"), str)
          and isinstance(v.get("deleted", False), bool))
    if ok and not all(isinstance(v.get(k, ""), str) for k in ("lk", "own")):
        v = {k: x for k, x in v.items() if k not in ("lk", "own") or isinstance(x, str)}
    rounds = v.get("rounds", []) if ok else []
    if not (isinstance(rounds, list) and all(isinstance(k, str) for k in rounds)):
        v = {k: x for k, x in v.items() if k != "rounds"}
    return v if ok else None


def board_entry(v):
    ok = isinstance(v, dict) and isinstance(v.get("name"), str) and isinstance(v.get("dir"), str)
    return v if ok and K.BOARD_DIR_RE.match(v["dir"]) else None


def recover_chats(data_dir: Path, media_index: dict) -> dict:
    """State entries for the chats in this device's own catalog.js, for a run without a readable state.json.

    Pages of chats Hermes still has are rebuilt, the others are kept as with a state (with
    --keep-deleted or for an unknown profile), and the media index gives each chat its copies back.
    """
    try:
        catalog = R.parse_data_js((data_dir / "catalog.js").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    chats = catalog.get("chats") if isinstance(catalog, dict) else None
    found = {}
    for c in chats if isinstance(chats, list) else []:
        k, f = (c.get("k"), c.get("f")) if isinstance(c, dict) else (None, None)
        if not (isinstance(k, str) and "/" in k and isinstance(f, str) and PAGE_RE.match(f)):
            continue
        par = _typed(c.get("par"), str, "")
        found[k] = {"fp": None, "file": f, "fb": bool(c.get("fb")), "media": dict(media_index.get(k) or {}),
                    "meta": {"title": _typed(c.get("t"), str), "last_activity_at": _typed(c.get("l"), (int, float)),
                             "started_at": None, "ended_at": None, "message_count": _typed(c.get("n"), int, 0),
                             "source": _typed(c.get("src"), str, ""), "profile": k.split("/", 1)[0],
                             "parent_session_id": par.split("/", 1)[1] if "/" in par else None,
                             "archived": bool(c.get("arch"))}}
        if c.get("del"):
            found[k]["deleted"] = True
    return found


def recover_cards(data_dir: Path) -> tuple:
    """(cards, boards) state entries from this device's own cardsearch.js and boards.js, for a run without a
    readable state.json, so a card kept with --keep-deleted keeps its page.

    A card needs its entry in both files: when either one is lost together with state.json, such a page
    is kept in that run and goes on the next.
    """
    try:
        boards_js = R.parse_data_js((data_dir / "boards.js").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        boards_js = None
    tiles, boards, gone = {}, {}, set()
    listed = boards_js.get("boards") if isinstance(boards_js, dict) else None
    for b in listed if isinstance(listed, list) else []:
        if not (isinstance(b, dict) and isinstance(b.get("slug"), str) and isinstance(b.get("dir"), str)):
            continue
        boards[b["slug"]] = {"name": str(b.get("name") or b["slug"]), "dir": b["dir"]}
        for t in b.get("cards") if isinstance(b.get("cards"), list) else []:
            if isinstance(t, dict) and isinstance(t.get("f"), str):
                tiles[t["f"]] = {k: v for k, v in t.items() if k != "del"}
                if t.get("del"):
                    gone.add(t["f"])
    cards = {}
    for k, e in read_search(data_dir / "cardsearch.js").items():
        f = e.get("f") if isinstance(e, dict) else None
        entry = {"fp": None, "file": f, "tile": tiles.get(f)}
        if f in gone:
            entry["deleted"] = True
        if "/" in k and card_entry(entry):
            cards[k] = entry
    return cards, boards


def collect_media(session: dict, prev_media: dict, media_dir: Path, roots: list, ocr_cache: dict,
                  settings: dict, legacy_ocr: dict | None = None, index_media: dict | None = None,
                  adopted: set | None = None, home: Path | None = None, unread: list | None = None) -> tuple:
    """Copy attached screenshots into media_dir and read their text.

    An attachment copied before keeps its copy (found in the chat's stored media map, or in the media
    index when state.json was lost). Otherwise it comes from Hermes's file, else the chat's inline
    image data, else a copy left by the pre-release version (its name is added to adopted). A file
    that passed the checks but cannot be read now (another program locks it) is left out and its key
    added to unread. Returns ({attachment key: {"src", "text", "w", "h"}}, {attachment key: media
    file name}); see logbook_render.attachments for the keys.
    """
    if not settings["include_screenshots"]:
        return {}, {}
    legacy_ocr = legacy_ocr or {}
    index_media = index_media or {}
    mapping = {}
    for a in R.image_refs(session):
        ref, path = a["key"], a["path"]
        h = ref_key(ref, home)
        name = next((n for n in (prev_media.get(ref), prev_media.get(h), index_media.get(h))
                     if own_copy(media_dir, n)), None)
        if name:
            mapping[ref] = name  # already copied earlier (Hermes may have cleared its cache since)
            continue
        src = C.safe_media_source(path, roots) if path else None
        inline = C.image_from_data_url(a["data"]) if src is None and a["data"] else None
        if src is None and inline is None and path:
            src = legacy_media(path, media_dir)
            if src is not None:
                name = C.media_name(src)
                if adopted is not None:
                    adopted.add(src.name)
                if src.name in legacy_ocr and name not in ocr_cache:
                    ocr_cache[name] = C.mask_secrets(str(legacy_ocr[src.name] or ""))
        if src is None and inline is None:
            continue
        try:
            name = inline[1] if inline else C.media_name(src)
            data = None if own_copy(media_dir, name) else inline[0] if inline else src.read_bytes()
        except OSError:
            if unread is not None:
                unread.append(ref)
            continue
        if data is not None:
            media_dir.mkdir(exist_ok=True)
            C.atomic_write_bytes(media_dir / name, data)
        mapping[ref] = name
    if settings["ocr"]:
        todo = sorted({n for n in mapping.values() if n not in ocr_cache})
        if todo:
            found = logbook_ocr.ocr_images([str(media_dir / n) for n in todo], settings.get("ocr_languages") or "eng")
            for n in todo:
                ocr_cache[n] = found.get(str(media_dir / n), "")
    media = {}
    for ref, n in mapping.items():
        w, h = C.image_size(media_dir / n) or (0, 0)
        media[ref] = {"src": f"media/{n}", "text": ocr_cache.get(n, "") if settings["ocr"] else "", "w": w, "h": h}
    return media, mapping


def build_one(s: dict, ctx: dict) -> dict:
    """Export + render one chat. Returns the new state entry (raises ArchiveError on failure)."""
    contents, settings = ctx["contents"], ctx["settings"]
    name = ctx["names"][s["key"]]
    # From the stored state, which a full rebuild does not clear: Hermes may have deleted the originals.
    prev = ctx["stored"].get(s["key"], {})
    prev_media = prev.get("media") if isinstance(prev.get("media"), dict) else {}
    # The page keeps its links section until the run's link step replaces it, so it is not written twice.
    section = LN.page_section(contents / prev["file"]) if prev.get("lk") else None
    lk = LN.section_key(section)
    with tempfile.TemporaryDirectory(prefix="logbook-") as td:
        tmp = Path(td) / "chat.jsonl"
        ok, why = export_session(ctx["hermes"], ctx["root"], s["profile"], s["id"], "jsonl", tmp)
        if not ok:
            raise ArchiveError(why)
        try:
            session = json.loads(tmp.read_text(encoding="utf-8").split("\n", 1)[0])
            if not R.looks_like_session(session):
                raise ValueError("unexpected export format")
            unread = []
            # Limit: a reused path keeps its first copy.
            media, mapping = collect_media(session, prev_media, contents / "media", ctx["media_roots"],
                                           ctx["ocr_cache"], settings, ctx["legacy_ocr"],
                                           ctx["index"].get(s["key"]), ctx["adopted"], ctx["root"], unread)
            data = R.build_page_data(session, device=settings["device_name"], profile=s["profile"], media=media,
                                     include_system_prompt=settings["include_system_prompt"])
            ctx["search"][s["key"]] = R.search_entry(data, name)
            if section:
                data["links"] = section
            C.atomic_write_text(contents / name, R.render_page(data))
            if unread:
                ctx["log"](f"  {s['key']}: {len(unread)} screenshot(s) could not be read; tried again next run")
            return {"fp": None if unread else fingerprint(s), "file": name, "media": mapping, "fb": False, "lk": lk}
        except Exception as e:  # noqa: BLE001 - fall back to Hermes's own HTML transcript
            if not contents.is_dir() or (isinstance(e, PermissionError) and e.filename
                                         and C.within(Path(e.filename), contents)):
                raise  # archive folder gone or not writable: the run stops (see _run_locked and _run_logged)
            ctx["log"](f"  {s['key']}: using basic view ({type(e).__name__})")
        page = Path(td) / "chat.html"
        ok, why = export_session(ctx["hermes"], ctx["root"], s["profile"], s["id"], "html", page)
        if not ok:
            raise ArchiveError(why)
        data = R.basic_view_data(page.read_text(encoding="utf-8", errors="replace"), s,
                                 device=settings["device_name"], profile=s["profile"])
        if section:
            data["links"] = section
        C.atomic_write_text(contents / name, R.render_page(data))
        ctx["search"][s["key"]] = {"f": name, "t": str(s.get("title") or ""), "rows": []}
        # The basic view shows no screenshots; the chat keeps its copies for when the export works again.
        return {"fp": fingerprint(s), "file": name, "media": dict(prev_media), "fb": True, "lk": lk}


def run(args) -> int:
    C.secure_umask()
    C.lower_priority()
    root = C.hermes_root(args.hermes_home)
    app = Path(args.state_dir) if args.state_dir else C.app_dir(root)
    log = C.Log(app, quiet=args.quiet)
    try:
        return _run_logged(args, root, app, log)
    except Exception as e:  # noqa: BLE001 - an unexpected error must still leave a line for --status
        log(f"failed: {type(e).__name__}: {C.mask_secrets(' '.join(str(e).split()))[:200]}")
        if not args.quiet:
            traceback.print_exc()
        return 1


def _run_logged(args, root: Path, app: Path, log) -> int:
    try:
        settings = C.load_settings(root, str(app / "settings.json"))
    except (C.SettingsMissing, C.SettingsDamaged) as e:
        log(f"not set up: {e}")
        return 2
    with C.run_lock(app / "archive.lock") as got:
        if not got:
            log("another archive run is still working; skipped")
            return 0
        try:
            return _run_locked(args, root, app, settings, log)
        except ArchiveError as e:
            log(f"stopped: {e}")
            return 1
        except PermissionError as e:
            log(f"stopped: {permission_message(e, Path(settings['archive_root']).expanduser())}")
            return 1


def _save(paths: dict, render_key: str, out: Path, state: dict, search: dict, settings: dict, kanban: dict) -> None:
    C.write_if_changed(paths["search"], R.data_js("search", settings["device_name"], search))
    write_media_index(paths["media"], state, paths["hermes"])
    # device_uid lets a later run prove the folder is this device's when its marker is lost (state_proves).
    C.atomic_write_text(paths["state"], json.dumps(dict(kanban, render_key=render_key, archive=str(out),
                                                        device_uid=settings["device_uid"], chats=state), indent=1))


def _kanban(args, root: Path, out: Path, paths: dict, settings: dict, stored: dict, log, links) -> tuple:
    """Card pages and board data for INDEX.html: (state to save, cards, pages written, failed, removed, Kanban on).

    links (a Links) makes the card pages' links sections while they are written.
    """
    device = settings["device_name"]
    cards_dir = out / "contents" / "cards"
    if not settings.get("kanban", True):
        for p in (paths["boards"], paths["cardsearch"], paths["links"]):
            p.unlink(missing_ok=True)
        return {}, 0, 0, 0, K.cleanup(cards_dir, set()), False
    redact = K.hermes_redactor(root)
    if redact is None and stored.get("hermes_redaction") is not False:
        log("  Hermes's own redaction could not be loaded by this Python or by a Python Hermes ships with; "
            "card text is masked by the logbook's own check only")

    # Cards are rebuilt (not chats) when only this changes, for example once Hermes's redaction can be loaded.
    def cards_key(hermes: bool) -> str:
        return hashlib.sha256(json.dumps([RENDER_VERSION, C.VERSION, device, hermes]).encode()).hexdigest()[:16]

    def stale(hermes: bool) -> bool:
        return bool(args.full) or stored.get("cards_key") != cards_key(hermes) or stored.get("archive") != str(out)
    cards_ok = isinstance(stored.get("cards"), dict)
    if cards_ok:
        boards = stored.get("boards") if isinstance(stored.get("boards"), dict) else {}
        prev = {k: card_entry(v) for k, v in stored["cards"].items()}
        prev_boards = {k: board_entry(v) for k, v in boards.items()}
        damaged = [k for k, v in (*prev.items(), *prev_boards.items()) if v is None]
        if damaged:
            # A damaged entry's page is unknown, so this run deletes no card page.
            cards_ok = False
            found, found_boards = recover_cards(paths["cardsearch"].parent)
            prev = {k: v or found.get(k) for k, v in prev.items()}
            prev_boards = {k: v or found_boards.get(k) for k, v in prev_boards.items()}
            log(f"  state.json had {len(damaged)} damaged card or board entry(s); no card page is deleted in this run")
        prev = {k: v for k, v in prev.items() if v}
        prev_boards = {k: v for k, v in prev_boards.items() if v}
    else:
        prev, prev_boards = recover_cards(paths["cardsearch"].parent)
        if cards_dir.is_dir():
            log(f"  state.json was missing or damaged: {len(prev)} card(s) taken from this device's "
                "cardsearch.js; no card page is deleted in this run")
    noted = stored.get("kanban_missing") if isinstance(stored.get("kanban_missing"), dict) else {}
    res = K.export(root, cards_dir, device=device, prev=prev, prev_boards=prev_boards,
                   old_search=read_search(paths["cardsearch"]), keep_deleted=settings["keep_deleted_chats"],
                   redact=redact, log=log, noted=noted, stale=stale, delete=cards_ok, sections=links.card_sections)
    search = {k: dict(v, **{"del": bool(res["cards"][k].get("deleted"))}) for k, v in res["search"].items()}
    C.write_if_changed(paths["boards"], R.data_js("boards", device, {
        "device": device, "boards": K.boards_data(res["cards"], res["boards"])}))
    C.write_if_changed(paths["cardsearch"], R.data_js("cardsearch", device, search))
    # What actually ran: a child that keeps failing rebuilds nothing, the first run it works rebuilds all.
    state = {"cards": res["cards"], "boards": res["boards"], "cards_key": cards_key(res["hermes_redaction"]),
             "kanban_missing": res["notes"], "hermes_redaction": res["hermes_redaction"]}
    return state, len(res["cards"]), res["written"], res["failed"], res["removed"], True


def removed_rounds(stored: dict) -> set:
    """Bot chats an earlier run removed with their deleted card ("removed_rounds" in state.json)."""
    keys = stored.get("removed_rounds")
    return {k for k in keys if isinstance(k, str)} if isinstance(keys, list) else set()


def _deleted_card_rounds(root: Path, settings: dict, stored: dict, sessions: list, state_ok: bool) -> set:
    """This run's bot chats of cards deleted in Hermes (logbook_links.deleted_card_rounds).

    Empty in a run with Kanban off or state.json or its cards unreadable. In a run whose boards cannot
    tell for sure (logbook_kanban.census() is None), only chats removed before stay removed: they have
    no page left, so keeping them out deletes nothing.
    """
    cards = stored.get("cards")
    if not settings.get("kanban", True) or not state_ok or not isinstance(cards, dict):
        return set()
    prev = {k: card_entry(v) for k, v in cards.items()}
    if any(v is None for v in prev.values()):
        return set()
    before = removed_rounds(stored) & {s["key"] for s in sessions if s.get("source") == LN.BOT}
    try:
        census = K.census(root)
        return LN.deleted_card_rounds(census, sessions, prev, before) if census else before
    except Exception:  # noqa: BLE001 - when in doubt nothing more is removed
        return before


def _relink(entry: dict, page: Path, section, card: bool) -> int:
    """Give one page this links section when its entry says it holds another; 1 when the file was written."""
    key = LN.section_key(section)
    if entry.get("lk") == key:
        return 0
    done = LN.relink_page(page, section, card)
    if done is None:  # unreadable page: left as it is, tried again next run
        return 0
    entry["lk"] = key
    return int(done)


class Links:
    """This run's links between bot chats, cards and chats (logbook_links), made once per run."""

    def __init__(self, paths: dict, chats: list, starts: dict, default_db):
        self.paths, self.chats, self.starts, self.default_db = paths, chats, starts, default_db
        self.made = None  # (links, chat sections, card sections)

    def card_sections(self, cards: dict, board_links: dict) -> dict:
        prev = read_search(self.paths["links"]).get("cards")
        links = LN.build(board_links, cards, self.chats, self.starts, self.default_db, prev)
        for key, own in links["own"].items():  # kept for a run that cannot read the card's board
            cards[key]["own"] = own
        for key, entry in links["cards"].items():  # its bot chats go with it once Hermes deletes the card
            cards[key]["rounds"] = entry["chats"]
        self.made = (links,) + LN.sections(links, self.chats, self.starts)
        return self.made[2]

    def finish(self, state: dict, cards: dict, kanban, log):
        """Give every chat page, and each card page not written in this run, its links section where it changed.

        kanban: True (Kanban on: returns the links.js data), False (off: pages keep only their helper chats,
        returns None) or None (the Kanban part failed: nothing changes). Card pages got theirs from export()
        (card_sections); when that failed, it said so and nothing changes here either.
        """
        if kanban is False:
            try:
                self.card_sections({}, {})
            except Exception as e:  # noqa: BLE001 - links are extra: pages stay as they are
                log("  " + LN.NOT_UPDATED.format(type(e).__name__))
        if kanban is None or self.made is None:
            return None
        links, chat_sections, card_sections = self.made
        for c in self.chats:
            _relink(state[c["k"]], self.paths["contents"] / c["f"], chat_sections.get(c["k"]), False)
        for key, e in cards.items():
            if isinstance(e, dict) and isinstance(e.get("file"), str):
                _relink(e, self.paths["contents"] / "cards" / e["file"], card_sections.get(key), True)
        return links if kanban else None


def _run_locked(args, root: Path, app: Path, settings: dict, log) -> int:
    t_start = time.time()
    archive_root = Path(settings["archive_root"]).expanduser()
    if not archive_root.is_dir():
        raise ArchiveError(f"archive folder not found: {archive_root} (is the drive connected?)")
    out = C.device_folder(archive_root, settings["device_name"])
    settings = dict(settings, device_name=out.name)
    device = settings["device_name"]
    paths = {"state": app / "state.json", "ocr": app / "ocr-cache.json"}
    # What was archived before. Without a readable state.json this run deletes no chat or card page and no
    # copy, except pre-release copies whose pictures got new copies.
    stored = C.read_json(paths["state"], None)
    state_ok = isinstance(stored, dict) and isinstance(stored.get("chats"), dict)
    stored = stored if isinstance(stored, dict) else {}
    claim_device_folder(out, settings, stored, log, bool(args.full))
    check_own_folders(out)
    contents, data_dir, media_dir = out / "contents", out / "contents" / "data", out / "contents" / "media"
    contents.mkdir(exist_ok=True)
    data_dir.mkdir(exist_ok=True)
    paths.update({"search": data_dir / "search.js", "boards": data_dir / "boards.js",
                  "cardsearch": data_dir / "cardsearch.js", "links": data_dir / "links.js", "media": media_dir,
                  "hermes": root, "contents": contents})
    media_index = read_media_index(media_dir)
    kanban_state = {k: stored[k] for k in KANBAN_STATE_KEYS if k in stored}  # progress saves keep it as is
    if state_ok:
        stored_chats = {k: chat_entry(v) for k, v in stored["chats"].items()}
        damaged = [k for k, v in stored_chats.items() if v is None]
        if damaged:
            # A damaged entry's page and copies are unknown, so this run deletes no chat page or copy.
            state_ok = False
            recovered = recover_chats(data_dir, media_index)
            stored_chats = {k: v or recovered.get(k) for k, v in stored_chats.items()}
            log(f"  state.json had {len(damaged)} damaged chat entry(s); "
                "no chat page or screenshot copy is deleted in this run")
        stored_chats = {k: v for k, v in stored_chats.items() if v}
    else:
        stored_chats = recover_chats(data_dir, media_index)
        if stored_chats or os.path.lexists(str(paths["state"])):
            log(f"  state.json was missing or damaged: {len(stored_chats)} chat(s) taken from this device's "
                "catalog.js; no chat page or screenshot copy is deleted in this run")
    # Copies known to be this tool's at the start of the run (an incremental run changes stored_chats in place).
    made = (media_names(stored_chats.values()) | {n for m in media_index.values() for n in m.values()}
            if state_ok else set())

    # What exists in Hermes now
    profiles = C.profile_homes(root)
    wanted = settings["profiles"]
    if wanted != "all":
        profiles = [p for p in profiles if p[0] in set(wanted)]
    exclude = set(settings["exclude_sources"])
    sessions, unread = [], {}
    for pname, home in profiles:
        try:
            sessions += list_sessions(pname, home, exclude)
        except (sqlite3.Error, ArchiveError) as e:  # one damaged database must not stop the other profiles
            why = str(e) if isinstance(e, ArchiveError) else f"{type(e).__name__}: {e}"
            unread[pname] = f"{home / 'state.db'} ({C.mask_secrets(' '.join(why.split()))[:400]})"
    # A profile with archived chats whose chat database is missing or unreadable in this run is unknown: its
    # chats are kept as they are.
    found = {p for p, _ in profiles} - set(unread)
    unknown = Counter(p for p in (k.split("/", 1)[0] for k in stored_chats)
                      if p not in found and (wanted == "all" or p in wanted))
    for p in sorted(set(unknown) | set(unread)):
        what = f"could not read {unread[p]}" if p in unread else "no readable chat database (state.db)"
        log(f"  profile {p}: {what} in this run; its {unknown[p]} archived chat(s) and their screenshots are kept")
    if not profiles:
        log("no chats yet")  # Kanban boards are still archived
    keep_deleted = settings["keep_deleted_chats"]
    # Hermes deletes a card with its runs but keeps its bot chats. Without --keep-deleted they go like chats
    # deleted in Hermes; found before the export, so they are neither exported nor listed.
    card_gone = _deleted_card_rounds(root, settings, stored, sessions, state_ok)
    # Kept until the chat leaves state.db, so a later run cannot bring it back; a profile not read in this
    # run keeps its entries.
    in_hermes = {s["key"] for s in sessions}
    removed_later = sorted(k for k in removed_rounds(stored) | (set() if keep_deleted else card_gone)
                           if k in in_hermes or k.split("/", 1)[0] not in found)
    if card_gone and not keep_deleted:
        sessions = [s for s in sessions if s["key"] not in card_gone]
        if card_gone & set(stored_chats):
            log("  " + LN.REMOVED.format(len(card_gone & set(stored_chats))))
    live = {s["key"] for s in sessions} | {k for k in stored_chats if k.split("/", 1)[0] in unknown}

    old_search = read_search(paths["search"])
    render_key = hashlib.sha256(json.dumps([RENDER_VERSION, C.VERSION, device, settings["include_system_prompt"],
                                            settings["include_screenshots"], settings["ocr"]]).encode()).hexdigest()[:16]
    full = args.full or stored.get("render_key") != render_key or stored.get("archive") != str(out)
    if full:
        # Entries stay until the end of the run, where deleted chats go as usual, so a progress save keeps
        # the copies of chats not rebuilt yet. A kept deleted chat whose page is gone is dropped.
        state = {k: dict(v, fp=None) for k, v in stored_chats.items()
                 if k in live or not keep_deleted or (contents / v["file"]).is_file()}
    else:
        state = stored_chats
    if not profiles:  # no chat database: earlier chats are unknown, not deleted, and a due rebuild waits
        state, live = stored_chats, set(stored_chats)
        render_key = stored.get("render_key") or render_key
    search = {k: old_search[k] for k in state if k in old_search}
    for k, v in state.items():
        if k in live and k not in search:
            v["fp"] = None  # search data missing: export this chat again
    try:
        ocr_cache = C.read_json_dict(paths["ocr"]) or {}
    except ValueError as e:
        ocr_cache = {}
        log(f"  ocr-cache.json was damaged ({e}); screenshot text is read again for chats that are rebuilt")
    ocr_cache = {k: v for k, v in ocr_cache.items() if isinstance(v, str)}
    legacy_ocr = C.read_json(media_dir / ".ocr-cache.json", {})

    taken = {v["file"] for k, v in state.items() if k not in live}
    names = page_names(sessions, taken)
    todo = [s for s in sessions if not (state.get(s["key"], {}).get("fp") == fingerprint(s)
                                        and state[s["key"]].get("file") == names[s["key"]]
                                        and (contents / names[s["key"]]).is_file())]
    ctx = {"contents": contents, "settings": settings, "names": names, "root": root, "stored": stored_chats,
           "media_roots": C.media_roots(root), "ocr_cache": ocr_cache, "search": search, "log": log,
           "legacy_ocr": legacy_ocr if isinstance(legacy_ocr, dict) else {}, "index": media_index, "adopted": set()}

    updated, failed, renamed = 0, len(unread), 0
    if todo:
        log(f"[{device}] {len(todo)} of {len(sessions)} chats to update" + (" (full rebuild)" if full else ""))
    # Looked up only when a chat needs exporting, so a device with boards but no chats needs no Hermes command.
    try:
        ctx["hermes"] = C.find_hermes(root, settings["hermes_command"]) if todo else []
    except FileNotFoundError as e:
        ctx["hermes"] = None  # every chat to export fails below, the Kanban boards are still archived
        log(f"  could not update chats: {e}")
    try:
        for i, s in enumerate(todo, 1):
            key, prev = s["key"], state.get(s["key"], {})
            old = contents / prev["file"] if prev.get("file") else None
            if prev.get("fp") == fingerprint(s) and old is not None and old.is_file() and prev["file"] != names[key]:
                C.replace_with_retry(old, contents / names[key])  # same chat, new file name
                state[key] = dict(prev, file=names[key])
                if key in search:
                    search[key]["f"] = names[key]
                renamed += 1
                continue
            try:
                if ctx["hermes"] is None:
                    raise ArchiveError("no Hermes command")
                state[key] = build_one(s, ctx)
                updated += 1
            except ArchiveError as e:
                failed += 1
                if ctx["hermes"] is not None:  # a missing Hermes command is logged once, above
                    log(f"  could not update {key}: {e}")
                if prev.get("file"):
                    # Kept even when its page is gone: its media map is how its copies are found again.
                    state[key] = dict(prev, fp=None)
                else:
                    state.pop(key, None)
                    search.pop(key, None)
            if i % 10 == 0:
                log(f"  {i}/{len(todo)} done")
                _save(paths, render_key, out, state, search, settings, kanban_state)
    except OSError:
        check_still_ours(archive_root, out, settings)
        raise

    # Chats deleted in Hermes: remove their pages (or keep them, if the user chose that)
    for k in list(state):
        if k not in live:
            if keep_deleted or not state_ok:  # without a state, the next run removes them and their copies
                state[k]["deleted"] = True
            else:
                state.pop(k)
    check_still_ours(archive_root, out, settings)
    removed = cleanup(contents, media_dir, state, made, ctx["adopted"],
                      legacy_too=bool(profiles) and not failed and not unknown, pages=state_ok)
    # Only chats whose page is there are listed; one whose export failed while its page is gone stays in the state.
    shown = {k for k, v in state.items() if (contents / v["file"]).is_file()}
    search = {k: v for k, v in search.items() if k in shown}
    used_media = media_names(state.values())
    ocr_cache = {k: v for k, v in ocr_cache.items() if k in used_media}

    by_key = {s["key"]: s for s in sessions}
    chats = []
    for k, v in state.items():
        s = by_key.get(k) or v.get("meta") or {}
        if not s:
            continue
        v["meta"] = {m: s.get(m) for m in META_KEYS}
        if k not in shown:
            continue
        par = f"{s.get('profile')}/{s['parent_session_id']}" if s.get("parent_session_id") else None
        chats.append({"k": k, "f": v["file"], "t": str(s.get("title") or "(untitled)"),
                      "l": float(s.get("last_activity_at") or s.get("ended_at") or s.get("started_at") or 0),
                      "n": s.get("message_count") or 0, "src": s.get("source") or "", "p": s.get("profile") or "",
                      "par": par if par in shown else None, "fb": bool(v.get("fb")), "del": bool(v.get("deleted")),
                      "arch": bool(s.get("archived"))})
    chats.sort(key=lambda c: c["l"], reverse=True)
    starts = {c["k"]: state[c["k"]]["meta"].get("started_at") for c in chats}
    linker = Links(paths, chats, starts, root / "state.db" if "default" in found else None)

    n_cards = k_written = k_failed = k_removed = 0
    try:
        kanban_state, n_cards, k_written, k_failed, k_removed, kanban = _kanban(args, root, out, paths, settings,
                                                                                stored, log, linker)
    except Exception as e:  # noqa: BLE001 - a Kanban problem must never stop the chat archive
        k_failed, kanban = 1, None
        log(f"  Kanban cards not updated ({type(e).__name__}); their pages are kept")

    check_still_ours(archive_root, out, settings)
    links = linker.finish(state, kanban_state.get("cards") or {}, kanban, log)
    now = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M UTC%z")
    C.atomic_write_text(data_dir / "catalog.js", R.data_js("catalog", device, {
        "device": device, "updated": now, "generator": C.VERSION, "chats": chats}))
    if links is not None:
        # Kept bot chats of deleted cards that are on no kept card: INDEX.html marks their title row.
        on_cards = {k for c in links["cards"].values() for k in c["chats"]}
        kept_gone = sorted(k for k in card_gone if k in shown and k not in on_cards) if keep_deleted else []
        C.write_if_changed(paths["links"], R.data_js("links", device, dict(
            {"device": device, "cards": links["cards"]}, **({"gone": kept_gone} if kept_gone else {}))))
    C.write_if_changed(out / "INDEX.html", R.render_index(device, [device] + other_devices(archive_root, device)))
    C.atomic_write_text(paths["ocr"], json.dumps(ocr_cache, ensure_ascii=False))
    kanban_state["removed_rounds"] = removed_later
    _save(paths, render_key, out, state, search, settings, kanban_state)
    failed += k_failed
    log(f"[{device}] chats={len(chats)} cards={n_cards} updated={updated + k_written} renamed={renamed} "
        f"failed={failed} removed={removed + k_removed} ({time.time() - t_start:.1f}s) -> {out / 'INDEX.html'}")
    return 0 if not failed else 3


def cleanup(contents: Path, media_dir: Path, state: dict, made: set, adopted: set, legacy_too: bool,
            pages: bool = True) -> int:
    """Delete pages no chat uses any more, and screenshot copies this tool made that no kept chat uses.

    made: copies known to be this tool's. Any other file in the media folder (the user's own
    pictures, sync conflict copies) is never deleted. adopted: pre-release copies a chat took over in
    this run; they go only while the pre-release state file is there, after a run in which every chat
    was rebuilt without errors, so a chat that failed to export never loses its screenshots.
    """
    legacy_too = legacy_too and (contents / LEGACY_STATE).is_file()
    removed = 0
    keep = {v.get("file") for v in state.values()}
    for p in contents.glob("*.html") if pages else ():
        if p.name not in keep and PAGE_RE.match(p.name):
            p.unlink(missing_ok=True)
            removed += 1
    unused = (made | (adopted if legacy_too else set())) - media_names(state.values())
    for name in sorted(unused):
        p = media_dir / name
        if (MEDIA_RE.match(name) or name in adopted) and (p.is_file() or C.is_link(p)):
            p.unlink(missing_ok=True)
            removed += 1
    if legacy_too:
        (media_dir / ".ocr-cache.json").unlink(missing_ok=True)
        (contents / LEGACY_STATE).unlink()
    return removed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Make read-only HTML copies of this device's Hermes chats.")
    ap.add_argument("--full", action="store_true", help="rebuild every page")
    ap.add_argument("--quiet", action="store_true", help="only write to the log file")
    ap.add_argument("--hermes-home", help="Hermes home folder (default: auto-detect)")
    ap.add_argument("--state-dir", help=argparse.SUPPRESS)  # tests: settings/state/log somewhere else
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
