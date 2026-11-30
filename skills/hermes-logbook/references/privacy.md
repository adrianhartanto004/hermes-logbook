# Privacy and safety

## What a chat page contains

- The messages you and Hermes exchanged, as the Hermes app shows them, including tool calls and
  their results (folded under "Work").
- Screenshots you attached (copied from Hermes's attachment folders `cache`, `image_cache` and
  `images`, where the desktop app keeps them), and the text your operating system's built-in
  OCR read from them. When Hermes has deleted the file, the picture is decoded from the inline
  image data in the chat's own export instead (PNG, JPEG, GIF or WebP only, with the same size
  limit and checks). Pictures are never fetched from the network, and a message's own image
  data never appears as text in a page or in the search data. In other text, such as a tool
  result, `[inline data]` replaces `data:<type>;base64,` URLs (with up to 8 parameters such as
  `;name=a.png`, also wrapped over several lines, where each later line has 16 or more
  characters or ends in `=`) and runs of 200 or more base64 characters without spaces that
  contain `+`, `/` or `=`, mix upper case, lower case and digits, and have at most one `/` per
  16 characters, so long folder paths stay.
- For files and links you attached in the desktop app, only a note line in the prompt:
  `attached file: <file name>` (without its folder) or `attached link: <address>`. The files
  themselves are never copied.
- The chat's title (with keys masked, as in the file name, the chat list and the search data),
  start and last-activity time, model name, source and chat ID. Each time shows the UTC offset
  in force at that moment, so a summer date keeps its summer offset.
- When the chat's export cannot be read: only the plain text of Hermes's own HTML export of it
  (badge "basic view"), with keys masked, never that export's markup or scripts.
- For a chat that started Kanban cards: each card's title and status, and links to its bot chats
  and to the chat's helper chats. For a bot chat: its card and the chat that started it.

## What a card page contains

- One page per Kanban card, from the default board and every board in
  `<Hermes home>/kanban/boards/` (archived boards are skipped): title, board, status, assignee,
  created and completed time, card ID, links to parent and child cards, the body and result,
  every comment (author, time, text), every run (profile, outcome, start, end, summary) and the
  card's events (heartbeats are left out). Also the chat or card it was made from, who made it
  (the board, a bot or Hermes) and links to its bot chats.
- `INDEX.html` gets each card's title, a one-line summary of its body, status, assignee and
  created date for the Boards view, and the body and comments for its search. From
  `contents/data/links.js` it gets each card's title, status, page, who made it, the chat that
  started it, the card it was made from and its bot chats, as chat IDs, and, with `--keep-deleted`,
  which kept bot chats belong to cards deleted in Hermes; no message text.
- When Hermes made a card but kept no record of the chat it was made in, the logbook searches the
  default profile's messages from within 10 minutes of the card's creation for the card's ID, to
  find that chat. Cards made on the board or by a bot are never searched for. Nothing of those
  messages is stored for this.

## What the logbook hides or leaves out

- Secrets in chats. The logbook exports every chat with Hermes's own `--redact` option, which
  shortens most keys to their first and last few characters (for example `sk-pro...a1b2`). It
  then runs a second check over everything it writes (titles, screenshot text and the rest) and
  replaces shortened keys, common key formats and `password=`-style values with `[REDACTED]`. No
  automatic check is perfect: if you pasted a password in plain words, it may still be visible.
- Secrets in cards. Every piece of card text (title, body, result, comments, run summaries,
  names, board names) first goes through Hermes's own redaction, then through the same second
  check. Hermes's redaction runs in the logbook's own Python when that Python can load it from
  `<Hermes home>/hermes-agent`. When it cannot (the system Python on macOS and Linux, for
  example), the logbook finds Hermes's own Python in `<Hermes home>/tools/python-*` on every run
  and runs the redaction there, in one child process per run that gets no keys or tokens in its
  environment. If that fails too, only the second check runs, the log says why, and no card text
  is written without at least the second check. `setup_device.py --status` shows which one cards
  get on its `Card redaction:` line: `Hermes's + own`,
  `Hermes's + own (run in Hermes's Python python-...)`, or `own only (...)` with the reason.
  `tools/kanban_check.py` tests both steps with made-up keys against your installed Hermes.
- The system prompt, unless you turn it on with `--include-system-prompt`. It contains your
  memory notes and skill list.
- Messages you undid or edited away, and hidden helper messages, the same as in the Hermes app.

The logbook does not change screenshot images: a key that is visible in a screenshot stays
visible in the picture, because the second check only covers the text read from it.

## What this skill never does

- It never connects to the network. Pages have a Content-Security-Policy that blocks loading
  anything from web addresses and runs only the page's own script, and links only open when you
  click them.
- It never opens Hermes's `.env`, `auth.json` or `config.yaml`, and never changes Hermes.
- It opens Hermes's chat databases read-only, only to see which chats changed. The chat content
  comes from Hermes's own export command, which gets only a short list of environment variables
  (no keys or tokens).
- It opens Kanban board databases read-only (one read transaction per board), never writes to
  them and never copies the database files.
- It creates no files next to a database, except SQLite's own `-shm` file when Hermes left a
  `-wal` file behind (the database is then read through that `-wal` file, as while Hermes has it
  open). A database Hermes has closed is opened with SQLite's immutable flag. While Hermes has
  it open, the logbook reads it through Hermes's own `-wal` and
  `-shm` files; if that cannot be done read-only, it skips the database for that run and the log
  says `profile NAME: could not read ... (DatabaseUnreadable: ...)` (chats) or
  `board NAME: could not be read (...)` (boards).
- To hide keys in card text it loads Hermes's own redaction code, into its own process or into
  Hermes's own Python; it changes nothing in Hermes.
- It only writes in two places: the logbook folder (only its own device subfolder) and its own
  folder `hermes-logbook` inside the Hermes home folder (settings, state, log). It only deletes
  pages and screenshot copies it created itself, never other files in its folders (your own
  pictures, a sync tool's conflict copies), and no page or copy in a run that could not read
  its state file, except files of the pre-release version it has replaced.
- It never writes or deletes through a symbolic link or junction: if its device folder or a
  folder it writes into there is a link, the run stops and says which one. A run never creates
  the logbook folder, and does not fill its device folder again once that folder held pages and
  is now missing or empty, so pages do not land on a local disk while a drive or share is away.
- Next to the screenshot copies it keeps `.hermes-logbook-media.json`, which records which copy
  each chat uses, so pages keep their screenshots when the state file is lost. It names each
  attachment only by a hash of its path, never by the path itself.
- It only copies screenshots that are real image files inside Hermes's own attachment folders
  (`cache`, `image_cache` and `images`), or decodes the chat's own inline PNG/JPEG/GIF/WebP
  data, so a file path typed into a chat cannot make it copy other files.

## Copies your sync tool keeps

Deleting a chat or card in Hermes removes its page from the logbook on the next run (unless you
chose `--keep-deleted`), and your sync tool then removes it on your other devices. Hermes keeps
the bot chats of a card it deletes; the logbook removes those too, with their screenshot copies,
in the first run that can be sure they belong to the deleted card (unless you chose
`--keep-deleted`), and keeps them removed until Hermes forgets them. A run is not sure, and removes
nothing, when a board (archived ones in `kanban/boards/_archived/` too) cannot be read, no run
names the chat it worked in, `HERMES_KANBAN_HOME` or `HERMES_KANBAN_DB` is set, in the environment
the logbook runs in, to boards outside the Hermes home (a scheduled run does not see them when they
are only in Hermes's own `.env` or your shell), Kanban is off, or `state.json` cannot be read. A
chat that continues a linked one, started while a run of its bot was open, or names a card on a
board in its title is never removed by its title alone. Copies that
the sync tool made itself are not removed, because the logbook only deletes files it made:

- conflict copies, such as `*.sync-conflict-*` files (Syncthing) or `... conflicted copy ...`
  files (Dropbox). Other cloud drives name them their own way, for example with the computer's
  name added to the file name;
- old versions, such as Syncthing's `.stversions` folder in the logbook folder (when file
  versioning is on), or a cloud drive's version history and recycle bin;
- leftover `.tmp-*` files: a half-written page or data file from a run that was stopped at the
  wrong moment, or an empty test file that setup could not remove from the logbook folder.

These can hold chats and cards you have deleted in Hermes, and they stay until you delete them.
To list them, run this with your logbook folder in place of `$HOME\HermesLogbook` (Windows) or
`$HOME/HermesLogbook` (macOS and Linux), and keep the quotes, so a folder name with spaces
stays one path:

```powershell
# Windows (PowerShell)
Get-ChildItem -LiteralPath "$HOME\HermesLogbook" -Recurse -Force | Where-Object { ($_.Name -like '*.sync-conflict-*' -or $_.Name -like '*conflicted copy*' -or $_.Name -like '.tmp-*' -or $_.Name -eq '.stversions') -and $_.FullName -notmatch '\\\.stversions\\' } | Select-Object -ExpandProperty FullName
```

```bash
# macOS and Linux
find "$HOME/HermesLogbook" \( -name '*.sync-conflict-*' -o -name '*conflicted copy*' -o -name '.tmp-*' -o -name .stversions \) -prune -print
```

Check the list, then delete what you no longer want, while no logbook run is in progress: on
Windows, replace `| Select-Object -ExpandProperty FullName` with `| Remove-Item -Recurse -Force`;
on macOS and Linux, replace `-print` with `-exec rm -rf {} +`. Do this on every device, as a
sync tool may not pass on the deletion of a conflict copy or of its own version folder. Look
for other cloud conflict copies by name, and delete old versions kept by a cloud drive on its
website.

## Who can see the logbook

Anyone who can open the logbook folder can read your chats and cards. Keep the folder on your own
devices, share it only with a private sync tool, and do not share it with other people. If you
use a cloud-drive folder, that company stores a copy of your chats.

Anyone who can write into the folder can replace any page, and can run script in every device's
`INDEX.html`, because that page loads the other devices' data files as scripts (a page opened
from disk cannot read them any other way). Such a script can read the chat lists, search text,
boards and cards of all devices that the page loads, and send them to a web address by leaving
the page. Share the folder only with your own devices, never with a send-and-receive peer you do
not control.
