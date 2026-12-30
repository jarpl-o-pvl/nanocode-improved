"""Hooks: run shell commands on NanoCode events.

Configuration is stored in ~/.config/nanocode/hooks.json as:
{
  "PostToolUse": [{"command": "ruff format {file}"}],
  "PostEdit": [{"command": "ruff check {file}"}],
  "SessionStart": [{"command": "echo started"}],
  "PreToolUse": [{"command": "echo tool {tool} >> .nanocode/hooks.log"}]
}
Commands run with the workspace as cwd. Placeholders {tool}, {file}, {path},
{args}, {command}, {ok}, {root} are replaced with real values.
Failures are reported, not fatal.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .config import config_dir


HOOKS_PATH = config_dir() / "hooks.json"
EVENTS = ("SessionStart", "SessionEnd", "PreToolUse", "PostToolUse", "PostEdit", "Stop")


def load_hooks() -> dict:
    try:
        data = json.loads(HOOKS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_hooks(data: dict) -> None:
    HOOKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    HOOKS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def add_hook(event: str, command: str) -> None:
    data = load_hooks()
    entries = data.setdefault(event, [])
    if not isinstance(entries, list):
        entries = []
        data[event] = entries
    entries.append({"command": command})
    save_hooks(data)


def remove_hook(event: str, index: int | None = None) -> int:
    """Remove one hook (0-based index) or all hooks of an event. Returns count removed."""
    data = load_hooks()
    entries = data.get(event)
    if not isinstance(entries, list) or not entries:
        return 0
    if index is None:
        removed = len(entries)
        data[event] = []
    elif 0 <= index < len(entries):
        entries.pop(index)
        removed = 1
    else:
        return 0
    save_hooks(data)
    return removed


def delete_hook(event: str) -> bool:
    """Delete the hook list of a whole event."""
    data = load_hooks()
    if event in data:
        data.pop(event, None)
        save_hooks(data)
        return True
    return False


def _fill(template: str, variables: dict[str, str]) -> str:
    text = template
    for key, value in variables.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def run_hooks(
    event: str,
    *,
    cwd=None,
    env=None,
    timeout: int = 30,
    variables: dict | None = None,
) -> list[dict]:
    """Run all hooks for an event. Return list of {command, ok, output}."""
    hooks = load_hooks()
    entries = hooks.get(event) or []
    results: list[dict] = []
    values = {k: str(v) for k, v in (variables or {}).items() if v is not None}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        cmd = entry.get("command")
        if not cmd:
            continue
        cmd = _fill(str(cmd), values)
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=cwd, env=env, capture_output=True, text=True,
                timeout=timeout,
            )
            ok = proc.returncode == 0
            output = (proc.stdout or "") + (proc.stderr or "")
        except Exception as exc:  # noqa: BLE001
            ok = False
            output = str(exc)
        results.append({"command": cmd, "ok": ok, "output": output.strip()})
    return results
