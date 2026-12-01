"""Read Hermes Kanban boards and write one read-only page per card. Standard library only.

Boards are the default board, <Hermes home>/kanban.db, and every
<Hermes home>/kanban/boards/<slug>/kanban.db that Hermes itself lists as a board (the folder
has a board.json that is not marked archived). Each database is opened through a read-only
SQLite URI inside one read transaction, so a board's cards, comments and runs come from one
snapshot. Nothing is ever written to a board, and its database file is never copied.

Card text is untrusted and may contain keys: every string goes through Hermes's own
redact_sensitive_text (in this Python when it can load it, otherwise in the Python Hermes ships
with, one child process per run) and then the logbook's mask_secrets before anything is written.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import logbook_common as C
import logbook_links as LN
import logbook_render as R

# Hermes's column order (hermes_cli/kanban_workflow.py); "archived" is shown only on request.
STATUSES = ("triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done")
ARCHIVED = "archived"
# Heartbeats arrive every few minutes while a worker runs and tell the reader nothing.
SKIPPED_EVENT_KINDS = {"heartbeat"}
SUMMARY_MAX = 160
SEARCH_CAPS = {"body": 12000, "comments": 12000}
SLUG_MAX = 50
BOARD_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")  # Hermes's own rule for board folder names
BOARD_DIR_RE = re.compile(r"^_?[a-z0-9][a-z0-9_-]{0,63}$")
CARD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.html$")
# Hermes's own Python: <Hermes home>/tools/python-<version>[+<build>]-<platform>/ (changes with updates).
HERMES_PYTHON_RE = re.compile(r"^python-(\d+(?:\.\d+)*)(?:\+(\d+))?")
CHILD_TIMEOUT = 120  # seconds for one batch of every card string
STATUS_TIMEOUT = 15  # seconds for the one-string check in setup_device.py --status
# Only what Python needs to start and find the home folder; no keys or tokens reach the child.
CHILD_ENV_KEEP = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "HOME",
                  "USERPROFILE")
# Runs in Hermes's Python with -I, argv = [Hermes's source, this scripts folder]: texts as a JSON list
# on stdin, {text: redacted} on stdout, for each text and for its later_forms(). Hermes's print() and
# sys.stdout output goes to stderr; anything else on stdout fails the JSON check. A failure reports
# only an exception type.
CHILD_CODE = """
import json, sys
out, sys.stdout = sys.stdout.buffer, sys.stderr
sys.path += sys.argv[1:3]
try:
    from agent.redact import redact_sensitive_text
    import logbook_kanban as K
except Exception as e:
    sys.stderr.write("\\nlogbook-child: import failed: " + type(e).__name__ + "\\n")
    sys.exit(3)
texts = json.loads(sys.stdin.buffer.read().decode("utf-8"))
done = {}
try:
    for t in texts:
        done[t] = h = redact_sensitive_text(t, force=True)
        for later in (K.later_forms(h) if isinstance(h, str) else ()):
            if later and later not in done:
                done[later] = redact_sensitive_text(later, force=True)
except Exception as e:
    sys.stderr.write("\\nlogbook-child: redaction failed: " + type(e).__name__ + "\\n")
    sys.exit(4)
out.write(json.dumps(done, ensure_ascii=True).encode("ascii"))
"""
CHILD_ERROR_RE = re.compile(r"logbook-child: ((?:import|redaction) failed: \w+)")

# (table, columns read, sort order). Columns a board lacks are read as NULL.
TABLES = (
    ("tasks", ("id", "title", "status", "assignee", "created_at", "completed_at", "body", "result"),
     ("created_at", "id")),
    ("task_links", ("parent_id", "child_id"), ("parent_id", "child_id")),
    ("task_comments", ("id", "task_id", "author", "body", "created_at"), ("created_at", "id")),
    ("task_runs", ("id", "task_id", "profile", "status", "outcome", "summary", "started_at", "ended_at"),
     ("started_at", "id")),
    ("task_events", ("id", "task_id", "kind", "created_at"), ("created_at", "id")),
)
# Read in the same snapshot for logbook_links, never logged as missing: they only add links between cards
# and chats, and an older Hermes lacks some of them. kanban_notify_subs.chat_id is a chat ID only for chats
# started in Hermes itself (a gateway's subscription holds that platform's chat number).
LINK_TABLES = (
    ("tasks", ("id", "created_by", "created_at"), ("id",)),
    ("task_runs", ("task_id", "profile", "started_at", "ended_at", "metadata"), ("started_at", "id")),
    ("kanban_notify_subs", ("task_id", "chat_id", "created_at"), ("created_at",)),
)


class BoardError(Exception):
    pass


def display_name(slug: str) -> str:
    """Hermes's fallback board name: 'atm10-server' -> 'Atm10 Server'."""
    return " ".join(part.capitalize() for part in slug.replace("_", "-").split("-") if part) or slug


def _board_meta(folder: Path):
    """board.json as a dict, {} when unreadable, None when missing (then the folder is not a board)."""
    p = folder / "board.json"
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def find_boards(root: Path) -> list:
    """[{"slug", "name", "db"}] for the default board and every live named board.

    A board whose kanban.db is missing or not a file is listed too (a named one only with its
    board.json): read_board() then fails, so export() keeps its pages instead of deleting them.
    """
    boards_root = root / "kanban" / "boards"
    found = [{"slug": "default", "name": (_board_meta(boards_root / "default") or {}).get("name"),
              "db": root / "kanban.db"}]
    try:
        folders = sorted(boards_root.iterdir(), key=lambda p: p.name)
    except OSError:
        folders = []
    for d in folders:
        if d.name == "default" or not BOARD_SLUG_RE.match(d.name) or not d.is_dir():
            continue
        meta = _board_meta(d)
        if meta is None or meta.get("archived"):
            continue
        found.append({"slug": d.name, "name": meta.get("name"), "db": d / "kanban.db"})
    for b in found:
        if not isinstance(b["name"], str) or not b["name"].strip():
            b["name"] = display_name(b["slug"])
    return found


def _fetch(con, table: str, cols: tuple, order: tuple, missing: list) -> list:
    have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    if not have:
        missing.append(f"table {table}")
        return []
    missing += [f"{table}.{c}" for c in cols if c not in have]
    select = ", ".join(f'"{c}"' if c in have else f'NULL AS "{c}"' for c in cols)
    order_by = ", ".join(f'"{c}"' for c in order if c in have)
    sql = f'SELECT {select} FROM "{table}"' + (f" ORDER BY {order_by}" if order_by else "")  # noqa: S608 - fixed names
    return [dict(r) for r in con.execute(sql)]


def read_board(db: Path, links: dict | None = None) -> tuple:
    """({table: rows}, [missing tables and columns]) from one read-only snapshot of a board.

    links, when given, gets the LINK_TABLES rows of the same snapshot and, under "missing", the link tables
    and columns this board lacks; a failure there leaves it empty.
    """
    if not db.is_file():
        raise OSError(f"{db.name} is missing or not a file")
    con = C.open_db_readonly(db, timeout=10, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        missing, rows = [], {}
        con.execute("BEGIN")
        try:
            for table, cols, order in TABLES:
                rows[table] = _fetch(con, table, cols, order, missing)
                if table == "tasks" and ("table tasks" in missing or "tasks.id" in missing):
                    raise BoardError("no tasks table with an id column")
            if links is not None:
                lacks = []
                try:
                    found = {table: _fetch(con, table, cols, order, lacks) for table, cols, order in LINK_TABLES}
                    found["missing"] = lacks
                except sqlite3.Error:
                    found = {}
                links.update(found)
        finally:
            con.execute("COMMIT")
    finally:
        con.close()
    return rows, missing


def _same_path(a, b) -> bool:
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(a)))) == os.path.normcase(os.path.abspath(str(b)))


def census(root: Path):
    """Every card and run Hermes keeps under this Hermes home, read read-only, for telling which bot chats
    belong to cards deleted in Hermes.

    Reads the default board, every named board, and every archived board in kanban/boards/_archived/
    (an archived board's own folder then holds only a board.json marked archived, which is skipped).
    Returns {"slugs": live boards read, "tasks": {card key: {"title", "c"}}, "runs": [(card key, run)]
    (each run with "profile", "start", "end" and "ws", the chat it names),
    "first", "last": the start times of the earliest and newest run that names its chat}. Titles get
    the logbook's own mask, as chat titles do; archived boards' cards are keyed "_archived/<folder>/<id>".

    None when that cannot be told for sure: HERMES_KANBAN_HOME or HERMES_KANBAN_DB points at boards
    other than these, a board (or the default board's kanban.db) is missing or unreadable, a board lacks
    its runs (with their metadata and end) or subscriptions, or no run names its chat (an older Hermes,
    or a board Hermes no longer uses).
    """
    home = os.environ.get("HERMES_KANBAN_HOME", "").strip()
    if home and not _same_path(home, root):
        return None
    boards = [("default", root / "kanban.db")]
    folder = root / "kanban" / "boards"
    try:
        names = sorted(p.name for p in folder.iterdir())
    except OSError:
        names = []
    for name in names:
        d = folder / name
        if name == "_archived":
            try:
                kept = sorted(p for p in d.iterdir() if p.is_dir() and os.path.lexists(p / "kanban.db"))
            except OSError:
                return None
            boards += [(f"_archived/{p.name}", p / "kanban.db") for p in kept]
        elif name != "default" and BOARD_SLUG_RE.match(name) and (d / "board.json").is_file():
            if not os.path.lexists(d / "kanban.db") and (_board_meta(d) or {}).get("archived"):
                continue  # Hermes moved this board to _archived and left this marker
            boards.append((name, d / "kanban.db"))
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pinned and not any(_same_path(pinned, db) for _, db in boards):
        return None
    tasks, runs = {}, []
    for slug, db in boards:
        found = {}
        try:
            rows, _ = read_board(db, found)
        except (BoardError, sqlite3.Error, OSError):
            return None
        lacks = found.get("missing")
        if lacks is None or {"table task_runs", "task_runs.metadata", "task_runs.ended_at",
                             "table kanban_notify_subs"} & set(lacks):
            return None
        for t in rows["tasks"]:
            if t.get("id") is not None:
                tasks[f"{slug}/{text(t['id'])}"] = {"title": C.mask_secrets(one_line(t.get("title"))),
                                                   "c": epoch(t.get("created_at"))}
        runs += [(f"{slug}/{text(r.get('task_id'))}",
                  {"profile": one_line(r.get("profile")), "start": epoch(r.get("started_at")),
                   "end": epoch(r.get("ended_at")), "ws": worker_session(r.get("metadata"))})
                 for r in found.get("task_runs") or () if r.get("task_id") is not None]
    named = [r["start"] for _, r in runs if r["ws"] and r["start"] is not None]
    if not named:
        return None
    return {"slugs": {slug for slug, _ in boards if not slug.startswith("_archived/")}, "tasks": tasks,
            "runs": runs, "first": min(named), "last": max(named)}


def hermes_python(root: Path):
    """The newest Python Hermes ships under <Hermes home>/tools/, or None.

    Looked up on every run and never saved: the folder name carries the version, so it changes
    when Hermes updates.
    """
    found = []
    try:
        folders = list((root / "tools").iterdir())
    except OSError:
        return None
    for d in folders:
        m = HERMES_PYTHON_RE.match(d.name)
        exe = d / "python.exe" if C.IS_WINDOWS else d / "bin" / "python3"
        try:
            if not (m and exe.is_file()):
                continue
        except OSError:  # Python 3.9's is_file() raises for a folder it may not read
            continue
        # Numeric, so 3.10 sorts after 3.9.
        found.append(((tuple(int(x) for x in m.group(1).split(".")), int(m.group(2) or 0), d.name), exe))
    return max(found, key=lambda f: f[0])[1] if found else None


class ChildRedactor:
    """Hermes's redaction run by Hermes's own Python, for a Python that cannot import it.

    prefetch() redacts every string, and the forms export() later builds from it, in one child
    process; calls then look the result up. Any other string (dates, file names) is returned as it
    is, and the logbook's own check still runs on it.
    """

    def __init__(self, python: Path, root: Path, timeout: float = CHILD_TIMEOUT):
        self.python, self.root, self.timeout = python, root, timeout
        self.done = {}
        self.error = ""

    def prefetch(self, texts) -> bool:
        """Redact texts in one child process. False (reason in self.error) when anything goes wrong."""
        texts = sorted({t for t in texts if isinstance(t, str) and t})
        if not texts:
            return True
        env = {k: os.environ.get(k) for k in CHILD_ENV_KEEP if os.environ.get(k)}
        env["HERMES_HOME"] = str(self.root)  # unset, Hermes reads files in its default home
        cmd = [str(self.python), "-I", "-B", "-c", CHILD_CODE, str(self.root / "hermes-agent"),
               str(Path(__file__).resolve().parent)]
        try:
            r = C.run_hidden(cmd, timeout=self.timeout, input=json.dumps(texts, ensure_ascii=True), env=env)
        except subprocess.TimeoutExpired:
            self.error = f"timed out after {self.timeout:g} s"
            return False
        except OSError as e:
            self.error = f"could not start ({type(e).__name__})"
            return False
        if r.returncode != 0:
            said = [m.group(1) for m in map(CHILD_ERROR_RE.fullmatch, r.stderr.splitlines()) if m]
            self.error = said[-1] if said else f"exit code {r.returncode}"
            return False
        try:
            got = json.loads(r.stdout)
        except ValueError:
            got = None
        if (not isinstance(got, dict) or not all(isinstance(v, str) for v in got.values())
                or not all(t in got for t in texts)):
            self.error = f"unexpected output (not a redacted text for each of {len(texts)} texts)"
            return False
        self.done = got
        return True

    def __call__(self, text: str) -> str:
        return self.done.get(text, text)


def hermes_redactor(root: Path):
    """Hermes's own redact_sensitive_text (forced on): a function, a ChildRedactor, or None when unavailable.

    Chats get it through `hermes sessions export --redact`; cards are read straight from the
    board, so it is called here. In this Python when this is Hermes's own Python, or when Hermes's
    source in <Hermes home>/hermes-agent imports under it; otherwise in the Python Hermes ships with.
    """
    try:
        from agent.redact import redact_sensitive_text
    except Exception:  # noqa: BLE001 - any import failure means "not available"
        src = root / "hermes-agent"
        if not (src / "agent" / "redact.py").is_file():
            return None
        sys.path.append(str(src))  # appended, so Hermes's modules never shadow this skill's or the stdlib's
        try:
            from agent.redact import redact_sensitive_text
        except Exception:  # noqa: BLE001
            sys.path.remove(str(src))
            python = hermes_python(root)
            return ChildRedactor(python, root) if python else None
    return lambda text: redact_sensitive_text(text, force=True)


def redaction_status(root: Path) -> str:
    """Which redaction card text gets, found the same way a run finds it (one tiny child call to test it)."""
    redact = hermes_redactor(root)
    if redact is None:
        return "own only (Hermes's redaction was not found)"
    if isinstance(redact, ChildRedactor):
        folder = redact.python.relative_to(root / "tools").parts[0]
        redact.timeout = STATUS_TIMEOUT
        if not redact.prefetch(["hermes-logbook status check"]):
            return f"own only (Hermes's Python {folder} failed: {redact.error})"
        return f"Hermes's + own (run in Hermes's Python {folder})"
    return "Hermes's + own"


def masker(redact):
    """Function that masks every string in a value: Hermes's redaction first, then the logbook's own check."""
    def one(s: str) -> str:
        if redact and s:
            s = redact(s)
            s = s if isinstance(s, str) else str(s or "")
        return C.mask_secrets(s)

    def tree(obj):
        if isinstance(obj, str):
            return one(obj)
        if isinstance(obj, list):
            return [tree(x) for x in obj]
        if isinstance(obj, dict):
            return {k: tree(v) for k, v in obj.items()}
        return obj
    return tree


def text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def one_line(value) -> str:
    return " ".join(text(value).split())


def epoch(value):
    """Seconds since 1970 from a stored time (Hermes writes integers; other writers may store ISO text)."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        d = dt.datetime.fromisoformat(text(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()


_MD_SEPARATOR_ROW = re.compile(r"^[ \t]*(?:\|[ \t]*)?:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*(?:\|[ \t]*)?$")
_MD_TABLE_ROW = re.compile(r"^[ \t]*\|(.*)$")
_MD_LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+")
_MD_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+")
_MD_LINE_START = re.compile(r"^[ \t]*(?:#{1,6}[ \t]+|>[ \t>]*|[-*_]{3,}[ \t]*$|(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?"
                            r"|(?:```|~~~).*$)")
_MD_INLINE = re.compile(r"`|\*|~~|(?<![A-Za-z0-9])_+|_+(?![A-Za-z0-9])")


def markdown_text(body) -> str:
    """Body as one line of plain text, Markdown dropped.

    List items, paragraphs (after a blank line) and the text after a heading are joined by "; ",
    any other line break by a space. No "; " follows text that ends in . : ; ! or ?.
    """
    s = text(body)
    # Links keep their visible text; separator rows, line-start markup and inline emphasis or code
    # markers are dropped; table rows keep their cells. HTML stays as text (the page escapes it).
    s = re.sub(r"!?\[\[(?:[^\]|]{0,200}\|)?([^\]]{0,200})\]\]", r"\1", s)
    s = re.sub(r"!?\[([^\]]{0,500})\]\([^)]{0,2000}\)", r"\1", s)
    out = ""
    blank = after_heading = False
    for line in s.split("\n"):
        if not line.strip():
            blank = True
            continue
        if _MD_SEPARATOR_ROW.match(line):
            continue
        item = bool(_MD_LIST_ITEM.match(line))
        heading = bool(_MD_HEADING.match(line))
        row = _MD_TABLE_ROW.match(line)
        if row:
            line = row.group(1).rstrip(" \t").rstrip("|").replace("|", " ")
        line = " ".join(_MD_INLINE.sub("", _MD_LINE_START.sub("", line, count=1)).split())
        if not line:
            continue  # a code fence or rule: not a paragraph break either
        if out:
            joined = blank or ((item or after_heading) and not row)
            out += ("; " if joined and out[-1] not in ".:;!?" else " ") + line
        else:
            out = line
        blank, after_heading = False, heading
    return out


def plain_summary(body, mask) -> str:
    """Body as one line of plain text, cut near SUMMARY_MAX characters, with "..." only when cut.

    Masked before the cut: a key that dropping Markdown joined up could be cut too short to recognise.
    """
    s = mask(markdown_text(body))
    if len(s) <= SUMMARY_MAX:
        return s
    cut = s[:SUMMARY_MAX]
    if cut.rfind(" ") > SUMMARY_MAX // 2:  # a word boundary, unless the only one would gut the summary
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:.-") + "..."


def dashed(title) -> str:
    """Title in ASCII, case and length kept, every run of other characters turned into "-"."""
    # ASCII only, so a name cannot differ between NFC (Windows) and NFD (macOS) forms.
    t = unicodedata.normalize("NFKD", text(title)).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", t)


def slugify(title) -> str:
    return dashed(title).lower().strip("-")[:SLUG_MAX].strip("-") or "untitled"


def board_dir_name(slug: str) -> str:
    # "con", "lpt0", ... cannot be folder names on Windows.
    return "_" + slug if slug in C.WINDOWS_DEVICES else slug


def card_names(ids: list, shown_ids: dict, titles: dict, bdir: str, taken: set, mask) -> dict:
    """card id -> '<board folder>/<id>-<title slug>.html' (lowercase ASCII, unique on case-insensitive disks).

    Pieces of a key split by spaces, dots or underscores in the title can join up in the slug, so the
    dashed title is masked before it is lowercased and cut (some key rules are case-sensitive).
    """
    base = {i: re.sub(r"[^a-z0-9_]+", "-", shown_ids[i].lower()).strip("-_")[:40].strip("-_") or "card"
            for i in ids}
    clash = {v for v, n in Counter(base.values()).items() if n > 1}
    names = {}
    for i in ids:
        part = base[i] + ("-" + hashlib.sha256(i.encode("utf-8")).hexdigest()[:8] if base[i] in clash else "")
        name = f"{bdir}/{part}-{slugify(mask(dashed(titles[i])))}.html"
        if name in taken:  # never reuse the file name of a kept deleted card
            name = name[:-5] + "-2.html"
        names[i] = name
    return names


def _by_task(rows: list) -> dict:
    out = {}
    for r in rows:
        out.setdefault(text(r.get("task_id")), []).append(r)
    return out


def page_file(names: dict, card_id: str) -> str:
    """A linked card's page name inside its board folder, or "" when that card has no page."""
    return names[card_id].split("/", 1)[1] if card_id in names else ""


def card_data(t: dict, *, tid: str, board: dict, device: str, titles: dict, names: dict, parents: list,
              children: list, comments: list, runs: list, events: list) -> dict:
    """Page data for one card, before masking."""
    def rel(ids):
        return [{"id": i, "t": titles.get(i, i), "f": page_file(names, i)} for i in ids]
    return {
        "kind": "card", "id": tid, "title": titles[tid], "board": board["name"], "boardSlug": board["slug"],
        "device": device, "status": one_line(t.get("status")) or "unknown", "assignee": one_line(t.get("assignee")),
        "created": R.local_time(epoch(t.get("created_at"))),
        "completed": R.local_time(epoch(t.get("completed_at"))),
        "parents": rel(parents), "children": rel(children),
        "body": text(t.get("body")).strip("\n"), "result": text(t.get("result")).strip("\n"),
        "comments": [{"author": one_line(c.get("author")) or "unknown",
                      "ts": R.local_time(epoch(c.get("created_at"))),
                      "text": text(c.get("body")).strip("\n")} for c in comments],
        "runs": [{"id": text(r.get("id")), "profile": one_line(r.get("profile")),
                  "outcome": one_line(r.get("outcome")) or one_line(r.get("status")) or "running",
                  "start": R.local_time(epoch(r.get("started_at"))),
                  "end": R.local_time(epoch(r.get("ended_at"))),
                  "summary": text(r.get("summary")).strip("\n")} for r in runs],
        "events": [{"ts": R.local_time(epoch(e.get("created_at"))), "kind": one_line(e.get("kind"))}
                   for e in events],
        "generator": C.VERSION,
    }


def tile(data: dict, created, file: str, mask) -> dict:
    """What the Boards view shows for one card."""
    return {"id": data["id"], "t": data["title"], "s": plain_summary(data["body"], mask), "st": data["status"],
            "a": data["assignee"], "c": created, "f": file}


def search_entry(data: dict, created, file: str, mask) -> dict:
    """Card text for the INDEX.html search box and scripts/search.py."""
    comments = "\n".join(f"{c['author']}: {c['text']}" for c in data["comments"])
    return {"f": file, "t": data["title"], "s": plain_summary(data["body"], mask), "b": data["board"],
            "st": data["status"], "c": created, "body": data["body"][:SEARCH_CAPS["body"]],
            "cm": comments[:SEARCH_CAPS["comments"]]}


def later_forms(redacted: str) -> tuple:
    """Text export() builds from a card string after masking it once, and masks again.

    The masked string itself (titles and board names are masked twice), the dashed title for a
    page name, and the Markdown-free body for a summary. The child computes these, so Hermes's
    redaction sees them on the child path as it does in-process.
    """
    masked = C.mask_secrets(redacted)
    return masked, dashed(masked), markdown_text(masked)


def batch_texts(read: list, extra=()) -> set:
    """Board names, every text cell of the boards read and extra, in each form export() first masks them."""
    out = set()
    for b, got in read:
        out.add(b["name"])
        for table in (got[0].values() if isinstance(got, tuple) else ()):
            for row in table:
                for v in row.values():
                    if isinstance(v, (str, bytes)):
                        t = text(v)
                        out.update((t, t.strip("\n"), one_line(t)))
    out.update(extra)
    return out


def worker_session(metadata):
    """The chat ID Hermes stamps into a run's metadata JSON (worker_session_id), or None."""
    try:
        meta = json.loads(text(metadata)) if metadata else None
    except (ValueError, RecursionError):
        return None
    sid = meta.get("worker_session_id") if isinstance(meta, dict) else None
    return sid if isinstance(sid, str) and sid.strip() else None


def link_rows(rows: dict, found: dict, mask) -> dict:
    """What logbook_links needs from one board: who made each card and when, runs, links and subscriptions.

    "by" is masked for the pages; "by_raw" is only compared with run profiles and never written.
    """
    tasks = {}
    for t in found.get("tasks") or []:
        if t.get("id") is not None:
            by = one_line(t.get("created_by"))
            tasks[text(t["id"])] = {"by": mask(by) if by else "", "by_raw": by, "c": epoch(t.get("created_at"))}
    runs = [{"task": text(r.get("task_id")), "profile": one_line(r.get("profile")), "start": epoch(r.get("started_at")),
             "end": epoch(r.get("ended_at")), "ws": worker_session(r.get("metadata"))}
            for r in found.get("task_runs") or [] if r.get("task_id") is not None]
    links = [(text(k.get("parent_id")), text(k.get("child_id"))) for k in rows.get("task_links") or []]
    notify = [(text(n.get("task_id")), text(n.get("chat_id")).strip()) for n in found.get("kanban_notify_subs") or []
              if n.get("task_id") is not None and n.get("chat_id") is not None]
    return {"tasks": tasks, "runs": runs, "links": links, "notify": notify}


def export(root: Path, cards_dir: Path, *, device: str, prev: dict, prev_boards: dict, old_search: dict,
           keep_deleted: bool, redact, log, noted: dict, stale=None, delete: bool = True, sections=None) -> dict:
    """Write a page for every new or changed card under cards_dir and return the new state.

    prev holds last run's entries ("<board>/<card id>" -> {"file", "fp", "tile"}); an entry whose
    "fp" is None is rebuilt. A board that cannot be read keeps its old pages (its whole folder)
    until it can. delete=False deletes no page, for a run whose state could not be read.
    stale(hermes) says whether every card must be rebuilt, given whether Hermes's redaction runs;
    it is asked once Hermes's Python has run. "hermes_redaction" in the result says whether it ran.
    "links" in the result holds link_rows() of each board read in this run. sections(cards, links), given
    the new card entries and those rows, returns {card key: links section} for the pages written here
    (logbook_links.sections); an entry's "lk" names the section its page holds.
    """
    cards, boards, search, notes, links = {}, {}, {}, {}, {}
    written = failed = 0
    seen, unread_dirs, pending = set(), set(), []

    def keep_board(slug):
        unread_dirs.add(board_dir_name(slug))
        for k, e in prev.items():
            if k.split("/", 1)[0] == slug:
                cards[k] = e
                if k in old_search:
                    search[k] = old_search[k]
        if slug in prev_boards:
            boards[slug] = prev_boards[slug]

    def note(slug, missing):
        notes[slug] = missing
        if missing and missing != noted.get(slug):
            log(f"  board {slug}: older or newer Kanban layout, archived without: {', '.join(missing)}")

    read, link_data = [], {}  # every board first, so Hermes's Python is started once per run, not once per board
    for b in find_boards(root):
        if (not b["db"].is_file() and not any(k.split("/", 1)[0] == b["slug"] for k in prev)
                and not os.path.lexists(cards_dir / board_dir_name(b["slug"]))):
            continue  # no database and no pages from it: not a board yet
        link_data[b["slug"]] = {}
        try:
            read.append((b, read_board(b["db"], link_data[b["slug"]])))
        except (BoardError, sqlite3.Error, OSError) as e:
            read.append((b, e))
    makers = {one_line(t.get("created_by")) for d in link_data.values() for t in d.get("tasks") or []} - {""}
    if isinstance(redact, ChildRedactor) and not redact.prefetch(batch_texts(read, makers)):
        log(f"  Hermes's redaction failed in Hermes's own Python ({redact.error}); "
            "card text is masked by the logbook's own check only")
        redact = None
    mask = masker(redact)
    if stale and stale(redact is not None):
        prev = {k: dict(v, fp=None) for k, v in prev.items()}

    for b, got in read:
        slug = b["slug"]
        if isinstance(got, BoardError):
            note(slug, [str(got)])
            keep_board(slug)
            continue
        if isinstance(got, Exception):
            failed += 1
            log(f"  board {slug}: could not be read ({got}); its pages are kept")
            keep_board(slug)
            continue
        rows, missing = got
        note(slug, missing)
        bdir = board_dir_name(slug)
        tasks = [t for t in rows["tasks"] if t.get("id") is not None]
        ids = [text(t["id"]) for t in tasks]
        id_set = set(ids)
        taken = {e["file"] for k, e in prev.items()
                 if keep_deleted and k.split("/", 1)[0] == slug and k.split("/", 1)[1] not in id_set}
        try:
            board = {"slug": slug, "name": mask(b["name"])}
            shown_ids = {i: mask(i) for i in ids}
            titles = {i: mask(one_line(t.get("title"))) or shown_ids[i] for i, t in zip(ids, tasks)}
            names = card_names(ids, shown_ids, titles, bdir, taken, mask)
            board_links = link_rows(rows, link_data.get(slug) or {}, mask)
        except Exception as e:  # noqa: BLE001 - Hermes's redaction failed: write nothing from this board
            failed += 1
            log(f"  board {slug}: could not be masked ({type(e).__name__}); its pages are kept")
            keep_board(slug)
            continue
        boards[slug] = {"name": board["name"], "dir": bdir}
        links[slug] = board_links
        comments, runs = _by_task(rows["task_comments"]), _by_task(rows["task_runs"])
        events = _by_task([e for e in rows["task_events"] if one_line(e.get("kind")) not in SKIPPED_EVENT_KINDS])
        parents_of, children_of = {}, {}
        for link in rows["task_links"]:
            p, c = text(link.get("parent_id")), text(link.get("child_id"))
            parents_of.setdefault(c, []).append(p)
            children_of.setdefault(p, []).append(c)
        order = {i: (epoch(t.get("created_at")) or 0, i) for i, t in zip(ids, tasks)}

        def by_created(found):
            return sorted(set(found), key=lambda i: order.get(i, (0, i)))

        for tid, t in zip(ids, tasks):
            key = f"{slug}/{tid}"
            seen.add(key)
            parents, children = by_created(parents_of.get(tid, [])), by_created(children_of.get(tid, []))
            parts = dict(comments=comments.get(tid, []), runs=runs.get(tid, []), events=events.get(tid, []))
            linked = [[i, titles.get(i, i), names.get(i)] for i in parents + children]
            fp = hashlib.sha256(json.dumps([t, parts, parents, children, linked, board, device, names[tid]],
                                           sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]
            old = prev.get(key) or {}
            if (old.get("fp") == fp and old.get("file") == names[tid] and old.get("tile") and key in old_search
                    and (cards_dir / names[tid]).is_file()):
                cards[key] = {"fp": fp, "file": names[tid], "tile": old["tile"]}
                cards[key].update((k, old[k]) for k in ("lk", "own") if k in old)
                search[key] = old_search[key]
                continue
            created = epoch(t.get("created_at"))
            try:
                data = mask(card_data(t, tid=tid, board=board, device=device, titles=titles, names=names,
                                      parents=parents, children=children, **parts))
                card_tile = tile(data, created, names[tid], mask)
                entry = search_entry(data, created, names[tid], mask)
            except Exception as e:  # noqa: BLE001 - Hermes's redaction failed: never write this card unredacted
                failed += 1
                log(f"  card {key}: could not be masked ({type(e).__name__}); old page kept")
                if old.get("file") and (cards_dir / old["file"]).is_file():
                    cards[key] = dict(old, fp=None)
                    if key in old_search:
                        search[key] = old_search[key]
                continue
            # Page names, the board folder and the device name are link targets; one that only looks
            # like a key (a board folder "sk-hynix-memory-...") must stay, or its link breaks.
            data["boardSlug"], data["device"] = slug, device
            for side, linked_ids in (("parents", parents), ("children", children)):
                for link, i in zip(data[side], linked_ids):
                    link["f"] = page_file(names, i)
            pending.append((key, bdir, data, old))
            cards[key] = {"fp": fp, "file": names[tid], "tile": card_tile}
            if "own" in old:
                cards[key]["own"] = old["own"]
            search[key] = entry

    for k, e in prev.items():  # cards deleted in Hermes, or whose board is gone
        if k in cards or k in seen or not keep_deleted or not (cards_dir / e.get("file", "")).is_file():
            continue
        cards[k] = dict(e, deleted=True)
        if k in old_search:
            search[k] = old_search[k]
        slug = k.split("/", 1)[0]
        if slug not in boards and slug in prev_boards:
            boards[slug] = prev_boards[slug]

    # Pages are written once every card is known, so each gets its links section (sections(), which may
    # name any card) in the same write.
    made = None
    if sections is not None:
        try:
            made = sections(cards, links)
        except Exception as e:  # noqa: BLE001 - links are extra: the cards are still archived
            log("  " + LN.NOT_UPDATED.format(type(e).__name__))
    for key, bdir, data, old in pending:
        if made is not None:
            section = made.get(key)
        else:  # the section an earlier run made and masked
            section = LN.page_section(cards_dir / old["file"]) if old.get("lk") and old.get("file") else None
        if section:
            data["links"] = section
        if not (cards_dir / bdir).is_dir():  # one level at a time: a vanished archive folder is never made again
            cards_dir.mkdir(exist_ok=True)
            (cards_dir / bdir).mkdir(exist_ok=True)
        written += C.write_if_changed(cards_dir / cards[key]["file"], R.render_card_page(data))
        cards[key]["lk"] = LN.section_key(section)
    boards = {s: v for s, v in boards.items() if v}
    removed = cleanup(cards_dir, {e["file"] for e in cards.values()}, unread_dirs) if delete else 0
    return {"cards": cards, "boards": boards, "search": search, "notes": notes, "written": written,
            "failed": failed, "removed": removed, "hermes_redaction": redact is not None, "links": links}


def boards_data(cards: dict, boards: dict) -> list:
    """Board list for the Boards view: default first, one column per status, empty columns included."""
    out = []
    for slug in sorted(boards, key=lambda s: (s != "default", s)):
        tiles = [dict(e["tile"], **{"del": bool(e.get("deleted"))}) for k, e in cards.items()
                 if k.split("/", 1)[0] == slug and e.get("tile")]
        extra = sorted({t["st"] for t in tiles} - set(STATUSES) - {ARCHIVED})
        out.append({"slug": slug, "name": boards[slug]["name"], "dir": boards[slug]["dir"],
                    "cols": list(STATUSES) + extra, "cards": tiles})
    return out


def cleanup(cards_dir: Path, keep: set, skip_dirs=()) -> int:
    """Delete card pages no card uses any more (only names this tool makes), then empty board folders.

    A board folder that is a link, or is in skip_dirs (boards that could not be read), is left as it is.
    """
    removed = 0
    if not cards_dir.is_dir():
        return 0
    for d in cards_dir.iterdir():
        if not d.is_dir() or not BOARD_DIR_RE.match(d.name) or C.is_link(d) or d.name in skip_dirs:
            continue
        for p in d.glob("*.html"):
            if f"{d.name}/{p.name}" not in keep and CARD_RE.match(p.name):
                p.unlink(missing_ok=True)
                removed += 1
        try:
            d.rmdir()  # only empty folders go
        except OSError:
            pass
    try:
        cards_dir.rmdir()
    except OSError:
        pass
    return removed
