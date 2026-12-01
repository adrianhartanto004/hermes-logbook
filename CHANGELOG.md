# Changelog

## 0.1.0 (2026-12-01)

The first version.

### Chats

- One read-only HTML page per chat: each prompt, a folded Work group with every tool call and
  result, and the final answer.
- `INDEX.html` lists the chats of every device, with a button per device, a title filter and a
  search across prompts, answers and screenshot text.
- Shows chats the way the Hermes app does: it keeps history saved by context compaction, and
  leaves out undone or edited-away messages and hidden helper rows. Notices (background process
  finished, turn failed and others) appear as notices.
- Copies attached screenshots while they are still in Hermes's cache, including screenshots
  attached in the Hermes desktop app (saved in `<Hermes home>/images/`), and reads their text with
  the operating system's OCR (Windows OCR, Apple Vision, or Tesseract on Linux if installed).
  On Windows, OCR starts PowerShell only from the `System32` folder, never by its bare name,
  which Windows would look for in the current folder first.
- A screenshot whose file Hermes has already deleted is taken from the message's own inline image
  data (PNG, JPEG, GIF or WebP only, with the same size limit and checks as other screenshots).
  Image links are never fetched and show as "Screenshot not available".
- Files and links attached in the desktop app are never copied. The prompt shows
  `attached file: <file name>` or `attached link: <address>` instead.
- In other text, such as a tool result, `[inline data]` replaces `data:` URLs and long runs of
  base64 text, while long folder paths stay.
- Works with every Hermes profile.
- Keeps screenshot copies when Hermes has cleared the originals, also through a lost or damaged
  `state.json`, a `--full` rebuild that stops halfway, a chat shown in basic view, a chat whose
  export fails while its page is gone, and a run in which a profile's chat database is missing.
  `contents/media/.hermes-logbook-media.json` records which copy each chat uses, naming
  attachments only by a hash of their path, so a rebuilt page links its copies again.
- A screenshot that another program holds open is shown as not available and copied on the next
  run.
- A run that cannot read its `state.json` takes the chat and card lists from the device's own
  data files and deletes no chat or card page and no screenshot copy. A `state.json` or
  `ocr-cache.json` that is valid JSON of the wrong type counts as unreadable, and a single
  damaged entry in `state.json` (a page name, media map or other field of the wrong type) is
  taken from the device's own data files the same way, with one log line.
- A profile whose `state.db` is missing or not a file in a run keeps its pages and copies, with
  one log line naming the profile. So does a profile whose `state.db` is damaged (not a
  database, empty, cut off, or without a sessions table) or cannot be opened read-only: the log
  names the profile, the file and the reason, the other profiles and the Kanban boards are still
  archived, and the run exits with code 3.
- Odd values in a chat's row in `state.db` (dates as ISO text, a count as text, a title that is
  not valid UTF-8 or is stored as a BLOB) are converted, so one odd row never stops a run.
- If a chat's export cannot be read (for example after an export format change), its page shows
  the plain text of Hermes's own HTML export of it (badge "basic view"), checked for keys like
  every page and without that export's markup or scripts; `search.py --read` prints that text.
  Tool calls and results nested too deeply to format as JSON are shown as plain text.
- Every time on a page shows the UTC offset in force at that moment, so summer and winter dates
  each keep their own offset, and the chat list's "updated" time shows its offset too. Page file
  names use the chat's start date in UTC, so they stay the same when the time zone changes.
- `INDEX.html` lists every data file under the device folder it came from, never under the name
  written inside it, so a renamed folder, a sync tool's conflict copy or a restored backup is
  listed as its own entry and never replaces another device's chats. A damaged or wrong-typed
  entry in another device's data is skipped, and the list, the search and the boards keep working.
- Uses wide screens: `INDEX.html` fills the window, so chat titles get the extra width and, from
  a 1920 px wide window, a board shows all its columns (archived too) without scrolling. Chat and
  card pages widen to 1600 px for code, tables and screenshots, while text lines stop at a
  readable length. Scrollbars follow the dark or light theme.

### Kanban boards

- One read-only page per card, from the default board and every board in
  `<Hermes home>/kanban/boards/` (boards archived in Hermes are skipped): status, assignee,
  times, parent and child cards, body, result, comments, runs and events (without heartbeats).
- A Boards view in `INDEX.html`, with one column per status in Hermes's order, and card search
  in the same search box as chats.
- Each card in the Boards view and in search results shows a one-line summary of its text, with
  `;` between list items and paragraphs.
- An empty column in the Boards view is a narrow rail with a coloured status dot and its name
  written sideways, as on the Hermes desktop board, so columns with cards get more room.
- Board databases are opened read-only, in one read transaction per board, and never written or
  copied. `--no-kanban` turns boards off; `--keep-deleted` keeps pages of deleted cards too.
- A board whose `kanban.db` is missing or not a file keeps its card pages, with a log line.

### Bot chats

- The chat list shows each Kanban bot chat (one Hermes chat per round of work on a card) inside
  the chat that started its card, behind a button such as `▸ 3 cards · 4 bot chats · 1 helper
  chat`: one box per card with its status and one link per round (`coder 1`, `coder 2`). Helper
  chats fold under their chat the same way. A card no chat started keeps its bot chats in the
  Boards view. Bot chats that match no card get one row per card title. A line above the list
  counts what is folded; Show every bot chat as its own row brings back the plain list.
- Hermes keeps the bot chats of a card it deletes. Without `--keep-deleted` the logbook removes
  them like the card, as it removes chats deleted in Hermes (page, screenshot copies, search
  text), with one log line. Such a chat is one the logbook linked to a card that is gone from its
  board, or an older one linked to no card while no card with its title was made at or before it
  started; that title check only covers chats between the first and newest run that names its
  chat, and keeps a chat that continues a linked one, one that started while a run of its bot was
  open, and one whose title names a card on a board (`Kanban task t_...`). Cards on archived
  boards (`kanban/boards/_archived/`) still count, and a removed chat stays removed until Hermes
  forgets it. A run that cannot be sure (a board, archived ones too, or its runs or subscriptions
  unreadable; no run naming its chat, as in an older Hermes; `HERMES_KANBAN_HOME` or
  `HERMES_KANBAN_DB` set, in the environment the logbook runs in, to boards outside the Hermes
  home; Kanban off; `state.json` unreadable) removes none. With `--keep-deleted` they stay on the kept card's page
  and its box in the chat that started it, marked `deleted in Hermes`, or as a title row marked
  `card deleted in Hermes`.
- One-off bot runs (single questions, not from a chat or a card) are left out of the chat list;
  the line above it says how many, and the plain list and search still show them.
- Filter by title also finds card titles inside a row. Board tiles show how many bot chats a card
  has and the chat it came from, and search results carry a badge with the same context.
- Chat, card and bot chat pages say how they are linked (`Work started from this chat`,
  `Started from the chat ...`, `Bot chat coder 3 for the card ...`). A page is written again only
  when its own links change.
- The links come from Hermes's own records, read read-only: the chat a run names, the chat Hermes
  reports back to, and the card a card was made from, with fallbacks by start time and by the
  message that names the card. Each device writes them to `contents/data/links.js`; `INDEX.html`
  checks every entry of another device's file, as with the other data files.

### Privacy

- Hides keys in two steps: Hermes's own redaction first, then the logbook's own check, which
  replaces keys Hermes only shortened (`sk-pro...a1b2`), common key formats and
  `password=`-style values with `[REDACTED]`. `tools/redaction_check.py` and
  `tools/kanban_check.py` test both steps with made-up keys against the installed Hermes.
- When the Python that runs the schedule cannot load Hermes's redaction (the system Python on
  macOS and Linux, for example), card text goes through it in the Python Hermes ships with, found
  again on every run so Hermes updates do not break it. If that fails, only the logbook's own
  check runs and the log says why. `setup_device.py --status` shows which one cards get.
- Opens Hermes's chat and board databases read-only, also while Hermes is closed, without
  creating files next to them, except SQLite's own `-shm` file when Hermes left a `-wal` file
  behind.
- No network connections, a Content-Security-Policy on every page, and writes only in the
  device's own folder and `<Hermes home>/hermes-logbook/`. Pages run only their own script,
  allowed by its hash, and chat and card text is rendered so that a link written in it can never
  add markup to the page.
- Chat titles go through the key check right after they are read, so page file names, the chat
  list and the search data never hold a key from a title.
- Deletes only pages and screenshot copies it made itself. Your own files in the media folder and
  sync conflict copies stay.
- Never writes or deletes through a symbolic link or junction: when the device folder, or a
  folder the run writes into, is a link, the run stops and names it.
- Writes pages, copies, data and state through a temporary file that reaches the disk before it
  replaces the old one, so a power cut leaves the old file or the new one.

### Setup and tools

- `setup_device.py` sets up a device in one step and adds a schedule (Task Scheduler,
  LaunchAgent or systemd user timer). It also has `--status` and `--remove`.
- `setup_device.py --take-over` lets a device take back its name after `--remove`, a reinstall or
  on a new computer; setup and `--remove` only replace or remove their own Hermes home's schedule,
  and `--status` shows the schedule's state only when it runs for this Hermes home (otherwise
  `none for this Hermes home (the schedule runs the logbook for ...)`, the same on every system).
  On Windows they look for the task in Task Scheduler's task list, which reads the same in every
  language, and a task or task list they cannot read is never replaced or removed. A relative
  `--hermes-home` or `HERMES_HOME` is made absolute before anything else, so `.` inside a
  profile's folder means the Hermes home that profile belongs to, for setup, runs and
  `search.py` alike.
- Setup starts `schtasks` by its full path in the Windows `System32` folder, writes `$` and `%`
  in the systemd unit so systemd does not expand them, and prints a crontab line in which `%`
  and shell characters in paths are escaped. On Linux, `--status` shows the last result of the
  timer's service next to the timer state, and on every system a scheduler that is missing or
  does not answer shows as `could not be read (...)` instead of an error.
- Setup refuses a logbook folder that holds the Hermes folder or your home folder (such as
  `%LOCALAPPDATA%`, `C:\Users` or `/home`), because the whole folder is shared with your other
  devices, comparing folders in any upper or lower case on Windows and macOS. It also refuses a
  path that is a file or lies below one, a folder this user cannot write to (tested with a small
  temporary file), a folder inside a device folder (its own old one or another device's), whose
  deletion would take the logbook with it, and a device folder of that name that the logbook did
  not make, with the same message the run would give. It also refuses a Hermes folder that does
  not exist (from `--hermes-home`, `HERMES_HOME` or the default place) instead of making it, so a
  mistyped path does not give a logbook that archives nothing; an empty one is accepted. It also
  refuses a Hermes or logbook folder it cannot look at because this user may not open a folder
  on the way. Each gets a plain message and exit code 2, and nothing is written.
- Setup asks for the device name and logbook folder only when someone can type an answer, and
  offers the device folder named in this device's `state.json` as the answers. With no answer
  (on Windows also when input comes from `NUL`, as when Hermes runs setup), it takes them from
  that folder and says so, or stops with a message that names `--device-name` and
  `--archive-folder`.
- `--interval` takes 5 to 1440 minutes and refuses other values; an empty `--device-name` or
  `--archive-folder` is refused instead of keeping the saved one; and `--status` and `--remove`
  cannot be combined with each other or with setup options.
- Device names Windows reserves are refused, including `COM0` and `LPT0`, and also with a dot
  and more after them (`NUL.txt`), as Windows opens the device for those names too.
- After a new device name or logbook folder, setup says where this device's old folder is, that
  it is no longer updated (devices that still use the old logbook folder list it and search its
  chats), and that it can be deleted once the other devices no longer need it. Setup never
  deletes it.
- A device folder's `.hermes-logbook.json` that is missing or damaged is written again when the
  device's own state shows the folder is its own. Otherwise runs and setup stop, name the folder
  and point to `--take-over`, so a second device with the same name never writes into it.
- A run never creates the logbook folder. When that folder or the device folder disappears during
  a run (an unplugged drive, a lost network share), the run stops before it writes the lists or
  deletes anything, and the next run carries on. A device folder that held pages and is missing
  or empty at the start of a run, such as an empty mount point while a share is away, is not
  filled again unless you run `archive.py --full`.
- A run that stops on an error logs `failed: TYPE: message`, and a device without chats still
  archives its Kanban boards. Log lines reach `archive.log` even when the console cannot show a
  character in them or has gone away, and the last line of a failed export's error output is
  masked like page text.
- A chat export that hangs is stopped after 15 minutes together with the programs it started
  (on Windows, `hermes.exe` is a launcher that starts Python), so later runs are not blocked. On
  Windows, a program left running after its launcher already exited may stay alive.
- One settings check for setup, runs and `search.py`: options must be real `true` or `false`, and
  lists must be lists. A missing settings file and a damaged one (empty, not JSON, or a value of
  the wrong type) get different messages; runs and `search.py` stop with exit code 2,
  `setup_device.py --status` says what is wrong, and running setup again repairs the file and
  keeps the device's ID from its state, also when the settings file is missing. After a repair,
  setup shows the options it wrote. A wrong-typed `keep_deleted_chats`, `include_screenshots`,
  `kanban`, `profiles` or `exclude_sources` makes setup stop and name the key instead of
  guessing, because the default could delete kept pages or put more into the shared folder than
  you chose. An empty `"profiles": []` counts as damaged, since it would archive no profile. When
  the settings file is missing, unreadable or empty but the device's last run kept pages of chats
  or cards deleted in Hermes, setup without `--keep-deleted` stops and changes nothing, so the
  first run does not delete those pages. Setup counts them from `state.json`, or, when that is
  lost too, from the device's own `catalog.js` and `boards.js`, and only pages still in the
  folder count. While a device folder it archived into before holds none of the pages its state
  lists (an unmounted share, a sync tool that has only brought back the marker or an empty
  `contents` folder so far), setup stops and changes nothing, and it never makes an empty logbook
  folder in its place. The folder is recognised in any upper or lower case on Windows. A device
  folder setup may not read gives a plain message instead of an error. For a folder removed on
  purpose, setup suggests renaming `state.json` to `state.json.old`, which can be undone. A
  logbook folder on a drive that is not there gives a plain message instead of an error.
- A saved Hermes command that no longer exists is looked for again as on first setup. When no
  Hermes command is found, a run logs it once, keeps the pages of the changed chats, counts them
  as failed and still archives the Kanban boards.
- A `.hermes-logbook.json` whose device ID is not text counts as damaged, and one with this
  device's ID but another device name is written again with one log line.
- `search.py` searches, lists and reads the chats and cards of all devices from a terminal, for
  people and for Hermes. It checks every entry in other devices' data files: a damaged entry, or
  a device whose chat list cannot be read, is left out with one line naming the device, and
  `--read` refuses page data of the wrong shape with a plain message. A file name that matches
  pages on several devices lists them (`--device` picks one), a page reached only through a link
  out of the logbook folder is refused, blank search words and a `--limit` below 1 are refused,
  and control characters in archived text are not printed.
- A device folder that has its `.hermes-logbook.json` or a `contents` folder but no chat list yet
  (a sync that has not finished) shows as `Not available` in `INDEX.html` and in `search.py`,
  also with `--device`, instead of being left out.
- On Windows and macOS, a device name that differs from the device's folder only in upper and
  lower case keeps the folder's spelling, so the device is listed once on every device.
- `tools/make_example.py` builds an example logbook from made-up data: two devices working on a
  weather dashboard web app, with chats and Kanban boards, to look at or take pictures of.

### Known limits

- A screenshot path that Hermes reuses for a different picture keeps showing the first copy, even
  with `--full`.
- The logbook cannot tell a Hermes profile you deleted from one whose chat database it could not
  read, so the pages of a deleted profile stay until you leave it out of `"profiles"` in
  `settings.json`.
- Every device's `INDEX.html` runs the other devices' data files as scripts (a page opened from
  disk cannot read them any other way), so anyone who can write into the logbook folder can run
  script there. Share the folder only with your own devices.
- When `state.json` is lost together with the device's own `catalog.js` (for chats), or with its
  `cardsearch.js` or `boards.js` (for cards), a page of a deleted chat or card kept with
  `--keep-deleted` stays for that run but goes on the next one.
- Copies your sync tool makes itself (conflict copies such as `*.sync-conflict-*`, Syncthing's
  `.stversions` folder, a cloud drive's conflicted copies) and `.tmp-*` files left by a stopped
  run are never removed, also when they hold a chat deleted in Hermes.
  `references/privacy.md` shows how to find and delete them.
- After a new device name or logbook folder, the old device folder's pages may show screenshots
  that Hermes has cleared since; the new folder cannot copy those again.
- A helper chat that a bot chat started is a row of its own in the chat list.
- An older bot chat of a deleted card (from before the logbook linked it) keeps its title row when
  another card with the same title, made before the chat started, is still on a board, or when it
  started outside the span of the runs that name their chat. The bot chats of the newest deleted
  card that the logbook never linked wait for a later run that names its chat.
