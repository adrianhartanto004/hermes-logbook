"""A made-up Hermes home for the tests and tools/make_example.py: chat databases, Kanban boards and a
fake `hermes` command. Nothing here reads a real Hermes home.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "hermes-logbook" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

T0 = 1767268800.0  # 2026-01-01 12:00:00 UTC, a made-up start time (same date in most time zones)


def msg(role, content="", t=0.0, **extra):
    m = {"role": role, "content": content, "timestamp": T0 + t, "active": 1, "compacted": 0,
         "display_kind": None, "display_metadata": None, "tool_calls": None, "tool_name": None,
         "reasoning": None}
    m.update(extra)
    return m


def tool_call(name, args, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


FAKE_HERMES = r'''
import json, sys
from pathlib import Path
a = sys.argv[1:]
profile = a[a.index("-p") + 1]
assert a[a.index("-p") + 2:a.index("-p") + 4] == ["sessions", "export"], a
dest = Path(a[a.index("export") + 1])
fmt = a[a.index("--format") + 1]
sid = a[a.index("--session-id") + 1]
assert "--redact" in a, "the archive must always ask Hermes to redact"
home = Path(__file__).resolve().parent
src = home / "fake-exports" / profile / f"{sid}.json"
if not src.is_file():
    print("Session not found", file=sys.stderr); sys.exit(1)
data = json.loads(src.read_text(encoding="utf-8"))
if fmt == "jsonl":
    if data.get("_broken"):
        dest.write_text("not json\n", encoding="utf-8")
    else:
        dest.write_text(json.dumps(data) + "\n", encoding="utf-8")
elif fmt == "html":
    dest.write_text(data.get("_html") or "<html><head><title>basic</title></head><body>basic view</body></html>",
                    encoding="utf-8")
print("Exported 1 session")
'''


# Snapshot of the Kanban tables in Hermes's hermes_cli/kanban_db.py (SCHEMA_SQL, November 2026),
# without the attachment tables, which the logbook does not read.
KANBAN_SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT, status TEXT NOT NULL,
    priority INTEGER DEFAULT 0, created_by TEXT, created_at INTEGER NOT NULL, started_at INTEGER,
    completed_at INTEGER, workspace_kind TEXT NOT NULL DEFAULT 'scratch', workspace_path TEXT,
    branch_name TEXT, project_id TEXT, claim_lock TEXT, claim_expires INTEGER, tenant TEXT, result TEXT,
    idempotency_key TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0, worker_pid INTEGER,
    worker_started_at INTEGER, last_failure_error TEXT, max_runtime_seconds INTEGER, last_heartbeat_at INTEGER,
    current_run_id INTEGER, workflow_template_id TEXT, current_step_key TEXT, skills TEXT, model_override TEXT,
    provider_override TEXT, reasoning_effort TEXT, max_retries INTEGER, goal_mode INTEGER NOT NULL DEFAULT 0,
    goal_max_turns INTEGER, session_id TEXT, block_kind TEXT, block_recurrences INTEGER NOT NULL DEFAULT 0);
CREATE TABLE task_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL, PRIMARY KEY (parent_id, child_id));
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL,
    created_at INTEGER NOT NULL);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL, payload TEXT,
    created_at INTEGER NOT NULL);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, profile TEXT, step_key TEXT, status TEXT NOT NULL,
    claim_lock TEXT, claim_expires INTEGER, worker_pid INTEGER, worker_started_at INTEGER,
    max_runtime_seconds INTEGER, last_heartbeat_at INTEGER, started_at INTEGER NOT NULL, ended_at INTEGER,
    outcome TEXT, summary TEXT, metadata TEXT, error TEXT);
CREATE TABLE kanban_notify_subs (
    task_id TEXT NOT NULL, platform TEXT NOT NULL, chat_id TEXT NOT NULL, thread_id TEXT NOT NULL DEFAULT '',
    user_id TEXT, user_id_alt TEXT, chat_type TEXT, notifier_profile TEXT, delivery_mode TEXT NOT NULL DEFAULT 'notify',
    delivery_metadata TEXT, created_at INTEGER NOT NULL, last_event_id INTEGER NOT NULL DEFAULT 0);
"""


class FakeBoard:
    """A made-up Kanban board database (times are seconds after T0)."""

    def __init__(self, db: Path, schema: str = KANBAN_SCHEMA):
        self.db = db
        db.parent.mkdir(parents=True, exist_ok=True)
        self.sql(schema, script=True)

    def sql(self, statement, args=(), script=False):
        con = sqlite3.connect(self.db)
        try:
            if script:
                con.executescript(statement)
            else:
                con.execute(statement, args)
            con.commit()
        finally:
            con.close()

    def card(self, tid, title, status="todo", t=0.0, body=None, assignee=None, completed=None, result=None,
             created_by=None):
        self.sql("insert into tasks (id, title, status, created_at, body, assignee, completed_at, result, created_by) "
                 "values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (tid, title, status, int(T0 + t), body, assignee,
                  None if completed is None else int(T0 + completed), result, created_by))

    def link(self, parent, child):
        self.sql("insert into task_links values (?, ?)", (parent, child))

    def comment(self, tid, author, body, t=0.0):
        self.sql("insert into task_comments (task_id, author, body, created_at) values (?, ?, ?, ?)",
                 (tid, author, body, int(T0 + t)))

    def run(self, tid, profile, outcome, summary, start=0.0, end=None, status="done", metadata=None):
        """metadata: a dict stored as JSON (Hermes puts the bot chat's ID there), or text stored as it is."""
        meta = json.dumps(metadata) if isinstance(metadata, dict) else metadata
        self.sql("insert into task_runs (task_id, profile, status, started_at, ended_at, outcome, summary, metadata) "
                 "values (?, ?, ?, ?, ?, ?, ?, ?)",
                 (tid, profile, status, int(T0 + start), None if end is None else int(T0 + end), outcome, summary,
                  meta))

    def notify(self, tid, chat_id, t=0.0, platform="desktop"):
        """The subscription Hermes adds for the chat that made a card, so it can report back there."""
        self.sql("insert into kanban_notify_subs (task_id, platform, chat_id, created_at) values (?, ?, ?, ?)",
                 (tid, platform, chat_id, int(T0 + t)))

    def event(self, tid, kind, t=0.0):
        self.sql("insert into task_events (task_id, kind, created_at) values (?, ?, ?)", (tid, kind, int(T0 + t)))

    def update(self, tid, **cols):
        for k, v in cols.items():
            self.sql(f"update tasks set {k} = ? where id = ?", (v, tid))  # noqa: S608 - test code

    def delete(self, tid):
        self.sql("delete from tasks where id = ?", (tid,))
        self.sql("delete from task_links where parent_id = ? or child_id = ?", (tid, tid))


class FakeHermes:
    """A temporary Hermes home with chat databases, Kanban boards and a fake `hermes` command."""

    # Stands in for what hermes_redactor() returns during runs (a function or a ChildRedactor);
    # None means "Hermes's redaction not loadable".
    redactor = None

    def __init__(self, prefix="logbook-test-"):
        self.tmp = tempfile.TemporaryDirectory(prefix=prefix)
        base = Path(self.tmp.name)
        self.root = base / "hermes-home"
        self.archive = base / "archive"
        self.root.mkdir()
        self.archive.mkdir()
        (self.root / "fake_hermes.py").write_text(FAKE_HERMES, encoding="utf-8")
        self.chats = {}

    def board(self, slug="default", name=None, schema=KANBAN_SCHEMA, **meta) -> FakeBoard:
        """The default board (<home>/kanban.db) or a named one with its board.json, as Hermes lays them out."""
        folder = self.root / "kanban" / "boards" / slug
        if slug != "default" or name:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "board.json").write_text(json.dumps(dict(meta, name=name or slug)), encoding="utf-8")
        return FakeBoard(self.root / "kanban.db" if slug == "default" else folder / "kanban.db", schema)

    def close(self):
        self.tmp.cleanup()

    def home(self, profile="default") -> Path:
        return self.root if profile == "default" else self.root / "profiles" / profile

    def add(self, chat: dict, profile="default", message_count=None, **cols):
        home = self.home(profile)
        home.mkdir(parents=True, exist_ok=True)
        db = home / "state.db"
        con = sqlite3.connect(db)
        con.execute("create table if not exists sessions (id text primary key, title text, source text, "
                    "started_at real, last_activity_at real, ended_at real, message_count integer, "
                    "transcript_revision integer, hidden integer, archived integer, parent_session_id text)")
        row = {"id": chat["id"], "title": chat.get("title"), "source": chat.get("source"),
               "started_at": chat.get("started_at"), "last_activity_at": chat.get("last_activity_at"),
               "ended_at": None,
               "message_count": len(chat["messages"]) if message_count is None else message_count,
               "transcript_revision": 1, "hidden": 0, "archived": 0, "parent_session_id": None}
        row.update(cols)
        con.execute("insert or replace into sessions values (:id,:title,:source,:started_at,:last_activity_at,"
                    ":ended_at,:message_count,:transcript_revision,:hidden,:archived,:parent_session_id)", row)
        con.commit()
        con.close()
        exp = self.root / "fake-exports" / profile
        exp.mkdir(parents=True, exist_ok=True)
        (exp / f"{chat['id']}.json").write_text(json.dumps(chat), encoding="utf-8")

    def messages(self, sid, rows, profile="default"):
        """Store message rows [(role, text, seconds after T0)] for a chat in its state.db, as Hermes keeps them."""
        con = sqlite3.connect(self.home(profile) / "state.db")
        con.execute("create table if not exists messages (id integer primary key autoincrement, session_id text, "
                    "role text, content text, timestamp real)")
        con.executemany("insert into messages (session_id, role, content, timestamp) values (?, ?, ?, ?)",
                        [(sid, role, text, T0 + t) for role, text, t in rows])
        con.commit()
        con.close()

    def remove(self, sid, profile="default"):
        con = sqlite3.connect(self.home(profile) / "state.db")
        con.execute("delete from sessions where id = ?", (sid,))
        con.commit()
        con.close()

    def update(self, sid, profile="default", **cols):
        con = sqlite3.connect(self.home(profile) / "state.db")
        for k, v in cols.items():
            con.execute(f"update sessions set {k} = ? where id = ?", (v, sid))  # noqa: S608 - test code
        con.commit()
        con.close()

    def settings(self, device="TestBox", **extra) -> Path:
        s = {"settings_version": 1, "device_name": device, "device_uid": uuid.uuid4().hex,
             "archive_root": str(self.archive), "hermes_command": [sys.executable, str(self.root / "fake_hermes.py")],
             "ocr": False}
        s.update(extra)
        app = self.root / "hermes-logbook"
        app.mkdir(exist_ok=True)
        (app / "settings.json").write_text(json.dumps(s), encoding="utf-8")
        return app / "settings.json"

    def run(self, *extra, env=None) -> int:
        """One archive run. Hermes's board location follows this home, as when the logbook runs beside it;
        env sets (or, with None, unsets) other environment variables for the run."""
        import archive
        import logbook_kanban
        saved = logbook_kanban.hermes_redactor
        changes = {"HERMES_KANBAN_HOME": str(self.root), "HERMES_KANBAN_DB": None, **(env or {})}
        before = {k: os.environ.get(k) for k in changes}
        logbook_kanban.hermes_redactor = lambda root: self.redactor  # never load a real Hermes here
        try:
            for k, v in changes.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            return archive.main(["--hermes-home", str(self.root), "--quiet", *extra])
        finally:
            logbook_kanban.hermes_redactor = saved
            for k, v in before.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
