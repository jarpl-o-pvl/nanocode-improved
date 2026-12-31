"""Browser helpers for NanoCode: fetch and extract text from web pages.

Uses stdlib urllib; if playwright is installed, can render JS pages.
"""

from __future__ import annotations

import html
import importlib
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if self._skip == 0:
            self.parts.append(data)

    def text(self) -> str:
        raw = " ".join(self.parts)
        raw = re.sub(r"\s+", " ", raw).strip()
        return html.unescape(raw)


def fetch(url: str, timeout: int = 20, max_chars: int = 20000) -> dict:
    """Fetch a URL and return {url, status, title, text, error}."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "NanoCode/1.0.1 Beta"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            status = resp.status
        if "text/html" in ctype or url.endswith(".html"):
            text = data.decode("utf-8", errors="replace")
            ex = _TextExtractor()
            ex.feed(text)
            body = ex.text()
            m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            title = html.unescape(m.group(1).strip()) if m else ""
        else:
            body = data.decode("utf-8", errors="replace")
            title = ""
        if len(body) > max_chars:
            body = body[:max_chars] + "\n… (обрезано)"
        return {"url": url, "status": status, "title": title, "text": body, "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "status": None, "title": "", "text": "", "error": str(exc)}


# Private package folder for Playwright. It works when system Python is
# read-only or externally managed (PEP 668), and on Termux.
PYLIB = Path.home() / ".nanocode" / "pylib"


def _add_pylib() -> None:
    path = str(PYLIB)
    if PYLIB.is_dir() and path not in sys.path:
        sys.path.insert(0, path)


def playwright_installed() -> bool:
    """True when the playwright Python package can be imported."""
    _add_pylib()
    try:
        import playwright.sync_api  # type: ignore  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _run(cmd: list[str], timeout: int) -> tuple[bool, str]:
    env = os.environ.copy()
    if PYLIB.is_dir():
        old = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(PYLIB) + (os.pathsep + old if old else "")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, out[-2000:]


def ensure_playwright(emit=None, timeout: int = 600) -> tuple[bool, str]:
    """Make the playwright package importable; install it with pip if missing."""
    if playwright_installed():
        return True, ""
    say = emit or (lambda event: None)
    say(("status", "Playwright не установлен — устанавливаю автоматически…"))
    py = sys.executable or "python3"
    target = str(PYLIB)
    candidates = [
        [py, "-m", "pip", "install", "--target", target, "playwright"],
        [py, "-m", "pip", "install", "--break-system-packages", "--target", target, "playwright"],
        [py, "-m", "pip", "install", "--user", "playwright"],
    ]
    detail = ""
    for cmd in candidates:
        ok, out = _run(cmd, timeout)
        detail = out or detail
        if ok:
            _add_pylib()
            importlib.invalidate_caches()
            if playwright_installed():
                say(("status", "Playwright установлен."))
                return True, out
    # pip may be missing (for example on Termux): bootstrap it and retry once.
    ok_pip, _ = _run([py, "-m", "pip", "--version"], 30)
    if not ok_pip:
        _run([py, "-m", "ensurepip", "--upgrade"], 120)
        ok, out = _run(candidates[0], timeout)
        detail = out or detail
        if ok:
            _add_pylib()
            importlib.invalidate_caches()
            if playwright_installed():
                say(("status", "Playwright установлен."))
                return True, out
    return False, detail or "pip install playwright не сработал"


def ensure_chromium(emit=None, timeout: int = 900) -> tuple[bool, str]:
    """Download the Chromium build that Playwright uses."""
    say = emit or (lambda event: None)
    say(("status", "Скачиваю Chromium для Playwright (первый запуск, это может занять время)…"))
    py = sys.executable or "python3"
    ok, out = _run([py, "-m", "playwright", "install", "chromium"], timeout)
    if not ok:
        exe = shutil.which("playwright")
        if exe:
            ok2, out2 = _run([exe, "install", "chromium"], timeout)
            if ok2:
                ok, out = ok2, out2
            else:
                out = out2 or out
    if ok:
        say(("status", "Chromium для Playwright скачан."))
    return ok, out


def render_js(url: str, timeout: int = 30) -> dict:
    """Render a JS page with playwright; installs playwright and Chromium if missing."""
    if not playwright_installed():
        ensure_playwright()
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return fetch(url, timeout=timeout)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception:
                ensure_chromium()
                browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, timeout=timeout * 1000)
            html_text = page.content()
            title = page.title()
            browser.close()
        ex = _TextExtractor()
        ex.feed(html_text)
        body = ex.text()
        return {"url": url, "status": 200, "title": title, "text": body[:20000], "error": None}
    except Exception:  # noqa: BLE001
        return fetch(url, timeout=timeout)
