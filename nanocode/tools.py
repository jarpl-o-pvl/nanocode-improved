"""Real tools for the NanoCode autonomous agent.

Every tool works on real files, real processes and real network calls.
No canned answers and no fake logs: results are what the system returned.

Tool functions take ``(ctx, args)`` and return either a string (success) or
a tuple ``(output, ok, reason)``. Errors are raised as ``ToolError``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import codeintel
from . import mcp as mcp_mod
from . import skills as skills_mod
from .browser import ensure_chromium, ensure_playwright, fetch as browser_fetch
from .config import Config
from .files import Workspace, WorkspaceError
from .github import GitHubClient, GitHubError, collect_workspace_files
from .hooks import run_hooks
from .memory import append_memory, append_history, read_history, search_memory
from .subagents import ROLES as _SUBAGENT_ROLES, role_title
from .websearch import SearchError, search_web_checked


class ToolError(Exception):
    """A tool could not do its job. The message goes back to the AI."""


DANGEROUS_COMMANDS: tuple[str, ...] = (
    "rm -rf /", "rm -rf /*", "rm -rf ~", "rm -fr /", "mkfs", "dd if=", "dd of=/dev",
    "shutdown", "reboot", "poweroff", "halt", ":(){", "> /dev/sd", "chmod -R 777 /",
    "mv / ", "chown -R", "fdisk", "parted", "wipefs", "> /dev/null 2>&1 &",
)
_MKDIR_RE = re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+(/|~|\$HOME)(\s|$|\*)")


def dangerous_reason(cmd: str) -> str:
    """Return a human reason when a shell command needs user approval."""
    lowered = (cmd or "").strip().lower()
    for bad in DANGEROUS_COMMANDS:
        if bad in lowered:
            return f"опасная команда ({bad})"
    if _MKDIR_RE.search(lowered):
        return "удаление корневой или домашней папки"
    first = lowered.split()[0] if lowered.split() else ""
    if first in ("sudo", "doas", "su", "pkexec") or " sudo " in f" {lowered} ":
        return "команда с правами администратора"
    if re.search(r"\b(curl|wget)\b[^|]*\|\s*(sh|bash)\b", lowered):
        return "скачивание и запуск скрипта из интернета"
    return ""


@dataclass
class ToolSpec:
    name: str
    label: str
    description: str
    func: Callable
    icon: str = "◆"
    kind: str = "tool"
    args_example: str = ""
    category: str = ""
    required: tuple[str, ...] = ()


# Required arguments for the built-in tools. The agent checks them before a
# tool runs, so the model gets a clear error instead of a crash.
REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "read_file": ("path",), "read_many": ("paths",), "glob": ("pattern",),
    "grep": ("pattern",), "file_info": ("path",), "references": ("name",),
    "unused_imports": ("path",), "format_file": ("path",), "image_info": ("path",),
    "read_pdf": ("path",),
    "write_file": ("path", "content"), "write_file_base64": ("path", "data"),
    "edit_file": ("path", "old", "new"), "insert_lines": ("path", "content"),
    "delete_lines": ("path", "start", "end"), "delete_file": ("path",),
    "mkdir": ("path",), "rename_path": ("src", "dst"), "copy_path": ("src", "dst"),
    "run_command": ("command",), "start_process": ("command",), "stop_process": ("id",),
    "git_commit": ("message",), "git_branch": ("name",), "git_checkout": ("name",),
    "git_merge": ("name",), "git_revert": ("commit",), "git_compare": ("base",),
    "github_create_repo": ("name",), "github_push": ("message",),
    "github_create_pr": ("title", "head"), "github_get": ("path",),
    "web_search": ("query",), "web_fetch": ("url",), "browser_open": ("url",),
    "browser_check": ("url",),
    "browser_click": ("selector",), "browser_fill": ("selector",),
    "remember": ("text",), "recall": ("query",), "use_skill": ("name",),
    "save_skill": ("name", "content"), "rollback": ("id",),
    "mcp_call": ("server", "tool"), "update_plan": ("steps",),
    "subagent": ("task",),
}

# Argument names models often invent -> canonical tool argument names.
_ARG_ALIASES: dict[str, str] = {
    "file_path": "path", "filepath": "path", "filename": "path", "file": "path",
    "filePath": "path", "target": "path", "target_path": "path",
    "cmd": "command", "old_string": "old", "old_text": "old", "search": "old",
    "new_string": "new", "new_text": "new", "replacement": "new",
    "from": "src", "source": "src", "to": "dst", "destination": "dst",
    "after": "after_line", "line": "after_line",
    "start_line": "start", "end_line": "end", "query": "query",
}
_INT_ARGS = ("offset", "limit", "start", "end", "after_line", "timeout", "max_results", "depth", "max_chars", "start_line", "end_line")
_EMPTY_OK = ("content", "new", "data", "message", "context", "files", "command", "label")


def normalize_tool_args(name: str, raw: Any) -> dict:
    """Turn whatever the model sent into a plain dict with canonical keys."""
    args: dict = {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raw = {}
        else:
            try:
                raw = json.loads(text)
            except ValueError:
                raw = {}
    if isinstance(raw, dict):
        args = {str(k): v for k, v in raw.items()}
    if name in ("write_file", "insert_lines", "append_file", "write_file_base64") and "path" not in args and "file_path" not in args:
        for alt in ("filepath", "filename", "file_name", "file"):
            if alt in args:
                args["path"] = args.pop(alt)
                break
    if name in ("write_file", "insert_lines", "append_file", "save_skill", "write_file_base64") and "content" not in args:
        for alt in ("contents", "text", "file_content", "fileContent", "content_text", "body", "code", "value", "data"):
            if alt in args:
                args["content"] = args.pop(alt)
                break
    if name == "write_file_base64" and "data" not in args and "content" in args:
        args["data"] = args.pop("content")
    if name in ("edit_file",) and "old" not in args and "search" in args:
        args["old"] = args.pop("search")
    for alias, canon in _ARG_ALIASES.items():
        if alias in args and canon not in args:
            args[canon] = args.pop(alias)
        elif alias in args and alias != canon:
            # Keep explicit canonical value; drop the duplicate alias.
            args.pop(alias)
    if name in ("grep", "glob") and "pattern" not in args and "regex" in args:
        args["pattern"] = args.pop("regex")
    if name in ("rename_path", "copy_path") and "path" in args and "src" not in args:
        args["src"] = args.pop("path")
    for key in ("paths", "steps", "tasks", "files"):
        value = args.get(key)
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                args[key] = parsed
    if name == "stop_process" and "id" not in args and "pid" in args:
        args["id"] = args.pop("pid")
    if name == "web_search" and "query" not in args and "pattern" in args:
        args["query"] = args.pop("pattern")
    return args


def validate_tool_args(spec: ToolSpec, args: dict) -> list[str]:
    """Return human-readable problems with the arguments (empty = valid)."""
    problems: list[str] = []
    if not isinstance(args, dict):
        return ["args должен быть JSON-объектом"]
    required = spec.required or REQUIRED_ARGS.get(spec.name, ())
    for key in required:
        if key not in args or args.get(key) is None:
            problems.append(f"Не хватает обязательного аргумента «{key}»")
            continue
        value = args.get(key)
        if isinstance(value, str) and not value.strip() and key not in _EMPTY_OK:
            problems.append(f"Аргумент «{key}» пустой")
    for key, value in args.items():
        if key not in _INT_ARGS or value in (None, ""):
            continue
        if isinstance(value, bool):
            problems.append(f"Аргумент «{key}» должен быть числом")
            continue
        try:
            int(value)
        except (TypeError, ValueError):
            problems.append(f"Аргумент «{key}» должен быть числом, получено: {str(value)[:30]}")
    if spec.name == "read_many":
        paths = args.get("paths")
        if not isinstance(paths, (list, tuple)) and not isinstance(paths, str):
            problems.append("Аргумент «paths» должен быть списком путей")
        elif isinstance(paths, (list, tuple)) and not [p for p in paths if str(p).strip()]:
            problems.append("Список «paths» пуст")
    if spec.name == "update_plan":
        steps = args.get("steps")
        if not isinstance(steps, (list, tuple)) and not isinstance(steps, str):
            problems.append("Аргумент «steps» должен быть списком шагов")
    if spec.name in ("subagents",):
        tasks = args.get("tasks")
        if not isinstance(tasks, (list, tuple)) or not tasks:
            problems.append("Нужен непустой список tasks: [{\"role\": ..., \"task\": ...}]")
    if spec.name == "edit_file" and isinstance(args.get("old"), str) and args.get("old") == "":
        problems.append("Аргумент «old» не может быть пустым; для нового файла используй write_file")
    return problems


def short_text(text: str, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ToolRegistry:
    """Named tools available to the AI."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if not spec.required:
            spec.required = REQUIRED_ARGS.get(spec.name, ())
        self._tools[spec.name] = spec

    def execute(self, ctx: "ToolContext", name: str, args: Any) -> tuple[str, bool, str]:
        """Normalize, validate and run one tool; never raises for tool errors.

        Returns (output, ok, reason). Validation problems are reported to the
        model as a real error, so it can fix the call and retry.
        """
        spec = self._tools.get(name)
        if spec is None:
            return f"Ошибка: неизвестный инструмент «{name}»", False, "нет такого инструмента"
        clean = normalize_tool_args(name, args)
        problems = validate_tool_args(spec, clean)
        if problems:
            msg = (
                f"Ошибка аргументов инструмента {name}: " + "; ".join(problems) + ". "
                f"Правильный формат: @@TOOL {{\"name\": \"{name}\", \"args\": {spec.args_example or '{}'}}}. "
                "Исправь аргументы и вызови инструмент снова."
            )
            return msg, False, "неверные аргументы: " + problems[0][:60]
        try:
            result = spec.func(ctx, clean)
        except ToolError as exc:
            return f"Ошибка: {exc}", False, short_text(str(exc), 120)
        except Exception as exc:  # noqa: BLE001
            return f"Ошибка выполнения инструмента {name}: {exc}", False, f"внутренняя ошибка: {short_text(str(exc), 90)}"
        if isinstance(result, tuple) and len(result) == 3:
            return str(result[0]), bool(result[1]), str(result[2] or "")
        if isinstance(result, tuple) and len(result) == 2:
            return str(result[0]), bool(result[1]), ""
        return ("" if result is None else str(result)), True, ""

    def add(
        self,
        name: str,
        func: Callable,
        *,
        label: str = "",
        description: str = "",
        icon: str = "◆",
        kind: str = "plugin",
        args_example: str = "",
        category: str = "plugin",
    ) -> None:
        """Convenience API for plugins."""
        self.register(ToolSpec(name, label or name, description or name, func, icon=icon, kind=kind, args_example=args_example, category=category))

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def specs(self, exclude: tuple[str, ...] = ()) -> list[ToolSpec]:
        return [spec for name, spec in self._tools.items() if name not in exclude]

    def catalog(self, exclude: tuple[str, ...] = ()) -> str:
        """Compact catalog for the model: name(args) — short description."""
        lines: list[str] = []
        for spec in self.specs(exclude):
            keys: list[str] = []
            if spec.args_example:
                try:
                    parsed = json.loads(spec.args_example)
                    if isinstance(parsed, dict):
                        keys = [str(k) for k in parsed]
                except ValueError:
                    keys = re.findall(r'"([a-zA-Z_][\w]*)"\s*:', spec.args_example)
            arg = f"({','.join(keys)})" if keys else ""
            desc = spec.description.strip()
            if len(desc) > 78:
                desc = desc[:76].rstrip() + "…"
            lines.append(f"- {spec.name}{arg} — {desc}")
        return "\n".join(lines)

    def load_plugins(self, workspace_root=None) -> list[str]:
        from .plugins import load_plugins
        return load_plugins(workspace_root, self)


# --------------------------------------------------------------- checkpoints
def _ckpt_root(root: Path) -> Path:
    return Path(root) / ".nanocode" / "checkpoints"


def _next_ckpt_id(root: Path) -> str:
    base = time.strftime("%Y%m%d-%H%M%S")
    candidate = base
    n = 1
    while (_ckpt_root(root) / candidate).exists():
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def list_checkpoints(root: Path) -> list[dict]:
    base = _ckpt_root(root)
    if not base.is_dir():
        return []
    rows: list[dict] = []
    for item in sorted(base.iterdir()):
        meta_path = item / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict):
            rows.append(meta)
    rows.sort(key=lambda m: m.get("created", 0))
    return rows


def create_checkpoint(root: Path, label: str = "", *, auto: bool = False) -> str:
    """Create a full workspace snapshot (text and binary files under 2 MB)."""
    root = Path(root)
    cid = _next_ckpt_id(root)
    directory = _ckpt_root(root) / cid
    files_dir = directory / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, bool] = {}
    for path, rel in codeintel.iter_files(root, max_files=20000):
        try:
            if path.stat().st_size > 2_000_000:
                continue
            dst = files_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dst)
            files[rel.as_posix()] = True
        except OSError:
            continue
    meta = {
        "id": cid,
        "label": label or ("Авто: начало задачи" if auto else "Контрольная точка"),
        "created": time.time(),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "auto": auto,
        "files": files,
    }
    (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return cid


def rollback_checkpoint(root: Path, cid: str) -> str:
    """Restore files saved in a checkpoint and delete files created after it."""
    root = Path(root).resolve()
    directory = _ckpt_root(root) / cid
    meta_path = directory / "meta.json"
    if not meta_path.is_file():
        raise ToolError(f"Контрольная точка не найдена: {cid}")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ToolError(f"Повреждённые данные контрольной точки: {cid}")
    files: dict[str, Any] = meta.get("files") or {}
    restored = 0
    removed = 0
    for rel, existed in files.items():
        target = (root / rel).resolve()
        if root != target and root not in target.parents:
            continue
        if existed:
            src = directory / "files" / rel
            if src.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
                restored += 1
        else:
            if target.is_file():
                try:
                    target.unlink()
                    removed += 1
                except OSError:
                    pass
    if not meta.get("auto"):
        # Full snapshot: files that did not exist at snapshot time were created later.
        for path, rel in codeintel.iter_files(root, max_files=20000):
            rel_s = rel.as_posix()
            if rel_s in files:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        for rel in files:
            target = (root / rel).resolve()
            if root != target and root not in target.parents:
                continue
            if not files.get(rel) and target.is_file():
                try:
                    target.unlink()
                    removed += 1
                except OSError:
                    pass
    return f"Откат к контрольной точке {cid} выполнен: восстановлено файлов {restored}, удалено созданных {removed}."


# ------------------------------------------------------------------ context
class ToolContext:
    """Shared state of one agent run: workspace, policy and change tracking."""

    def __init__(
        self,
        workspace: Workspace,
        cfg: Config,
        *,
        emit: Callable | None = None,
        approve: Callable | None = None,
        cancel=None,
        allow_dangerous: bool = False,
        pool=None,
        depth: int = 0,
        run_subagent: Callable | None = None,
        session_id: str = "",
    ) -> None:
        self.workspace = workspace
        self.root = workspace.root
        self.cfg = cfg
        self.emit = emit or (lambda ev: None)
        self.approve = approve
        self.cancel = cancel
        self.allow_dangerous = allow_dangerous
        self.pool = pool
        self.depth = depth
        self.run_subagent = run_subagent
        self.session_id = session_id
        self.created: list[str] = []
        self.edited: list[str] = []
        self.deleted: list[str] = []
        self.renamed: list[tuple[str, str]] = []
        self.changed: list[str] = []
        self.processes: list[dict] = []
        self.plan: list[str] = []
        self.notes: list[str] = []
        self.tests_ran = False
        self.test_ok: bool | None = None
        self.test_summary = ""
        self._mcp: list | None = None
        self._mcp_loaded = False
        self._browser = None
        self._lazy: dict[str, bool] = {}
        self._backup_stamp = time.strftime("%Y%m%d-%H%M%S")
        self._proc_seq = 0
        self.auto_checkpoint = self._start_auto_checkpoint()

    # ---- checkpoint (lazy: original bytes are stored before first change)
    def _start_auto_checkpoint(self) -> str | None:
        try:
            cid = _next_ckpt_id(self.root)
            directory = _ckpt_root(self.root) / cid
            (directory / "files").mkdir(parents=True, exist_ok=True)
            meta = {
                "id": cid,
                "label": "Авто: перед изменениями задачи",
                "created": time.time(),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "auto": True,
                "files": {},
            }
            (directory / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            return cid
        except OSError:
            return None

    def snapshot(self, rel: str) -> None:
        """Save original state of a file before it changes (checkpoint + backup)."""
        key = rel.replace("\\", "/")
        path = (self.root / key)
        existed = path.is_file()
        if self.auto_checkpoint and key not in self._lazy:
            self._lazy[key] = existed
            directory = _ckpt_root(self.root) / self.auto_checkpoint
            try:
                if existed:
                    dst = directory / "files" / key
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dst)
                meta_path = directory / "meta.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta.setdefault("files", {})[key] = existed
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            except (OSError, ValueError):
                pass
        if existed:
            try:
                backup = self.root / ".nanocode" / "backups" / self._backup_stamp / key
                if not backup.exists():
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, backup)
            except OSError:
                pass

    def create_checkpoint(self, label: str = "") -> str:
        return create_checkpoint(self.root, label or "Контрольная точка")

    # ---- change tracking for the UI
    def rel(self, rel: str) -> str:
        path = self.workspace.resolve(rel)
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return str(rel).replace("\\", "/")

    def touch(self, rel: str, action: str) -> None:
        """Record a real file change; tracking always reflects the final state."""
        key = rel.replace("\\", "/")
        if action == "created":
            if key in self.deleted:
                self.deleted.remove(key)
            if key not in self.created:
                self.created.append(key)
        elif action == "edited":
            if key in self.deleted:
                self.deleted.remove(key)
            if key not in self.edited:
                self.edited.append(key)
        elif action == "deleted":
            for bucket in (self.created, self.edited):
                if key in bucket:
                    bucket.remove(key)
            if key not in self.deleted:
                self.deleted.append(key)
        if key not in self.changed:
            self.changed.append(key)
        self.emit(("file", key, action))

    def file_done(self, rel: str, error: str = "") -> None:
        self.emit(("file_done", rel.replace("\\", "/"), error))

    # ---- MCP
    def mcp_servers(self) -> list:
        if not self._mcp_loaded:
            self._mcp_loaded = True
            try:
                self._mcp = mcp_mod.connect_all(timeout=20)
            except Exception as exc:  # noqa: BLE001
                self._mcp = []
                self.notes.append(f"MCP: {exc}")
        return self._mcp or []

    def mcp_catalog(self) -> str:
        servers = self.mcp_servers()
        lines: list[str] = []
        for server in servers:
            for tool in server.tools[:40]:
                lines.append(f"- MCP {server.name}/{tool.get('name')}: {str(tool.get('description') or '')[:110]}")
        return "\n".join(lines)

    def close(self) -> None:
        for server in self._mcp or []:
            try:
                server.stop()
            except Exception:
                pass
        if self._browser is not None:
            try:
                self._browser[1].close()
            except Exception:
                pass
            try:
                self._browser[0].stop()
            except Exception:
                pass
            self._browser = None


# ------------------------------------------------------------------ helpers
def _req(args: dict, key: str) -> str:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip() and key != "content"):
        raise ToolError(f"Не хватает аргумента: {key}")
    return value if isinstance(value, str) else str(value)


def _path(ctx: ToolContext, rel: str) -> Path:
    try:
        return ctx.workspace.resolve(rel)
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.75)
    tail = limit - head - 40
    return text[:head] + "\n… (сокращено) …\n" + text[-tail:]


def _kill_group(proc) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass


def _shell(command: str) -> list[str]:
    return ["bash", "-lc", command] if shutil.which("bash") else ["sh", "-c", command]


# ------------------------------------------------------------- file reading
def t_read_file(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    path = _path(ctx, rel)
    if path.is_dir():
        raise ToolError(f"Это папка, а не файл: {rel}. Используй list_dir или tree.")
    if not path.is_file():
        raise ToolError(f"Файл не найден: {rel}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ToolError(f"Не удалось прочитать {rel}: {exc}") from None
    lang = codeintel.language_of(path)
    if b"\x00" in raw[:4096]:
        return (
            f"Двоичный файл {rel}: {len(raw)} байт, тип {lang}. "
            "Для PDF используй read_pdf, для изображений — image_info."
        )
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    try:
        offset = int(a.get("offset") or 1)
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = int(a.get("limit") or 400)
    except (TypeError, ValueError):
        limit = 400
    offset = max(1, offset)
    if limit <= 0:
        limit = MAX_READ_LINES  # whole remaining part, still split if huge
    limit = min(limit, MAX_READ_LINES)
    if total == 0:
        return f"Файл {rel} пуст (0 строк, 0 байт)."
    if offset > total:
        raise ToolError(f"offset={offset} больше числа строк ({total}) в {rel}")
    # Take lines one by one and also stop on the character budget, so one
    # call never cuts the data silently. offset=shown_to+1 continues exactly.
    char_cap = MAX_READ_CHARS
    try:
        if a.get("max_chars"):
            char_cap = max(2000, min(int(a.get("max_chars")), MAX_READ_CHARS))
    except (TypeError, ValueError):
        char_cap = MAX_READ_CHARS
    chunk: list[str] = []
    used = 0
    for number in range(offset, min(total, offset - 1 + limit) + 1):
        line = lines[number - 1]
        if chunk and used + len(line) + 12 > char_cap:
            break
        chunk.append(line)
        used += len(line) + 12
    out = [
        f"Файл {rel}: всего строк {total}, байт {len(raw)}, язык {lang}. "
        f"Ниже прочитаны строки {offset}–{offset - 1 + len(chunk)} из {total}."
    ]
    out.extend(f"{number:>6}| {line}" for number, line in enumerate(chunk, offset))
    shown_to = offset - 1 + len(chunk)
    if shown_to < total:
        out.append(
            f"ЧАСТИЧНО: файл прочитан частично, осталось {total - shown_to} строк. "
            f"Следующий вызов: read_file path=\"{rel}\" offset={shown_to + 1} limit={limit}"
        )
    else:
        out.append(f"Файл прочитан полностью: строки {offset}–{shown_to} из {total}.")
    return "\n".join(out)


MAX_READ_LINES = 5000
MAX_READ_CHARS = 60000
MAX_READ_MANY_FILES = 20
MAX_READ_MANY_CHARS = 80000


def t_read_many(ctx: ToolContext, a: dict):
    paths = a.get("paths")
    if isinstance(paths, str):
        paths = [p.strip() for p in paths.split(",") if p.strip()]
    if not isinstance(paths, list) or not paths:
        raise ToolError("Нужен список paths: [\"a.py\", \"b.py\"]")
    parts: list[str] = []
    total = 0
    skipped: list[str] = []
    for index, rel in enumerate(paths):
        if index >= MAX_READ_MANY_FILES:
            skipped = [str(p) for p in paths[index:]]
            break
        try:
            remaining = max(1000, min(4000, MAX_READ_MANY_CHARS - total))
            text = t_read_file(ctx, {"path": rel, "limit": 400, "max_chars": remaining})
        except ToolError as exc:
            text = f"Ошибка чтения {rel}: {exc}"
        if total + len(text) > MAX_READ_MANY_CHARS and parts:
            skipped = [str(p) for p in paths[index:]]
            break
        parts.append(text)
        total += len(text)
    if skipped:
        parts.append(
            "Лимит одного ответа достигнут. Не прочитаны (прочитай отдельно через read_file): "
            + ", ".join(skipped[:20])
        )
    return "\n\n".join(parts)


def t_list_dir(ctx: ToolContext, a: dict):
    rel = a.get("path") or "."
    depth = int(a.get("depth") or 1)
    depth = max(1, min(depth, 6))
    base = _path(ctx, rel) if rel not in (".", "") else ctx.root
    if not base.is_dir():
        raise ToolError(f"Папка не найдена: {rel}")

    def walk(directory: Path, level: int) -> list[str]:
        rows: list[str] = []
        try:
            items = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            return [f"(ошибка чтения: {exc})"]
        for item in items:
            if item.name in codeintel.SKIP_DIRS:
                continue
            try:
                shown = item.relative_to(ctx.root)
            except ValueError:
                shown = item
            rows.append(f"{shown}/" if item.is_dir() else str(shown))
            if item.is_dir() and level < depth:
                rows.extend(walk(item, level + 1))
        return rows

    rows = walk(base, 1)
    return "\n".join(rows[:400]) if rows else f"Папка пуста: {rel}"


def t_tree(ctx: ToolContext, a: dict):
    depth = int(a.get("depth") or 4)
    names = ctx.workspace.list_tree(max_depth=max(1, min(depth, 10)), max_entries=400)
    if not names:
        return "Проект пуст."
    return f"Файлов: {len(names)}\n" + "\n".join(names)


def t_glob(ctx: ToolContext, a: dict):
    pattern = _req(a, "pattern")
    found = codeintel.glob_files(ctx.root, pattern)
    return "\n".join(found) if found else f"Файлы по шаблону «{pattern}» не найдены."


def t_grep(ctx: ToolContext, a: dict):
    pattern = _req(a, "pattern")
    hits = codeintel.grep_text(
        ctx.root, pattern, glob=str(a.get("glob") or ""),
        max_results=int(a.get("max_results") or 60),
        ignore_case=bool(a.get("ignore_case")),
    )
    return "\n".join(hits) if hits else f"Совпадений не найдено: {pattern}"


def t_file_info(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    info = codeintel.file_info(ctx.root, ctx.rel(rel))
    if not info.get("exists"):
        raise ToolError(f"Файл не найден: {rel}")
    parts = [f"{info['path']}: {info.get('type')}", f"язык: {info.get('language') or '—'}", f"размер: {info.get('size')} байт"]
    if "lines" in info:
        parts.append(f"строк: {info['lines']}")
    if "sha1" in info:
        parts.append(f"sha1: {info['sha1']}")
    return ", ".join(parts)


def t_project_map(ctx: ToolContext, a: dict):
    return codeintel.project_map(ctx.root)


# ------------------------------------------------------------ file writing
def _write_text_file(ctx: ToolContext, rel: str, content: str) -> str:
    path = _path(ctx, rel)
    if path.is_dir():
        raise ToolError(f"Это папка, а не файл: {rel}")
    reln = ctx.rel(rel)
    existed = path.is_file()
    old = ""
    if existed:
        try:
            old = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            old = ""
    ctx.snapshot(reln)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Не удалось записать {reln}: {exc}") from None
    # Verify the real filesystem state before reporting success.
    try:
        written = path.is_file() and path.read_text(encoding="utf-8") == content
    except OSError:
        written = False
    if not written:
        ctx.file_done(reln, "файл не записан")
        raise ToolError(f"После записи файл {reln} не совпадает с ожидаемым содержимым")
    ctx.touch(reln, "edited" if existed else "created")
    ctx.file_done(reln)
    if existed:
        diff = codeintel.unified_diff(old, content, reln)
        return f"Файл изменён: {reln}\n{diff}"
    return f"Файл создан: {reln} ({len(content)} символов)"


def t_write_file(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    content = a.get("content")
    if content is None:
        raise ToolError("Не хватает аргумента: content")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, indent=2)
    return _write_text_file(ctx, rel, content)


def t_write_file_base64(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    data = str(a.get("data") or a.get("content") or "").strip()
    if data.lower().startswith("base64,"):
        data = data[7:]
    try:
        raw = base64.b64decode("".join(data.split()), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ToolError(f"Некорректный base64: {exc}") from None
    path = _path(ctx, rel)
    if path.is_dir():
        raise ToolError(f"Это папка, а не файл: {rel}")
    reln = ctx.rel(rel)
    existed = path.is_file()
    ctx.snapshot(reln)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    except OSError as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Не удалось записать {reln}: {exc}") from None
    if not path.is_file() or path.stat().st_size != len(raw):
        ctx.file_done(reln, "файл не записан")
        raise ToolError(f"После записи файл {reln} отсутствует или имеет другой размер")
    ctx.touch(reln, "edited" if existed else "created")
    ctx.file_done(reln)
    return f"Двоичный файл записан: {reln} ({len(raw)} байт)"


def t_edit_file(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    old = a.get("old")
    new = a.get("new")
    if old is None or new is None:
        raise ToolError("Нужны аргументы old и new")
    old = str(old)
    new = str(new)
    if old == "":
        raise ToolError("old не может быть пустым; для нового файла используй write_file")
    path = _path(ctx, rel)
    if not path.is_file():
        raise ToolError(f"Файл не найден: {rel}. Для нового файла используй write_file.")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"Не удалось прочитать {rel}: {exc}") from None
    count = text.count(old)
    if count == 0:
        raise ToolError(
            "Фрагмент old не найден в файле. Прочитай файл (read_file) и скопируй точный текст, включая отступы."
        )
    if count > 1 and not a.get("replace_all"):
        raise ToolError(f"Фрагмент old встречается {count} раз. Укажи более длинный фрагмент или replace_all=true.")
    new_text = text.replace(old, new) if a.get("replace_all") else text.replace(old, new, 1)
    reln = ctx.rel(rel)
    ctx.snapshot(reln)
    try:
        path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Не удалось записать {reln}: {exc}") from None
    try:
        written = path.read_text(encoding="utf-8") == new_text
    except OSError:
        written = False
    if not written:
        ctx.file_done(reln, "изменение не сохранилось")
        raise ToolError(f"После изменения содержимое {reln} не изменилось")
    ctx.touch(reln, "edited")
    ctx.file_done(reln)
    return f"Файл изменён: {reln}\n" + codeintel.unified_diff(text, new_text, reln)


def t_insert_lines(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    content = str(a.get("content") or "")
    if not content:
        raise ToolError("Не хватает аргумента: content")
    path = _path(ctx, rel)
    if not path.is_file():
        raise ToolError(f"Файл не найден: {rel}")
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.split("\n")
    try:
        after = int(a.get("after_line") or 0)
    except (TypeError, ValueError):
        after = 0
    after = max(0, min(after, len(lines)))
    ins = content.split("\n")
    lines[after:after] = ins
    new_text = "\n".join(lines)
    reln = ctx.rel(rel)
    ctx.snapshot(reln)
    try:
        path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Не удалось записать {reln}: {exc}") from None
    try:
        written = path.read_text(encoding="utf-8") == new_text
    except OSError:
        written = False
    if not written:
        ctx.file_done(reln, "вставка не сохранилась")
        raise ToolError(f"После вставки содержимое {reln} не изменилось")
    ctx.touch(reln, "edited")
    ctx.file_done(reln)
    return f"Вставлено строк: {len(ins)} в {reln} после строки {after}\n" + codeintel.unified_diff(text, new_text, reln)


def t_delete_lines(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    try:
        start = int(a.get("start") or 0)
        end = int(a.get("end") or start)
    except (TypeError, ValueError):
        raise ToolError("start и end должны быть числами (нумерация с 1)") from None
    path = _path(ctx, rel)
    if not path.is_file():
        raise ToolError(f"Файл не найден: {rel}")
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.split("\n")
    if start < 1 or end < start or end > len(lines):
        raise ToolError(f"Неверный диапазон строк {start}-{end}; в файле строк: {len(lines)}")
    del lines[start - 1:end]
    new_text = "\n".join(lines)
    reln = ctx.rel(rel)
    ctx.snapshot(reln)
    try:
        path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Не удалось записать {reln}: {exc}") from None
    try:
        written = path.read_text(encoding="utf-8") == new_text
    except OSError:
        written = False
    if not written:
        ctx.file_done(reln, "удаление строк не сохранилось")
        raise ToolError(f"После удаления строк содержимое {reln} не изменилось")
    ctx.touch(reln, "edited")
    ctx.file_done(reln)
    return f"Удалены строки {start}-{end} из {reln}\n" + codeintel.unified_diff(text, new_text, reln)


def t_delete_file(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    path = _path(ctx, rel)
    if not path.exists():
        raise ToolError(f"Файл не найден: {rel}")
    if path.is_dir():
        raise ToolError("Это папка. Удалять папки нельзя — удаляй файлы по одному.")
    reln = ctx.rel(rel)
    ctx.snapshot(reln)
    try:
        path.unlink()
    except OSError as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Не удалось удалить {reln}: {exc}") from None
    if path.exists():
        ctx.file_done(reln, "файл не удалён")
        raise ToolError(f"Файл {reln} всё ещё существует после удаления")
    ctx.touch(reln, "deleted")
    ctx.file_done(reln)
    return f"Файл удалён: {reln}"


def t_mkdir(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    path = _path(ctx, rel)
    if path.is_file():
        raise ToolError(f"Файл уже существует: {rel}")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"Не удалось создать папку {rel}: {exc}") from None
    if not path.is_dir():
        raise ToolError(f"Папка {rel} не создана")
    return f"Папка создана: {ctx.rel(rel)}"


def t_rename_path(ctx: ToolContext, a: dict):
    src_rel = _req(a, "src") if a.get("src") else _req(a, "from")
    dst_rel = _req(a, "dst") if a.get("dst") else _req(a, "to")
    src = _path(ctx, src_rel)
    dst = _path(ctx, dst_rel)
    if not src.exists():
        raise ToolError(f"Файл не найден: {src_rel}")
    if dst.exists():
        raise ToolError(f"Цель уже существует: {dst_rel}")
    s, d = ctx.rel(src_rel), ctx.rel(dst_rel)
    was_file = src.is_file()
    was_dir = src.is_dir()
    if was_file:
        ctx.snapshot(s)
        ctx.snapshot(d)  # target did not exist; rollback must remove it
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
    except OSError as exc:
        if was_file:
            ctx.file_done(d, str(exc))
        raise ToolError(f"Не удалось переименовать {src_rel} → {dst_rel}: {exc}") from None
    if src.exists() or not dst.exists():
        if was_file:
            ctx.file_done(d, "переименование не выполнено")
        raise ToolError(f"Переименование {s} → {d} не подтверждено файловой системой")
    # The old path no longer exists: tracking must show the real state.
    for bucket in (ctx.created, ctx.edited):
        if s in bucket:
            bucket.remove(s)
    if s in ctx.deleted:
        ctx.deleted.remove(s)
    if s in ctx.changed:
        ctx.changed.remove(s)
    ctx.renamed = [(a, b) for a, b in ctx.renamed if a != s and b != s]
    ctx.renamed.append((s, d))
    if was_file:
        ctx.touch(d, "renamed")
        ctx.file_done(d)
    elif was_dir:
        for item in sorted(dst.rglob("*")):
            if item.is_file():
                reln = item.relative_to(ctx.root).as_posix()
                ctx.touch(reln, "renamed")
                ctx.file_done(reln)
    return f"Переименовано: {s} → {d}"


def t_copy_path(ctx: ToolContext, a: dict):
    src_rel = _req(a, "src") if a.get("src") else _req(a, "from")
    dst_rel = _req(a, "dst") if a.get("dst") else _req(a, "to")
    src = _path(ctx, src_rel)
    dst = _path(ctx, dst_rel)
    if not src.exists():
        raise ToolError(f"Файл не найден: {src_rel}")
    if dst.exists():
        raise ToolError(f"Цель уже существует: {dst_rel}")
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            # Snapshot target paths before copying so rollback can remove them.
            planned: list[Path] = []
            for item in sorted(src.rglob("*")):
                if item.is_file():
                    target = dst / item.relative_to(src)
                    reln = target.relative_to(ctx.root).as_posix()
                    ctx.snapshot(reln)
                    planned.append(target)
            shutil.copytree(src, dst)
            for target in planned:
                if not target.is_file():
                    raise ToolError(f"Копия файла не создана: {target}")
                reln = target.relative_to(ctx.root).as_posix()
                ctx.touch(reln, "created")
                ctx.file_done(reln)
        else:
            reln = ctx.rel(dst_rel)
            ctx.snapshot(reln)
            shutil.copy2(src, dst)
            if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                ctx.file_done(reln, "копия не создана")
                raise ToolError(f"Копия файла не создана: {dst_rel}")
            ctx.touch(reln, "created")
            ctx.file_done(reln)
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"Не удалось скопировать {src_rel} → {dst_rel}: {exc}") from None
    return f"Скопировано: {ctx.rel(src_rel)} → {ctx.rel(dst_rel)}"


# ------------------------------------------------------------- code analysis
def t_symbols(ctx: ToolContext, a: dict):
    name = str(a.get("name") or a.get("query") or "")
    rel = str(a.get("path") or "")
    rows = codeintel.symbols(ctx.root, name, rel)
    if not rows:
        return "Символы не найдены" + (f": {name}" if name else ".")
    return _truncate("\n".join(rows[:150]), 8000)


def t_references(ctx: ToolContext, a: dict):
    name = _req(a, "name")
    rows = codeintel.references(ctx.root, name)
    return "\n".join(rows) if rows else f"Использования «{name}» не найдены."


def t_code_check(ctx: ToolContext, a: dict):
    rel = str(a.get("path") or "").strip() or None
    diags, checked = codeintel.check_syntax(ctx.root, rel)
    if not checked:
        return "Нет файлов с поддержкой проверки (Python/JSON/TOML/JS)."
    if not diags:
        return f"Проверено файлов: {checked}. Ошибок синтаксиса не найдено."
    return f"Проверено файлов: {checked}. Найдено ошибок: {len(diags)}\n" + "\n".join(diags[:60])


def t_import_cycles(ctx: ToolContext, a: dict):
    cycles = codeintel.import_cycles(ctx.root)
    if not cycles:
        return "Циклических зависимостей не найдено."
    return "Найдены циклы импорта:\n" + "\n".join(" → ".join(cycle) for cycle in cycles)


def t_unused_imports(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    rows = codeintel.unused_imports(ctx.root, ctx.rel(rel))
    return "\n".join(rows) if rows else f"Неиспользуемых импортов не найдено в {rel}."


def t_duplicates(ctx: ToolContext, a: dict):
    return codeintel.duplicates(ctx.root)


def t_security_scan(ctx: ToolContext, a: dict):
    rel = str(a.get("path") or "").strip()
    hits = codeintel.security_scan(ctx.root, rel)
    if not hits:
        return "Подозрительных участков не найдено."
    return f"Найдено предупреждений: {len(hits)}\n" + "\n".join(hits)


def t_unused_files(ctx: ToolContext, a: dict):
    rows = codeintel.unused_files(ctx.root)
    if not rows:
        return "Явно неиспользуемых файлов не найдено."
    return "Кандидаты на неиспользуемые файлы (эвристика, проверь перед удалением):\n" + "\n".join(rows[:60])


def t_format_file(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    result = codeintel.format_file(ctx.root, ctx.rel(rel))
    if "не установлен" in result or "не сработал" in result or "Ошибка" in result:
        raise ToolError(result)
    return result


def t_list_images(ctx: ToolContext, a: dict):
    rows = []
    for path, rel in codeintel.iter_files(ctx.root, max_files=8000):
        if codeintel.language_of(path) == "image":
            rows.append(rel.as_posix())
            if len(rows) >= 100:
                break
    return "\n".join(rows) if rows else "Изображений в проекте не найдено."


def _png_size(data: bytes) -> tuple[int, int] | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return width, height
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if seg_len < 2:
            break
        i += 2 + seg_len
    return None


def t_image_info(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    path = _path(ctx, rel)
    if not path.is_file():
        raise ToolError(f"Файл не найден: {rel}")
    data = path.read_bytes()[:200_000]
    size = _png_size(data) or _jpeg_size(data)
    if size is None and data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        size = (int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little"))
    dims = f", размер {size[0]}x{size[1]}" if size else ""
    return f"{ctx.rel(rel)}: {path.stat().st_size} байт{dims}"


def t_read_pdf(ctx: ToolContext, a: dict):
    rel = _req(a, "path")
    path = _path(ctx, rel)
    if not path.is_file():
        raise ToolError(f"Файл не найден: {rel}")
    start = int(a.get("start") or 1)
    end = int(a.get("end") or 0)
    text: str | None = None
    if shutil.which("pdftotext"):
        argv = ["pdftotext", "-layout", "-f", str(max(1, start))]
        if end:
            argv += ["-l", str(end)]
        argv += [str(path), "-"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
            if proc.returncode == 0:
                text = proc.stdout
        except Exception:
            text = None
    if text is None:
        try:
            try:
                from pypdf import PdfReader  # type: ignore
            except Exception:
                from PyPDF2 import PdfReader  # type: ignore
            reader = PdfReader(str(path))
            pages = reader.pages[max(0, start - 1): (end or len(reader.pages))]
            text = "\n".join((page.extract_text() or "") for page in pages)
        except Exception:
            raise ToolError("Нет инструмента для PDF: установи poppler (pdftotext) или pip install pypdf") from None
    if not text.strip():
        return f"В PDF {rel} не извлечён текст (возможно, скан без текстового слоя)."
    return _truncate(f"PDF {rel}:\n{text.strip()}", 16000)


# ----------------------------------------------------------------- terminal
def _run_shell(ctx: ToolContext, cmd: str, timeout: int) -> tuple[str, int, bool]:
    proc = subprocess.Popen(
        _shell(cmd), cwd=str(ctx.root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, start_new_session=True,
    )
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
        code = proc.returncode or 0
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except Exception:
            out = ""
        code = -9
    return out or "", code, timed_out


def _needs_approval(ctx: ToolContext, cmd: str) -> str | None:
    """Return a refusal text when the command must not run, else None."""
    reason = dangerous_reason(cmd)
    if not reason:
        return None
    if ctx.allow_dangerous:
        return None
    if ctx.approve is not None:
        try:
            allowed = bool(ctx.approve(cmd, reason))
        except Exception:
            allowed = False
        if allowed:
            return None
        return "Отклонено пользователем: команда не выполнена."
    return (
        f"Команда отклонена политикой безопасности ({reason}). "
        "Выбери безопасный способ или попроси пользователя выполнить её вручную."
    )


def t_run_command(ctx: ToolContext, a: dict):
    cmd = str(a.get("command") or a.get("cmd") or "").strip()
    if not cmd:
        raise ToolError("Пустая команда")
    timeout = int(a.get("timeout") or 120)
    timeout = max(1, min(timeout, 900))
    refusal = _needs_approval(ctx, cmd)
    if refusal:
        return refusal, False, "отклонено"
    out, code, timed_out = _run_shell(ctx, cmd, timeout)
    body = f"exit_code: {code}\n{_truncate(out.strip(), 10000) or '(нет вывода)'}"
    if timed_out:
        body = f"Таймаут {timeout} с — процесс остановлен.\n" + body
        return body, False, f"таймаут {timeout} с"
    if code != 0:
        return body, False, f"код {code}"
    return body, True, ""


def t_start_process(ctx: ToolContext, a: dict):
    cmd = str(a.get("command") or a.get("cmd") or "").strip()
    if not cmd:
        raise ToolError("Пустая команда")
    refusal = _needs_approval(ctx, cmd)
    if refusal:
        return refusal, False, "отклонено"
    ctx._proc_seq += 1
    pid_id = str(ctx._proc_seq)
    log_path = ctx.root / ".nanocode" / "procs" / f"{pid_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        _shell(cmd), cwd=str(ctx.root), stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    entry = {
        "id": pid_id, "pid": proc.pid, "command": cmd, "proc": proc, "log": str(log_path),
        "file": log, "started": time.time(),
    }
    ctx.processes.append(entry)
    time.sleep(0.4)
    code = proc.poll()
    if code is not None:
        try:
            log.close()
        except Exception:
            pass
        output = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        entry["file"] = None
        if code == 0:
            return f"Команда завершилась сразу (код 0).\n{_truncate(output.strip(), 4000)}"
        return (f"Процесс завершился с кодом {code}.\n{_truncate(output.strip(), 4000)}", False, f"код {code}")
    return f"Процесс запущен: id={pid_id}, pid={proc.pid}. Лог: {log_path.relative_to(ctx.root)}"


def _alive(entry: dict) -> bool:
    proc = entry.get("proc")
    if proc is not None:
        return proc.poll() is None
    try:
        os.kill(int(entry.get("pid", 0)), 0)
        return True
    except (OSError, ValueError):
        return False


def t_list_processes(ctx: ToolContext, a: dict):
    rows: list[str] = []
    for entry in ctx.processes:
        state = "работает" if _alive(entry) else "завершён"
        rows.append(f"id={entry['id']} pid={entry['pid']} [{state}] {entry['command'][:100]}")
    return "\n".join(rows) if rows else "Процессов, запущенных агентом, нет."


def t_stop_process(ctx: ToolContext, a: dict):
    ident = str(a.get("id") or a.get("pid") or "").strip()
    if not ident:
        raise ToolError("Нужен id или pid процесса")
    for entry in ctx.processes:
        if str(entry["id"]) == ident or str(entry["pid"]) == ident:
            if not _alive(entry):
                return f"Процесс {ident} уже завершён."
            proc = entry.get("proc")
            if proc is not None:
                _kill_group(proc)
            else:
                try:
                    os.killpg(os.getpgid(int(entry["pid"])), signal.SIGTERM)
                except Exception:
                    try:
                        os.kill(int(entry["pid"]), signal.SIGTERM)
                    except Exception as exc:
                        raise ToolError(f"Не удалось остановить процесс {ident}: {exc}") from None
            if entry.get("file") is not None:
                try:
                    entry["file"].close()
                except Exception:
                    pass
                entry["file"] = None
            return f"Процесс {ident} (pid {entry['pid']}) остановлен."
    raise ToolError(f"Процесс {ident} не найден среди запущенных агентом. Используй list_processes.")


def parse_test_report(output: str) -> dict:
    """Parse pytest/unittest/jest/cargo/go test output into real counts."""
    passed = failed = errors = 0
    for num, in re.findall(r"(\d+)\s+passed", output):
        passed += int(num)
    for num, in re.findall(r"(\d+)\s+failed", output):
        failed += int(num)
    for num, in re.findall(r"(\d+)\s+errors?", output):
        errors += int(num)
    ran = re.search(r"Ran (\d+) tests?", output)
    if ran:
        total = int(ran.group(1))
        fail_line = re.search(r"FAILED \(([^)]*)\)", output)
        f = e = 0
        if fail_line:
            m = re.search(r"failures=(\d+)", fail_line.group(1))
            f = int(m.group(1)) if m else 0
            m = re.search(r"errors=(\d+)", fail_line.group(1))
            e = int(m.group(1)) if m else 0
        failed += f
        errors += e
        passed = max(0, total - failed - errors)
    total = passed + failed + errors
    if total == 0:
        if re.search(r"\bOK\b|0 failed|tests? passed|success", output):
            return {"total": 0, "passed": 0, "failed": 0, "errors": 0, "percent": 100, "note": ""}
        return {"total": 0, "passed": 0, "failed": 0, "errors": 0, "percent": None, "note": "не удалось распознать счётчики"}
    return {
        "total": total, "passed": passed, "failed": failed, "errors": errors,
        "percent": int(round(100 * passed / total)), "note": "",
    }


def detect_test_command(root: Path) -> str:
    py = shutil.which("python3") or sys.executable or "python3"
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            script = (data.get("scripts") or {}).get("test")
            if script and "no test specified" not in str(script):
                return "npm test"
        except (OSError, ValueError):
            pass
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    if (root / "Makefile").is_file() and "test" in (root / "Makefile").read_text(encoding="utf-8", errors="replace"):
        return "make test"
    has_pytest = False
    for marker in ("pytest.ini", "conftest.py", "tox.ini", "test"):
        if (root / marker).exists():
            has_pytest = True
            break
    pyproject = root / "pyproject.toml"
    if pyproject.is_file() and "[tool.pytest" in pyproject.read_text(encoding="utf-8", errors="replace"):
        has_pytest = True
    if (root / "tests").is_dir():
        for child in (root / "tests").iterdir():
            if child.name.startswith("test_") and child.suffix == ".py":
                has_pytest = has_pytest or _has_pytest()
                break
    if has_pytest and _has_pytest():
        return f"{py} -m pytest -q"
    if (root / "tests").is_dir():
        return f"{py} -m unittest discover -s tests -t . -v"
    return f"{py} -m pytest -q"


def _has_pytest() -> bool:
    import importlib.util
    return importlib.util.find_spec("pytest") is not None


def t_run_tests(ctx: ToolContext, a: dict):
    command = str(a.get("command") or "").strip() or detect_test_command(ctx.root)
    timeout = int(a.get("timeout") or 300)
    timeout = max(5, min(timeout, 900))
    ctx.tests_ran = True
    out, code, timed_out = _run_shell(ctx, command, timeout)
    report = parse_test_report(out)
    ctx.test_ok = bool(code == 0 and not timed_out)
    ctx.test_summary = f"$ {command} → код {code}" + (f", успешно {report['percent']}%" if report.get("percent") is not None else "")
    body = f"$ {command}\nexit_code: {code}\n{_truncate(out.strip(), 9000) or '(нет вывода)'}"
    if timed_out:
        body = f"Таймаут {timeout} с — тесты остановлены.\n" + body
    if report["percent"] is not None:
        if report["total"]:
            body += (
                f"\n\nОтчёт о тестировании: успешно {report['percent']}% "
                f"(пройдено {report['passed']}, провалено {report['failed']}, ошибок {report['errors']})."
            )
        else:
            body += "\n\nОтчёт о тестировании: 100% (тесты не найдены или не запущены — проверь команду)."
    else:
        body += f"\n\nОтчёт о тестировании: {report['note']}."
    if code == 0 and not timed_out:
        return body, True, ""
    return body, False, ("таймаут" if timed_out else f"код {code}")


# ---------------------------------------------------------------------- git
def _git(ctx: ToolContext, *args: str, timeout: int = 120) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(ctx.root), capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except FileNotFoundError:
        raise ToolError("git не установлен.") from None
    except subprocess.TimeoutExpired:
        raise ToolError(f"git {' '.join(args[:2])}: таймаут {timeout} с") from None
    return proc.returncode or 0, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _need_repo(ctx: ToolContext) -> None:
    code, _ = _git(ctx, "rev-parse", "--is-inside-work-tree", timeout=15)
    if code != 0:
        raise ToolError("Папка проекта — не git-репозиторий. Вызови git_init.")


def t_git_status(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    code, out = _git(ctx, "status", "--short", "--branch")
    return out or "Рабочее дерево чистое."


def t_git_diff(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    rel = str(a.get("path") or "").strip()
    args = ["diff", "HEAD"]
    if rel:
        args += ["--", rel]
    code, out = _git(ctx, *args)
    if code != 0 or not out.strip():
        code2, out2 = _git(ctx, "diff", *(["--", rel] if rel else []))
        if out2.strip():
            code, out = code2, out2
        else:
            staged = _git(ctx, "diff", "--cached", *(["--", rel] if rel else []))[1]
            if staged.strip():
                out = staged
    if not out.strip():
        return "Изменений нет."
    return _truncate(out, 14000)


def t_git_log(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    limit = int(a.get("limit") or 15)
    code, out = _git(ctx, "log", f"-n{max(1, min(limit, 100))}", "--oneline", "--decorate")
    if code != 0:
        return out or "В репозитории ещё нет коммитов."
    return out


def _git_head(ctx: ToolContext, rev: str = "HEAD") -> str:
    code, out = _git(ctx, "rev-parse", "--verify", "-q", rev, timeout=15)
    return out.splitlines()[0].strip() if code == 0 and out.strip() else ""


def _git_branch_now(ctx: ToolContext) -> str:
    code, out = _git(ctx, "rev-parse", "--abbrev-ref", "HEAD", timeout=15)
    return out.strip() if code == 0 else ""


def t_git_commit(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    message = _req(a, "message")
    files = a.get("files")
    if isinstance(files, str):
        files = [files]
    head_before = _git_head(ctx)
    if isinstance(files, list) and files:
        code, out = _git(ctx, "add", "--", *[str(f) for f in files])
    else:
        code, out = _git(ctx, "add", "-A")
    if code != 0:
        raise ToolError(f"git add не удался: {out[:400]}")
    code, out = _git(ctx, "commit", "-m", message)
    if code != 0 and "Please tell me who you are" in out:
        code, out = _git(ctx, "-c", "user.name=NanoCode", "-c", "user.email=nanocode@localhost", "commit", "-m", message)
    if code != 0 and "nothing to commit" in out.lower():
        return "Коммит не создан: нет изменений для коммита.", False, "нет изменений для коммита"
    if code != 0:
        raise ToolError(f"git commit не удался: {out[:600]}")
    head_after = _git_head(ctx)
    if not head_after or head_after == head_before:
        raise ToolError("git commit завершился без ошибки, но HEAD не изменился — коммит не создан")
    code2, shown = _git(ctx, "log", "-1", "--format=%h %s")
    subject = shown.strip() if code2 == 0 else ""
    return (
        f"Коммит создан и подтверждён git: {head_after[:12]} {subject}\n{out[:1200]}"
    ).strip()


def t_git_branch(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    name = _req(a, "name")
    code, out = _git(ctx, "checkout", "-b", name)
    if code != 0:
        raise ToolError(f"Не удалось создать ветку {name}: {out[:400]}")
    current = _git_branch_now(ctx)
    if current != name:
        raise ToolError(f"Ветка {name} не создана: активная ветка сейчас «{current or 'неизвестна'}»")
    return f"Ветка создана и активна (подтверждено git): {current}"


def t_git_checkout(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    name = _req(a, "name")
    code, out = _git(ctx, "checkout", name)
    if code != 0:
        raise ToolError(f"Не удалось переключиться на {name}: {out[:400]}")
    current = _git_branch_now(ctx)
    if current != name and current != name.removeprefix("origin/"):
        raise ToolError(f"Переключение не подтверждено git: активная ветка «{current or 'неизвестна'}»")
    return f"Активная ветка (подтверждено git): {current}"
def t_git_branches(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    code, out = _git(ctx, "branch", "-a", "-v")
    return out or "Веток нет."


def t_git_merge(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    name = _req(a, "name")
    code, out = _git(ctx, "-c", "user.name=NanoCode", "-c", "user.email=nanocode@localhost", "merge", "--no-edit", name)
    if code != 0:
        code2, conflicts = _git(ctx, "diff", "--name-only", "--diff-filter=U")
        text = f"Слияние ветки {name} остановлено (конфликт или ошибка):\n{out[:1500]}"
        if conflicts.strip():
            text += (
                f"\nФайлы с конфликтами:\n{conflicts}\n"
                "Разреши конфликты: прочитай файл, исправь маркеры <<<<<<< ======= >>>>>>>, "
                "затем вызови git_commit — конфликт будет завершён."
            )
        return text, False, "конфликт слияния"
    check, _ = _git(ctx, "merge-base", "--is-ancestor", name, "HEAD", timeout=15)
    if check != 0:
        return f"git merge сообщил об успехе, но ветка {name} не входит в HEAD — слияние не подтверждено.", False, "слияние не подтверждено"
    head = _git_head(ctx)
    return f"Ветка {name} объединена (подтверждено git), HEAD {head[:12]}.\n{out[:800]}", True, ""


def t_git_init(ctx: ToolContext, a: dict):
    code, out = _git(ctx, "init")
    if code != 0:
        raise ToolError(f"git init не удался: {out[:400]}")
    code2, check = _git(ctx, "rev-parse", "--is-inside-work-tree", timeout=15)
    if code2 != 0 or check.strip() != "true":
        raise ToolError("git init не подтверждён: папка не стала git-репозиторием")
    return f"Git-репозиторий инициализирован и подтверждён в {ctx.root}.\n{out[:300]}"


def t_git_revert(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    commit = _req(a, "commit")
    head_before = _git_head(ctx)
    code, out = _git(ctx, "-c", "user.name=NanoCode", "-c", "user.email=nanocode@localhost", "revert", "--no-edit", commit)
    if code != 0:
        raise ToolError(f"git revert не удался: {out[:500]}")
    head_after = _git_head(ctx)
    if not head_after or head_after == head_before:
        raise ToolError("git revert не изменил HEAD — откат не подтверждён")
    return f"Коммит {commit} отменён (подтверждено git, HEAD {head_after[:12]}).\n{out[:600]}"


def t_git_show(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    commit = str(a.get("commit") or "HEAD")
    code, out = _git(ctx, "show", "--stat", "--patch", commit)
    if code != 0:
        raise ToolError(f"git show не удался: {out[:400]}")
    return _truncate(out, 12000)


def t_git_compare(ctx: ToolContext, a: dict):
    _need_repo(ctx)
    base = _req(a, "base")
    head = str(a.get("head") or "HEAD")
    code, out = _git(ctx, "diff", "--stat", f"{base}...{head}")
    if code != 0:
        raise ToolError(f"Сравнение веток не удалось: {out[:400]}")
    code, full = _git(ctx, "diff", f"{base}...{head}")
    return _truncate(f"Сравнение {base}...{head}:\n{out}\n\n{full}", 14000)


# ------------------------------------------------------------------- github
def _gh_client(ctx: ToolContext) -> GitHubClient:
    if not (ctx.cfg.github_token or "").strip():
        raise ToolError("Токен GitHub не задан. Пользователь может выполнить: nanocode key github")
    return GitHubClient(ctx.cfg.github_token)


def _repo_arg(ctx: ToolContext, a: dict, *, required: bool = True) -> str:
    repo = str(a.get("repo") or ctx.cfg.github_repo or "").strip()
    if required and "/" not in repo:
        raise ToolError("Укажи репозиторий owner/name в аргументе repo.")
    return repo


def t_github_whoami(ctx: ToolContext, a: dict):
    info = _gh_client(ctx).whoami()
    return f"Аккаунт GitHub: {info.get('login')} ({info.get('name') or '—'}), публичных репозиториев: {info.get('public_repos')}"


def t_github_repos(ctx: ToolContext, a: dict):
    repos = _gh_client(ctx).list_repos(limit=int(a.get("limit") or 30))
    if not repos:
        return "Репозиториев не найдено."
    return "\n".join(
        f"{r['full_name']} [{'private' if r['private'] else 'public'}, ветка {r['default_branch']}] {r.get('description', '')[:60]}"
        for r in repos
    )


def t_github_create_repo(ctx: ToolContext, a: dict):
    name = _req(a, "name")
    data = _gh_client(ctx).create_repo(
        name, private=bool(a.get("private")), description=str(a.get("description") or ""),
    )
    ctx.cfg.github_repo = data["full_name"]
    try:
        from .config import save_config
        save_config(ctx.cfg)
    except Exception:
        pass
    return f"Репозиторий создан: {data['full_name']}\nURL: {data['html_url']}\nВетка по умолчанию: {data['default_branch']}"


def t_github_push(ctx: ToolContext, a: dict):
    client = _gh_client(ctx)
    repo = _repo_arg(ctx, a)
    message = _req(a, "message")
    files = collect_workspace_files(ctx.workspace)
    if not files:
        raise ToolError("В папке нет текстовых файлов для коммита.")
    result = client.push_files(repo, files, message, branch=(a.get("branch") or None))
    return f"Файлы отправлены в {repo} (ветка {result.get('branch')}), файлов: {len(result.get('files') or [])}.\nКоммит: {result.get('commit', '')}\n{result.get('url', '')}"


def t_github_create_pr(ctx: ToolContext, a: dict):
    repo = _repo_arg(ctx, a)
    title = _req(a, "title")
    head = _req(a, "head")
    data = _gh_client(ctx).create_pr(repo, title, head, base=(a.get("base") or None), body=str(a.get("body") or ""))
    return f"Pull request создан: #{data.get('number')} {data.get('title')}\n{data.get('url')}"


def t_github_get(ctx: ToolContext, a: dict):
    repo = _repo_arg(ctx, a)
    path = _req(a, "path")
    content = _gh_client(ctx).get_file(repo, path, ref=a.get("ref") or None)
    return _truncate(f"{repo}:{path}\n{content}", 14000)


def t_github_issues(ctx: ToolContext, a: dict):
    repo = _repo_arg(ctx, a)
    issues = _gh_client(ctx).list_issues(repo, state=str(a.get("state") or "open"), limit=int(a.get("limit") or 20))
    if not issues:
        return "Issues не найдено."
    return "\n".join(f"#{i['number']} [{i['state']}] {i['title']} ({i['user']}) {i['url']}" for i in issues)


def t_github_prs(ctx: ToolContext, a: dict):
    repo = _repo_arg(ctx, a)
    pulls = _gh_client(ctx).list_pulls(repo, state=str(a.get("state") or "open"), limit=int(a.get("limit") or 20))
    if not pulls:
        return "Pull requests не найдено."
    return "\n".join(f"#{p['number']} [{p['state']}] {p['title']} ({p['head']} → {p['base']}) {p['url']}" for p in pulls)


# ---------------------------------------------------------------- web/browser
def t_web_search(ctx: ToolContext, a: dict):
    query = _req(a, "query")
    try:
        count = max(1, min(int(a.get("max_results") or 10), 50))
        results = search_web_checked(
            query, max_results=count,
            provider=ctx.cfg.search_provider, timeout=ctx.cfg.search_timeout,
        )
    except SearchError as exc:
        raise ToolError(f"Веб-поиск недоступен: {exc}") from None
    if not results:
        return f"Поиск «{query}» не дал результатов."
    return "\n\n".join(
        f"{i}. {r['title']}\n   {r['url']}\n   {str(r.get('snippet') or '')[:300]}"
        for i, r in enumerate(results, 1)
    )


def t_web_fetch(ctx: ToolContext, a: dict):
    url = _req(a, "url")
    data = browser_fetch(url, timeout=20, max_chars=14000)
    if data.get("error"):
        raise ToolError(f"Не удалось открыть {url}: {data['error']}")
    return f"{data.get('title') or url}\nURL: {url}\n\n{data.get('text') or '(пусто)'}"


def _browser_launch_hint(exc: Exception) -> str:
    text = str(exc)
    if "shared libraries" in text or "libglib" in text:
        if sys.platform.startswith("linux"):
            return (
                " Не хватает системных библиотек для Chromium. "
                "На CachyOS/Arch: sudo pacman -S --needed glib2 nss nspr atk at-spi2-atk at-spi2-core "
                "cups libdrm libxkbcommon libxcomposite libxdamage libxrandr mesa alsa-lib pango cairo. "
                "На Debian/Ubuntu: sudo playwright install-deps chromium."
            )
    return ""


def _browser_page(ctx: ToolContext):
    if ctx._browser is None:
        ok, detail = ensure_playwright(emit=ctx.emit)
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except Exception as exc:
            message = detail or str(exc)
            raise ToolError(
                "Playwright не установлен, и автоустановка не удалась: "
                f"{message[-800:]}. Для чтения текста страницы работает web_fetch."
            ) from None
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as first_exc:
            try:
                pw.stop()
            except Exception:
                pass
            missing_libs = "shared libraries" in str(first_exc) or "libglib" in str(first_exc)
            if missing_libs:
                raise ToolError(
                    f"Не удалось запустить браузер: {str(first_exc)[:700]}."
                    f"{_browser_launch_hint(first_exc)}"
                ) from None
            ok_chr, detail_chr = ensure_chromium(emit=ctx.emit)
            if not ok_chr:
                hint = ""
                if sys.platform.startswith("linux"):
                    hint = " На Linux может понадобиться: playwright install-deps chromium."
                raise ToolError(
                    f"Не удалось запустить браузер: {str(first_exc)[:500]}. "
                    f"Автоустановка Chromium не удалась: {detail_chr[-800:]}.{hint}"
                ) from None
            pw = sync_playwright().start()
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:
                try:
                    pw.stop()
                except Exception:
                    pass
                raise ToolError(
                    f"Не удалось запустить браузер: {str(exc)[:700]}.{_browser_launch_hint(exc)}"
                ) from None
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        ctx._browser = (pw, browser, page)
    return ctx._browser[2]


def _new_browser_page(ctx: ToolContext):
    _browser_page(ctx)
    return ctx._browser[1].new_page(viewport={"width": 1280, "height": 900})


def t_browser_check(ctx: ToolContext, a: dict):
    url = _req(a, "url")
    check = _new_browser_page(ctx)
    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[str] = []
    check.on("console", lambda m: console_errors.append(str(getattr(m, "text", m))[:300]) if getattr(m, "type", "") == "error" else None)
    check.on("pageerror", lambda e: page_errors.append(str(e)[:300]))
    check.on("requestfailed", lambda r: failed_requests.append(
        f"{getattr(r, 'method', 'GET')} {getattr(r, 'url', '')} — {getattr(r, 'failure', '') or 'ошибка сети'}"
    ))
    status = None
    try:
        try:
            resp = check.goto(url, timeout=30000, wait_until="load")
        except Exception as exc:
            raise ToolError(f"Не удалось открыть {url}: {exc}") from None
        try:
            check.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        status = getattr(resp, "status", None) if resp is not None else None
        title = check.title()
        final_url = check.url
        try:
            body = check.inner_text("body")
        except Exception:
            body = ""
        try:
            broken = check.evaluate(
                "() => Array.from(document.images)"
                ".filter(i => !i.complete || i.naturalWidth === 0)"
                ".map(i => i.currentSrc || i.src).slice(0, 20)"
            )
        except Exception:
            broken = []
        try:
            counts = check.evaluate(
                "() => ({links: document.querySelectorAll('a').length, "
                "buttons: document.querySelectorAll('button').length, "
                "inputs: document.querySelectorAll('input,textarea,select').length})"
            )
        except Exception:
            counts = {}
    finally:
        try:
            check.close()
        except Exception:
            pass
    broken = [str(x) for x in (broken or [])]
    lines = [
        f"Проверка страницы: {final_url}",
        f"HTTP-статус: {status if status is not None else 'нет ответа'}",
        f"Заголовок: {title or '(пусто)'}",
    ]
    if isinstance(counts, dict) and counts:
        lines.append(
            f"Элементы: ссылок {counts.get('links', 0)}, кнопок {counts.get('buttons', 0)}, "
            f"полей {counts.get('inputs', 0)}"
        )
    lines.append(f"Текст: {len(body)} символов")
    if body.strip():
        lines.append("Начало текста: " + re.sub(r"\s+", " ", body.strip())[:400])
    if broken:
        lines.append(f"Битые картинки ({len(broken)}): " + ", ".join(broken[:10]))
    else:
        lines.append("Битые картинки: нет")
    if page_errors:
        lines.append(f"Ошибки JS ({len(page_errors)}): " + " | ".join(page_errors[:5]))
    else:
        lines.append("Ошибки JS: нет")
    if console_errors:
        lines.append(f"Ошибки консоли ({len(console_errors)}): " + " | ".join(console_errors[:5]))
    else:
        lines.append("Ошибки консоли: нет")
    if failed_requests:
        lines.append(f"Неудачные запросы ({len(failed_requests)}): " + " | ".join(failed_requests[:5]))
    ok = (status is None or status < 400) and not page_errors
    reason = ""
    if status is not None and status >= 400:
        reason = f"HTTP {status}"
    elif page_errors:
        reason = "ошибки JS на странице"
    return "\n".join(lines), ok, reason


def t_browser_open(ctx: ToolContext, a: dict):
    url = _req(a, "url")
    page = _browser_page(ctx)
    try:
        page.goto(url, timeout=30000, wait_until="domcontentloaded")
    except Exception as exc:
        raise ToolError(f"Не удалось открыть {url}: {exc}") from None
    text = ""
    try:
        text = page.inner_text("body")[:1500]
    except Exception:
        pass
    return f"Открыто: {page.url}\nЗаголовок: {page.title()}\n\n{text}"


def t_browser_click(ctx: ToolContext, a: dict):
    selector = _req(a, "selector")
    page = _browser_page(ctx)
    try:
        page.click(selector, timeout=8000)
        page.wait_for_timeout(300)
    except Exception as exc:
        raise ToolError(f"Клик по {selector} не удался: {exc}") from None
    return f"Клик выполнен: {selector}. Текущий URL: {page.url}"


def t_browser_fill(ctx: ToolContext, a: dict):
    selector = _req(a, "selector")
    value = str(a.get("value") or "")
    page = _browser_page(ctx)
    try:
        page.fill(selector, value, timeout=8000)
    except Exception as exc:
        raise ToolError(f"Заполнение {selector} не удалось: {exc}") from None
    return f"Поле заполнено: {selector}"


def t_browser_text(ctx: ToolContext, a: dict):
    page = _browser_page(ctx)
    try:
        text = page.inner_text("body")
    except Exception as exc:
        raise ToolError(f"Не удалось прочитать текст страницы: {exc}") from None
    limit = int(a.get("max_chars") or 12000)
    return f"URL: {page.url}\nЗаголовок: {page.title()}\n\n" + _truncate(text, limit)


def t_browser_press(ctx: ToolContext, a: dict):
    key = str(a.get("key") or "Enter")
    page = _browser_page(ctx)
    try:
        page.keyboard.press(key)
        page.wait_for_timeout(300)
    except Exception as exc:
        raise ToolError(f"Нажатие {key} не удалось: {exc}") from None
    return f"Клавиша нажата: {key}. URL: {page.url}"


def t_browser_screenshot(ctx: ToolContext, a: dict):
    rel = str(a.get("path") or "screenshot.png")
    target = _path(ctx, rel)
    page = _browser_page(ctx)
    reln = ctx.rel(rel)
    existed = target.is_file()
    ctx.snapshot(reln)
    ctx.touch(reln, "edited" if existed else "created")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(target), full_page=True)
    except Exception as exc:
        ctx.file_done(reln, str(exc))
        raise ToolError(f"Снимок экрана не удался: {exc}") from None
    ctx.file_done(reln)
    return f"Снимок экрана сохранён: {reln} ({target.stat().st_size} байт)"


def t_browser_close(ctx: ToolContext, a: dict):
    if ctx._browser is None:
        return "Браузер не был открыт."
    try:
        ctx._browser[1].close()
    except Exception:
        pass
    try:
        ctx._browser[0].stop()
    except Exception:
        pass
    ctx._browser = None
    return "Браузер закрыт."


# ---------------------------------------------------------- memory / skills
def t_remember(ctx: ToolContext, a: dict):
    text = _req(a, "text")
    target = append_memory(ctx.root, text)
    return f"Записано в память проекта ({target.name})."


def t_recall(ctx: ToolContext, a: dict):
    query = _req(a, "query")
    hits = search_memory(ctx.root, query)
    if not hits:
        return f"В памяти проекта и истории задач ничего не найдено по запросу «{query}»."
    return "\n".join(hits)


def t_use_skill(ctx: ToolContext, a: dict):
    name = _req(a, "name")
    content = skills_mod.get_skill(name, ctx.root)
    if content is None:
        available = [s["name"] for s in skills_mod.list_skills(ctx.root)]
        raise ToolError(f"Навык «{name}» не найден. Доступные: {', '.join(available) or 'нет'}.")
    return _truncate(f"Навык «{name}»:\n\n{content}", 8000)


def t_save_skill(ctx: ToolContext, a: dict):
    name = _req(a, "name")
    content = _req(a, "content")
    scope = str(a.get("scope") or "project")
    try:
        target = skills_mod.save_skill(
            name, content, description=str(a.get("description") or ""),
            workspace_root=ctx.root, scope=scope,
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return f"Навык сохранён: {target}"


def t_list_skills(ctx: ToolContext, a: dict):
    skills = skills_mod.list_skills(ctx.root)
    if not skills:
        return "Навыков нет. Создай: nanocode skill add <имя>."
    return "\n".join(f"{s['name']} [{s['scope']}]: {s['description']}" for s in skills)


# --------------------------------------------------------------------- MCP
def t_mcp_list(ctx: ToolContext, a: dict):
    servers = ctx.mcp_servers()
    if not servers:
        note = ("; ".join(ctx.notes)) if ctx.notes else "серверы не настроены (nanocode mcp add ...)"
        return f"Нет подключённых MCP-серверов: {note}"
    lines: list[str] = []
    for server in servers:
        names = ", ".join(str(t.get("name")) for t in server.tools[:30]) or "нет инструментов"
        lines.append(f"{server.name}: {names}")
    return "\n".join(lines)


def t_mcp_call(ctx: ToolContext, a: dict):
    server_name = _req(a, "server")
    tool_name = _req(a, "tool")
    arguments = a.get("arguments") or {}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            raise ToolError("arguments должен быть JSON-объектом") from None
    servers = ctx.mcp_servers()
    if not servers:
        raise ToolError("Нет подключённых MCP-серверов. Добавь: nanocode mcp add <имя> <команда> [аргументы]")
    server = next((s for s in servers if s.name == server_name), None)
    if server is None:
        raise ToolError(f"MCP-сервер «{server_name}» не найден. Подключены: {', '.join(s.name for s in servers)}")
    result = server.call_tool(tool_name, arguments)
    if isinstance(result, dict) and result.get("error"):
        raise ToolError(f"MCP {server_name}/{tool_name}: {result['error']}")
    content = result.get("content") if isinstance(result, dict) else result
    if isinstance(content, list):
        texts = [str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"]
        text = "\n".join(t for t in texts if t)
        if text:
            out = _truncate(text, 12000)
            if isinstance(result, dict) and result.get("isError"):
                return out, False, "ошибка инструмента MCP"
            return out
    return _truncate(json.dumps(result, ensure_ascii=False), 12000)


# ---------------------------------------------------------- checkpoints/diff
def t_checkpoint(ctx: ToolContext, a: dict):
    label = str(a.get("label") or "")
    cid = ctx.create_checkpoint(label)
    return f"Контрольная точка создана: {cid} ({label or 'без названия'})."


def t_list_checkpoints(ctx: ToolContext, a: dict):
    rows = list_checkpoints(ctx.root)
    if not rows:
        return "Контрольных точек нет."
    return "\n".join(
        f"{m.get('id')} · {m.get('created_at', '')} · {m.get('label', '')} · файлов {len(m.get('files') or {})}"
        for m in rows[-30:]
    )


def t_rollback(ctx: ToolContext, a: dict):
    cid = str(a.get("id") or "").strip()
    if not cid:
        raise ToolError("Нужен id контрольной точки (список: list_checkpoints).")
    result = rollback_checkpoint(ctx.root, cid)
    ctx.emit(("status", result))
    return result


# ----------------------------------------------------------------- subagents
SUBAGENT_ROLE_NAMES = tuple(_SUBAGENT_ROLES)


def _subagent_role(value: Any) -> str:
    role = str(value or "developer").strip().lower()
    if role not in SUBAGENT_ROLE_NAMES:
        raise ToolError(
            f"Неизвестная роль субагента: «{role}». Доступные роли: " + ", ".join(SUBAGENT_ROLE_NAMES)
        )
    return role


def t_subagent(ctx: ToolContext, a: dict):
    if ctx.run_subagent is None:
        raise ToolError("Субагенты недоступны в этом контексте.")
    role = _subagent_role(a.get("role"))
    task = _req(a, "task")
    context = str(a.get("context") or "")
    result = ctx.run_subagent(role, task, context)
    if isinstance(result, str) and "ошибка запуска" in result:
        return result, False, "ошибка субагента"
    return result


def t_subagents_parallel(ctx: ToolContext, a: dict):
    if ctx.run_subagent is None:
        raise ToolError("Субагенты недоступны в этом контексте.")
    tasks = a.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ToolError('Нужен список tasks: [{"role":"tester","task":"..."}]')
    clean = []
    for item in tasks[:50]:
        if isinstance(item, dict) and str(item.get("task") or "").strip():
            clean.append((_subagent_role(item.get("role")), str(item.get("task") or ""), str(item.get("context") or "")))
    if not clean:
        raise ToolError("Пустой список задач для субагентов.")
    results: list[tuple[int, str]] = []
    with ThreadPoolExecutor(max_workers=min(8, len(clean))) as executor:
        futures = {
            executor.submit(ctx.run_subagent, role, task, context): index
            for index, (role, task, context) in enumerate(clean)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                results.append((index, future.result()))
            except Exception as exc:  # noqa: BLE001
                results.append((index, f"Ошибка субагента: {exc}"))
    results.sort()
    parts = [f"=== Субагент {i + 1} [{clean[i][0]}]: {clean[i][1][:80]} ===\n{text}" for i, text in results]
    return _truncate("\n\n".join(parts), 12000)


def t_update_plan(ctx: ToolContext, a: dict):
    steps = a.get("steps")
    if isinstance(steps, str):
        steps = [s.strip() for s in steps.splitlines() if s.strip()]
    if not isinstance(steps, list) or not steps:
        raise ToolError('Нужен список steps: ["шаг 1", "шаг 2"]')
    ctx.plan = [str(s) for s in steps[:30]]
    ctx.emit(("status", "План: " + f"{len(ctx.plan)} шагов"))
    return "План сохранён:\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(ctx.plan, 1))


# ---------------------------------------------------------------- registry
def build_registry(*, include_subagents: bool = True, include_plugins: bool = True) -> ToolRegistry:
    reg = ToolRegistry()
    add = reg.add

    def spec(name, label, description, func, icon, kind, args_example="", category=""):
        reg.register(ToolSpec(name, label, description, func, icon=icon, kind=kind, args_example=args_example, category=category))

    # reading and analysis
    spec("read_file", "Читаю файл {path}", "прочитать файл частями (offset, limit)", t_read_file, "▤", "read", '{"path":"app.py","offset":1,"limit":200}', "files")
    spec("read_many", "Читаю файлы: {paths}", "прочитать несколько файлов сразу", t_read_many, "▤", "read", '{"paths":["a.py","b.py"]}', "files")
    spec("list_dir", "Смотрю папку {path}", "список файлов и папок (path, depth)", t_list_dir, "▤", "read", '{"path":".","depth":1}', "files")
    spec("tree", "Строю дерево проекта", "рекурсивный список файлов проекта", t_tree, "▤", "read", '{"depth":4}', "files")
    spec("glob", "Ищу файлы: {pattern}", "найти файлы по имени/маске (*.py, test*)", t_glob, "⌕", "search", '{"pattern":"*.py"}', "search")
    spec("grep", "Ищу в файлах: {pattern}", "поиск по содержимому (regex, glob, ignore_case)", t_grep, "⌕", "search", '{"pattern":"def main","glob":"*.py"}', "search")
    spec("file_info", "Определяю тип файла {path}", "размер, язык, строки, тип, sha1", t_file_info, "▤", "read", '{"path":"app.py"}', "files")
    spec("project_map", "Изучаю структуру проекта", "языки, конфиги, точки входа, зависимости", t_project_map, "⌂", "analyze", "{}", "analysis")
    spec("symbols", "Ищу функции и классы: {name}", "найти определения функций/классов (name, path)", t_symbols, "⌕", "search", '{"name":"main"}', "search")
    spec("references", "Ищу использования: {name}", "все упоминания функции/класса/переменной", t_references, "⌕", "search", '{"name":"main"}', "search")
    spec("code_check", "Проверяю код: {path}", "синтаксис Python/JSON/TOML/JS; без path — весь проект", t_code_check, "⚙", "analyze", '{"path":"app.py"}', "analysis")
    spec("import_cycles", "Ищу циклические зависимости", "циклы импортов Python и JS/TS", t_import_cycles, "⌕", "analyze", "{}", "analysis")
    spec("unused_imports", "Ищу неиспользуемые импорты в {path}", "неиспользуемые импорты Python", t_unused_imports, "⌕", "analyze", '{"path":"app.py"}', "analysis")
    spec("duplicates", "Ищу дубликаты кода", "файлы-дубликаты и повторяющиеся строки", t_duplicates, "⌕", "analyze", "{}", "analysis")
    spec("security_scan", "Проверяю безопасность кода", "поиск опасных конструкций (eval, secrets, XSS)", t_security_scan, "⚙", "analyze", '{"path":""}', "analysis")
    spec("unused_files", "Ищу неиспользуемые файлы", "эвристика: файлы, на которые никто не ссылается", t_unused_files, "⌕", "analyze", "{}", "analysis")
    spec("format_file", "Форматирую {path}", "запустить ruff/black/prettier/gofmt/rustfmt/clang-format", t_format_file, "✎", "write", '{"path":"app.py"}', "files")
    spec("list_images", "Ищу изображения проекта", "список изображений", t_list_images, "▤", "read", "{}", "analysis")
    spec("image_info", "Анализирую изображение {path}", "размер и разрешение PNG/JPEG/GIF", t_image_info, "▤", "read", '{"path":"img.png"}', "analysis")
    spec("read_pdf", "Читаю PDF {path}", "извлечь текст PDF (start, end — страницы)", t_read_pdf, "▤", "read", '{"path":"doc.pdf"}', "analysis")

    # writing
    spec("write_file", "Создаю файл {path}", "создать или полностью переписать файл (с резервной копией и diff)", t_write_file, "✎", "write", '{"path":"app.py","content":"..."}', "files")
    spec("write_file_base64", "Создаю двоичный файл {path}", "записать бинарный файл из base64", t_write_file_base64, "✎", "write", '{"path":"pic.png","data":"..."}', "files")
    spec("edit_file", "Изменяю файл {path}", "заменить точный фрагмент old на new (с diff; replace_all)", t_edit_file, "✎", "write", '{"path":"app.py","old":"...","new":"..."}', "files")
    spec("insert_lines", "Вставляю код в {path}", "вставить строки после after_line (0 — в начало)", t_insert_lines, "✎", "write", '{"path":"app.py","after_line":10,"content":"..."}', "files")
    spec("delete_lines", "Удаляю строки из {path}", "удалить строки start..end (с 1)", t_delete_lines, "✎", "write", '{"path":"app.py","start":5,"end":7}', "files")
    spec("delete_file", "Удаляю файл {path}", "удалить файл (с резервной копией)", t_delete_file, "✎", "write", '{"path":"old.txt"}', "files")
    spec("mkdir", "Создаю папку {path}", "создать директорию (включая родителей)", t_mkdir, "✎", "write", '{"path":"src/utils"}', "files")
    spec("rename_path", "Переименовываю {src} → {dst}", "переименовать или переместить файл/папку", t_rename_path, "✎", "write", '{"src":"a.py","dst":"b.py"}', "files")
    spec("copy_path", "Копирую {src} → {dst}", "скопировать файл или папку", t_copy_path, "✎", "write", '{"src":"a.py","dst":"b.py"}', "files")

    # terminal
    spec("run_command", "Выполняю команду: {command}", "shell-команда в папке проекта (timeout; опасные — с подтверждением)", t_run_command, "▶", "shell", '{"command":"python3 app.py","timeout":120}', "terminal")
    spec("start_process", "Запускаю процесс: {command}", "запустить сервер/процесс в фоне, вернуть id и лог", t_start_process, "▶", "shell", '{"command":"python3 -m http.server 8000"}', "terminal")
    spec("list_processes", "Смотрю запущенные процессы", "процессы, запущенные агентом", t_list_processes, "▶", "shell", "{}", "terminal")
    spec("stop_process", "Останавливаю процесс {id}", "остановить фоновый процесс по id или pid", t_stop_process, "▶", "shell", '{"id":"1"}', "terminal")
    spec("run_tests", "Запускаю тесты", "автозапуск тестов проекта, отчёт и процент успешных", t_run_tests, "⚙", "test", '{"command":""}', "testing")

    # git
    spec("git_status", "Смотрю git status", "состояние рабочего дерева", t_git_status, "⎇", "git", "{}", "git")
    spec("git_diff", "Смотрю git diff {path}", "изменения относительно HEAD (или пути)", t_git_diff, "⎇", "git", '{"path":""}', "git")
    spec("git_log", "Смотрю историю коммитов", "последние коммиты", t_git_log, "⎇", "git", '{"limit":15}', "git")
    spec("git_commit", "Делаю коммит: {message}", "git add и git commit", t_git_commit, "⎇", "git", '{"message":"...","files":[]}', "git")
    spec("git_branch", "Создаю ветку {name}", "создать ветку и переключиться", t_git_branch, "⎇", "git", '{"name":"feature"}', "git")
    spec("git_checkout", "Переключаюсь на ветку {name}", "git checkout", t_git_checkout, "⎇", "git", '{"name":"main"}', "git")
    spec("git_branches", "Смотрю ветки", "список веток", t_git_branches, "⎇", "git", "{}", "git")
    spec("git_merge", "Объединяю ветку {name}", "git merge (конфликты возвращаются с инструкцией)", t_git_merge, "⎇", "git", '{"name":"feature"}', "git")
    spec("git_init", "Инициализирую git-репозиторий", "git init", t_git_init, "⎇", "git", "{}", "git")
    spec("git_revert", "Откатываю коммит {commit}", "git revert --no-edit", t_git_revert, "⎇", "git", '{"commit":"HEAD"}', "git")
    spec("git_show", "Смотрю коммит {commit}", "git show --stat --patch", t_git_show, "⎇", "git", '{"commit":"HEAD"}', "git")
    spec("git_compare", "Сравниваю ветки {base}..{head}", "diff между ветками", t_git_compare, "⎇", "git", '{"base":"main","head":"feature"}', "git")

    # github
    spec("github_whoami", "Проверяю аккаунт GitHub", "аккаунт по токену", t_github_whoami, "⇧", "github", "{}", "github")
    spec("github_repos", "Смотрю репозитории GitHub", "список репозиториев", t_github_repos, "⇧", "github", '{"limit":30}', "github")
    spec("github_create_repo", "Создаю репозиторий {name}", "создать репозиторий GitHub", t_github_create_repo, "⇧", "github", '{"name":"my-app","private":false,"description":""}', "github")
    spec("github_push", "Отправляю файлы в GitHub: {repo}", "коммит файлов проекта в репозиторий", t_github_push, "⇧", "github", '{"repo":"owner/name","message":"..."}', "github")
    spec("github_create_pr", "Создаю pull request: {title}", "создать pull request", t_github_create_pr, "⇧", "github", '{"repo":"owner/name","title":"...","head":"feature"}', "github")
    spec("github_get", "Читаю файл из GitHub: {path}", "прочитать файл репозитория", t_github_get, "⇧", "github", '{"repo":"owner/name","path":"README.md"}', "github")
    spec("github_issues", "Смотрю issues: {repo}", "issues репозитория", t_github_issues, "⇧", "github", '{"repo":"owner/name"}', "github")
    spec("github_prs", "Смотрю pull requests: {repo}", "pull requests репозитория", t_github_prs, "⇧", "github", '{"repo":"owner/name"}', "github")

    # web and browser
    spec("web_search", "Ищу в интернете: {query}", "веб-поиск с источниками", t_web_search, "⊕", "web", '{"query":"...","max_results":5}', "web")
    spec("web_fetch", "Открываю страницу: {url}", "скачать страницу и извлечь текст", t_web_fetch, "⊕", "web", '{"url":"https://..."}', "web")
    spec("browser_open", "Открываю в браузере: {url}", "открыть страницу в headless-браузере (Playwright ставится автоматически)", t_browser_open, "◉", "browser", '{"url":"http://localhost:3000"}', "web")
    spec("browser_check", "Проверяю страницу в браузере: {url}", "открыть в Playwright и проверить HTTP-статус, ошибки JS/консоли, битые картинки", t_browser_check, "◉", "browser", '{"url":"http://localhost:3000"}', "web")
    spec("browser_click", "Нажимаю на элемент {selector}", "клик по CSS-селектору", t_browser_click, "◉", "browser", '{"selector":"button"}', "web")
    spec("browser_fill", "Заполняю поле {selector}", "ввести текст в поле", t_browser_fill, "◉", "browser", '{"selector":"input","value":"..."}', "web")
    spec("browser_press", "Нажимаю клавишу {key}", "нажатие клавиши в браузере", t_browser_press, "◉", "browser", '{"key":"Enter"}', "web")
    spec("browser_text", "Читаю текст страницы", "текст открытой страницы", t_browser_text, "◉", "browser", "{}", "web")
    spec("browser_screenshot", "Делаю снимок экрана", "сохранить скриншот страницы в файл", t_browser_screenshot, "◉", "browser", '{"path":"screenshot.png"}', "web")
    spec("browser_close", "Закрываю браузер", "закрыть headless-браузер", t_browser_close, "◉", "browser", "{}", "web")

    # memory, skills, mcp, hooks, checkpoints
    spec("remember", "Запоминаю в память проекта", "добавить факт/правило в NANOCODE.md", t_remember, "✉", "memory", '{"text":"..."}', "memory")
    spec("recall", "Ищу в памяти проекта: {query}", "поиск по NANOCODE.md и истории задач", t_recall, "✉", "memory", '{"query":"..."}', "memory")
    spec("use_skill", "Применяю навык: {name}", "загрузить инструкции навыка", t_use_skill, "★", "skill", '{"name":"..."}', "skills")
    spec("save_skill", "Сохраняю навык: {name}", "создать навык (Markdown)", t_save_skill, "★", "skill", '{"name":"...","content":"..."}', "skills")
    spec("list_skills", "Смотрю навыки", "список навыков", t_list_skills, "★", "skill", "{}", "skills")
    spec("mcp_list", "Смотрю MCP-инструменты", "подключённые MCP-серверы и их инструменты", t_mcp_list, "⊞", "mcp", "{}", "mcp")
    spec("mcp_call", "Вызываю MCP: {server}/{tool}", "вызвать инструмент MCP-сервера", t_mcp_call, "⊞", "mcp", '{"server":"...","tool":"...","arguments":{}}', "mcp")
    spec("checkpoint", "Создаю контрольную точку", "снимок проекта для отката", t_checkpoint, "⟲", "checkpoint", '{"label":"..."}', "checkpoints")
    spec("list_checkpoints", "Смотрю контрольные точки", "список контрольных точек", t_list_checkpoints, "⟲", "checkpoint", "{}", "checkpoints")
    spec("rollback", "Откатываю к контрольной точке {id}", "восстановить файлы из контрольной точки", t_rollback, "⟲", "checkpoint", '{"id":"..."}', "checkpoints")
    spec("update_plan", "Обновляю план задачи", "сохранить шаги плана", t_update_plan, "≡", "plan", '{"steps":["..."]}', "plan")

    if include_subagents:
        spec("subagent", "Запускаю субагента {role}: {task}", "отдельный агент со своим контекстом; role — ключ из списка ролей субагентов", t_subagent, "⚑", "subagent", '{"role":"developer","task":"..."}', "subagents")
        spec("subagents", "Запускаю субагентов параллельно", "несколько субагентов одновременно: tasks=[{role,task}]", t_subagents_parallel, "⚑", "subagent", '{"tasks":[{"role":"tester","task":"..."}]}', "subagents")
    if include_plugins:
        try:
            reg.load_plugins()
        except Exception:
            pass
    return reg


def format_label(spec: ToolSpec, args: dict, ctx: ToolContext | None = None) -> str:
    """Turn a label template into a human line like «Создаю файл app.py»."""
    template = spec.label
    if spec.name == "write_file" and ctx is not None:
        try:
            rel = str(args.get("path") or "")
            if rel and ctx.workspace.resolve(rel).is_file():
                template = "Изменяю файл {path}"
        except Exception:
            pass
    if spec.name == "subagent":
        template = "Запускаю субагента " + role_title(str(args.get("role") or "developer")) + ": {task}"
    if spec.name == "subagents":
        tasks = args.get("tasks")
        if isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict):
            one = tasks[0]
            template = "Запускаю субагента " + role_title(str(one.get("role") or "developer")) + ": {task}"
            args = {**args, "task": str(one.get("task") or "")}
        elif isinstance(tasks, list) and len(tasks) > 1:
            template = "Запускаю субагентов параллельно: {count}"
            args = {**args, "count": str(len(tasks))}
    if spec.name == "read_many":
        paths = args.get("paths")
        if isinstance(paths, list):
            args = {**args, "paths": ", ".join(str(p) for p in paths[:4]) + ("…" if len(paths) > 4 else "")}
    if spec.name == "code_check" and not str(args.get("path") or "").strip():
        template = "Проверяю синтаксис проекта"
    if spec.name == "git_diff" and not str(args.get("path") or "").strip():
        template = "Смотрю git diff"
    if spec.name == "security_scan" and not str(args.get("path") or "").strip():
        template = "Проверяю безопасность всего кода"
    values: dict[str, str] = {}
    for key, value in (args or {}).items():
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value[:4])
        elif isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
        values[key] = str(value).replace("\n", " ").strip()[:70]
    try:
        out = template.format(**values)
    except (KeyError, IndexError, ValueError):
        out = template
        for key, value in values.items():
            out = out.replace("{" + key + "}", value)
        out = re.sub(r"\{[a-z_]+\}", "", out)
    out = re.sub(r"\s+", " ", out).strip(" :")
    return out[:96]


__all__ = [
    "DANGEROUS_COMMANDS",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "build_registry",
    "create_checkpoint",
    "dangerous_reason",
    "detect_test_command",
    "format_label",
    "list_checkpoints",
    "parse_test_report",
    "rollback_checkpoint",
]
