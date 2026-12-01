"""Which messages are shown, how turns are grouped, and that pages are safe."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from html.parser import HTMLParser

from helpers import (FAKE_OPENAI_KEY, SCRIPTS, T0, bread_chat, data_url, desktop_attachment_chat, json_reads_deep,
                     make_png, msg, multimodal_chat, nested_list, screenshot_chat, tool_call, tricky_chat)

import logbook_common as C
import logbook_render as R


def page(chat, **kw):
    data = R.build_page_data(chat, device="TestBox", profile="default", **kw)
    return data, R.render_page(data)


class VisibilityAndTurns(unittest.TestCase):
    def test_normal_chat(self):
        data, _ = page(bread_chat())
        self.assertEqual(len(data["turns"]), 2)
        first = data["turns"][0]
        self.assertEqual(first["user"]["text"], "How do I feed a sourdough starter?")
        self.assertIn("equal weights", first["final"]["text"])
        self.assertEqual(first["nCalls"], 1)
        self.assertEqual(first["segs"][0]["k"], "work")
        self.assertEqual(data["turns"][1]["final"]["text"], "Around 24-26 °C works well.")

    def test_compacted_rows_shown_undone_rows_hidden(self):
        data, _ = page(tricky_chat())
        texts = json.dumps(data)
        self.assertIn("Old prompt kept by compaction", texts)
        self.assertIn("Old answer kept by compaction", texts)
        self.assertNotIn("Prompt that was undone", texts)
        self.assertNotIn("Answer that was undone", texts)
        self.assertNotIn("internal helper text", texts)

    def test_steer_notice_and_failed_turn(self):
        data, _ = page(tricky_chat())
        turns = data["turns"]
        prompts = [t["user"]["text"] for t in turns if t["user"]]
        self.assertNotIn("Make it about snow instead", prompts, "a mid-turn message is not a new prompt")
        haiku = next(t for t in turns if t["user"] and t["user"]["text"] == "Write a haiku about rain")
        kinds = [s["k"] for s in haiku["segs"]]
        self.assertEqual(kinds, ["work", "steer"])
        self.assertEqual(haiku["segs"][1]["text"], "Make it about snow instead")
        self.assertEqual(haiku["final"]["text"], "Snow falls without sound")
        notice = next(t for t in turns if t["notice"])
        self.assertEqual(notice["notice"]["text"], "Background build finished")
        self.assertEqual(notice["final"]["text"], "The build finished.")
        failed = turns[-1]
        self.assertIsNone(failed["final"])
        self.assertIn("provider timeout", failed["failed"]["text"])

    def test_system_prompt_only_when_asked(self):
        data, _ = page(bread_chat())
        self.assertEqual(data["system"], "")
        data, _ = page(bread_chat(), include_system_prompt=True)
        self.assertEqual(data["system"], "SYSTEM PROMPT TEXT")

    def test_secrets_masked(self):
        data, html = page(tricky_chat())
        self.assertNotIn(FAKE_OPENAI_KEY, json.dumps(data))
        self.assertNotIn(FAKE_OPENAI_KEY, html)
        self.assertIn("[REDACTED]", json.dumps(data))

    def test_image_markers_removed(self):
        text, paths = R.clean_user_text("Look\n\n[Image attached at: /x/cache/a.png]\n[Image attached: /x/b.png]\n"
                                        "[screenshot]\n[screenshot]")
        self.assertEqual(text, "Look")
        self.assertEqual(paths, ["/x/cache/a.png", "/x/b.png"])
        text, _ = R.clean_user_text("Hi\n--- Context Warnings ---\nsomething")
        self.assertEqual(text, "Hi")

    def test_desktop_image_directives(self):
        cases = {
            "single": (["@image:/home/you/.hermes/images/clip_20260101_1.png"],
                       ["/home/you/.hermes/images/clip_20260101_1.png"]),
            "multiple and any case": (["@image:/x/images/a.png", "@IMAGE:/x/images/b.png"],
                                      ["/x/images/a.png", "/x/images/b.png"]),
            "Windows path with spaces": ([r"@image:C:\Users\you\My Hermes\images\upload_ab12c_3d.png"],
                                         [r"C:\Users\you\My Hermes\images\upload_ab12c_3d.png"]),
            "quoted": (['@image:"/x/my images/a.png"', "@image:'/x/b.png'", "@image:`/x/c.png`  "],
                       ["/x/my images/a.png", "/x/b.png", "/x/c.png"]),
        }
        for name, (refs, want) in cases.items():
            with self.subTest(name):
                text, paths = R.clean_user_text("\n".join(refs) + "\n\nWhat does this say?")
                self.assertEqual(text, "What does this say?")
                self.assertEqual(paths, want)

    def test_desktop_file_and_link_directives_become_notes(self):
        text, paths = R.clean_user_text("@file:C:\\Users\\you\\Documents\\seed list.pdf\n@url:https://example.com/a\n"
                                        "@image:/x/images/a.png\n\nPlease compare these")
        self.assertEqual(paths, ["/x/images/a.png"], "files and links are never images")
        self.assertEqual(text, "attached file: seed list.pdf\nattached link: https://example.com/a\n\n"
                               "Please compare these")
        self.assertNotIn("Users", text, "only the file name is shown")
        text, paths = R.clean_user_text("@file:/x/notes.txt")
        self.assertEqual((text, paths), ("attached file: notes.txt", []))

    def test_stored_image_directives_after_the_text(self):
        cases = {
            "single": (["@image:/home/you/.hermes/images/upload_ab12c_3d.png"],
                       ["/home/you/.hermes/images/upload_ab12c_3d.png"]),
            "several": (["@image:/x/images/a.png", "@image:/x/images/b.png", "@image:/x/images/c.png"],
                        ["/x/images/a.png", "/x/images/b.png", "/x/images/c.png"]),
            "quoted with spaces": (["@image:`/x/my images/a.png`", '@image:"/x/my images/b.png"',
                                    "@image:'/x/my images/c.png'"],
                                   ["/x/my images/a.png", "/x/my images/b.png", "/x/my images/c.png"]),
            "Windows path": ([r"@image:`C:\Users\you\AppData\Local\hermes\images\upload ab12c.png`"],
                             [r"C:\Users\you\AppData\Local\hermes\images\upload ab12c.png"]),
            "screenshot lines after": (["@image:/x/images/a.png", "@image:/x/images/b.png", "[screenshot]",
                                        "[screenshot]"], ["/x/images/a.png", "/x/images/b.png"]),
        }
        for name, (refs, want) in cases.items():
            with self.subTest(name):
                text, paths = R.clean_user_text("what is in this photo?\n" + "\n".join(refs))
                self.assertEqual(text, "what is in this photo?")
                self.assertEqual(paths, want)

    def test_leading_and_trailing_directives_together(self):
        text, paths = R.clean_user_text("@image:/x/images/a.png\n@file:/x/plan.pdf\n\nCompare these\n"
                                        "@image:/x/images/b.png")
        self.assertEqual((text, paths), ("attached file: plan.pdf\n\nCompare these",
                                         ["/x/images/a.png", "/x/images/b.png"]))

    def test_directive_inside_the_text_stays_text(self):
        for prompt in ("Look at this\n@image:/x/images/a.png\nand tell me what it is",
                       "Which is better?\n@image is a tag, @file: a command", "See @image:/x/images/b.png too",
                       "Last line:\n@image:", "Fix the bug in\n@file:src/app/main.py",
                       "Summarise\n@url:https://ex.com/a?b=c", "Example:\n    @image:/h/a.png"):
            with self.subTest(prompt):
                self.assertEqual(R.clean_user_text(prompt), (prompt, []))
        text, paths = R.clean_user_text("@image:/x/images/a.png\n\nSee @image:/x/images/b.png too")
        self.assertEqual((text, paths), ("See @image:/x/images/b.png too", ["/x/images/a.png"]))

    def test_leading_directives_after_spaces(self):
        self.assertEqual(R.clean_user_text(" \n @image:/x/a.png\n\nhi"), ("hi", ["/x/a.png"]))

    def test_quoted_file_with_line_range(self):
        for ref in ('@file:"C:\\x\\my notes.py":10-20', "@file:`C:\\x\\my notes.py`:7", "@file:'/x/my notes.py'"):
            with self.subTest(ref):
                self.assertEqual(R.clean_user_text(ref + "\n\nhi"), ("attached file: my notes.py\n\nhi", []))

    def test_desktop_directives_mixed_with_attached_lines(self):
        chat = desktop_attachment_chat(["@image:/x/images/a.png"],
                                       "Both of these\n\n[Image attached at: /x/cache/b.png]\n[screenshot]")
        media = {"/x/images/a.png": {"src": "media/img-a.png", "text": "first", "w": 2, "h": 2},
                 "/x/cache/b.png": {"src": "media/img-b.png", "text": "second", "w": 3, "h": 3}}
        data, html = page(chat, media=media)
        user = data["turns"][0]["user"]
        self.assertEqual(user["text"], "Both of these")
        self.assertEqual([i["src"] for i in user["images"]], ["media/img-a.png", "media/img-b.png"])
        self.assertEqual([a["key"] for a in R.image_refs(chat)], ["/x/images/a.png", "/x/cache/b.png"])
        self.assertNotIn("@image", html)
        self.assertEqual(R.search_entry(data, "f.html")["rows"][0][3], "first\nsecond")

    def test_list_content_text_parts(self):
        parts = [{"type": "text", "text": "first"}, "plain string part", {"type": "input_text", "text": "second"},
                 {"type": "output_text", "text": "third"}, {"type": "audio", "data": "QUJD"}, {"type": "text"}, 7]
        self.assertEqual(R.content_text(parts), "first\nplain string part\nsecond\nthird")
        self.assertEqual(R.content_text({"type": "text", "text": "x"}), "x", "a single part")
        self.assertEqual(R.content_text([{"text": "no type"}, {"type": "image_url", "text": "y"}]), "no type")
        stored = json.dumps([{"type": "text", "text": "kept as JSON"}, {"type": "image_url", "image_url": "x"}])
        self.assertEqual(R.content_text("\x00json:" + stored), "kept as JSON")
        for typed in (stored, '[{"type" is how it starts',
                      '[{"type": "file", "path": "a.txt"}, {"type": "dir", "path": "src"}]',
                      '[{"type": "function", "name": "get_weather", "parameters": {}}]'):
            with self.subTest(typed):
                self.assertEqual(R.content_text(typed), typed, "kept as typed")
        self.assertEqual(R.content_text(None), "")

    def test_list_content_with_stored_image_line(self):
        url = data_url(make_png())
        m = msg("user", [{"type": "text", "text": "this one?\n@image:/h/images/upload_ab.png"},
                         {"type": "image_url", "image_url": {"url": url}}])
        self.assertEqual(R.clean_user_text(m["content"]), ("this one?", ["/h/images/upload_ab.png"]))
        self.assertEqual(R.attachments(m), [{"key": "/h/images/upload_ab.png", "path": "/h/images/upload_ab.png",
                                             "data": url}], "a path and its image part are one attachment")

    def test_image_parts_pair_by_order(self):
        one, two = data_url(make_png(shade=1)), data_url(make_png(shade=2))
        m = msg("user", [{"type": "text", "text": "@image:/h/images/a.png\n@image:/h/images/b.png\n\nboth"},
                         {"type": "image_url", "image_url": one}])
        self.assertEqual([(a["path"], a["data"]) for a in R.attachments(m)],
                         [("/h/images/a.png", one), ("/h/images/b.png", "")], "an extra path stays a path")
        m = msg("user", [{"type": "text", "text": "no paths"}, {"type": "input_image", "image_url": one},
                         {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                      "data": two.split(",", 1)[1]}},
                         {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}])
        found = R.attachments(m)
        self.assertEqual([a["data"] for a in found], [one, two, ""], "web links are never fetched")
        self.assertTrue(found[0]["key"].startswith("inline:") and found[0]["key"] != found[1]["key"])
        self.assertEqual(found[2]["key"], "", "nothing to copy: shown as not available")
        self.assertEqual([a["key"] for a in R.image_refs({"messages": [m]})], [found[0]["key"], found[1]["key"]])

    def test_list_content_never_reaches_the_page_as_data(self):
        url = data_url(make_png())
        chat = multimodal_chat([{"type": "text", "text": "what is this?"},
                                {"type": "image_url", "image_url": {"url": url}}])
        chat["messages"][1]["content"] = [{"type": "output_text", "text": "A grey square."},
                                          {"type": "image_url", "image_url": {"url": url}}]
        chat["messages"].insert(1, msg("tool", [{"type": "text", "text": "screenshot taken"},
                                                {"type": "image_url", "image_url": {"url": url}}], 5,
                                       tool_name="browser"))
        chat["messages"].insert(1, msg("assistant", "", 4, tool_calls=[tool_call("browser", {"shot": url})]))
        raw = base64.b64encode(b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(20))).decode()
        wrapped = "\n".join(raw[i:i + 64] for i in range(0, len(raw), 64))
        folder = "/" + "/".join(f"Folder{i}" for i in range(40))
        chat["messages"].insert(3, msg("tool", f"named data:image/png;name=a.png;base64,{raw} done", 6,
                                       tool_name="browser"))
        chat["messages"].insert(3, msg("tool", f"wrapped data:image/png;base64,{wrapped}\nafter it", 6,
                                       tool_name="browser"))
        chat["messages"].insert(3, msg("tool", json.dumps({"kind": "shot", "image": "data:image/png;base64,"
                                                           + wrapped.replace("\n", "\r\n")}), 6, tool_name="browser"))
        chat["messages"].insert(3, msg("tool", f"raw run {raw} in {folder} end", 6, tool_name="browser"))
        data, html = page(chat)
        self.assertEqual(data["turns"][0]["user"]["text"], "what is this?")
        self.assertEqual(data["turns"][0]["final"]["text"], "A grey square.")
        results = [i["text"] for i in data["turns"][0]["segs"][0]["items"] if i["k"] == "result"]
        self.assertEqual(results[0], "screenshot taken")
        self.assertEqual(results[1], f"raw run [inline data] in {folder} end", "a long folder path stays")
        self.assertIn('"image": "[inline data]"', results[2])
        self.assertEqual(results[3], "wrapped [inline data]\nafter it")
        self.assertEqual(results[4], "named [inline data] done")
        everything = html + json.dumps(R.search_entry(data, "f.html"))
        for leak in ("base64", "data:image", url.split(",", 1)[1][:40], raw[:40], wrapped.splitlines()[-1]):
            self.assertNotIn(leak, everything)

    def test_inline_data_edges(self):
        hashed = "sha256 0123456789abcdef0123456789abcdef"
        self.assertEqual(R._without_inline_data(f"data:image/png;base64,QUJD {hashed}"), f"[inline data] {hashed}")
        plain = "Ab1" * 100  # long, mixed case and digits, but no +, / or =
        self.assertEqual(R._without_inline_data(plain), plain)
        crafted = ";base64," + "data:a/b;x=y" * (200 * 1024 // 12)
        started = time.perf_counter()
        R._without_inline_data(crafted)
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_codex_reply_fallback(self):
        m = {"role": "assistant", "content": "", "codex_message_items": json.dumps([
            {"type": "message", "role": "assistant", "phase": "analysis", "content": [{"type": "output_text",
                                                                                      "text": "secret plan"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hello!"}]}])}
        self.assertEqual(R.assistant_text(m), "Hello!")


class PageSafety(unittest.TestCase):
    def test_no_raw_markup_from_chat_inside_page(self):
        data, html = page(tricky_chat())
        script = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1)
        self.assertNotIn("<", script)
        self.assertNotIn(">", script)
        self.assertEqual(R.page_data_from_html(html)["title"], data["title"])
        self.assertIn("&lt;/script&gt;", re.search(r"<title>(.*?)</title>", html, re.S).group(1))

    def test_title_with_placeholder_does_not_break_page(self):
        data, html = page(tricky_chat())
        self.assertIn("__DATA__", data["title"])
        self.assertEqual(html.count('<script id="data" type="application/json">'), 1)
        self.assertIsNotNone(R.page_data_from_html(html))

    def test_content_security_policy(self):
        _, html = page(bread_chat())
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("default-src 'none'", html)
        self.assertNotRegex(html, r"""(src|href)=["']https?://""")

    def test_basic_view_keeps_only_masked_text(self):
        foreign = ("<html><head><title>Export</title><script>alert('head')</script><style>p{}</style></head><body>"
                   "<header>Chat export</header><p onclick=\"alert('p')\">User:<br>my key is "
                   f"{FAKE_OPENAI_KEY}</p><img src=x onerror=\"alert('img')\"><pre>  a\n    b</pre>"
                   "<script>alert('body')</script><p>Assistant: &lt;b&gt;done&lt;/b&gt;</p></body></html>")
        row = {"id": "s1", "title": "Basic chat", "source": "cli", "started_at": T0, "last_activity_at": T0 + 60}
        data = R.basic_view_data(foreign, row, device="TestBox", profile="default")
        self.assertEqual(data["basic"], "Chat export\n\nUser:\nmy key is [REDACTED]\n\n  a\n    b\n\n"
                                        "Assistant: <b>done</b>")
        self.assertEqual((data["title"], data["turns"], data["started"]), ("Basic chat", [], R.local_time(T0)))
        html = R.render_page(data)
        shown = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1)
        for gone in ("alert(", "onclick", "onerror", FAKE_OPENAI_KEY):
            self.assertNotIn(gone, shown)
        self.assertNotIn(FAKE_OPENAI_KEY, html)
        self.assertIn("Basic view: this chat\\'s export could not be read", html)
        self.assertEqual(R.page_data_from_html(html)["basic"], data["basic"])

    def test_basic_view_of_broken_markup(self):
        data = R.basic_view_data("<p>kept text</p><![if x <p>after", {"id": "s"}, device="d", profile="default")
        self.assertTrue(data["basic"].startswith("kept text"), data["basic"])

    def test_data_file_round_trip(self):
        obj = {"a": "</script>", "b": [1, 2]}
        text = R.data_js("search", "Test Box", obj)
        self.assertNotIn("</script>", text)
        self.assertEqual(R.parse_data_js(text), obj)
        with self.assertRaises(ValueError):
            R.data_js("other", "x", {})

    def test_board_data_files_round_trip(self):
        for kind in ("boards", "cardsearch"):
            text = R.data_js(kind, "Test Box", {"t": "</script><b>"})
            self.assertNotIn("</script>", text)
            self.assertIn(f".{kind}=window.LOGBOOK.{kind}||{{}})", text, "works whichever INDEX.html loads it")
            self.assertEqual(R.parse_data_js(text), {"t": "</script><b>"})

    def test_chat_page_structure(self):
        _, html = page(bread_chat())
        for part in ("<header>", '<main id="main">', '<footer class="foot mut"', '<nav aria-label="Archive">',
                     "prefers-reduced-motion: reduce", ":focus-visible", "button:active",
                     '<h1 id="t">Sourdough starter help</h1>', "Loading this chat", "This page could not be read",
                     "(sent while Hermes was working)", "Screenshot you attached", "scrollPaddingTop"):
            self.assertIn(part, html)
        self.assertNotIn("opacity:.7", html, "timestamps must not be faded below readable contrast")
        self.assertNotIn("SENT WHILE WORKING", html)

    def test_index_page_structure(self):
        html = R.render_index("Laptop", ["Laptop", "Desktop"])
        for part in ("<title>Hermes Logbook · Laptop</title>", '<label for="q">', '<label for="s">',
                     "aria-pressed", "<main>", "<footer", "Loading the chat list", "could not be loaded",
                     "No chats match this filter", "Messages</th>", ".col.rail{", "function colClass(c,n)"):
            self.assertIn(part, html)
        self.assertNotIn("MSGS", html)
        self.assertNotIn(".rail", page(bread_chat())[1], "the Boards CSS is only in INDEX.html")

    def test_page_widths_and_theme(self):
        chat = page(bread_chat())[1].split("</style>")[0]
        card = R.render_card_page({"title": "t", "board": "b", "device": "d"}).split("</style>")[0]
        index = R.render_index("Laptop", ["Laptop"]).split("</style>")[0]
        for css in (chat, card, index):
            self.assertEqual(css.count("color-scheme:dark"), 1)
            self.assertIn(";color-scheme:dark;scrollbar-color:var(--ctl) transparent}", css)
            self.assertRegex(css, r"@media \(prefers-color-scheme: light\)\{:root\{[^}]*;color-scheme:light\}\}")
            self.assertIn(".wrap{max-width:1600px;margin:0 auto;padding:0 clamp(20px,2vw,40px) 80px}", css)
            self.assertIn(".md p,.md ul,.md ol,.md blockquote{max-width:100ch}", css)
            self.assertNotRegex(css, r"\n(pre|\.md table|\.shot img)\{[^}]*max-width:\d+ch", "wide parts use the frame")
        for css in (chat, card):
            self.assertNotIn(".wrap{max-width:none}", css, "chat and card pages stay centred")
        self.assertRegex(chat, r"\n\.final \.reason>div\{[^}]*max-width:100ch", "reasoning text keeps its cap")
        self.assertNotIn("max-width", re.search(r"\n\.reason>div\{[^}]*\}", chat).group(0),
                         "a failed turn's Details box keeps the full message width")
        self.assertRegex(index, r"\n@media \(min-width:601px\)\{table\.list td\.n\{[^}]*width:1%",
                         "short chat-list columns shrink and Title takes the spare width, not on phones")
        self.assertGreater(index.index(".wrap{max-width:none}"), index.index(".wrap{max-width:1600px"),
                           "INDEX.html overrides the shared frame")
        for part in ("#sub{max-width:100ch}", "min-width:0;max-width:640px}", "table{width:100%;",
                     "white-space:pre-wrap;overflow-wrap:anywhere;max-width:100ch}"):
            self.assertIn(part, index)

    def test_screenshot_size_reaches_the_page(self):
        chat = screenshot_chat("/x/cache/s1.png")
        media = {"/x/cache/s1.png": {"src": "media/img-1.png", "text": "", "w": 1200, "h": 800}}
        data, _ = page(chat, media=media)
        image = data["turns"][0]["user"]["images"][0]
        self.assertEqual((image["w"], image["h"]), (1200, 800))

    def test_scripts_run_only_by_their_hash(self):
        """No 'unsafe-inline': markup that slipped into a page could not run an event handler."""
        pages = {"chat": page(bread_chat())[1], "card": R.render_card_page({"title": "t", "board": "b", "device": "d"}),
                 "index": R.render_index("Laptop", ["Laptop", "Desktop"])}
        for name, html in pages.items():
            with self.subTest(page=name):
                csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]*)"', html).group(1)
                script_src = re.search(r"script-src ([^;]*)", csp).group(1).split()
                self.assertNotIn("'unsafe-inline'", script_src)
                [script] = re.findall(r"<script>(.*?)</script>", html, re.S)
                digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
                self.assertIn(f"'sha256-{digest}'", script_src)
                self.assertTrue(script.isascii(), "the hash must not depend on how the page is decoded")
                self.assertEqual(re.findall(r"<script(?![^>]*application/json)[^>]*>", html), ["<script>"])
                self.assertNotRegex(html, r"<[a-z][^<>]*\son[a-z]+\s*=", "no inline event handler attributes")
        self.assertEqual(re.search(r"script-src ([^;]*)", pages["index"]).group(1).split()[1:], ["'self'", "file:"],
                         "INDEX.html still loads the data files")

    def test_search_entry_caps(self):
        chat = bread_chat()
        chat["messages"][-1]["content"] = "x" * 50000
        data, _ = page(chat)
        entry = R.search_entry(data, "f.html")
        self.assertEqual(len(entry["rows"]), 2)
        self.assertLessEqual(len(entry["rows"][1][2]), R.SEARCH_CAPS["final"])


class _Tags(HTMLParser):
    """Start tags and their attribute names, as a browser reads them."""

    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, [name for name, _ in attrs]))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MarkdownLinks(unittest.TestCase):
    """Chat and card text through the pages' own Markdown renderer (md() in node)."""

    def md(self, *texts) -> list:
        code = R._MD_JS + "\nconsole.log(JSON.stringify(" + json.dumps(list(texts)) + ".map(md)))"
        r = subprocess.run(["node", "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_link_inside_a_link_address_cannot_add_attributes(self):
        hostile = ["[x](https://a.example/(https://b.example/x/onmouseover=alert//)",
                   "[x](<https://a.example/ https://b.example/x/onmouseover=alert//>)",
                   '[x](https://a.example/(https://b.example/x"onmouseover=alert(1)//)',
                   "see [x](https://a.example/(https://b.example/z) and https://c.example/q",
                   "[**b** `c`](https://a.example/) https://b.example/[x](https://c.example/)"]
        for text, out in zip(hostile, self.md(*hostile)):
            with self.subTest(text=text):
                parser = _Tags()
                parser.feed(out)
                for tag, names in parser.tags:
                    self.assertEqual(names, ["href", "target", "rel"] if tag == "a" else [], out)
                self.assertEqual(out.count("<a "), out.count("</a>"), out)
                self.assertNotRegex(out, r"<a [^>]*<", "no markup inside a link's attributes")

    def test_links_still_work(self):
        plain, label, angle, mail, bad = self.md(
            "go to https://example.com/a?b=1&c=2 now", "[the **docs**](https://example.com/d) and `[x](y)`",
            "[x](<https://example.com/a b>)", "[mail](mailto:someone@example.com)", "[x](javascript:alert)")
        self.assertEqual(plain, '<p>go to <a href="https://example.com/a?b=1&amp;c=2" target="_blank" '
                                'rel="noopener noreferrer">https://example.com/a?b=1&amp;c=2</a> now</p>')
        self.assertEqual(label, '<p><a href="https://example.com/d" target="_blank" rel="noopener noreferrer">'
                                'the <b>docs</b></a> and <code>[x](y)</code></p>')
        self.assertIn('href="https://example.com/a b"', angle)
        self.assertIn('href="mailto:someone@example.com"', mail)
        self.assertEqual(bad, "<p>x</p>", "only http(s) and mailto links")


class DeeplyNestedJson(unittest.TestCase):
    def test_page_data_too_deep_to_read(self):
        page_text = '<script id="data" type="application/json">' + "[" * 50000 + "</script>"
        self.assertIsNone(R.page_data_from_html(page_text))

    def test_tool_result_and_arguments_too_deep_for_json_stay_text(self):
        deep = "[" * 100000 + "]" * 100000
        chat = bread_chat()
        chat["messages"][1]["tool_calls"][0]["function"]["arguments"] = deep
        chat["messages"][2]["content"] = deep
        data, _ = page(chat)
        [work] = data["turns"][0]["segs"]
        self.assertEqual([i["text"] for i in work["items"]], [deep, deep])

    def test_deep_json_read_on_a_large_stack_stays_text(self):
        deep = "[" * 100000 + "]" * 100000
        chat = bread_chat()
        chat["messages"][1]["tool_calls"][0]["function"]["arguments"] = deep
        chat["messages"][2]["content"] = deep
        start = time.monotonic()
        with json_reads_deep(deep, 100000):
            data, _ = page(chat)
        self.assertLess(time.monotonic() - start, 5)
        [work] = data["turns"][0]["segs"]
        self.assertEqual([i["text"] for i in work["items"]], [deep, deep])

    def test_pretty_printed_up_to_the_depth_limit(self):
        limit = C.JSON_DEPTH_LIMIT
        for depth, pretty in ((limit, True), (limit + 1, False), (2000, False)):
            raw = "[" * depth + "]" * depth
            with self.subTest(depth=depth), json_reads_deep(raw, depth):
                want = json.dumps(nested_list(depth), indent=2) if pretty else raw
                self.assertEqual(R._pretty_args(raw), want)
                self.assertEqual(R._pretty_result(raw), want)

    def test_wide_shallow_json_is_pretty_printed(self):
        wide = {f"k{i}": {"v": [i, str(i)]} for i in range(20000)}
        raw = json.dumps(wide)
        want = json.dumps(wide, indent=2, ensure_ascii=False)
        self.assertEqual(R._pretty_args(raw), want)
        self.assertEqual(R._pretty_result(raw), want)
        self.assertEqual(R._pretty_result(json.dumps({"output": "done", "exit_code": 0})), "[exit_code=0]\ndone")

    def test_data_nested_past_the_limit_is_not_read(self):
        deep = "[" * (C.JSON_DEPTH_LIMIT + 1) + "]" * (C.JSON_DEPTH_LIMIT + 1)
        self.assertIsNone(R.page_data_from_html(f'<script id="data" type="application/json">{deep}</script>'))
        lines = R.data_js("search", "TestBox", {}).split("\n")
        lines[2] = deep
        with self.assertRaises(ValueError):
            R.parse_data_js("\n".join(lines))
        chat = bread_chat()
        chat["messages"][4]["display_metadata"] = '{"model_only": true, "x": ' + deep + "}"
        self.assertEqual(len(page(chat)[0]["turns"]), 2, "metadata too deep to read is ignored, as unreadable metadata")


def in_time_zone(tz: str, code: str) -> str:
    """What code prints in a Python started with this TZ (Windows reads TZ only when a process starts)."""
    r = subprocess.run([sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); " + code,
                        str(SCRIPTS)], capture_output=True, text=True, env=dict(os.environ, TZ=tz), timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


class TimeZones(unittest.TestCase):
    def test_each_time_carries_the_offset_of_its_own_date(self):
        # CET-1CEST is UTC+1 in winter and UTC+2 in summer; systems differ on the switch days, not on July.
        winter, summer = T0, T0 + 181 * 86400  # 2026-01-01 and 2026-07-01, 12:00 UTC
        out = in_time_zone("CET-1CEST",
                           f"import logbook_render as R; print(R.local_time({winter}) + '|' + R.local_time({summer}))")
        self.assertEqual(out, "2026-01-01 13:00:00 UTC+0100|2026-07-01 14:00:00 UTC+0200")

    def test_pages_carry_no_separate_time_zone(self):
        data, html = page(bread_chat())
        self.assertNotIn("tz", data)
        self.assertRegex(data["started"], r" UTC[+-]\d{4}$")
        self.assertNotIn("D.tz", html)


class DataFiles(unittest.TestCase):
    def test_byte_order_mark_and_windows_line_ends_are_read(self):
        bom = chr(0xFEFF)
        text = R.data_js("catalog", "Desktop", {"chats": [{"t": "x"}]})
        crlf = text.replace("\n", "\r\n")
        for changed in (bom + text, crlf, bom + crlf):
            self.assertEqual(R.parse_data_js(changed), {"chats": [{"t": "x"}]})
        for damaged in ("", text[:len(text) // 2], bom, "x" + text):
            with self.assertRaises(ValueError):
                R.parse_data_js(damaged)


if __name__ == "__main__":
    unittest.main()
