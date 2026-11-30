# Contributing

Bug reports and pull requests are welcome. A few rules keep everyone's chats private.

## Reporting a bug without sharing your chats

Never attach real chats, Kanban cards, pages, screenshots of either, logs, or your `state.db` or
`kanban.db`. They can contain private information even after redaction.

Include this instead:

1. Your operating system, Python version and Hermes version (`hermes --version`).
2. The output of `python setup_device.py --status`, after you replace any folder names that
   identify you. It shows the settings, the `Card redaction` line and the last log lines. Log
   lines hold counts, chat and card IDs and error types, never chat or card text.
3. What you expected and what happened.
4. If a page looks wrong, describe it, or rebuild the problem with made-up data (see below).

Report security and privacy problems privately, as described in [SECURITY.md](SECURITY.md).

## Made-up data only

Every test, example, screenshot and issue uses invented data.

- To look at a full logbook, build the example: `python tools/make_example.py ../example-logbook`,
  then open `../example-logbook/Laptop/INDEX.html`. It makes two made-up devices with chats and
  Kanban boards in a temporary fake Hermes home, and runs the real `archive.py` on them. Use a
  new or empty folder outside the repository, and never commit the output.
- To rebuild a problem in a test, use the helpers in `tests/helpers.py` and
  `tools/fake_hermes_home.py`: made-up chats, `FakeHermes` (a fake Hermes home with a fake
  `hermes` command) and `FakeBoard` (a Kanban board with Hermes's table layout).
- Build secret-looking strings at run time, as `FAKE_OPENAI_KEY` in `tests/helpers.py` does, so
  no key-like text is stored in the repository.

## Running the tests

Requirements: Python 3.9 or newer, no extra packages. From the repository folder:

```bash
python -I -B -m unittest discover -s tests -t tests
```

A good run ends with `OK`. Some tests are skipped where something they need is missing: the
page-script tests need `node`, `RealHermesSchema` needs a Python that can import Hermes's code
(the Python that runs Hermes), two need permission to create symbolic links (on Windows,
Developer Mode), two run only on a file system that ignores upper and lower case (Windows
and macOS by default), two run only on Windows, and two skip when run as root (one of them also
on Windows).

## The three checks

Run these before you open a pull request. None of them changes the repository or your Hermes
data, and none prints key values.

```bash
python tools/privacy_check.py --history
python tools/redaction_check.py
python tools/kanban_check.py
```

- `privacy_check.py` looks for personal data (email addresses, IP addresses, user folders, chat
  IDs), key-like text and unexpected files in every tracked file, and with `--history` in every
  commit and its author and committer emails, which must be the GitHub no-reply address.
  Maintainers who sign commits with their own address may allow it with
  `--allow-email ADDRESS` (repeatable). Add `--denylist FILE` to look for your own private
  words too; keep that file outside the repository.
  It ends with `Privacy check passed: ...` and exit code 0.
- `redaction_check.py` passes made-up keys in 42 formats through your installed Hermes's
  redaction and then the logbook's check. It ends with
  `42 formats; 0 still show part of the secret after the logbook's check.`
- `kanban_check.py` runs the logbook on a throwaway board built with Hermes's own Kanban code and
  checks the pages, the Boards data, the search data and the key hiding. Run it with the Python
  that runs Hermes. It ends with `9 made-up keys, 0 with a visible piece; 0 problem(s).`

[SECURITY.md](SECURITY.md#after-a-hermes-update) explains both Hermes checks and their exit codes.
If you have Hermes installed, installing the skill from your fork with
`hermes skills install <your GitHub name>/hermes-logbook/skills/hermes-logbook` runs Hermes's
skill scanner on it: the verdict must stay `safe`.

## Rules for changes

- Standard library only, and Python 3.9 compatible (the `python3` that comes with Apple's
  Command Line Tools is 3.9).
- No network access in any script.
- Only ever write inside `<logbook folder>/<device>/` and `<Hermes home>/hermes-logbook/`, apart
  from the background job setup creates and temporary files. Only delete files this tool created.
- Never open Hermes's databases for writing, and never open `.env`, `auth.json` or `config.yaml`.
- In Python, read environment variables with `os.environ.get(...)` only: Hermes's skill scanner
  treats other `os.environ` access as a possible leak.
- Keep the skill folder's scan verdict `safe`. Avoid patterns the scanner reports as high or
  critical (see [SECURITY.md](SECURITY.md)).

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/): a type, an optional scope in
brackets, and a short summary, for example `docs(readme): explain the Boards view`. Types used
here: `feat`, `fix`, `docs`, `test`, `refactor` and `chore`.

## Project layout

```text
skills/hermes-logbook/        the skill that gets installed
  SKILL.md                    instructions Hermes follows
  references/                 privacy and troubleshooting notes
  scripts/                    archive.py, setup_device.py, search.py and their helpers
                              (logbook_common, logbook_kanban, logbook_links,
                              logbook_render, logbook_ocr, ocr_windows.ps1, ocr_macos.js)
tests/                        unit and end-to-end tests (made-up chats and boards, fake Hermes)
tools/fake_hermes_home.py     made-up Hermes home shared by the tests and make_example.py
tools/make_example.py         builds a made-up logbook to look at (never commit its output)
tools/privacy_check.py        pre-publish check for personal data and unexpected files
tools/redaction_check.py      checks key hiding against your installed Hermes
tools/kanban_check.py         checks the Kanban export against your installed Hermes
```
