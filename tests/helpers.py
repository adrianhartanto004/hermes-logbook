"""Shared test helpers: made-up chats and Kanban boards, a fake Hermes home and a fake `hermes` command.

Everything here is invented for the tests. No real chats, names, paths or keys. The fake Hermes
home lives in tools/fake_hermes_home.py, so tools/make_example.py can use it too.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from fake_hermes_home import (  # noqa: E402,F401 - re-exported for the tests
    FAKE_HERMES, KANBAN_SCHEMA, REPO, SCRIPTS, T0, FakeBoard, FakeHermes, msg, tool_call)

# Fake secrets are assembled at run time, so no secret-looking text is stored in the repo.
FAKE_OPENAI_KEY = "sk-" + "proj-" + "Zx9" * 10
FAKE_GITHUB_TOKEN = "ghp" + "_" + "Ab1" * 12

# Smallest valid PNG (1x1 pixel)
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def make_png(width=2, height=2, shade=0) -> bytes:
    """A valid grey PNG; a different shade gives different bytes."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + bytes([shade % 256]) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def close_wal_database(con: sqlite3.Connection, db: Path) -> None:
    """Close a WAL-mode connection and leave no -wal or -shm next to the database."""
    con.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()
    con.close()
    wal = Path(f"{db}-wal")
    if not wal.exists() or wal.stat().st_size == 0:
        wal.unlink(missing_ok=True)
        Path(f"{db}-shm").unlink(missing_ok=True)


def folder_link(at: Path, target: Path, kinds=("symlink", "junction")) -> str:
    """Make `at` a link to the folder `target`. Returns the kind made, or skips the test when none can be.

    Windows needs Developer Mode or admin rights for a symbolic link, but not for a junction.
    """
    why = []
    for kind in kinds:
        try:
            if kind == "symlink":
                os.symlink(target, at, target_is_directory=True)
            elif sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(str(target), str(at))
            else:
                why.append("junction: Windows only")
                continue
            return kind
        except (OSError, NotImplementedError) as e:
            why.append(f"{kind}: {type(e).__name__}")
    raise unittest.SkipTest(f"this system lets the test make no {' and no '.join(kinds)} ({'; '.join(why)})")


def no_hermes_on_path():
    """shutil.which() as on a computer without `hermes` on the PATH (other lookups unchanged)."""
    real = shutil.which
    return mock.patch.object(shutil, "which", lambda cmd, *a, **k: None if cmd == "hermes" else real(cmd, *a, **k))


def data_url(data: bytes, mime="image/png") -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def nested_list(depth: int) -> list:
    """A list nested depth levels deep ([] is 1)."""
    obj = []
    for _ in range(depth - 1):
        obj = [obj]
    return obj


def json_reads_deep(text: str, depth: int):
    """Patch json.loads to return nested_list(depth) for text, as it does on a machine with a large stack."""
    real = json.loads
    return mock.patch.object(json, "loads", lambda s, *a, **k: nested_list(depth) if s == text else real(s, *a, **k))


def multimodal_chat(parts, sid="test-chat-parts", reply="It shows a grey square."):
    """A chat whose user message is stored as a list of parts, as Hermes keeps prompts with pictures."""
    return {
        "id": sid, "title": "Picture sent as parts", "source": "desktop", "model": "test-model",
        "started_at": T0, "last_activity_at": T0 + 60,
        "messages": [
            msg("user", parts, 0),
            msg("assistant", reply, 10),
        ],
    }


def bread_chat(sid="test-chat-bread"):
    """A normal chat: two prompts, tool work, final answers."""
    return {
        "id": sid, "title": "Sourdough starter help", "source": "cli", "model": "test-model",
        "started_at": T0, "last_activity_at": T0 + 300, "system_prompt": "SYSTEM PROMPT TEXT",
        "messages": [
            msg("user", "How do I feed a sourdough starter?", 0),
            msg("assistant", "", 5, tool_calls=[tool_call("web_search", {"query": "feed sourdough starter"})]),
            msg("tool", json.dumps({"output": "Feed equal weights of flour and water daily.", "exit_code": 0}), 8,
                tool_name="web_search"),
            msg("assistant", "Feed it **equal weights** of flour and water once a day.", 12),
            msg("user", "And how warm should it be?", 200),
            msg("assistant", "Around 24-26 °C works well.", 210),
        ],
    }


def tricky_chat(sid="test-chat-tricky"):
    """Compaction, an undone prompt, a hidden row, a mid-turn message, notices and a failed turn."""
    return {
        "id": sid, "title": "</script><script>alert(1)</script> __DATA__", "source": "desktop",
        "model": "test-model", "started_at": T0, "last_activity_at": T0 + 900,
        "messages": [
            msg("user", "Old prompt kept by compaction", 0, active=0, compacted=1),
            msg("assistant", "Old answer kept by compaction", 5, active=0, compacted=1),
            msg("user", "Prompt that was undone", 10, active=0, compacted=0),
            msg("assistant", "Answer that was undone", 12, active=0, compacted=0),
            msg("user", "Write a haiku about rain", 20),
            msg("assistant", "", 22, tool_calls=[tool_call("terminal", {"command": "echo hi"})]),
            msg("tool", "hi", 23, tool_name="terminal"),
            msg("user", "Make it about snow instead", 24, display_kind="steer"),
            msg("assistant", "internal helper text", 25, display_kind="hidden"),
            msg("assistant", "Snow falls without sound", 30),
            msg("user", "[Background process p1 finished]", 40, display_kind="process_complete",
                display_metadata={"display_text": "Background build finished"}),
            msg("assistant", "The build finished.", 45),
            msg("user", f"Here is my key {FAKE_OPENAI_KEY} please store it", 50),
            msg("assistant", "", 52, tool_calls=[tool_call("terminal", {"command": "false"})]),
            msg("tool", "error", 53, tool_name="terminal"),
            msg("assistant", "", 54, display_kind="failed_turn",
                display_metadata={"error": "provider timeout", "error_surface": {"code": "timeout"}}),
        ],
    }


def screenshot_chat(image_path, sid="test-chat-shot"):
    return {
        "id": sid, "title": "What is on my screen", "source": "desktop", "model": "test-model",
        "started_at": T0, "last_activity_at": T0 + 60,
        "messages": [
            msg("user", f"What does this say?\n\n[Image attached at: {image_path}]\n[screenshot]", 0),
            msg("assistant", "It shows a single pixel.", 10),
        ],
    }


def desktop_attachment_chat(refs, text="What does this say?", sid="test-chat-desktop"):
    """A prompt as the desktop app sends it: one @image:/@file:/@url: line per attachment, a blank line, the text."""
    return _one_prompt_chat("\n".join(refs) + "\n\n" + text, sid)


def stored_attachment_chat(refs, text="What does this say?", sid="test-chat-stored"):
    """A prompt as Hermes stores it: the text, then one @image: line per attachment."""
    return _one_prompt_chat(text + "\n" + "\n".join(refs), sid)


def _one_prompt_chat(prompt, sid):
    return {
        "id": sid, "title": "Attached in the desktop app", "source": "desktop", "model": "test-model",
        "started_at": T0, "last_activity_at": T0 + 60,
        "messages": [
            msg("user", prompt, 0),
            msg("assistant", "It shows a single pixel.", 10),
        ],
    }


# INDEX.html's script in node, with just enough of a page for it: element properties, script loading
# from `files` (keyed by the src the script asks for) and history. Each step is code run in the page;
# after it, once no data file is loading, the text of #out, #warn, #chips and #bb is recorded. An
# error thrown by the page's own code ends node with exit code 1 (a browser would stay on "Loading").
INDEX_HARNESS = r"""
const vm=require('vm');
const [script,cfg,files,steps]=JSON.parse(require('fs').readFileSync(0,'utf8'));
const els={};
const el=id=>els[id]||(els[id]={id,innerHTML:'',textContent:'',value:'',hidden:false,disabled:false,checked:false,
  querySelectorAll:()=>[],querySelector:()=>null,focus(){}});
el('cfg').textContent=cfg;
let pending=0;
const ctx={console,setTimeout,clearTimeout,location:{hash:''},addEventListener(){}};
ctx.history={replaceState(a,b,h){ctx.location.hash=h}};
ctx.document={getElementById:el,createElement:()=>({remove(){}}),head:{appendChild(s){pending++;setTimeout(()=>{
  pending--;
  if(!Object.prototype.hasOwnProperty.call(files,s.src)){s.onerror();return}
  try{vm.runInContext(files[s.src],ctx)}catch(e){}
  s.onload();
},0)}}};
ctx.window=ctx;
vm.createContext(ctx);
const settle=async()=>{for(let i=0;i<2000&&(i<2||pending);i++)await new Promise(r=>setTimeout(r,0))};
(async()=>{
  vm.runInContext(script,ctx);
  const shots=[];
  for(const st of steps){
    vm.runInContext(st,ctx);
    await settle();
    shots.push({out:el('out').innerHTML,warn:el('warn').textContent,chips:el('chips').innerHTML,bb:el('bb').innerHTML});
  }
  console.log(JSON.stringify(shots));
})().catch(e=>{console.error(e&&e.stack||String(e));process.exit(1)});
"""


def run_index_script(page: str, files: dict, steps=("0",)) -> list:
    """Run the script of an INDEX.html page (see INDEX_HARNESS); one dict of shown text per step."""
    script = re.search(r"<script>(.*?)</script></body>", page, re.S).group(1)
    cfg = re.search(r'<script id="cfg" type="application/json">(.*?)</script>', page, re.S).group(1)
    r = subprocess.run(["node", "-e", INDEX_HARNESS], input=json.dumps([script, cfg, files, list(steps)]),
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    if r.returncode:
        raise AssertionError(f"the page script failed: {r.stderr.strip()}")
    return json.loads(r.stdout)


def data_files(folder: str, self_device: str, **kinds) -> dict:
    """{src: text} for one device folder's data files, as INDEX.html of self_device asks for them."""
    prefix = "" if folder == self_device else f"../{folder}/"
    return {f"{prefix}contents/data/{kind}.js": text for kind, text in kinds.items()}


def hand_made_data_js(kind: str, key: str, body: str) -> str:
    """A data file holding any JSON text, as a damaged or foreign one can (key: the device name inside it)."""
    return ("/* hermes-logbook data file (generated; do not edit) */\n"
            f"((window.LOGBOOK=window.LOGBOOK||{{}}).{kind}=window.LOGBOOK.{kind}||{{}})[{json.dumps(key)}]=\n"
            f"{body}\n;\n")
