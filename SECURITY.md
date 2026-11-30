# Security

## Reporting a problem

Report security and privacy problems privately through GitHub: open the repository's Security
tab and click Report a vulnerability. Please don't open a public issue for them, and never attach
real chats, cards, pages or logs.

## What the logbook does, and what it never does

| It does | It never does |
|---|---|
| Opens each Hermes profile's chat database (`state.db`) read-only, to see which chats changed, and searches the default profile's messages for a Kanban card's ID to find the chat that made it | Write to Hermes's databases, or copy them, or store message text it read only to link a card |
| Runs `hermes sessions export --redact` for each changed chat, with only a short list of environment variables (no keys or tokens) | Open Hermes's `.env`, `auth.json` or `config.yaml` |
| Opens each Kanban board database (`kanban.db`) read-only, in one read transaction | Write to a board, or copy its database file |
| Runs Hermes's own redaction on card text, in its own process or in Hermes's own Python (one child process per run) | Write card text that has not been through at least its own check |
| Writes pages into `<logbook folder>/<this device>/` | Write into another device's folder |
| Keeps its settings, state and log in `<Hermes home>/hermes-logbook/` | Change Hermes's settings |
| Copies screenshots that are real image files inside Hermes's attachment folders (`cache`, `image_cache` and `images`), or decodes them from the chat's own inline PNG, JPEG, GIF or WebP data | Copy any other file, even if a chat mentions its path, or fetch a picture from the network |
| Adds one scheduled job when you run `setup_device.py` | Schedule anything when the skill is only installed |
| Deletes pages and screenshot copies it created itself | Delete anything else, such as your own pictures or a sync tool's conflict copies in its media folder |
| Stops with a message when its device folder, or a folder it writes into there, is a symbolic link or junction | Write or delete through a link. A run never creates the logbook folder (only setup does, for a folder you name) |
|  | Connect to the network, or send data anywhere |

A screenshot copy is deleted only when the logbook's state file, or the
`contents/media/.hermes-logbook-media.json` it keeps next to the copies, shows that the logbook
made it, and no kept chat uses it. A run that cannot read its state file deletes no chat or card
page and no copy, except files of the pre-release version it has replaced. A damaged chat entry
in the state file has the same effect for chat pages and copies, and a damaged card or board
entry for card pages. A state entry whose page name is not one the logbook makes counts as
damaged, so it never names a file outside the device folder. A run never writes
into a device folder whose `.hermes-logbook.json` names another device. When that file is damaged,
or missing from a folder that holds files, the run writes it again only if this device's own state
shows the folder is its own; otherwise it stops and writes nothing.

A database Hermes has closed is opened with SQLite's immutable flag, so the logbook creates no
files next to it, except SQLite's own `-shm` file when Hermes left a `-wal` file behind (the
database is then read through that `-wal` file, which may hold saved changes, and SQLite needs
the `-shm` file for that). While Hermes has a database open, the logbook reads it through Hermes's own
`-wal` and `-shm` files. If it cannot open the database read-only that way, it does not read it
in that run, logs why, and tries again on the next run. It never reads such a database without
those files, which may hold saved changes.

## Secrets

Chats are hidden in two steps:

1. The logbook exports every chat with Hermes's redaction turned on (`--redact`). That redaction
   shortens most keys instead of hiding them: it keeps the first 6 and last 4 characters (for
   example `sk-pro...a1b2`). A few secrets pass through it completely, such as the secret part of
   a SendGrid key, or a `db_password=...` line in text that also contains a web link.
2. The logbook then runs its own check over everything it writes, including chat titles and the
   text read from screenshots. It replaces these with `[REDACTED]`:
   - keys that Hermes shortened, such as `sk-pro...a1b2`;
   - OpenAI and Anthropic style keys, GitHub and GitLab tokens, AWS access keys, Google API keys,
     SendGrid keys, Slack and Telegram tokens, JWTs and private key blocks;
   - `Bearer` tokens, and the values of settings named like a password, secret, API key or access
     token (`db_password=...`, `"clientSecret": "..."`).

To keep ordinary text readable, the check leaves words, numbers and version ranges around `...`
alone (`origin...HEAD`, `v1.2.3...v1.3`, `2020...2024`), unless they start like a known key or
follow a setting name like the ones above.

Cards are read straight from the board database, so Hermes's export never sees them. The logbook
passes every piece of card text (titles, bodies, results, comments, run summaries, names and
board names) through Hermes's own redaction itself, then through the same check:

1. If the Python that runs the logbook can load Hermes's redaction from
   `<Hermes home>/hermes-agent`, it runs in that process.
2. If it cannot, the logbook looks for Hermes's own Python in `<Hermes home>/tools/python-*` on
   every run, takes the newest, and runs the redaction there in one child process per run. The
   child starts with `-I -B` and gets only a few environment variables, none of them keys or
   tokens.
3. If that fails too, card text gets the logbook's own check only, and `archive.log` gets one line
   that says why. If Hermes's redaction raises an error on a card, nothing from that card is
   written and its old page is kept.

`setup_device.py --status` shows which of these applies, on its `Card redaction:` line:
`Hermes's + own`, `Hermes's + own (run in Hermes's Python python-...)`, or `own only (...)` with
the reason.

Limits you should know about:

- A password written as a plain word ("my password is sunshine42") may not be caught.
- The logbook copies screenshot images unchanged. The check only covers the text read from them.
- The system prompt is left out unless you turn it on, because it contains your memory notes and
  skill list.

## The pages

- Each page carries a Content-Security-Policy (`default-src 'none'`) that blocks loading anything
  from web addresses: no scripts, images, fonts or trackers from elsewhere. Only the page's own
  script runs: the policy allows it by its SHA-256 hash, so markup that ends up in a page cannot
  run an event handler or a `javascript:` link.
- The logbook treats chat and card text as untrusted. It stores the text as escaped JSON. A small
  renderer shows it: it escapes every character that HTML reads as markup, then adds only its own
  formatting (bold, italics, code, lists, tables and links). Links only work for `http(s)` and
  `mailto` addresses, and only open when you click them.
- A chat whose export cannot be read gets a page with the plain text of Hermes's own HTML export
  of it (badge "basic view"), checked for keys like every other page. None of that export's
  markup or scripts is kept.
- Every device's `INDEX.html` loads the other devices' data files (`contents/data/*.js`) as
  scripts, because a page opened from disk cannot read data files any other way. So anyone who
  can write into the logbook folder can run script in every device's `INDEX.html`. That script
  can read everything the page loads (the chat lists, the search text of every device's chats,
  the boards and the card text), change what the page shows, and send the browser to a web
  address with that data in it: the policy stops the page from loading web addresses, but not
  from leaving for one. Such a writer can also replace any page. Share the logbook folder only
  with your own devices, and never with a send-and-receive peer you do not control.

## After a Hermes update

Run the two checks below from a clone of this repository whenever Hermes updates. Neither prints a
key value, and neither touches your real Hermes data.

### `tools/redaction_check.py`

It builds made-up keys in 42 formats, passes each through Hermes's real redaction (the same one
`hermes sessions export --redact` uses) and then through the logbook's check, and reports any
4-character piece of a key that is still visible.

```bash
python tools/redaction_check.py
python tools/redaction_check.py --hermes-src "<Hermes home>/hermes-agent"
```

Without `--hermes-src` it looks for Hermes's source in `$HERMES_HOME/hermes-agent`,
`%LOCALAPPDATA%\hermes\hermes-agent` and `~/.hermes/hermes-agent`. It prints one line per format,
`hidden` or `VISIBLE`, with what Hermes's redaction alone did, and ends with:

```text
42 formats; 0 still show part of the secret after the logbook's check.
```

Exit code 0 means nothing is visible, 1 means something is, and 2 means the check could not
run. For `Could not load Hermes's redaction from ...`, run it again with the Python that runs
Hermes. For `Hermes's source folder was not found. Pass it with --hermes-src.`, add
`--hermes-src` with the folder that holds Hermes's code.

### `tools/kanban_check.py`

It builds a throwaway Hermes home with Hermes's own Kanban code (two boards, cards with comments,
a parent and child link, a finished run, a heartbeat and made-up keys), runs the logbook on it and
checks the result. It must run with the Python that runs Hermes, because it imports Hermes's
Kanban code. On Windows, that is the `python.exe` in a `venv\Scripts` folder under
`%LOCALAPPDATA%\hermes\installs\`.

```bash
python tools/kanban_check.py
python tools/kanban_check.py --keep    # keep the temporary folder and print where it is
```

A good run prints `ok` on every check line (or `skipped` for the heartbeat check when Hermes
recorded no heartbeat), `hidden` for every made-up key, and ends with:

```text
9 made-up keys, 0 with a visible piece; 0 problem(s).
```

Exit code 0 means all good, 1 means a problem was found (the line starts with `PROBLEM` or
`VISIBLE`), and 2 means Hermes's Kanban code could not be loaded. With another Python it stops
with exit code 2 and `Run this check with the Python that runs Hermes.`

## What Hermes's install scan reports

Hermes scans skills before installing them. Its scanner rates this skill `safe`, with these
informational (medium) notes:

| Note | Why it is there |
|---|---|
| `persistence`: crontab, systemd, LaunchAgents | `setup_device.py` can add a scheduled job (only when you run it), and `--remove` takes it away again |
| `execution`: Python subprocess | The scripts run `hermes sessions export`, the scheduler commands, the operating system's OCR tool and, for card text, Hermes's own Python |

If a future version produces a high or critical finding, Hermes blocks the install. Please report
it if that happens.

## The Windows text reader

On Windows, `ocr_windows.ps1` reads the text in screenshots with the OCR engine built into
Windows. The logbook starts it with `-ExecutionPolicy Bypass` for that one PowerShell process
only, because Windows blocks local `.ps1` files by default. The script only reads the image files
it is given and writes one JSON file.

## Before every release

- All tests pass on Windows, macOS and Linux.
- Hermes's own scanner rates the skill folder `safe`.
- `tools/privacy_check.py --history` finds no personal data, keys or unexpected files in any
  commit. Author and committer emails must be the GitHub no-reply address, unless a maintainer
  allows their own with `--allow-email`.
- `tools/redaction_check.py` and `tools/kanban_check.py` pass with the newest Hermes.
- The schedule has been tested for real (setup, a run, `--status`, `--remove`) on every operating
  system the release says it supports.
