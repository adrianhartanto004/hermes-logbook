"""Read text from screenshots with the operating system's own OCR engine (offline).

- Windows: Windows.Media.Ocr through ocr_windows.ps1 (built into Windows 10/11)
- macOS:   Apple Vision through ocr_macos.js (built into macOS)
- Linux:   Tesseract, only if it is already installed (optional)

No network, no AI model, no GPU. Any failure just means "no text" for that
screenshot; the archive still shows the picture. Secret-looking text is replaced with [REDACTED].
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import logbook_common as C

HERE = Path(__file__).resolve().parent


def _powershell() -> str:
    """Windows PowerShell by its full path, or '' when it is not there. Never looked up by its bare name."""
    ps = C.windows_tool("WindowsPowerShell", "v1.0", "powershell.exe")
    return ps if os.path.isfile(ps) else ""


def _windows(paths: list) -> dict:
    ps = _powershell()
    if not ps:
        return {}
    with tempfile.TemporaryDirectory(prefix="logbook-ocr-") as td:
        lst, out = Path(td) / "list.txt", Path(td) / "out.json"
        lst.write_text("\n".join(paths), encoding="utf-8")
        # ExecutionPolicy Bypass applies to this one PowerShell process only; it is needed
        # because Windows blocks local .ps1 files by default. The script only reads the listed images.
        C.run_hidden([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                      "-File", str(HERE / "ocr_windows.ps1"), "-ListFile", str(lst), "-OutFile", str(out)],
                     timeout=900)
        return json.loads(out.read_text(encoding="utf-8-sig")) if out.is_file() else {}


def _macos(paths: list) -> dict:
    r = C.run_hidden(["/usr/bin/osascript", "-l", "JavaScript", str(HERE / "ocr_macos.js"), *paths], timeout=900)
    return json.loads(r.stdout.strip() or "{}") if r.returncode == 0 else {}


def _tesseract(paths: list, languages: str) -> dict:
    exe = shutil.which("tesseract")
    if not exe:
        return {}
    out = {}
    for p in paths:
        r = C.run_hidden([exe, p, "stdout", "-l", languages or "eng"], timeout=300)
        out[p] = r.stdout if r.returncode == 0 else None
    return out


def available() -> str:
    """Name of the OCR engine this device would use, or '' when none is available."""
    if C.IS_WINDOWS:
        return "Windows OCR" if _powershell() else ""
    if C.IS_MAC:
        return "Apple Vision" if Path("/usr/bin/osascript").exists() else ""
    return "Tesseract" if shutil.which("tesseract") else ""


def ocr_images(paths: list, languages: str = "eng") -> dict:
    """{path: text} for the images that could be read. Missing or failed images are left out."""
    paths = [str(p) for p in paths if Path(p).is_file()]
    if not paths:
        return {}
    try:
        if C.IS_WINDOWS:
            raw = _windows(paths)
        elif C.IS_MAC:
            raw = _macos(paths)
        else:
            raw = _tesseract(paths, languages)
    except Exception:  # noqa: BLE001 - OCR is best effort
        return {}
    return {p: C.mask_secrets(t.strip()) for p, t in raw.items() if isinstance(t, str)}
