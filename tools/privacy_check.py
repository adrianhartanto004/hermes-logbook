#!/usr/bin/env python3
"""Check the repository for personal data, keys and unexpected files before publishing.

    python tools/privacy_check.py                   # files git tracks now (including staged ones)
    python tools/privacy_check.py --history         # every file in every commit, plus commit metadata
    python tools/privacy_check.py --denylist FILE   # also look for your own private words
    python tools/privacy_check.py --history --allow-email ADDRESS   # also accept a commit email you sign with

The deny-list is a text file with one word or phrase per line (case-insensitive;
lines starting with "re:" are regular expressions; "#" starts a comment). Keep it
OUTSIDE the repository, so the list itself is never published.

In --history mode, author and committer emails must be GitHub no-reply addresses, or match an
--allow-email value (repeatable). An allowed email is still reported inside files and commit messages.

Exit code 0 means clean. Anything else means: look at the report before publishing.
This script only reads; it never changes files or history.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "skills" / "hermes-logbook" / "scripts"))
import logbook_common as C  # noqa: E402

ALLOWED = [
    "README.md", "SECURITY.md", "CONTRIBUTING.md", "CHANGELOG.md", "LICENSE", ".gitignore", ".gitattributes",
    ".github/workflows/*.yml",
    "skills/hermes-logbook/SKILL.md",
    "skills/hermes-logbook/references/*.md",
    "skills/hermes-logbook/scripts/*.py",
    "skills/hermes-logbook/scripts/*.ps1",
    "skills/hermes-logbook/scripts/*.js",
    "tests/*.py",
    "tools/*.py",
    "docs/*.md",
    "docs/*.png",
]
IMAGE_EXT = {".png"}
MAX_TEXT = 200 * 1024
MAX_IMAGE = 1536 * 1024

PATTERNS = [
    ("email address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("IPv4 address", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")),
    ("MAC address", re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")),
    ("Windows user folder", re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!you\b|USER\b|USERNAME\b|Public\b|x\b)[A-Za-z0-9._-]+",
                                       re.I)),
    ("macOS user folder", re.compile(r"/Users/(?!you\b|USER\b|Shared\b|x\b)[A-Za-z0-9._-]+")),
    ("Linux home folder", re.compile(r"/home/(?!you\b|user\b|runner\b|x\b)[A-Za-z0-9._-]+")),
    ("Syncthing device ID", re.compile(r"\b[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}\b")),
    ("Hermes chat ID", re.compile(r"\blocal-[0-9a-f]{16,}\b")),
]
ALLOWED_MATCHES = {"127.0.0.1", "0.0.0.0", "noreply@github.com"}
ALLOWED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")


class Report:
    def __init__(self):
        self.items = []

    def add(self, where: str, why: str, text: str = "") -> None:
        shown = text if len(text) <= 80 else text[:77] + "..."
        self.items.append(f"{where}: {why}" + (f"  [{shown}]" if shown else ""))


def git(*args) -> str:
    r = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def git_bytes(*args) -> bytes:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, check=True).stdout


def glob_re(pattern: str):
    return re.compile("^" + re.escape(pattern).replace(r"\*", "[^/]*") + "$")


ALLOWED_RE = [glob_re(p) for p in ALLOWED]


def load_denylist(path) -> list:
    if not path:
        return []
    p = Path(path).expanduser()
    if not p.is_file():
        raise SystemExit(f"Deny-list not found: {p}")
    if C.within(p, REPO):
        raise SystemExit("The deny-list must be kept outside the repository.")
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(re.compile(line[3:], re.I) if line.startswith("re:") else re.compile(re.escape(line), re.I))
    return out


def check_text(where: str, text: str, deny: list, rep: Report) -> None:
    for n, line in enumerate(text.splitlines(), 1):
        loc = f"{where}:{n}"
        if C.mask_secrets(line) != line and _secret_like(line):
            rep.add(loc, "looks like a key or token", line.strip())
        for why, rx in PATTERNS:
            for m in rx.finditer(line):
                hit = m.group(0)
                if hit in ALLOWED_MATCHES or (why == "email address" and hit.lower().endswith(ALLOWED_EMAIL_DOMAINS)):
                    continue
                if why == "IPv4 address" and not all(0 <= int(x) <= 255 for x in hit.split(".")):
                    continue
                rep.add(loc, why, hit)
        for i, rx in enumerate(deny, 1):
            if rx.search(line):
                rep.add(loc, f"matches private deny-list entry #{i}")


def _secret_like(line: str) -> bool:
    """Only the specific key formats (not the looser 'password = ...' rule, which matches docs)."""
    return any(p.search(line) for p in C._SECRET_PATTERNS) or bool(C._BEARER.search(line))


def check_file(path: str, data: bytes, deny: list, rep: Report, label: str = "") -> None:
    where = label or path
    if not any(rx.match(path) for rx in ALLOWED_RE):
        rep.add(where, "file is not on the list of files this repository may contain")
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXT:
        if len(data) > MAX_IMAGE:
            rep.add(where, f"image is larger than {MAX_IMAGE // 1024} KB")
        if not data.startswith(bytes([0x89, 0x50, 0x4E, 0x47])):
            rep.add(where, "file does not look like a PNG image")
        return
    if b"\x00" in data:
        rep.add(where, "binary file")
        return
    if len(data) > MAX_TEXT:
        rep.add(where, f"text file is larger than {MAX_TEXT // 1024} KB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        rep.add(where, "not valid UTF-8")
        return
    check_text(where, text, deny, rep)


def check_worktree(deny: list, rep: Report) -> int:
    files = [f for f in git("ls-files", "-z", "--cached").split("\0") if f]
    for f in files:
        p = REPO / f
        if p.is_file():
            check_file(f, p.read_bytes(), deny, rep)
    return len(files)


def check_history(deny: list, rep: Report, allow_emails=()) -> tuple:
    allowed = {e.strip().lower() for e in allow_emails if e.strip()}
    commits = [c for c in git("rev-list", "--all").split() if c]
    seen_blobs, n_files = set(), 0
    for c in commits:
        meta = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", c).split("\0")
        an, ae, cn, ce, body = (meta + [""] * 5)[:5]
        for who, email in ((an, ae), (cn, ce)):
            if not (email.endswith("@users.noreply.github.com") or email == "noreply@github.com"
                    or email.lower() in allowed):
                rep.add(f"commit {c[:10]}", "author/committer email is not a GitHub no-reply or allowed address", email)
        check_text(f"commit {c[:10]} message", body, deny, rep)
        for line in git("ls-tree", "-r", "-z", c).split("\0"):
            if not line:
                continue
            info, path = line.split("\t", 1)
            mode, kind, sha = info.split()
            if kind != "blob":
                rep.add(f"{path} (commit {c[:10]})", f"unexpected object type {kind}")
                continue
            if mode == "120000":
                rep.add(f"{path} (commit {c[:10]})", "symbolic link")
            if (sha, path) in seen_blobs:
                continue
            seen_blobs.add((sha, path))
            n_files += 1
            check_file(path, git_bytes("cat-file", "-p", sha), deny, rep, label=f"{path} (commit {c[:10]})")
    return len(commits), n_files


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check the repository for personal data before publishing.")
    ap.add_argument("--history", action="store_true", help="check every commit, not just the current files")
    ap.add_argument("--denylist", help="file with your own private words (keep it outside the repository)")
    ap.add_argument("--allow-email", action="append", default=[], metavar="ADDRESS",
                    help="with --history, also accept this author/committer email (repeatable, "
                         "case-insensitive); GitHub no-reply addresses always pass")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    deny = load_denylist(a.denylist)
    rep = Report()
    n = check_worktree(deny, rep)
    summary = f"checked {n} tracked files"
    if a.history:
        commits, blobs = check_history(deny, rep, a.allow_email)
        summary += f", {commits} commits ({blobs} file versions)"
    summary += f", deny-list entries: {len(deny)}"
    if rep.items:
        print(f"PRIVACY CHECK FAILED ({len(rep.items)} findings; {summary}):")
        for item in dict.fromkeys(rep.items):
            print("  " + item)
        return 1
    print(f"Privacy check passed: {summary}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
