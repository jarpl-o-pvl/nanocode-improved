"""AI file builder: turns plain words into files inside the chosen folder.

The AI answers with explicit blocks:

    === FILE: relative/path.py ===
    ...full file content...
    === END FILE ===
    === DELETE: old.txt ===
    === READ: app.py ===

NanoCode applies the blocks to the workspace, sends requested file contents
back to the AI and asks for the next step. Nothing outside the workspace root
can be read or written.
"""

from __future__ import annotations

import base64
import binascii
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .files import Workspace, WorkspaceError

_MARKER_RE = re.compile(
    r"^===\s*(FILE|FILE64|FILEBASE64|DELETE|READ|END FILE)\s*(?::\s*(.*?))?\s*===\s*$"
)
_BINARY_KINDS = ("FILE64", "FILEBASE64", "FILE")
_CREATE_WORDS = (
    "создай", "создать", "сделай", "сделать", "напиши", "написать", "сгенерируй",
    "собери", "построй", "разработай", "добавь", "измени", "исправь", "перепиши",
    "create", "make", "build", "write", "generate", "add", "edit", "fix",
)
_FILE_GUESS_RE = re.compile(
    r"([A-Za-z0-9_./-]+\.(?:py|html|htm|js|mjs|ts|tsx|jsx|css|json|md|txt|sh|ya?ml|toml|"
    r"ini|c|h|cpp|cs|go|rs|java|kt|php|rb|sql|lua|svg|pptx|docx|xlsx|pdf|"
    r"png|jpe?g|gif|webp|zip|mp3|mp4|wav|odt|ods|odp|csv|xml|sqlite|db))"
)

BUILD_SYSTEM_PROMPT = """Ты — NanoCode, ИИ-разработчик в терминале.
У тебя есть полный доступ к папке проекта: {root}
Файлы этой папки:
{tree}

Ты можешь читать, создавать, изменять и удалять файлы только внутри этой папки.
Формат ответа (соблюдай строго):
- Создать или полностью переписать файл (любое расширение: .py, .html, .json, .pptx, .docx, .xlsx, .pdf, .png, .zip и другие):
=== FILE: относительный/путь.py ===
<полное содержимое файла>
=== END FILE ===
- Создать двоичный файл (.pptx, .docx, .xlsx, .pdf, .png, .jpg, .zip, .mp3 и т.п.):
=== FILE64: относительный/файл.pptx ===
<содержимое файла в base64>
=== END FILE ===
- Удалить файл: одна строка === DELETE: путь ===
- Прочитать существующий файл перед изменением: одна строка === READ: путь ===
  (в том же ответе можно написать короткое пояснение, но не содержимое файла).

Правила:
- Пути только относительные, внутри папки проекта. Никаких абсолютных путей и «..».
- Всегда возвращай полное содержимое файла, без сокращений и без «...».
- Можно создавать файлы с любым расширением. Для текстовых форматов используй FILE,
  для двоичных форматов (pptx, docx, xlsx, pdf, png, zip) используй FILE64 с base64.
- Можно создавать сразу много файлов в одном ответе — они запишутся параллельно.
- Если пользователь просит игру, сайт, скрипт или приложение обычными словами,
  создай все нужные файлы сам. Для браузерной игры или сайта достаточно одного
  файла index.html со встроенными CSS и JavaScript, чтобы он сразу открывался.
- Если нужно изменить существующий файл, сначала выведи === READ: путь ===,
  дождись содержимого и в следующем ответе верни полный новый файл.
- Не выдумывай результаты запуска команд. Пиши коротко, на языке пользователя.
- В конце коротко скажи, какие файлы созданы и как их запустить.
"""


def looks_like_create(text: str) -> bool:
    """True when a plain request asks to create or change something."""
    lowered = (text or "").strip().lower()
    if not lowered:
        return False
    if any(lowered.startswith(word + " ") or lowered == word for word in _CREATE_WORDS):
        return True
    return any(f" {word} " in f" {lowered} " for word in ("игру", "игра", "сайт", "приложение", "скрипт", "программу", "файл"))


def _clean_path(raw: str) -> str:
    path = (raw or "").strip().strip("`").strip()
    if not path:
        return path
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def parse_blocks(text: str) -> list[tuple[str, str, str]]:
    """Return actions: ('file'|'file64', path, content) | ('delete', path, '') | ('read', path, '')."""
    actions: list[tuple[str, str, str]] = []
    if not text:
        return actions
    lines = text.splitlines()
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index].strip()
        match = _MARKER_RE.match(line)
        if not match:
            index += 1
            continue
        kind = match.group(1)
        path = _clean_path(match.group(2) or "")
        if kind in _BINARY_KINDS:
            body: list[str] = []
            index += 1
            while index < total:
                inner = lines[index].strip()
                inner_match = _MARKER_RE.match(inner)
                if inner_match:
                    if inner_match.group(1) == "END FILE":
                        index += 1
                    # Do not consume the next block marker.
                    break
                body.append(lines[index])
                index += 1
            if kind == "FILE":
                content = "\n".join(body)
                while content.startswith("\n"):
                    content = content[1:]
                content = content.rstrip("\n") + "\n" if content.strip() else ""
                if path:
                    actions.append(("file", path, content))
            else:
                data = "".join(part.strip() for part in body if part.strip())
                if data.lower().startswith("base64,"):
                    data = data[7:]
                data = "".join(data.split())
                if path:
                    actions.append(("file64", path, data))
        elif kind == "DELETE":
            if path:
                actions.append(("delete", path, ""))
            index += 1
        elif kind == "READ":
            if path:
                actions.append(("read", path, ""))
            index += 1
        else:
            index += 1
    return actions


def strip_blocks(text: str) -> str:
    """Remove file blocks and marker lines; keep the readable explanation."""
    if not text:
        return ""
    result: list[str] = []
    inside = False
    for line in text.splitlines():
        match = _MARKER_RE.match(line.strip())
        if match:
            if match.group(1) == "FILE":
                inside = True
            elif match.group(1) == "END FILE":
                inside = False
            continue
        if not inside:
            result.append(line)
    cleaned = "\n".join(result)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _code_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if line.strip().startswith("```"):
            if current is None:
                current = []
            else:
                blocks.append("\n".join(current))
                current = None
        elif current is not None:
            current.append(line)
    if current:
        blocks.append("\n".join(current))
    return [block for block in blocks if block.strip()]


def guess_filename(request: str, raw: str = "") -> str:
    """Pick a sensible file name when the AI returned one plain code block."""
    match = _FILE_GUESS_RE.search(request or "")
    if match:
        return _clean_path(match.group(1))
    lowered = (raw or "").lower()
    if "<!doctype html" in lowered or "<html" in lowered:
        return "index.html"
    if "def " in raw or "import " in raw:
        return "main.py"
    if "function " in raw or "const " in raw or "console.log" in lowered:
        return "index.js"
    return ""


BINARY_EXTS = (
    ".pptx", ".docx", ".xlsx", ".pptm", ".doc", ".xls", ".odt", ".ods", ".odp",
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".zip", ".gz", ".tar", ".bz2", ".xz", ".7z", ".rar",
    ".mp3", ".wav", ".ogg", ".mp4", ".webm", ".mov", ".avi",
    ".exe", ".bin", ".wasm", ".sqlite", ".db", ".ttf", ".otf", ".woff", ".woff2",
)
_B64_RE = re.compile(r"^[A-Za-z0-9+/=\s]+$")


def _guess_binary(path: str, content: str) -> bytes | None:
    """Decode base64 written inside a normal FILE block for binary extensions.

    The AI may put base64 into === FILE: deck.pptx === instead of FILE64.
    For known binary extensions we decode it when the body looks like base64.
    Text content is still written as text when decoding fails.
    """
    suffix = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path else ""
    if suffix not in BINARY_EXTS:
        return None
    body = (content or "").strip()
    if not body:
        return None
    if body.lower().startswith("data:") and "," in body:
        body = body.split(",", 1)[1]
    if body.lower().startswith("base64,"):
        body = body[7:]
    body = "".join(body.split())
    if len(body) < 8 or not _B64_RE.match(body):
        return None
    if len(body) % 4:
        body += "=" * (-len(body) % 4)
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw or None


def apply_blocks(
    workspace: Workspace,
    text: str,
    on_event: Callable[[str, str, str], None] | None = None,
) -> dict[str, Any]:
    """Apply all AI blocks to the workspace and collect read requests.

    All file writes run at the same time in a thread pool. ``on_event`` is
    called as ("start"|"done"|"error", path, message).
    """
    result: dict[str, Any] = {"files": [], "deleted": [], "reads": [], "errors": []}
    actions = parse_blocks(text)
    writes = [(kind, path, content) for kind, path, content in actions if kind in ("file", "file64")]
    others = [(kind, path, content) for kind, path, content in actions if kind not in ("file", "file64")]

    def write_one(kind: str, path: str, content: str) -> tuple[str, str | None]:
        if on_event is not None:
            on_event("start", path, "")
        try:
            if kind == "file64":
                try:
                    raw = base64.b64decode(content, validate=True)
                except (binascii.Error, ValueError):
                    raise WorkspaceError(f"Неверный base64 для {path}") from None
                workspace.write_bytes(path, raw)
            else:
                raw = _guess_binary(path, content)
                if raw is not None:
                    workspace.write_bytes(path, raw)
                else:
                    workspace.write_text(path, content)
        except WorkspaceError as exc:
            if on_event is not None:
                on_event("error", path, str(exc))
            return path, str(exc)
        if on_event is not None:
            on_event("done", path, "")
        return path, None

    if writes:
        workers = min(8, len(writes))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for path, err in pool.map(lambda item: write_one(*item), writes):
                if err is None:
                    result["files"].append(path)
                else:
                    result["errors"].append(err)

    for kind, path, _content in others:
        try:
            if kind == "delete":
                workspace.delete(path)
                result["deleted"].append(path)
            elif kind == "read":
                content_text = workspace.read_text(path)
                result["reads"].append({"path": path, "content": content_text[:20000]})
        except WorkspaceError as exc:
            result["errors"].append(str(exc))
    # Drop duplicates while keeping the order.
    result["files"] = list(dict.fromkeys(result["files"]))
    result["deleted"] = list(dict.fromkeys(result["deleted"]))
    return result


class StreamFileFilter:
    """Hide === FILE === blocks from visible stream text.

    The chat shows only explanations. File bodies are never printed into the
    chat: they are written to disk by apply_blocks. Completed block paths are
    collected in ``paths`` so the UI can draw the «Creating files» tree.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._in_block = False
        self.paths: list[str] = []

    def _line(self, line: str) -> str | None:
        match = _MARKER_RE.match(line.strip())
        if match:
            kind = match.group(1)
            if kind in _BINARY_KINDS:
                path = _clean_path(match.group(2) or "")
                if path:
                    self.paths.append(path)
                self._in_block = True
                return None
            if kind == "END FILE":
                self._in_block = False
                return None
            if kind in ("DELETE", "READ"):
                return None
        if self._in_block:
            return None
        return line + "\n"

    def feed(self, chunk: str) -> str:
        self._buffer += chunk or ""
        out: list[str] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            shown = self._line(line)
            if shown is not None:
                out.append(shown)
        return "".join(out)

    def flush(self) -> str:
        tail, self._buffer = self._buffer, ""
        if not tail:
            return ""
        shown = self._line(tail)
        return shown or ""


TREE_CHAR_LIMIT = 2500


def build_system_prompt(workspace: Workspace, extra: str = "") -> str:
    names = workspace.list_tree(max_entries=120)
    lines: list[str] = []
    used = 0
    for name in names:
        line = f"- {name}"
        if lines and used + len(line) + 1 > TREE_CHAR_LIMIT:
            break
        lines.append(line)
        used += len(line) + 1
    if len(lines) < len(names):
        lines.append(f"- … и ещё {len(names) - len(lines)} файлов (список: /tree)")
    tree = "\n".join(lines) if lines else "(папка пока пустая)"
    prompt = BUILD_SYSTEM_PROMPT.format(root=workspace.root, tree=tree)
    if extra:
        prompt += "\n" + extra
    return prompt


def _strip_fences(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:]) if len(lines) >= 2 else text
        stripped = text.rstrip()
        if stripped.endswith("```"):
            text = stripped[:-3].rstrip()
    return text


def generate_file_content(
    pool, workspace: Workspace, relative: str, description: str
) -> tuple[str, Any]:
    """Ask the AI for the full content of one file."""
    messages = [
        {
            "role": "system",
            "content": (
                f"Ты — NanoCode. Папка проекта: {workspace.root}\n"
                f"Верни ТОЛЬКО полное содержимое файла '{relative}' без пояснений и без markdown-ограждений."
            ),
        },
        {"role": "user", "content": description or f"Создай файл {relative}"},
    ]
    raw, route = pool.ask(messages, preferred_slot=0, max_tokens=4000, temperature=0.3)
    return _strip_fences(raw), route


def edit_file_content(
    pool, workspace: Workspace, relative: str, instruction: str
) -> tuple[str, Any]:
    """Ask the AI for the full new content of an existing file."""
    current = workspace.read_text(relative)
    description = (
        f"Измени файл '{relative}' по инструкции: {instruction}.\n"
        f"Текущее содержимое:\n{current}\n"
        "Верни полное новое содержимое файла без пояснений и без markdown-ограждений."
    )
    return generate_file_content(pool, workspace, relative, description)


def describe_result(result: dict[str, Any]) -> str:
    lines: list[str] = []
    if result.get("files"):
        lines.append("Создано или изменено файлов: " + str(len(result["files"])))
        lines.extend(f"  ✓ {name}" for name in result["files"])
    if result.get("deleted"):
        lines.append("Удалено файлов: " + str(len(result["deleted"])))
        lines.extend(f"  ✕ {name}" for name in result["deleted"])
    if result.get("errors"):
        for error in result["errors"]:
            lines.append(f"  ! {error}")
    return "\n".join(lines)


def run_build(
    pool,
    workspace: Workspace,
    request: str,
    *,
    history: list[dict[str, str]] | None = None,
    max_rounds: int = 4,
    max_tokens: int = 4000,
    on_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Create or change workspace files from a plain request."""
    messages: list[dict[str, str]] = [
        {"role": "system", "content": build_system_prompt(workspace)},
    ]
    for item in (history or [])[-6:]:
        if item.get("role") in ("user", "assistant") and item.get("content"):
            messages.append({"role": item["role"], "content": item["content"]})
    messages.append({"role": "user", "content": request})

    answer_parts: list[str] = []
    files: list[str] = []
    deleted: list[str] = []
    errors: list[str] = []
    route = None
    rounds = 0
    for round_no in range(max(1, max_rounds)):
        if on_step is not None:
            on_step(f"ИИ создаёт файлы (шаг {round_no + 1})…")
        raw, route = pool.ask(
            messages, preferred_slot=0, max_tokens=max_tokens, temperature=0.3
        )
        rounds += 1
        text_part = strip_blocks(raw)
        if text_part:
            answer_parts.append(text_part)
        applied = apply_blocks(workspace, raw)
        files.extend(applied["files"])
        deleted.extend(applied["deleted"])
        errors.extend(applied["errors"])
        has_actions = bool(applied["files"] or applied["deleted"] or applied["reads"])
        if round_no == 0 and not has_actions:
            blocks = _code_blocks(raw)
            name = guess_filename(request, raw) if len(blocks) == 1 else ""
            if name:
                try:
                    workspace.write_text(name, blocks[0].rstrip("\n") + "\n")
                    files.append(name)
                    if on_step is not None:
                        on_step(f"Файл {name} сохранён из блока кода")
                except WorkspaceError as exc:
                    errors.append(str(exc))
        if applied["reads"] and round_no < max_rounds - 1:
            messages.append({"role": "assistant", "content": raw})
            contents = "\n\n".join(
                f"=== {item['path']} ===\n{item['content']}" for item in applied["reads"]
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Содержимое запрошенных файлов:\n"
                        + contents
                        + "\nТеперь верни изменённые файлы блоками === FILE: путь ===."
                    ),
                }
            )
            continue
        break

    return {
        "text": "\n\n".join(answer_parts).strip(),
        "files": list(dict.fromkeys(files)),
        "deleted": list(dict.fromkeys(deleted)),
        "errors": errors,
        "rounds": rounds,
        "route": route,
    }


__all__ = [
    "BUILD_SYSTEM_PROMPT",
    "apply_blocks",
    "build_system_prompt",
    "describe_result",
    "StreamFileFilter",
    "edit_file_content",
    "generate_file_content",
    "guess_filename",
    "looks_like_create",
    "parse_blocks",
    "run_build",
    "strip_blocks",
]
