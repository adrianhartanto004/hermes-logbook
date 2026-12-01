"""Build the archive's HTML pages and data files. Standard library only.

Which messages are shown follows the Hermes desktop app (apps/desktop chat-messages
hydration): rows that are live or kept by context compaction are shown; rows that were
undone, edited away, hidden or model-only are not; machine notices (background process
finished, turn failed, model changed, ...) are shown as notices, not as user prompts.

Every chat and Kanban card page is self-contained (no internet, no external files except
its own screenshots). Chat and card text is untrusted: it is embedded as escaped JSON and
rendered by a small Markdown renderer that escapes everything and only makes
http(s)/mailto links clickable.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import json
import re
from collections import Counter
from html.parser import HTMLParser

from logbook_common import VERSION, mask_tree

IMG_LINE_RE = re.compile(r"^\[Image attached(?: at)?: (.+)\][ \t]*$", re.M)
# Leading block as sent (gateway/platforms/event.py): a value runs to the end of its line.
_REF_BLOCK = re.compile(r"^(?:@(?:image|file|url):[^\n]+\n?)+", re.I)
_REF_LINE = re.compile(r"@(image|file|url):([^\n]+)", re.I)
# Trailing @image: lines as stored (tui_gateway/session_history.py): one quoted or space-free value per line.
_STORED_IMAGE = re.compile(r"@image:(`[^`\n]+`|\"[^\"\n]+\"|'[^'\n]+'|\S+)", re.I)
# Hermes quotes a value that has spaces; a file reference may add a line range after the quote.
_QUOTED_VALUE = re.compile(r"([`\"'])(.*)\1(?::\d+(?:-\d+)?)?")
_SCREENSHOT_LINE = re.compile(r"^\s*\[screenshot(?: detail=\w+)?\]\s*$")
_CONTEXT_WARNINGS = re.compile(r"(?:^|\n)--- Context Warnings ---[\s\S]*$")
_HEARTBEAT = re.compile(r"^\[Background process \S+ heartbeat #\d+ ")
_TEXT_PARTS = ("text", "input_text", "output_text")
_IMAGE_PARTS = ("image_url", "input_image", "image")  # as in Hermes's agent/context_compressor.py
# Chat page and search text: data:<type>;base64, URLs (up to 8 parameters; wrapped lines need 16+
# characters or a closing =) and base64 runs (see _base64_run) become [inline data]. Bounded parts
# keep the pattern linear.
_INLINE_DATA = re.compile(r"data:[\w.+-]{1,64}/[\w.+-]{1,64}(?:;[\w.+-]{1,64}=[^;,\s:/]{0,256}){0,8};base64,"
                          r"[A-Za-z0-9+/=]*"
                          r"(?:(?:\\r|\\n|\r|\n)+[ \t]*(?:[A-Za-z0-9+/]{16,}={0,2}|[A-Za-z0-9+/]*={1,2}))*", re.I)
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{200,}(?![A-Za-z0-9+/=])")
_JSON_MARKER = "\x00json:"
NOTICE_KINDS = {"model_switch", "async_delegation_complete", "process_complete", "auto_continue",
                "personality_switch", "failed_turn", "internal_notification"}
SEARCH_CAPS = {"prompt": 4000, "final": 12000, "ocr": 4000, "chat": 150000}


def local_time(t) -> str:
    """Local time with the UTC offset in force at that moment, so a summer time keeps its summer offset."""
    try:
        when = dt.datetime.fromtimestamp(float(t), dt.timezone.utc).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return when.strftime("%Y-%m-%d %H:%M:%S UTC%z")


def _dur(a, b) -> str:
    try:
        s = int(float(b) - float(a))
    except (TypeError, ValueError):
        return ""
    if s < 0:
        return ""
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    return f"{m}m {s:02d}s" if m < 60 else f"{m // 60}h {m % 60:02d}m"


# Characters that must not appear raw inside <script> blocks or JS files.
_SCRIPT_SAFE = (
    ("<", "\\u003c"),
    (">", "\\u003e"),
    ("&", "\\u0026"),
    (chr(0x2028), "\\u2028"),
    (chr(0x2029), "\\u2029"),
)


def _json_for_html(obj) -> str:
    """JSON that is also safe inside <script> tags and JS files."""
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    for ch, rep in _SCRIPT_SAFE:
        s = s.replace(ch, rep)
    return s


def _pretty_args(raw) -> str:
    try:
        return json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):  # too deeply nested JSON stays plain text
        return str(raw or "")


def _pretty_result(raw: str) -> str:
    try:
        obj = json.loads(raw)
        simple = {"output", "exit_code", "error", "cwd", "approval", "status"}
        if isinstance(obj, dict) and "output" in obj and set(obj) <= simple:
            head = " · ".join(f"{k}={obj[k]}" for k in ("exit_code", "error") if obj.get(k) not in (None, ""))
            return (f"[{head}]\n" if head else "") + str(obj.get("output") or "")
        return json.dumps(obj, indent=2, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return raw or ""


def _meta(m: dict) -> dict:
    md = m.get("display_metadata")
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except ValueError:
            return {}
    return md if isinstance(md, dict) else {}


def _flag(v) -> bool:
    return str(v).strip().lower() not in ("0", "", "none", "false")


def _parts(content):
    """Content as a list of parts, or None when it is plain text.

    A single part counts as a list of one. Text that starts with the \\x00json: marker is read as
    JSON and used when it holds a list; any other text stays as typed, even when it looks like JSON.
    """
    if isinstance(content, str) and content.startswith(_JSON_MARKER):
        try:
            loaded = json.loads(content[len(_JSON_MARKER):])
        except (ValueError, RecursionError):
            loaded = None
        if isinstance(loaded, list):
            return loaded
    if isinstance(content, dict):
        return [content]
    return content if isinstance(content, list) else None


def _text_of_part(p):
    if isinstance(p, str):
        return p
    if isinstance(p, dict) and (p.get("type") in _TEXT_PARTS or "type" not in p) and isinstance(p.get("text"), str):
        return p["text"]
    return None


def content_text(content) -> str:
    """A message's text. Multimodal content (a list of parts) gives its text parts joined by newlines;
    image and unknown parts are left out, so their data never reaches a page."""
    parts = _parts(content)
    if parts is not None:
        return "\n".join(t for t in map(_text_of_part, parts) if t is not None)
    if content is None or isinstance(content, bytes):
        return ""
    content = str(content)
    return content[len(_JSON_MARKER):] if content.startswith(_JSON_MARKER) else content


def _image_part_url(part):
    """The image URL of an image part ("" when it has none), or None when the part is not an image."""
    if not isinstance(part, dict) or part.get("type") not in _IMAGE_PARTS:
        return None
    url = part.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    src = part.get("source")
    if url is None and isinstance(src, dict) and src.get("type") == "base64" and isinstance(src.get("data"), str):
        url = f"data:{src.get('media_type')};base64,{src['data']}"  # Anthropic-style image block
    return url if isinstance(url, str) else ""


def attachments(m: dict) -> list:
    """Images attached to a user message: [{"key", "path", "data"}].

    The Nth path (@image: or [Image attached at:]) and the Nth image part are one attachment: the
    file is used while Hermes still has it, the inline data after that. Extra parts or paths stand
    alone. "key" is the path, a hash of the inline data, or "" when there is nothing to copy.
    """
    content = m.get("content")
    paths = clean_user_text(content)[1]
    parts = [u for u in map(_image_part_url, _parts(content) or []) if u is not None]
    out = []
    for i in range(max(len(paths), len(parts))):
        path = paths[i] if i < len(paths) else ""
        data = parts[i] if i < len(parts) and parts[i][:5].lower() == "data:" else ""
        key = path or ("inline:" + hashlib.sha256(data.encode("utf-8", "replace")).hexdigest()[:24] if data else "")
        out.append({"key": key, "path": path, "data": data})
    return out


def visible(m) -> bool:
    """True when the Hermes desktop app would show this stored row."""
    if not isinstance(m, dict) or m.get("role") not in ("user", "assistant", "tool"):
        return False
    if not (_flag(m.get("active", 1)) or _flag(m.get("compacted", 0))):
        return False  # undone, rewound or edited away
    if m.get("display_kind") == "hidden" or _meta(m).get("model_only") is True:
        return False
    if m.get("role") == "user" and _HEARTBEAT.match(content_text(m.get("content")).strip()):
        return False
    return True


def assistant_text(m: dict) -> str:
    text = content_text(m.get("content"))
    if text.strip():
        return text
    items = m.get("codex_message_items")
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            items = None
    out = []
    for it in items if isinstance(items, list) else []:
        if not (isinstance(it, dict) and it.get("type") == "message" and it.get("role") == "assistant"):
            continue
        if str(it.get("phase") or "").strip().lower() in ("analysis", "commentary"):
            continue
        for part in it.get("content") or []:
            if isinstance(part, dict) and part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                out.append(part["text"])
    return "".join(out)


def _reasoning(m: dict) -> str:
    for k in ("reasoning", "reasoning_content"):
        if isinstance(m.get(k), str) and m[k].strip():
            return m[k]
    return ""


def notice_text(m: dict) -> str:
    kind, md = m.get("display_kind"), _meta(m)
    shown = md.get("display_text") if isinstance(md.get("display_text"), str) and md["display_text"].strip() else ""
    if kind == "model_switch":
        return "Model changed"
    if kind == "auto_continue":
        return "Resumed an interrupted turn"
    if kind == "personality_switch":
        return "Personality changed"
    if kind == "async_delegation_complete":
        n = md.get("task_count")
        return shown or (f"{n} background agent{'' if n == 1 else 's'} finished" if isinstance(n, int)
                         else "Background agent work finished")
    if kind == "process_complete":
        return shown or "Background process finished"
    if kind == "failed_turn":
        surface = md.get("error_surface") if isinstance(md.get("error_surface"), dict) else {}
        err = md.get("error") if isinstance(md.get("error"), str) and md["error"].strip() else surface.get("code")
        return "This turn failed" + (f": {err}" if isinstance(err, str) and err else "")
    if kind == "internal_notification":
        return "System notification"
    return "Notice"


def _ref_value(raw: str) -> str:
    """A directive's value: the rest of the line, without one pair of quotes and a line range after them."""
    v = raw.strip()
    m = _QUOTED_VALUE.fullmatch(v)
    return m.group(2).strip() if m else v


def _attachment_refs(text: str) -> tuple:
    """(text without the directive lines, [image paths], [note lines for files and links])."""
    refs = []
    m = _REF_BLOCK.match(text.lstrip())
    if m:
        refs += _REF_LINE.findall(m.group(0))
        text = text.lstrip()[m.end():]
    lines = text.split("\n")
    end = len(lines)
    while end and (not lines[end - 1].strip() or _SCREENSHOT_LINE.match(lines[end - 1])):
        end -= 1
    start = end
    # Only the final run of @image: lines, as Hermes stores them
    while start and _STORED_IMAGE.fullmatch(lines[start - 1].rstrip("\r")):
        start -= 1
    stored = []
    for line in lines[start:end]:
        v = _STORED_IMAGE.fullmatch(line.rstrip("\r")).group(1)
        stored.append(v[1:-1] if v[0] in "`\"'" else v)
    if stored:
        text = "\n".join(lines[:start])
    paths, notes = [], []
    for kind, raw in refs:
        value, kind = _ref_value(raw), kind.lower()
        if not value:
            continue
        if kind == "image":
            paths.append(value)
        elif kind == "file":  # named only: the archive never copies files other than screenshots
            notes.append("attached file: " + (re.split(r"[\\/]", value.rstrip("\\/"))[-1] or value))
        else:
            notes.append("attached link: " + value)
    return text, paths + stored, notes


def clean_user_text(text) -> tuple:
    """(text without attachment markers, [attached image paths]).

    Attached files and links get a short note line at the top instead of their directive.
    """
    text, paths, notes = _attachment_refs(content_text(text))
    paths += [p.strip() for p in IMG_LINE_RE.findall(text)]
    text = IMG_LINE_RE.sub("", text)
    text = "\n".join(line for line in text.splitlines() if not _SCREENSHOT_LINE.match(line))
    text = _CONTEXT_WARNINGS.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if notes:
        text = "\n".join(notes) + ("\n\n" + text if text else "")
    return text, paths


def image_refs(session: dict) -> list:
    """attachments() of the shown user rows that have something to copy, in order, one per key."""
    seen, out = set(), []
    for m in session.get("messages") or []:
        if visible(m) and m.get("role") == "user":
            for a in attachments(m):
                if a["key"] and a["key"] not in seen:
                    seen.add(a["key"])
                    out.append(a)
    return out


def looks_like_session(session) -> bool:
    msgs = session.get("messages") if isinstance(session, dict) else None
    return isinstance(msgs, list) and all(isinstance(m, dict) and "role" in m for m in msgs)


def _is_prompt(m) -> bool:
    return m.get("role") == "user" and m.get("display_kind") not in NOTICE_KINDS and m.get("display_kind") != "steer"


def _final_like(m) -> bool:
    return (m.get("role") == "assistant" and not m.get("tool_calls") and m.get("display_kind") not in NOTICE_KINDS
            and bool(assistant_text(m).strip()))


def group_turns(messages: list) -> list:
    """One turn per user prompt (or per notice that arrived after a finished turn)."""
    turns, cur = [], None
    for m in messages:
        if not visible(m):
            continue
        dk = m.get("display_kind")
        finished = cur is not None and bool(cur["rows"]) and _final_like(cur["rows"][-1])
        if _is_prompt(m) or (m.get("role") == "user" and dk == "steer" and (cur is None or finished)):
            cur = {"start": m, "kind": "user", "rows": []}
            turns.append(cur)
        elif dk in NOTICE_KINDS and (cur is None or finished):
            cur = {"start": m, "kind": "notice", "rows": []}
            turns.append(cur)
        else:
            if cur is None:
                cur = {"start": None, "kind": None, "rows": []}
                turns.append(cur)
            cur["rows"].append(m)
    return turns


def _user_block(m: dict, media: dict) -> dict:
    text = clean_user_text(m.get("content"))[0]
    images = []
    for a in attachments(m):
        info = (media.get(a["key"]) or {}) if a["key"] else {}
        images.append({"src": info.get("src") or "", "text": info.get("text") or "",
                       "w": info.get("w") or 0, "h": info.get("h") or 0})
    return {"text": text, "images": images, "ts": local_time(m.get("timestamp"))}


def _items(m: dict) -> list:
    role, ts = m.get("role"), local_time(m.get("timestamp"))
    if m.get("display_kind") in NOTICE_KINDS:
        return [{"k": "notice", "text": notice_text(m), "detail": content_text(m.get("content")), "ts": ts}]
    if role == "assistant":
        out = []
        if _reasoning(m):
            out.append({"k": "reason", "text": _reasoning(m), "ts": ts})
        if assistant_text(m).strip():
            out.append({"k": "say", "text": assistant_text(m), "ts": ts})
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                out.append({"k": "call", "name": str(fn.get("name") or tc.get("name") or "tool"),
                            "text": _pretty_args(fn.get("arguments")), "ts": ts})
        return out
    if role == "tool":
        return [{"k": "result", "name": str(m.get("tool_name") or "tool"),
                 "text": _pretty_result(content_text(m.get("content"))), "ts": ts}]
    return [{"k": "say", "text": content_text(m.get("content")), "ts": ts}]


def _segments(rows: list, media: dict) -> list:
    """Work groups, split where the user sent a message while the agent was working."""
    segs, cur = [], None
    for m in rows:
        if m.get("role") == "user" and m.get("display_kind") == "steer":
            segs.append(dict(_user_block(m, media), k="steer"))
            cur = None
            continue
        if cur is None:
            cur = {"k": "work", "items": [], "tools": Counter(), "t0": m.get("timestamp"), "t1": None}
            segs.append(cur)
        cur["items"].extend(_items(m))
        cur["t1"] = m.get("timestamp")
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict):
                cur["tools"][(tc.get("function") or {}).get("name") or tc.get("name") or "tool"] += 1
    out = []
    for s in segs:
        if s["k"] == "work":
            if not s["items"]:
                continue
            out.append({"k": "work", "items": s["items"], "tools": s["tools"].most_common(),
                        "nCalls": sum(s["tools"].values()), "dur": _dur(s["t0"], s["t1"])})
        else:
            out.append(s)
    return out


def build_page_data(session: dict, *, device: str, profile: str, media: dict | None = None,
                    include_system_prompt: bool = False) -> dict:
    media = media or {}
    turns = []
    for t in group_turns(session.get("messages") or []):
        rows = t["rows"]
        fi = next((i for i in range(len(rows) - 1, -1, -1) if _final_like(rows[i])), None)
        final, failed = None, None
        if fi is not None:
            f = rows[fi]
            final = {"text": assistant_text(f), "ts": local_time(f.get("timestamp")), "reason": _reasoning(f)}
            before, after = rows[:fi], rows[fi + 1:]
        else:
            before, after = rows, []
            if rows and rows[-1].get("display_kind") == "failed_turn":
                f = rows[-1]
                failed = {"text": notice_text(f), "detail": content_text(f.get("content")),
                          "ts": local_time(f.get("timestamp"))}
                before = rows[:-1]
        start = t["start"]
        turn = {"user": None, "notice": None, "segs": _segments(before, media), "final": final, "failed": failed,
                "after": _segments(after, media)}
        if t["kind"] == "user":
            turn["user"] = _user_block(start, media)
        elif t["kind"] == "notice":
            turn["notice"] = {"text": notice_text(start), "detail": content_text(start.get("content")),
                              "ts": local_time(start.get("timestamp"))}
        t0 = (start or (rows[0] if rows else {})).get("timestamp")
        t1 = (rows[fi] if fi is not None else (rows[-1] if rows else start or {})).get("timestamp")
        turn["dur"] = _dur(t0, t1)
        turn["nCalls"] = sum(s.get("nCalls", 0) for s in turn["segs"] + turn["after"])
        turns.append(turn)
    data = {
        "title": str(session.get("title") or "(untitled)"),
        "device": device,
        "profile": profile,
        "id": str(session.get("id") or ""),
        "source": str(session.get("source") or ""),
        "model": str(session.get("model") or ""),
        "started": local_time(session.get("started_at")),
        "last": local_time(session.get("last_activity_at") or session.get("ended_at")),
        "system": str(session.get("system_prompt") or "") if include_system_prompt else "",
        "turns": turns,
        "generator": VERSION,
    }
    return mask_tree(_without_inline_data(data))


def _base64_run(m) -> str:
    """A 200+ character run counts as base64 when it has +, / or =, upper case, lower case and digits,
    and at most one / per 16 characters (so long folder paths stay)."""
    s = m.group(0)
    looks = (re.search("[+/=]", s) and re.search("[A-Z]", s) and re.search("[a-z]", s) and re.search("[0-9]", s)
             and s.count("/") * 16 <= len(s))
    return "[inline data]" if looks else s


def _without_inline_data(obj):
    if isinstance(obj, str):
        if ";base64," in obj.lower():
            obj = _INLINE_DATA.sub("[inline data]", obj)
        return _BASE64_RUN.sub(_base64_run, obj) if len(obj) >= 200 else obj
    if isinstance(obj, list):
        return [_without_inline_data(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _without_inline_data(v) for k, v in obj.items()}
    return obj


_HIDDEN_TAGS = {"script", "style", "template", "title"}
_BLOCK_TAGS = {"address", "article", "aside", "blockquote", "br", "dd", "details", "div", "dl", "dt", "figcaption",
               "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
               "pre", "section", "summary", "table", "tr", "ul"}


class _VisibleText(HTMLParser):
    """The text a browser shows for a page, with a line break at each block; scripts and styles left out."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden, self.pre = [], 0, 0

    def handle_starttag(self, tag, attrs):
        self.hidden += tag in _HIDDEN_TAGS
        self.pre += tag == "pre"
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _HIDDEN_TAGS:
            self.hidden = max(0, self.hidden - 1)
        if tag == "pre":
            self.pre = max(0, self.pre - 1)
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))


def basic_view_data(foreign_html: str, session: dict, *, device: str, profile: str) -> dict:
    """Page data for a chat whose export could not be read: the text of Hermes's own HTML export of it.

    Only the text is kept, so no markup or script of that page reaches the archive, and it is masked
    like every other page. session is the chat's row from state.db.
    """
    parser = _VisibleText()
    try:
        parser.feed(foreign_html)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed markup: keep the text read up to there
        pass
    text = "\n".join(line.rstrip() for line in "".join(parser.parts).split("\n"))
    data = {
        "title": str(session.get("title") or "(untitled)"), "device": device, "profile": profile,
        "id": str(session.get("id") or ""), "source": str(session.get("source") or ""), "model": "",
        "started": local_time(session.get("started_at")),
        "last": local_time(session.get("last_activity_at") or session.get("ended_at")),
        "system": "", "turns": [], "basic": re.sub(r"\n{3,}", "\n\n", text).strip("\n"), "generator": VERSION,
    }
    return mask_tree(_without_inline_data(data))


def search_entry(data: dict, file: str) -> dict:
    """Compact text used by the 'search all chats' box and by scripts/search.py."""
    rows, total = [], 0
    for k, t in enumerate(data["turns"]):
        prompt = (t["user"] or {}).get("text") or (t["notice"] or {}).get("text") or ""
        prompt = "\n".join([prompt] + [s.get("text") or "" for s in t["segs"] + t["after"] if s.get("k") == "steer"])
        final = (t["final"] or t["failed"] or {}).get("text") or ""
        images = list((t["user"] or {}).get("images") or [])
        for s in t["segs"] + t["after"]:
            images += s.get("images") or []
        ocr = "\n".join(i.get("text") or "" for i in images)
        prompt, final, ocr = (prompt[:SEARCH_CAPS["prompt"]], final[:SEARCH_CAPS["final"]], ocr[:SEARCH_CAPS["ocr"]])
        total += len(prompt) + len(final) + len(ocr)
        if total > SEARCH_CAPS["chat"]:
            break
        rows.append([k, prompt, final, ocr])
    return {"f": file, "t": data["title"], "rows": rows}


_DATA_HEADER = "/* hermes-logbook data file (generated; do not edit) */"


DATA_KINDS = ("catalog", "search", "boards", "cardsearch", "links")


def data_js(kind: str, device: str, obj) -> str:
    if kind not in DATA_KINDS:
        raise ValueError(kind)
    # Creates window.LOGBOOK.<kind> when missing, so the file works whichever INDEX.html version loads it.
    return (f"{_DATA_HEADER}\n"
            f"((window.LOGBOOK=window.LOGBOOK||{{}}).{kind}=window.LOGBOOK.{kind}||{{}})[{_json_for_html(device)}]=\n"
            f"{_json_for_html(obj)}\n;\n")


def parse_data_js(text: str):
    # A sync tool or editor may add a byte order mark or Windows line ends; INDEX.html reads such a file too.
    lines = text.lstrip("\ufeff").split("\n")
    if len(lines) < 3 or lines[0].rstrip("\r") != _DATA_HEADER:
        raise ValueError("not a hermes-logbook data file")
    return json.loads(lines[2])


def page_data_from_html(text: str):
    """The JSON embedded in a chat or card page made by this tool, or None (for example a basic-view page)."""
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except (ValueError, RecursionError):
        return None


# Only the page's own inline script runs (allowed by its hash), so markup that slipped into a page could
# not run an event handler or a javascript: link. INDEX.html also loads the data files from disk.
_CSP_PAGE = ("default-src 'none'; script-src {script}; style-src 'unsafe-inline'; "
             "img-src 'self' file: data:; base-uri 'none'; form-action 'none'")
_CSP_INDEX = ("default-src 'none'; script-src {script} 'self' file:; style-src 'unsafe-inline'; "
              "img-src 'self' file: data:; base-uri 'none'; form-action 'none'")


def _script_hash(js: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode("ascii") + "'"


def _ascii(js: str) -> str:
    """Script text with each non-ASCII character as a \\uXXXX escape (they only occur in string literals), so
    the hash in the policy matches whatever encoding a browser reads the page with."""
    return re.sub(r"[^\x00-\x7f]", lambda m: f"\\u{ord(m.group(0)):04x}", js)

_HEAD = r"""<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="__CSP__">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex,nofollow">
<meta name="generator" content="hermes-logbook __VERSION__">"""

_BASE_CSS = r"""
:root{--bg:#0d1117;--card:#161b22;--card2:#1c2230;--fg:#e6edf3;--mut:#8b949e;--bd:#30363d;--ctl:#6e7681;--acc:#e3b341;--usr:#d29922;--asst:#3fb950;--tool:#58a6ff;--bad:#f85149;--code:#0b0f15;color-scheme:dark;scrollbar-color:var(--ctl) transparent}
@media (prefers-color-scheme: light){:root{--bg:#f6f8fa;--card:#fff;--card2:#f3f4f6;--fg:#1f2328;--mut:#59636e;--bd:#d0d7de;--ctl:#6e7781;--acc:#875a00;--usr:#9a6700;--asst:#1a7f37;--tool:#0969da;--bad:#cf222e;--code:#f6f8fa;color-scheme:light}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
/* Chat and card pages: the frame stops at 1600px (about 190 columns of 12.5px code, wider only adds
   empty space) so code, tables and screenshots get room, while prose lines stop at 100ch. */
.wrap{max-width:1600px;margin:0 auto;padding:0 clamp(20px,2vw,40px) 80px}
.md p,.md ul,.md ol,.md blockquote{max-width:100ch}
button{background:var(--card2);color:var(--fg);border:1px solid var(--ctl);border-radius:6px;padding:5px 11px;font:inherit;font-size:13px;cursor:pointer}
button:hover{background:var(--card);box-shadow:inset 0 0 0 1px var(--ctl)}
button:active{transform:translateY(1px);box-shadow:inset 0 2px 3px rgba(0,0,0,.3)}
button:disabled{cursor:not-allowed;opacity:.6;transform:none;box-shadow:none}
a{color:var(--tool);text-underline-offset:2px}
a:hover{text-decoration-thickness:2px}
a:active{text-decoration-thickness:3px}
:focus-visible{outline:2px solid var(--tool);outline-offset:2px}
::placeholder{color:var(--mut);opacity:1}
code{font-family:ui-monospace,SFMono-Regular,Consolas,Menlo,monospace;font-size:.92em;background:var(--code);border:1px solid var(--bd);border-radius:4px;padding:0 4px}
.mut{color:var(--mut);font-size:13px}
.foot{margin-top:28px;padding-top:10px;border-top:1px solid var(--bd)}
@media (prefers-reduced-motion: reduce){*,*::before,*::after{transition:none!important;animation:none!important;scroll-behavior:auto!important}}
"""

# Safety: chat text reaches innerHTML only through esc() or md(), which escapes it first; links are
# limited to http(s) and mailto, and the pages' Content-Security-Policy blocks all network loads.
_MD_JS = r"""
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function unesc(s){return String(s).replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&')}
function safeUrl(u){u=String(u||'').trim();return /^(https?:\/\/|mailto:)/i.test(u)?u:null}
function link(u,label){const s=safeUrl(u);return s?'<a href="'+esc(s)+'" target="_blank" rel="noopener noreferrer">'+label+'</a>':label}
function emph(s){return s.replace(/\*\*([^*\n]+)\*\*/g,'<b>$1</b>').replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g,'$1<i>$2</i>').replace(/~~([^~\n]+)~~/g,'<s>$1</s>')}
// Finished code spans and links become \u0000N\u0000 placeholders until the end, so no later pass can
// match inside markup made earlier (a second link spliced into an href would end the attribute).
function inline(s){
  const done=[],put=h=>{done.push(h);return '\u0000'+(done.length-1)+'\u0000'};
  const back=x=>x.replace(/\u0000(\d+)\u0000/g,(m,i)=>back(done[+i]));
  s=String(s).replace(/\u0000/g,'').replace(/`([^`\n]+)`/g,(m,c)=>put('<code>'+esc(c)+'</code>'));
  s=esc(s);
  s=s.replace(/\[([^\]\n]+)\]\(&lt;([^&\u0000]+?)&gt;\)|\[([^\]\n]+)\]\(([^)\s\u0000]+)\)/g,(m,a,b,c,d)=>put(link(unesc(b||d),emph(a||c))));
  s=s.replace(/(^|[\s(])(https?:\/\/[^\s<)"'\u0000]+)/g,(m,p,u)=>p+put(link(unesc(u),u)));
  return back(emph(s));
}
function md(src){
  const L=String(src==null?'':src).replace(/\r\n?/g,'\n').split('\n');let o='',i=0;
  const isTbl=k=>/^\s*\|.*\|\s*$/.test(L[k]||'')&&/^\s*\|?\s*:?-{2,}/.test(L[k+1]||'');
  const cells=r=>r.trim().replace(/^\||\|$/g,'').split('|').map(c=>c.trim());
  while(i<L.length){
    const l=L[i];
    const f=l.match(/^\s*(```|~~~)(.*)$/);
    if(f){const b=[];i++;while(i<L.length&&!L[i].trim().startsWith(f[1])){b.push(L[i]);i++}i++;o+='<pre><code>'+esc(b.join('\n'))+'</code></pre>';continue}
    if(/^\s*$/.test(l)){i++;continue}
    const h=l.match(/^(#{1,6})\s+(.*)$/);if(h){o+='<p class="mdh mdh'+Math.min(h[1].length,4)+'">'+inline(h[2])+'</p>';i++;continue}
    if(/^\s*([-*_])(\s*\1){2,}\s*$/.test(l)){o+='<hr>';i++;continue}
    if(isTbl(i)){const hd=cells(L[i]);i+=2;const rows=[];while(i<L.length&&/^\s*\|/.test(L[i])){rows.push(cells(L[i]));i++}
      o+='<table><tr>'+hd.map(c=>'<th>'+inline(c)+'</th>').join('')+'</tr>'+rows.map(r=>'<tr>'+r.map(c=>'<td>'+inline(c)+'</td>').join('')+'</tr>').join('')+'</table>';continue}
    if(/^\s*>/.test(l)){const b=[];while(i<L.length&&/^\s*>/.test(L[i])){b.push(L[i].replace(/^\s*>\s?/,''));i++}o+='<blockquote>'+md(b.join('\n'))+'</blockquote>';continue}
    if(/^\s*([-*+]|\d+[.)])\s+/.test(l)){
      const stack=[];
      while(i<L.length&&(/^\s*([-*+]|\d+[.)])\s+/.test(L[i])||(/^\s{2,}\S/.test(L[i])&&stack.length))){
        const m=L[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if(!m){o+=' '+inline(L[i].trim());i++;continue}
        const ind=m[1].length,tag=/\d/.test(m[2])?'ol':'ul';
        while(stack.length&&ind<stack[stack.length-1].ind){o+='</li></'+stack.pop().tag+'>'}
        if(!stack.length||ind>stack[stack.length-1].ind){stack.push({ind,tag});o+='<'+tag+'><li>'}else{o+='</li><li>'}
        o+=inline(m[3]);i++;
      }
      while(stack.length)o+='</li></'+stack.pop().tag+'>';continue}
    const p=[];while(i<L.length&&L[i].trim()&&!/^(#{1,6}\s|\s*```|\s*~~~|\s*>|\s*([-*+]|\d+[.)])\s+)/.test(L[i])&&!isTbl(i)){p.push(inline(L[i]));i++}
    if(p.length){o+='<p>'+p.join('<br>')+'</p>'}else{o+='<p>'+inline(l)+'</p>';i++}
  }
  return o;
}
"""

# A page's links to Kanban cards and other chats ("links" in its data, see logbook_links.sections). Only
# page names this tool makes become links, as in INDEX.html.
_LINKS_JS = r"""
const NAMES={triage:'Triage',todo:'Todo',scheduled:'Scheduled',ready:'Ready',running:'Running',blocked:'Blocked',review:'Review',done:'Done',archived:'Archived'};
function stName(s){return Object.prototype.hasOwnProperty.call(NAMES,s)?NAMES[s]:String(s)}
const PAGE_FILE=/^(?:\d{4}-\d{2}-\d{2}|undated)-[a-z0-9][a-z0-9-]*\.html$/,CARD_FILE=/^[a-z0-9_-]+\/[a-z0-9][a-z0-9_-]*\.html$/;
function isObj(x){return x!==null&&typeof x==='object'&&!Array.isArray(x)}
function objList(x){return Array.isArray(x)?x.filter(isObj):[]}
function plural(n,w){return n+' '+w+(n===1?'':'s')}
function chatA(x,up,label){const t=label==null?esc(x.t):label;return PAGE_FILE.test(String(x.f))?'<a href="'+esc(up+encodeURIComponent(x.f))+'"'+(x.ts?' title="'+esc(x.ts)+'"':'')+'>'+t+'</a>':t}
function cardA(x,up){return CARD_FILE.test(String(x.f))?'<a href="'+esc(up+String(x.f).split('/').map(encodeURIComponent).join('/'))+'">'+esc(x.t)+'</a>':esc(x.t)}
function rounds(list,up){return '<span class="rounds">'+list.map(x=>chatA(x,up,esc(x.label))).join('')+'</span>'}
function madeBy(by){by=typeof by==='string'?by:'';return by==='dashboard'?'made on the board':by==='default'||by==='user'?'made by Hermes':by?'made by the '+esc(by)+' bot':''}
function cardBox(c,cardUp,chatUp){
  const r=objList(c.rounds),st=typeof c.st==='string'?c.st:'';
  return '<div class="cg"><div class="cg-h">'+cardA(c,cardUp)+(st?'<span class="badge'+(Object.prototype.hasOwnProperty.call(NAMES,st)?' s-'+st:'')+'">'+esc(stName(st))+'</span>':'')
    +(c.del===true?'<span class="badge">deleted in Hermes</span>':'')
    +' <span class="mut">'+(r.length?plural(r.length,'bot chat'):'no bot chats yet')+'</span></div>'+(r.length?rounds(r,chatUp):'')+'</div>';
}
"""

_LINKS_CSS = r"""
.kw{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:8px 14px;margin:0 0 16px;font-size:13.5px}
.kw>summary{font-weight:600}
.kw .cg{margin:8px 0;padding:8px 12px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--card2)}
.kw .cg-h{margin-bottom:7px}
.kw .badge{display:inline-block;font-size:11.5px;border:1px solid var(--bd);border-radius:10px;padding:0 7px;margin-left:8px;color:var(--mut)}
.kw>.badge:first-child{margin-left:0}
.kw .badge.s-running,.kw .badge.s-ready,.kw .badge.s-review{border-color:var(--acc);color:var(--acc)}
.kw .badge.s-blocked{border-color:var(--bad);color:var(--bad)}
.kw .rounds{display:flex;flex-wrap:wrap;gap:6px 8px;margin-top:6px}
.kw .rounds a{font-size:12.5px;padding:2px 9px;border:1px solid var(--bd);border-radius:8px;background:var(--card);text-decoration:none}
.kw .rounds a:hover,.kw .rounds a:focus-visible{border-color:var(--acc)}
.kwline{font-size:13px;color:var(--mut);margin:0 0 14px}
@media (max-width:640px),(pointer:coarse){.kw .rounds a{display:inline-flex;align-items:center;min-height:44px}.kw>summary{padding:12px 0}}
"""

_PAGE = r"""<!doctype html>
<html lang="en"><head>
__HEAD__
<title>__TITLE__</title>
<style>__BASE_CSS__
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--bd);padding:12px 0 10px;margin-bottom:18px}
h1{font-size:20px;margin:0 0 4px;overflow-wrap:anywhere}
.meta{color:var(--mut);font-size:12.5px;overflow-wrap:anywhere}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;align-items:center}
.bar nav{margin-left:auto}
.bar nav a{font-size:13px}
details{border-radius:8px}
summary{cursor:pointer;list-style:none;user-select:none}
summary::-webkit-details-marker{display:none}
summary::before{content:"\25B8";display:inline-block;width:1.1em;color:var(--mut);transition:transform .15s}
details[open]>summary::before{transform:rotate(90deg)}
.turn{margin:0 0 30px}
.turn-n{color:var(--mut);font-size:13px;margin:0 0 6px;font-weight:600}
.msg{background:var(--card);border:1px solid var(--bd);border-radius:10px;margin:8px 0;overflow:hidden}
.msg>.hd{display:flex;justify-content:space-between;gap:8px;padding:8px 14px;border-bottom:1px solid var(--bd);font-size:12px;color:var(--mut)}
/* Speaker labels (USER, ASSISTANT, TURN FAILED) stay in capitals: short role tags that stand apart from the chat text. */
.msg>.hd .r{font-weight:700;letter-spacing:.06em}
.msg>.hd .sub{font-weight:400;letter-spacing:0}
.msg>.bd{padding:12px 16px;overflow-wrap:anywhere}
.user{border-left:4px solid var(--usr)} .user>.hd .r{color:var(--usr)}
.final{border-left:4px solid var(--asst)} .final>.hd .r{color:var(--asst)}
.failed{border-left:4px solid var(--bad)} .failed>.hd .r{color:var(--bad)}
.work{background:var(--card2);border:1px dashed var(--bd);margin:8px 0}
.work>summary{padding:9px 14px;font-size:13.5px;color:var(--mut)}
.work>summary b{color:var(--tool);font-weight:600}
.work>.inner{padding:4px 14px 12px}
.item{border-left:2px solid var(--bd);margin:8px 0 8px 4px;padding:2px 0 2px 12px}
.item>summary{font-size:13px;color:var(--mut)}
.item.call>summary b{color:var(--tool)}
.item .ts{float:right;margin-left:8px;font-size:11.5px}
.say{font-size:14px}
.notice-start{margin:8px 0;background:var(--card);border:1px solid var(--bd)}
.notice-start>summary{padding:8px 14px;font-size:13.5px;color:var(--mut)}
pre{background:var(--code);border:1px solid var(--bd);border-radius:6px;padding:10px 12px;overflow:auto;font:12.5px/1.45 ui-monospace,SFMono-Regular,Consolas,Menlo,monospace;white-space:pre-wrap;word-break:break-word;max-height:600px}
pre code{border:0;padding:0;background:none}
.md table{border-collapse:collapse;margin:8px 0;display:block;overflow:auto}
.md th,.md td{border:1px solid var(--bd);padding:5px 9px;text-align:left;vertical-align:top}
.md th{background:var(--card2)}
.md .mdh{font-weight:700;margin:14px 0 6px;line-height:1.3}.md .mdh1{font-size:1.2em}.md .mdh2{font-size:1.07em}
.md p{margin:6px 0} .md ul,.md ol{margin:6px 0;padding-left:24px}
.md blockquote{margin:6px 0;padding:2px 12px;border-left:3px solid var(--bd);color:var(--mut)}
.md hr{border:0;border-top:1px solid var(--bd)}
.reason{margin-top:10px;border:1px solid var(--bd);background:var(--card2)}
.reason>summary{padding:6px 12px;font-size:12.5px;color:var(--mut)}
.reason>div{padding:4px 14px 10px;color:var(--mut);font-size:13.5px;white-space:pre-wrap}
.final .reason>div{max-width:100ch}
.toc,.sys{margin:0 0 14px;background:var(--card);border:1px solid var(--bd)}
.toc>summary,.sys>summary{padding:8px 14px;font-size:13.5px;color:var(--mut)}
.toc ol{margin:0;padding:4px 18px 12px 40px;font-size:13.5px}
.toc a{color:var(--fg);text-decoration:none} .toc a:hover{color:var(--acc);text-decoration:underline}
.noreply{color:var(--mut);font-style:italic;font-size:13px;margin:6px 2px}
.shots{display:flex;flex-direction:column;gap:12px;margin-top:12px}
.shot{margin:0}
.shot img{display:block;max-width:100%;height:auto;max-height:460px;object-fit:contain;object-position:left top;border:1px solid var(--bd);border-radius:6px}
.shot .ocr{margin-top:6px;border:1px solid var(--bd);background:var(--card2)}
.shot .ocr>summary{padding:5px 10px;font-size:12.5px;color:var(--mut)}
.shot .ocr pre{margin:0 10px 10px}
.shot-missing{color:var(--mut);font-size:13px;font-style:italic;border:1px dashed var(--bd);border-radius:6px;padding:8px 12px}
.bad-page{border:1px solid var(--bad);border-left-width:4px;border-radius:8px;padding:10px 14px;background:var(--card)}
pre.basic{max-height:none}
@media (max-width:640px),(max-height:520px){header{position:static}h1{font-size:18px}}
@media (max-width:640px),(pointer:coarse){
button{min-height:44px;padding:0 14px}
.bar nav a{display:inline-flex;align-items:center;min-height:44px;padding:0 6px}
.work>summary,.notice-start>summary,.toc>summary,.sys>summary,.reason>summary,.item>summary,.shot .ocr>summary{padding-top:12px;padding-bottom:12px;line-height:20px}
.toc a{display:block;padding:12px 0;line-height:20px}
}
__LINKS_CSS__
</style></head><body><div class="wrap">
<header>
  <h1 id="t">__HEADING__</h1>
  <div class="meta" id="m"></div>
  <div class="bar">
    <button type="button" id="b-work">Expand all work</button>
    <button type="button" id="b-none">Collapse everything</button>
    <button type="button" id="b-all">Expand everything</button>
    <nav aria-label="Archive"><a href="../INDEX.html">&larr; All chats</a></nav>
  </div>
</header>
<main id="main"><p class="mut">Loading this chat&hellip;</p><noscript><p>This page needs JavaScript to show the chat.</p></noscript></main>
<footer class="foot mut" id="f">Read-only copy made by hermes-logbook __VERSION__.</footer>
</div>
<script id="data" type="application/json">__DATA__</script>
<script>__SCRIPT__</script></body></html>
"""

_PAGE_JS = _ascii(_MD_JS + _LINKS_JS + r"""const $=id=>document.getElementById(id);
let D=null;
try{D=JSON.parse($('data').textContent);if(!D||!Array.isArray(D.turns))D=null}catch(e){D=null}
function shots(list){
  if(!list||!list.length)return '';
  return '<div class="shots">'+list.map(im=>{
    if(!im.src)return '<div class="shot-missing">Screenshot not available (it was no longer in Hermes\'s attachment folders and the chat had no usable copy of it, or screenshots are turned off).</div>';
    const has=im.text&&im.text.trim();
    const txt=has?'<details class="ocr"><summary>Text in screenshot</summary><pre>'+esc(im.text)+'</pre></details>':'';
    let size='';
    if(im.w>0&&im.h>0){const k=Math.min(1,460/im.h);size=' width="'+Math.round(im.w*k)+'" height="'+Math.round(im.h*k)+'"'}
    const alt=has?'Screenshot you attached (its text is in the fold below it)':'Screenshot you attached';
    return '<figure class="shot"><a href="'+esc(im.src)+'" target="_blank" rel="noopener noreferrer" title="Open full size"><img src="'+esc(im.src)+'"'+size+' loading="lazy" alt="'+alt+'"></a>'+txt+'</figure>';
  }).join('')+'</div>';
}
function reasonBox(r){return r&&r.trim()?'<details class="reason"><summary>Reasoning</summary><div>'+esc(r)+'</div></details>':''}
function item(w){
  if(w.k==='say')return '<div class="item say md">'+md(w.text)+'</div>';
  if(w.k==='reason')return '<details class="item"><summary><span class="ts">'+esc(w.ts)+'</span>Reasoning</summary><div class="md mut">'+md(w.text)+'</div></details>';
  if(w.k==='notice')return '<details class="item"><summary><span class="ts">'+esc(w.ts)+'</span>&#9432; '+esc(w.text)+'</summary>'+(w.detail?'<pre>'+esc(w.detail)+'</pre>':'')+'</details>';
  const first=(w.text||'').split('\n').find(x=>x.trim()&&!/^[\[{]\s*$/.test(x.trim()))||'';
  const label=w.k==='call'?'Tool call <b>'+esc(w.name)+'</b>':'Result of '+esc(w.name);
  return '<details class="item '+w.k+'"><summary><span class="ts">'+esc(w.ts)+'</span>'+label+' <span class="pv">'+esc(first.trim().slice(0,110))+'</span></summary><pre>'+esc(w.text)+'</pre></details>';
}
function workGroup(s){
  const tools=s.tools.slice(0,6).map(x=>esc(x[0])+' &times;'+x[1]).join(', ')+(s.tools.length>6?', &hellip;':'');
  return '<details class="work"><summary><b>Work</b> &middot; '+s.items.length+' step'+(s.items.length===1?'':'s')+(s.nCalls?' &middot; '+s.nCalls+' tool call'+(s.nCalls===1?'':'s')+' ('+tools+')':'')+(s.dur?' &middot; '+esc(s.dur):'')+'</summary><div class="inner">'+s.items.map(item).join('')+'</div></details>';
}
function userBox(u,label){return '<div class="msg user"><div class="hd"><span class="r">'+label+'</span><span>'+esc(u.ts)+'</span></div><div class="bd"><div class="md">'+md(u.text)+'</div>'+shots(u.images)+'</div></div>'}
function segs(list){return (list||[]).map(s=>s.k==='steer'?userBox(s,'USER <span class="sub">(sent while Hermes was working)</span>'):workGroup(s)).join('')}
function turnHTML(t){
  let s='';
  if(t.user)s+=userBox(t.user,'USER');
  else if(t.notice)s+='<details class="notice-start"><summary>&#9432; '+esc(t.notice.text)+' <span class="mut">'+esc(t.notice.ts)+'</span></summary>'+(t.notice.detail?'<pre>'+esc(t.notice.detail)+'</pre>':'')+'</details>';
  s+=segs(t.segs);
  if(t.final)s+='<div class="msg final"><div class="hd"><span class="r">ASSISTANT</span><span>'+esc(t.final.ts)+'</span></div><div class="bd"><div class="md">'+md(t.final.text)+'</div>'+reasonBox(t.final.reason)+'</div></div>';
  else if(t.failed)s+='<div class="msg failed"><div class="hd"><span class="r">TURN FAILED</span><span>'+esc(t.failed.ts)+'</span></div><div class="bd"><div>'+esc(t.failed.text)+'</div>'+(t.failed.detail?'<details class="reason"><summary>Details</summary><div>'+esc(t.failed.detail)+'</div></details>':'')+'</div></div>';
  else if(t.user)s+='<div class="noreply">(no final reply: interrupted, or still running when this copy was made)</div>';
  return s+segs(t.after);
}
function label(t){return t.user?t.user.text:(t.notice?'\u24d8 '+t.notice.text:'(start)')}
// A bot chat names its card; a chat that started cards or has helper chats lists them, folded.
function linksHTML(k){
  if(!isObj(k))return '';
  let h='';
  const b=k.bot;
  if(isObj(b)&&isObj(b.card)){const by=madeBy(b.by);h+='<p class="kwline">Bot chat <b>'+esc(b.label)+'</b> for the card '+cardA(b.card,'cards/')+(isObj(b.from)?', started from the chat '+chatA(b.from,'')+'.':' ('+(by?by+', so it':'so it')+' is listed in the Boards tab).')+'</p>'}
  const cards=objList(k.cards),help=objList(k.helpers);
  if(cards.length||help.length){
    const nb=cards.reduce((s,c)=>s+objList(c.rounds).length,0),parts=[];
    if(cards.length)parts.push(plural(cards.length,'card')+(nb?', '+plural(nb,'bot chat'):''));
    if(help.length)parts.push(plural(help.length,'helper chat'));
    h+='<details class="kw"><summary>Work started from this chat: '+parts.join(' \u00b7 ')+'</summary>'+cards.map(c=>cardBox(c,'cards/','')).join('')
      +(help.length?'<div class="cg"><div class="cg-h">Helper chats</div><span class="rounds">'+help.map(x=>chatA(x,'',esc(String(x.t).slice(0,60)))).join('')+'</span></div>':'')+'</details>';
  }
  return h;
}
function render(){
  document.title=D.title+' \u00b7 '+D.device;
  $('t').textContent=D.title;
  $('m').innerHTML='<b>'+esc(D.device)+'</b>'+(D.profile&&D.profile!=='default'?' &middot; profile '+esc(D.profile):'')+' &middot; '+esc(D.started)+' &rarr; '+esc(D.last)+' &middot; '+esc(D.source)+' &middot; '+esc(D.model)+' &middot; <code>'+esc(D.id)+'</code>';
  $('f').innerHTML='Read-only copy made by hermes-logbook '+esc(D.generator)+'. To continue this chat, open Hermes on '+esc(D.device)+'.';
  let out='';
  const basic=typeof D.basic==='string';
  if(basic)out+='<p class="mut">Basic view: this chat\'s export could not be read, so this page shows the text of Hermes\'s own HTML export of it, without screenshots.</p><pre class="basic">'+esc(D.basic)+'</pre>';
  if(D.system)out+='<details class="sys"><summary>System prompt ('+D.system.length.toLocaleString()+' characters)</summary><pre>'+esc(D.system)+'</pre></details>';
  if(D.turns.length>1)out+='<nav aria-label="Prompts in this chat"><details class="toc"><summary>Jump to prompt ('+D.turns.length+')</summary><ol>'+D.turns.map((t,k)=>'<li><a href="#turn-'+k+'">'+esc(label(t).replace(/\s+/g,' ').slice(0,120))+'</a></li>').join('')+'</ol></details></nav>';
  let n=0;
  D.turns.forEach((t,k)=>{
    const head=t.user?'Prompt '+(++n):(t.notice?'Notice':'');
    out+='<section class="turn" id="turn-'+k+'">'+(head?'<h2 class="turn-n">'+head+'</h2>':'')+turnHTML(t)+'</section>';
  });
  if(!D.turns.length&&!basic)out='<p class="mut">This chat has no messages to show.</p>';
  $('main').innerHTML=linksHTML(D.links)+out;
}
function broken(){
  document.title='Page could not be read';
  $('t').textContent='This page could not be read';
  $('main').innerHTML='<div class="bad-page" role="alert"><p>The chat data in this page is damaged or incomplete.</p><p>Rebuild the archive with <code>archive.py --full</code>, or ask Hermes to rebuild the logbook. Then reload this page.</p></div>';
}
if(D){try{render()}catch(e){broken()}}else broken();
function setAll(open){document.querySelectorAll('details').forEach(d=>{d.open=open})}
$('b-work').onclick=()=>document.querySelectorAll('details.work').forEach(d=>{d.open=true});
$('b-none').onclick=()=>setAll(false);
$('b-all').onclick=()=>setAll(true);
const hdr=document.querySelector('header');
function pad(){document.documentElement.style.scrollPaddingTop=(getComputedStyle(hdr).position==='sticky'?hdr.offsetHeight+8:0)+'px'}
pad();addEventListener('resize',pad);
if(location.hash){const el=document.getElementById(location.hash.slice(1));if(el)el.scrollIntoView()}
""")


def _fill(template: str, **parts) -> str:
    """Replace __NAME__ placeholders in one pass, so inserted text (chat titles!) is never re-scanned."""
    return re.sub(r"__([A-Z_]+)__", lambda m: parts.get(m.group(1), m.group(0)), template)


def _head(csp: str) -> str:
    return _fill(_HEAD, CSP=csp, VERSION=VERSION)


def render_page(data: dict) -> str:
    title = html.escape(f"{data['title']} · {data['device']}")
    return _fill(_PAGE, HEAD=_head(_CSP_PAGE.format(script=_script_hash(_PAGE_JS))), TITLE=title,
                 HEADING=html.escape(data["title"]), BASE_CSS=_BASE_CSS, LINKS_CSS=_LINKS_CSS, SCRIPT=_PAGE_JS, VERSION=VERSION,
                 DATA=_json_for_html(data))


# Card pages live in <device>/contents/cards/<board>/, three folders below INDEX.html.
_CARD_FOLDERS = ("contents", "cards", "<board>")
_CARD_PAGE = r"""<!doctype html>
<html lang="en"><head>
__HEAD__
<title>__TITLE__</title>
<style>__BASE_CSS__
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--bd);padding:12px 0 10px;margin-bottom:18px}
h1{font-size:20px;margin:0 0 4px;overflow-wrap:anywhere}
h2{font-size:15px;margin:24px 0 8px}
.meta{color:var(--mut);font-size:12.5px;overflow-wrap:anywhere}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;align-items:center}
.bar nav a{font-size:13px}
.st{display:inline-block;font-size:12.5px;font-weight:600;border:1px solid var(--acc);color:var(--acc);border-radius:10px;padding:0 8px}
.facts{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:0;font-size:14px}
.facts dt{color:var(--mut)}
.facts dd{margin:0;overflow-wrap:anywhere}
.box{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px 16px;margin:8px 0;overflow-wrap:anywhere}
.box>.hd{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 12px;font-size:12.5px;color:var(--mut);margin-bottom:4px}
.box>.hd b{color:var(--fg);font-weight:600}
.ev{margin:0;padding-left:22px;font-size:13.5px}
.empty{color:var(--mut);font-style:italic;font-size:13px;margin:4px 0}
pre{background:var(--code);border:1px solid var(--bd);border-radius:6px;padding:10px 12px;overflow:auto;font:12.5px/1.45 ui-monospace,SFMono-Regular,Consolas,Menlo,monospace;white-space:pre-wrap;word-break:break-word;max-height:600px}
pre code{border:0;padding:0;background:none}
.md table{border-collapse:collapse;margin:8px 0;display:block;overflow:auto}
.md th,.md td{border:1px solid var(--bd);padding:5px 9px;text-align:left;vertical-align:top}
.md th{background:var(--card2)}
.md .mdh{font-weight:700;margin:14px 0 6px;line-height:1.3}.md .mdh1{font-size:1.2em}.md .mdh2{font-size:1.07em}
.md p{margin:6px 0} .md ul,.md ol{margin:6px 0;padding-left:24px}
.md blockquote{margin:6px 0;padding:2px 12px;border-left:3px solid var(--bd);color:var(--mut)}
.md hr{border:0;border-top:1px solid var(--bd)}
.bad-page{border:1px solid var(--bad);border-left-width:4px;border-radius:8px;padding:10px 14px;background:var(--card)}
@media (max-width:640px),(max-height:520px){header{position:static}h1{font-size:18px}}
@media (max-width:480px){.facts{grid-template-columns:1fr}.facts dd{margin-bottom:6px}}
@media (max-width:640px),(pointer:coarse){
.bar nav a{display:inline-flex;align-items:center;min-height:44px;padding:0 6px}
.rel a{display:inline-flex;align-items:center;min-height:44px;padding-right:6px}
}
__LINKS_CSS__
</style></head><body><div class="wrap">
<header>
  <h1 id="t">__HEADING__</h1>
  <div class="meta" id="m"></div>
  <div class="bar"><nav aria-label="Archive"><a id="back" href="__BACK__">&larr; Back to the board</a></nav></div>
</header>
<main id="main"><p class="mut">Loading this card&hellip;</p><noscript><p>This page needs JavaScript to show the card.</p></noscript></main>
<footer class="foot mut" id="f">Read-only copy made by hermes-logbook __VERSION__.</footer>
</div>
<script id="data" type="application/json">__DATA__</script>
<script>__SCRIPT__</script></body></html>
"""

_CARD_JS = _ascii(_MD_JS + _LINKS_JS + r"""const $=id=>document.getElementById(id);
const CHATS='__CHATS__';
let D=null;
try{D=JSON.parse($('data').textContent);if(!D||D.kind!=='card'||!Array.isArray(D.comments))D=null}catch(e){D=null}
function rel(list){return list.map(c=>c.f?'<a href="'+esc(encodeURIComponent(c.f))+'">'+esc(c.t)+'</a>':esc(c.t)+' <span class="mut">(not in the archive)</span>').join(', ')}
function section(title,body){return '<section><h2>'+title+'</h2>'+body+'</section>'}
// Which chat or card this card came from, and its bot chats. CHATS is the way to the chat pages.
function linksHTML(k){
  if(!isObj(k))return '';
  const by=madeBy(k.by),r=objList(k.rounds);
  let h=isObj(k.from)?'Started from the chat '+chatA(k.from,CHATS)+'.':isObj(k.parent)?'Made from the card '+cardA(k.parent,'../')+'.':'No chat started this card'+(by?' ('+by+')':'')+'.';
  h+=' '+(r.length?'Bot chats for this card ('+r.length+'): '+rounds(r,CHATS):'No bot chats yet.');
  return '<section class="kw">'+(k.deleted===true?'<span class="badge">deleted in Hermes</span> ':'')+h+'</section>';
}
function none(text){return '<p class="empty">'+text+'</p>'}
function render(){
  document.title=D.title+' · '+D.board+' · '+D.device;
  $('t').textContent=D.title;
  $('m').innerHTML='Kanban card on <b>'+esc(D.device)+'</b> &middot; board '+esc(D.board)+' &middot; <code>'+esc(D.id)+'</code>';
  $('back').href=$('back').getAttribute('href')+'#boards/'+encodeURIComponent(D.device)+'/'+encodeURIComponent(D.boardSlug);
  $('f').innerHTML='Read-only copy made by hermes-logbook '+esc(D.generator)+'. To change this card, open Hermes on '+esc(D.device)+'.';
  let out=linksHTML(D.links)+'<dl class="facts"><dt>Status</dt><dd><span class="st">'+esc(stName(D.status))+'</span></dd>'
    +'<dt>Board</dt><dd>'+esc(D.board)+'</dd>'
    +'<dt>Assignee</dt><dd>'+(D.assignee?esc(D.assignee):'<span class="mut">nobody</span>')+'</dd>'
    +'<dt>Created</dt><dd>'+(D.created?esc(D.created):'<span class="mut">unknown</span>')+'</dd>'
    +'<dt>Completed</dt><dd>'+(D.completed?esc(D.completed):'<span class="mut">not completed</span>')+'</dd>'
    +(D.parents.length?'<dt>Parents</dt><dd class="rel">'+rel(D.parents)+'</dd>':'')
    +(D.children.length?'<dt>Children</dt><dd class="rel">'+rel(D.children)+'</dd>':'')+'</dl>';
  out+=section('Body',D.body?'<div class="box md">'+md(D.body)+'</div>':none('No body.'));
  if(D.result)out+=section('Result','<div class="box md">'+md(D.result)+'</div>');
  out+=section('Comments ('+D.comments.length+')',D.comments.length?D.comments.map(c=>'<div class="box"><div class="hd"><b>'+esc(c.author)+'</b><span>'+esc(c.ts)+'</span></div><div class="md">'+md(c.text)+'</div></div>').join(''):none('No comments.'));
  out+=section('Runs ('+D.runs.length+')',D.runs.length?D.runs.map(r=>'<div class="box"><div class="hd"><b>Run '+esc(r.id)+' &middot; '+esc(r.profile||'no profile')+' &middot; '+esc(r.outcome)+'</b><span>'+esc(r.start||'start unknown')+' &rarr; '+esc(r.end||'not ended')+'</span></div>'+(r.summary?'<div class="md">'+md(r.summary)+'</div>':'')+'</div>').join(''):none('No runs.'));
  out+=section('Events ('+D.events.length+')',D.events.length?'<ul class="ev">'+D.events.map(e=>'<li><span class="mut">'+esc(e.ts)+'</span> '+esc(e.kind)+'</li>').join('')+'</ul>':none('No events.'));
  $('main').innerHTML=out;
}
function broken(){
  document.title='Page could not be read';
  $('t').textContent='This page could not be read';
  $('main').innerHTML='<div class="bad-page" role="alert"><p>The card data in this page is damaged or incomplete.</p><p>Rebuild the archive with <code>archive.py --full</code>, or ask Hermes to rebuild the logbook. Then reload this page.</p></div>';
}
if(D){try{render()}catch(e){broken()}}else broken();
""").replace("__CHATS__", "../" * (len(_CARD_FOLDERS) - 1))  # chat pages sit in contents/


def render_card_page(data: dict) -> str:
    title = html.escape(f"{data['title']} · {data['board']} · {data['device']}")
    return _fill(_CARD_PAGE, HEAD=_head(_CSP_PAGE.format(script=_script_hash(_CARD_JS))), TITLE=title,
                 HEADING=html.escape(data["title"]), BASE_CSS=_BASE_CSS, LINKS_CSS=_LINKS_CSS, SCRIPT=_CARD_JS,
                 VERSION=VERSION,
                 BACK="../" * len(_CARD_FOLDERS) + "INDEX.html",  # built from the page's depth
                 DATA=_json_for_html(data))


_INDEX = r"""<!doctype html>
<html lang="en"><head>
__HEAD__
<title>__TITLE__</title>
<style>__BASE_CSS__
[hidden]{display:none!important}
/* INDEX.html uses the whole window so a board's columns fit; text-heavy parts keep a reading width. */
.wrap{max-width:none}
header{padding:18px 0 2px}
h1{font-size:22px;margin:0 0 4px}
#sub{max-width:100ch}
.top{display:flex;gap:8px;flex-wrap:wrap;align-items:flex-end;margin:14px 0 8px}
.chip[aria-pressed="true"]{border-color:var(--acc);color:var(--acc);font-weight:600;box-shadow:inset 0 0 0 1px var(--acc)}
.fld{flex:1 1 260px;display:flex;flex-direction:column;gap:4px;min-width:0;max-width:640px}
.fld.sel{flex:0 1 260px}
.fld label{font-size:13px;color:var(--mut)}
input,select{width:100%;padding:8px 12px;border-radius:8px;border:1px solid var(--ctl);background:var(--card);color:var(--fg);font:inherit}
.chk{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--mut);padding:8px 4px;cursor:pointer}
.chk input{width:18px;height:18px;min-height:0;margin:0;padding:0;accent-color:var(--acc)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--bd);border-radius:10px;overflow:hidden;margin-top:10px}
th,td{padding:8px 12px;border-bottom:1px solid var(--bd);text-align:left;font-size:14px;vertical-align:top}
th{color:var(--mut);font-size:12px;font-weight:600}
td.n{color:var(--mut);white-space:nowrap}
/* width:1% with nowrap shrinks the short columns to their content, so Title gets the spare width. */
@media (min-width:601px){table.list td.n{width:1%}}
tr:hover td{background:rgba(127,127,127,.06)}
a{text-decoration:none} a:hover{text-decoration:underline}
.badge{display:inline-block;font-size:11px;color:var(--mut);border:1px solid var(--bd);border-radius:10px;padding:0 7px;margin-left:6px}
.res{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px 14px;margin:10px 0}
.res .snip{color:var(--mut);font-size:13.5px;margin-top:4px;white-space:pre-wrap;overflow-wrap:anywhere;max-width:100ch}
mark{background:rgba(227,179,65,.35);color:var(--fg);border-radius:3px}
.warn{color:var(--mut);font-size:13px;margin-top:6px}
.err{border:1px solid var(--bad);border-left-width:4px;border-radius:8px;padding:10px 14px;margin:10px 0;background:var(--card)}
:root{--rail:#141a23;--st-triage:#6e7681;--st-todo:#8b949e;--st-scheduled:#a78bfa;--st-ready:#60a5fa;--st-running:#34d399;--st-blocked:#f87171;--st-review:#fbbf24;--st-done:#6e7681;--st-archived:#484f58}
@media (prefers-color-scheme: light){:root{--rail:#eceff2;--st-triage:#6e7781;--st-todo:#59636e;--st-scheduled:#7c3aed;--st-ready:#2563eb;--st-running:#059669;--st-blocked:#dc2626;--st-review:#b45309;--st-done:#6e7781;--st-archived:#808994}}
.kanban{display:flex;gap:12px;overflow-x:auto;margin-top:10px;padding-bottom:8px}
.col{flex:1 1 0;background:var(--card2);border:1px solid var(--bd);border-radius:10px;padding:8px 10px 10px;min-width:180px;max-width:480px}
.vh{position:absolute;width:1px;height:1px;margin:-1px;padding:0;border:0;overflow:hidden;clip:rect(0 0 0 0);clip-path:inset(50%);white-space:nowrap}
/* An empty column is a narrow rail (dot and sideways name), as on the Hermes desktop board. --mut on
   --rail stays above 4.5:1 in both themes. Rail h2 rules need .col.rail to beat the later .col h2. */
.col.rail{flex:0 0 2rem;min-width:0;width:2rem;padding:8px;border:0;border-radius:8px;background:var(--rail);display:flex;flex-direction:column;align-items:center}
.col.rail h2{display:flex;flex-direction:column;align-items:center;gap:6px;margin:0;font-size:11px;font-weight:600;letter-spacing:.025em;text-transform:uppercase;line-height:1.2}
.rail .dot{flex:none;width:8px;height:8px;margin:6px 0;border-radius:50%;background:var(--st-todo)}
.rail .vl{writing-mode:vertical-rl}
.st-triage .dot{background:var(--st-triage)}
.st-scheduled .dot{background:var(--st-scheduled)}
.st-ready .dot{background:var(--st-ready)}
.st-running .dot{background:var(--st-running)}
.st-blocked .dot{background:var(--st-blocked)}
.st-review .dot{background:var(--st-review)}
.st-done .dot{background:var(--st-done)}
.st-archived .dot{background:var(--st-archived)}
.col h2{font-size:13px;font-weight:600;color:var(--mut);margin:2px 2px 8px}
.col h2 .n{font-weight:400}
.col ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.tile{display:block;background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:8px 10px;color:var(--fg)}
.tile:hover{border-color:var(--ctl);text-decoration:none}
.tile .tt{font-weight:600;overflow-wrap:anywhere}
.tile .sum{display:block;color:var(--mut);font-size:13px;margin-top:2px;overflow-wrap:anywhere}
.tile .tm{display:block;color:var(--mut);font-size:12px;margin-top:4px}
.tile .badge{margin-left:0;margin-top:4px}
.fold{margin-left:10px;font-size:12.5px;line-height:1.7;padding:0 10px 0 8px;border-radius:10px;border:1px solid var(--ctl);background:transparent;color:var(--fg);white-space:nowrap;min-height:0}
.fold::before{content:"\25B8";display:inline-block;width:1.1em;font-size:1.15em}
.fold[aria-expanded="true"]::before{content:"\25BE"}
.fold:hover,.fold[aria-expanded="true"]{border-color:var(--acc)}
tr:has(+ tr.sub:not([hidden]))>td{background:var(--card2)}
tr.sub>td{background:var(--card2);padding:2px 14px 12px 14px}
tr.sub>td:first-child{padding:0}
.cg{margin:0 0 8px;padding:8px 12px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--card)}
.cg-h{font-size:13.5px;margin-bottom:7px}
.cg-h .badge{margin-left:8px}
.badge.s-running,.badge.s-ready,.badge.s-review{border-color:var(--acc);color:var(--acc)}
.badge.s-blocked{border-color:var(--bad);color:var(--bad)}
.rounds{display:flex;flex-wrap:wrap;gap:6px 8px}
.rounds a{font-size:12.5px;padding:2px 9px;border:1px solid var(--bd);border-radius:8px;background:var(--card2);text-decoration:none}
.rounds a:hover,.rounds a:focus-visible{border-color:var(--acc)}
@media (max-width:600px){
table.list,table.list tbody{display:block}
table.list thead{display:none}
table.list tr{display:flex;flex-wrap:wrap;gap:2px 14px;padding:6px 14px 10px;border-bottom:1px solid var(--bd)}
table.list td{display:block;border:0;padding:0;font-size:13px}
table.list td.ttl{order:-1;flex:1 0 100%;font-size:15px}
table.list td.n::before{content:attr(data-l) ": "}
table.list td.n:empty{display:none}
.kanban{display:block;overflow:visible}
.col{margin-bottom:10px;min-width:0;max-width:none}
.col.rail{width:auto;padding:8px 12px;align-items:flex-start}
.col.rail h2{flex-direction:row;gap:8px}
.rail .dot{margin:0}
.rail .vl{writing-mode:horizontal-tb}
}
@media (max-width:640px),(pointer:coarse){
button{min-height:44px;padding:0 14px}
input,select{min-height:44px}
.chk{min-height:44px;padding:0 4px}
.chk input{width:22px;height:22px;min-height:0}
table.list td.ttl>a,.res>a{display:block;padding:11px 0;line-height:22px}
.fold{min-height:44px;margin:0}
.rounds a{display:inline-flex;align-items:center;min-height:44px}
.tile{min-height:44px;padding:11px 12px}
}
</style></head><body><div class="wrap">
<header>
<h1>Hermes Logbook</h1>
<p class="mut" id="sub">Read-only copies of your Hermes chats and Kanban boards. To continue a chat or change a card, open Hermes on that device.</p>
</header>
<main>
<div class="top" id="views" role="group" aria-label="Show"></div>
<div class="top" id="chips" role="group" aria-label="Show chats from"></div>
<div class="top" id="grp-ui"><label class="chk"><input type="checkbox" id="flat"> Show every bot chat as its own row</label></div>
<div class="top" id="boards-ui" hidden>
  <div class="fld sel"><label for="bd">Device</label><select id="bd"></select></div>
  <div class="fld sel"><label for="bb">Board</label><select id="bb"></select></div>
  <label class="chk"><input type="checkbox" id="ba"> Show archived</label>
</div>
<div class="top">
  <div class="fld" id="q-fld"><label for="q">Filter by title</label><input id="q" autocomplete="off"></div>
  <div class="fld"><label for="s">Search inside all chats and cards</label><input id="s" placeholder="prompts, answers, screenshot text, cards" autocomplete="off"></div>
</div>
<div id="out"><p class="mut">Loading the chat list&hellip;</p><noscript><p>This page needs JavaScript to list your chats and boards.</p></noscript></div>
<div class="warn" id="warn"></div>
</main>
<footer class="foot mut">Made by hermes-logbook __VERSION__.</footer>
</div>
<script id="cfg" type="application/json">__CFG__</script>
<script>__SCRIPT__</script></body></html>
"""

_INDEX_JS = _ascii(r"""
// Safety: every value from the data files goes through esc() before it is put into innerHTML.
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
const $=id=>document.getElementById(id);
const C=JSON.parse($('cfg').textContent);
// Data by the folder each file was loaded from, never by the device name written inside it: a renamed or
// copied folder (a sync tool's conflict copy, a restored backup) still names the device it came from.
const L={catalog:{},search:{},boards:{},cardsearch:{},links:{}};
const SUB='Read-only copies of your Hermes chats and Kanban boards. To continue a chat or change a card, open Hermes on that device.';
const NAMES={triage:'Triage',todo:'Todo',scheduled:'Scheduled',ready:'Ready',running:'Running',blocked:'Blocked',review:'Review',done:'Done',archived:'Archived'};
let view='chats',dev='*',bdev='',bslug='',showArch=false;
const loads={},waiting={},queue=[];let busy=false;
function base(d){return d===C.self?'':'../'+encodeURIComponent(d)+'/'}
// Card paths come from data files other devices sync in: only "<board>/<card>.html" names this tool makes
// become links, so a ".." in a changed file cannot point outside the archive.
const CARD_FILE=/^[a-z0-9_-]+\/[a-z0-9][a-z0-9_-]*\.html$/;
function cardHref(d,f){return CARD_FILE.test(String(f))?base(d)+'contents/cards/'+String(f).split('/').map(encodeURIComponent).join('/'):'#'}
function stName(s){return Object.prototype.hasOwnProperty.call(NAMES,s)?NAMES[s]:String(s)}
// Data files come from other devices and may be damaged or from another version: every entry is checked.
function obj(x){return x!==null&&typeof x==='object'&&!Array.isArray(x)}
function objs(x){return Array.isArray(x)?x.filter(obj):[]}
function num(x){return typeof x==='number'&&isFinite(x)?x:0}
function chatsOf(d){const c=L.catalog[d];return c?objs(c.chats).filter(x=>typeof x.f==='string'):[]}
// Every data file writes into window.LOGBOOK, so they load one at a time: each starts from an empty slot,
// and the one object it put there is filed under its folder.
function next(){
  if(busy||!queue.length)return;
  busy=true;
  const [k,d,done]=queue.shift(),W=window.LOGBOOK=window.LOGBOOK||{};
  W[k]={};
  const s=document.createElement('script');
  s.src=base(d)+'contents/data/'+k+'.js';
  s.onload=s.onerror=()=>{
    const got=obj(W[k])?Object.keys(W[k]).map(n=>W[k][n]):[];
    if(got.length===1&&obj(got[0]))L[k][d]=got[0];
    W[k]={};s.remove();busy=false;next();done();
  };
  document.head.appendChild(s);
}
// Each data file kind is fetched once per device; callers that arrive while it loads wait for it.
function load(kinds,cb){
  const need=kinds.filter(k=>loads[k]!=='done');
  if(!need.length){cb();return}
  let left=need.length;
  need.forEach(k=>{
    (waiting[k]=waiting[k]||[]).push(()=>{if(--left===0)cb()});
    if(loads[k])return;
    loads[k]='loading';
    let n=C.devices.length;
    C.devices.forEach(d=>queue.push([k,d,()=>{if(--n===0){loads[k]='done';const w=waiting[k];waiting[k]=[];w.forEach(f=>f())}}]));
  });
  next();
}
function fmt(t){t=num(t);if(!t)return '';const d=new Date(t*1000);if(isNaN(d.getTime()))return '';const p=n=>String(n).padStart(2,'0');return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes())}
// #boards/<device>/<board> opens the Boards view; card pages link back this way.
function readHash(){
  const h=location.hash||'';
  const m=/^#boards(?:\/([^\/]*)(?:\/([^\/]*))?)?$/.exec(h);
  if(!m){if(h==='#chats')view='chats';return}
  view='boards';
  try{bdev=decodeURIComponent(m[1]||'');bslug=decodeURIComponent(m[2]||'')}catch(e){bdev='';bslug=''}
}
function setHash(){
  const h=view==='boards'?'#boards/'+encodeURIComponent(bdev)+'/'+encodeURIComponent(bslug):'#chats';
  if(location.hash!==h){try{history.replaceState(null,'',h)}catch(e){}}
}
function rows(){
  const out=[];
  C.devices.forEach(d=>chatsOf(d).forEach(x=>out.push(Object.assign({},x,{dev:d}))));
  return out.sort((a,b)=>num(b.l)-num(a.l));
}
function pressed(on,text,attr){return '<button type="button" class="chip" aria-pressed="'+on+'" '+attr+'>'+(on?'<span aria-hidden="true">&#10003; </span>':'')+text+'</button>'}
function views(){
  const el=$('views');
  el.innerHTML=pressed(view==='chats','Chats','data-v="chats"')+pressed(view==='boards','Boards','data-v="boards"');
  el.querySelectorAll('button').forEach(b=>{b.onclick=()=>{
    view=b.getAttribute('data-v');render();
    const again=el.querySelector('[data-v="'+view+'"]');if(again)again.focus();
  }});
}
function chips(all){
  const counts={};all.forEach(r=>{counts[r.dev]=(counts[r.dev]||0)+1});
  const chip=(d,text)=>pressed(dev===d,text,'data-d="'+esc(d)+'"');
  let h=chip('*','All devices ('+all.length+')');
  C.devices.forEach(d=>{h+=chip(d,esc(d)+' ('+(counts[d]||0)+')')});
  const el=$('chips');el.innerHTML=h;
  el.querySelectorAll('button').forEach(b=>{b.onclick=()=>{
    dev=b.getAttribute('data-d');render();
    const again=[...el.querySelectorAll('button')].find(x=>x.getAttribute('data-d')===dev);if(again)again.focus();
  }});
}
let G=null,FK=[];
const FOLD=Object.create(null);
function plural(n,w){return n+' '+w+(n===1?'':'s')}
function baseTitle(t){return String(t).replace(/\s+#\d+$/,'').replace(/\s*\u2026+$/,'')}
// links.js of each device names, for each Kanban card, its bot chats and the chat that started it or an
// ancestor card. Bot chats fold under that chat; a card no chat started keeps its bot chats in the Boards view.
// Another device's file only links that device's own bot chats, each to one card, and a card only to a chat
// that is a row of its own; bot chats it does not link are grouped by card title.
function grouping(all){
  const M=()=>Object.create(null);
  const byKey=M(),cards=M(),extra=M(),byFile=M(),inGroup=M(),kids=M(),kidOf=M(),under=M(),ctx=M(),gone=M(),tops=[];
  all.forEach(r=>{byKey[r.dev+'|'+r.k]=r});
  const str=x=>typeof x==='string'?x:'';
  C.devices.forEach(d=>{const Lk=L.links[d];if(!obj(Lk)||!obj(Lk.cards))return;
    (Array.isArray(Lk.gone)?Lk.gone:[]).forEach(k=>{gone[d+'|'+str(k)]=1});
    Object.keys(Lk.cards).forEach(id=>{const c=Lk.cards[id];if(!obj(c))return;
      const g={id,dev:d,t:str(c.t)||id,st:str(c.st),f:str(c.f),origin:str(c.origin),del:c.del===true,chats:[],l:0};
      (Array.isArray(c.chats)?c.chats:[]).forEach(k=>{const key=d+'|'+str(k),r=byKey[key];if(r&&r.src==='kanban'&&!inGroup[key]){g.chats.push(r);inGroup[key]=g}});
      cards[d+'|'+id]=g;if(g.f)byFile[d+'|'+g.f]=g;});});
  const group=(id,o)=>extra[id]||(extra[id]=Object.assign({id:'',st:'',f:'',origin:'',chats:[],l:0},o));
  all.forEach(r=>{const key=r.dev+'|'+r.k;if(inGroup[key])return;
    let g=null;
    // A bot chat whose card Hermes deleted, kept with --keep-deleted, gets a title row of its own.
    if(r.src==='kanban'){const x=!!gone[key];g=group(r.dev+'|'+(x?1:0)+baseTitle(r.t),{dev:r.dev,t:baseTitle(r.t),kind:x?'gone':''})}
    else if(r.src==='oneshot')g=group(r.dev+'\u0000oneshot',{dev:r.dev,t:'One-off bot runs',kind:'oneshot'});
    if(g){g.chats.push(r);inGroup[key]=g}});
  // A helper chat folds under the nearest chat above it that is a row (not under a bot chat, not in a loop).
  all.forEach(r=>{const key=r.dev+'|'+r.k;if(r.src!=='subagent'||inGroup[key])return;
    let p=r,top=null;const seen=new Set([key]);
    while(p&&p.src==='subagent'&&typeof p.par==='string'){const pk=r.dev+'|'+p.par,q=byKey[pk];
      if(!q||inGroup[pk])break;if(seen.has(pk)){top=null;break}seen.add(pk);top=q;p=q}
    if(top){kidOf[key]=top;(kids[top.dev+'|'+top.k]=kids[top.dev+'|'+top.k]||[]).push(r)}});
  Object.keys(cards).forEach(id=>{const g=cards[id],ok=!!(g.origin&&byKey[g.dev+'|'+g.origin]&&!inGroup[g.dev+'|'+g.origin]&&!kidOf[g.dev+'|'+g.origin]);
    g.l=g.chats.reduce((m,r)=>Math.max(m,num(r.l)),0);
    g.from=ok?byKey[g.dev+'|'+g.origin]:null;g.board=!ok;
    if(ok)(under[g.dev+'|'+g.origin]=under[g.dev+'|'+g.origin]||[]).push(g);  // links.js order: oldest card first, as on the chat page
    g.chats.forEach(r=>{ctx[r.dev+'|'+r.k]='card: '+g.t.slice(0,50)+(ok?' · from: '+String(g.from.t).slice(0,40):' · in Boards')})});
  Object.keys(extra).forEach(id=>{const g=extra[id];g.chats.sort((a,b)=>num(a.l)-num(b.l));g.l=g.chats.reduce((m,r)=>Math.max(m,num(r.l)),0);if(g.kind!=='oneshot')tops.push(g);
    g.chats.forEach(r=>{ctx[r.dev+'|'+r.k]=g.kind==='oneshot'?'one-off bot run':'card: '+g.t.slice(0,50)})});
  Object.keys(kidOf).forEach(k=>{ctx[k]='helper chat of: '+String(kidOf[k].t).slice(0,40)});
  return {byKey,inGroup,kids,kidOf,under,tops,ctx,byFile};
}
function roundsHTML(list,plain){const n=Object.create(null);return '<span class="rounds">'+list.map(r=>{const p=r.p||'bot';n[p]=(n[p]||0)+1;
  return '<a href="'+base(r.dev)+'contents/'+encodeURIComponent(r.f)+'" title="'+esc(fmt(r.l)+' · '+plural(num(r.n),'message'))+'">'+(plain?esc(String(r.t).slice(0,60)):esc(p)+' '+n[p])+'</a>'}).join('')+'</span>'}
function cardHTML(g){
  const head=CARD_FILE.test(g.f)?'<a href="'+esc(cardHref(g.dev,g.f))+'">'+esc(g.t)+'</a>':esc(g.t);
  const badge=g.st?'<span class="badge'+(Object.prototype.hasOwnProperty.call(NAMES,g.st)?' s-'+g.st:'')+'">'+esc(stName(g.st))+'</span>':'';
  return '<div class="cg"><div class="cg-h">'+head+badge+(g.del?'<span class="badge">deleted in Hermes</span>':'')+' <span class="mut">'+(g.chats.length?plural(g.chats.length,'bot chat'):'no bot chats yet')+'</span></div>'+(g.chats.length?roundsHTML(g.chats):'')+'</div>';
}
// A fold keeps being open or closed by hand across redraws; otherwise a filter match inside it opens it.
function foldBtn(rk,label,auto){const n=FK.push(rk)-1,open=rk in FOLD?FOLD[rk]:auto;
  return {open,id:'fx-'+n,html:'<button type="button" class="fold" aria-expanded="'+open+'" aria-controls="fx-'+n+'" data-n="'+n+'">'+esc(label)+'</button>'}}
function subRow(f,ncol,inner){return '<tr role="row" class="sub" id="'+f.id+'"'+(f.open?'':' hidden')+'><td role="cell" class="n"></td><td role="cell" colspan="'+(ncol-1)+'">'+inner+'</td></tr>'}
// Board tiles: the card's bot chats and the chat that started it.
function botCount(x){const g=G&&G.byFile[bdev+'|'+String(x.f)];if(!g)return '';
  return (g.chats.length?' &middot; '+plural(g.chats.length,'bot chat'):'')+(g.from?' &middot; from chat: '+esc(String(g.from.t).slice(0,40)):'')}
function chatList(all,selfMissing){
  const q=$('q').value.trim().toLowerCase(),flat=$('flat').checked,has=t=>String(t).toLowerCase().includes(q);
  const prof=all.some(r=>r.p&&r.p!=='default'),ncol=prof?6:5;
  let items=[];
  if(flat)items=all.map(r=>({r,cards:[],kids:[]}));
  else{
    all.forEach(r=>{const key=r.dev+'|'+r.k;if(!G.inGroup[key]&&!G.kidOf[key])items.push({r,cards:G.under[key]||[],kids:G.kids[key]||[]})});
    G.tops.forEach(g=>items.push({g}));
    items.sort((a,b)=>(b.r?num(b.r.l):b.g.l)-(a.r?num(a.r.l):a.g.l));
  }
  const list=items.filter(it=>{const d=it.r?it.r.dev:it.g.dev;if(dev!=='*'&&d!==dev)return false;if(!q)return true;
    return it.r?has(it.r.t)||it.cards.some(g=>has(g.t)):has(it.g.t)});
  if(!all.length)return selfMissing?'':'<p class="mut">No chats archived yet.</p>';
  let fb=0,fk=0,fbd=0,one=0;
  if(!flat)(dev==='*'?all:all.filter(r=>r.dev===dev)).forEach(r=>{const key=r.dev+'|'+r.k,g=G.inGroup[key];
    if(G.kidOf[key])fk++;else if(r.src==='oneshot')one++;else if(g&&g.board)fbd++;else if(g&&g.from)fb++});
  const hidden=one?' '+plural(one,'one-off bot run')+(one===1?' is':' are')+' hidden: tick Show every bot chat as its own row, or search, to see '+(one===1?'it':'them')+'.':'';
  if(!list.length)return '<p class="mut">'+(q?'No chats match this filter.':'No chats to list.')+hidden+'</p>';
  const folded=(fb?plural(fb,'bot chat'):'')+(fb&&fk?' and ':'')+(fk?plural(fk,'helper chat'):'');
  let h='<p class="mut" role="status">'+(flat?'Every chat is listed as its own row.':plural(list.length,'row')+'.'
    +(folded?' '+folded+(fb+fk===1?' is':' are')+' folded under the chat they came from.':'')
    +(fbd?' '+plural(fbd,'bot chat')+' of cards no chat started '+(fbd===1?'is':'are')+' in the <a href="#boards">Boards tab</a>, on their card.':'')+hidden)+'</p>';
  const cell=(l,v)=>'<td role="cell" class="n" data-l="'+l+'">'+v+'</td>';
  h+='<table class="list" role="table"><thead role="rowgroup"><tr role="row"><th role="columnheader">Last active</th><th role="columnheader">Title</th><th role="columnheader">Device</th>'+(prof?'<th role="columnheader">Profile</th>':'')+'<th role="columnheader">Source</th><th role="columnheader">Messages</th></tr></thead><tbody role="rowgroup">';
  FK=[];
  list.forEach(it=>{
    if(it.r){
      const r=it.r,par=flat&&r.par&&G.byKey[r.dev+'|'+r.par];
      let b='';if(r.fb)b+='<span class="badge" title="Made from Hermes&#39;s own export, because this tool could not read the chat&#39;s normal export">basic view</span>';if(r.del)b+='<span class="badge">deleted in Hermes</span>';if(r.arch)b+='<span class="badge">archived in Hermes</span>';
      if(par)b+='<span class="badge">continued from: '+esc(String(par.t).slice(0,40))+'</span>';
      const nb=it.cards.reduce((s,g)=>s+g.chats.length,0),nk=it.kids.length;
      let fold='',sub='';
      if(it.cards.length||nk){
        const lab=[];if(it.cards.length)lab.push(plural(it.cards.length,'card')+(nb?' · '+plural(nb,'bot chat'):''));if(nk)lab.push(plural(nk,'helper chat'));
        const f=foldBtn('c'+r.dev+'|'+r.k,lab.join(' · '),!!q&&!has(r.t));fold=f.html;
        sub=subRow(f,ncol,it.cards.filter(g=>!q||has(r.t)||has(g.t)).map(cardHTML).join('')+(nk?'<div class="cg"><div class="cg-h">Helper chats</div>'+roundsHTML(it.kids,true)+'</div>':''));
      }
      h+='<tr role="row">'+cell('Last active',fmt(r.l))+'<td role="cell" class="ttl"><a href="'+base(r.dev)+'contents/'+encodeURIComponent(r.f)+'">'+esc(r.t)+'</a>'+b+fold+'</td>'+cell('Device',esc(r.dev))+(prof?cell('Profile',esc(r.p)):'')+cell('Source',esc(r.src))+cell('Messages',esc(r.n))+'</tr>'+sub;
    }else{
      const g=it.g,profs=[...new Set(g.chats.map(c=>String(c.p)))].join(', '),msgs=g.chats.reduce((s,c)=>s+num(c.n),0);
      const f=foldBtn('g'+g.dev+'|'+g.kind+'|'+g.t,plural(g.chats.length,'bot chat'),false);
      h+='<tr role="row" class="cardrow">'+cell('Last active',fmt(g.l))+'<td role="cell" class="ttl">'+esc(g.t)+'<span class="badge">'+(g.kind==='gone'?'card deleted in Hermes':'Kanban card')+'</span>'+f.html+'</td>'+cell('Device',esc(g.dev))+(prof?cell('Profile',esc(profs)):'')+cell('Source','kanban')+cell('Messages',esc(msgs))+'</tr>'+subRow(f,ncol,'<div class="cg">'+roundsHTML(g.chats)+'</div>');
    }
  });
  return h+'</tbody></table>';
}
function render(){
  const boards=view==='boards';
  views();
  $('chips').hidden=boards;$('q-fld').hidden=boards;$('boards-ui').hidden=!boards;$('grp-ui').hidden=boards;
  const all=rows();G=grouping(all);if(!boards)chips(all);
  const missing=C.devices.filter(d=>!L.catalog[d]);
  const others=missing.filter(d=>d!==C.self);
  $('warn').textContent=others.length?('Not available (not synced yet, never archived, or damaged): '+others.join(', ')):'';
  const meta=C.devices.map(d=>{const c=L.catalog[d];return c?esc(d)+' updated '+esc(c.updated):''}).filter(Boolean).join(' &middot; ');
  $('sub').innerHTML=SUB+(meta?'<br>'+meta:'');
  if($('s').value.trim()){doSearch();return}
  if(boards){renderBoards();return}
  setHash();
  const selfMissing=missing.includes(C.self);
  let h=selfMissing?'<div class="err" role="alert"><p>The chat list of this device ('+esc(C.self)+') could not be loaded. Run <code>archive.py</code>, or ask Hermes to refresh the logbook. Then reload this page.</p></div>':'';
  $('out').innerHTML=h+chatList(all,selfMissing);
  $('out').querySelectorAll('button.fold').forEach(b=>{b.onclick=()=>{
    const on=b.getAttribute('aria-expanded')!=='true',t=$(b.getAttribute('aria-controls'));
    b.setAttribute('aria-expanded',String(on));if(t)t.hidden=!on;FOLD[FK[+b.getAttribute('data-n')]]=on;
  }});
}
function boardsOf(d){const b=L.boards[d];return b?objs(b.boards).filter(x=>typeof x.slug==='string'):[]}
function tileHTML(x){
  const when=x.c?fmt(x.c).slice(0,10):'';
  return '<li><a class="tile" href="'+esc(cardHref(bdev,x.f))+'"><span class="tt">'+esc(x.t)+'</span>'
    +(x.s?'<span class="sum">'+esc(x.s)+'</span>':'')
    +'<span class="tm">'+(x.a?esc(x.a):'unassigned')+(when?' &middot; created '+esc(when):'')+botCount(x)+'</span>'
    +(x.del?'<span class="badge">deleted in Hermes</span>':'')+'</a></li>';
}
function renderBoards(){
  if(loads.boards!=='done'){$('out').innerHTML='<p class="mut">Loading the boards&hellip;</p>';load(['boards'],render);return}
  const devs=C.devices.filter(d=>boardsOf(d).length);
  const without=C.devices.filter(d=>L.catalog[d]&&!L.boards[d]);
  $('warn').textContent=without.length?('No boards from: '+without.join(', ')+' (Kanban is turned off there, it runs an older logbook, or it has not synced yet).'):'';
  if(!devs.includes(bdev))bdev=devs.includes(C.self)?C.self:(devs[0]||'');
  const list=boardsOf(bdev);
  if(!list.some(b=>b.slug===bslug))bslug=list.length?list[0].slug:'';
  $('bd').innerHTML=devs.map(d=>'<option value="'+esc(d)+'"'+(d===bdev?' selected':'')+'>'+esc(d)+'</option>').join('');
  $('bb').innerHTML=list.map(b=>'<option value="'+esc(b.slug)+'"'+(b.slug===bslug?' selected':'')+'>'+esc(b.name)+'</option>').join('');
  $('bd').disabled=!devs.length;$('bb').disabled=!list.length;$('ba').checked=showArch;
  setHash();
  const B=list.find(b=>b.slug===bslug);
  if(!B){$('out').innerHTML='<p class="mut">No Kanban boards archived yet.</p>';return}
  const cols=(Array.isArray(B.cols)?B.cols:Object.keys(NAMES)).filter(c=>c!=='archived');
  if(showArch)cols.push('archived');
  const by={};cols.forEach(c=>{by[c]=[]});
  objs(B.cards).forEach(x=>{if(Object.prototype.hasOwnProperty.call(by,x.st))by[x.st].push(x)});
  let h='<div class="kanban" role="region" tabindex="0" aria-label="Columns of the board '+esc(B.name)+'">';
  cols.forEach((c,i)=>{h+=colHTML(c,i,by[c].sort((a,b)=>num(b.c)-num(a.c)))});
  $('out').innerHTML=h+'</div>';
}
// Statuses come from synced data files, so only Hermes's own names become a class; others get todo's grey.
function colClass(c,n){return n?'col':'col rail st-'+(Object.prototype.hasOwnProperty.call(NAMES,c)?c:'other')}
function colHTML(c,i,tiles){
  const name=esc(stName(c)),open='<section class="'+colClass(c,tiles.length)+'" aria-labelledby="col-'+i+'"><h2 id="col-'+i+'">';
  if(!tiles.length)return open+'<span class="dot" aria-hidden="true"></span><span class="vl" aria-hidden="true">'+name+'</span><span class="vh">'+name+', 0 cards</span></h2></section>';
  return open+name+' <span class="n">('+tiles.length+')</span></h2><ul>'+tiles.map(tileHTML).join('')+'</ul></section>';
}
function hl(text,words){
  if(!words.length)return esc(text);
  const re=new RegExp('('+words.map(w=>w.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')).join('|')+')','gi');
  return text.split(re).map((p,i)=>i%2?'<mark>'+esc(p)+'</mark>':esc(p)).join('');
}
function snippet(txt,at){const a=Math.max(0,at-90);return (a?'…':'')+txt.slice(a,a+260).replace(/\s+/g,' ')+(a+260<txt.length?'…':'')}
function doSearch(){
  if(loads.search!=='done'||loads.cardsearch!=='done'){$('out').innerHTML='<p class="mut">Loading search data&hellip;</p>';load(['search','cardsearch'],render);return}
  const words=$('s').value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const only=view==='chats'?dev:'*';
  const cat={};C.devices.forEach(d=>chatsOf(d).forEach(x=>{cat[d+'|'+x.k]=x}));
  const hits=[];let nChat=0,nCard=0;
  C.devices.forEach(d=>{
    if(only!=='*'&&d!==only)return;
    const S=L.search[d];
    if(S)Object.keys(S).forEach(k=>{const e=S[k];const meta=cat[d+'|'+k];if(!meta||!obj(e)||!Array.isArray(e.rows))return;
      e.rows.forEach(r=>{if(!Array.isArray(r))return;const txt=[r[1],r[2],r[3]].map(x=>String(x==null?'':x)).join('\n');const low=txt.toLowerCase();
        if(words.every(w=>low.includes(w))){nChat++;hits.push({d,meta,turn:num(r[0]),txt,at:low.indexOf(words[0]),l:num(meta.l)})}});});
    const K=L.cardsearch[d];
    if(K)Object.keys(K).forEach(k=>{const e=K[k];if(!obj(e))return;
      const txt=[e.t,e.s,e.body,e.cm].map(x=>String(x==null?'':x)).join('\n');const low=txt.toLowerCase();
      if(words.every(w=>low.includes(w))){nCard++;hits.push({d,card:e,txt,at:low.indexOf(words[0]),l:num(e.c)})}});
  });
  hits.sort((a,b)=>b.l-a.l);
  const nosearch=C.devices.filter(d=>(only==='*'||d===only)&&L.catalog[d]&&!L.search[d]);
  let h='<p class="mut" role="status">'+nChat+' matching prompt'+(nChat===1?'':'s')+' &middot; '+nCard+' matching card'+(nCard===1?'':'s')+(hits.length>200?' (showing the newest 200)':'')+'</p>';
  if(nosearch.length)h+='<p class="warn">Search data could not be loaded for: '+esc(nosearch.join(', '))+'.</p>';
  hits.slice(0,200).forEach(x=>{
    const snip=hl(snippet(x.txt,x.at),words);
    if(x.card){
      const e=x.card;
      h+='<div class="res"><a href="'+esc(cardHref(x.d,e.f))+'">'+esc(e.t)+'</a> <span class="badge">card</span> <span class="badge">'+esc(x.d)+'</span> <span class="badge">'+esc(e.b)+' &middot; '+esc(stName(e.st))+'</span>'+(e.del?'<span class="badge">deleted in Hermes</span>':'')+' <span class="mut">'+fmt(e.c)+'</span><div class="snip">'+snip+'</div></div>';
    }else{
      h+='<div class="res"><a href="'+base(x.d)+'contents/'+encodeURIComponent(x.meta.f)+'#turn-'+esc(x.turn)+'">'+esc(x.meta.t)+'</a> <span class="badge">'+esc(x.d)+'</span>'+(G.ctx[x.d+'|'+x.meta.k]?' <span class="badge">'+esc(G.ctx[x.d+'|'+x.meta.k])+'</span>':'')+' <span class="mut">'+fmt(x.meta.l)+'</span><div class="snip">'+snip+'</div></div>';
    }
  });
  $('out').innerHTML=h;
}
$('q').oninput=render;
$('flat').onchange=render;
let t0;$('s').oninput=()=>{clearTimeout(t0);t0=setTimeout(render,250)};
$('bd').onchange=()=>{bdev=$('bd').value;bslug='';render()};
$('bb').onchange=()=>{bslug=$('bb').value;render()};
$('ba').onchange=()=>{showArch=$('ba').checked;render()};
addEventListener('hashchange',()=>{readHash();render()});
readHash();
load(['catalog','links'],render);
""")


def render_index(self_device: str, devices: list) -> str:
    cfg = {"self": self_device, "devices": devices, "generator": VERSION}
    return _fill(_INDEX, HEAD=_head(_CSP_INDEX.format(script=_script_hash(_INDEX_JS))),
                 TITLE=html.escape(f"Hermes Logbook · {self_device}"), BASE_CSS=_BASE_CSS, VERSION=VERSION,
                 CFG=_json_for_html(cfg), SCRIPT=_INDEX_JS)
