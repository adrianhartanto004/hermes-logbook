"""Check that no part of a secret survives Hermes's redaction followed by the logbook's own check.

Builds made-up secrets in many formats, passes each through Hermes's real redaction (the same
pass `hermes sessions export --redact` uses), then through the logbook's mask_secrets, and
reports any 4-character piece of the secret that is still visible. Prints no secret values.

    python tools/redaction_check.py                       # finds Hermes in its usual folder
    python tools/redaction_check.py --hermes-src PATH     # the folder that contains agent/redact.py

Run it after every Hermes update. Exit code 0: nothing visible; 1: something visible;
2: Hermes's code could not be loaded.
"""
from __future__ import annotations

import argparse
import os
import random
import string
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
A = string.ascii_letters + string.digits
UP = string.ascii_uppercase + string.digits
HEX = "0123456789abcdef"


def hermes_candidates() -> list:
    out = []
    for env in ("HERMES_HOME", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            out.append(Path(base) / ("hermes-agent" if env == "HERMES_HOME" else "hermes/hermes-agent"))
    out.append(Path.home() / ".hermes" / "hermes-agent")
    return out


def build_cases(r) -> list:
    """(name, text, random part of the secret). Prefixes are split so the repo holds no key-like text."""
    cases = []
    sentence = "My key is {s} and it works."
    for name, prefix, body in [
        ("openai", "sk-" + "proj-", r(48)), ("anthropic", "sk-" + "ant-api03-", r(80)),
        ("openrouter", "sk-" + "or-v1-", r(64, HEX)), ("github classic", "ghp" + "_", r(36)),
        ("github fine-grained", "github" + "_pat_", r(82, A + "_")), ("gitlab", "glpat" + "-", r(20)),
        ("slack", "xoxb" + "-", r(12, string.digits) + "-" + r(24)), ("google", "AI" + "za", r(35)),
        ("aws", "AK" + "IA", r(16, UP)), ("sendgrid", "SG" + ".", r(22) + "." + r(43)),
        ("huggingface", "hf" + "_", r(34)), ("groq", "gsk" + "_", r(52)), ("perplexity", "pplx" + "-", r(48)),
        ("tavily", "tvly" + "-", r(32)), ("xai", "xai" + "-", r(80)), ("stripe", "sk" + "_live_", r(24)),
        ("npm", "npm" + "_", r(36)), ("pypi", "pypi" + "-", r(60)), ("hindsight", "hsk" + "-", r(32)),
        ("retaindb", "retain" + "db_", r(32)), ("jwt", "ey" + "J", r(30) + ".ey" + "J" + r(40) + "." + r(43)),
        ("zhipu", "", r(32, HEX) + "." + r(16)),
    ]:
        cases.append((name + " in a sentence", sentence.replace("{s}", prefix + body), body))
    for name, template, n, alpha in [
        ("env name with TOKEN", "MY_SERVICE_TOKEN={s}", 24, A),
        ("env password with symbols", "export DB_PASSWORD={s}", 20, A + "!@#%^&*"),
        ("env aws secret", "AWS_SECRET_ACCESS_KEY={s}", 40, A + "/+"),
        ("lowercase name, web link in text", "db_password={s} (docs: https://example.com/setup)", 22, A),
        ("lowercase name", "db_password={s}", 22, A),
        ("json api_key", '{"api_key": "{s}"}', 30, A),
        ("json token", '{"token": "{s}", "user": "x"}', 40, A),
        ("json clientSecret", '{"clientSecret": "{s}"}', 30, A),
        ("json inside json", '{\\"api_key\\": \\"{s}\\"}', 30, A),
        ("yaml password", "password: {s}", 20, A),
        ("yaml nested token", "auth:\n  token: {s}", 36, A),
        ("header bearer", "Authorization: Bearer {s}", 40, A),
        ("header token", "authorization: token {s}", 40, A),
        ("header x-api-key", "X-Api-Key: {s}", 32, A),
        ("url with token", "git clone https://{s}@example.com/a/b.git", 30, A),
        ("python repr", "{'API_KEY': '{s}'}", 30, A),
        ("short token", "TOKEN={s}", 12, A),
    ]:
        body = r(n, alpha)
        cases.append((name, template.replace("{s}", body), body))
    return cases


def main() -> int:
    ap = argparse.ArgumentParser(description="Check that Hermes's redaction plus the logbook's check hide every made-up key.")
    ap.add_argument("--hermes-src", help="Hermes's source folder (the one that contains agent/redact.py)")
    args = ap.parse_args()
    src = Path(args.hermes_src).expanduser() if args.hermes_src else next(
        (p for p in hermes_candidates() if (p / "agent" / "redact.py").is_file()), None)
    if not src or not (src / "agent" / "redact.py").is_file():
        print("Hermes's source folder was not found. Pass it with --hermes-src.", file=sys.stderr)
        return 2
    sys.path.insert(0, str(src))
    sys.path.insert(0, str(REPO / "skills" / "hermes-logbook" / "scripts"))
    try:
        from agent.redact import redact_sensitive_text
    except Exception as e:  # Hermes's internals change between versions
        print(f"Could not load Hermes's redaction from {src}: {e}", file=sys.stderr)
        return 2
    import logbook_common as C

    rnd = random.Random(20261102)
    cases = build_cases(lambda n, alpha=A: "".join(rnd.choice(alpha) for _ in range(n)))
    body = "".join(rnd.choice(A) for _ in range(48))
    key = "sk-" + "or-v1-" + body
    # Lines Hermes prints itself, shortened for display (status, startup, API errors).
    cases += [("status line, 4 + 4", f"OPENROUTER_API_KEY: {key[:4]}...{key[-4:]}", body),
              ("startup line, 8 + 4", f"Using OpenRouter: {key[:8]}...{key[-4:]}", body),
              ("API error, 8 + 4", f"Invalid API key {key[:8]}...{key[-4:]} (401)", body)]

    def visible(text, secret):
        return sum(secret[i:i + 4] in text for i in range(len(secret) - 3))

    failed = 0
    for name, text, secret in cases:
        hermes = redact_sensitive_text(text, force=True)
        left = visible(C.mask_secrets(hermes), secret)
        failed += bool(left)
        print(f"{'VISIBLE' if left else 'hidden '}  {name:34}  after Hermes alone: "
              f"{'part visible' if visible(hermes, secret) else 'hidden'}")
    print(f"\n{len(cases)} formats; {failed} still show part of the secret after the logbook's check.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
