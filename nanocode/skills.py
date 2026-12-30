"""Skills for NanoCode: reusable instruction packs loaded from disk.

A skill is a Markdown file with a short description in its first line (or
YAML front matter). Skills are stored in:
  - ~/.config/nanocode/skills/*.md   (global)
  - <workspace>/.nanocode/skills/*.md (project)
NanoCode lists them in the system prompt, the AI loads a skill by name with
the use_skill tool, and the CLI/TUI can create, install, update and delete them.
"""

from __future__ import annotations

import re
import urllib.request
from pathlib import Path

from .config import config_dir

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,60}$")


def _skill_dirs(workspace_root=None):
    dirs = [config_dir() / "skills"]
    if workspace_root is not None:
        dirs.append(Path(workspace_root) / ".nanocode" / "skills")
    return dirs


def _describe(text: str) -> str:
    lines = text.splitlines()
    for line in lines:
        s = line.strip()
        if s.startswith("description:"):
            return s.split(":", 1)[1].strip().strip("\"'")[:160]
    for line in lines:
        s = line.strip()
        if s and not s.startswith(("#", "---", "description:")):
            return s[:120]
    return ""


def list_skills(workspace_root=None) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for d in _skill_dirs(workspace_root):
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            name = p.stem
            if name in seen:
                continue
            seen.add(name)
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                continue
            out.append({
                "name": name,
                "path": str(p),
                "description": _describe(text),
                "content": text,
                "scope": "project" if ".nanocode" in p.parts else "global",
            })
    return out


def get_skill(name: str, workspace_root=None) -> str | None:
    for s in list_skills(workspace_root):
        if s["name"] == name:
            return s["content"]
    return None


def skills_text(workspace_root=None) -> str:
    skills = list_skills(workspace_root)
    if not skills:
        return ""
    lines = ["# Доступные навыки (Skills) — загрузи нужный инструментом use_skill(name)"]
    for s in skills:
        lines.append(f"- {s['name']}: {s['description']}")
    return "\n".join(lines)


def save_skill(name: str, content: str, *, description: str = "", workspace_root=None, scope: str = "global") -> Path:
    name = (name or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise ValueError("Имя навыка: буквы, цифры, точка, дефис, подчёркивание (до 60 символов).")
    directory = config_dir() / "skills"
    if scope == "project" and workspace_root is not None:
        directory = Path(workspace_root) / ".nanocode" / "skills"
    directory.mkdir(parents=True, exist_ok=True)
    body = content.strip()
    if description and "description:" not in body:
        body = f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"
    if not body.startswith("#"):
        body = f"# {name}\n\n{body}"
    target = directory / f"{name}.md"
    target.write_text(body.rstrip() + "\n", encoding="utf-8")
    return target


def delete_skill(name: str, workspace_root=None) -> int:
    removed = 0
    name = Path(name).stem
    for d in _skill_dirs(workspace_root):
        target = d / f"{name}.md"
        if target.is_file():
            target.unlink()
            removed += 1
    return removed


def _raw_github_url(url: str) -> str:
    """Convert a GitHub page URL to a raw file URL when possible."""
    url = url.strip()
    match = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/(?:blob|raw)/(.+)$", url)
    if match:
        return f"https://raw.githubusercontent.com/{match.group(1)}/{match.group(2)}/{match.group(3)}"
    match = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/?$", url)
    if match:
        # Repository: fetch the default branch README as a skill draft.
        return f"https://raw.githubusercontent.com/{match.group(1)}/{match.group(2)}/HEAD/SKILL.md"
    return url


def install_skill_from_url(url: str, *, name: str = "", workspace_root=None, scope: str = "global", timeout: int = 20) -> Path:
    """Download a skill .md from GitHub (or any http URL) and save it."""
    raw_url = _raw_github_url(url)
    req = urllib.request.Request(raw_url, headers={"User-Agent": "NanoCode/1.0.1 Beta"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read(200_000).decode("utf-8", "replace")
    if not name:
        base = raw_url.split("?", 1)[0].rstrip("/").split("/")[-1]
        base = re.sub(r"\.(md|markdown|txt)$", "", base, flags=re.I) or "skill"
        name = re.sub(r"[^A-Za-z0-9_.-]+", "-", base).strip("-") or "skill"
    return save_skill(name, text, workspace_root=workspace_root, scope=scope)
