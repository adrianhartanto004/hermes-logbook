#!/usr/bin/env python3
"""Build a complete made-up logbook (two devices, chats and Kanban boards) to look at.

    python tools/make_example.py OUTPUT_FOLDER

Then open OUTPUT_FOLDER/Laptop/INDEX.html in a browser. The chats and cards are invented and live
in a temporary fake Hermes home; the pages are written by the skill's own archive.py, the same code
the scheduled run uses. No real Hermes home is read and nothing is sent anywhere.

The output is byte-identical on every machine and every run: all times are fixed dates and the
build runs in UTC. OUTPUT_FOLDER must be new or empty, or a folder this tool made before (it is
then emptied and rebuilt). Never commit the output.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
from fake_hermes_home import T0, FakeHermes, msg, tool_call  # noqa: E402 (also puts the skill's scripts on sys.path)

import logbook_common as C  # noqa: E402
import logbook_render as R  # noqa: E402

MARKER = ".made-by-make-example"
MARKER_TEXT = b"Made by tools/make_example.py from made-up data. Running it again empties and rebuilds this folder.\n"
UTC = "UTC0"  # POSIX form, which Windows' C runtime also reads
UPDATED = "2026-03-14 18:00 UTC+0000"  # the "updated" time INDEX.html shows for each device
DEVICES = ("Laptop", "Desktop")
# Assembled at run time, so no key-like text is stored in the repo.
FAKE_KEY = "sk-" + "proj-" + "Gd7" * 12


def at(day: int, hour: int, minute: int = 0) -> float:
    """Seconds after T0 (what msg() and FakeBoard take) for 2026-03-<day> <hour>:<minute> UTC."""
    return dt.datetime(2026, 3, day, hour, minute, tzinfo=dt.timezone.utc).timestamp() - T0


def chat(sid: str, title: str, source: str, rows: list) -> dict:
    return {"id": sid, "title": title, "source": source, "model": "example-model",
            "started_at": rows[0]["timestamp"], "last_activity_at": rows[-1]["timestamp"], "messages": rows}


def _stored_zlib(data: bytes) -> bytes:
    """A zlib stream of uncompressed blocks: the same bytes with every zlib build, unlike zlib.compress."""
    out = bytearray(b"\x78\x01")
    for i in range(0, len(data), 65535):
        block = data[i:i + 65535]
        out += struct.pack("<BHH", i + 65535 >= len(data), len(block), len(block) ^ 0xFFFF) + block
    return bytes(out + struct.pack(">I", zlib.adler32(data)))


def screenshot_png() -> bytes:
    """A 320x200 picture of an error dialog: title bar, red icon, three lines of text and an OK button."""
    w, h = 320, 200
    palette = [(236, 239, 243), (255, 255, 255), (52, 101, 164), (160, 170, 180), (210, 60, 60), (90, 98, 110),
               (220, 226, 234)]
    px = bytearray(w * h)

    def rect(x0, y0, x1, y1, c):
        for y in range(y0, y1):
            px[y * w + x0:y * w + x1] = bytes([c]) * (x1 - x0)
    rect(30, 25, 290, 176, 3)
    rect(31, 26, 289, 175, 1)
    rect(31, 26, 289, 46, 2)
    rect(40, 33, 130, 39, 1)
    for y in range(77, 114):
        for x in range(52, 89):
            if (x - 70) ** 2 + (y - 95) ** 2 <= 18 ** 2:
                px[y * w + x] = 4
    rect(68, 84, 73, 100, 1)
    rect(68, 104, 73, 109, 1)
    for right, y in ((262, 82), (232, 96), (250, 110)):
        rect(105, y, right, y + 7, 5)
    rect(210, 140, 272, 164, 3)
    rect(211, 141, 271, 163, 6)
    rect(228, 149, 254, 155, 5)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + bytes(px[y * w:(y + 1) * w]) for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 3, 0, 0, 0))
            + chunk(b"PLTE", bytes(c for rgb in palette for c in rgb)) + chunk(b"IDAT", _stored_zlib(rows))
            + chunk(b"IEND", b""))


def laptop(h: FakeHermes) -> None:
    s = at(3, 9, 15)
    h.add(chat("20260303_091500_3e8b21", "Draw a 7-day temperature chart", "desktop", [
        msg("user", "My weather dashboard gets the forecast as JSON from its own API. How do I draw a 7-day "
                    "temperature chart on the page, with the high and low for each day?", s),
        msg("assistant", "", s + 6,
            tool_calls=[tool_call("web_search", {"query": "small javascript line chart two series canvas"})]),
        msg("tool", '{"output": "Small chart libraries draw several line series on one canvas; most take an array '
                    'of labels and one array of values per series.", "exit_code": 0}', s + 9, tool_name="web_search"),
        msg("assistant", "", s + 12, tool_calls=[tool_call("read_file", {"path": "src/forecast.js"}, "call_2")]),
        msg("tool", '{"output": "export async function getForecast() {\\n  const res = await fetch(\'/api/forecast\');'
                    '\\n  return res.json();\\n}", "exit_code": 0}', s + 14, tool_name="read_file"),
        msg("assistant", "Use one canvas and a small chart library:\n\n- **Data:** take `date`, `high` and `low` "
                         "from each day that `getForecast()` returns.\n- **Lines:** one warm line for the highs, one "
                         "cool line for the lows.\n- **Axes:** short day names (Mon, Tue) along the bottom, degrees "
                         "on the left.", s + 40),
        msg("user", "How can I show the chance of rain as well?", s + 300),
        msg("assistant", "Add it as bars on a second axis from 0 to 100 %:\n\n1. Read `rain_chance` from each day\n"
                         "2. Draw it as light blue bars behind the lines\n3. Put the percent axis on the right\n"
                         "4. Show both values in the tooltip", s + 330,
            reasoning="Rain chance is a percentage, so it needs its own axis; bars keep it apart from the lines."),
        msg("user", "The chart looks blurry on my laptop screen. Why?", s + 900),
        msg("assistant", "The canvas is drawn at its CSS size, but your screen has two pixels for each CSS "
                         "pixel. Size the canvas for the screen and scale the drawing:\n\n```js\n"
                         "const ratio = window.devicePixelRatio || 1;\ncanvas.width = canvas.clientWidth * ratio;\n"
                         "canvas.height = canvas.clientHeight * ratio;\nctx.scale(ratio, ratio);\n```", s + 940),
        msg("user", "Thanks, that is enough for now.", s + 1200),
        msg("assistant", "Good luck with the dashboard! Ask again when you want hourly data.", s + 1210),
    ]))
    s = at(5, 20, 10)
    h.add(chat("20260305_201000_7a4f90", "Celsius or Fahrenheit by default?", "cli", [
        msg("user", "Should the weather dashboard show Celsius or Fahrenheit by default?", s),
        msg("assistant", "Pick it from the browser's language: **Fahrenheit** for `en-US`, **Celsius** for the "
                         "rest. Add a switch in the settings and keep the choice in `localStorage`.", s + 4),
    ]))
    shot = h.root / "images" / "upload_k3m9p_2q.png"  # where the desktop app keeps the screenshots you attach
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(screenshot_png())
    s = at(8, 14, 12)
    h.add(chat("20260308_141200_c90f3e", "What is this error dialog?", "desktop", [
        msg("user", f"@image:{shot}\n\nMy weather dashboard shows this when the page loads the forecast, and the "
                    "browser console says the request was blocked by CORS policy. What does it mean?", s),
        msg("assistant", "The dialog is your page's own error message: the request to the API failed. The page "
                         "runs on `http://localhost:5173` and the API on `http://localhost:8000`, two different "
                         "origins, so the browser blocks the reply unless the API allows the page. Add "
                         "`http://localhost:5173` to the API's allowed origins, so it sends an "
                         "`Access-Control-Allow-Origin` header, then reload the page.", s + 15),
    ]))
    s = at(2, 8, 55)
    h.add(chat("20260302_085500_5d2c7e", "Plan the dashboard's first week", "desktop", [
        msg("user", "Put the weather dashboard's first week on the Kanban board: the forecast chart first, then the "
                    "chart library question and dark mode.", s),
        msg("assistant", "", s + 5, tool_calls=[tool_call("kanban", {"action": "create", "assignee": "coder",
                                                                     "title": "Build the 7-day forecast chart"})]),
        msg("tool", '{"output": "Created t_5c1e01 on the board weather-dashboard.", "exit_code": 0}', s + 8,
            tool_name="kanban"),
        msg("assistant", "The chart card is on the board for the coder bot. The library comparison and dark mode "
                         "follow once it is done, and I will report back here.", s + 20),
    ]))
    s = at(3, 9, 20)  # a helper Hermes started from the chart chat
    h.add(chat("20260303_092000_8b1f4a", "Find a small chart library", "subagent", [
        msg("user", "Find two small JavaScript chart libraries that draw lines and bars on one canvas.", s),
        msg("assistant", "Chart.js and uPlot both draw several series on one canvas; uPlot is far smaller.", s + 30),
    ]), parent_session_id="20260303_091500_3e8b21")
    s = at(13, 7)
    h.add(chat("20260313_070000_1c9e33", "Summarise today's forecast", "oneshot", [
        msg("user", "Summarise today's forecast for the dashboard's morning note in one sentence.", s),
        msg("assistant", "Dry and mild, 14 °C at noon, with a 20 % chance of rain after six.", s + 6),
    ]))
    # One chat per round of work on a card, in the bot's own profile, named after the card.
    for sid, title, profile, start, ask, reply in (
            ("20260305_100100_c0d001", "Build the 7-day forecast chart", "coder", at(5, 10, 1),
             "Work on the card t_5c1e01: Build the 7-day forecast chart.",
             "Blocked: /api/forecast has no rain data yet, so the bars cannot be drawn."),
            ("20260306_140100_c0d002", "Build the 7-day forecast chart #2", "coder", at(6, 14, 1),
             "Work on the card t_5c1e01: Build the 7-day forecast chart.",
             "Done: highs and lows as two lines, rain as bars, checked on a phone-sized window."),
            ("20260307_080100_c0d003", "Show weather alerts", "coder", at(7, 8, 1),
             "Work on the card t_5c1e04: Show weather alerts.",
             "Blocked: the server has no alerts endpoint yet."),
            ("20260309_100100_7e5001", "Compare chart libraries: Chart.js vs uPlot", "researcher", at(9, 10, 1),
             "Work on the card t_5c1e02: Compare chart libraries: Chart.js vs uPlot.",
             "uPlot is far smaller and faster; Chart.js has nicer tooltips. Draft in the card's comments."),
            ("20260314_170100_c0d004", "Add dark mode", "coder", at(14, 17, 1),
             "Work on the card t_5c1e03: Add dark mode.", "Reading the system colour setting in the header first.")):
        h.add(chat(sid, title, "kanban", [msg("user", ask, start), msg("assistant", reply, start + 600)]),
              profile=profile)
    b = h.board("weather-dashboard", name="Weather dashboard")
    b.card("t_5c1e01", "Build the 7-day forecast chart", status="done", t=at(2, 9), assignee="coder",
           completed=at(6, 17), created_by="default",
           body="Show the next seven days as a chart on the dashboard's main page.\n\n- High and low temperature\n"
                "- Chance of rain as bars\n- A tooltip with the exact values",
           result="Chart added: highs and lows as two lines, rain as bars, and it redraws when the window is resized.")
    b.card("t_5c1e02", "Compare chart libraries: Chart.js vs uPlot", status="review", t=at(3, 9),
           assignee="researcher", body="Which one is smaller, and fast enough for a week of hourly data?",
           created_by="default")
    b.card("t_5c1e03", "Add dark mode", status="running", t=at(4, 9), assignee="coder",
           body="Follow the system setting, with a switch in the header. The chart colours change too.",
           created_by="default")
    b.card("t_5c1e04", "Show weather alerts", status="blocked", t=at(4, 10), created_by="dashboard",
           body="Waiting for the alerts endpoint on the server before the banner can be built.")
    b.card("t_5c1e05", "Check colour contrast for accessibility", status="scheduled", t=at(5, 9),
           assignee="reviewer", body="Check text, chart lines and the alert banner in both themes.",
           created_by="dashboard")
    b.card("t_5c1e06", "Animated rain background", status="archived", t=at(1, 18), created_by="dashboard",
           body="Old idea, parked: it used too much CPU on older laptops.")
    b.link("t_5c1e01", "t_5c1e02")
    b.link("t_5c1e01", "t_5c1e03")
    b.notify("t_5c1e01", "20260302_085500_5d2c7e", t=at(2, 9))  # Hermes reports back to the chat that made it
    b.comment("t_5c1e01", "researcher", "The forecast comes from /api/forecast, one entry per day.", t=at(2, 10))
    b.comment("t_5c1e01", "reviewer", "Looks good. The tooltips work with the keyboard too.", t=at(6, 16))
    b.comment("t_5c1e02", "researcher", "Draft: uPlot is far smaller and faster; Chart.js has nicer tooltips "
                                        "out of the box.", t=at(9, 11))
    b.comment("t_5c1e04", "reviewer", "Blocked until the server has an alerts endpoint.", t=at(7, 9))
    # Each run's metadata names its chat, except the second chart round's, which is found by its start time.
    b.run("t_5c1e01", "coder", "blocked", "The forecast API has no rain data yet.", start=at(5, 10),
          end=at(5, 10, 40), metadata={"worker_session_id": "20260305_100100_c0d001"})
    b.run("t_5c1e01", "coder", "completed", "Built the chart and checked it on a phone-sized window.",
          start=at(6, 14), end=at(6, 17))
    b.run("t_5c1e04", "coder", "blocked", "The server has no alerts endpoint yet.", start=at(7, 8),
          end=at(7, 8, 40), metadata={"worker_session_id": "20260307_080100_c0d003"})
    b.run("t_5c1e02", "researcher", "completed", "Drew the same chart with both and compared size and speed.",
          start=at(9, 10), end=at(9, 11), metadata={"worker_session_id": "20260309_100100_7e5001"})
    b.run("t_5c1e03", "coder", None, None, start=at(14, 17), status="running",
          metadata={"worker_session_id": "20260314_170100_c0d004"})
    for tid, kind, t in (("t_5c1e01", "created", at(2, 9)), ("t_5c1e01", "claimed", at(6, 14)),
                         ("t_5c1e01", "heartbeat", at(6, 15)), ("t_5c1e01", "completed", at(6, 17)),
                         ("t_5c1e03", "created", at(4, 9)), ("t_5c1e03", "claimed", at(14, 17)),
                         ("t_5c1e04", "created", at(4, 10)), ("t_5c1e04", "blocked", at(7, 9))):
        b.event(tid, kind, t)


def desktop(h: FakeHermes) -> None:
    s = at(10, 10, 30)
    h.add(chat("20260310_103000_d13b58", "Parse the forecast JSON in Python", "cli", [
        msg("user", "Write a small Python function that turns the forecast JSON from the provider into one row "
                    "per day: date, high and low.", s),
        msg("assistant", "Here is a version that reads the `daily` list and rounds the temperatures:\n\n"
                         "```python\nimport json\n\n\ndef daily_rows(raw):\n    data = json.loads(raw)\n"
                         "    return [(d[\"date\"], round(d[\"temp_max\"]), round(d[\"temp_min\"]))\n"
                         "            for d in data[\"daily\"]]\n```\n\n"
                         "| Date | High | Low |\n|---|---|---|\n| 2026-03-10 | 14 | 6 |\n| 2026-03-11 | 12 | 5 |\n"
                         "| 2026-03-12 | 15 | 7 |", s + 25),
    ]))
    s = at(11, 16, 30)
    h.add(chat("20260311_163000_e5f6a2", "Keep the weather API key out of the code", "desktop", [
        msg("user", "The weather dashboard's server calls the forecast provider, and the key sits in config.py:\n\n"
                    f"WEATHER_KEY = \"{FAKE_KEY}\"\n\nHow should I store it instead?", s),
        msg("assistant", "Move it out of the code into an environment variable and read it when the server "
                         "starts:\n\n```python\nimport os\n\nWEATHER_KEY = os.environ[\"WEATHER_API_KEY\"]\n```"
                         "\n\nThen create a new key with the forecast provider and delete the old one, because "
                         "the old one has been in a file.", s + 20),
    ]))
    s = at(12, 8, 15)
    h.add(chat("20260312_081500_f2a9d4", "Name ideas for the dashboard", "telegram", [
        msg("user", "Give me five short names for my weather dashboard.", s),
        msg("assistant", "1. Sky Glance\n2. Seven Days\n3. Front Window\n4. Rain or Shine\n5. Morning Sky", s + 8),
    ]))
    for sid, title, start, ask, reply in (
            ("20260312_140100_c0d101", "Cache forecast responses for 10 minutes", at(12, 14, 1),
             "Work on the card t_9d4b04: Cache forecast responses for 10 minutes.",
             "Done: forecasts are kept for 10 minutes per place, with a test."),
            ("20260313_100100_c0d102", "Write API tests with pytest", at(13, 10, 1),
             "Work on the card t_9d4b05: Write API tests with pytest.", "Faking the provider first.")):
        h.add(chat(sid, title, "kanban", [msg("user", ask, start), msg("assistant", reply, start + 600)]),
              profile="coder")
    b = h.board("weather-api", name="Weather API")
    b.card("t_9d4b01", "Rate-limit the public endpoints", status="todo", t=at(9, 10),
           body="One busy page should not use up the forecast provider's daily quota.")
    b.card("t_9d4b02", "Count requests per client", status="ready", t=at(9, 11), assignee="coder",
           body="Keep a counter per client address that resets every minute.\n\n| Endpoint | Limit per minute |\n"
                "|---|---|\n| /api/forecast | 60 |\n| /api/alerts | 30 |")
    b.card("t_9d4b03", "Send a Retry-After header", status="triage", t=at(10, 9),
           body="Tell a client that hit the limit how many seconds to wait.")
    b.card("t_9d4b04", "Cache forecast responses for 10 minutes", status="done", t=at(10, 12), assignee="coder",
           completed=at(12, 15), body="The provider updates its forecast every 10 minutes, so ask it at most once "
                                      "per place in that time.",
           result="Forecasts are kept in memory for 10 minutes per place; calls to the provider dropped by 80 %.",
           created_by="default")
    b.card("t_9d4b05", "Write API tests with pytest", status="running", t=at(11, 9), assignee="coder",
           body="Cover /api/forecast and the error replies, with the provider faked so the tests run offline.",
           created_by="dashboard")
    b.card("t_9d4b06", "Deploy to a small VPS", status="blocked", t=at(11, 10),
           body="Waiting for the server to be paid for before setting it up.")
    b.card("t_9d4b07", "Return errors as JSON", status="review", t=at(12, 9), assignee="coder",
           body="Errors should come back as JSON with an `error` message and the right status code, not as an "
                "HTML page.")
    b.link("t_9d4b01", "t_9d4b02")
    b.link("t_9d4b01", "t_9d4b03")
    b.comment("t_9d4b04", "reviewer", "Checked: a second request within 10 minutes comes from the cache.",
              t=at(12, 16))
    b.notify("t_9d4b04", "20260310_103000_d13b58", t=at(10, 12))
    b.run("t_9d4b04", "coder", "completed", "Added the cache and a test that the second request skips the provider.",
          start=at(12, 14), end=at(12, 15), metadata={"worker_session_id": "20260312_140100_c0d101"})
    b.run("t_9d4b05", "coder", None, None, start=at(13, 10), status="running",
          metadata={"worker_session_id": "20260313_100100_c0d102"})
    for tid, kind, t in (("t_9d4b04", "created", at(10, 12)), ("t_9d4b04", "claimed", at(12, 14)),
                         ("t_9d4b04", "completed", at(12, 15))):
        b.event(tid, kind, t)


def force_utc(argv: list):
    """Make local time UTC. Returns the exit code when a child process did the build instead, else None."""
    if os.environ.get("TZ") != UTC:
        if not hasattr(time, "tzset"):
            # Windows reads TZ only when a process starts.
            env = dict(os.environ, TZ=UTC)
            return subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), *argv],
                                  env=env).returncode
        os.environ["TZ"] = UTC
        time.tzset()
    if dt.datetime.fromtimestamp(0) != dt.datetime(1970, 1, 1) or dt.datetime.now().astimezone().utcoffset():
        raise SystemExit("Could not switch this Python to UTC, so the output would depend on this machine's time zone.")
    return None


def prepare(out: Path):
    """Get out ready for a build, emptying it if this tool made it before. Returns why it is refused, or None."""
    if out.exists() and not out.is_dir():
        return f"{out} exists and is not a folder."
    try:
        if out.is_dir() and any(out.iterdir()):
            if not (out / MARKER).is_file():
                return f"{out} is not empty and was not made by make_example.py. Choose a new or empty folder."
            # The marker stays, so a delete that fails halfway leaves a folder this tool still rebuilds.
            for p in out.iterdir():
                if p.name == MARKER:
                    continue
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p)
                else:
                    p.unlink()
        out.mkdir(parents=True, exist_ok=True)
        (out / MARKER).write_bytes(MARKER_TEXT)  # before the build, so a build that stops halfway can be rebuilt
    except OSError as e:
        return (f"could not remove or write {e.filename or out} ({e.strerror or e}). "
                "Close any program using it, then run make_example.py again.")
    return None


def build(out: Path) -> None:
    homes = []
    try:
        for device, fill in zip(DEVICES, (laptop, desktop)):
            h = FakeHermes(prefix="logbook-example-")
            homes.append(h)
            fill(h)
            h.settings(device=device, device_uid=f"example-{device.lower()}", archive_root=str(out))
        # The first device runs again at the end, so its INDEX.html lists the devices made after it.
        for h, device in list(zip(homes, DEVICES)) + [(homes[0], DEVICES[0])]:
            if h.run() != 0:
                log = (h.root / "hermes-logbook" / "archive.log").read_text(encoding="utf-8", errors="replace")
                raise SystemExit(f"The archive run for {device} failed:\n{log}")
    finally:
        for h in homes:
            h.close()
    for device in DEVICES:
        p = out / device / "contents" / "data" / "catalog.js"
        catalog = R.parse_data_js(p.read_text(encoding="utf-8"))
        catalog["updated"] = UPDATED  # the archive stamps the real time here
        C.atomic_write_text(p, R.data_js("catalog", device, catalog))


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description="Build a complete made-up logbook to look at.")
    ap.add_argument("output_folder", metavar="OUTPUT_FOLDER",
                    help="new or empty folder (or one this tool made before) for the example logbook")
    out = Path(ap.parse_args(argv).output_folder).expanduser().resolve()
    code = force_utc(argv)
    if code is not None:
        return code
    refused = prepare(out)
    if refused:
        print(f"make_example.py: {refused}", file=sys.stderr)
        return 2
    build(out)
    print(f"Example logbook written. Open {out / DEVICES[0] / 'INDEX.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
