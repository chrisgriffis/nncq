"""The dashboard's README link: tools/readme_pdf.py renders the install's README.md (GitHub dark, images and Mermaid
drawn) to a self-contained HTML page with this machine's Edge, Chrome or Chromium, on demand. The page is kept in
cache/readme until README.md changes, so it is always the live README and never needs maintaining. (An HTML page, not
the tool's PDF: PDF viewers show seams between their tiles on dark pages at fractional display scaling.)"""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

from nncq import config

SRC = config.ROOT / "README.md"
TOOL = config.ROOT / "tools" / "readme_pdf.py"
OUT = config.ROOT / "cache" / "readme"
_lock = threading.Lock()


def browser() -> str | None:
    """A Chromium-based browser that renders headless."""
    for n in ("msedge", "chrome", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        if p := shutil.which(n):
            return p
    cands = [Path(b) / s for e in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if (b := os.environ.get(e))
             for s in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe",
                       "Chromium/Application/chrome.exe")]
    cands += [Path(f"/Applications/{a}.app/Contents/MacOS/{a}") for a in ("Microsoft Edge", "Google Chrome", "Chromium")]
    return next((str(p) for p in cands if p.is_file()), None)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def page() -> dict:
    """{"html", "name"} or {"error"}."""
    try:
        key = hashlib.sha256(SRC.read_bytes() + TOOL.read_bytes()).hexdigest()
    except OSError:
        return {"error": f"README.md or tools/readme_pdf.py is missing from {config.ROOT}"}
    out, keyf = OUT / "README.html", OUT / "README.key"
    with _lock:
        if not (out.is_file() and keyf.is_file() and keyf.read_text(encoding="utf-8") == key):
            exe = browser()
            if exe is None:
                return {"error": "the README is rendered by Edge, Chrome or Chromium, and none is installed here. "
                                 f"README.md is in {config.ROOT}"}
            OUT.mkdir(parents=True, exist_ok=True)
            tmp = OUT / "README.tmp.html"
            tmp.unlink(missing_ok=True)
            kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            try:
                r = subprocess.run([sys.executable, str(TOOL), "--out", str(tmp), "--browser", exe,
                                    "--port", str(_free_port())], cwd=config.ROOT, capture_output=True, text=True,
                                   timeout=120, stdin=subprocess.DEVNULL, **kw)
            except (OSError, subprocess.TimeoutExpired) as e:
                return {"error": f"could not render the README: {type(e).__name__}"}
            if not tmp.is_file() or tmp.stat().st_size == 0:
                return {"error": "could not render the README: " + ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1]}
            tmp.replace(out)
            keyf.write_text(key, encoding="utf-8")
        return {"html": out.read_text(encoding="utf-8"), "name": "nncq-README.html"}