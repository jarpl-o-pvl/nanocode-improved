"""Download a file by URL into the workspace folder (standard library only)."""

from __future__ import annotations

import mimetypes
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .files import Workspace, WorkspaceError

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) NanoCode/0.3.7"
CHUNK = 64 * 1024
MAX_BYTES = 512 * 1024 * 1024

Progress = Callable[[int, int | None], None]


class DownloadError(Exception):
    """Raised when a file cannot be downloaded."""


def human_size(n: float) -> str:
    value = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


def clean_filename(name: str, fallback: str = "download.bin") -> str:
    name = urllib.parse.unquote(name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r'[<>:"|?*]', "_", name).strip(" .")
    if not name or name in (".", ".."):
        return fallback
    return name[:120]


def name_from_url(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    base = Path(path).name if path else ""
    return clean_filename(base) if base else "download.bin"


def name_from_headers(disposition: str | None, url: str) -> str:
    if disposition:
        match = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", disposition)
        if match:
            return clean_filename(match.group(1))
        match = re.search(r'filename\s*=\s*"([^"]*)"', disposition)
        if match:
            return clean_filename(match.group(1))
        match = re.search(r"filename\s*=\s*([^;]+)", disposition)
        if match:
            return clean_filename(match.group(1).strip())
    return name_from_url(url)


def _target_path(workspace: Workspace, dest: str | None, name: str) -> Path:
    rel = (dest or "").strip()
    if not rel:
        rel = name
    elif rel.endswith(("/", "\\")) or (workspace.root / rel).is_dir():
        rel = rel.rstrip("/\\") + "/" + name
    try:
        target = workspace.resolve(rel)
    except WorkspaceError as exc:
        raise DownloadError(str(exc)) from None
    if target.is_dir():
        target = target / name
    if target.exists():
        stem, suffix = target.stem, target.suffix
        for i in range(1, 1000):
            candidate = target.with_name(f"{stem}-{i}{suffix}")
            if not candidate.exists():
                return candidate
    return target


def download_file(
    url: str,
    workspace: Workspace,
    dest: str | None = None,
    *,
    timeout: float = 60,
    progress: Progress | None = None,
    max_bytes: int = MAX_BYTES,
) -> tuple[Path, int]:
    """Download url into the workspace. Returns (path, size in bytes).

    dest is a file or folder inside the workspace; by default the file name
    comes from the server (Content-Disposition) or from the URL.
    An existing file is never overwritten: the new name gets "-1", "-2", ...
    """
    url = (url or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise DownloadError("Нужна ссылка http:// или https://")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    part: Path | None = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            name = name_from_headers(response.headers.get("Content-Disposition"), url)
            ctype = (response.headers.get("Content-Type") or "").split(";")[0].strip()
            if name == "download.bin" and ctype:
                ext = mimetypes.guess_extension(ctype)
                if ext:
                    name = "download" + ext
            total_raw = (response.headers.get("Content-Length") or "").strip()
            total = int(total_raw) if total_raw.isdigit() else None
            if total is not None and total > max_bytes:
                raise DownloadError(
                    f"Файл слишком большой: {human_size(total)} (лимит {human_size(max_bytes)})"
                )
            target = _target_path(workspace, dest, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(target.name + ".part")
            done = 0
            with part.open("wb") as fh:
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > max_bytes:
                        raise DownloadError(f"Файл больше лимита {human_size(max_bytes)}")
                    fh.write(chunk)
                    if progress is not None:
                        progress(done, total)
            os.replace(part, target)
            part = None
            return target, done
    except DownloadError:
        raise
    except urllib.error.HTTPError as exc:
        raise DownloadError(f"Сервер вернул ошибку {exc.code}: {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise DownloadError(f"Нет соединения: {exc.reason}") from None
    except (TimeoutError, OSError) as exc:
        raise DownloadError(f"Ошибка загрузки: {exc}") from None
    except ValueError as exc:
        raise DownloadError(f"Некорректная ссылка: {exc}") from None
    finally:
        if part is not None:
            try:
                part.unlink()
            except OSError:
                pass
