"""Project and user memory for NanoCode (NANOCODE.md / CLAUDE.md).

NanoCode reads instruction files the way Claude Code reads CLAUDE.md: a
global file in the config directory and project files in the workspace root.
The combined text is injected into the system prompt of every answer.
The AI can append decisions with the remember tool; finished tasks are
logged to .nanocode/history.jsonl for later recall.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .config import config_dir


MEMORY_NAMES = ("NANOCODE.md", "CLAUDE.md", ".nanocode/instructions.md")
GLOBAL_MEMORY = config_dir() / "NANOCODE.md"
HEADER = "# NANOCODE.md — память проекта NanoCode\n\nЗдесь NanoCode хранит архитектуру, правила и важные решения.\n\n"


def _read_text(path: Path) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def load_memory(workspace_root) -> str:
    """Return combined memory text for a workspace (may be empty)."""
    parts: list[str] = []
    # Global memory first.
    g = _read_text(GLOBAL_MEMORY)
    if g:
        parts.append(f"# Глобальная память ({GLOBAL_MEMORY})\n{g}")
    root = Path(workspace_root)
    for name in MEMORY_NAMES:
        p = root / name
        text = _read_text(p)
        if text:
            parts.append(f"# Память проекта ({p})\n{text}")
    # Also any markdown in .nanocode/memory/
    mem_dir = root / ".nanocode" / "memory"
    if mem_dir.is_dir():
        for p in sorted(mem_dir.glob("*.md")):
            text = _read_text(p)
            if text:
                parts.append(f"# {p.name}\n{text}")
    return "\n\n".join(parts)


def memory_paths(workspace_root) -> list[Path]:
    root = Path(workspace_root)
    out = [GLOBAL_MEMORY]
    for name in MEMORY_NAMES:
        out.append(root / name)
    return out


def save_project_memory(workspace_root, text: str) -> Path:
    root = Path(workspace_root)
    target = root / "NANOCODE.md"
    target.write_text(text.strip() + "\n", encoding="utf-8")
    return target


def append_memory(workspace_root, text: str) -> Path:
    """Append one fact or rule to the project NANOCODE.md (creates the file)."""
    body = (text or "").strip()
    if not body:
        raise ValueError("Пустой текст для памяти проекта.")
    root = Path(workspace_root)
    target = root / "NANOCODE.md"
    current = ""
    if target.is_file():
        current = target.read_text(encoding="utf-8")
    else:
        current = HEADER
    if not current.endswith("\n"):
        current += "\n"
    line = body if body.startswith(("#", "-", "*")) else f"- {body}"
    target.write_text(current + line.rstrip() + "\n", encoding="utf-8")
    return target


def history_path(workspace_root) -> Path:
    return Path(workspace_root) / ".nanocode" / "history.jsonl"


def append_history(workspace_root, record: dict) -> Path:
    """Append one finished task to .nanocode/history.jsonl."""
    target = history_path(workspace_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    entry = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **record}
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return target


def read_history(workspace_root, limit: int = 50) -> list[dict]:
    target = history_path(workspace_root)
    if not target.is_file():
        return []
    rows: list[dict] = []
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        return []
    return rows[-limit:]


def search_memory(workspace_root, query: str, *, max_results: int = 20) -> list[str]:
    """Search memory files and task history for a query (case-insensitive)."""
    needle = (query or "").strip().lower()
    if not needle:
        return []
    root = Path(workspace_root)
    hits: list[str] = []
    files = memory_paths(workspace_root)
    mem_dir = root / ".nanocode" / "memory"
    if mem_dir.is_dir():
        files.extend(sorted(mem_dir.glob("*.md")))
    for path in files:
        text = _read_text(path)
        if not text:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if needle in line.lower():
                hits.append(f"{path.name}:{lineno}: {line.strip()[:200]}")
                if len(hits) >= max_results:
                    return hits
    for entry in read_history(workspace_root, limit=500):
        blob = json.dumps(entry, ensure_ascii=False)
        if needle in blob.lower():
            hits.append(f"history {entry.get('time', '')}: {str(entry.get('task', ''))[:160]}")
            if len(hits) >= max_results:
                break
    return hits
