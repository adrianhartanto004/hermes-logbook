"""Check the logbook's Kanban export against the installed Hermes's own Kanban code.

Builds a throwaway board with Hermes's own functions (hermes_cli.kanban_db) in a temporary
Hermes home, never the real one: cards with comments, a parent/child link, a finished run, a
heartbeat, a second board, and made-up keys in the text fields. Then it runs the logbook
(scripts/archive.py) on that home and reports:

- tables or columns the logbook reads that Hermes no longer has;
- card fields missing from the card pages, the Boards data or the search data;
- any 4-character piece of a made-up key still visible in what the logbook wrote;
- whether the board database changed (it must not).

    python tools/kanban_check.py          # run it with the Python that runs Hermes
    python tools/kanban_check.py --keep   # keep the temporary folder to look at the pages

Run it after every Hermes update. Exit code 0: all good; 1: a problem was found;
2: Hermes's Kanban code could not be loaded. Prints no key values.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import json
import os
import random
import shutil
import sqlite3
import string
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "hermes-logbook" / "scripts"
A = string.ascii_letters + string.digits
UP = string.ascii_uppercase + string.digits


def isolate(base: Path) -> Path:
    """Point Hermes and every home-like folder at base, before any Hermes code is imported."""
    for k in [k for k in os.environ if k.startswith("HERMES_")]:
        del os.environ[k]  # a pinned HERMES_KANBAN_DB or board would lead Hermes back to the real boards
    home = base / "hermes-home"
    for name, path in (("HERMES_HOME", home), ("HERMES_KANBAN_HOME", home), ("HOME", base / "user"),
                       ("USERPROFILE", base / "user"), ("LOCALAPPDATA", base / "local"), ("APPDATA", base / "roaming"),
                       ("XDG_CONFIG_HOME", base / "config"), ("XDG_DATA_HOME", base / "data"),
                       ("XDG_STATE_HOME", base / "state"), ("XDG_CACHE_HOME", base / "cache")):
        path.mkdir(parents=True, exist_ok=True)
        os.environ[name] = str(path)
    return home


def made_up_keys(rnd) -> dict:
    """{where: (text with a key, the key's random part)}. Prefixes are split so the repo holds no key-like text."""
    def r(n, alpha=A):
        return "".join(rnd.choice(alpha) for _ in range(n))
    keys = {}
    for where, template, prefix, body in (
            ("card title", "Rotate {k} today", "sk-" + "proj-", r(48)),
            ("card body", "Use {k} for the deploy.", "ghp" + "_", r(36)),
            ("card result", "Replaced {k}", "github" + "_pat_", r(82, A + "_")),
            ("comment text", "the AWS key is {k}", "AK" + "IA", r(16, UP)),
            ("comment author", "bot {k}", "xoxb" + "-", r(12, string.digits) + "-" + r(24)),
            ("run summary", "Set DB_PASSWORD={k} and restarted", "", r(20, A + "!@#%^&*")),
            ("board name", "Ops {k}", "gl" + "pat-", r(20)),
            ("block reason", "Authorization: Bearer {k}", "", r(40)),
            ("child body", "json: {{\"api_key\": \"{k}\"}}", "", r(30))):
        keys[where] = (template.format(k=prefix + body), body)
    return keys


def visible_pieces(secret: str, text: str) -> int:
    return sum(secret[i:i + 4] in text for i in range(len(secret) - 3))


def strings(obj) -> list:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        return [s for x in obj for s in strings(x)]
    if isinstance(obj, dict):
        return [s for x in obj.values() for s in strings(x)]
    return []


def build_board(kb, keys: dict) -> dict:
    """Cards made with Hermes's own Kanban functions. Returns the ids and database paths."""
    connect = getattr(kb, "connect", None) or importlib.import_module("hermes_cli.kanban_db_connect").connect
    conn = connect(board="default")
    try:
        parent = kb.create_task(conn, title=keys["card title"][0], body=keys["card body"][0] + "\n\n- step one",
                                assignee="worker")
        child = kb.create_task(conn, title="Child card", body=keys["child body"][0], parents=[parent])
        kb.add_comment(conn, parent, keys["comment author"][0], keys["comment text"][0])
        claimed = kb.claim_task(conn, parent)
        try:
            heartbeat = bool(importlib.import_module("hermes_cli.kanban_db_dispatch").heartbeat_worker(conn, parent))
        except (ImportError, AttributeError):
            heartbeat = False
        kb.complete_task(conn, parent, result=keys["card result"][0], summary=keys["run summary"][0],
                         expected_run_id=getattr(claimed, "current_run_id", None), force=claimed is None)
        triage = kb.create_task(conn, title="Needs sorting", triage=True)
        gone = kb.create_task(conn, title="Old idea")
        kb.archive_task(conn, gone)
    finally:
        conn.close()
    kb.create_board("ops", name=keys["board name"][0])
    conn = connect(board="ops")
    try:
        blocked = kb.create_task(conn, title="Waiting on access")
        kb.block_task(conn, blocked, reason=keys["block reason"][0])
    finally:
        conn.close()
    return {"parent": parent, "child": child, "triage": triage, "archived": gone, "blocked": blocked,
            "heartbeat": heartbeat,
            "default_db": Path(kb.kanban_db_path(board="default")), "ops_db": Path(kb.kanban_db_path(board="ops"))}


def schema_gaps(db: Path, tables) -> list:
    import logbook_common as C  # check() puts SCRIPTS on sys.path before calling this
    con = C.open_db_readonly(db)
    try:
        gaps = []
        for table, cols, _ in tables:
            have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
            gaps += [f"table {table}"] if not have else [f"{table}.{c}" for c in cols if c not in have]
        return gaps
    finally:
        con.close()


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="Check the logbook's Kanban export against the installed Hermes.")
    ap.add_argument("--keep", action="store_true", help="keep the temporary folder and print where it is")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    base = Path(tempfile.mkdtemp(prefix="logbook-kanban-check-")).resolve()
    try:
        return check(base)
    finally:
        if args.keep:
            print(f"\nTemporary folder kept: {base}")
        else:
            shutil.rmtree(base, ignore_errors=True)


def check(base: Path) -> int:
    home = isolate(base)
    try:
        kb = importlib.import_module("hermes_cli.kanban_db")
    except Exception as e:  # noqa: BLE001 - any failure means this Python cannot run Hermes's code
        print(f"Hermes's Kanban code (hermes_cli.kanban_db) could not be loaded by this Python:\n  {sys.executable}\n"
              f"  {type(e).__name__}: {e}\nRun this check with the Python that runs Hermes.", file=sys.stderr)
        return 2
    if Path(kb.kanban_home()).resolve() != home.resolve():
        print(f"Stopped: Hermes resolved its Kanban folder to {kb.kanban_home()}, not the temporary one.",
              file=sys.stderr)
        return 2
    try:
        hc = importlib.import_module("hermes_cli")
        version = f"{getattr(hc, '__version__', 'unknown')}, release {getattr(hc, '__release_date__', 'unknown')}"
    except Exception:  # noqa: BLE001 - the version is only shown, never needed
        version = "unknown"
    print(f"Hermes {version} ({Path(kb.__file__).parent.parent})\nPython {sys.version.split()[0]} ({sys.executable})")
    print(f"Temporary Hermes home: {home}\n")

    keys = made_up_keys(random.Random(20261114))
    try:
        made = build_board(kb, keys)
    except Exception as e:  # noqa: BLE001 - Hermes's API changed: report it instead of a traceback
        print(f"PROBLEM  could not build the test board with Hermes's Kanban functions: {type(e).__name__}: {e}")
        return 1

    sys.path.insert(0, str(SCRIPTS))
    import archive
    import logbook_kanban as K
    import logbook_render as R

    problems = []

    def report(ok: bool, what: str, detail: str = "") -> None:
        print(f"{'ok     ' if ok else 'PROBLEM'}  {what}" + (f": {detail}" if detail and not ok else ""))
        if not ok:
            problems.append(what)

    gaps = schema_gaps(made["default_db"], K.TABLES)
    report(not gaps, "every table and column the logbook reads exists in Hermes", ", ".join(gaps))

    # A Hermes home also has a chat database; an empty one is enough here.
    con = sqlite3.connect(home / "state.db")
    con.execute("create table if not exists sessions (id text primary key, message_count integer)")
    con.commit()
    con.close()
    archive_dir = base / "archive"
    archive_dir.mkdir()
    app = home / "hermes-logbook"
    app.mkdir(exist_ok=True)
    (app / "settings.json").write_text(json.dumps({
        "device_name": "CheckBox", "device_uid": "kanban-check", "archive_root": str(archive_dir),
        "hermes_command": [sys.executable, "-c", "raise SystemExit(1)"], "ocr": False}), encoding="utf-8")
    db_hashes = {p: sha256(p) for p in (made["default_db"], made["ops_db"])}
    out = io.StringIO()
    with redirect_stdout(out):
        code = archive.main(["--hermes-home", str(home)])
    report(code == 0, "the logbook run finished without errors", f"exit code {code}\n{out.getvalue()}")
    report(all(sha256(p) == h for p, h in db_hashes.items()), "the board databases are byte-for-byte unchanged")
    state = json.loads((app / "state.json").read_text(encoding="utf-8"))
    report(state.get("hermes_redaction") is True, "Hermes's own redaction ran before the logbook's check",
           "it could not be loaded, so only the logbook's own check ran")
    report("Kanban layout" not in out.getvalue(), "the log reports no missing tables or columns",
           out.getvalue().strip())

    device = archive_dir / "CheckBox"
    data_dir = device / "contents" / "data"
    pages = {}
    for p in (device / "contents" / "cards").rglob("*.html"):
        d = R.page_data_from_html(p.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            pages[d.get("id")] = d
    boards = {b["slug"]: b for b in R.parse_data_js((data_dir / "boards.js").read_text(encoding="utf-8"))["boards"]}
    found = R.parse_data_js((data_dir / "cardsearch.js").read_text(encoding="utf-8"))

    p, c = pages.get(made["parent"]) or {}, pages.get(made["child"]) or {}
    comment = (p.get("comments") or [{}])[0]
    run = (p.get("runs") or [{}])[-1]
    expected = {
        "title": p.get("title"), "board": p.get("board"), "status done": p.get("status") == "done",
        "assignee": p.get("assignee"), "created": p.get("created"), "completed": p.get("completed"),
        "body": p.get("body"), "result": p.get("result"), "child link": [x.get("f") for x in p.get("children") or []],
        "parent link": [x.get("f") for x in c.get("parents") or []],
        "comment author": comment.get("author"), "comment time": comment.get("ts"), "comment text": comment.get("text"),
        "run profile": run.get("profile"), "run outcome": run.get("outcome"), "run start": run.get("start"),
        "run end": run.get("end"), "run summary": run.get("summary"), "events": p.get("events"),
    }
    missing = [k for k, v in expected.items() if not v or v == [None]]
    report(not missing, "card pages show every field", ", ".join(missing))
    kinds = [e.get("kind") for e in p.get("events") or []]
    if made["heartbeat"]:
        report("heartbeat" not in kinds, "heartbeat events are left out", ", ".join(map(str, kinds)))
    else:
        print("skipped  heartbeat events are left out (this Hermes recorded no heartbeat)")

    statuses = {t.get("id"): t.get("st") for b in boards.values() for t in b.get("cards") or []}
    want = {made["parent"]: {"done"}, made["child"]: {"todo", "ready"}, made["triage"]: {"triage"},
            made["archived"]: {"archived"}, made["blocked"]: {"blocked"}}
    wrong = [f"{k} is {statuses.get(k)!r}, expected {' or '.join(sorted(v))}" for k, v in want.items()
             if statuses.get(k) not in v]
    report(sorted(boards) == ["default", "ops"] and not wrong, "Boards data lists both boards and every card's status",
           f"boards {sorted(boards)}; " + "; ".join(wrong))
    report(all(b.get("cols") and b["cols"][:8] == list(K.STATUSES) for b in boards.values()),
           "Boards data has a column for every status, in Hermes's order")
    tile_keys = {"t", "s", "st", "a", "c", "f"}
    report(all(tile_keys <= set(t) for b in boards.values() for t in b.get("cards") or []),
           "every Boards tile has title, summary, status, assignee, created date and page")
    entry = found.get(f"default/{made['parent']}") or {}
    report(bool(entry.get("body") and entry.get("cm")), "search data holds card body and comments")

    # Everything the logbook wrote: the archive folder and its own state and log. Hermes's own files
    # (board.json, kanban.db) hold the keys by design and are not part of the check.
    written = [f for d in (archive_dir, app) for f in d.rglob("*") if f.is_file()]
    content = "\n".join(strings(list(pages.values())) + strings(boards) + strings(found)
                        + strings(state.get("cards")) + strings(state.get("boards")))
    raw = "\n".join(f.name + "\n" + f.read_text(encoding="utf-8", errors="replace") for f in written)
    print()
    leaks = 0
    for where, (_, secret) in keys.items():
        pieces = visible_pieces(secret, content)
        long_piece = any(secret[i:i + 8] in raw for i in range(len(secret) - 7))
        leaks += bool(pieces or long_piece)
        print(f"{'VISIBLE' if pieces or long_piece else 'hidden '}  key in the {where}")
    if leaks:
        problems.append(f"{leaks} made-up keys still show a piece")
    print(f"\n{len(keys)} made-up keys, {leaks} with a visible piece; {len(problems)} problem(s).")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
