"""Links between Kanban cards and chats, for the chat list and the pages. Standard library only.

Each round of work on a card is a Hermes chat of its own (a bot chat, source "kanban"), named after
the card. These rules tie them together, so INDEX.html can show each bot chat inside the chat that
started its card:

- Bot chat to card: the chat named by its run's metadata (worker_session_id); otherwise the run of
  the chat's profile that started at most RUN_WINDOW seconds before the chat did (the closest one).
- Card to the chat that started it: the chat named by the card's notification subscription;
  otherwise, for a card Hermes made, the first chat (not a bot chat) whose message text names the
  card ID, within ORIGIN_WINDOW seconds of the card's creation. A helper chat (source "subagent")
  counts as the chat it works for.
- Card to the card it was made from: task_links, and a card made by a profile during runs of that
  profile on exactly one other card. A card no chat started takes the chat of its nearest such
  ancestor.

Only chats in this device's chat list are linked. Board rows come from logbook_kanban's read of each
board; the default profile's state.db is opened read-only, only for the fallback. A missing table or
column, damaged run metadata or a deleted card only means fewer links, never a failed run.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import deque
from pathlib import Path

import logbook_common as C
import logbook_render as R

BOT, HELPER, ONESHOT = "kanban", "subagent", "oneshot"
RUN_WINDOW = 300  # seconds
ORIGIN_WINDOW = 600  # seconds
CARD_ID_RE = re.compile(r"(?<![0-9A-Za-z])t_[0-9a-f]{8}(?![0-9A-Za-z])")
# Only a card made by Hermes's default profile can come from a chat ("" is a Hermes too old to say who made
# it); one made on the board or by a bot is never looked for in message text.
HERMES_MAKERS = ("", "default")
WINDOWS_PER_QUERY = 50  # keeps each statement small; every query is one pass over the messages
NOT_UPDATED = "links between bot chats, cards and chats not updated ({}); pages keep theirs"
REMOVED = "{} bot chat(s) of cards deleted in Hermes removed with their cards"


def _columns(con, table: str) -> set:
    return {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}


def _open(db: Path):
    try:
        if db and Path(db).is_file():
            con = C.open_db_readonly(db, timeout=10)
            con.text_factory = lambda b: b.decode("utf-8", "replace")
            return con
    except (sqlite3.Error, OSError):
        pass
    return None


def read_sessions(db: Path) -> dict:
    """{chat ID: (source, parent chat ID)} from a state.db opened read-only; {} when it cannot be read."""
    con = _open(db)
    if con is None:
        return {}
    try:
        cols = _columns(con, "sessions")
        if "id" not in cols:
            return {}
        sel = ", ".join(c if c in cols else "NULL" for c in ("id", "source", "parent_session_id"))
        return {str(sid): (str(src or ""), str(par or "")) for sid, src, par in
                con.execute(f"SELECT {sel} FROM sessions") if sid is not None}  # noqa: S608 - fixed names
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def windows(times) -> list:
    """[(start, end)]: ORIGIN_WINDOW seconds on each side of every time, overlapping windows merged."""
    out = []
    for t in sorted(times):
        if out and t - ORIGIN_WINDOW <= out[-1][1]:
            out[-1][1] = t + ORIGIN_WINDOW
        else:
            out.append([t - ORIGIN_WINDOW, t + ORIGIN_WINDOW])
    return [(lo, hi) for lo, hi in out]


def read_mentions(db: Path, card_times: dict, sessions: dict) -> dict:
    """{card ID: (time, chat ID)}: the earliest message naming the card ID within ORIGIN_WINDOW seconds of
    its creation, in a chat that is not a bot chat or a one-off run. card_times: {card ID: [creation times]}.

    Only messages inside the cards' own windows are read; {} when a column is missing or a query fails.
    """
    spans = windows(t for ts in card_times.values() for t in ts)
    con = _open(db) if spans else None
    if con is None:
        return {}
    found = {}
    try:
        if not {"session_id", "content", "timestamp"} <= _columns(con, "messages"):
            return {}
        for i in range(0, len(spans), WINDOWS_PER_QUERY):
            part = spans[i:i + WINDOWS_PER_QUERY]
            rows = con.execute("SELECT session_id, content, timestamp FROM messages WHERE ("  # noqa: S608 - fixed text
                               + " OR ".join(["timestamp BETWEEN ? AND ?"] * len(part))
                               + ") AND content LIKE '%t\\_%' ESCAPE '\\'", [x for span in part for x in span])
            for sid, content, ts in rows:
                src = sessions.get(str(sid), (None,))[0]
                if src is None or src in (BOT, ONESHOT) or not isinstance(ts, (int, float)):
                    continue
                if isinstance(content, bytes):
                    content = content.decode("utf-8", "replace")
                for tid in set(CARD_ID_RE.findall(str(content or ""))):
                    if (any(abs(ts - c) <= ORIGIN_WINDOW for c in card_times.get(tid, ()))
                            and (tid not in found or ts < found[tid][0])):
                        found[tid] = (float(ts), str(sid))
    except sqlite3.Error:
        return {}  # a scan cut short could miss the earliest message
    finally:
        con.close()
    return found


def _bot_cards(runs: list, bots: set, starts: dict) -> dict:
    """{bot chat key: card key}, by run metadata first, then by start time."""
    by_sid = {}
    for k in bots:
        by_sid.setdefault(k.split("/", 1)[1], []).append(k)
    found = {}
    for card, r in runs:
        if not r["ws"]:
            continue
        if r["profile"]:
            key = f"{r['profile']}/{r['ws']}"
        else:  # an older run without a profile: only a chat ID no other profile uses
            same = by_sid.get(r["ws"], [])
            key = same[0] if len(same) == 1 else None
        if key in bots and key not in found:
            found[key] = card
    by_profile = {}
    for card, r in runs:
        if r["start"] is not None and r["profile"]:
            by_profile.setdefault(r["profile"], []).append((r["start"], card))
    for k in sorted(bots - set(found)):
        st = starts.get(k)
        if st is None:
            continue
        gaps = [(st - start, card) for start, card in by_profile.get(k.split("/", 1)[0], ())
                if 0 <= st - start <= RUN_WINDOW]
        if gaps:
            found[k] = min(gaps, key=lambda g: g[0])[1]
    return found


def _parents(boards: dict, tasks: dict, runs: list) -> dict:
    """{card key: [card keys it was made from]}: task_links first, then the card a bot was working on."""
    parents = {}
    for slug, b in boards.items():
        for p, c in b["links"]:
            if p != c:
                parents.setdefault(f"{slug}/{c}", []).append(f"{slug}/{p}")
    by_profile = {}
    for card, r in runs:
        if r["profile"] and r["start"] is not None:
            by_profile.setdefault(r["profile"], []).append((r["start"], r["end"], card))
    for key, t in tasks.items():
        if not t["by_raw"] or t["c"] is None:
            continue
        # Only when the card was made during runs of that profile on exactly one other card (a run not ended
        # yet is still open).
        hits = {card for start, end, card in by_profile.get(t["by_raw"], ())
                if start <= t["c"] and (end is None or t["c"] <= end) and card != key}
        if len(hits) == 1:
            hit = hits.pop()
            if hit not in parents.get(key, []):
                parents.setdefault(key, []).append(hit)
    return parents


def _origin(sid: str, sessions: dict, by_key: dict) -> str:
    """The chat-list key of the default-profile chat sid, or of the chat a helper chat works for, or ""."""
    key, best, seen = f"default/{sid}", "", set()
    while key not in seen:
        seen.add(key)
        c = by_key.get(key)
        if c is not None and c.get("src") not in (BOT, ONESHOT):
            best = key  # the highest chat in the list wins, so a listed helper chat gives way to its parent
        src, par = sessions.get(key.split("/", 1)[1], (None, ""))
        if src is None and c is not None:  # not in state.db (or it could not be read): the chat list says
            src, par = c.get("src"), str(c.get("par") or "").partition("/")[2]
        if src != HELPER or not par:
            break
        key = f"default/{par}"
    return best


def _resolve(key: str, own: dict, parents: dict) -> str:
    """The chat that started a card, or else its nearest ancestor (breadth first, safe against cycles)."""
    seen, todo = set(), deque([key])
    while todo:
        k = todo.popleft()
        if k in seen:
            continue
        seen.add(k)
        if own.get(k):
            return own[k]
        todo.extend(parents.get(k, ()))
    return ""


def _valid_origin(key, by_key: dict) -> bool:
    c = by_key.get(key) if isinstance(key, str) else None
    return c is not None and key.startswith("default/") and c.get("src") not in (BOT, ONESHOT)


def build(boards: dict, cards: dict, chats: list, starts: dict, default_db=None, prev=None) -> dict:
    """The links of one device.

    boards: {board slug: logbook_kanban.link_rows()} for the boards read in this run. cards: the
    card entries of the state ({"<board>/<card id>": {"file", "tile", "own", ...}}). chats: this run's
    chat list (catalog.js entries). starts: {chat key: start time}. default_db: the default profile's
    state.db, or None when that profile is not archived. prev: the "cards" of this device's last
    links.js, kept for cards this run could not read (a deleted card, a board that failed), with the
    chat that started each card itself from its state entry's "own".

    Returns {"cards": {card key: links.js entry}, "own": {card key: the chat that started that card
    itself}, "created": {card key: creation time}, "deleted": {cards kept after Hermes deleted them}}.
    A links.js entry holds "t", "st" and "f" from the card's tile, "origin" (the chat that started it
    or its nearest ancestor), "parent", "chats" (its bot chats by start time) and "by". A card this run
    did not read also takes its bot chats from its state entry's "rounds".
    """
    by_key = {c["k"]: c for c in chats if isinstance(c, dict) and isinstance(c.get("k"), str)}
    bots = {k for k, c in by_key.items() if c.get("src") == BOT}
    runs = sorted(((f"{slug}/{r['task']}", r) for slug, b in boards.items() for r in b["runs"]),
                  key=lambda x: (x[1]["start"] is None, x[1]["start"] or 0))
    tasks = {f"{slug}/{tid}": t for slug, b in boards.items() for tid, t in b["tasks"].items()}
    chat_card = _bot_cards(runs, bots, starts)
    parents = _parents(boards, tasks, runs)

    own = {}
    sessions = read_sessions(default_db) if default_db and boards else {}
    if any(k.startswith("default/") for k in by_key):
        for slug, b in boards.items():
            for tid, chat_id in b["notify"]:
                key = f"{slug}/{tid}"
                if key in tasks and not own.get(key):
                    own[key] = _origin(chat_id, sessions, by_key)
        card_times = {}
        for key, t in tasks.items():
            if not own.get(key) and t["c"] is not None and t["by_raw"] in HERMES_MAKERS:
                card_times.setdefault(key.split("/", 1)[1], []).append(t["c"])
        mentions = read_mentions(default_db, card_times, sessions) if default_db and card_times else {}
        for key, t in tasks.items():
            m = mentions.get(key.split("/", 1)[1])
            if (not own.get(key) and m and t["c"] is not None and t["by_raw"] in HERMES_MAKERS
                    and abs(m[0] - t["c"]) <= ORIGIN_WINDOW):
                own[key] = _origin(m[1], sessions, by_key)

    def order(k):
        return (starts.get(k) if isinstance(starts.get(k), (int, float)) else by_key[k].get("l") or 0, k)

    shown = {k: e for k, e in cards.items()
             if isinstance(e, dict) and isinstance(e.get("file"), str) and isinstance(e.get("tile"), dict)}
    rounds = {}
    for k, card in chat_card.items():
        rounds.setdefault(card, []).append(k)
    out, kept_own = {}, {}
    for key in shown:
        if key in tasks:
            parent = next((p for p in parents.get(key, ()) if p in shown and p != key), "")
            out[key] = {"origin": _resolve(key, own, parents), "parent": parent,
                        "chats": sorted(rounds.get(key, ()), key=order), "by": tasks[key]["by"]}
            kept_own[key] = own.get(key, "")
    claimed = {k for k, card in chat_card.items() if card in out}
    for key in shown:  # a card this run did not read keeps what its last links.js said, checked again
        old = prev.get(key) if isinstance(prev, dict) else None
        old = old if isinstance(old, dict) else {}
        saved_rounds = shown[key].get("rounds") if isinstance(shown[key].get("rounds"), list) else []
        if key in out or not (old or rounds.get(key) or saved_rounds or shown[key].get("deleted")):
            continue
        mine = []
        listed = old.get("chats") if isinstance(old.get("chats"), list) else []
        for k in rounds.get(key, []) + saved_rounds + listed:  # runs left behind by a deleted card still count
            if isinstance(k, str) and k in bots and k not in claimed:
                mine.append(k)
                claimed.add(k)
        origin = old.get("origin") if _valid_origin(old.get("origin"), by_key) else ""
        parent = old.get("parent") if isinstance(old.get("parent"), str) and old.get("parent") in shown else ""
        out[key] = {"origin": origin, "parent": parent, "chats": sorted(mine, key=order),
                    "by": old.get("by") if isinstance(old.get("by"), str) else ""}
        saved = shown[key].get("own")
        if isinstance(saved, str):
            kept_own[key] = saved if _valid_origin(saved, by_key) else ""
        else:  # an entry rebuilt from the data files keeps no "own": a card with a parent took its chat
            kept_own[key] = "" if parent else origin
    created = {}
    for key, entry in out.items():
        tile = shown[key]["tile"]
        entry.update(t=str(tile.get("t") or key.split("/", 1)[-1]), st=str(tile.get("st") or ""),
                     f=shown[key]["file"])
        created[key] = tile["c"] if isinstance(tile.get("c"), (int, float)) else 0
    # Oldest card first: chat pages list them so, and INDEX.html keeps links.js's order.
    out = {k: out[k] for k in sorted(out, key=lambda k: (created[k], k))}
    deleted = {k for k in out if shown[k].get("deleted") is True}
    for k in deleted:
        out[k]["del"] = True
    return {"cards": out, "own": kept_own, "created": created, "deleted": deleted}


def base_title(title) -> tuple:
    """(title without a trailing " #N" or "…", whether it was cut short with "…"), as INDEX.html's baseTitle."""
    t = re.sub(r"\s+#\d+$", "", " ".join(str(title or "").split()))
    cut = t.endswith("\u2026")
    return t.rstrip("\u2026").rstrip(), cut


def deleted_card_rounds(census: dict, sessions: list, prev_cards: dict, removed=()) -> set:
    """Keys of this run's bot chats that belong to cards deleted in Hermes, which keeps their chats.

    census: logbook_kanban.census() of this run. sessions: this run's chats from state.db. prev_cards:
    the card entries of the last state, whose "rounds" are the bot chats each card had then. removed:
    bot chats an earlier run removed this way; they stay removed.

    A bot chat linked to a card on the boards is never one. Otherwise it is one when an earlier run
    linked it to a card that is gone from its board now (a board read in this run), or removed it.
    The title rule covers older chats the logbook never linked: no card with its title was made at or
    before its start (a chat cut short with "..." matches every card whose title starts with it). It
    only judges chats that started within the span of the runs that name their chat, because outside
    it the title may predate Hermes's card titles or the boards may not be the ones Hermes uses.

    A live card's chat can be unlinked and carry another title (a renamed card, "Kanban task <id>"),
    so the title rule also skips a chat that continues a linked one (Hermes starts a new chat, with the
    first as its parent, when it compacts a long worker chat), a chat that started while a run of its
    profile was open (a run that crashed, was killed or still runs names no chat), and a chat whose
    title names a card on the boards.
    """
    bots = {s["key"]: s for s in sessions if s.get("source") == BOT}
    linked = _bot_cards(census["runs"], set(bots), {k: s.get("started_at") for k, s in bots.items()})
    alive = {k for k, card in linked.items() if card in census["tasks"]}
    parent = {s["key"]: f"{s['key'].split('/', 1)[0]}/{s['parent_session_id']}" for s in sessions
              if isinstance(s.get("parent_session_id"), str) and s["parent_session_id"]}
    for k in list(bots):
        up, seen = parent.get(k), {k}
        while up is not None and up not in seen:  # a loop of parents ends here
            if up in alive:
                alive.add(k)
                break
            seen.add(up)
            up = parent.get(up)
    open_runs = [(r["profile"], r["start"], r.get("end")) for _, r in census["runs"]]
    on_boards = {key.rsplit("/", 1)[1] for key in census["tasks"]}
    gone = {k for k in removed if k in bots}
    for key, e in prev_cards.items():
        if isinstance(e, dict) and key.split("/", 1)[0] in census["slugs"] and key not in census["tasks"]:
            gone.update(k for k in e.get("rounds") or () if k in bots)
    cards = [(base_title(t["title"])[0], t["c"]) for t in census["tasks"].values()]
    for k, s in bots.items():
        start = s.get("started_at")
        if (k in gone or k in alive or not isinstance(start, (int, float))
                or not census["first"] <= start <= census["last"]):
            continue
        profile = k.split("/", 1)[0]
        if any((not who or who == profile) and (began is None or began <= start) and (ended is None or start <= ended)
               for who, began, ended in open_runs):
            continue  # a run without a profile or a start could be any of them
        if on_boards & set(CARD_ID_RE.findall(str(s.get("title") or ""))):
            continue
        name, cut = base_title(s.get("title"))
        if name and not any((title == name or (cut and title.startswith(name))) and (c is None or c <= start)
                            for title, c in cards):
            gone.add(k)
    return gone - alive


def _labels(keys: list, by_key: dict) -> dict:
    """{bot chat key: "<profile> <n>"}, counting each profile's rounds on one card in order."""
    n, out = {}, {}
    for k in keys:
        p = by_key[k].get("p") or "bot"
        n[p] = n.get(p, 0) + 1
        out[k] = f"{p} {n[p]}"
    return out


def sections(links: dict, chats: list, starts: dict) -> tuple:
    """({chat key: section}, {card key: section}): what each page shows about its links.

    Only what changes with the links themselves goes in (titles, statuses, rounds and their start
    times, never message counts), so a page is rewritten when a card or round is added or a status
    changes, not on every run. Cards hold their links even when there are none ("No bot chats yet").
    """
    by_key = {c["k"]: c for c in chats if isinstance(c, dict) and isinstance(c.get("k"), str)}
    cards = links.get("cards") or {}

    def chat(k):
        return {"t": by_key[k].get("t"), "f": by_key[k].get("f")} if k in by_key else None

    def rounds(keys):
        lab = _labels(keys, by_key)
        return [{"label": lab[k], "f": by_key[k].get("f"),
                 "ts": R.local_time(starts.get(k) if starts.get(k) is not None else by_key[k].get("l"))} for k in keys]

    chat_sec, card_sec = {}, {}
    under = {}
    for key, c in cards.items():
        if c["origin"] in by_key:
            under.setdefault(c["origin"], []).append(key)
        card_sec[key] = {"from": chat(links["own"].get(key)), "by": c["by"], "rounds": rounds(c["chats"]),
                         "parent": ({"t": cards[c["parent"]]["t"], "f": cards[c["parent"]]["f"]}
                                    if c["parent"] in cards else None)}
        if key in links.get("deleted", ()):
            card_sec[key]["deleted"] = True
        lab = _labels(c["chats"], by_key)
        for k in c["chats"]:
            chat_sec.setdefault(k, {})["bot"] = {"label": lab[k], "card": {"t": c["t"], "f": c["f"]},
                                                 "from": chat(c["origin"]), "by": c["by"]}
    for origin, keys in under.items():  # in links' order, oldest card first
        chat_sec.setdefault(origin, {})["cards"] = [
            dict({"t": cards[k]["t"], "f": cards[k]["f"], "st": cards[k]["st"], "rounds": rounds(cards[k]["chats"])},
                 **({"del": True} if cards[k].get("del") is True else {}))
            for k in keys]
    helpers = {}
    for k in by_key:
        top = _helper_top(k, by_key)
        if top:
            helpers.setdefault(top, []).append(k)
    for top, keys in helpers.items():
        keys.sort(key=lambda k: (starts.get(k) if isinstance(starts.get(k), (int, float)) else 0, k))
        chat_sec.setdefault(top, {})["helpers"] = [chat(k) for k in keys]
    return chat_sec, card_sec


def _helper_top(key: str, by_key: dict):
    """The chat a helper chat is listed under, as INDEX.html folds it: the highest chat above it that is not
    a bot chat or one-off run, climbing only through helper chats. None for any other chat, or a loop."""
    c, top, seen = by_key[key], None, {key}
    while c.get("src") == HELPER and isinstance(c.get("par"), str):
        up = by_key.get(c["par"])
        if up is None or up.get("src") in (BOT, ONESHOT):
            break
        if c["par"] in seen:
            return None
        seen.add(c["par"])
        top, c = c["par"], up
    return top


def section_key(section) -> str:
    """"" for no section, else a short hash of it: what the state keeps to see whether a page needs it again."""
    if not section:
        return ""
    return hashlib.sha256(json.dumps(section, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def relink_page(path: Path, section, card: bool):
    """Write a page again from its own data with this section ("links"). True when the file changed, False
    when it already had it, None when the page could not be read (it keeps what it shows)."""
    try:
        data = R.page_data_from_html(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("title"), str) or not isinstance(data.get("device"), str):
        return None
    if section:
        data["links"] = section
    else:
        data.pop("links", None)
    if card:
        if data.get("kind") != "card" or not isinstance(data.get("board"), str):
            return None
        return C.write_if_changed(path, R.render_card_page(data))
    return C.write_if_changed(path, R.render_page(data))


def page_section(path: Path):
    """The links section a page was written with, or None (no page, no section, or not readable)."""
    try:
        data = R.page_data_from_html(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    section = data.get("links") if isinstance(data, dict) else None
    return section if isinstance(section, dict) and section else None
